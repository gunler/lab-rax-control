#!/usr/bin/env python3
"""Lab Rax Control - fan controller + CRT dashboard, hosted on the Raspberry Pi.

Two data sources feed one page:

  * SSH to the Jetson (tegrastats / nvme smart-log / /proc/stat / ollama ps).
    This is the only source of *temperatures*, which the fan regulation needs.
  * The Jetson's oled_proxy stats server on :11436, which supplies the
    token/TPS/model figures plus per-core CPU and unified-RAM readings.

Everything is polled in background threads and written to shared state, so the
fans keep regulating whether or not anyone has the dashboard open, and /data is
a cheap read instead of a 4-second blocking round of SSH calls.

v3 adds the benchmark tab: the /bench/* routes drive Ollama on the Jetson
directly, running two models head to head over the same prompt. That work runs
in its own thread for the same reason everything else does - a benchmark takes
minutes, and the fans cannot wait for it.

v4 adds the LED-STRIP tab for the WS2812B ring in the rack ceiling. Like the
deskbuddy tab it owns no state: /led_config is a pass-through to oled_proxy on
the Jetson, which is where the strip and its settings actually live.

v5 adds the MODELLER tab: the /models/* routes list, delete and download
Ollama's models, and make versions of them with another context window. A
download runs in its own thread here, like a benchmark, so it survives the page
being closed.
"""

import json
import os
import random
import re
import socket
import subprocess
import tempfile
import threading
import time
import urllib.error
import urllib.request
from collections import deque

import RPi.GPIO as IO
from flask import Flask, jsonify, render_template, request

# ============================
#  CONFIG
# ============================

JETSON_USER = "max"
STATS_PORT = 11436              # oled_proxy.py on the Jetson

# Benchmarks are sent through oled_proxy's TCP proxy rather than straight at
# Ollama, so the run shows up on the OLED and in the dashboard's token panel
# while it happens. The direct port is the fallback for when the proxy is down -
# the benchmark still works, it just stops being visible anywhere else.
OLLAMA_PROXY_PORT = 11435
OLLAMA_DIRECT_PORT = 11434

# Paths to the Jetson, in preference order. The direct ethernet cable wins
# whenever it answers; the WiFi entry is the fallback so a pulled cable
# degrades the link instead of blinding the fan controller.
#
# ControlMaster is enabled on the cable only. Multiplexing every poll through
# one persistent session removes a full SSH handshake per call - worth a lot on
# a Pi 3, which otherwise does four of them every two seconds. Over WiFi the
# same trick backfires: a dropped packet can leave the master socket wedged and
# every later call hangs on it, so there we keep a fresh connection per call.
LINKS = (
    {"name": "cable", "ip": "192.168.50.2", "control_master": True},
    {"name": "wifi", "ip": "192.168.10.38", "control_master": False},
)

WEB_PORT = 5000

# systemd units the dashboard's restart buttons act on. The Pi's is the unit
# serving this very page - restarting it takes the dashboard down with it,
# which is what STARTED below exists to make visible.
PI_SERVICE = "lab_rax_control.service"
JETSON_SERVICE = "oled_proxy.service"

# Published on /data so the page can tell an actual restart from a request that
# quietly did nothing: the value changes only when this process is new.
STARTED = time.time()

FAN_PINS = (2, 3)
PWM_FREQ = 100

# Poll intervals (seconds). The SSH-based ones are deliberately slower than the
# page's 1 Hz refresh - each cycle opens several SSH connections.
PI_INTERVAL = 2.0
JETSON_INTERVAL = 2.0
NVME_INTERVAL = 10.0      # sudo nvme smart-log is heavy; NVMe drifts slowly anyway
# How long a reading taken from /stats stays authoritative. While stats keeps
# arriving the SSH poller stays idle entirely; once it goes stale SSH takes
# over again within one JETSON_INTERVAL.
STATS_FRESH_SECONDS = 6.0

LINK_INTERVAL = 30.0      # re-probe the link order while it is healthy
LINK_RETRY_INTERVAL = 5.0  # ...and more eagerly while no path answers at all
OLLAMA_INTERVAL = 60.0
OTOP_INTERVAL = 1.0       # plain HTTP GET, cheap
FAN_INTERVAL = 1.0

SSH_TIMEOUT = 6

# ============================
#  GPIO INIT
# ============================

IO.setwarnings(False)
IO.setmode(IO.BCM)
for pin in FAN_PINS:
    IO.setup(pin, IO.OUT)

fan1 = IO.PWM(FAN_PINS[0], PWM_FREQ)
fan2 = IO.PWM(FAN_PINS[1], PWM_FREQ)
fan1.start(0)
fan2.start(0)

def set_fan(duty):
    fan1.ChangeDutyCycle(duty)
    fan2.ChangeDutyCycle(duty)

# ============================
#  SHARED STATE
# ============================

STATE_LOCK = threading.Lock()
STATE = {
    "pi_temp": None,
    "pi_ip": "N/A",
    "jetson_online": False,
    "link": None,             # entry from LINKS currently in use, or None
    "cpu": None,
    "gpu": None,
    "nvme": None,
    "power": None,
    "cpu_load": None,
    "gpu_load": None,
    "soc0": None,
    "soc1": None,
    "soc2": None,
    "swap_used_mb": None,
    "swap_total_mb": None,
    "swap_cached_mb": None,
    "source": None,           # "stats" or "ssh" - where the readings came from
    "source_ts": 0.0,
    "models": [],             # loaded Ollama models, from /stats or `ollama ps`
    "models_ts": 0.0,
    "models_source": None,
    "bridge_seen": 0.0,       # last time ha_bridge.py identified itself on /data
    "bridge_mqtt": False,
    "otop": None,             # raw /stats payload from oled_proxy, or None
    "fan_duty": 0,
    "control_temp": None,
    "control_source": "-",
}

# User-settable knobs live in their own lock so the fan loop never waits on a
# slow reader of the big state dict.
SETTINGS_LOCK = threading.Lock()
SETTINGS = {
    "auto_mode": True,
    "manual_duty": 0,
    "auto_sensor": "highest",
    "jetson_enabled": True,
}

def state_get(*keys):
    with STATE_LOCK:
        return tuple(STATE[k] for k in keys)

def state_set(**kwargs):
    with STATE_LOCK:
        STATE.update(kwargs)

def settings_get(*keys):
    with SETTINGS_LOCK:
        return tuple(SETTINGS[k] for k in keys)

JETSON_FIELDS = ("cpu", "gpu", "nvme", "power", "cpu_load", "gpu_load",
                 "soc0", "soc1", "soc2",
                 "swap_used_mb", "swap_total_mb", "swap_cached_mb")

def clear_jetson_state():
    state_set(source=None, source_ts=0.0, **dict.fromkeys(JETSON_FIELDS, None))

def stats_readings_fresh():
    source, ts = state_get("source", "source_ts")
    return source == "stats" and (time.time() - ts) < STATS_FRESH_SECONDS

def stats_models_fresh():
    """Tracked separately from the sensor readings: an older oled_proxy serves
    temperatures but no model list, and the SSH poller must keep covering that.
    """
    source, ts = state_get("models_source", "models_ts")
    return source == "stats" and (time.time() - ts) < STATS_FRESH_SECONDS

# ============================
#  SSH helper
# ============================

_runtime_dir = os.environ.get("XDG_RUNTIME_DIR") or tempfile.gettempdir()
CONTROL_DIR = os.path.join(_runtime_dir, "lab-rax-ssh")

try:
    os.makedirs(CONTROL_DIR, mode=0o700, exist_ok=True)
except OSError:
    CONTROL_DIR = tempfile.gettempdir()

def control_path(link):
    return os.path.join(CONTROL_DIR, "cm-%s" % link["ip"])

def ssh_opts(link):
    # BatchMode stops ssh from blocking on a password/passphrase prompt if the
    # key ever stops working - it fails fast instead of eating the timeout.
    opts = ["-o", "BatchMode=yes", "-o", "ConnectTimeout=3"]

    if link["control_master"]:
        opts += [
            "-o", "ControlMaster=auto",
            "-o", "ControlPath=" + control_path(link),
            "-o", "ControlPersist=60s",
            # If the socket outlives the path it was opened on, these let the
            # master notice within ~10s rather than parking every later call
            # on a session that will never answer.
            "-o", "ServerAliveInterval=5",
            "-o", "ServerAliveCountMax=2",
        ]

    return opts

def close_control_master(link):
    """Tear down a multiplexed session, e.g. when switching away from a link.

    A master socket left pointing at a path that has gone away is worse than no
    socket at all: ssh would happily try to reuse it and hang.
    """
    if not link["control_master"]:
        return

    try:
        subprocess.run(
            ["ssh", "-O", "exit", "-o", "ControlPath=" + control_path(link),
             "%s@%s" % (JETSON_USER, link["ip"])],
            capture_output=True,
            timeout=5,
        )
    except Exception:
        pass

def ssh_via(link, cmd, timeout=SSH_TIMEOUT):
    try:
        out = subprocess.run(
            ["ssh"] + ssh_opts(link) + ["%s@%s" % (JETSON_USER, link["ip"]), cmd],
            capture_output=True,
            timeout=timeout,
        )
        return out.stdout.decode(errors="replace")
    except Exception:
        return ""

def ssh(cmd, timeout=SSH_TIMEOUT):
    """Run a command on whichever path is currently active."""
    link = state_get("link")[0]
    if link is None:
        return ""
    return ssh_via(link, cmd, timeout)

def ssh_run(cmd, timeout=SSH_TIMEOUT):
    """Like ssh(), but reports whether the command actually succeeded.

    The pollers only want stdout and treat every failure as "no reading", which
    is right for them. A button a person just pressed has to be able to say why
    nothing happened, so this one keeps the exit status and stderr.
    """
    link = state_get("link")[0]
    if link is None:
        return False, "jetson offline"

    try:
        out = subprocess.run(
            ["ssh"] + ssh_opts(link) + ["%s@%s" % (JETSON_USER, link["ip"]), cmd],
            capture_output=True,
            timeout=timeout,
        )
    except Exception as e:
        return False, str(e)[:200]

    if out.returncode == 0:
        return True, ""

    text = (out.stderr.decode(errors="replace").strip()
            or out.stdout.decode(errors="replace").strip())
    return False, text[:200] or ("exit %d" % out.returncode)

# ============================
#  PI TEMP & IP
# ============================

def get_pi_temp():
    try:
        out = subprocess.run(["vcgencmd", "measure_temp"], capture_output=True, timeout=4)
        return float(out.stdout.decode().split("=")[1].split("'")[0])
    except Exception:
        return None

def get_pi_ip():
    try:
        out = subprocess.run(["hostname", "-I"], capture_output=True, timeout=4)
        return out.stdout.decode().strip().split()[0]
    except Exception:
        return "N/A"

def poll_pi():
    while True:
        state_set(pi_temp=get_pi_temp(), pi_ip=get_pi_ip())
        time.sleep(PI_INTERVAL)

# ============================
#  LINK SELECTION (cable, falling back to wifi)
# ============================

# Set by a poller that has just failed, to make the link thread re-probe now
# instead of waiting out its interval - this is what makes a pulled cable fail
# over within a couple of seconds rather than up to thirty.
RELINK = threading.Event()

def reachable(ip):
    try:
        out = subprocess.run(["ping", "-c", "1", "-W", "1", ip],
                             capture_output=True, timeout=5)
        return out.returncode == 0
    except Exception:
        return False

def poll_link():
    while True:
        RELINK.clear()

        chosen = None
        for link in LINKS:
            if reachable(link["ip"]):
                chosen = link
                break

        previous = state_get("link")[0]
        if previous is not chosen:
            if previous is not None:
                close_control_master(previous)
            print("jetson link:", chosen["name"] if chosen else "none")

        state_set(link=chosen, jetson_online=chosen is not None)

        # Probe calmly while a path is healthy, eagerly while nothing answers.
        RELINK.wait(LINK_INTERVAL if chosen else LINK_RETRY_INTERVAL)

# ============================
#  TEGRASTATS PARSING
# ============================

def parse_tegrastats(ts):
    """Pull temperatures and VDD_IN power out of one tegrastats line."""
    temps = {"cpu": None, "gpu": None, "soc0": None, "soc1": None, "soc2": None}
    power = None

    for part in ts.replace("/", " ").split():
        for key in temps:
            prefix = key + "@"
            if part.startswith(prefix) and part.endswith("C"):
                try:
                    temps[key] = float(part[len(prefix):-1])
                except ValueError:
                    pass

    parts = ts.split()
    for i, part in enumerate(parts):
        if part == "VDD_IN" and i + 1 < len(parts):
            try:
                power = float(parts[i + 1].split("mW")[0]) / 1000.0
            except ValueError:
                power = None

    return temps, power

# tegrastats writes the 3D-engine load either as "GR3D_FREQ 63%" or, on some
# L4T versions, as "GR3D_FREQ 63%@[1300]" with the clock appended. Matching the
# digits before the '%' handles both - a plain split+int() chokes on the second
# form and silently reports 0.
GR3D_RE = re.compile(r"GR3D_FREQ\s+(\d+)%")

def get_gpu_load(ts):
    m = GR3D_RE.search(ts)
    return int(m.group(1)) if m else 0

# The same tegrastats line already carries the swap figures, so the swap gauge
# costs no extra SSH round-trip:  "SWAP 512/16384MB (cached 48MB)".
# 'cached' is the part of swapped-out data still held compressed in RAM (zram),
# which is how a default Jetson swap setup is configured.
SWAP_RE = re.compile(r"SWAP\s+(\d+)/(\d+)MB(?:\s*\(cached\s+(\d+)MB\))?")

def parse_swap(ts):
    """Return (used_mb, total_mb, cached_mb) from a tegrastats line."""
    m = SWAP_RE.search(ts)
    if not m:
        return None, None, None

    cached = int(m.group(3)) if m.group(3) is not None else None
    return int(m.group(1)), int(m.group(2)), cached

def get_cpu_load():
    """Two /proc/stat samples over SSH, 0.2 s apart -> busy percentage."""
    t1 = ssh("cat /proc/stat")
    time.sleep(0.2)
    t2 = ssh("cat /proc/stat")

    def parse(line):
        return list(map(int, line.split()[1:]))

    try:
        l1 = parse(t1.splitlines()[0])
        l2 = parse(t2.splitlines()[0])
    except (IndexError, ValueError):
        return None

    idle_delta = l2[3] - l1[3]
    total_delta = sum(l2) - sum(l1)

    if total_delta <= 0:
        return None

    return int(100 * (1 - idle_delta / total_delta))

def get_nvme_temp():
    text = ssh("sudo nvme smart-log /dev/nvme0n1")
    for line in text.splitlines():
        if "temperature" in line.lower():
            try:
                return float(line.split(":")[1].split("°C")[0].strip())
            except (IndexError, ValueError):
                return None
    return None

def poll_jetson():
    nvme = None
    nvme_last = 0.0
    ssh_failures = 0

    while True:
        enabled = settings_get("jetson_enabled")[0]
        online = state_get("jetson_online")[0]

        if not (enabled and online):
            clear_jetson_state()
            nvme = None
            nvme_last = 0.0
            time.sleep(JETSON_INTERVAL)
            continue

        # oled_proxy already has a tegrastats process running and publishes the
        # same numbers over HTTP. While that feed is current there is nothing
        # for SSH to do, so we skip the whole round rather than spawn processes
        # on the Jetson to re-read what we were just handed.
        if stats_readings_fresh():
            ssh_failures = 0
            nvme_last = 0.0
            time.sleep(JETSON_INTERVAL)
            continue

        try:
            ts = ssh("timeout 2 /usr/bin/tegrastats")

            if ts:
                ssh_failures = 0
                temps, power = parse_tegrastats(ts)
                gpu_load = get_gpu_load(ts)
                swap_used, swap_total, swap_cached = parse_swap(ts)
                cpu_load = get_cpu_load()

                now = time.time()
                if now - nvme_last >= NVME_INTERVAL:
                    nvme = get_nvme_temp()
                    nvme_last = now

                state_set(
                    cpu=temps["cpu"],
                    gpu=temps["gpu"],
                    soc0=temps["soc0"],
                    soc1=temps["soc1"],
                    soc2=temps["soc2"],
                    power=power,
                    gpu_load=gpu_load,
                    cpu_load=cpu_load,
                    nvme=nvme,
                    swap_used_mb=swap_used,
                    swap_total_mb=swap_total,
                    swap_cached_mb=swap_cached,
                    source="ssh",
                    source_ts=time.time(),
                )
            else:
                clear_jetson_state()
                # SSH answering with nothing on a path that pinged fine is the
                # signal that the path has gone bad. Two in a row rather than
                # one, so a single hiccup doesn't churn the link.
                ssh_failures += 1
                if ssh_failures >= 2:
                    ssh_failures = 0
                    RELINK.set()
        except Exception as e:
            print("jetson poll error:", e)

        time.sleep(JETSON_INTERVAL)

# ============================
#  OLLAMA STATUS (ollama ps over SSH)
# ============================

OLLAMA_PS_HEADERS = ("NAME", "ID", "SIZE", "PROCESSOR", "CONTEXT", "UNTIL")

def parse_ollama_ps(text):
    """Split every `ollama ps` row by the column offsets in its header.

    Splitting on whitespace does not survive this table: SIZE is "10 GB",
    PROCESSOR is "100% GPU" or "48%/52% CPU/GPU", and UNTIL is a whole phrase.
    Taking the offsets from the header also means a column that a given Ollama
    version does not emit simply comes back missing rather than shifting every
    later field one to the left.
    """
    lines = [l for l in text.splitlines() if l.strip()]
    if len(lines) < 2:
        return []

    header = lines[0]
    found = sorted((header.find(h), h) for h in OLLAMA_PS_HEADERS
                   if header.find(h) >= 0)
    if not found:
        return []

    rows = []
    for row in lines[1:]:
        entry = {}
        for i, (start, name) in enumerate(found):
            end = found[i + 1][0] if i + 1 < len(found) else len(row)
            entry[name.lower()] = row[start:end].strip()
        if entry.get("name"):
            rows.append(entry)
    return rows

def models_from_ps(rows):
    """Shape `ollama ps` rows like the /stats entries.

    The CLI has no VRAM column and prints an already-formatted size, so those
    come back as None and a string respectively - the table renders them as
    given and leaves vram blank, which is the honest thing to show.
    """
    return [{
        "name": r.get("name"),
        "size_text": r.get("size"),
        "size": None,
        "size_vram": None,
        "processor": r.get("processor") or "-",
        "context_length": r.get("context"),
        "expires_text": r.get("until"),
        "expires_in_s": None,
    } for r in rows]

def poll_ollama():
    while True:
        enabled = settings_get("jetson_enabled")[0]
        online = state_get("jetson_online")[0]

        if not (enabled and online):
            state_set(models=[], models_ts=0.0)
            time.sleep(OLLAMA_INTERVAL)
            continue

        # /stats carries the same information, straight from /api/ps and with a
        # VRAM figure the CLI does not print. While that is arriving there is no
        # reason to open an SSH session for a worse copy of it.
        if stats_models_fresh():
            time.sleep(OLLAMA_INTERVAL)
            continue

        rows = parse_ollama_ps(ssh("ollama ps"))
        state_set(models=models_from_ps(rows), models_ts=time.time(),
                  models_source="ssh")
        time.sleep(OLLAMA_INTERVAL)

# ============================
#  JETSON OTOP STATS (oled_proxy.py :11436/stats)
# ============================

def stats_url(link):
    return "http://%s:%d/stats" % (link["ip"], STATS_PORT)

def poll_otop():
    while True:
        enabled = settings_get("jetson_enabled")[0]
        link = state_get("link")[0]

        if not (enabled and link):
            state_set(otop=None)
            time.sleep(OTOP_INTERVAL)
            continue

        data = None
        try:
            with urllib.request.urlopen(stats_url(link), timeout=2) as resp:
                if resp.status == 200:
                    payload = json.loads(resp.read().decode("utf-8"))
                    if isinstance(payload, dict):
                        data = payload
        except Exception:
            data = None   # oled_proxy not running / unreachable - panel shows n/a

        state_set(otop=data)
        adopt_stats_readings(data)
        time.sleep(OTOP_INTERVAL)

def adopt_stats_readings(data):
    """Take temperatures, power and swap from /stats when it publishes them.

    An older oled_proxy without these fields simply doesn't match here, so the
    SSH poller keeps working exactly as before - which is what makes it safe to
    upgrade the two machines one at a time.
    """
    if not data:
        return

    # Adopted independently of the sensor readings below - the two arrive from
    # the same payload but a proxy version could carry one without the other.
    models = data.get("models")
    if isinstance(models, list):
        state_set(models=models, models_ts=time.time(), models_source="stats")

    sys_stats = data.get("system") or {}
    temps = sys_stats.get("temps_c")
    if not isinstance(temps, dict):
        return

    state_set(
        cpu=temps.get("cpu"),
        gpu=temps.get("gpu"),
        soc0=temps.get("soc0"),
        soc1=temps.get("soc1"),
        soc2=temps.get("soc2"),
        nvme=sys_stats.get("nvme_c"),
        power=sys_stats.get("power_w"),
        swap_used_mb=sys_stats.get("swap_used_mb"),
        swap_total_mb=sys_stats.get("swap_total_mb"),
        swap_cached_mb=sys_stats.get("swap_cached_mb"),
        cpu_load=sys_stats.get("cpu_percent"),
        gpu_load=sys_stats.get("gpu_percent"),
        source="stats",
        source_ts=time.time(),
    )

# ============================
#  FAN LOGIC
# ============================

def auto_fan(temp):
    if temp is None:
        return 50          # no readings at all -> safe mid speed
    if temp > 70: return 100
    if temp > 60: return 85
    if temp > 50: return 70
    if temp > 40: return 50
    if temp > 32: return 25
    if temp > 25: return 15
    return 0

SENSOR_LABELS = {
    "highest": "highest",
    "pi": "pi cpu",
    "jetson_cpu": "jetson cpu",
    "jetson_gpu": "jetson gpu",
    "jetson_nvme": "jetson nvme",
}

def pick_control_temp():
    """Return (temperature, which-sensor-it-came-from) for the fan curve.

    The selected sensor wins when it has a reading; otherwise we fall back to
    the highest available temperature, so a dead sensor can never silently
    park the fans at 0%.
    """
    sensor = settings_get("auto_sensor")[0]
    enabled = settings_get("jetson_enabled")[0]

    with STATE_LOCK:
        candidates = {"pi": STATE["pi_temp"]}
        if enabled and STATE["jetson_online"]:
            candidates["jetson_cpu"] = STATE["cpu"]
            candidates["jetson_gpu"] = STATE["gpu"]
            candidates["jetson_nvme"] = STATE["nvme"]

    if sensor != "highest" and candidates.get(sensor) is not None:
        return candidates[sensor], sensor

    known = [(k, v) for k, v in candidates.items() if v is not None]
    if not known:
        return None, "none"

    key, val = max(known, key=lambda kv: kv[1])
    return val, key

def fan_loop():
    while True:
        try:
            temp, source = pick_control_temp()
            auto_mode, manual_duty = settings_get("auto_mode", "manual_duty")

            duty = auto_fan(temp) if auto_mode else manual_duty
            set_fan(duty)

            state_set(fan_duty=duty, control_temp=temp, control_source=source)
        except Exception as e:
            print("fan loop error:", e)

        time.sleep(FAN_INTERVAL)

# ============================
#  BENCHMARK - OLLAMA HTTP
# ============================

# One socket timeout covers every case where nothing arrives for a while: a cold
# model loading, and the prefill of a very large prompt. It is per read, not for
# the whole response, so a slow-but-alive stream never trips it.
#
# Generous on purpose. A 128k context test is ~315 000 characters, and the Orin
# sends nothing at all while it works through that prefill - a tighter limit
# would abort the run at exactly the setting worth testing. A genuinely wedged
# request is not left to sit it out: cancelling closes the socket immediately.
BENCH_TIMEOUT = 900
BENCH_MODELS_TTL = 30.0

class BenchError(Exception):
    """Something the user should read - shown verbatim in the UI."""

class BenchCancelled(Exception):
    pass

def http_error_text(err):
    """Pull Ollama's own message out of an error response.

    Its errors come back as {"error": "model 'x' not found"}, which is far more
    useful on the page than "HTTP 404".
    """
    try:
        body = err.read().decode("utf-8", "replace")
        payload = json.loads(body)
        if isinstance(payload, dict) and payload.get("error"):
            return str(payload["error"])
        return body.strip()[:300] or "HTTP %s" % err.code
    except Exception:
        return "HTTP %s" % getattr(err, "code", "?")

# Which port to try first, and what to fall back to.
#
# Inference goes through oled_proxy's TCP proxy on purpose: that is what makes a
# benchmark show up on the OLED and in the dashboard's token panel while it runs.
#
# Metadata must NOT. oled_proxy allocates a RequestStats and overwrites
# STATE["current"] for every connection it accepts (oled_proxy_v2.py:435-439),
# so a model-list fetch through the proxy would blank the live token count of a
# generation already in flight - and refreshing the model list is exactly the
# thing the benchmark page does while a run is going. Direct first, proxy only
# if Ollama on the Jetson binds loopback and refuses us.
BENCH_PORTS_INFER = ((OLLAMA_PROXY_PORT, "proxy"), (OLLAMA_DIRECT_PORT, "direct"))
BENCH_PORTS_META = ((OLLAMA_DIRECT_PORT, "direct"), (OLLAMA_PROXY_PORT, "proxy"))

def bench_open(path, payload=None, timeout=BENCH_TIMEOUT, ports=BENCH_PORTS_INFER,
               method=None):
    """Open a request against Ollama on the Jetson.

    Returns (response, upstream) and leaves the response open for the caller to
    stream and close.
    """
    link = state_get("link")[0]
    if link is None:
        raise BenchError("jetson offline")

    last = None
    for port, upstream in ports:
        req = urllib.request.Request("http://%s:%d%s" % (link["ip"], port, path),
                                     method=method)
        if payload is not None:
            req.data = json.dumps(payload).encode("utf-8")
            req.add_header("Content-Type", "application/json")

        try:
            return urllib.request.urlopen(req, timeout=timeout), upstream
        except urllib.error.HTTPError as e:
            # The port answered. A 404 here is Ollama refusing the request, not
            # a dead path, so there is nothing for the fallback to fix.
            raise BenchError(http_error_text(e))
        except Exception as e:
            last = e

    raise BenchError("ollama unreachable: %s" % last)

BENCH_MODELS_LOCK = threading.Lock()
BENCH_MODELS = {"ts": 0.0, "models": [], "upstream": None, "error": None}

def fetch_models():
    """The list of *downloaded* models, from /api/tags.

    Distinct from /api/ps, which the dashboard already shows: that one is only
    the models currently held in memory.
    """
    resp, upstream = bench_open("/api/tags", timeout=10, ports=BENCH_PORTS_META)
    try:
        payload = json.loads(resp.read().decode("utf-8"))
    finally:
        resp.close()

    models = []
    for m in payload.get("models") or []:
        details = m.get("details") or {}
        models.append({
            "name": m.get("name"),
            "size": m.get("size"),
            "parameter_size": details.get("parameter_size"),
            "quantization": details.get("quantization_level"),
            "family": details.get("family"),
        })

    models.sort(key=lambda m: (m["name"] or "").lower())
    return models, upstream

def cached_models(force=False):
    with BENCH_MODELS_LOCK:
        fresh = (time.time() - BENCH_MODELS["ts"]) < BENCH_MODELS_TTL
        if fresh and not force and BENCH_MODELS["models"]:
            return dict(BENCH_MODELS)

    try:
        models, upstream = fetch_models()
        entry = {"ts": time.time(), "models": models,
                 "upstream": upstream, "error": None}
    except BenchError as e:
        entry = {"ts": time.time(), "models": [],
                 "upstream": None, "error": str(e)}
    except Exception as e:
        entry = {"ts": time.time(), "models": [],
                 "upstream": None, "error": repr(e)}

    with BENCH_MODELS_LOCK:
        BENCH_MODELS.update(entry)
        return dict(BENCH_MODELS)

# ============================
#  BENCHMARK - PROMPTS
# ============================

BENCH_DEFAULT_TEMP = 0.7
BENCH_DEFAULT_CTX = 4096

# How much of the context window the haystack fills, and the rough characters
# per token used to get there. The rest is headroom for the chat template, the
# answer, and the fact that a tokenizer never gives exactly four characters.
HAYSTACK_FILL = 0.6
HAYSTACK_CHARS_PER_TOKEN = 4

HAYSTACK_CODEWORDS = ("tiger", "falcon", "cobalt", "meridian", "harbor",
                      "lantern", "quartz", "vector", "juniper", "onyx")

HAYSTACK_FILLER = (
    "routine telemetry sample, all nominal.",
    "intake fan holding duty, no action taken.",
    "nvme scrub finished without reallocated sectors.",
    "link probe answered on the primary path.",
    "power draw within the expected envelope.",
    "no thermal events since the last rotation.",
    "scheduled snapshot completed, checksum matched.",
    "operator on shift acknowledged the summary.",
)

def haystack_ctx(slots):
    """Which context window the haystack is sized against.

    With per-slot settings the two models can ask for different windows, but
    they must still be handed identical text or the comparison means nothing.
    Sizing against the largest is what makes "same model at 8192 vs 2048" the
    interesting experiment: the small window truncates the prompt and loses the
    needle, which is exactly the failure the test exists to show.
    """
    known = [s["options"]["num_ctx"] for s in slots
             if s["options"].get("num_ctx")]
    return max(known) if known else BENCH_DEFAULT_CTX

def haystack_prompt(num_ctx):
    """Build a needle-in-a-haystack prompt scaled to the context window.

    The point is to make num_ctx actually cost something: at 32k the prompt is
    tens of thousands of tokens the model has to read before it can answer. The
    code is randomised per run so a model cannot be right by having seen the
    previous one, and the needle sits deep in the log rather than at either end,
    where a model that only really reads the head or the tail would still find it.

    Returns (prompt, code) - the code is the answer key.
    """
    ctx = num_ctx or BENCH_DEFAULT_CTX
    target = int(ctx * HAYSTACK_CHARS_PER_TOKEN * HAYSTACK_FILL)

    code = "%s-%d" % (random.choice(HAYSTACK_CODEWORDS).upper(),
                      random.randint(1000, 9999))

    header = ("Below is a maintenance log from a server rack. Read all of it,\n"
              "then answer the question at the end.\n\n")
    question = ("\nWhat is the maintenance code for rack B? "
                "Answer with the code only, nothing else.")

    budget = max(0, target - len(header) - len(question))
    lines = []
    used = 0
    while used < budget:
        text = HAYSTACK_FILLER[len(lines) % len(HAYSTACK_FILLER)]
        line = "Log line %04d: %s\n" % (len(lines), text)
        lines.append(line)
        used += len(line)

    if not lines:
        lines = ["Log line 0000: routine telemetry sample, all nominal.\n"]

    needle = int(len(lines) * 0.62)
    lines[needle] = ("Log line %04d: the maintenance code for rack B is %s.\n"
                     % (needle, code))

    return header + "".join(lines) + question, code

# What to paste under the answers when copying a run for review. Each one ends
# by asking for a verdict in the same two words the grade buttons use, so the
# reply can be clicked straight back into the log.
BENCH_REVIEW_DEFAULT = (
    "Jämför svaren mot prompten ovan. "
    "Avsluta med ett tydligt PASS eller FAIL för A respektive B."
)

BENCH_PROMPTS = {
    "code": {
        "label": "kod",
        "description": "en avgränsad kodningsuppgift med kända kantfall",
        "review": (
            "Bedöm korrektheten först - löser koden faktiskt uppgiften? - och "
            "därefter om de fyra kantfall som efterfrågas hanteras. Bortse "
            "från stilskillnader.\n\n"
            "Avsluta med ett tydligt PASS eller FAIL för A respektive B."
        ),
        "text": (
            "Write a Python function `merge_intervals(intervals)` that merges "
            "overlapping closed intervals and returns them sorted by start.\n\n"
            "Handle these cases: empty input, a single interval, fully nested "
            "intervals, and intervals that touch at exactly one endpoint.\n\n"
            "Then give three assert-based tests. Code only, no prose."
        ),
    },
    "chat": {
        "label": "chatt",
        "description": "vanlig prosa - kvalitet och hastighet",
        "review": (
            "Bedöm sakligheten först: är förklaringen fysikaliskt korrekt? "
            "Därefter om den är begriplig för en tolvåring och följer "
            "formatkraven - två korta stycken, ingen punktlista, inga "
            "formler.\n\n"
            "Avsluta med ett tydligt PASS eller FAIL för A respektive B."
        ),
        "text": (
            "Explain to a curious 12-year-old why the sky is blue but sunsets "
            "are red. Two short paragraphs, plain language, no bullet points "
            "and no equations."
        ),
    },
    "context": {
        "label": "context-test",
        "description": "needle-in-a-haystack, skalad efter num_ctx",
        "review": (
            "Modellerna fick en lång maskinlogg med en underhållskod gömd i "
            "sig, och skulle svara med enbart koden. Rätt kod står under "
            "Facit ovan. Bedöm om svaret innehåller rätt kod, och om "
            "instruktionen att svara med enbart koden följdes.\n\n"
            "Avsluta med ett tydligt PASS eller FAIL för A respektive B."
        ),
        # Generated per run, so there is no fixed text to hand the page.
        "text": None,
        "generated": True,
        "chars_per_ctx": HAYSTACK_CHARS_PER_TOKEN * HAYSTACK_FILL,
    },
    "visual": {
        "label": "visuellt",
        "description": "modellen ritar en SVG - bedöms med ögat",
        "review": (
            "Svaren är SVG-kod som ska föreställa ett hus. Läs koordinaterna "
            "och avgör hur ritningen faktiskt ser ut: sitter taket ovanpå "
            "kroppen eller genom den, ligger fönstren innanför väggarna, står "
            "dörren på marken, finns skorstenen och sitter den på taket?\n\n"
            "Avsluta med ett tydligt PASS eller FAIL för A respektive B."
        ),
        # A drawing task, because a wrong house is obvious to anyone and a
        # wrong sorting function is not. Deliberately easy - every listed part
        # is a single primitive - so that what it measures is whether the model
        # can place them sensibly relative to each other: roof on top of the
        # body rather than through it, windows inside the walls, door on the
        # ground. Small models fail that, and you can see it at a glance.
        "svg": True,
        "text": (
            "Draw a simple house as a single self-contained SVG.\n\n"
            "Include a square body, a triangular roof sitting on top of it, a "
            "door, two windows, and a chimney. Plain shapes and flat colours "
            "are fine.\n\n"
            "Output only the SVG, starting with <svg and ending with </svg>. "
            "No markdown fences, no explanation."
        ),
    },
}

# ============================
#  BENCHMARK - JOB
# ============================

BENCH_PREVIEW_CHARS = 400
BENCH_PUSH_INTERVAL = 0.25   # how often partial output is published to /bench/state

BENCH_LOCK = threading.Lock()
BENCH_CANCEL = threading.Event()

# The response currently being streamed, kept outside BENCH because BENCH is
# serialised straight to JSON. Cancelling closes it from the request thread:
# while tokens are flowing the worker notices the flag within one token, but
# while a cold model loads it is parked inside a read that no flag can reach,
# and closing the socket under it is what actually stops that. The worker turns
# the resulting error into a cancelled slot. BENCH_TIMEOUT is the backstop if a
# platform ever declines to unblock the read.
BENCH_STREAM_LOCK = threading.Lock()
BENCH_STREAM = {"resp": None}

BENCH = {
    "state": "idle",          # idle | running | done | error | cancelled
    "run_id": None,
    "started": 0.0,
    "finished": 0.0,
    "prompt_key": None,
    "prompt_chars": 0,
    "prompt_preview": "",
    # The full prompt, so the page can build a paste-ready review block without
    # a second round trip (the clipboard write has to stay inside the click).
    # None for the context test - a 300 000 character haystack is no use in a
    # chat window, so that one is copied as preview + answer key instead.
    "prompt": None,
    "needle": None,           # answer key for the context test
    "upstream": None,         # proxy | direct
    "current": 0,
    "entries": [],
}

def bench_entry(model, options):
    # Settings live per slot, not per run: comparing one model against itself
    # at two context sizes is a benchmark worth having, and it is the only way
    # to see what a window costs on this hardware.
    return {
        "model": model,
        "options": options,
        "status": "pending",   # pending | running | done | error | cancelled
        "text": "",
        "error": None,
        "metrics": {},
        # Two verdicts, deliberately kept apart. "pass" is measured - the
        # needle was in the answer or it wasn't. "grade" is what a human
        # decided afterwards. Merging them into one field would make the log
        # unable to tell what was checked from what was judged.
        "pass": None,
        "grade": None,         # None | "pass" | "fail"
        "graded_at": None,
    }

def bench_set(**kwargs):
    with BENCH_LOCK:
        BENCH.update(kwargs)

def bench_entry_set(index, **kwargs):
    with BENCH_LOCK:
        if 0 <= index < len(BENCH["entries"]):
            BENCH["entries"][index].update(kwargs)

def ns_to_s(value):
    return round(value / 1e9, 3) if isinstance(value, (int, float)) else None

def bench_metrics(final, ttft, wall):
    """Turn Ollama's done-object into the figures the table shows.

    Ollama's own counters are authoritative for everything except TTFT, which
    only the caller can see. tok/s is deliberately eval_count/eval_duration -
    the model's generation rate with loading and network kept out of it - and
    load_s sits next to TTFT so a slow first token has a visible explanation.
    """
    final = final or {}
    eval_count = final.get("eval_count")
    eval_s = ns_to_s(final.get("eval_duration"))
    prompt_count = final.get("prompt_eval_count")
    prompt_s = ns_to_s(final.get("prompt_eval_duration"))

    return {
        "ttft_s": round(ttft, 3) if ttft is not None else None,
        "wall_s": round(wall, 3),
        "tok_s": round(eval_count / eval_s, 2) if eval_count and eval_s else None,
        "prompt_tok_s": (round(prompt_count / prompt_s, 2)
                         if prompt_count and prompt_s else None),
        "eval_count": eval_count,
        "prompt_eval_count": prompt_count,
        "load_s": ns_to_s(final.get("load_duration")),
        "prompt_eval_s": prompt_s,
        "eval_s": eval_s,
        "total_s": ns_to_s(final.get("total_duration")),
    }

def run_one(index, model, prompt, options, needle):
    """Stream one model to completion, publishing partial output as it arrives."""
    payload = {
        "model": model,
        "messages": [{"role": "user", "content": prompt}],
        "stream": True,
        "options": {k: v for k, v in options.items() if v is not None},
    }

    bench_entry_set(index, status="running", text="", error=None,
                    metrics={}, **{"pass": None})

    started = time.time()
    resp, upstream = bench_open("/api/chat", payload)
    bench_set(upstream=upstream)

    with BENCH_STREAM_LOCK:
        BENCH_STREAM["resp"] = resp

    chunks = []
    ttft = None
    final = None
    pushed = 0.0

    try:
        # Iterating the response yields one line at a time, which is exactly how
        # Ollama streams. Reading it whole would work but would throw away the
        # live output and the time-to-first-token measurement with it.
        for raw in resp:
            if BENCH_CANCEL.is_set():
                raise BenchCancelled()

            line = raw.strip()
            if not line:
                continue

            try:
                obj = json.loads(line.decode("utf-8", "replace"))
            except ValueError:
                continue

            if obj.get("error"):
                raise BenchError(str(obj["error"]))

            piece = (obj.get("message") or {}).get("content") or ""
            if piece:
                if ttft is None:
                    ttft = time.time() - started
                chunks.append(piece)

                # Joining on every token would be quadratic and would take the
                # lock hundreds of times a second for no visible gain.
                now = time.time()
                if now - pushed >= BENCH_PUSH_INTERVAL:
                    pushed = now
                    # A running estimate so the page has a rate to show before
                    # the model finishes. One streamed chunk is counted as one
                    # token, the same assumption oled_proxy makes; the done
                    # object replaces all of this with Ollama's own eval_count.
                    elapsed = now - started - (ttft or 0)
                    bench_entry_set(index, text="".join(chunks), metrics={
                        "eval_count": len(chunks),
                        "tok_s": (round(len(chunks) / elapsed, 2)
                                  if elapsed > 0.2 else None),
                        "ttft_s": round(ttft, 3),
                        "live": True,
                    })

            if obj.get("done"):
                final = obj
    except Exception:
        # A cancel closing the socket surfaces here as an OSError/ValueError
        # rather than as the flag - same outcome, so let the worker see it as
        # the cancellation it is.
        if BENCH_CANCEL.is_set():
            raise BenchCancelled()
        raise
    finally:
        with BENCH_STREAM_LOCK:
            BENCH_STREAM["resp"] = None
        try:
            resp.close()
        except Exception:
            pass

    text = "".join(chunks)
    passed = (needle.lower() in text.lower()) if needle else None

    bench_entry_set(index, status="done", text=text,
                    metrics=bench_metrics(final, ttft, time.time() - started),
                    **{"pass": passed})

def bench_worker(slots, prompt, needle):
    """Run the models one after another. Never raises - the page shows failures."""
    for i, slot in enumerate(slots):
        if BENCH_CANCEL.is_set():
            bench_entry_set(i, status="cancelled")
            continue

        bench_set(current=i)
        try:
            run_one(i, slot["model"], prompt, slot["options"], needle)
        except BenchCancelled:
            bench_entry_set(i, status="cancelled")
        except BenchError as e:
            bench_entry_set(i, status="error", error=str(e))
        except Exception as e:
            bench_entry_set(i, status="error", error=repr(e))

    with BENCH_LOCK:
        statuses = [e["status"] for e in BENCH["entries"]]
        if "cancelled" in statuses:
            outcome = "cancelled"
        elif statuses and all(s == "error" for s in statuses):
            outcome = "error"
        else:
            outcome = "done"
        BENCH.update(state=outcome, finished=time.time())
        snapshot = bench_snapshot_locked()

    bench_history_add(snapshot)

def bench_snapshot_locked():
    """A deep-enough copy of the current run. Caller holds BENCH_LOCK."""
    snap = dict(BENCH)
    snap["entries"] = [dict(e, metrics=dict(e["metrics"]),
                            options=dict(e["options"]))
                       for e in BENCH["entries"]]
    return snap

# ============================
#  BENCHMARK - HISTORY FILE
# ============================

# Next to the script by default. Under a hardened systemd unit the directory
# must be listed in ReadWritePaths= or this write fails - the run still
# completes and the page still shows it, only the history is lost.
BENCH_HISTORY_PATH = os.environ.get(
    "LABRAX_BENCH_HISTORY",
    os.path.join(os.path.dirname(os.path.abspath(__file__)), "bench_history.json"))
BENCH_HISTORY_MAX = 100
# Roomy enough that a drawing survives: a truncated SVG has no closing tag and
# would not render when the run is opened again from the history.
BENCH_TEXT_CAP = 8000

BENCH_HISTORY_LOCK = threading.Lock()

def bench_history_load():
    try:
        with open(BENCH_HISTORY_PATH, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        if isinstance(data, list):
            return data[-BENCH_HISTORY_MAX:]
    except FileNotFoundError:
        pass
    except Exception as e:
        # A truncated or hand-edited file must not stop the fan controller from
        # starting. Losing the history is the acceptable outcome here.
        print("bench history unreadable:", e)
    return []

BENCH_HISTORY = bench_history_load()

def bench_history_write(history):
    directory = os.path.dirname(BENCH_HISTORY_PATH) or "."
    tmp = None
    try:
        fd, tmp = tempfile.mkstemp(dir=directory, prefix=".bench_history-",
                                   suffix=".json")
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(history, fh)
        # Replace rather than truncate-and-write: a power cut mid-write leaves
        # the previous file intact instead of an unparseable one.
        os.replace(tmp, BENCH_HISTORY_PATH)
        tmp = None
    except Exception as e:
        print("bench history write failed:", e)
    finally:
        if tmp:
            try:
                os.unlink(tmp)
            except OSError:
                pass

def bench_history_add(snapshot):
    record = {
        "run_id": snapshot["run_id"],
        "ts": snapshot.get("finished") or time.time(),
        "state": snapshot["state"],
        "prompt_key": snapshot["prompt_key"],
        "prompt_chars": snapshot["prompt_chars"],
        "prompt_preview": snapshot["prompt_preview"],
        "needle": snapshot["needle"],
        "prompt": snapshot["prompt"],
        "entries": [{
            "model": e["model"],
            "options": e["options"],
            "status": e["status"],
            "error": e["error"],
            "metrics": e["metrics"],
            "pass": e["pass"],
            "grade": e["grade"],
            "graded_at": e["graded_at"],
            "text": e["text"][:BENCH_TEXT_CAP],
        } for e in snapshot["entries"]],
    }

    with BENCH_HISTORY_LOCK:
        BENCH_HISTORY.append(record)
        del BENCH_HISTORY[:-BENCH_HISTORY_MAX]
        bench_history_write(BENCH_HISTORY)

# ============================
#  FLASK APP
# ============================

app = Flask(__name__)

@app.route("/")
def index():
    return render_template("index_v5.html")

# The bridge polls /data every 10s anyway, so it identifies itself on the way
# past rather than needing an endpoint of its own. It also reports whether its
# MQTT session is up, which is the difference between "the process is running"
# and "the Home Assistant integration is actually working".
BRIDGE_TIMEOUT = 30.0

@app.route("/data")
def data():
    if request.args.get("client") == "ha_bridge":
        state_set(bridge_seen=time.time(),
                  bridge_mqtt=request.args.get("mqtt") == "1")

    with STATE_LOCK:
        s = dict(STATE)
    auto_mode, manual_duty, auto_sensor, jetson_enabled = settings_get(
        "auto_mode", "manual_duty", "auto_sensor", "jetson_enabled")

    return jsonify({
        "pi": {
            "temp": s["pi_temp"],
            "ip": s["pi_ip"],
            # Changes only when this process is new, which is how the page
            # confirms a restart actually happened.
            "started": STARTED,
        },
        "jetson": {
            "ip": s["link"]["ip"] if s["link"] else None,
            "link": s["link"]["name"] if s["link"] else None,
            "link_fallback": bool(s["link"]) and s["link"] is not LINKS[0],
            "control_master": bool(s["link"]) and s["link"]["control_master"],
            "online": s["jetson_online"],
            "enabled": jetson_enabled,
            "cpu": s["cpu"],
            "gpu": s["gpu"],
            "nvme": s["nvme"],
            "soc0": s["soc0"],
            "soc1": s["soc1"],
            "soc2": s["soc2"],
            "power": s["power"],
            "cpu_load": s["cpu_load"],
            "gpu_load": s["gpu_load"],
            "swap_used_mb": s["swap_used_mb"],
            "swap_total_mb": s["swap_total_mb"],
            "swap_cached_mb": s["swap_cached_mb"],
            "source": s["source"],
        },
        # The full list drives the dashboard's table; the summary keeps the
        # existing Home Assistant sensors reading a stable shape.
        "models": s["models"],
        "models_source": s["models_source"],
        # The name stays readable text so "No model running" shows up as a
        # reading; the derived figures go null so their sensors report
        # unavailable rather than inventing a context window out of nothing.
        "ollama": {
            "model": (s["models"][0]["name"] if s["models"] else "No model running"),
            "ctx": (s["models"][0].get("context_length") if s["models"] else None),
            "processor": (s["models"][0].get("processor") if s["models"] else None),
        },
        "bridge": {
            "online": (time.time() - s["bridge_seen"]) < BRIDGE_TIMEOUT,
            "mqtt": s["bridge_mqtt"],
        },
        "otop": s["otop"],
        "fan": {
            "duty": s["fan_duty"],
            "mode": "AUTO" if auto_mode else "MANUAL",
            "manual_duty": manual_duty,
            "sensor": auto_sensor,
            "control_temp": s["control_temp"],
            "control_source": SENSOR_LABELS.get(s["control_source"], s["control_source"]),
        },
    })

@app.route("/set_mode/<mode>")
def set_mode(mode):
    with SETTINGS_LOCK:
        SETTINGS["auto_mode"] = (mode.upper() == "AUTO")
    return "OK"

@app.route("/set_duty/<val>")
def set_duty(val):
    try:
        duty = max(0, min(100, int(val)))
    except ValueError:
        return "bad duty", 400

    with SETTINGS_LOCK:
        SETTINGS["manual_duty"] = duty
    return "OK"

@app.route("/set_sensor/<sensor>")
def set_sensor(sensor):
    if sensor not in SENSOR_LABELS:
        return "bad sensor", 400

    with SETTINGS_LOCK:
        SETTINGS["auto_sensor"] = sensor
    return "OK"

@app.route("/toggle_jetson/<state>")
def toggle_jetson(state):
    with SETTINGS_LOCK:
        SETTINGS["jetson_enabled"] = (state.lower() == "on")
    return "OK"

# ============================
#  SERVICE RESTART
# ============================

# Long enough for the HTTP response to reach the browser before systemd stops
# the process that produced it.
RESTART_DELAY = 0.6

def restart_jetson():
    """Restart oled_proxy over SSH. Returns (http_status, message)."""
    with BENCH_LOCK:
        benchmarking = BENCH["state"] == "running"

    # oled_proxy fronts Ollama on 11435, so restarting it drops whatever is
    # generating. Refusing is better than silently corrupting a run that is
    # already going - cancel it first, which works even when it is wedged.
    if benchmarking:
        return 409, "en benchmark-körning pågår – avbryt den först"

    ok, message = ssh_run("sudo -n systemctl restart %s" % JETSON_SERVICE)
    if ok:
        return 200, ""

    return 502, message or "omstarten misslyckades"

@app.route("/restart/<target>", methods=["POST"])
def restart_route(target):
    if target == "jetson":
        status, message = restart_jetson()
        return ("OK", 200) if status == 200 else (jsonify({"error": message}), status)

    if target != "pi":
        return jsonify({"error": "okänt mål"}), 404

    # Restarting our own unit kills this process, so there is no way to report
    # the outcome in this response - answer first, pull the trigger a moment
    # later, and let the page watch pi.started to see whether it came back.
    def go():
        time.sleep(RESTART_DELAY)
        try:
            subprocess.run(["sudo", "-n", "systemctl", "restart",
                            "--no-block", PI_SERVICE], timeout=10)
        except Exception as e:
            print("pi restart failed:", e)

    threading.Thread(target=go, daemon=True).start()
    return "OK"

# ============================
#  DESKBUDDY + LED-RING (oled_proxy :11436/face_config, /led_config)
# ============================

# The face thresholds live on the Jetson, next to the render loop that reads
# them, and oled_proxy validates every value it is handed. This end is a pass
# through on purpose: duplicating the ranges here would give two places to
# update and one of them would eventually be wrong. What the Pi adds is a
# same-origin route, so the page never has to reach a second host - and does
# not care which link the Jetson is currently answering on.
FACE_TIMEOUT = 4.0

def proxy_config_url(link, name):
    return "http://%s:%d/%s" % (link["ip"], STATS_PORT, name)

def proxy_config_call(name, payload=None):
    """GET a config off the Jetson, or POST changes to it. -> (status, body)."""
    link = state_get("link")[0]
    if link is None:
        return 503, {"error": "jetson offline"}

    req = urllib.request.Request(proxy_config_url(link, name))
    if payload is not None:
        req.data = json.dumps(payload).encode("utf-8")
        req.add_header("Content-Type", "application/json")

    try:
        with urllib.request.urlopen(req, timeout=FACE_TIMEOUT) as resp:
            return 200, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        return e.code, {"error": http_error_text(e)}
    except Exception as e:
        # An oled_proxy too old to have the endpoint lands here as a 404 above;
        # this is the one that is genuinely not answering.
        return 502, {"error": "oled_proxy svarar inte (%s)" % str(e)[:120]}

def config_route(name):
    payload = None
    if request.method == "POST":
        payload = request.get_json(silent=True)
        if not isinstance(payload, dict):
            return jsonify({"error": "ogiltig json"}), 400

    status, body = proxy_config_call(name, payload)
    return jsonify(body), status

@app.route("/face_config", methods=["GET", "POST"])
def face_config_route():
    return config_route("face_config")

# The ceiling ring's settings live on the Jetson next to the render loop for
# exactly the same reasons the face's do, so this is the same pass-through with
# a different path. The Pi validates neither - oled_proxy owns the ranges.
@app.route("/led_config", methods=["GET", "POST"])
def led_config_route():
    return config_route("led_config")

# ============================
#  OLLAMA UNLOAD
# ============================

# A generate with keep_alive 0 and no prompt is Ollama's own way of dropping a
# model - the same thing `ollama stop` does. Sent on the direct port for the
# reason BENCH_PORTS_META exists: going through the proxy would overwrite the
# live token counters with this throwaway request.
#
# Ollama serialises work per model, so if something is generating right now the
# unload queues behind it rather than cutting it off. That is also why the
# timeout is generous: waiting is the normal case, not a fault.
UNLOAD_TIMEOUT = 60

def unload_model(name):
    resp, upstream = bench_open("/api/generate",
                                {"model": name, "keep_alive": 0},
                                timeout=UNLOAD_TIMEOUT, ports=BENCH_PORTS_META)
    try:
        resp.read()
    finally:
        resp.close()
    return upstream

@app.route("/ollama/unload", methods=["POST"])
def ollama_unload_route():
    with BENCH_LOCK:
        if BENCH["state"] == "running":
            return jsonify({"error": "en benchmark-körning pågår"}), 409

    body = request.get_json(silent=True) or {}
    wanted = str(body.get("model") or "").strip()

    loaded = [m.get("name") for m in state_get("models")[0] if m.get("name")]
    targets = [wanted] if wanted else loaded
    if not targets:
        return jsonify({"error": "ingen modell är laddad"}), 409

    unloaded, failed = [], None
    for name in targets:
        try:
            unload_model(name)
            unloaded.append(name)
        except BenchError as e:
            failed = str(e)
            break
        except Exception as e:
            failed = repr(e)
            break

    # The model list is polled, so it still shows what was just dropped for up
    # to a second. Saying which names went is what makes the button feel like
    # it did something before the table catches up.
    return jsonify({"unloaded": unloaded, "error": failed})

# ============================
#  BENCHMARK ROUTES
# ============================

# The generated context prompt is built on the Pi, so nothing this large should
# ever arrive from the page - the cap is there to keep a stray paste from
# turning into a twenty-minute prefill.
BENCH_PROMPT_MAX = 20000

# These are the first POST endpoints in the app; the fan controls stayed GET
# because they carry one value each. A prompt does not fit in a URL.
@app.route("/bench/models")
def bench_models_route():
    entry = cached_models(force=request.args.get("refresh") == "1")
    loaded = state_get("models")[0]

    # A failed fetch is a normal state for this page, not an HTTP-level error -
    # the Jetson being off is Tuesday. 200 with an error string keeps the JS to
    # one branch, the same shape /data uses for missing readings.
    return jsonify({
        "models": entry["models"],
        "upstream": entry["upstream"],
        "loaded": loaded[0]["name"] if loaded else None,
        "error": entry["error"],
    })

@app.route("/bench/prompts")
def bench_prompts_route():
    return jsonify({
        "prompts": [dict(v, key=k) for k, v in BENCH_PROMPTS.items()],
        "default_temp": BENCH_DEFAULT_TEMP,
        "default_ctx": BENCH_DEFAULT_CTX,
        "default_review": BENCH_REVIEW_DEFAULT,
    })

def parse_slot(raw):
    """Validate one {model, num_ctx, temperature}. Raises BenchError on bad input."""
    if not isinstance(raw, dict):
        raise BenchError("ogiltig modellrad")

    model = str(raw.get("model") or "").strip()
    if not model or len(model) > 200:
        raise BenchError("ogiltigt modellnamn")

    num_ctx = raw.get("num_ctx")
    if num_ctx in (None, "", "default"):
        num_ctx = None
    else:
        try:
            num_ctx = max(512, min(131072, int(num_ctx)))
        except (TypeError, ValueError):
            raise BenchError("ogiltigt num_ctx")

    try:
        temperature = max(0.0, min(2.0, float(
            raw.get("temperature", BENCH_DEFAULT_TEMP))))
    except (TypeError, ValueError):
        raise BenchError("ogiltig temperature")

    return {"model": model,
            "options": {"num_ctx": num_ctx, "temperature": temperature}}

@app.route("/bench/run", methods=["POST"])
def bench_run_route():
    body = request.get_json(silent=True) or {}

    raw_slots = body.get("slots")
    if not isinstance(raw_slots, list) or not 1 <= len(raw_slots) <= 2:
        return jsonify({"error": "välj en eller två modeller"}), 400

    try:
        slots = [parse_slot(s) for s in raw_slots]
    except BenchError as e:
        return jsonify({"error": str(e)}), 400

    key = body.get("prompt_key")
    if key not in BENCH_PROMPTS:
        key = "custom"

    # Built once, before either model runs, so both are handed byte-identical
    # text - a head-to-head where the two sides got different haystacks would
    # compare nothing.
    needle = None
    if key == "context":
        prompt, needle = haystack_prompt(haystack_ctx(slots))
    else:
        prompt = (body.get("prompt") or "").strip()
        if not prompt:
            return jsonify({"error": "tom prompt"}), 400
        if len(prompt) > BENCH_PROMPT_MAX:
            return jsonify({"error": "prompten är för lång"}), 400

    if state_get("link")[0] is None or not settings_get("jetson_enabled")[0]:
        return jsonify({"error": "jetson offline"}), 503

    run_id = "%d-%04d" % (time.time(), random.randrange(10000))

    # Checked and claimed under one lock: two browsers pressing run at the same
    # moment must give one of them a 409, not two workers on one Jetson.
    with BENCH_LOCK:
        if BENCH["state"] == "running":
            return jsonify({"error": "en körning pågår redan"}), 409

        BENCH_CANCEL.clear()
        BENCH.update(
            state="running", run_id=run_id, started=time.time(), finished=0.0,
            prompt_key=key, prompt_chars=len(prompt),
            prompt_preview=prompt[:BENCH_PREVIEW_CHARS],
            # The haystack is far too large to carry on every poll, and useless
            # pasted into a chat - the preview and the answer key stand in.
            prompt=None if key == "context" else prompt,
            needle=needle, upstream=None, current=0,
            entries=[bench_entry(s["model"], s["options"]) for s in slots],
        )

    threading.Thread(target=bench_worker, args=(slots, prompt, needle),
                     daemon=True).start()

    return jsonify({"run_id": run_id})

@app.route("/bench/state")
def bench_state_route():
    with BENCH_LOCK:
        return jsonify(bench_snapshot_locked())

@app.route("/bench/cancel", methods=["POST"])
def bench_cancel_route():
    BENCH_CANCEL.set()

    with BENCH_STREAM_LOCK:
        resp = BENCH_STREAM["resp"]

    if resp is not None:
        try:
            resp.close()
        except Exception:
            pass

    return "OK"

@app.route("/bench/history")
def bench_history_route():
    try:
        limit = max(1, min(BENCH_HISTORY_MAX, int(request.args.get("limit", 25))))
    except (TypeError, ValueError):
        limit = 25

    with BENCH_HISTORY_LOCK:
        runs = BENCH_HISTORY[-limit:][::-1]     # newest first

    return jsonify({"runs": runs})

BENCH_GRADES = ("pass", "fail")

@app.route("/bench/grade", methods=["POST"])
def bench_grade_route():
    """Record a human verdict on one model's answer.

    Separate from the needle test's measured `pass`: this is what someone
    decided after reading the answer, and the log keeps both so it stays
    possible to tell one from the other.
    """
    body = request.get_json(silent=True) or {}

    grade = body.get("grade")
    if grade is not None and grade not in BENCH_GRADES:
        return jsonify({"error": "ogiltigt betyg"}), 400

    run_id = str(body.get("run_id") or "")
    try:
        index = int(body.get("index"))
    except (TypeError, ValueError):
        return jsonify({"error": "ogiltigt index"}), 400

    stamp = time.time() if grade else None

    # The live run and the saved record are two copies of the same thing, so
    # grading has to reach both or the page and the log disagree until reload.
    with BENCH_LOCK:
        if BENCH["run_id"] == run_id and 0 <= index < len(BENCH["entries"]):
            BENCH["entries"][index].update(grade=grade, graded_at=stamp)

    graded = False
    with BENCH_HISTORY_LOCK:
        for record in BENCH_HISTORY:
            if record.get("run_id") != run_id:
                continue
            entries = record.get("entries") or []
            if 0 <= index < len(entries):
                entries[index]["grade"] = grade
                entries[index]["graded_at"] = stamp
                graded = True
            break

        if graded:
            bench_history_write(BENCH_HISTORY)

    if not graded:
        return jsonify({"error": "körningen finns inte i historiken"}), 404

    return "OK"

@app.route("/bench/history/clear", methods=["POST"])
def bench_history_clear_route():
    with BENCH_HISTORY_LOCK:
        del BENCH_HISTORY[:]
        bench_history_write(BENCH_HISTORY)
    return "OK"

# ============================
#  MODELS - WHAT IS INSTALLED
# ============================

# Everything here goes to Ollama's direct port, for the reason BENCH_PORTS_META
# exists. Ollama owns the models; the Pi only remembers what it last read.

MODELS_LOCK = threading.Lock()
# rev goes up whenever the installed models change, which is how every open
# page finds out that its list is old.
MODELS = {"rev": 1}
# /api/show per model, keyed on the manifest digest from /api/tags. A digest
# names its content, so an entry can never go stale - only unused.
SHOW_CACHE = {}

CTX_MIN = 256
CTX_MAX = 1048576         # only used when Ollama does not say what the model takes

BLOB_RE = re.compile(r"sha256[-:]([0-9a-f]{64})")
# A new version's name: "namn", "namn:tagg" or "användare/namn:tagg".
MODEL_NAME_RE = re.compile(
    r"(?:[a-z0-9_][a-z0-9_-]{0,79}/)?[a-z0-9_][a-z0-9_.-]{0,79}"
    r"(?::[a-z0-9_][a-z0-9_.-]{0,79})?", re.I | re.A)

def ollama_json(path, payload=None, method=None, timeout=20):
    resp, _ = bench_open(path, payload, timeout=timeout,
                         ports=BENCH_PORTS_META, method=method)
    try:
        body = resp.read()
    finally:
        resp.close()
    return json.loads(body.decode("utf-8")) if body.strip() else {}

def models_changed():
    with MODELS_LOCK:
        MODELS["rev"] += 1
    with BENCH_MODELS_LOCK:
        BENCH_MODELS["ts"] = 0.0      # the benchmark tab's list is old too

def canonical_name(name):
    """How Ollama compares names: case-insensitive, and no tag means :latest."""
    name = (name or "").strip().lower()
    return name if ":" in name.rsplit("/", 1)[-1] else name + ":latest"

def parse_show(show):
    """The parts of an /api/show answer the page needs."""
    # num_ctx is only there when the model sets it. Without one, Ollama picks.
    num_ctx = None
    m = re.search(r"^num_ctx\s+(\S+)", show.get("parameters") or "", re.M)
    if m:
        try:
            num_ctx = int(float(m.group(1)))
        except ValueError:
            pass

    info = show.get("model_info") or {}
    max_ctx = info.get("%s.context_length" % info.get("general.architecture"))

    # The weights file. Two models with the same one share it on disk, which is
    # what makes a version free and a delete sometimes pointless.
    blob = None
    for line in (show.get("modelfile") or "").splitlines():
        if line.upper().startswith("FROM "):
            m = BLOB_RE.search(line)
            blob = m.group(1) if m else None
            break

    return {"num_ctx": num_ctx,
            "max_ctx": max_ctx if isinstance(max_ctx, int) else None,
            "blob": blob,
            "parent": (show.get("details") or {}).get("parent_model") or None}

def show_details(name, digest):
    with MODELS_LOCK:
        cached = SHOW_CACHE.get(digest)
    if cached:
        return cached

    try:
        details = parse_show(ollama_json("/api/show", {"model": name}))
    except Exception:
        # One model Ollama cannot describe must not hide the others.
        return {"num_ctx": None, "max_ctx": None, "blob": None, "parent": None}

    if digest:
        with MODELS_LOCK:
            SHOW_CACHE[digest] = details
    return details

def group_models(models):
    """Order the list so that models sharing one weights file sit together.

    The first in each group is the original, the rest are versions of it. If the
    original is deleted, the next one takes its place - the file is still there
    and something in the list has to account for its size.
    """
    groups = {}
    for m in models:
        groups.setdefault(m["blob"] or m["digest"] or m["name"], []).append(m)

    out = []
    for members in groups.values():
        names = {canonical_name(m["name"]) for m in members}
        members.sort(key=lambda m: (
            bool(m["parent"]) and canonical_name(m["parent"]) in names
            and canonical_name(m["parent"]) != canonical_name(m["name"]),
            m["num_ctx"] is not None, m["name"].lower()))
        root = members[0]["name"]
        for i, m in enumerate(members):
            out.append({
                "name": m["name"], "size": m["size"], "root": root,
                "version": i > 0,
                "num_ctx": m["num_ctx"], "max_ctx": m["max_ctx"],
                "parameter_size": m["parameter_size"],
                "quantization": m["quantization"],
                "shared_with": [o["name"] for o in members if o is not m],
            })

    out.sort(key=lambda m: (m["root"].lower(), m["version"], m["name"].lower()))
    return out

def installed_models():
    models = []
    for m in ollama_json("/api/tags").get("models") or []:
        if not m.get("name"):
            continue
        details = m.get("details") or {}
        entry = {"name": m["name"], "digest": m.get("digest"),
                 "size": m.get("size") or 0,
                 "parameter_size": details.get("parameter_size"),
                 "quantization": details.get("quantization_level")}
        entry.update(show_details(m["name"], m.get("digest")))
        models.append(entry)
    return group_models(models)

# ============================
#  MODELS - DISK
# ============================

DISK_LOCK = threading.Lock()
DISK = {"ts": 0.0, "disk": None}
DISK_SSH_TTL = 15.0

# The same search oled_proxy_v5 does, for when it is an older proxy that
# answers, or none at all.
DISK_SSH_CMD = (
    "p=$(systemctl show ollama -p Environment --value 2>/dev/null"
    " | grep -o 'OLLAMA_MODELS=[^ \"]*' | cut -d= -f2-);"
    " for d in \"$p\" /usr/share/ollama \"$HOME/.ollama\" /; do"
    " [ -n \"$d\" ] && o=$(df -PB1 \"$d\" 2>/dev/null) && echo \"$o\" && break;"
    " done")

def parse_df(text):
    lines = (text or "").strip().splitlines()
    fields = lines[-1].split() if len(lines) >= 2 else []
    try:
        return {"path": fields[5], "total": int(fields[1]), "free": int(fields[3])}
    except (IndexError, ValueError):
        return None

def jetson_disk():
    """{"path", "total", "free"} in bytes, or None when nobody can say."""
    otop = state_get("otop")[0]
    disk = (otop or {}).get("disk")
    if isinstance(disk, dict) and disk.get("total"):
        return dict(disk, source="stats")

    if state_get("link")[0] is None or not settings_get("jetson_enabled")[0]:
        return None

    # Held across the call on purpose: several open pages should share one SSH
    # session rather than start one each.
    with DISK_LOCK:
        if time.time() - DISK["ts"] > DISK_SSH_TTL:
            found = parse_df(ssh(DISK_SSH_CMD))
            DISK.update(ts=time.time(),
                        disk=dict(found, source="ssh") if found else None)
        return DISK["disk"]

# ============================
#  MODELS - DOWNLOAD
# ============================

# Per read, like BENCH_TIMEOUT. Ollama reports several times a second while it
# downloads, but goes quiet while it checks a finished file.
PULL_TIMEOUT = 600
# Stop before the disk is completely full: a Jetson with no space left has
# worse problems than a missing model.
DISK_RESERVE = 1000 * 1000 * 1000
PULL_SPEED_WINDOW = 10.0

PULL_LOCK = threading.Lock()
PULL_CANCEL = threading.Event()
PULL = {"state": "idle", "name": None, "status": None, "total": 0,
        "completed": 0, "speed": None, "eta": None, "error": None}
PULL_STREAM = {"resp": None}

LIBRARY_RE = re.compile(
    r"(?:[a-z0-9_][a-z0-9_-]*/)?[a-z0-9_][a-z0-9_.-]*(?::[a-z0-9_][a-z0-9_.-]*)?",
    re.I | re.A)
HF_PULL_RE = re.compile(r"hf\.co/([\w-][\w.-]*/[\w-][\w.-]*)(?::([\w][\w.-]*))?", re.A)

def parse_hf_repo(text):
    """'user/repo' out of whatever was pasted: a name, a link, a command."""
    text = re.sub(r"^ollama\s+(run|pull)\s+", "", (text or "").strip())
    text = re.sub(r"^https?://", "", text)
    text = re.sub(r"^(www\.)?(huggingface\.co|hf\.co)/", "", text)
    parts = re.split(r"[?#]", text)[0].split("/")
    if len(parts) < 2:
        return None
    repo = "%s/%s" % (parts[0], parts[1].split(":")[0])
    return repo if HF_PULL_RE.fullmatch("hf.co/" + repo) else None

def parse_pull_name(text):
    """A name /api/pull accepts, or None."""
    text = re.sub(r"^ollama\s+(run|pull)\s+", "", (text or "").strip())
    if HF_PULL_RE.fullmatch(text):
        return text
    text = re.sub(r"^(https?://)?(www\.)?ollama\.com/(library/)?", "", text)
    return text if LIBRARY_RE.fullmatch(text) else None

def pull_set(**kwargs):
    with PULL_LOCK:
        PULL.update(kwargs)

def pull_snapshot():
    with PULL_LOCK:
        return dict(PULL)

def shutdown_response(resp):
    """Break a read another thread is blocked in.

    close() alone is not enough: it waits for the same lock the blocked read is
    holding. Shutting the socket down makes that read return.
    """
    try:
        resp.fp.raw._sock.shutdown(socket.SHUT_RDWR)
    except Exception:
        pass

def pull_model(name):
    """Follow one download to its end. Raises BenchError or BenchCancelled."""
    resp, _ = bench_open("/api/pull", {"model": name, "stream": True},
                         timeout=PULL_TIMEOUT, ports=BENCH_PORTS_META)
    with PULL_LOCK:
        PULL_STREAM["resp"] = resp

    layers = {}               # digest -> (total, completed)
    samples = deque()         # (time, completed), for the speed
    checked = 0               # the total the disk was last checked against

    try:
        while True:
            if PULL_CANCEL.is_set():
                raise BenchCancelled()

            line = resp.readline()
            if not line:
                raise BenchError("anslutningen till ollama bröts")
            if not line.strip():
                continue
            msg = json.loads(line.decode("utf-8"))

            if msg.get("error"):
                raise BenchError(str(msg["error"]))
            if msg.get("status") == "success":
                return

            if msg.get("digest") and msg.get("total"):
                layers[msg["digest"]] = (msg["total"], msg.get("completed") or 0)

            total = sum(t for t, _ in layers.values())
            completed = sum(c for _, c in layers.values())

            # The size is not known until the download has begun, so this is the
            # first chance to notice that it will not fit.
            if total > checked:
                checked = total
                disk = jetson_disk()
                if disk and total - completed > disk["free"] - DISK_RESERVE:
                    raise BenchError(
                        "får inte plats: %.1f GB kvar att hämta, %.1f GB ledigt"
                        % ((total - completed) / 1e9, disk["free"] / 1e9))

            now = time.time()
            samples.append((now, completed))
            while now - samples[0][0] > PULL_SPEED_WINDOW:
                samples.popleft()
            span = now - samples[0][0]
            speed = (completed - samples[0][1]) / span if span >= 1 else None

            pull_set(status=msg.get("status"), total=total, completed=completed,
                     speed=speed,
                     eta=(total - completed) / speed if speed else None)
    finally:
        with PULL_LOCK:
            PULL_STREAM["resp"] = None
        # This is also what stops Ollama: it drops a download nobody follows.
        shutdown_response(resp)
        resp.close()

def pull_worker(name):
    try:
        pull_model(name)
        outcome = {"state": "done"}
    except BenchCancelled:
        outcome = {"state": "cancelled"}
    except Exception as e:
        # A cancel shows up as a broken read, whichever way it broke.
        if PULL_CANCEL.is_set():
            outcome = {"state": "cancelled"}
        else:
            outcome = {"state": "error",
                       "error": str(e) if isinstance(e, BenchError) else repr(e)}

    # Before the state, so a page that sees "done" also sees the new rev.
    if outcome["state"] == "done":
        models_changed()
    pull_set(speed=None, eta=None, **outcome)

# ============================
#  MODELS - HUGGING FACE
# ============================

HF_API = "https://huggingface.co/api/models/%s/tree/main"
HF_TIMEOUT = 10

QUANT_RE = re.compile(r"(?:^|[-_.])((?:I?Q\d+(?:_[A-Z0-9]+)*)|BF16|F16|F32)$", re.I)
SHARD_RE = re.compile(r"-\d{5}-of-\d{5}$")

def hf_variants(files):
    """The .gguf files Ollama can pull, smallest first.

    Returns (variants, number of files that were left out). Split files are left
    out because Ollama refuses them.
    """
    found, skipped = [], 0
    for f in files:
        path = f.get("path") or ""
        if f.get("type") != "file" or not path.lower().endswith(".gguf"):
            continue

        stem = path[:-len(".gguf")]
        # Helpers that sit beside a model, not models.
        if re.search(r"mmproj|imatrix", stem, re.I):
            continue
        if "/" in path or SHARD_RE.search(stem):
            skipped += 1
            continue

        m = QUANT_RE.search(stem)
        found.append({"path": path, "quant": m.group(1).upper() if m else None,
                      "size": (f.get("lfs") or {}).get("size") or f.get("size") or 0})

    quants = [f["quant"] for f in found]
    variants = []
    for f in sorted(found, key=lambda f: f["size"]):
        # Hugging Face accepts the whole filename as a tag as well, which is the
        # only unambiguous one when the quantisation is missing or not unique.
        unique = f["quant"] and quants.count(f["quant"]) == 1
        variants.append({"tag": f["quant"] if unique else f["path"],
                         "size": f["size"]})
    return variants, skipped

# ============================
#  MODELS - ROUTES
# ============================

# Every POST below reads a JSON body and does nothing without one. A browser
# will not send JSON to another site without asking first, so a stray web page
# cannot delete a model by pointing a form at the Pi.

def bench_running():
    with BENCH_LOCK:
        return BENCH["state"] == "running"

def json_error(message, status):
    return jsonify({"error": message}), status

@app.route("/models/list")
def models_list_route():
    with MODELS_LOCK:
        rev = MODELS["rev"]
    # 200 with an error string, like /bench/models: the Jetson being off is a
    # normal state for this page.
    try:
        return jsonify({"rev": rev, "models": installed_models(), "error": None})
    except Exception as e:
        return jsonify({"rev": rev, "models": [],
                        "error": str(e) if isinstance(e, BenchError) else repr(e)})

@app.route("/models/state")
def models_state_route():
    # Read before rev, so "done" can never arrive with the old one.
    pull = pull_snapshot()
    with MODELS_LOCK:
        rev = MODELS["rev"]
    return jsonify({"rev": rev, "pull": pull, "disk": jetson_disk(),
                    "bench": bench_running()})

@app.route("/models/delete", methods=["POST"])
def models_delete_route():
    body = request.get_json(silent=True) or {}
    name = str(body.get("model") or "").strip()
    if not name:
        return json_error("ingen modell angiven", 400)
    if bench_running():
        return json_error("en benchmark-körning pågår", 409)

    try:
        # Out of memory first: a file that is still open keeps its disk space
        # after it is deleted. If the model is answering something, this waits.
        loaded = [canonical_name(m.get("name")) for m in state_get("models")[0]]
        if canonical_name(name) in loaded:
            unload_model(name)
        ollama_json("/api/delete", {"model": name}, method="DELETE", timeout=60)
    except BenchError as e:
        return json_error(str(e), 502)
    except Exception as e:
        return json_error(repr(e), 502)
    finally:
        models_changed()

    return jsonify({"deleted": name})

@app.route("/models/create", methods=["POST"])
def models_create_route():
    body = request.get_json(silent=True) or {}
    base = str(body.get("from") or "").strip()
    name = str(body.get("name") or "").strip()

    if not MODEL_NAME_RE.fullmatch(name):
        return json_error("ogiltigt namn: använd a–z, 0–9 och - _ . :", 400)
    try:
        num_ctx = int(body.get("num_ctx"))
    except (TypeError, ValueError):
        return json_error("ogiltigt context-window", 400)
    if bench_running():
        return json_error("en benchmark-körning pågår", 409)

    try:
        models = {canonical_name(m["name"]): m for m in installed_models()}
        source = models.get(canonical_name(base))
        if source is None:
            return json_error("modellen %s finns inte" % base, 404)
        # Ollama would replace the existing model without a word.
        if canonical_name(name) in models:
            return json_error("namnet %s finns redan" % name, 409)

        limit = source["max_ctx"] or CTX_MAX
        if not CTX_MIN <= num_ctx <= limit:
            return json_error("context måste vara %d–%d" % (CTX_MIN, limit), 400)

        # Everything not named here - template, stop words, temperature - is
        # inherited from the model it starts from.
        answer = ollama_json("/api/create",
                             {"model": name, "from": source["name"],
                              "parameters": {"num_ctx": num_ctx},
                              "stream": False}, timeout=120)
        if answer.get("error"):
            return json_error(str(answer["error"]), 502)
    except BenchError as e:
        return json_error(str(e), 502)
    except Exception as e:
        return json_error(repr(e), 502)

    models_changed()
    return jsonify({"created": name, "num_ctx": num_ctx})

@app.route("/models/pull", methods=["POST"])
def models_pull_route():
    body = request.get_json(silent=True) or {}
    name = parse_pull_name(str(body.get("model") or ""))
    if not name:
        return json_error("ogiltigt modellnamn", 400)
    if state_get("link")[0] is None or not settings_get("jetson_enabled")[0]:
        return json_error("jetson offline", 503)

    with PULL_LOCK:
        if PULL["state"] == "running":
            return json_error("en nedladdning pågår redan", 409)
        PULL_CANCEL.clear()
        PULL.update(state="running", name=name, status="startar", total=0,
                    completed=0, speed=None, eta=None, error=None)

    threading.Thread(target=pull_worker, args=(name,), daemon=True).start()
    return jsonify({"model": name})

@app.route("/models/pull/cancel", methods=["POST"])
def models_pull_cancel_route():
    with PULL_LOCK:
        if PULL["state"] == "running":
            PULL_CANCEL.set()
        resp = PULL_STREAM["resp"]
    if resp is not None:
        shutdown_response(resp)
    return jsonify({"cancelled": True})

@app.route("/models/hf")
def models_hf_route():
    repo = parse_hf_repo(request.args.get("repo"))
    if not repo:
        return json_error("skriv användare/modell, eller klistra in en länk", 400)

    try:
        with urllib.request.urlopen(HF_API % repo, timeout=HF_TIMEOUT) as resp:
            files = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        # Hugging Face answers 401 both for private repos and missing ones.
        if e.code in (401, 403, 404):
            return json_error("%s finns inte, eller är privat" % repo, 404)
        return json_error("hugging face svarade med fel %d" % e.code, 502)
    except Exception as e:
        return json_error("når inte hugging face (%s)" % str(e)[:120], 502)

    variants, skipped = hf_variants(files if isinstance(files, list) else [])
    return jsonify({"repo": repo, "variants": variants, "skipped": skipped})

# ============================
#  MAIN
# ============================

def start_threads():
    for target in (poll_pi, poll_link, poll_jetson, poll_ollama, poll_otop, fan_loop):
        threading.Thread(target=target, daemon=True).start()

if __name__ == "__main__":
    start_threads()
    try:
        app.run(host="0.0.0.0", port=WEB_PORT, threaded=True)
    finally:
        for _link in LINKS:
            close_control_master(_link)
        fan1.stop()
        fan2.stop()
        IO.cleanup()

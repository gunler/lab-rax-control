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
"""

import json
import os
import re
import subprocess
import tempfile
import threading
import time
import urllib.request

import RPi.GPIO as IO
from flask import Flask, jsonify, render_template, request

# ============================
#  CONFIG
# ============================

JETSON_USER = "max"
STATS_PORT = 11436              # oled_proxy.py on the Jetson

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
#  FLASK APP
# ============================

app = Flask(__name__)

@app.route("/")
def index():
    return render_template("index.html")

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

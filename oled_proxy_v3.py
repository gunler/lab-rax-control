#!/usr/bin/env python3
import glob
import math
import os
import shutil
import socket
import subprocess
import threading
import time
import json
import re
import requests
import psutil
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from PIL import Image, ImageFont
from luma.core.interface.serial import i2c
from luma.oled.device import sh1106
from luma.core.render import canvas

import oled_face
from oled_face import Face

# ---------------- OLED INIT ----------------
serial = i2c(port=7, address=0x3C)
device = sh1106(serial, rotate=0)
font = ImageFont.load_default()

# ---------------- LOAD NVIDIA LOGO (48x48) ----------------
# Resize before thresholding to avoid muddy edges, single binarize pass
# (no double dithering from a redundant convert("1")).
LOGO_SIZE = 48
logo = Image.open("/home/max/nvidia2.png").convert("L")
logo = logo.resize((LOGO_SIZE, LOGO_SIZE), Image.LANCZOS)
logo = logo.point(lambda p: 255 if p > 128 else 0)
logo = logo.convert("1")

LOGO_X = 128 - LOGO_SIZE - 4   # right side with margin
LOGO_Y = 8                     # centered vertically: (64 - 48) / 2 = 8

def draw_nvidia_logo(draw):
    draw.bitmap((LOGO_X, LOGO_Y), logo, fill=1)

# ---------------- MODEL NAME FORMATTER ----------------
def pretty_model_name(name):
    if not name:
        return "None"
    return re.sub(r":latest$", "", name)

# ---------------- /api/ps DERIVED FIELDS ----------------
# The PROCESSOR column is not a field in the API response - the CLI computes it
# from size and size_vram. This reproduces ollama's own arithmetic (cmd/cmd.go)
# so the dashboard says exactly what `ollama ps` would say, rather than
# something close but occasionally a percentage point off.
def processor_label(size, vram):
    if not vram:
        return "100% CPU"
    if vram == size:
        return "100% GPU"
    if not size or vram > size:
        return "Unknown"          # vram accounting can exceed the model size

    # Go's math.Round goes half away from zero; Python's round() goes to even,
    # so floor(x + 0.5) is what actually matches.
    cpu_pct = int(math.floor((size - vram) / size * 100 + 0.5))
    return "%d%%/%d%% CPU/GPU" % (cpu_pct, 100 - cpu_pct)

def expires_in_seconds(raw):
    """Seconds until a model unloads, computed here where the clock matches.

    Doing this on the Pi instead would make the countdown wrong by whatever the
    two machines' clocks disagree by.
    """
    if not raw:
        return None
    try:
        # ollama emits RFC3339 with nanoseconds; fromisoformat only takes up to
        # microseconds before Python 3.11, so trim rather than assume a version.
        trimmed = re.sub(r"(\.\d{6})\d+", r"\1", raw).replace("Z", "+00:00")
        return max(0.0, datetime.fromisoformat(trimmed).timestamp() - time.time())
    except (ValueError, TypeError):
        return None

def model_entry(m):
    size = m.get("size") or 0
    vram = m.get("size_vram") or 0
    details = m.get("details") or {}

    return {
        "name": m.get("name") or m.get("model") or "?",
        "size": size,
        "size_vram": vram,
        "processor": processor_label(size, vram),
        "context_length": m.get("context_length"),
        "expires_in_s": expires_in_seconds(m.get("expires_at")),
        "quantization": details.get("quantization_level"),
        "parameter_size": details.get("parameter_size"),
    }

# ---------------- FULL OTOP-LIKE STATE ----------------
@dataclass
class RequestStats:
    id: int
    model: str
    started: float
    prompt_tokens: int = 0
    output_tokens: int = 0
    done: bool = False
    ended: float = 0.0
    recent: deque = field(default_factory=lambda: deque(maxlen=200))

    @property
    def live_tps(self):
        now = time.time()
        return sum(1 for t in self.recent if now - t <= 2.0) / 2.0

STATE = {
    "current": None,
    "model_name": "None",
    "ip": "...",
    # Everything /api/ps returns about the loaded models, not just the name.
    # Replaced wholesale by the poller so readers never see a partial list.
    "models": [],
}
STATE_LOCK = threading.Lock()
_next_id = 1
_next_id_lock = threading.Lock()

# STATE["current"] is a single slot that the next connection overwrites, and
# status flips to idle the instant a request finishes - so neither survives long
# enough to answer "how long has it been quiet?". These do. Plain floats: a
# float store is atomic in CPython, so readers never need STATE_LOCK for them.
LAST_ACTIVITY_AT = 0.0   # a request opened OR a token arrived - wakes the face
LAST_TOKEN_AT = 0.0      # tokens only

def _alloc_id():
    global _next_id
    with _next_id_lock:
        rid = _next_id
        _next_id += 1
        return rid

# ---------------- PROXY CONFIG ----------------
UPSTREAM = ("127.0.0.1", 11434)
LISTEN = ("0.0.0.0", 11435)

# ---------------- JSON PARSER ----------------
def safe_json(line):
    try:
        obj = json.loads(line)
        return obj if isinstance(obj, dict) else None
    except Exception:
        return None

# ---------------- LOADED MODEL POLLER ----------------
def poll_model_name():
    while True:
        try:
            r = requests.get("http://127.0.0.1:11434/api/ps", timeout=1)
            models = (r.json() or {}).get("models") or []

            STATE["models"] = [model_entry(m) for m in models]
            STATE["model_name"] = (pretty_model_name(models[0].get("name"))
                                   if models else "None")
        except Exception:
            STATE["models"] = []
            STATE["model_name"] = "None"

        time.sleep(1)

# ---------------- IP ADDRESS POLLER ----------------
def get_local_ip():
    # Doesn't actually send traffic (UDP connect is just a local routing
    # lookup) - just asks the OS which local address it would use to
    # reach the outside world, which is the interface/IP we want to show.
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("8.8.8.8", 80))
        return s.getsockname()[0]
    except OSError:
        return "no network"
    finally:
        s.close()

def poll_ip_address():
    while True:
        STATE["ip"] = get_local_ip()
        time.sleep(5)

# ---------------- SYSTEM STATS (CPU/RAM/OLLAMA PROCESS) ----------------
SYSTEM_STATE = {
    "cpu_percent": 0.0,
    "per_core": [],
    "load_avg": [0.0, 0.0, 0.0],
    "ram_used_mb": 0.0,
    "ram_total_mb": 0.0,
    "ram_percent": 0.0,
    "gpu_percent": None,      # filled in by tegrastats poller, if available
    "ollama_process": None,

    # Everything below also comes off the tegrastats line the GR3D poller
    # already reads, except the NVMe reading which has its own poller. They are
    # published here so the Pi's rack controller can take them over HTTP
    # instead of opening an SSH session every couple of seconds.
    # temps_c is owned by the tegrastats poller and replaced wholesale, never
    # mutated in place - the stats handler takes a shallow copy of
    # SYSTEM_STATE, so a dict being edited under it would serialise torn.
    # NVMe has its own poller and therefore its own key.
    "temps_c": {"cpu": None, "gpu": None, "soc0": None, "soc1": None, "soc2": None},
    "nvme_c": None,
    "power_w": None,
    "swap_used_mb": None,
    "swap_total_mb": None,
    "swap_cached_mb": None,
}
SYSTEM_LOCK = threading.Lock()

def poll_system_stats():
    psutil.cpu_percent(percpu=True)  # discard first (meaningless) reading
    while True:
        try:
            cpu_percent = psutil.cpu_percent()
            per_core = psutil.cpu_percent(percpu=True)
            load_avg = list(os.getloadavg())
            vm = psutil.virtual_memory()

            ollama_proc = None
            for p in psutil.process_iter(["name", "cpu_percent", "num_threads", "memory_info"]):
                try:
                    name = p.info.get("name") or ""
                    if "ollama" in name.lower():
                        mem = p.info.get("memory_info")
                        ollama_proc = {
                            "cpu_percent": p.info.get("cpu_percent") or 0.0,
                            "threads": p.info.get("num_threads") or 0,
                            "rss_mb": round((mem.rss if mem else 0) / (1024 * 1024), 1),
                        }
                        break
                except (psutil.NoSuchProcess, psutil.AccessDenied):
                    continue

            with SYSTEM_LOCK:
                SYSTEM_STATE["cpu_percent"] = cpu_percent
                SYSTEM_STATE["per_core"] = per_core
                SYSTEM_STATE["load_avg"] = load_avg
                SYSTEM_STATE["ram_used_mb"] = round(vm.used / (1024 * 1024), 1)
                SYSTEM_STATE["ram_total_mb"] = round(vm.total / (1024 * 1024), 1)
                SYSTEM_STATE["ram_percent"] = vm.percent
                SYSTEM_STATE["ollama_process"] = ollama_proc
        except Exception:
            pass

        time.sleep(2)

# ---------------- GPU STATS (tegrastats, Jetson-only) ----------------
# Jetson shares one pool of RAM between CPU and GPU (unified memory), same
# idea as Apple Silicon - so there's no separate VRAM figure. GR3D_FREQ in
# tegrastats' output is the GPU (3D engine) load, which is the closest
# equivalent to a "GPU utilization %" reading.
TEGRASTATS_BIN = shutil.which("tegrastats")

# One tegrastats line carries far more than the GPU load, and it is all
# arriving already - these just stop us throwing the rest away.
#   GR3D_FREQ 63%          or  GR3D_FREQ 63%@[1300] on some L4T builds
#   cpu@57.375C gpu@66.031C soc0@52.281C ...   (tj@ deliberately not matched)
#   VDD_IN 14523mW/13980mW
#   SWAP 512/16384MB (cached 48MB)
GR3D_RE = re.compile(r"GR3D_FREQ\s+(\d+)%")
TEMP_RE = re.compile(r"\b(cpu|gpu|soc0|soc1|soc2)@([\d.]+)C")
VDD_RE = re.compile(r"VDD_IN\s+(\d+)mW")
SWAP_RE = re.compile(r"SWAP\s+(\d+)/(\d+)MB(?:\s*\(cached\s+(\d+)MB\))?")

def parse_tegrastats_line(line):
    """Return the fields worth publishing from one tegrastats line."""
    out = {}

    m = GR3D_RE.search(line)
    if m:
        out["gpu_percent"] = int(m.group(1))

    temps = {}
    for name, value in TEMP_RE.findall(line):
        try:
            temps[name] = float(value)
        except ValueError:
            pass
    if temps:
        # Replaced wholesale, so a reader never sees a half-written dict.
        out["temps_c"] = {k: temps.get(k) for k in
                          ("cpu", "gpu", "soc0", "soc1", "soc2")}

    m = VDD_RE.search(line)
    if m:
        out["power_w"] = int(m.group(1)) / 1000.0

    m = SWAP_RE.search(line)
    if m:
        out["swap_used_mb"] = int(m.group(1))
        out["swap_total_mb"] = int(m.group(2))
        out["swap_cached_mb"] = int(m.group(3)) if m.group(3) is not None else None

    return out

def poll_tegrastats():
    if not TEGRASTATS_BIN:
        return  # not on a Jetson / tegrastats not installed - stay None

    while True:
        try:
            proc = subprocess.Popen(
                [TEGRASTATS_BIN, "--interval", "2000"],
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
            )
            for line in proc.stdout:
                fields = parse_tegrastats_line(line)
                if fields:
                    with SYSTEM_LOCK:
                        SYSTEM_STATE.update(fields)
        except Exception:
            pass

        time.sleep(5)  # if tegrastats died/crashed, back off and retry

# ---------------- NVMe TEMPERATURE ----------------
# Not part of tegrastats' output. hwmon exposes it without any privileges when
# the kernel has NVME_HWMON enabled, which is the common case; nvme-cli is the
# fallback and does need root, so it runs under a non-interactive sudo.
def read_nvme_temp():
    for hw in sorted(glob.glob("/sys/class/hwmon/hwmon*")):
        try:
            with open(os.path.join(hw, "name")) as f:
                if f.read().strip() != "nvme":
                    continue
            with open(os.path.join(hw, "temp1_input")) as f:
                return round(int(f.read().strip()) / 1000.0, 1)
        except (OSError, ValueError):
            continue

    try:
        out = subprocess.run(
            ["sudo", "-n", "nvme", "smart-log", "/dev/nvme0n1"],
            capture_output=True, timeout=5,
        )
        for line in out.stdout.decode(errors="replace").splitlines():
            if "temperature" in line.lower():
                return float(line.split(":")[1].split("°C")[0].strip())
    except Exception:
        pass

    return None

def poll_nvme_temp():
    while True:
        try:
            temp = read_nvme_temp()
            with SYSTEM_LOCK:
                SYSTEM_STATE["nvme_c"] = temp
        except Exception:
            pass

        time.sleep(10)

# ---------------- STATS HTTP SERVER (for the web dashboard) ----------------
STATS_PORT = 11436

class StatsHandler(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        pass  # keep the console quiet - the OLED loop already prints errors

    def _send_json(self, obj, status=200):
        body = json.dumps(obj).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_OPTIONS(self):
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.end_headers()

    def do_POST(self):
        if self.path.split("?")[0] != "/face_config":
            self._send_json({"error": "not found"}, status=404)
            return

        try:
            length = int(self.headers.get("Content-Length") or 0)
            payload = json.loads(self.rfile.read(length) or b"{}")
        except (ValueError, TypeError):
            self._send_json({"error": "invalid JSON"}, status=400)
            return

        clean, rejected = sanitise_face_config(payload)
        if clean:
            apply_face_config(clean)
            try:
                save_face_config()
            except OSError as e:
                # The new values are live either way; only persistence failed.
                self._send_json({"config": dict(FACE_CONFIG), "applied": clean,
                                 "rejected": rejected,
                                 "warning": "not saved: %s" % e})
                return

        self._send_json({"config": dict(FACE_CONFIG), "applied": clean,
                         "rejected": rejected})

    def do_GET(self):
        path = self.path.split("?")[0]

        if path == "/face_config":
            self._send_json({"config": dict(FACE_CONFIG),
                             "defaults": dict(FACE_DEFAULTS),
                             "limits": {k: list(v) for k, v in FACE_LIMITS.items()},
                             "modes": list(FACE_MODES),
                             "moods": sorted(oled_face.MOOD_NAMES.values()),
                             "mood": oled_face.MOOD_NAMES[face.mood]})
            return

        if path != "/stats":
            self._send_json({"error": "not found"}, status=404)
            return

        with STATE_LOCK:
            r = STATE["current"]
        model = STATE["model_name"]
        ip = STATE["ip"]

        if r is None:
            tokens = 0
            prompt_tokens = 0
            tps = 0.0
            status = "idle"
        else:
            tokens = r.output_tokens
            prompt_tokens = r.prompt_tokens
            tps = r.live_tps
            if r.done:
                status = "idle"
            elif tokens == 0:
                status = "loading"
            else:
                status = "generating"

        with SYSTEM_LOCK:
            system = dict(SYSTEM_STATE)

        self._send_json({
            "model": model,
            "models": list(STATE["models"]),
            "ip": ip,
            "status": status,
            "tokens": tokens,
            "prompt_tokens": prompt_tokens,
            "tps": round(tps, 2),
            "system": system,
            # Additive - the Pi reads named keys, so nothing existing moves.
            "face": {
                "mood": oled_face.MOOD_NAMES[face.mood],
                "screen": _last_screen,
                "config": dict(FACE_CONFIG),
            },
        })

def start_stats_server():
    server = ThreadingHTTPServer(("0.0.0.0", STATS_PORT), StatsHandler)
    print("Stats HTTP server listening on", STATS_PORT)
    server.serve_forever()

# ---------------- PROXY ----------------
def handle_client(client_sock):
    upstream_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)

    try:
        upstream_sock.connect(UPSTREAM)
    except OSError:
        client_sock.close()
        return

    global LAST_ACTIVITY_AT

    rid = _alloc_id()
    r = RequestStats(id=rid, model="unknown", started=time.time())

    # Marked here, not at the first token: waking from cold sleep means Ollama
    # has to load the model into VRAM first, which takes seconds during which no
    # bytes cross the proxy. Waiting for a token would leave a sleeping face
    # staring through the whole load.
    LAST_ACTIVITY_AT = r.started

    with STATE_LOCK:
        STATE["current"] = r

    def forward(src, dst, is_upstream):
        global LAST_TOKEN_AT, LAST_ACTIVITY_AT
        buf = b""
        try:
            while True:
                data = src.recv(4096)
                if not data:
                    break
                try:
                    dst.sendall(data)
                except OSError:
                    break

                if is_upstream:
                    buf += data

                    while b"\n" in buf:
                        line, buf = buf.split(b"\n", 1)
                        line = line.strip()
                        if not line:
                            continue

                        obj = safe_json(line)
                        if obj is None:
                            continue

                        if obj.get("done"):
                            r.done = True
                            r.ended = time.time()

                            if "eval_count" in obj:
                                r.output_tokens = obj["eval_count"]
                            if "prompt_eval_count" in obj:
                                r.prompt_tokens = obj["prompt_eval_count"]
                        else:
                            r.output_tokens += 1
                            now = time.time()
                            r.recent.append(now)
                            LAST_TOKEN_AT = now
                            LAST_ACTIVITY_AT = now
        finally:
            r.done = True
            if r.ended == 0.0:
                r.ended = time.time()

    t1 = threading.Thread(target=forward, args=(client_sock, upstream_sock, False), daemon=True)
    t2 = threading.Thread(target=forward, args=(upstream_sock, client_sock, True), daemon=True)
    t1.start()
    t2.start()

    def cleanup():
        t1.join()
        t2.join()
        client_sock.close()
        upstream_sock.close()

    threading.Thread(target=cleanup, daemon=True).start()

def start_proxy():
    server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    server.bind(LISTEN)
    server.listen(50)
    print("FULL OTOP PROXY listening on", LISTEN)

    while True:
        client_sock, _ = server.accept()
        threading.Thread(target=handle_client, args=(client_sock,), daemon=True).start()

# ---------------- OLED ----------------
# Even vertical rhythm: 5 text lines from y=2 to y=50 in equal 12px
# steps, leaving headroom before the 64px bottom edge.
BASE_X = 0
BASE_Y = 2
LINE_HEIGHT = 12

# The face only has to look smooth, not fast. A full 128x64 frame is 1KB and
# luma always blits the whole thing, so the real ceiling is the I2C bus rate -
# which is not visible from here and not settable through luma. measure_fps()
# prints what we actually got; drop this to 10 if it comes in under 12.
# Not part of FACE_CONFIG: it is a property of the bus, not a preference.
FACE_FPS = 15
FRAME_DT = 1.0 / FACE_FPS
STATS_REDRAW_DT = 0.5    # dashboard cadence, unchanged from v2

# ---------------- FACE CONFIG ----------------
# Every threshold the face reacts to, in one place, so it can be read and set
# over HTTP instead of edited in the source and restarted.
FACE_CONFIG_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                "face_config.json")

# Which screen wins, before any of the thresholds below get a say:
#   hybrid - the face is the screensaver, the dashboard takes over while
#            Ollama is busy. Everything else in this file describes this mode.
#   on     - the face is always up; the dashboard never appears.
#   off    - the dashboard is always up; the face never appears.
# It lives with the thresholds because it is the same kind of thing: a
# preference the Deskbuddy tab sets over HTTP and expects to survive a restart.
FACE_MODES = ("hybrid", "on", "off")

FACE_DEFAULTS = {
    "mode": "hybrid",
    "grace_s": 10.0,          # dashboard lingers this long after last activity
    "wake_hold_s": 10.0,      # eyes stay up this long after waking
    "bored_after_s": 60.0,    # quiet, but a model is still resident
    "yawn_below_s": 60.0,     # start yawning this long before unload
    "yawn_every_s": 10.0,     # and repeat at this interval while below it
    "gpu_hot_c": 70.0,
    "tps_high": 25.0,         # at or above: excited
    "tps_low": 5.0,           # at or below, while generating: straining
}

# Ranges rather than a schema library - the point is to keep a typo from the
# dashboard out of the render loop, not to model the domain. Numeric keys only:
# "mode" is an enum and is checked against FACE_MODES instead.
FACE_LIMITS = {
    "grace_s": (0.0, 600.0),
    "wake_hold_s": (0.0, 600.0),
    "bored_after_s": (1.0, 86400.0),
    "yawn_below_s": (0.0, 86400.0),
    "yawn_every_s": (1.0, 3600.0),
    "gpu_hot_c": (30.0, 120.0),
    "tps_high": (0.1, 10000.0),
    "tps_low": (0.0, 10000.0),
}

# Replaced wholesale, never mutated in place, for the same reason temps_c is:
# the render loop and the HTTP handler read it without a lock, and a dict being
# edited under them would be seen half-applied.
FACE_CONFIG = dict(FACE_DEFAULTS)

def cfg(key):
    return FACE_CONFIG[key]

def sanitise_face_config(raw):
    """Split an incoming dict into (accepted, rejected-with-reasons)."""
    clean, rejected = {}, {}

    for key, value in (raw or {}).items():
        if key not in FACE_DEFAULTS:
            rejected[key] = "unknown key"
            continue
        if key == "mode":
            # The one non-numeric setting. Checked against the same tuple the
            # dashboard builds its selector from, so the two cannot drift.
            if value in FACE_MODES:
                clean[key] = value
            else:
                rejected[key] = "not one of %s" % ", ".join(FACE_MODES)
            continue
        try:
            v = float(value)
        except (TypeError, ValueError):
            rejected[key] = "not a number"
            continue
        lo, hi = FACE_LIMITS[key]
        if not (lo <= v <= hi):
            rejected[key] = "outside %g..%g" % (lo, hi)
            continue
        clean[key] = v

    return clean, rejected

def apply_face_config(values):
    global FACE_CONFIG
    merged = dict(FACE_CONFIG)
    merged.update(values)
    FACE_CONFIG = merged

def save_face_config():
    """Write via a temp file so a power cut cannot leave a truncated config."""
    tmp = FACE_CONFIG_PATH + ".tmp"
    with open(tmp, "w") as f:
        json.dump(FACE_CONFIG, f, indent=2, sort_keys=True)
    os.replace(tmp, FACE_CONFIG_PATH)

def load_face_config():
    try:
        with open(FACE_CONFIG_PATH) as f:
            saved = json.load(f)
    except (OSError, ValueError):
        return          # no file yet, or unreadable - defaults stand

    clean, rejected = sanitise_face_config(saved)
    apply_face_config(clean)
    if rejected:
        print("face config: ignored %s" % rejected)

face = Face()
_last_yawn_at = 0.0
_was_asleep = False
_wake_hold_until = 0.0

def request_status():
    """(status, tokens, tps) for the current request - v2's logic, extracted."""
    with STATE_LOCK:
        r = STATE["current"]

    if r is None:
        return "idle", 0, 0.0
    if r.done:
        return "idle", r.output_tokens, r.live_tps
    if r.output_tokens == 0:
        # Request is open but no tokens have arrived yet - Ollama is still
        # loading the model into memory (no bytes come through the proxy
        # during that phase), not actually generating yet.
        return "loading", 0, 0.0
    return "generating", r.output_tokens, r.live_tps

def min_expires_in_s():
    vals = [m.get("expires_in_s") for m in STATE["models"]
            if m.get("expires_in_s") is not None]
    return min(vals) if vals else None

def gpu_temp_c():
    with SYSTEM_LOCK:
        return (SYSTEM_STATE.get("temps_c") or {}).get("gpu")

def update_face(now, active, status, tps):
    """Map the state the proxy already tracks onto a mood.

    Nothing new is polled here - every signal is something /stats already
    publishes.
    """
    global _was_asleep, _last_yawn_at, _wake_hold_until

    if status == "generating" and _wake_hold_until:
        # Tokens are flowing, so the numbers are what you want on screen; the
        # wake hold is about covering the load, not the generation.
        _wake_hold_until = 0.0

    if _was_asleep and active:
        face.trigger_wake()
        _was_asleep = False
        _wake_hold_until = now + cfg("wake_hold_s")
        return

    if face.busy:
        return                    # let a wake or a yawn finish uninterrupted

    # Empty VRAM only counts as sleep when nothing is going on. A cold start
    # leaves /api/ps empty for the whole load, and treating that as sleep set
    # _was_asleep again the moment each wake finished, re-triggering the next -
    # which is what made the screen flick between eyes and dashboard.
    if not STATE["models"] and not active:
        # Sleep means the VRAM is actually empty, not merely that it has been
        # quiet: a resident model is a machine still ready to answer, and the
        # face should say so however long the silence has been.
        face.set_mood(oled_face.MOOD_SLEEP)
        _was_asleep = True
        return

    _was_asleep = False

    # Only while the face is the screen: a yawn sets busy, and triggering one
    # under the dashboard would yank the face up mid-generation.
    if not active:
        exp = min_expires_in_s()
        if (exp is not None and exp < cfg("yawn_below_s")
                and now - _last_yawn_at >= cfg("yawn_every_s")):
            face.trigger_yawn()
            _last_yawn_at = now

    temp = gpu_temp_c()
    if temp is not None and temp >= cfg("gpu_hot_c"):
        # A warning outranks the rest, including how fast it is going.
        face.set_mood(oled_face.MOOD_HOT)
    elif status == "generating":
        if tps >= cfg("tps_high"):
            face.set_mood(oled_face.MOOD_EXCITED)
        elif tps <= cfg("tps_low"):
            face.set_mood(oled_face.MOOD_STRAINING)
        else:
            face.set_mood(oled_face.MOOD_NEUTRAL)
    elif now - LAST_ACTIVITY_AT > cfg("bored_after_s"):
        face.set_mood(oled_face.MOOD_BORED)
    else:
        face.set_mood(oled_face.MOOD_NEUTRAL)

def draw_stats_screen(now, status, tokens, tps):
    model = STATE["model_name"]
    ip = STATE["ip"]

    with canvas(device) as draw:
        draw.text((BASE_X, BASE_Y + 0 * LINE_HEIGHT), f"{model}", font=font, fill=1)
        draw.text((BASE_X, BASE_Y + 1 * LINE_HEIGHT), f"Tokens: {tokens}", font=font, fill=1)
        draw.text((BASE_X, BASE_Y + 2 * LINE_HEIGHT), f"TPS: {tps:.1f}", font=font, fill=1)

        if status in ("generating", "loading"):
            # Off the clock rather than a frame counter: the loop now runs at
            # FACE_FPS, which would spin v2's per-frame counter 7x too fast.
            dots = "." * (int(now * 2) % 3 + 1)
            label = "Loading" if status == "loading" else "Gen"
            draw.text((BASE_X, BASE_Y + 3 * LINE_HEIGHT), f"{label}{dots}", font=font, fill=1)
        else:
            draw.text((BASE_X, BASE_Y + 3 * LINE_HEIGHT), "Status:idle", font=font, fill=1)

        draw.text((BASE_X, BASE_Y + 4 * LINE_HEIGHT), f"IP: {ip}", font=font, fill=1)

        draw_nvidia_logo(draw)

def measure_fps(frames=20):
    """Report the achieved frame rate once at startup.

    Whether FACE_FPS is reachable depends on the I2C bus rate, which this
    process cannot read or change. Printing the measurement puts the answer in
    journalctl instead of leaving it to guesswork.
    """
    t0 = time.time()
    for _ in range(frames):
        with canvas(device) as draw:
            face.draw(draw)
    dt = time.time() - t0

    if dt > 0:
        print("OLED: %.1f fps achievable (%.1f ms/frame), FACE_FPS=%d"
              % (frames / dt, dt / frames * 1000.0, FACE_FPS))

_last_stats_draw = 0.0

# Which screen the last frame actually put on the panel. Published on /stats so
# the Deskbuddy tab can state what the OLED is showing instead of re-deriving
# it from the same inputs and getting the grace period subtly wrong.
_last_screen = "face"

def render_frame(now):
    """Draw one frame. Returns which screen won, "face" or "stats".

    Split out from the loop so the whole state machine can be driven off a
    synthetic clock without any hardware (see test_face_states.py).
    """
    global _last_stats_draw, _last_screen

    status, tokens, tps = request_status()
    active = (status in ("loading", "generating")
              or now - LAST_ACTIVITY_AT < cfg("grace_s"))

    # The mood machine runs in every mode, not just the ones that draw it:
    # /stats publishes the mood either way, and switching back to a mode that
    # shows the face must not land on one that stopped updating minutes ago.
    update_face(now, active, status, tps)
    face.update(now)

    mode = cfg("mode")
    if mode == "on" or (mode != "off"
                        and (face.busy or not active or now < _wake_hold_until)):
        with canvas(device) as draw:
            face.draw(draw)
        _last_screen = "face"
        return "face"

    if now - _last_stats_draw >= STATS_REDRAW_DT:
        # Redrawing the dashboard at FACE_FPS would put 7x the traffic on the
        # I2C bus to show identical pixels.
        draw_stats_screen(now, status, tokens, tps)
        _last_stats_draw = now
    _last_screen = "stats"
    return "stats"

def oled_loop():
    while True:
        now = time.time()
        try:
            render_frame(now)
        except Exception as e:
            print("OLED draw error:", e)

        time.sleep(max(0.0, FRAME_DT - (time.time() - now)))

# ---------------- MAIN ----------------
if __name__ == "__main__":
    load_face_config()
    threading.Thread(target=start_proxy, daemon=True).start()
    threading.Thread(target=poll_model_name, daemon=True).start()
    threading.Thread(target=poll_ip_address, daemon=True).start()
    threading.Thread(target=poll_system_stats, daemon=True).start()
    threading.Thread(target=poll_tegrastats, daemon=True).start()
    threading.Thread(target=poll_nvme_temp, daemon=True).start()
    threading.Thread(target=start_stats_server, daemon=True).start()
    measure_fps()
    oled_loop()

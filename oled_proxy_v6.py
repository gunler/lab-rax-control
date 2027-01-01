#!/usr/bin/env python3
"""Ollama proxy + OLED + ceiling LED ring, hosted on the Jetson.

Unchanged from v3: everything that crosses the proxy on 11435 is counted, the
resulting state drives the 128x64 OLED (numbers while Ollama works, an animated
face while it does not), and /stats on 11436 publishes the lot for the Pi's
dashboard.

v4 adds the second output device - ten WS2812Bs glued in a circle in the roof
of the LABRAX Mini. It is fed from the same state as the face and follows the
same precedence, so the ceiling and the panel never disagree: heat first, then
the token rate, then how long it has been quiet. The scenes live in
led_ring.py, the SPI encoding in ws2812_spi.py, and neither of them imports
anything that needs a Jetson - so both can be rendered and tested on a laptop.

Nothing about the strip can take the rest down. If SPI is not configured, or
spidev is missing, or the write fails, the animation keeps running against a
driver that drops frames and /led_config says why.

v5 publishes one more reading: how full the disk holding Ollama's models is.
Ollama's own API has no such figure, and the dashboard's MODELLER tab is where
models are downloaded and deleted, so it needs to know what there is room for.

v6 stops the proxy leaking. A client hanging up was never passed on to Ollama,
which keeps idle connections open, so every connection left threads and sockets
behind until the service hit its task limit and the listener on 11435 died.
"""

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

import led_ring
import oled_face
import ws2812_spi
from led_ring import Ring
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

# STATE["current"] is a single slot that the next generation overwrites, and
# status flips to idle the instant a request finishes - so neither survives long
# enough to answer "how long has it been quiet?". These do. Plain floats: a
# float store is atomic in CPython, so readers never need STATE_LOCK for them.
LAST_ACTIVITY_AT = 0.0   # a generation opened OR a token arrived - wakes the face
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

# The requests that produce tokens. Only these claim STATE["current"]: a client
# that lists models or embeds a document mid-answer must not blank the counter.
GENERATE_PATHS = frozenset((
    b"/api/chat", b"/api/generate",
    b"/v1/chat/completions", b"/v1/completions", b"/v1/responses",
))

def starts_generation(data):
    """True if these client bytes open an HTTP request that makes tokens."""
    parts = data[:200].split(b" ", 2)
    return (len(parts) == 3 and parts[0] == b"POST"
            and parts[1].split(b"?", 1)[0] in GENERATE_PATHS)

def count_line(r, line, now):
    """Update r from one line of a streamed answer. True if it was a token.

    Ollama's own API sends one JSON object per line. Its OpenAI-compatible API
    under /v1 sends server-sent events: the object after "data:", then [DONE].
    """
    sse = line.startswith(b"data:")
    if sse:
        line = line[5:].strip()
        if line == b"[DONE]":
            r.done = True
            r.ended = now
            return False

    obj = safe_json(line)
    if obj is None:
        return False

    if sse:
        # Exact counts, sent last and only if the client asked for them.
        usage = obj.get("usage")
        if isinstance(usage, dict):
            r.output_tokens = usage.get("completion_tokens") or r.output_tokens
            r.prompt_tokens = usage.get("prompt_tokens") or r.prompt_tokens
        # /v1/responses has no choices; its text comes in delta events.
        if str(obj.get("type", "")).endswith(".delta"):
            made = obj.get("delta")
        else:
            choice = (obj.get("choices") or [{}])[0]
            delta = choice.get("delta") or {}
            made = (choice.get("text") or delta.get("content")
                    or delta.get("reasoning") or delta.get("reasoning_content")
                    or delta.get("tool_calls"))
        if not made:
            return False
    elif obj.get("done"):
        r.done = True
        r.ended = now
        if "eval_count" in obj:
            r.output_tokens = obj["eval_count"]
        if "prompt_eval_count" in obj:
            r.prompt_tokens = obj["prompt_eval_count"]
        return False

    r.output_tokens += 1
    r.recent.append(now)
    return True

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

# ---------------- DISK SPACE (where Ollama keeps its models) ----------------
# None until the first reading, and replaced wholesale after that.
DISK_STATE = {"disk": None}
DISK_INTERVAL = 5.0

def ollama_models_dir():
    """Where Ollama stores its models, or the best guess at it.

    OLLAMA_MODELS is normally set in the ollama unit rather than in ours, so
    systemd is asked for it. That needs no privileges.
    """
    path = os.environ.get("OLLAMA_MODELS")
    if path:
        return path

    try:
        out = subprocess.run(
            ["systemctl", "show", "ollama", "-p", "Environment", "--value"],
            capture_output=True, timeout=5,
        ).stdout.decode(errors="replace")
        m = re.search(r'OLLAMA_MODELS=([^\s"]+)', out)
        if m:
            return m.group(1)
    except Exception:
        pass

    for path in ("/usr/share/ollama/.ollama/models",
                 os.path.expanduser("~/.ollama/models")):
        # The first belongs to the ollama user, and its parent can be closed to
        # us - so look for the home directory rather than the models in it.
        if os.path.isdir(path) or os.path.isdir(path.rsplit("/.ollama", 1)[0] + "/.ollama"):
            return path

    return "/usr/share/ollama"

def read_disk(path):
    """Disk usage for path, or for the nearest parent we are allowed to stat."""
    while True:
        try:
            usage = shutil.disk_usage(path)
            # free is what an unprivileged process can use. It is smaller than
            # total - used, because ext4 keeps some blocks back for root.
            return {"path": path, "total": usage.total, "free": usage.free}
        except OSError:
            parent = os.path.dirname(path)
            if parent == path:
                return None
            path = parent

def poll_disk():
    path = ollama_models_dir()
    while True:
        try:
            DISK_STATE["disk"] = read_disk(path)
        except Exception:
            DISK_STATE["disk"] = None

        time.sleep(DISK_INTERVAL)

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
        path = self.path.split("?")[0]
        if path not in ("/face_config", "/led_config"):
            self._send_json({"error": "not found"}, status=404)
            return

        try:
            length = int(self.headers.get("Content-Length") or 0)
            payload = json.loads(self.rfile.read(length) or b"{}")
        except (ValueError, TypeError):
            self._send_json({"error": "invalid JSON"}, status=400)
            return

        if path == "/led_config":
            self._apply(payload, sanitise_led_config, apply_led_config,
                        save_led_config, lambda: dict(LED_CONFIG))
        else:
            self._apply(payload, sanitise_face_config, apply_face_config,
                        save_face_config, lambda: dict(FACE_CONFIG))

    def _apply(self, payload, sanitiser, applier, saver, snapshot):
        clean, rejected = sanitiser(payload)
        if clean:
            applier(clean)
            try:
                saver()
            except OSError as e:
                # The new values are live either way; only persistence failed.
                self._send_json({"config": snapshot(), "applied": clean,
                                 "rejected": rejected,
                                 "warning": "not saved: %s" % e})
                return

        self._send_json({"config": snapshot(), "applied": clean,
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

        if path == "/led_config":
            body = {"config": dict(LED_CONFIG),
                    "defaults": dict(LED_DEFAULTS),
                    "limits": {k: list(v) for k, v in LED_LIMITS.items()},
                    "modes": list(LED_MODES),
                    "scenes": list(led_ring.SCENES)}
            # Everything except config/defaults/limits, so one GET answers both
            # "what is it set to" and "is it actually lit".
            body.update(led_status())
            self._send_json(body)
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
            # Same deal for the ceiling ring: a Pi running the older dashboard
            # simply never looks at this key.
            "led": led_status(),
            "disk": DISK_STATE["disk"],
        })

def start_stats_server():
    server = ThreadingHTTPServer(("0.0.0.0", STATS_PORT), StatsHandler)
    print("Stats HTTP server listening on", STATS_PORT)
    server.serve_forever()

# ---------------- PROXY ----------------
def hang_up(sock, how):
    """shutdown() that tolerates a socket that is already gone."""
    try:
        sock.shutdown(how)
    except OSError:
        pass

def handle_client(client_sock):
    # Finds clients that vanished without closing, such as a laptop going to
    # sleep. Without it the recv below would wait for them forever.
    client_sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
    for opt, value in (("TCP_KEEPIDLE", 60), ("TCP_KEEPINTVL", 15), ("TCP_KEEPCNT", 4)):
        if hasattr(socket, opt):
            client_sock.setsockopt(socket.IPPROTO_TCP, getattr(socket, opt), value)

    upstream_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)

    try:
        upstream_sock.connect(UPSTREAM)
    except OSError:
        client_sock.close()
        return

    # The generation running on this connection. None until there is one, and
    # replaced by the next one, since clients keep connections open.
    r = None

    def begin():
        nonlocal r
        global LAST_ACTIVITY_AT
        if r is not None:
            r.done = True
        r = RequestStats(id=_alloc_id(), model="unknown", started=time.time())

        # Marked here, not at the first token: waking from cold sleep means
        # Ollama has to load the model into VRAM first, which takes seconds
        # during which no bytes cross the proxy. Waiting for a token would leave
        # a sleeping face staring through the whole load.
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
                # Before it is sent on, so the answer cannot arrive first.
                if not is_upstream and starts_generation(data):
                    begin()
                try:
                    dst.sendall(data)
                except OSError:
                    break

                if is_upstream:
                    buf += data

                    while b"\n" in buf:
                        line, buf = buf.split(b"\n", 1)
                        line = line.strip()
                        if not line or r is None:
                            continue

                        now = time.time()
                        if count_line(r, line, now):
                            LAST_TOKEN_AT = now
                            LAST_ACTIVITY_AT = now
        except OSError:
            pass    # reset by peer: the same as a hang-up
        finally:
            # Pass the hang-up on, or the other direction blocks in recv
            # forever. Ollama also uses it to abort an abandoned generation.
            if is_upstream:
                hang_up(src, socket.SHUT_RDWR)
                hang_up(dst, socket.SHUT_RDWR)
            else:
                hang_up(dst, socket.SHUT_WR)

            if r is not None:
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
        # One failed connection must not end the loop: the service would look
        # healthy to systemd with nothing listening on 11435.
        try:
            client_sock, _ = server.accept()
        except OSError as e:
            print("proxy: accept failed:", e, flush=True)
            time.sleep(0.5)
            continue
        try:
            threading.Thread(target=handle_client, args=(client_sock,), daemon=True).start()
        except RuntimeError as e:
            print("proxy: dropped a connection:", e, flush=True)
            client_sock.close()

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

def sanitise(raw, defaults, limits, enums):
    """Split an incoming dict into (accepted, rejected-with-reasons).

    Shared by the face and the LED ring in v4. Both are the same problem - a
    handful of numbers with ranges plus one enum - and having written it twice
    the second copy would have been the one that fell behind.

    `enums` maps a key to the tuple of strings it accepts; everything else in
    `defaults` is numeric and must land inside its entry in `limits`.
    """
    clean, rejected = {}, {}

    for key, value in (raw or {}).items():
        if key not in defaults:
            rejected[key] = "unknown key"
            continue
        if key in enums:
            # Checked against the same tuple the dashboard builds its selector
            # from, so the two cannot drift.
            if value in enums[key]:
                clean[key] = value
            else:
                rejected[key] = "not one of %s" % ", ".join(enums[key])
            continue
        try:
            v = float(value)
        except (TypeError, ValueError):
            rejected[key] = "not a number"
            continue
        lo, hi = limits[key]
        if not (lo <= v <= hi):
            rejected[key] = "outside %g..%g" % (lo, hi)
            continue
        clean[key] = v

    return clean, rejected

def sanitise_face_config(raw):
    return sanitise(raw, FACE_DEFAULTS, FACE_LIMITS, {"mode": FACE_MODES})

def apply_face_config(values):
    global FACE_CONFIG
    merged = dict(FACE_CONFIG)
    merged.update(values)
    FACE_CONFIG = merged

def save_config_file(path, values):
    """Write via a temp file so a power cut cannot leave a truncated config."""
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(values, f, indent=2, sort_keys=True)
    os.replace(tmp, path)

def read_config_file(path):
    try:
        with open(path) as f:
            return json.load(f)
    except (OSError, ValueError):
        return None     # no file yet, or unreadable - defaults stand

def save_face_config():
    save_config_file(FACE_CONFIG_PATH, FACE_CONFIG)

def load_face_config():
    saved = read_config_file(FACE_CONFIG_PATH)
    if saved is None:
        return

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

# ============================================================
#  LED RING (10x WS2812B in the LABRAX Mini ceiling)
# ============================================================
# Same shape as the face: a state machine here picks a scene, led_ring.py knows
# what the scene looks like, and ws2812_spi.py knows how to get it onto a wire.
# It reads the signals the proxy already tracks - nothing new is polled - so the
# ceiling and the OLED are always saying the same thing about the machine.

LED_COUNT = 10

# 30 rather than the OLED's 15: this is a moving light in peripheral vision,
# where a low frame rate reads as a stutter rather than as a slow animation.
# It costs nothing - 90 bytes down an SPI port that is otherwise idle.
LED_FPS = 30
LED_FRAME_DT = 1.0 / LED_FPS

LED_CONFIG_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                               "led_config.json")

# Which picture the ring is showing, before any threshold gets a say:
#   auto    - reacts to the machine, the way the face does
#   thermal - the ring is a temperature dial, readable from the doorway
#   static  - a plain lamp in one colour
#   off     - dark, and the strip is actively cleared rather than left as it was
LED_MODES = ("auto", "thermal", "static", "off")

LED_DEFAULTS = {
    "mode": "auto",
    "brightness": 45.0,        # master level, %
    "sleep_brightness": 12.0,  # while asleep or bored - it is a room, not a lab
    "spin_s": 2.5,             # seconds per revolution at the base rate
    "comet_len": 4.0,          # tail length, in LEDs
    "origin_deg": 0.0,         # rotates the whole picture round the ceiling
    "reverse": 0.0,            # 1 if the data runs the other way round the ring
    "tps_high": 25.0,          # at or above: fast and cyan
    "tps_low": 5.0,            # at or below: slow and red
    "gpu_hot_c": 70.0,         # red pulse above this, outranks everything
    "bored_after_s": 60.0,     # quiet this long, with a model still resident
    "static_hue": 140.0,       # the lamp colour, in degrees
    "static_sat": 55.0,
    "thermal_min_c": 35.0,     # bottom of the dial
    "thermal_max_c": 80.0,     # top of it
    "max_ma": 500.0,           # power cap; see ws2812_spi.scale_for_power
}

LED_LIMITS = {
    "brightness": (0.0, 100.0),
    "sleep_brightness": (0.0, 100.0),
    "spin_s": (0.2, 120.0),
    "comet_len": (1.0, float(LED_COUNT)),
    "origin_deg": (0.0, 359.0),
    "reverse": (0.0, 1.0),
    "tps_high": (0.1, 10000.0),
    "tps_low": (0.0, 10000.0),
    "gpu_hot_c": (30.0, 120.0),
    "bored_after_s": (1.0, 86400.0),
    "static_hue": (0.0, 360.0),
    "static_sat": (0.0, 100.0),
    "thermal_min_c": (-20.0, 120.0),
    "thermal_max_c": (-20.0, 150.0),
    # Ten WS2812Bs at full white is about 610 mA. The ceiling of this range is
    # what the strip can draw, not what the header pin should be asked for -
    # going near it means giving the strip its own supply.
    "max_ma": (50.0, 1000.0),
}

# Replaced wholesale, never mutated in place - same reason as FACE_CONFIG.
LED_CONFIG = dict(LED_DEFAULTS)

ring = Ring(LED_COUNT)
strip = ws2812_spi.Strip(LED_COUNT)

def led_cfg(key):
    return LED_CONFIG[key]

def sanitise_led_config(raw):
    return sanitise(raw, LED_DEFAULTS, LED_LIMITS, {"mode": LED_MODES})

def apply_led_config(values):
    global LED_CONFIG
    merged = dict(LED_CONFIG)
    merged.update(values)
    LED_CONFIG = merged

    # The ring reads its own copy every frame, so hand it one that cannot then
    # be replaced underneath it.
    ring.configure(merged)
    strip.max_ma = merged["max_ma"]

def save_led_config():
    save_config_file(LED_CONFIG_PATH, LED_CONFIG)

def load_led_config():
    saved = read_config_file(LED_CONFIG_PATH)
    clean, rejected = sanitise_led_config(saved or {})
    # Applied even when there is no file: this is also what first pushes the
    # defaults into the Ring and the power cap into the driver.
    apply_led_config(clean)
    if rejected:
        print("led config: ignored %s" % rejected)

_led_was_asleep = False
_last_led_scene = led_ring.SCENE_SLEEP

# The last frame handed to the driver. Published on /stats so the dashboard can
# draw the ring as it actually is - the rack ceiling is not usually in front of
# whoever is looking at the page, and a second implementation of the animation
# in JavaScript would be a second thing to keep in step.
_last_led_pixels = [(0, 0, 0)] * LED_COUNT

def update_ring(now, active, status, tps):
    """Map the state the proxy already tracks onto a scene.

    Precedence matches update_face() deliberately: heat first, then the token
    rate, then how long it has been quiet. Two surfaces disagreeing about
    whether the GPU is hot would make both of them useless.
    """
    global _led_was_asleep

    ring.tps = tps
    ring.temp_c = gpu_temp_c()

    mode = led_cfg("mode")
    if mode != "auto":
        # The three fixed modes still run through set_scene, so switching to
        # one of them cross-fades instead of cutting.
        ring.set_scene({"off": led_ring.SCENE_OFF,
                        "static": led_ring.SCENE_STATIC,
                        "thermal": led_ring.SCENE_THERMAL}[mode])
        _led_was_asleep = False
        return

    if _led_was_asleep and active:
        ring.trigger_wake()
        _led_was_asleep = False
        return

    if ring.busy:
        return                    # let the wake sweep finish

    # Empty VRAM only counts as sleep when nothing is going on - the same
    # subtlety as the face: a cold load leaves /api/ps empty for seconds, and
    # calling that sleep would re-arm the wake sweep over and over.
    if not STATE["models"] and not active:
        ring.set_scene(led_ring.SCENE_SLEEP)
        _led_was_asleep = True
        return

    _led_was_asleep = False

    temp = ring.temp_c
    if temp is not None and temp >= led_cfg("gpu_hot_c"):
        ring.set_scene(led_ring.SCENE_HOT)
    elif status == "generating":
        ring.set_scene(led_ring.SCENE_GENERATING)
    elif status == "loading":
        ring.set_scene(led_ring.SCENE_LOADING)
    elif now - LAST_ACTIVITY_AT > led_cfg("bored_after_s"):
        ring.set_scene(led_ring.SCENE_BORED)
    else:
        ring.set_scene(led_ring.SCENE_NEUTRAL)

def render_led_frame(now):
    """Advance the ring one frame and push it. Returns the scene that won.

    Split out from the loop for the same reason render_frame() was: the whole
    state machine can then be driven off a synthetic clock with no hardware
    anywhere near it (see test_led_states.py).
    """
    global _last_led_scene, _last_led_pixels

    status, _tokens, tps = request_status()
    active = (status in ("loading", "generating")
              or now - LAST_ACTIVITY_AT < cfg("grace_s"))

    update_ring(now, active, status, tps)
    ring.update(now)

    strip.show(ring.pixels())

    # Taken back off the driver rather than kept from above, so what the page
    # draws is the frame after the power cap - the two differ exactly when the
    # cap is doing something, which is when you want to see it. Rebound, never
    # edited in place: the HTTP handler reads it without a lock and a list
    # being written under it would serialise as a torn frame.
    _last_led_pixels = strip.last_frame
    _last_led_scene = ring.scene
    return _last_led_scene

def led_loop():
    # A failure to open is not fatal and not retried in a tight loop: the
    # animation keeps running either way, /led_config reports why the light is
    # dark, and reopening happens when somebody restarts the service.
    if strip.open():
        print("LED ring: /dev/spidev%d.%d at %.1f MHz, %d LEDs"
              % (strip.bus, strip.device, strip.hz / 1e6, LED_COUNT))
    else:
        print("LED ring: no output (%s) - animating anyway" % strip.error)

    while True:
        now = time.time()
        try:
            render_led_frame(now)
        except Exception as e:
            print("LED draw error:", e)

        time.sleep(max(0.0, LED_FRAME_DT - (time.time() - now)))

def led_status():
    """What the dashboard needs to describe the strip, in one dict."""
    return {
        "scene": _last_led_scene,
        "count": LED_COUNT,
        "driver": "spi" if strip.ready else "none",
        # Deliberately not "error": every other endpoint here uses that key to
        # mean "this request failed", and the dashboard's config client keys
        # off it. A dark strip is a working answer to a working request.
        "driver_error": strip.error,
        # Below 1.0 the power cap is actively dimming the frame, which is worth
        # saying out loud - otherwise "brightness 100" quietly means 70.
        "power_scale": round(strip.last_factor, 3),
        "pixels": [list(p) for p in _last_led_pixels],
        "config": dict(LED_CONFIG),
    }

# ---------------- MAIN ----------------
if __name__ == "__main__":
    load_face_config()
    load_led_config()
    threading.Thread(target=start_proxy, daemon=True).start()
    threading.Thread(target=poll_model_name, daemon=True).start()
    threading.Thread(target=poll_ip_address, daemon=True).start()
    threading.Thread(target=poll_system_stats, daemon=True).start()
    threading.Thread(target=poll_tegrastats, daemon=True).start()
    threading.Thread(target=poll_nvme_temp, daemon=True).start()
    threading.Thread(target=poll_disk, daemon=True).start()
    threading.Thread(target=start_stats_server, daemon=True).start()
    # Its own thread rather than a second job inside oled_loop(): the two run
    # at different rates, and an I2C stall on the panel must not freeze the
    # ceiling light mid-comet.
    threading.Thread(target=led_loop, daemon=True).start()
    measure_fps()
    oled_loop()

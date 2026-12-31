"""Run the real lab_rax_control_v5.py on a dev machine, against a fake Jetson.

mock_pi_v2.py serves the page with made-up answers. That is no use for the
MODELLER tab, where most of what can go wrong is in the pi's own code. So this
one runs the actual Flask app, with RPi.GPIO stubbed out, and fakes what is on
the other side of the cable instead: an Ollama that remembers its models, the
stats server's /stats, and Hugging Face's file listing.

Nothing here leaves the machine, and nothing is downloaded: a fake pull only
counts upwards. Needs flask. Never deployed.

    python mock_pi_v3.py     ->  http://127.0.0.1:8099/#models
"""

import hashlib
import json
import sys
import threading
import time
import types
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PORT = 8099
GB = 1000 ** 3
DISK_TOTAL = 233 * GB
DISK_OTHER = int(61.6 * GB)

# RPi.GPIO only exists on a Pi. The app sets up its pins when it is imported.
_gpio = types.ModuleType("RPi.GPIO")
_gpio.BCM = _gpio.OUT = 0
_gpio.setwarnings = _gpio.setmode = _gpio.setup = lambda *a, **k: None
_gpio.cleanup = lambda *a, **k: None
_gpio.PWM = lambda *a: types.SimpleNamespace(
    start=lambda d: None, ChangeDutyCycle=lambda d: None, stop=lambda: None)
_rpi = types.ModuleType("RPi")
_rpi.GPIO = _gpio
sys.modules.setdefault("RPi", _rpi)
sys.modules.setdefault("RPi.GPIO", _gpio)

import lab_rax_control_v5 as APP                            # noqa: E402


def sha(text):
    return hashlib.sha256(text.encode()).hexdigest()


class FakeOllama:
    """The state behind the fake endpoints. Weights are named, never stored."""

    def __init__(self):
        self.lock = threading.Lock()
        self.models = {}
        self.loaded = []
        self.calls = []              # (method, path, body), for the tests
        self.pull_bytes_s = 60 * 1000 ** 2
        self.pull_size = int(2.5 * GB)
        self.pull_error = None
        self.pull_silent = False     # accept the pull, then say nothing
        self.pulling = 0             # bytes of the pull in progress
        self.aborted = 0             # pulls whose client went away

    def add(self, name, gb, max_ctx, params, quant="Q4_K_M", num_ctx=None,
            blob=None, parent=""):
        self.models[name] = {
            "size": int(gb * GB), "max_ctx": max_ctx, "params": params,
            "quant": quant, "num_ctx": num_ctx, "parent": parent,
            "blob": blob or sha("weights " + name)}

    def version(self, base, name, num_ctx):
        self.models[name] = dict(self.models[base], num_ctx=num_ctx, parent=base)

    def find(self, name):
        want = APP.canonical_name(name)
        for key in self.models:
            if APP.canonical_name(key) == want:
                return key
        return None

    def disk(self):
        with self.lock:
            blobs = {m["blob"]: m["size"] for m in self.models.values()}
        used = DISK_OTHER + sum(blobs.values()) + self.pulling
        return {"path": "/usr/share/ollama/.ollama/models",
                "total": DISK_TOTAL, "free": DISK_TOTAL - used}


OLLAMA = FakeOllama()


def sample_models(o=OLLAMA):
    o.add("deepseek-r1:8b", 5.2, 131072, "8.2B")
    o.add("gemma3:4b", 3.3, 131072, "4.3B")
    o.add("llama3.2:3b", 2.0, 131072, "3.2B")
    o.version("llama3.2:3b", "llama3.2-16k:latest", 16384)
    o.add("mistral:7b", 4.4, 32768, "7.2B")
    o.add("qwen2.5-coder:7b", 4.7, 32768, "7.6B")
    o.version("qwen2.5-coder:7b", "qwen-coder-32k:latest", 32768)
    o.loaded = ["llama3.2-16k:latest"]


# What Hugging Face's tree API returns, including everything that has to be
# filtered away.
HF_FILES = [
    {"type": "file", "path": "README.md", "size": 9000},
    {"type": "directory", "path": "original", "size": 0},
] + [
    {"type": "file", "path": path, "size": int(gb * GB),
     "lfs": {"size": int(gb * GB)}}
    for path, gb in (
        ("Llama-3.2-3B-Instruct-Q4_K_M.gguf", 2.02),
        ("Llama-3.2-3B-Instruct-Q5_K_M.gguf", 2.32),
        ("Llama-3.2-3B-Instruct-Q6_K.gguf", 2.64),
        ("Llama-3.2-3B-Instruct-Q8_0.gguf", 3.42),
        ("Llama-3.2-3B-Instruct-f16.gguf", 6.43),
        ("mmproj-model-f16.gguf", 0.6),
        ("Llama-3.2-3B-Instruct-F32-00001-of-00002.gguf", 6.0),
        ("Llama-3.2-3B-Instruct-F32-00002-of-00002.gguf", 6.0),
    )
]


class Jetson(BaseHTTPRequestHandler):
    """Ollama, the stats server and Hugging Face, all on one port."""

    def log_message(self, *a):
        pass

    def _json(self, obj, status=200):
        body = json.dumps(obj).encode()
        self.send_response(status)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _body(self):
        raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        body = json.loads(raw or b"{}")
        OLLAMA.calls.append((self.command, self.path, body))
        return body

    def do_GET(self):
        path = self.path.split("?")[0]

        if path == "/api/tags":
            with OLLAMA.lock:
                self._json({"models": [
                    {"name": n, "size": m["size"],
                     "digest": sha("%s %s" % (n, sorted(m.items()))),
                     "details": {"parameter_size": m["params"],
                                 "quantization_level": m["quant"]}}
                    for n, m in OLLAMA.models.items()]})
        elif path == "/stats":
            self._json({"disk": OLLAMA.disk(), "status": "idle", "tokens": 0,
                        "prompt_tokens": 0, "tps": 0.0,
                        "models": loaded_models(),
                        "system": {"temps_c": {"cpu": 51.0, "gpu": 58.0},
                                   "nvme_c": 41.0, "power_w": 12.4,
                                   "swap_used_mb": 512, "swap_total_mb": 16384,
                                   "swap_cached_mb": 48,
                                   "cpu_percent": 22.0, "gpu_percent": 61,
                                   "per_core": [10, 30, 20, 25, 5, 8],
                                   "load_avg": [1.2, 1.1, 0.9],
                                   "ram_used_mb": 2900.0, "ram_total_mb": 7600.0,
                                   "ram_percent": 38.0,
                                   "ollama_process": {"cpu_percent": 3.2,
                                                      "threads": 24,
                                                      "rss_mb": 980.0}}})
        elif path.startswith("/hf/"):
            if "saknas" in path:
                self._json({"error": "Repository not found"}, 401)
            else:
                self._json(HF_FILES)
        else:
            self._json({"error": "not found"}, 404)

    def do_DELETE(self):
        name = self._body().get("model")
        with OLLAMA.lock:
            key = OLLAMA.find(name)
            if key:
                del OLLAMA.models[key]
        if key:
            self._json({})
        else:
            self._json({"error": "model '%s' not found" % name}, 404)

    def do_POST(self):
        body = self._body()
        name = body.get("model")
        key = OLLAMA.find(name)

        if self.path == "/api/show":
            m = OLLAMA.models.get(key)
            if not m:
                self._json({"error": "model '%s' not found" % name}, 404)
                return
            params = ['stop                           "<|eot_id|>"']
            if m["num_ctx"]:
                params.append("num_ctx                        %d" % m["num_ctx"])
            self._json({
                "parameters": "\n".join(params),
                "modelfile": "# Modelfile generated by \"ollama show\"\n"
                             "# FROM %s\n\nFROM /usr/share/ollama/.ollama/models"
                             "/blobs/sha256-%s\nTEMPLATE x\n" % (key, m["blob"]),
                "details": {"parent_model": m["parent"]},
                "model_info": {"general.architecture": "llama",
                               "llama.context_length": m["max_ctx"]}})
        elif self.path == "/api/create":
            with OLLAMA.lock:
                full = name if ":" in name else name + ":latest"
                OLLAMA.version(OLLAMA.find(body["from"]), full,
                               body["parameters"]["num_ctx"])
            self._json({"status": "success"})
        elif self.path == "/api/generate":      # keep_alive 0: unload
            OLLAMA.loaded = [n for n in OLLAMA.loaded if n != key]
            self._json({"done": True})
        elif self.path == "/api/pull":
            self._pull(name)
        else:
            self._json({"error": "not found"}, 404)

    def _pull(self, name):
        self.send_response(200)
        self.end_headers()

        def say(**msg):
            self.wfile.write(json.dumps(msg).encode() + b"\n")
            self.wfile.flush()

        try:
            say(status="pulling manifest")
            if OLLAMA.pull_error:
                say(error=OLLAMA.pull_error)
                return
            while OLLAMA.pull_silent:
                time.sleep(0.05)

            total, step = OLLAMA.pull_size, 0.1
            while OLLAMA.pulling < total:
                say(status="pulling abc", digest="sha256:abc", total=total,
                    completed=OLLAMA.pulling)
                time.sleep(step)
                OLLAMA.pulling = min(total, OLLAMA.pulling
                                     + int(OLLAMA.pull_bytes_s * step))
            say(status="pulling abc", digest="sha256:abc", total=total,
                completed=total)
            say(status="pulling def", digest="sha256:def", total=500, completed=500)
            say(status="verifying sha256 digest")
            say(status="writing manifest")
            with OLLAMA.lock:
                full = name if ":" in name.split("/")[-1] else name + ":latest"
                OLLAMA.add(full, total / GB, 131072, "3.8B")
            say(status="success")
        except OSError:
            OLLAMA.aborted += 1
        finally:
            OLLAMA.pulling = 0


def loaded_models():
    out = []
    for n in OLLAMA.loaded:
        m = OLLAMA.models.get(n)
        if m:
            out.append({"name": n, "size": m["size"], "size_vram": m["size"],
                        "processor": "100% GPU", "expires_in_s": 240.0,
                        "context_length": m["num_ctx"] or 4096})
    return out


def connect(jetson_port):
    """Point the app at the fake Jetson instead of at the cable."""
    ports = ((jetson_port, "direct"),)
    APP.BENCH_PORTS_META = APP.BENCH_PORTS_INFER = ports
    APP.STATS_PORT = jetson_port
    APP.HF_API = "http://127.0.0.1:%d/hf/%%s" % jetson_port
    APP.state_set(link={"name": "cable", "ip": "127.0.0.1",
                        "control_master": False},
                  jetson_online=True, pi_temp=44.5, pi_ip="192.168.10.16")


def start_jetson():
    server = ThreadingHTTPServer(("127.0.0.1", 0), Jetson)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    connect(server.server_address[1])
    return server


if __name__ == "__main__":
    sample_models()
    start_jetson()
    threading.Thread(target=APP.poll_otop, daemon=True).start()
    print("mock pi on http://127.0.0.1:%d/#models" % PORT)
    APP.app.run(host="127.0.0.1", port=PORT, threaded=True)

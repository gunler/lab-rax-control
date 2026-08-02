"""Serve templates/index_v3.html against a fake pi, on any dev machine.

Neither real server runs on a laptop: lab_rax_control_v3.py imports RPi.GPIO and
oled_proxy_v3.py imports luma and opens the Jetson's logo bitmap. So this stands
in for the pi - the real page, real JS, made-up readings - which is enough to
click through every control and see what a value change actually does.

Development tool. Never deployed, like preview_face.py and the test scripts.

    python mock_pi.py     ->  http://127.0.0.1:8099/
"""

import json
import os
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PAGE = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                    "templates", "index_v3.html")
PORT = 8099

# Mirrors what oled_proxy_v3.py's /face_config returns, including the ranges the
# DESKBUDDY tab builds its fields from.
FACE = {
    "config": {"mode": "hybrid", "grace_s": 10.0, "wake_hold_s": 10.0,
               "bored_after_s": 60.0, "yawn_below_s": 60.0, "yawn_every_s": 10.0,
               "gpu_hot_c": 70.0, "tps_high": 25.0, "tps_low": 5.0},
    "defaults": {"mode": "hybrid", "grace_s": 10.0, "wake_hold_s": 10.0,
                 "bored_after_s": 60.0, "yawn_below_s": 60.0, "yawn_every_s": 10.0,
                 "gpu_hot_c": 70.0, "tps_high": 25.0, "tps_low": 5.0},
    "limits": {"grace_s": [0.0, 600.0], "wake_hold_s": [0.0, 600.0],
               "bored_after_s": [1.0, 86400.0], "yawn_below_s": [0.0, 86400.0],
               "yawn_every_s": [1.0, 3600.0], "gpu_hot_c": [30.0, 120.0],
               "tps_high": [0.1, 10000.0], "tps_low": [0.0, 10000.0]},
    "modes": ["hybrid", "on", "off"],
    "moods": ["bored", "excited", "hot", "neutral", "sleep", "straining", "waking"],
    "mood": "bored",
}

MODEL = {"name": "gpt-oss:20b", "size": 13780000000, "size_vram": 13780000000,
         "processor": "100% GPU", "context_length": 8192, "expires_in_s": 240.0}

STATE = {"models": [dict(MODEL)], "screen": "face", "started": time.time()}

# Unloading for real would leave the harness with nothing to unload again. The
# model comes back after a while so the button stays clickable.
RELOAD_AFTER = 20.0


def restore_model():
    time.sleep(RELOAD_AFTER)
    STATE["models"] = [dict(MODEL)]


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _json(self, obj, status=200):
        body = json.dumps(obj).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        path = self.path.split("?")[0]

        if path == "/":
            with open(PAGE, "rb") as f:
                body = f.read()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            # Read from disk per request and never cached, so editing the
            # template and reloading is the whole dev loop. Without this the
            # browser reuses the document it already has and CSS changes look
            # like they did nothing.
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return

        if path == "/face_config":
            self._json(FACE)
            return

        if path == "/data":
            self._json(self.fake_data())
            return

        if path == "/bench/prompts":
            self._json({"prompts": [], "default_temp": 0.7, "default_ctx": 4096,
                        "default_review": ""})
            return

        if path == "/bench/history":
            self._json({"history": []})
            return

        if path == "/bench/state":
            self._json({"state": "idle", "slots": [], "prompt_key": "code",
                        "started": None})
            return

        if path == "/bench/models":
            self._json({"models": [], "upstream": "direct", "loaded": None,
                        "error": None})
            return

        # The fan controls are GET and answer plain text.
        if path.split("/")[1] in ("set_mode", "set_duty", "set_sensor",
                                  "toggle_jetson"):
            self.send_response(200)
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"OK")
            return

        self._json({"error": "not found"}, 404)

    def do_POST(self):
        path = self.path.split("?")[0]
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) or b"{}"

        if path == "/face_config":
            self._json(self.apply_face(json.loads(raw)))
            return

        if path == "/ollama/unload":
            names = [m["name"] for m in STATE["models"]]
            if not names:
                self._json({"error": "ingen modell är laddad"}, 409)
                return
            STATE["models"] = []
            threading.Thread(target=restore_model, daemon=True).start()
            self._json({"unloaded": names, "error": None})
            return

        if path.startswith("/restart/"):
            self._json({"ok": True})
            return

        self._json({"error": "not found"}, 404)

    def apply_face(self, payload):
        """The proxy's own validation, so refusals look the way they really do."""
        applied, rejected = {}, {}

        for key, value in payload.items():
            if key == "mode":
                if value in FACE["modes"]:
                    applied[key] = value
                else:
                    rejected[key] = "not one of %s" % ", ".join(FACE["modes"])
                continue

            limit = FACE["limits"].get(key)
            if limit is None:
                rejected[key] = "unknown key"
                continue
            try:
                v = float(value)
            except (TypeError, ValueError):
                rejected[key] = "not a number"
                continue
            if not (limit[0] <= v <= limit[1]):
                rejected[key] = "outside %g..%g" % (limit[0], limit[1])
                continue
            applied[key] = v

        FACE["config"].update(applied)
        FACE["mood"] = "sleep" if not STATE["models"] else "bored"
        STATE["screen"] = {"on": "face", "off": "stats"}.get(
            FACE["config"]["mode"], "face")

        return {"config": dict(FACE["config"]), "applied": applied,
                "rejected": rejected}

    def fake_data(self):
        models = STATE["models"]
        return {
            "pi": {"temp": 44.5, "ip": "192.168.10.16", "started": STATE["started"]},
            "jetson": {"ip": "192.168.50.2", "link": "cable",
                       "link_fallback": False, "control_master": True,
                       "online": True, "enabled": True,
                       "cpu": 51.2, "gpu": 58.0, "nvme": 41.0,
                       "soc0": 49.0, "soc1": 48.0, "soc2": 47.0,
                       "power": 12.4, "cpu_load": 22.0, "gpu_load": 61.0,
                       "swap_used_mb": 512, "swap_total_mb": 16384,
                       "swap_cached_mb": 48, "source": "stats"},
            "models": models,
            "models_source": "stats",
            "ollama": {"model": models[0]["name"] if models else "No model running",
                       "ctx": models[0]["context_length"] if models else None,
                       "processor": models[0]["processor"] if models else None},
            "bridge": {"online": True, "mqtt": True},
            "otop": {
                "model": models[0]["name"] if models else "None",
                "models": models,
                "ip": "192.168.10.38", "status": "idle",
                "tokens": 812, "prompt_tokens": 96, "tps": 0.0,
                "system": {"cpu_percent": 22.0, "per_core": [10, 30, 20, 25],
                           "load_avg": [1.2, 1.1, 0.9], "ram_used_mb": 9000,
                           "ram_total_mb": 62000, "ram_percent": 14.5,
                           "gpu_percent": 61,
                           "ollama_process": {"cpu_percent": 3.2, "threads": 24,
                                              "rss_mb": 980.0}},
                "face": {"mood": "sleep" if not models else FACE["mood"],
                         "screen": STATE["screen"],
                         "config": dict(FACE["config"])},
            },
            "fan": {"duty": 25, "mode": "AUTO", "manual_duty": 0,
                    "sensor": "highest", "control_temp": 58.0,
                    "control_source": "jetson gpu"},
        }


if __name__ == "__main__":
    print("mock pi on http://127.0.0.1:%d/" % PORT)
    ThreadingHTTPServer(("127.0.0.1", PORT), Handler).serve_forever()

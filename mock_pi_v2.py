"""Serve templates/index_v4.html against a fake pi, on any dev machine.

Same job as mock_pi.py, extended for the LED-STRIP tab. Neither real server
runs on a laptop - lab_rax_control_v4.py imports RPi.GPIO and oled_proxy_v4.py
imports luma - so this stands in for the pi: the real page, real JS, made-up
readings.

The ring is not made up. led_ring.py needs no hardware, so this runs the actual
Ring the Jetson runs, at the real frame rate, and publishes its pixels the way
oled_proxy does. The scene cycles on a timer so every state shows up without
having to fake an Ollama request - which makes this the fastest way to see a
change to a scene, short of deploying it.

Development tool. Never deployed, like preview_led.py and the test scripts.

    python mock_pi_v2.py     ->  http://127.0.0.1:8099/
"""

import json
import os
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import led_ring
from led_ring import Ring

PAGE = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                    "templates", "index_v4.html")
PORT = 8099

# Mirrors what oled_proxy_v4.py's /face_config returns, including the ranges the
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

# Kept byte for byte in step with LED_DEFAULTS / LED_LIMITS in oled_proxy_v4.py.
# A knob that exists here and not there is a control that works all afternoon on
# a laptop and is refused the moment it reaches the Jetson.
LED_DEFAULTS = {
    "mode": "auto", "brightness": 45.0, "sleep_brightness": 12.0,
    "spin_s": 2.5, "comet_len": 4.0, "origin_deg": 0.0, "reverse": 0.0,
    "tps_high": 25.0, "tps_low": 5.0, "gpu_hot_c": 70.0, "bored_after_s": 60.0,
    "static_hue": 140.0, "static_sat": 55.0,
    "thermal_min_c": 35.0, "thermal_max_c": 80.0, "max_ma": 500.0,
}

LED_LIMITS = {
    "brightness": [0.0, 100.0], "sleep_brightness": [0.0, 100.0],
    "spin_s": [0.2, 120.0], "comet_len": [1.0, 10.0],
    "origin_deg": [0.0, 359.0], "reverse": [0.0, 1.0],
    "tps_high": [0.1, 10000.0], "tps_low": [0.0, 10000.0],
    "gpu_hot_c": [30.0, 120.0], "bored_after_s": [1.0, 86400.0],
    "static_hue": [0.0, 360.0], "static_sat": [0.0, 100.0],
    "thermal_min_c": [-20.0, 120.0], "thermal_max_c": [-20.0, 150.0],
    "max_ma": [50.0, 1000.0],
}

LED_MODES = ["auto", "thermal", "static", "off"]

LED = {"config": dict(LED_DEFAULTS)}

MODEL = {"name": "gpt-oss:20b", "size": 13780000000, "size_vram": 13780000000,
         "processor": "100% GPU", "context_length": 8192, "expires_in_s": 240.0}

STATE = {"models": [dict(MODEL)], "screen": "face", "started": time.time(),
         "pixels": [[0, 0, 0]] * 10, "scene": "sleep", "tps": 0.0,
         "gpu_c": 58.0}

RELOAD_AFTER = 20.0

# Seconds per step through the fake life of the machine, so every scene turns
# up without anyone having to send a prompt at a Jetson that is not here.
CYCLE = [
    ("sleep", 0.0, 58.0),
    ("waking", 0.0, 58.0),
    ("loading", 0.0, 58.0),
    ("generating", 4.0, 62.0),
    ("generating", 40.0, 66.0),
    ("neutral", 0.0, 58.0),
    ("bored", 0.0, 58.0),
    ("hot", 0.0, 78.0),
]
CYCLE_S = 6.0


def restore_model():
    time.sleep(RELOAD_AFTER)
    STATE["models"] = [dict(MODEL)]


def ring_loop():
    """The real Ring, driven by the fake cycle. 20 fps is plenty for a page."""
    ring = Ring(10)
    ring.configure(LED["config"])
    step = -1
    t0 = time.time()

    while True:
        now = time.time()
        want = int((now - t0) / CYCLE_S) % len(CYCLE)

        if want != step:
            step = want
            scene, tps, gpu = CYCLE[step]
            STATE["tps"] = tps
            STATE["gpu_c"] = gpu

        scene, tps, gpu = CYCLE[step]
        ring.configure(LED["config"])
        ring.tps = tps
        ring.temp_c = gpu

        mode = LED["config"]["mode"]
        if mode == "auto":
            if scene == "waking":
                if not ring.busy and ring.scene != "waking":
                    ring.trigger_wake()
            elif not ring.busy:
                ring.set_scene(scene)
        else:
            ring.set_scene({"off": "off", "static": "static",
                            "thermal": "thermal"}[mode])

        ring.update(now)
        STATE["pixels"] = [list(p) for p in ring.pixels()]
        STATE["scene"] = ring.scene
        time.sleep(0.05)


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
            # template and reloading is the whole dev loop.
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return

        if path == "/face_config":
            self._json(FACE)
            return

        if path == "/led_config":
            self._json(self.led_body())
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

        if path == "/led_config":
            self._json(self.apply_led(json.loads(raw)))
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

    def validate(self, payload, defaults, limits, modes):
        """The proxy's own validation, so refusals look the way they really do."""
        applied, rejected = {}, {}

        for key, value in payload.items():
            if key not in defaults:
                rejected[key] = "unknown key"
                continue
            if key == "mode":
                if value in modes:
                    applied[key] = value
                else:
                    rejected[key] = "not one of %s" % ", ".join(modes)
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
            applied[key] = v

        return applied, rejected

    def apply_face(self, payload):
        applied, rejected = self.validate(payload, FACE["defaults"],
                                          FACE["limits"], FACE["modes"])
        FACE["config"].update(applied)
        FACE["mood"] = "sleep" if not STATE["models"] else "bored"
        STATE["screen"] = {"on": "face", "off": "stats"}.get(
            FACE["config"]["mode"], "face")

        return {"config": dict(FACE["config"]), "applied": applied,
                "rejected": rejected}

    def apply_led(self, payload):
        applied, rejected = self.validate(payload, LED_DEFAULTS, LED_LIMITS,
                                          LED_MODES)
        # Replaced wholesale, the way oled_proxy does it - the ring thread reads
        # this without a lock.
        merged = dict(LED["config"])
        merged.update(applied)
        LED["config"] = merged

        return {"config": dict(merged), "applied": applied, "rejected": rejected}

    def led_status(self):
        return {"scene": STATE["scene"], "count": 10, "driver": "none",
                "driver_error": "spidev saknas (mock_pi_v2)", "power_scale": 1.0,
                "pixels": STATE["pixels"], "config": dict(LED["config"])}

    def led_body(self):
        body = {"config": dict(LED["config"]), "defaults": dict(LED_DEFAULTS),
                "limits": {k: list(v) for k, v in LED_LIMITS.items()},
                "modes": list(LED_MODES), "scenes": list(led_ring.SCENES)}
        body.update(self.led_status())
        return body

    def fake_data(self):
        models = STATE["models"]
        return {
            "pi": {"temp": 44.5, "ip": "192.168.10.16", "started": STATE["started"]},
            "jetson": {"ip": "192.168.50.2", "link": "cable",
                       "link_fallback": False, "control_master": True,
                       "online": True, "enabled": True,
                       "cpu": 51.2, "gpu": STATE["gpu_c"], "nvme": 41.0,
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
                "tokens": 812, "prompt_tokens": 96, "tps": STATE["tps"],
                "system": {"cpu_percent": 22.0, "per_core": [10, 30, 20, 25],
                           "load_avg": [1.2, 1.1, 0.9], "ram_used_mb": 9000,
                           "ram_total_mb": 62000, "ram_percent": 14.5,
                           "gpu_percent": 61,
                           "ollama_process": {"cpu_percent": 3.2, "threads": 24,
                                              "rss_mb": 980.0}},
                "face": {"mood": "sleep" if not models else FACE["mood"],
                         "screen": STATE["screen"],
                         "config": dict(FACE["config"])},
                "led": self.led_status(),
            },
            "fan": {"duty": 25, "mode": "AUTO", "manual_duty": 0,
                    "sensor": "highest", "control_temp": 58.0,
                    "control_source": "jetson gpu"},
        }


if __name__ == "__main__":
    threading.Thread(target=ring_loop, daemon=True).start()
    print("mock pi on http://127.0.0.1:%d/" % PORT)
    ThreadingHTTPServer(("127.0.0.1", PORT), Handler).serve_forever()

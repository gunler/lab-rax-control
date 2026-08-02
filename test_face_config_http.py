"""Exercise /stats and /face_config over a real socket, with luma stubbed.

The Deskbuddy tab will drive these endpoints, so this pins down the contract it
gets to rely on: /stats keeps every field the Pi already reads, /face_config
round-trips, bad values are refused rather than reaching the render loop, and a
setting survives a restart.

    python test_face_config_http.py
"""

import json
import os
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request

# Importing the state test installs the luma stubs as a side effect, so this
# file does not have to repeat them.
import test_face_states                            # noqa: F401
import oled_proxy_v3 as P

PORT = 21436
BASE = "http://127.0.0.1:%d" % PORT

FAILURES = []


def check(label, ok, detail=""):
    print("  %-4s %s%s" % ("ok" if ok else "FAIL", label,
                           "" if ok else "   <- " + detail))
    if not ok:
        FAILURES.append(label)


def request(path, obj=None):
    """Return (status, parsed body) for a GET, or a POST when obj is given."""
    if obj is None:
        req = urllib.request.Request(BASE + path)
    else:
        data = obj if isinstance(obj, bytes) else json.dumps(obj).encode()
        req = urllib.request.Request(
            BASE + path, data=data,
            headers={"Content-Type": "application/json"}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=3) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read())


def main():
    tmp = tempfile.mkdtemp(prefix="facecfg")
    P.FACE_CONFIG_PATH = os.path.join(tmp, "face_config.json")
    P.STATS_PORT = PORT
    threading.Thread(target=P.start_stats_server, daemon=True).start()
    time.sleep(0.5)

    print("\n1. /stats is unchanged for existing readers")
    status, body = request("/stats")
    check("200", status == 200, str(status))
    check("every v2 field is still there",
          set(body) >= {"model", "models", "ip", "status", "tokens",
                        "prompt_tokens", "tps", "system"},
          str(sorted(body)))
    check("plus an additive face block",
          "face" in body and set(body["face"]) == {"mood", "screen", "config"},
          str(body.get("face")))

    print("\n2. /face_config round-trips")
    status, body = request("/face_config")
    check("returns config, defaults, limits, modes and the live mood",
          status == 200 and set(body) == {"config", "defaults", "limits",
                                          "modes", "moods", "mood"},
          "%s %s" % (status, sorted(body)))
    check("the mode list the tab builds its selector from",
          body.get("modes") == ["hybrid", "on", "off"], str(body.get("modes")))

    status, body = request("/face_config",
                           {"tps_high": 33, "gpu_hot_c": 500, "bogus": 1})
    check("applies the valid value",
          status == 200 and body["applied"] == {"tps_high": 33.0},
          str(body.get("applied")))
    check("refuses out-of-range and unknown keys",
          set(body["rejected"]) == {"gpu_hot_c", "bogus"}, str(body.get("rejected")))
    check("the render loop sees it immediately",
          P.cfg("tps_high") == 33.0, str(P.cfg("tps_high")))
    check("an out-of-range value never reached the config",
          P.cfg("gpu_hot_c") == P.FACE_DEFAULTS["gpu_hot_c"], str(P.cfg("gpu_hot_c")))

    print("\n3. the display mode goes the same way")
    status, body = request("/face_config", {"mode": "on"})
    check("a known mode is applied",
          status == 200 and body["applied"] == {"mode": "on"}, str(body.get("applied")))
    check("the render loop sees it", P.cfg("mode") == "on", str(P.cfg("mode")))
    status, body = request("/face_config", {"mode": "sideways"})
    check("an unknown mode is refused, not applied",
          set(body["rejected"]) == {"mode"} and P.cfg("mode") == "on",
          "%s %s" % (body.get("rejected"), P.cfg("mode")))
    request("/face_config", {"mode": "hybrid"})

    print("\n4. it survives a restart")
    with open(P.FACE_CONFIG_PATH) as f:
        saved = json.load(f)
    check("written to disk", saved.get("tps_high") == 33.0, "not saved")
    check("the mode is written with it", saved.get("mode") == "hybrid",
          str(saved.get("mode")))
    P.FACE_CONFIG = dict(P.FACE_DEFAULTS)
    P.load_face_config()
    check("reloaded on startup", P.cfg("tps_high") == 33.0, str(P.cfg("tps_high")))

    print("\n5. bad requests are refused, not fatal")
    check("unknown GET is 404", request("/nope")[0] == 404)
    check("unknown POST is 404", request("/nope", {})[0] == 404)
    check("malformed JSON is 400", request("/face_config", b"not json")[0] == 400)
    status, _ = request("/stats")
    check("the server is still serving afterwards", status == 200, str(status))

    print("\n%s" % ("all checks passed" if not FAILURES
                    else "%d FAILED: %s" % (len(FAILURES), ", ".join(FAILURES))))
    return 1 if FAILURES else 0


if __name__ == "__main__":
    sys.exit(main())

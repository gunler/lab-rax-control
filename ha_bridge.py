#!/usr/bin/env python3
"""Home Assistant bridge for the lab rack controller.

Polls lab_rax_control_v2.py's /data endpoint and republishes it over MQTT using
Home Assistant's discovery protocol, so the rack shows up as two proper devices
with real entities instead of a web page you have to go and look at.

Deliberately a separate process: the fan controller regulates actual cooling, so
it keeps neither an MQTT dependency nor a new way to fall over. This bridge can
be restarted, or die, without the fans noticing.

Credentials come from the environment or an untracked config file - see
ha_bridge.conf.example. Nothing secret belongs in this file.
"""

import json
import logging
import os
import signal
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

import paho.mqtt.client as mqtt

# paho-mqtt 2.0 refuses to construct a Client without being told which callback
# generation you wrote against, and changed the callback signatures for the new
# one. Debian ships 1.6.1, a pip/venv install gets 2.x - asking for VERSION1
# explicitly keeps the callbacks below correct on both.
def new_mqtt_client():
    api = getattr(mqtt, "CallbackAPIVersion", None)
    return mqtt.Client(api.VERSION1) if api else mqtt.Client()

# ============================
#  CONFIG
# ============================

CONFIG_PATHS = (
    os.path.expanduser("~/.config/labrax/ha_bridge.conf"),
    os.path.join(os.path.dirname(os.path.abspath(__file__)), "ha_bridge.conf"),
)

def load_config():
    """Environment wins; a simple KEY=value file fills in the rest."""
    cfg = {}

    for path in CONFIG_PATHS:
        try:
            with open(path) as f:
                for line in f:
                    line = line.strip()
                    if not line or line.startswith("#") or "=" not in line:
                        continue
                    key, _, value = line.partition("=")
                    cfg[key.strip()] = value.strip().strip('"').strip("'")
            break
        except OSError:
            continue

    cfg.update({k: v for k, v in os.environ.items() if k.startswith("LABRAX_")})
    return cfg

CFG = load_config()

def cfg_get(name, default=None):
    return CFG.get("LABRAX_" + name, default)

DATA_URL = cfg_get("DATA_URL", "http://127.0.0.1:5000/data")
CONTROL_BASE = cfg_get("CONTROL_BASE", "http://127.0.0.1:5000")

MQTT_HOST = cfg_get("MQTT_HOST", "")
MQTT_PORT = int(cfg_get("MQTT_PORT", "1883"))
MQTT_USER = cfg_get("MQTT_USER", "")
MQTT_PASS = cfg_get("MQTT_PASS", "")

BASE_TOPIC = cfg_get("BASE_TOPIC", "labrax")
DISCOVERY_PREFIX = cfg_get("DISCOVERY_PREFIX", "homeassistant")

INTERVAL = float(cfg_get("INTERVAL", "10"))
HTTP_TIMEOUT = float(cfg_get("HTTP_TIMEOUT", "5"))

STATE_TOPIC = BASE_TOPIC + "/state"
STATUS_TOPIC = BASE_TOPIC + "/status"

log = logging.getLogger("ha_bridge")

# ============================
#  DEVICES
# ============================

ORIGIN = {"name": "lab-rax-control", "sw_version": "2"}

DEV_PI = {
    "identifiers": ["labrax_pi"],
    "name": "Lab Rax Pi",
    "manufacturer": "Raspberry Pi Foundation",
    "model": "Raspberry Pi 3",
}

# The Jetson's readings reach Home Assistant through the Pi, so via_device is
# the honest description and HA draws the relationship in the device view.
DEV_JETSON = {
    "identifiers": ["labrax_jetson"],
    "name": "Lab Rax Jetson",
    "manufacturer": "NVIDIA",
    "model": "Jetson Orin",
    "via_device": "labrax_pi",
}

# ============================
#  AVAILABILITY
# ============================
# Two conditions, both required. The first is the bridge's own LWT. The second
# watches the field itself: when the Jetson is off or unreachable its readings
# come through as null, and an entity that goes unavailable is far more honest
# than one showing the string "None" or freezing on a stale number.

AVAIL_BRIDGE = {
    "topic": STATUS_TOPIC,
    "payload_available": "online",
    "payload_not_available": "offline",
}

def not_none(path, parent=None):
    """Guard expression for a field that can arrive as null.

    `parent` short-circuits: when the whole otop payload is missing, reaching
    straight for otop.system.ram_percent would raise inside the template and
    fill Home Assistant's log with errors, even though availability_mode "all"
    would still have marked the entity unavailable.
    """
    expr = "value_json.%s is not none" % path
    return "value_json.%s and %s" % (parent, expr) if parent else expr

def avail_field(expr):
    return {
        "topic": STATE_TOPIC,
        "value_template": "{{ 'online' if " + expr + " else 'offline' }}",
        "payload_available": "online",
        "payload_not_available": "offline",
    }

# ============================
#  ENTITY DEFINITIONS
# ============================
# (component, object_id, name, device, config-overrides)
# Every entity reads the one shared state topic and picks its own field out of
# the JSON, so a cycle is a single publish rather than thirty.

def sensor(path, unit=None, device_class=None, state_class="measurement",
           icon=None, category=None, precision=None):
    cfg = {"value_template": "{{ " + path + " }}"}
    if unit:
        cfg["unit_of_measurement"] = unit
    if device_class:
        cfg["device_class"] = device_class
    if state_class:
        cfg["state_class"] = state_class
    if icon:
        cfg["icon"] = icon
    if category:
        cfg["entity_category"] = category
    if precision is not None:
        cfg["suggested_display_precision"] = precision
    return cfg

TEMP = dict(unit="°C", device_class="temperature", precision=1)
PCT = dict(unit="%", state_class="measurement")

ENTITIES = [
    # ---------------- Lab Rax Pi ----------------
    ("sensor", "pi_temp", "CPU-temperatur", DEV_PI,
     sensor("value_json.pi.temp", **TEMP), [not_none("pi.temp")]),

    ("sensor", "fan_duty", "Fläkt duty", DEV_PI,
     sensor("value_json.fan.duty", icon="mdi:fan", **PCT), []),

    ("sensor", "fan_control_temp", "Regler-temperatur", DEV_PI,
     sensor("value_json.fan.control_temp", **TEMP), [not_none("fan.control_temp")]),

    ("sensor", "fan_control_source", "Reglerar efter", DEV_PI,
     sensor("value_json.fan.control_source", state_class=None,
            icon="mdi:thermometer-check", category="diagnostic"), []),

    # These two go null when there is no path to the Jetson at all. Unlike a
    # temperature, "none" is a meaningful reading here - you want it in the
    # history and available to automations - so it is mapped explicitly rather
    # than hidden behind an availability guard.
    ("sensor", "link", "Länk", DEV_PI,
     sensor("value_json.jetson.link or 'none'", state_class=None,
            icon="mdi:lan-connect", category="diagnostic"), []),

    ("sensor", "data_source", "Datakälla", DEV_PI,
     sensor("value_json.jetson.source or 'none'", state_class=None,
            icon="mdi:database-arrow-down", category="diagnostic"), []),

    ("binary_sensor", "jetson_online", "Jetson online", DEV_PI,
     {"device_class": "connectivity",
      "value_template": "{{ 'ON' if value_json.jetson.online else 'OFF' }}",
      "payload_on": "ON", "payload_off": "OFF"}, []),

    ("select", "fan_mode", "Fläktläge", DEV_PI,
     {"options": ["AUTO", "MANUAL"],
      "value_template": "{{ value_json.fan.mode }}",
      "command_topic": BASE_TOPIC + "/fan/mode/set",
      "icon": "mdi:fan-auto"}, []),

    ("select", "fan_sensor", "Auto styrs av", DEV_PI,
     {"options": ["highest", "pi", "jetson_cpu", "jetson_gpu", "jetson_nvme"],
      "value_template": "{{ value_json.fan.sensor }}",
      "command_topic": BASE_TOPIC + "/fan/sensor/set",
      "icon": "mdi:thermometer-lines"}, []),

    ("number", "fan_manual_duty", "Manuell hastighet", DEV_PI,
     {"min": 0, "max": 100, "step": 1, "unit_of_measurement": "%",
      "mode": "slider",
      "value_template": "{{ value_json.fan.manual_duty }}",
      "command_topic": BASE_TOPIC + "/fan/duty/set",
      "icon": "mdi:fan-speed-3"}, []),

    ("switch", "jetson_enabled", "Jetson-pollning", DEV_PI,
     {"value_template": "{{ 'ON' if value_json.jetson.enabled else 'OFF' }}",
      "state_on": "ON", "state_off": "OFF",
      "payload_on": "ON", "payload_off": "OFF",
      "command_topic": BASE_TOPIC + "/jetson/enabled/set",
      "icon": "mdi:server-network"}, []),

    # ---------------- Lab Rax Jetson ----------------
    ("sensor", "jetson_cpu_temp", "CPU-temperatur", DEV_JETSON,
     sensor("value_json.jetson.cpu", **TEMP), [not_none("jetson.cpu")]),

    ("sensor", "jetson_gpu_temp", "GPU-temperatur", DEV_JETSON,
     sensor("value_json.jetson.gpu", **TEMP), [not_none("jetson.gpu")]),

    ("sensor", "jetson_nvme_temp", "NVMe-temperatur", DEV_JETSON,
     sensor("value_json.jetson.nvme", **TEMP), [not_none("jetson.nvme")]),

    ("sensor", "jetson_soc0_temp", "SoC0-temperatur", DEV_JETSON,
     sensor("value_json.jetson.soc0", category="diagnostic", **TEMP),
     [not_none("jetson.soc0")]),

    ("sensor", "jetson_soc1_temp", "SoC1-temperatur", DEV_JETSON,
     sensor("value_json.jetson.soc1", category="diagnostic", **TEMP),
     [not_none("jetson.soc1")]),

    ("sensor", "jetson_soc2_temp", "SoC2-temperatur", DEV_JETSON,
     sensor("value_json.jetson.soc2", category="diagnostic", **TEMP),
     [not_none("jetson.soc2")]),

    ("sensor", "jetson_power", "Effekt", DEV_JETSON,
     sensor("value_json.jetson.power", unit="W", device_class="power",
            precision=2), [not_none("jetson.power")]),

    ("sensor", "jetson_cpu_load", "CPU-last", DEV_JETSON,
     sensor("value_json.jetson.cpu_load", icon="mdi:cpu-64-bit", **PCT),
     [not_none("jetson.cpu_load")]),

    ("sensor", "jetson_gpu_load", "GPU-last", DEV_JETSON,
     sensor("value_json.jetson.gpu_load", icon="mdi:expansion-card", **PCT),
     [not_none("jetson.gpu_load")]),

    ("sensor", "jetson_ram_percent", "Unified RAM", DEV_JETSON,
     sensor("value_json.otop.system.ram_percent", icon="mdi:memory", **PCT),
     [not_none("otop.system.ram_percent", parent="otop")]),

    ("sensor", "jetson_ram_used", "Unified RAM använt", DEV_JETSON,
     sensor("value_json.otop.system.ram_used_mb", unit="MB", icon="mdi:memory",
            precision=0),
     [not_none("otop.system.ram_used_mb", parent="otop")]),

    ("sensor", "jetson_swap_percent", "Swap", DEV_JETSON,
     sensor("(100 * value_json.jetson.swap_used_mb / value_json.jetson.swap_total_mb) "
            "if value_json.jetson.swap_total_mb else none",
            icon="mdi:harddisk", precision=1, **PCT),
     [not_none("jetson.swap_total_mb")]),

    ("sensor", "jetson_swap_used", "Swap använt", DEV_JETSON,
     sensor("value_json.jetson.swap_used_mb", unit="MB", icon="mdi:harddisk",
            precision=0), [not_none("jetson.swap_used_mb")]),

    ("sensor", "jetson_tps", "Tokens per sekund", DEV_JETSON,
     sensor("value_json.otop.tps", unit="tok/s", icon="mdi:speedometer",
            precision=1), [not_none("otop.tps", parent="otop")]),

    ("sensor", "jetson_tokens", "Output tokens", DEV_JETSON,
     sensor("value_json.otop.tokens", state_class="total",
            icon="mdi:counter"), [not_none("otop.tokens", parent="otop")]),

    ("sensor", "jetson_prompt_tokens", "Prompt tokens", DEV_JETSON,
     sensor("value_json.otop.prompt_tokens", state_class="total",
            icon="mdi:counter"), [not_none("otop.prompt_tokens", parent="otop")]),

    ("sensor", "jetson_model", "Ollama-modell", DEV_JETSON,
     sensor("value_json.otop.model", state_class=None, icon="mdi:brain"),
     [not_none("otop.model", parent="otop")]),

    ("sensor", "jetson_status", "Ollama-status", DEV_JETSON,
     sensor("value_json.otop.status", state_class=None, icon="mdi:cog-play"),
     [not_none("otop.status", parent="otop")]),

    # From `ollama ps` over SSH rather than the stats feed. "100% GPU" is the
    # healthy answer; anything naming CPU means the model spilled out of GPU
    # memory, which is worth being able to alert on.
    # Both go null when nothing is loaded, so they report unavailable instead
    # of claiming a placement or a context size that does not exist.
    ("sensor", "jetson_processor", "Processor", DEV_JETSON,
     sensor("value_json.ollama.processor", state_class=None,
            icon="mdi:chip"), [not_none("ollama.processor")]),

    ("sensor", "jetson_context", "Kontextfönster", DEV_JETSON,
     sensor("value_json.ollama.ctx", state_class=None,
            icon="mdi:text-box-outline"), [not_none("ollama.ctx")]),
]

def discovery_topic(component, object_id):
    return "%s/%s/%s/%s/config" % (DISCOVERY_PREFIX, component, BASE_TOPIC, object_id)

def build_config(component, object_id, name, device, extra, guards):
    cfg = {
        "name": name,
        "unique_id": "%s_%s" % (BASE_TOPIC, object_id),
        "object_id": "%s_%s" % (BASE_TOPIC, object_id),
        "state_topic": STATE_TOPIC,
        "device": device,
        "origin": ORIGIN,
        "availability": [AVAIL_BRIDGE] + [avail_field(g) for g in guards],
        "availability_mode": "all",
    }
    cfg.update(extra)
    return cfg

# ============================
#  DATA
# ============================

def fetch_data(mqtt_connected=False):
    """Read /data, identifying ourselves on the way past.

    The controller has no other way to know this process exists, so the poll it
    already makes doubles as a heartbeat. Reporting the MQTT state too is what
    lets the dashboard distinguish a bridge that is merely running from one that
    is actually delivering to Home Assistant.
    """
    sep = "&" if "?" in DATA_URL else "?"
    url = DATA_URL + sep + urllib.parse.urlencode({
        "client": "ha_bridge",
        "mqtt": "1" if mqtt_connected else "0",
    })

    with urllib.request.urlopen(url, timeout=HTTP_TIMEOUT) as resp:
        if resp.status != 200:
            raise IOError("bad status %s" % resp.status)
        return json.loads(resp.read().decode("utf-8"))

def round_floats(obj, places=1):
    """Round on the way out.

    Home Assistant only writes a history row when a value actually changes, so
    trimming the noise off a temperature that wobbles in the fourth decimal is
    what keeps the recorder database from growing without telling you anything.
    """
    if isinstance(obj, dict):
        return {k: round_floats(v, places) for k, v in obj.items()}
    if isinstance(obj, list):
        return [round_floats(v, places) for v in obj]
    if isinstance(obj, bool) or obj is None:
        return obj
    if isinstance(obj, float):
        return round(obj, places)
    return obj

def call_control(path):
    url = CONTROL_BASE.rstrip("/") + path
    try:
        with urllib.request.urlopen(url, timeout=HTTP_TIMEOUT) as resp:
            if resp.status != 200:
                log.warning("control call %s returned %s", path, resp.status)
                return False
            return True
    except urllib.error.HTTPError as e:
        log.warning("control call %s rejected: %s %s", path, e.code, e.reason)
    except Exception as e:
        log.warning("control call %s failed: %s", path, e)
    return False

# ============================
#  COMMAND HANDLING
# ============================

def handle_command(topic, payload):
    """Map an MQTT command onto the controller's HTTP endpoints.

    No validation here on purpose - the controller already clamps the duty and
    rejects unknown sensor names, and duplicating that would just give us two
    places to keep in step.
    """
    suffix = topic[len(BASE_TOPIC) + 1:] if topic.startswith(BASE_TOPIC + "/") else topic
    value = payload.strip()

    if suffix == "fan/mode/set":
        return call_control("/set_mode/" + urllib.parse.quote(value.upper()))

    if suffix == "fan/duty/set":
        try:
            duty = int(float(value))
        except ValueError:
            log.warning("ignoring non-numeric duty %r", value)
            return False
        return call_control("/set_duty/%d" % duty)

    if suffix == "fan/sensor/set":
        return call_control("/set_sensor/" + urllib.parse.quote(value))

    if suffix == "jetson/enabled/set":
        return call_control("/toggle_jetson/" + ("on" if value.upper() == "ON" else "off"))

    log.warning("unknown command topic %s", topic)
    return False

COMMAND_TOPICS = (
    BASE_TOPIC + "/fan/mode/set",
    BASE_TOPIC + "/fan/duty/set",
    BASE_TOPIC + "/fan/sensor/set",
    BASE_TOPIC + "/jetson/enabled/set",
)

# ============================
#  BRIDGE
# ============================

class Bridge:
    def __init__(self):
        self.client = new_mqtt_client()
        self.client.on_connect = self.on_connect
        self.client.on_disconnect = self.on_disconnect
        self.client.on_message = self.on_message
        self.connected = False
        self.client.will_set(STATUS_TOPIC, "offline", retain=True)
        if MQTT_USER:
            self.client.username_pw_set(MQTT_USER, MQTT_PASS)
        self.stop = threading.Event()
        self.wake = threading.Event()

    # -------- MQTT callbacks --------

    def on_connect(self, client, userdata, flags, rc):
        if rc != 0:
            log.error("MQTT connect refused, code %s", rc)
            return

        log.info("connected to %s:%s", MQTT_HOST, MQTT_PORT)
        self.connected = True
        client.publish(STATUS_TOPIC, "online", retain=True)
        self.publish_discovery()

        for topic in COMMAND_TOPICS:
            client.subscribe(topic)

        self.wake.set()   # publish a state payload immediately

    def on_disconnect(self, client, userdata, rc, *args):
        # paho 2.x passes extra arguments here; *args keeps one handler working
        # against both callback generations.
        self.connected = False
        if rc != 0:
            log.warning("MQTT connection lost (code %s), paho will retry", rc)

    def on_message(self, client, userdata, msg):
        payload = msg.payload.decode("utf-8", errors="replace")
        log.info("command %s = %s", msg.topic, payload)
        try:
            if handle_command(msg.topic, payload):
                # Re-read and republish at once, so Home Assistant's optimistic
                # UI is corrected in a fraction of a second instead of sitting
                # wrong until the next poll.
                self.wake.set()
        except Exception:
            log.exception("command handling failed")

    # -------- publishing --------

    def publish_discovery(self):
        for component, object_id, name, device, extra, guards in ENTITIES:
            cfg = build_config(component, object_id, name, device, extra, guards)
            self.client.publish(discovery_topic(component, object_id),
                                json.dumps(cfg), retain=True)
        log.info("published discovery for %d entities", len(ENTITIES))

    def publish_state(self):
        try:
            data = round_floats(fetch_data(self.connected))
        except Exception as e:
            log.warning("could not read %s: %s", DATA_URL, e)
            return
        self.client.publish(STATE_TOPIC, json.dumps(data), retain=True)

    # -------- lifecycle --------

    def run(self):
        self.client.connect_async(MQTT_HOST, MQTT_PORT, keepalive=60)
        self.client.loop_start()

        while not self.stop.is_set():
            self.publish_state()
            # A command sets `wake`, so an interactive change is reflected
            # immediately rather than waiting out the interval.
            self.wake.wait(INTERVAL)
            self.wake.clear()

        self.client.publish(STATUS_TOPIC, "offline", retain=True)
        self.client.loop_stop()
        self.client.disconnect()

    def shutdown(self, *_):
        log.info("shutting down")
        self.stop.set()
        self.wake.set()

# ============================
#  MAIN
# ============================

def main():
    logging.basicConfig(
        level=os.environ.get("LABRAX_LOG_LEVEL", "INFO"),
        format="%(asctime)s %(levelname)s %(message)s",
    )

    if not MQTT_HOST:
        sys.exit("LABRAX_MQTT_HOST is not set - see ha_bridge.conf.example")

    bridge = Bridge()
    signal.signal(signal.SIGTERM, bridge.shutdown)
    signal.signal(signal.SIGINT, bridge.shutdown)
    bridge.run()

if __name__ == "__main__":
    main()

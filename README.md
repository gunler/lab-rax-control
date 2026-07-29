# lab-rax-control

Fan control and monitoring for a small AI lab rack: a Raspberry Pi 3 regulating
the case fans, and a Jetson Orin running Ollama. One CRT-styled dashboard,
hosted by the Pi, shows both machines.

The design goal is that the fan controller keeps working when things break.
Every data path has a fallback, and the dashboard shows in amber which one is
currently carrying the load.

---

## Topology

```mermaid
flowchart LR
    subgraph PI["Raspberry Pi 3 · LabRax"]
        FLASK["lab_rax_control_v2.py<br/>Flask :5000"]
        FANS["PWM fans<br/>BCM 2 · BCM 3"]
        FLASK --> FANS
    end

    subgraph JET["Jetson Orin"]
        PROXY["oled_proxy_v2.py"]
        OLLAMA["Ollama :11434"]
        OLED["SH1106 OLED"]
        PROXY --> OLED
        PROXY -->|"proxies :11435"| OLLAMA
    end

    BROWSER["Browser"] -->|"HTTP :5000"| FLASK
    FLASK -->|"HTTP :11436/stats · primary"| PROXY
    FLASK -.->|"SSH · fallback"| JET

    PI <-->|"direct cable<br/>192.168.50.0/24"| JET
    PI <-.->|"WiFi 192.168.10.0/24<br/>fallback"| JET
```

---

## What runs where

| File | Machine | Role |
|---|---|---|
| `lab_rax_control_v2.py` | Raspberry Pi 3 | Fan regulation, dashboard on port 5000 |
| `templates/index.html` | Raspberry Pi 3 | The dashboard itself — must sit in `templates/` beside the script |
| `oled_proxy_v2.py` | Jetson Orin | OLED display, Ollama proxy on 11435, stats server on 11436. Deployed there as `oled_proxy.py` |
| `ha_bridge.py` | Raspberry Pi 3 | Optional. Republishes `/data` to Home Assistant over MQTT |

`oled_proxy_v2.py` sits in front of Ollama and counts tokens as they stream
past, which is where the tokens/sec figures come from. It also keeps one
`tegrastats` process running and publishes everything it reads.

---

## Three layers of failover

Each was tested by pulling the relevant plug.

**Network path.** The Pi reaches the Jetson over a direct ethernet cable
(`192.168.50.2`), falling back to WiFi (`192.168.10.38`) when the cable does
not answer, and switching back automatically when it returns. The dashboard
shows `cable · muxed` or an amber `wifi`.

**Data source.** Temperatures, power and swap come from `/stats` over HTTP.
When that feed goes stale for more than 6 seconds — the proxy is down, or being
restarted — an SSH poller takes over and reads `tegrastats` directly. The
`source` row reads `otop /stats` or an amber `ssh (fallback)`.

**Sensor.** Fan regulation uses the selected sensor, falling back to the highest
available reading when that sensor has no value, and to the Pi's own
temperature when the Jetson is unreachable entirely. With no readings at all
the fans park at 50% rather than 0%.

### SSH multiplexing

On the cable, SSH uses `ControlMaster` so every call reuses one session. On this
hardware that took a call from 0.75 s to 0.054 s, two thirds of which was CPU
time on the Pi 3 rather than network latency.

It is deliberately **not** enabled on the WiFi fallback. Multiplexing over an
unreliable link can leave the master socket wedged, hanging every later call,
whereas a fresh connection per poll simply fails and retries.

---

## Fan control

Regulation runs in its own thread on a 1 second cycle, independent of whether
anyone has the dashboard open.

| Control temperature | Duty |
|---|---|
| > 70 °C | 100% |
| > 60 °C | 85% |
| > 50 °C | 70% |
| > 40 °C | 50% |
| > 32 °C | 25% |
| > 25 °C | 15% |
| otherwise | 0% |
| no readings at all | 50% |

In AUTO the control temperature comes from the selected sensor — highest, Pi
CPU, Jetson CPU, Jetson GPU or Jetson NVMe. In MANUAL the slider sets the duty
directly.

---

## Dashboard

Single file, no external dependencies — no CDN, no fonts, nothing to fetch. It
works on a rack machine with no internet.

Panels: tokens/sec with a sparkline, model and active link, all temperatures as
ASCII gauges, Jetson CPU/GPU load with rolling history, unified memory and swap,
Ollama process figures, and fan control.

---

## Setup

### Dependencies

Pi (add `python3-paho-mqtt` if you want the Home Assistant bridge):

```bash
sudo apt install python3-flask python3-rpi.gpio
```

Jetson:

```bash
pip3 install requests psutil pillow luma.oled
```

`tegrastats` ships with L4T. `nvme-cli` is only needed if your kernel lacks
`NVME_HWMON`, in which case the NVMe temperature falls back to `sudo -n nvme
smart-log` and needs a matching NOPASSWD sudoers rule.

### Direct link between the machines

Both machines keep WiFi as their default route and reach the internet over it.
The cable carries only traffic between the two, on its own subnet.

On the Pi:

```bash
sudo nmcli connection add type ethernet ifname eth0 con-name jetson-link ipv4.method manual ipv4.addresses 192.168.50.1/24 ipv4.never-default yes ipv6.method disabled connection.autoconnect yes
```

On the Jetson (the interface is typically `enP8p1s0`, not `eth0`):

```bash
sudo nmcli connection add type ethernet ifname enP8p1s0 con-name pi-link ipv4.method manual ipv4.addresses 192.168.50.2/24 ipv4.never-default yes ipv6.method disabled connection.autoconnect yes
```

`ipv4.never-default yes` is the important part — without it the cable can claim
the default route and take the internet down with it. Verify on both machines
that `ip route` shows exactly one `default` line, via the WiFi interface. Also
disable autoconnect on any pre-existing `Wired connection 1`, or it will fight
for the port over DHCP.

### SSH host keys

The fallback path runs SSH with `BatchMode=yes`, which does not prompt — an
unaccepted host key fails silently. Connect once by hand, as the user that runs
the script, for **both** addresses:

```bash
ssh max@192.168.50.2 'echo ok'
```

---

## Configuration

Everything adjustable sits at the top of each file.

`lab_rax_control_v2.py`:

```python
JETSON_USER = "max"
LINKS = (
    {"name": "cable", "ip": "192.168.50.2",  "control_master": True},
    {"name": "wifi",  "ip": "192.168.10.38", "control_master": False},
)
WEB_PORT  = 5000
FAN_PINS  = (2, 3)
```

Poll intervals are named constants in the same block: 1 s for stats and fan
regulation, 2 s for the SSH poller, 10 s for NVMe, 30 s for link probing (5 s
while nothing answers), 60 s for `ollama ps`.

`oled_proxy_v2.py` has `UPSTREAM`, `LISTEN`, `STATS_PORT` and the path to the
logo bitmap.

---

## Deployment

Target layout:

| Machine | Path | Contents |
|---|---|---|
| Pi | `~/fan-ctrl/` | `lab_rax_control_v2.py`, `templates/index.html` |
| Pi | `~/ha_labrax/` | `ha_bridge.py`, `ha_bridge.conf` |
| Jetson | `~/` | `oled_proxy.py` (the v2 file, renamed) |

```bash
scp lab_rax_control_v2.py rax@192.168.10.16:~/fan-ctrl/
```

```bash
scp templates/index.html rax@192.168.10.16:~/fan-ctrl/templates/
```

Name the file rather than the directory. OpenSSH 9 moved `scp` onto the SFTP
protocol, where `scp -r templates host:~/fan-ctrl/` can nest into
`~/fan-ctrl/templates/templates/` when the destination already exists, instead
of merging the way the old implementation did.

```bash
scp oled_proxy_v2.py max@192.168.10.38:~/oled_proxy.py
```

**Mind the rename.** On the Jetson the file is installed as `oled_proxy.py`,
which is also the name of the superseded original sitting next to it in this
directory (untracked — see "Repository contents"). Copying `oled_proxy.py`
instead of `oled_proxy_v2.py` silently downgrades the Jetson: `/stats` stops
carrying `temps_c`, the Pi quietly falls back to its SSH poller, and everything
keeps working well enough that you would not notice. The `source` row on the
dashboard reading `ssh (fallback)` is the tell.

**Restart the Jetson side only while it is idle** — it proxies Ollama on 11435,
so restarting drops any inference in flight.

The two machines can be upgraded in either order. The Pi only takes readings
from `/stats` when the payload actually carries `temps_c`, so an older proxy
just leaves the SSH poller doing its original job.

If you run the Pi script under systemd, note that `XDG_RUNTIME_DIR` is often
unset there and the SSH control socket lands in `/tmp/lab-rax-ssh/` instead of
`/run/user/<uid>/`. `RuntimeDirectory=lab-rax-ssh` in the unit is the tidy fix.

---

## Home Assistant (optional)

`ha_bridge.py` polls `/data` and republishes it over MQTT using Home
Assistant's discovery protocol. It is a separate process on purpose — the fan
controller regulates real cooling, so it keeps neither an MQTT dependency nor a
new way to fall over, and the bridge can be restarted or die without the fans
noticing.

Two devices appear automatically, with the Jetson listed as connected *via* the
Pi, since that is how its readings actually arrive:

- **Lab Rax Pi** — Pi temperature, fan duty, control temperature and sensor,
  link and data source as diagnostics, plus the controls: fan mode and auto
  sensor as `select`, manual speed as a `number`, Jetson polling as a `switch`.
- **Lab Rax Jetson** — CPU/GPU/NVMe and SoC temperatures, power, CPU and GPU
  load, unified RAM, swap, tokens/sec, token counts, model and Ollama status.

Home Assistant remains a client. The Pi keeps deciding what the fans do; MQTT
commands go straight back out as the same HTTP calls the web page already makes,
so the two interfaces cannot disagree.

### Setup

Raspberry Pi OS Bookworm and newer mark the system Python as externally managed
(PEP 668), so `pip3 install` is refused. Use the packaged version, which is also
how flask and RPi.GPIO are installed here:

```bash
sudo apt install python3-paho-mqtt
```

Bookworm ships paho-mqtt 1.6.1. The bridge also works with 2.x if you would
rather use a virtualenv — it asks for the v1 callback generation explicitly,
which 2.0 requires. With a venv, point the service unit's `ExecStart` at
`path/to/venv/bin/python`.

Copy `ha_bridge.conf.example` to `~/.config/labrax/ha_bridge.conf` and fill in
your broker details, or supply them as `LABRAX_*` environment variables, which
take precedence. **The real config is gitignored — no credentials belong in this
repository.** Under systemd prefer `EnvironmentFile=` pointing at a root-owned
`0600` file.

```bash
scp ha_bridge.py ha_bridge.conf.example rax@192.168.10.16:~/ha_labrax/
```

The service unit goes to `/etc/systemd/system/`, so stage it in `/tmp` and
install it from there:

```bash
scp labrax-ha-bridge.service rax@192.168.10.16:/tmp/
```

### Notes

Entities that can go null — anything from the Jetson while it is off or
unreachable — carry an availability guard and become properly *unavailable*
rather than showing the string `None` or freezing on a stale number. The link
and data-source sensors are the exception: for those, `none` is a meaningful
reading worth keeping in the history.

The publish interval defaults to 10 s and values are rounded before sending.
Home Assistant only writes a history row when a value actually changes, so
rounding is what keeps the recorder database from growing without telling you
anything. Below roughly 5 s the churn stops being worth it.

## HTTP endpoints

Pi, port 5000:

| Path | Purpose |
|---|---|
| `/` | Dashboard |
| `/data` | Merged state as JSON, polled once per second |
| `/set_mode/<AUTO\|MANUAL>` | Fan mode |
| `/set_duty/<0-100>` | Manual duty, clamped |
| `/set_sensor/<name>` | Which sensor drives AUTO |
| `/toggle_jetson/<on\|off>` | Stop or resume all Jetson polling |

Jetson: `:11435` is the Ollama proxy, `:11436/stats` is the stats feed.

---

## Repository contents

Only the files that actually run are tracked. The earlier versions
(`lab_rax_control.py`, `oled_proxy.py` and the standalone root `index.html`)
stay untracked on the dev machine as a rollback reference — see `.gitignore`.

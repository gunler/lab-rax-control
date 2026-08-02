# lab-rax-control

Fan control and monitoring for a small AI lab rack: a Raspberry Pi 3 regulating
the case fans, and a Jetson Orin running Ollama. One CRT-styled dashboard,
hosted by the Pi, shows both machines.

The design goal is that the fan controller keeps working when things break.
Every data path has a fallback, and the dashboard shows in amber which one is
currently carrying the load.

![The dashboard tab](docs/dashboard.png)

---

## Topology

```mermaid
flowchart LR
    subgraph PI["Raspberry Pi 3 · LabRax"]
        FLASK["lab_rax_control_v3.py<br/>Flask :5000"]
        FANS["PWM fans<br/>BCM 2 · BCM 3"]
        FLASK --> FANS
    end

    subgraph JET["Jetson Orin"]
        PROXY["oled_proxy_v3.py"]
        OLLAMA["Ollama :11434"]
        OLED["SH1106 OLED"]
        PROXY --> OLED
        PROXY -->|"proxies :11435"| OLLAMA
    end

    BROWSER["Browser"] -->|"HTTP :5000"| FLASK
    FLASK -->|"HTTP :11436/stats · primary"| PROXY
    FLASK -->|"HTTP :11435 /api/chat · benchmark"| PROXY
    FLASK -.->|"SSH · fallback"| JET

    PI <-->|"direct cable<br/>192.168.50.0/24"| JET
    PI <-.->|"WiFi 192.168.10.0/24<br/>fallback"| JET
```

---

## What runs where

| File | Machine | Role |
|---|---|---|
| `lab_rax_control_v3.py` | Raspberry Pi 3 | Fan regulation, dashboard and benchmark on port 5000 |
| `templates/index_v3.html` | Raspberry Pi 3 | The dashboard itself — must sit in `templates/` beside the script |
| `oled_proxy_v3.py` | Jetson Orin | OLED display, Ollama proxy on 11435, stats server on 11436. Deployed there as `oled_proxy.py` |
| `oled_face.py` | Jetson Orin | The idle face drawn on the OLED. Imported by the proxy; deployed under its own name |
| `ha_bridge.py` | Raspberry Pi 3 | Optional. Republishes `/data` to Home Assistant over MQTT |

`lab_rax_control_v2.py` and `templates/index.html` are the previous version,
still tracked and still working. They are the rollback: both machines can run
either pair, and the v3 files add routes rather than changing the old ones.

`oled_proxy_v3.py` sits in front of Ollama and counts tokens as they stream
past, which is where the tokens/sec figures come from. It also keeps one
`tegrastats` process running and publishes everything it reads.

`lab_rax_control_v2.py`, `templates/index.html` and `oled_proxy_v2.py` are the
previous versions and the rollback path.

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

Three tabs, `#`, `#face` and `#bench`, so a reload keeps the view you were on.

**DASHBOARD.** Tokens/sec with a sparkline, model and active link, all
temperatures as ASCII gauges, Jetson CPU/GPU load with rolling history, unified
memory and swap, Ollama process figures, fan control, and the restart buttons
below.

**DESKBUDDY.** The face's display mode and every threshold it reacts to. See
below.

![The Deskbuddy tab](docs/deskbuddy.png)

**BENCHMARK.** See below.

The 1 Hz poll runs on all three tabs — the fan controller is the thing that must
never go unobserved.

### Unloading a model

`⏏ UNLOAD MODEL` in the OLLAMA PROCESS panel drops whatever `/api/ps` says is
resident, freeing the unified memory without touching the Ollama service. It is
a `keep_alive: 0` generate — the same thing `ollama stop` does — sent on the
direct port rather than through the proxy, so it cannot blank the live token
counters of a generation in flight.

Ollama serialises work per model, so if something is generating the unload
queues behind it instead of cutting it off. The button is disabled when nothing
is loaded, and refused with a `409` while a benchmark is running: a run whose
model evaporates halfway through is not a measurement of anything.

### Restarting the services

Two buttons in the STATUS panel restart `lab_rax_control.service` on the Pi and
`oled_proxy.service` on the Jetson. Both take two clicks — the first arms the
button and says what is about to be interrupted, the second fires, and an
unconfirmed button disarms itself after five seconds. Neither of these is
something a stray tap on a phone should be able to do.

**The Pi button restarts the process serving the page**, so there is no response
to report success with — the connection dies mid-request. `/data` therefore
carries a `pi.started` timestamp that only changes when the process is new, and
the page watches it: `startar om…` becomes `pi omstartad` when a different value
comes back, or an error after 45 seconds if it never does. That failure almost
always means the sudoers rule below is missing.

**The Jetson button is refused with a 409 while a benchmark is running.**
`oled_proxy` fronts Ollama on 11435, so restarting it drops whatever is
generating. Cancel the run first — cancelling works even when a request is
wedged, because it closes the socket. Any other failure comes back with sshd's
own stderr, so a missing sudoers rule reads as `sudo: a password is required`
rather than as silence.

**Both need a NOPASSWD rule**, since the services do not run as root. On the Pi:

```bash
echo 'rax ALL=(root) NOPASSWD: /usr/bin/systemctl restart lab_rax_control.service' | sudo tee /etc/sudoers.d/labrax-restart
```

And on the Jetson (which may already have a rule for `nvme smart-log`):

```bash
echo 'max ALL=(root) NOPASSWD: /usr/bin/systemctl restart oled_proxy.service' | sudo tee /etc/sudoers.d/oled-proxy-restart
```

Unit names are `PI_SERVICE` and `JETSON_SERVICE` at the top of
`lab_rax_control_v3.py` — change them there if yours differ.

---

## Benchmark

Pick two downloaded models, run the same prompt through both and compare the
answers and the numbers side by side.

**Sequential, never concurrent.** Model A runs to completion, then model B.
This is not a preference: `oled_proxy_v3.py` tracks one request at a time in a
single `STATE["current"]` slot, so two overlapping runs would corrupt the
tok/s measurement for both.

**Routed through the OLED proxy.** Inference goes to `:11435`, not straight to
Ollama, so a benchmark lights up the OLED and the dashboard's token panel while
it runs — switch tabs mid-run and the sparkline is moving. The model *list*
deliberately goes direct to `:11434` instead: every connection the proxy accepts
claims that single stats slot, so fetching the list through it would blank the
live token count of a generation already in flight.

### The three prompts

| Preset | What it measures |
|---|---|
| `kod` | A bounded coding task with known edge cases |
| `chatt` | Ordinary prose. Mostly a speed and readability comparison |
| `context-test` | Needle-in-a-haystack, generated per run and scaled to `num_ctx` |
| `visuellt` | The model draws a house as SVG. Judged by eye |

All four are editable. Typing in the box turns a preset into your own prompt
and deselects the button, so what runs is always what is on screen.

The context test is the exception: it is built on the Pi, once per run, so both
models get byte-identical text. It fills ~60% of the configured window with
log lines, hides a randomised maintenance code at 62% depth, and asks for the
code back. Exact match is PASS. At `num_ctx=32768` that is roughly 79 000
characters — about 19 600 tokens the model has to read before it can answer.

The code is randomised every run, so a model cannot be right by having seen the
last one. `prompt tokens` in the comparison table is Ollama's own
`prompt_eval_count`: if it comes back far below the window you asked for, the
prompt was truncated and a FAIL means the configuration, not the model.

When the two slots ask for different windows the haystack is sized against the
**larger** one, so both models still get byte-identical text. That is what makes
"the same model at 8192 versus 2048" worth running: the small window truncates
the prompt, loses the needle, and fails — visibly, for a reason you can point at.

### The visual test

A wrong house is obvious to anyone; a wrong sorting function is not. The preset
asks for a self-contained SVG of a house — body, roof, door, two windows, a
chimney. Every part is one primitive, so the task is not drawing skill but
placement: roof on top of the body rather than through it, windows inside the
walls, door on the ground. Small models fail that visibly. Both drawings render
side by side and you judge them by looking; `visa kod` flips a pane back to the
markup.

The markup is written by a language model, so it is treated as untrusted:
rendered in an `<iframe sandbox="">` — no `allow-scripts`, so scripting is off
entirely — and stripped of `<script>`, `<foreignObject>`, `on*` handlers and any
`href` that is not a local fragment before it gets there. Nothing streams into
the picture until the closing tag arrives, so you watch the markup arrive as
text and it becomes a drawing the moment it is complete.

There is no automatic pass/fail here. That is the point — this is the test for
answers a benchmark cannot score.

### Judging an answer

Two things the rack deliberately does not do itself: decide whether an answer is
any good, and talk to anything outside the network.

**`⧉ KOPIERA FÖR BEDÖMNING`** puts the prompt, both answers with their settings,
and a rubric on the clipboard as one block of Markdown — ready to paste into
whatever chat you like. Each rubric ends by asking for a verdict in the same two
words the grade buttons use, so the reply clicks straight back into the log.
The context test copies the preview plus the answer key instead of the whole
haystack; 300 000 characters of filler is no use in a chat window.

**`PASS` / `FAIL`** under each answer records your verdict. Clicking the verdict
it already has clears it — three states, because "not graded yet" and "failed"
are different facts. It works on history rows too: click a run to load it, then
grade it. Verdicts are stored **separately** from the needle test's automatic
result, and the history table shows them in their own column, so the log never
loses track of what was measured versus what someone judged.

**On the clipboard, and why there are three code paths.** `navigator.clipboard`
only exists in a secure context. The dashboard is served over plain HTTP from
the Pi, so on every device that matters it is simply `undefined`. The button
falls back to the deprecated `document.execCommand('copy')`, which does work on
an insecure origin but needs a real user gesture, and if that fails too the text
appears in a bordered box, preselected, to copy by hand. The last one always
works — which is the point of having it.

### The numbers

`tok/s` is `eval_count / eval_duration` — the model's generation rate with
loading and network kept out of it, and the only figure comparable across runs.
`ttft` is measured on the Pi and *includes* model loading, which is why `load`
sits next to it. Everything else comes verbatim from Ollama's done-object.

While a model is still generating, the pi publishes a running estimate marked
with a `~`. It is replaced by Ollama's own counters the moment the model
finishes.

Loading model B can evict model A when VRAM is tight, which shows up as a large
`load` on B. That is honest and left uncorrected.

### Settings and history

`num_ctx` and `temperature` belong to each slot, not to the run. Putting the
same model in both slots with different settings is a supported and useful
benchmark — it is the only way to see what a larger window actually costs on
this hardware. `kopiera a → b` sets that up in one click. The comparison table
always shows both slots' settings, and turns them amber when they differ, since
that is the moment `tok/s` stops comparing models and starts comparing
configurations.

Expect a large `load` on the second slot when only the settings changed: Ollama
starts a new runner for a different context size, so the model is reloaded.

The window goes up to 131072. Mind what that costs on the context test — the
haystack scales with it, and the prompt the Orin has to read first grows with it:

| `num_ctx` | Haystack | Prefill |
|---|---|---|
| 4096 | ~9 800 chars | ~2 500 tokens |
| 32768 | ~78 600 chars | ~19 700 tokens |
| 131072 | ~314 600 chars | ~78 600 tokens |

Nothing comes back from the Jetson while it works through that prefill, which is
why `BENCH_TIMEOUT` is 900 s rather than something tighter. Cancelling still
stops it immediately.

Runs are appended to `bench_history.json` next to the script — 100 runs, answers
capped at 8000 characters, written atomically so a power cut cannot leave a
corrupt file. Click a row to read that run's answers again, or to grade it.

A run lives in a worker thread on the Pi, not inside an HTTP request. Closing
the tab, reloading, or picking the page up on a phone all re-attach to the run
in progress. Restarting the Pi service does kill it.

---

## The OLED face

When nothing is generating, the panel stops showing five static lines and shows
a face instead — blinking, glancing around, yawning, asleep. The idea is the
ESP32 desk-buddy one (MOchi, playfultechnology's esp32-eyes); what is different
here is that the proxy already sits on the token stream and on `/api/ps`, so the
mood is driven by what the machine is genuinely doing rather than by a timer.

| Screen | When |
|---|---|
| Dashboard | Loading or generating, and for `GRACE_S` (10 s) after the last activity |
| Face | Everything else |

The face never interrupts a generation: the dashboard wins whenever a request is
open. The one exception is a wake, which is allowed to finish first.

That is the `hybrid` mode, and the DESKBUDDY tab can override it:

| `mode` | The OLED shows |
|---|---|
| `hybrid` | The table above — face as screensaver, dashboard while Ollama works |
| `on` | The face, always. The five-line dashboard never appears |
| `off` | The five-line dashboard, always. The face never appears |

The mood machine keeps running in every mode, including the ones that do not
draw it — `/stats` publishes the mood either way, and switching back to a mode
that shows the face must not land on one that stopped updating minutes ago.
`/stats` also reports which screen was drawn last, under `face.screen`, so the
tab can state what the panel is showing rather than re-deriving it.

![Every expression the face can wear](docs/faces.png)

Each of those is a few numbers — a height, a corner radius, a gaze offset —
rather than a stored bitmap, which is why a mood change eases rather than cuts.
`docs/face_preview.gif` is the same set animated, at the real frame rate.

| Mood | Signal |
|---|---|
| Neutral | A model is resident and something happened recently |
| Bored | Quiet for `bored_after_s`, model still resident — heavy lids, looks down |
| Yawning | Within `yawn_below_s` of unload, repeating every `yawn_every_s` |
| Asleep | `/api/ps` is empty — breathing, with `z`s rising |
| Waking | A request opens while asleep — eyes snap open, a startled double-take |
| Hot | GPU at or over `gpu_hot_c` — a `> <` squint and a sweat drop |
| Excited | Generating at or above `tps_high` — `^ ^` crescents with a happy jiggle |
| Straining | Generating at or below `tps_low` — narrowed, inner corners down, trembling |

Heat outranks everything else below sleep: an overheating Jetson is worth more
than how fast it happens to be going.

**Sleep means the VRAM is actually empty**, not merely that it has been quiet. A
model still loaded is a machine still ready to answer, and the face says so
however long the silence has been. That gives a chain worth watching: the model
nears its unload deadline, the face starts yawning, the model unloads, the face
falls asleep — and the next request wakes it.

Waking is triggered when the request *opens*, not on the first token, because a
cold start spends several seconds loading the model into VRAM with nothing
crossing the proxy. For the same reason, **empty VRAM only counts as sleep when
nothing is going on**: `/api/ps` stays empty for the whole load, and treating
that as sleep re-armed the wake every time one finished, which flicked the
screen between eyes and dashboard about once a second.

After waking, the eyes stay up for `wake_hold_s` so the load has a face on it
rather than a frozen dashboard. Tokens arriving cut the hold short — once there
are numbers, the numbers are what you want.

### Thresholds

Settable at runtime from the DESKBUDDY tab, so the values can be tuned against a
real workload without editing the source and restarting. The tab builds its
fields from the ranges the proxy reports, prints each one next to its input, and
shows what a save actually applied — the same thing curl gets:

```bash
curl http://192.168.10.38:11436/face_config
```

```bash
curl -X POST http://192.168.10.38:11436/face_config -H 'Content-Type: application/json' -d '{"tps_high": 40, "bored_after_s": 120}'
```

| Key | Default | Meaning |
|---|---|---|
| `mode` | `hybrid` | Which screen wins, before any threshold below gets a say |
| `grace_s` | 10 | Dashboard lingers this long after the last activity |
| `wake_hold_s` | 10 | Eyes stay up this long after waking |
| `bored_after_s` | 60 | Quiet this long, model still resident → bored |
| `yawn_below_s` | 60 | Start yawning this long before unload |
| `yawn_every_s` | 10 | And repeat at this interval while below it |
| `gpu_hot_c` | 70 | GPU temperature that counts as hot |
| `tps_high` | 25 | At or above this while generating → excited |
| `tps_low` | 5 | At or below this while generating → straining |

The response echoes the whole config plus `applied` and `rejected`. Unknown
keys, non-numbers, out-of-range values and unknown modes are refused
individually rather than failing the request, so one bad field cannot take the
rest down with it — and nothing invalid ever reaches the render loop. Accepted
values are written to `face_config.json` next to the script and reloaded at
startup, mode included.

`FACE_FPS` is deliberately *not* in there: it is a property of the I2C bus, not
a preference.

The current mood is published too — in `/face_config` and in `/stats` under
`face.mood` — which is what the DESKBUDDY tab renders, off the 1 Hz `/data`
poll it already does. The thresholds themselves live only on the Jetson: the Pi
forwards `/face_config` both ways rather than keeping a copy, because two places
to update means one of them is eventually wrong.

The eyes are drawn parametrically — a height, a corner radius, a gaze offset —
rather than blitted from stored frames, so every expression is a few numbers and
there is nothing to deploy but code. The whole face drifts a few pixels on two
slow, incommensurate cycles, which is the point of a screensaver on an OLED.

`oled_face.py` imports nothing but PIL, so both development tools run on any
machine:

```bash
python preview_face.py
```

writes `face_preview.gif` — the full sequence, neutral through hot, at the real
128x64. Tune expressions there rather than on the Jetson.

```bash
python test_face_states.py
```

stubs luma and drives the proxy's real `render_frame()` against a synthetic
clock, checking the mood mapping and the screen switching. The clock is patched
into `time.time()` rather than passed around, because `RequestStats.live_tps`
reads it directly — otherwise the TPS moods would test nothing.

```bash
python test_face_config_http.py
```

starts the real stats server on a spare port and checks the HTTP contract:
`/stats` unchanged for the Pi, `/face_config` round-tripping, bad values
refused.

**Frame rate is measured, not assumed.** A full 128x64 frame is 1 KB and luma
blits all of it, so the ceiling is the I2C bus rate — which the process cannot
read or change. The proxy prints what it achieved at startup:

```bash
journalctl -u oled_proxy -n 20
```

Look for `OLED: NN.N fps achievable`. If it comes in under 12, drop `FACE_FPS`
to 10; blinks stay visible down to there.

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

`lab_rax_control_v3.py`:

```python
JETSON_USER = "max"
LINKS = (
    {"name": "cable", "ip": "192.168.50.2",  "control_master": True},
    {"name": "wifi",  "ip": "192.168.10.38", "control_master": False},
)
WEB_PORT  = 5000
FAN_PINS  = (2, 3)
OLLAMA_PROXY_PORT  = 11435
OLLAMA_DIRECT_PORT = 11434
```

Poll intervals are named constants in the same block: 1 s for stats and fan
regulation, 2 s for the SSH poller, 10 s for NVMe, 30 s for link probing (5 s
while nothing answers), 60 s for `ollama ps`.

The benchmark constants sit in their own section: `BENCH_TIMEOUT` (900 s, per
socket read — generous because nothing arrives while a cold model loads or a
128k prompt is prefilled), `BENCH_HISTORY_MAX`, `BENCH_TEXT_CAP`, and
`BENCH_HISTORY_PATH`, which `LABRAX_BENCH_HISTORY` overrides.

`oled_proxy_v3.py` has `UPSTREAM`, `LISTEN`, `STATS_PORT`, `FACE_FPS` and the
path to the logo bitmap. The face thresholds are not constants — they live in
`FACE_DEFAULTS` and are settable at runtime; see "The OLED face".

---

## Deployment

Target layout:

| Machine | Path | Contents |
|---|---|---|
| Pi | `~/fan-ctrl/` | `lab_rax_control_v3.py`, `templates/index_v3.html` |
| Pi | `~/ha_labrax/` | `ha_bridge.py`, `ha_bridge.conf` |
| Jetson | `~/` | `oled_proxy.py` (the v3 file, renamed) and `oled_face.py` |

```bash
scp lab_rax_control_v3.py rax@192.168.10.16:~/fan-ctrl/
```

```bash
scp templates/index_v3.html rax@192.168.10.16:~/fan-ctrl/templates/
```

The v3 files sit **beside** the v2 ones rather than replacing them, so the unit
has to be pointed at the new script. A drop-in leaves the original unit file
alone and makes the rollback a single `rm`:

```bash
sudo mkdir -p /etc/systemd/system/lab_rax_control.service.d
```

```bash
printf '[Service]\nExecStart=\nExecStart=/usr/bin/python3 /home/rax/fan-ctrl/lab_rax_control_v3.py\n' | sudo tee /etc/systemd/system/lab_rax_control.service.d/v3.conf
```

The empty `ExecStart=` is required. `ExecStart` is a list, and without clearing
it first systemd appends the second command instead of replacing the first, and
refuses to start the unit.

```bash
sudo systemctl daemon-reload && sudo systemctl restart lab_rax_control.service
```

To roll back: delete `v3.conf`, `daemon-reload`, restart. The working v2 pair is
still on the Pi, untouched.

Name the file rather than the directory. OpenSSH 9 moved `scp` onto the SFTP
protocol, where `scp -r templates host:~/fan-ctrl/` can nest into
`~/fan-ctrl/templates/templates/` when the destination already exists, instead
of merging the way the old implementation did.

```bash
scp oled_face.py max@192.168.10.38:~/oled_face.py
```

```bash
scp oled_proxy_v3.py max@192.168.10.38:~/oled_proxy.py
```

**Both files, and `oled_face.py` first.** `oled_proxy_v3.py` imports it at
module scope, so a proxy copied over without its face module will not start at
all. `preview_face.py` and `test_face_states.py` are development tools and are
never deployed.

**Mind the rename.** On the Jetson the file is installed as `oled_proxy.py`,
which is also the name of the superseded original sitting next to it in this
directory (untracked — see "Repository contents"). Copying `oled_proxy.py`
instead of `oled_proxy_v3.py` silently downgrades the Jetson: `/stats` stops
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

The benchmark history is the first thing this app writes to disk. The
controller's unit is deliberately **not** hardened — it runs as `User=rax` with
no `ProtectSystem` or `ProtectHome` — so `bench_history.json` lands in
`/home/rax/fan-ctrl/` and simply works.

Worth remembering if that ever changes: the bridge unit *is* hardened
(`ProtectSystem=strict`, `ProtectHome=read-only`), and applying the same
treatment here would make the history write fail silently. Runs would still
work, they would just stop being saved. The fix would be
`ReadWritePaths=/home/rax/fan-ctrl`, or pointing `LABRAX_BENCH_HISTORY`
somewhere already writable.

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
| `/restart/<pi\|jetson>` | **POST.** Restart that machine's unit. `409` while a benchmark is running (Jetson), `502` with sshd's stderr on failure |
| `/face_config` | GET and **POST**. Forwarded verbatim to the Jetson's own `/face_config`; `503` when no link is up |
| `/ollama/unload` | **POST.** Drop the resident models, or the one named in `{"model": …}`. `409` with nothing loaded or during a benchmark |

Benchmark, same port. `POST` throughout — a prompt does not fit in a URL, which
is why the fan controls stayed `GET`.

| Path | Method | Purpose |
|---|---|---|
| `/bench/models` | GET | Downloaded models from `/api/tags`, cached 30 s |
| `/bench/prompts` | GET | The three presets |
| `/bench/run` | POST | Start a run. `409` if one is already going, `503` if the Jetson is away |
| `/bench/state` | GET | Live run state including partial output |
| `/bench/cancel` | POST | Stop the current run |
| `/bench/history` | GET | Past runs, newest first |
| `/bench/grade` | POST | Record a human `pass`/`fail` on one answer, or `null` to clear |
| `/bench/history/clear` | POST | Empty the history file |

Jetson: `:11435` is the Ollama proxy, `:11436` serves the stats feed and the
face config.

| Endpoint | Method | Purpose |
|---|---|---|
| `/stats` | GET | Everything the Pi dashboard reads, plus `face.mood`, `face.screen` and `face.config` |
| `/face_config` | GET | Current values, defaults, allowed ranges, the mode list and the live mood |
| `/face_config` | POST | Merge new threshold values or a new `mode`; returns `applied` and `rejected` |

---

## Repository contents

Only the files that actually run are tracked. The earlier versions
(`lab_rax_control.py`, `oled_proxy.py` and the standalone root `index.html`)
stay untracked on the dev machine as a rollback reference — see `.gitignore`.

`lab_rax_control_v2.py` and `templates/index.html` are tracked, because the v3
pair supersedes them without replacing them: the fan logic in both is identical,
so v2 stays deployable as a one-line rollback in the systemd unit. The same goes
for `oled_proxy_v2.py`: it is the face-less rollback, and it needs no
`oled_face.py` alongside it.

`preview_face.py`, `test_face_states.py`, `test_face_config_http.py` and
`mock_pi.py` are tracked but never deployed — all four run on the dev machine
and none of them needs luma, RPi.GPIO or flask. `mock_pi.py` serves
`templates/index_v3.html` with fabricated readings on port 8099, which is the
only way to click through the page without a rack; `.claude/launch.json` starts
it, and is itself untracked with the rest of `.claude/`.

`docs/` holds the images this README embeds, and they are tracked even though
two of them are generated. `faces.png` and `face_preview.gif` come out of
`preview_face.py` and are deterministic — same seed, same settle times, same
pixels — so regenerating them produces no diff unless the face itself changed,
which is exactly when the README should change too. `dashboard.png` and
`deskbuddy.png` are screenshots of the running rack, so they do go stale;
retake them with headless Chrome or Edge against the Pi:

```bash
msedge --headless=new --virtual-time-budget=6000 --window-size=1180,1560 --screenshot=docs/dashboard.png http://192.168.10.16:5000/
```

`face_config.json` is untracked, machine-local state written by the proxy on
the Jetson, like `bench_history.json`.

`bench_history.json` is untracked — it is machine-local data written by the app,
not configuration.

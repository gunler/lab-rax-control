# lab-rax-control

Fan control and monitoring for a small AI lab rack: a Raspberry Pi 3 regulating
the case fans, and a Jetson Orin running Ollama. One CRT-styled dashboard,
hosted by the Pi, shows both machines. The Jetson also drives two displays of
its own — a 128x64 OLED, and a ring of ten WS2812Bs in the rack ceiling.

The design goal is that the fan controller keeps working when things break.
Every data path has a fallback, and the dashboard shows in amber which one is
currently carrying the load.

![The dashboard tab](docs/dashboard.png)

---

## Topology

```mermaid
flowchart LR
    subgraph PI["Raspberry Pi 3 · LabRax"]
        FLASK["lab_rax_control_v5.py<br/>Flask :5000"]
        FANS["PWM fans<br/>BCM 2 · BCM 3"]
        FLASK --> FANS
    end

    subgraph JET["Jetson Orin"]
        PROXY["oled_proxy_v6.py"]
        OLLAMA["Ollama :11434"]
        OLED["SH1106 OLED"]
        RING["10x WS2812B<br/>ceiling ring"]
        PROXY --> OLED
        PROXY -->|"SPI1 MOSI"| RING
        PROXY -->|"proxies :11435"| OLLAMA
    end

    BROWSER["Browser"] -->|"HTTP :5000"| FLASK
    FLASK -->|"HTTP :11436/stats · primary"| PROXY
    FLASK -->|"HTTP :11435 /api/chat · benchmark"| PROXY
    FLASK -->|"HTTP :11434 · models"| OLLAMA
    FLASK -.->|"SSH · fallback"| JET

    PI <-->|"direct cable<br/>192.168.50.0/24"| JET
    PI <-.->|"WiFi 192.168.10.0/24<br/>fallback"| JET
```

---

## What runs where

| File | Machine | Role |
|---|---|---|
| `lab_rax_control_v5.py` | Raspberry Pi 3 | Fan regulation, dashboard, benchmark and model management on port 5000 |
| `templates/index_v5.html` | Raspberry Pi 3 | The dashboard itself — must sit in `templates/` beside the script |
| `oled_proxy_v6.py` | Jetson Orin | OLED, LED ring, Ollama proxy on 11435, stats server on 11436. Deployed there as `oled_proxy.py` |
| `oled_face.py` | Jetson Orin | The idle face drawn on the OLED. Imported by the proxy; deployed under its own name |
| `led_ring.py` | Jetson Orin | The scenes shown on the ceiling ring. Imported by the proxy |
| `ws2812_spi.py` | Jetson Orin | Turns a frame into the SPI bytes a WS2812B understands. Imported by the proxy |
| `jetson_spi_pinmux.py` | Jetson Orin | Routes the header's SPI1 pads. Run from `oled_proxy.service` at every start — without it the ring is dark after a reboot |
| `oled_proxy-spi-pinmux.conf` | Jetson Orin | The systemd drop-in that does that. Installed as `/etc/systemd/system/oled_proxy.service.d/spi-pinmux.conf` |
| `ha_bridge.py` | Raspberry Pi 3 | Optional. Republishes `/data` to Home Assistant over MQTT |

`oled_proxy_v6.py` sits in front of Ollama and counts tokens as they stream
past, which is where the tokens/sec figures come from. Both Ollama's own API and
the OpenAI-compatible one under `/v1` are counted. It also keeps one
`tegrastats` process running and publishes everything it reads.

Every earlier version is still tracked and still deployable, which is what makes
each upgrade a one-line change in a systemd unit rather than a leap:

| Rollback pair | What you lose |
|---|---|
| `lab_rax_control_v5.py` + `templates/index_v5.html` + `oled_proxy_v5.py` | The fix for the connection leak, see below. Everything else is identical |
| `lab_rax_control_v4.py` + `templates/index_v4.html` + `oled_proxy_v4.py` | The MODELLER tab. Everything else is identical |
| `lab_rax_control_v3.py` + `templates/index_v3.html` + `oled_proxy_v3.py` | The LED ring. Everything else is identical |
| `lab_rax_control_v2.py` + `templates/index.html` + `oled_proxy_v2.py` | The face and the benchmark too. Needs no `oled_face.py` alongside it |

**v6 is a proxy-only release; the Pi stays on v5.** Every proxy up to and
including v5 leaks threads and sockets on each connection, because a client
hanging up was never passed on to Ollama. After enough requests the service hits
its task limit and port 11435 stops answering, while `/stats` keeps working and
systemd still says `active`. Rolling the proxy back brings that back. To check,
run `systemctl show oled_proxy -p TasksCurrent` on the Jetson: about 15 is normal
when idle, thousands is the leak, and a restart clears it.

The v5 files add routes and one reading (free disk space), so the same holds for
them: an older proxy only means the Pi asks for the disk over SSH instead.

The v4 files add routes and a thread rather than changing anything the v3 ones
did, so the two machines can be upgraded in either order — an older Pi simply
never asks for `/led_config`, and an older proxy answers `404` when it does.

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

Five tabs — `#`, `#face`, `#led`, `#bench` and `#models` — so a reload keeps the view you
were on.

**DASHBOARD.** Tokens/sec with a sparkline, model and active link, all
temperatures as ASCII gauges, Jetson CPU/GPU load with rolling history, unified
memory and swap, Ollama process figures, fan control, and the restart buttons
below.

**DESKBUDDY.** The face's display mode and every threshold it reacts to. See
below.

![The Deskbuddy tab](docs/deskbuddy.png)

**LED-STRIP.** The ceiling ring as it is right now, drawn from the frame the
strip was actually given, plus its mode, an on/off switch, brightness, and every
threshold and piece of geometry it uses. See below.

![The LED-STRIP tab, with the ring asleep](docs/led_strip.png)

**BENCHMARK.** See below.

**MODELLER.** What is installed in Ollama, and how much disk is left. See below.

The 1 Hz poll runs on all five tabs — the fan controller is the thing that must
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
`lab_rax_control_v5.py` — change them there if yours differ.

---

## Benchmark

Pick two downloaded models, run the same prompt through both and compare the
answers and the numbers side by side.

**Sequential, never concurrent.** Model A runs to completion, then model B.
This is not a preference: `oled_proxy_v6.py` tracks one request at a time in a
single `STATE["current"]` slot, so two overlapping runs would corrupt the
tok/s measurement for both.

**Routed through the OLED proxy.** Inference goes to `:11435`, not straight to
Ollama, so a benchmark lights up the OLED and the dashboard's token panel while
it runs — switch tabs mid-run and the sparkline is moving. The model *list*
goes direct to `:11434` instead. In the v2 and v3 proxies every connection
claims that single stats slot, so fetching the list through them would blank the
live token count of a generation already in flight. Since v4 only requests that
generate text claim it.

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

## Models

The MODELLER tab lists every model Ollama has installed, deletes them, downloads
new ones, and makes versions of them with another context window.

![The Modeller tab](docs/models.png)

### Versions share a file

A version is a new name for the same weights with its own `num_ctx`, made with
Ollama's `/api/create`. Everything else — template, stop words, temperature — is
inherited. It takes a few hundred bytes, not another 5 GB, which is why the
table says `delad` instead of a size.

The other side of that: **deleting the original frees nothing while a version of
it remains**. The button says so before the second click. The Pi reads which
file each model uses from `/api/show`, so the grouping is by actual file, not by
guessing from names.

The context can be set up to what the model was made for. Whether it *fits* is a
different question: context is allocated in unified memory when the model loads,
so 64k on a large model may push it onto the CPU or fail to load at all.

A new version cannot take a name that is already in use. Ollama itself would
silently replace the existing model.

### Downloading

From the Ollama library, by name, or from Hugging Face, by repo or pasted link.
For Hugging Face the Pi lists the repo's GGUF files with their sizes, so the
variant can be picked knowing whether it fits. Not everything there can be used:

- Only GGUF. Ollama cannot run a safetensors repo from Hugging Face directly.
- Files split into several parts (`-00001-of-00003`) are left out, because
  Ollama refuses them.
- Private and gated repos need Ollama's own key registered with a Hugging Face
  account, which this page does not do.

The Jetson does the downloading; the Pi follows it from a worker thread, so the
page can be closed. One download at a time. Cancelling, or restarting the Pi
service, stops it — but Ollama keeps what it has, and downloading the same model
again carries on from there. Those leftovers are removed when Ollama restarts.

A model's size is not known until the download has started. If what remains
would leave less than 1 GB free (`DISK_RESERVE`), it is stopped with a message.

Deleting unloads the model from memory first, since a file that is still open
keeps its disk space. Deleting and creating are refused with a `409` while a
benchmark is running.

### Disk space

Ollama does not report it, so `oled_proxy_v6.py` does, under `disk` in `/stats`,
for the disk that holds Ollama's models. It asks systemd whether the `ollama`
unit sets `OLLAMA_MODELS` and otherwise looks in the usual places. With an older
proxy, or none, the Pi runs `df` over SSH. All figures are decimal GB, like
Ollama's own.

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

## The LED ring

Ten WS2812Bs glued in a circle in the roof of the LABRAX Mini, pointing down at
the two machines. It is driven by the same proxy and off the same signals as the
face, with the same precedence — heat first, then the token rate, then how long
it has been quiet — because two status displays that disagree are worse than
one.

![Every scene the ring can show](docs/led_scenes.png)

`docs/led_preview.gif` is the same set animated. Both come out of
`preview_led.py`, which draws a plan view of the ceiling: the emitters, and the
wash they throw on the roof panel, which is most of what you actually see.

The strip is a *circle*, so the scenes are written in angles rather than pixel
indices — a scene decides what colour belongs at a point on the ring and the
geometry decides which LED that is. Rotating the whole picture is then one
setting, which is what a ring glued down wherever the tape allowed needs.

| Scene | Signal | Looks like |
|---|---|---|
| Asleep | `/api/ps` is empty | Deep blue, the whole ring breathing at about 12 a minute |
| Waking | A request opens while asleep | One bright cyan lap of the ceiling |
| Loading | Request open, no tokens yet | Amber comet, quick — nothing is known yet |
| Generating | Tokens flowing | Comet whose hue and speed both ride tok/s: red and slow at `tps_low`, cyan and quick at `tps_high` |
| Neutral | A model is resident, nothing happening | A slow green swell drifting round the ring |
| Bored | Quiet for `bored_after_s`, model still resident | One dim dot wandering the ceiling |
| Hot | GPU at or over `gpu_hot_c` | A slow red pulse on the whole ring |

Deliberately a pulse and not a strobe: the hot scene can run for the length of a
long generation, and a flashing light in a room stops being information long
before it stops being unbearable.

That is `auto` mode. The LED-STRIP tab can override it:

| `mode` | The ring shows |
|---|---|
| `auto` | The table above |
| `thermal` | A dial — how far round the ring lights is the GPU temperature, blue through red |
| `static` | A plain lamp, one colour at one brightness |
| `off` | Nothing. The strip is written black rather than left as it was |

`thermal` exists because a ring in a ceiling is the one display here you can read
from the doorway, so that mode spends the geometry on the number instead of on
an animation. The partially-filled LED at the end of the arc is dimmed by the
fraction it covers, which buys back most of the resolution ten pixels cost you.

The tab draws the ring as it actually is: `/stats` publishes the ten RGB values
the strip was last given, and the page paints those. It is a 1 Hz sample of a
30 fps animation, so a spinning comet lands somewhere different every poll — but
it is the real frame, not a second implementation of the animation in JavaScript
that would need keeping in step.

### Wiring

The Jetson has no PWM-plus-DMA path to a header pin the way a Pi does, and
bit-banging 800 kHz from Python is hopeless — one scheduler hiccup mid-frame is
a strip full of random colours. So the frame is pre-rendered into SPI bytes and
handed to the SPI controller in a single write, **four SPI bits per LED bit at
3.2 MHz**. Ten LEDs is 168 bytes; the controller clocks it out on its own and
nothing in Python has to be on time.

Every tutorial uses three bits at 2.4 MHz instead. It hits the same 1.25 µs
period with less data, and it was tried here first — it puts the one-bit's high
time at 0.83 µs against a datasheet maximum of 0.85, and on this strip that
failed in a way worth recording:

> The first two LEDs were solid and correct. Everything after them was noise,
> and the noise was different in every frame.

That is the signature of a marginal bit rather than a wiring fault. Each
WS2812B retimes what it received before passing it down the chain, so a bit
that only just decodes is not a local glitch — it is an error every LED after
it inherits. Four bits at 3.2 MHz costs a third more bytes and puts both pulses
in the middle of their windows (0.31 µs and 0.63 µs) rather than on an edge.
`test_led_states.py` asserts those two numbers, so the cheaper encoding cannot
quietly come back.

| Jetson 40-pin | Strip |
|---|---|
| pin 19, SPI1_MOSI | DIN, through a level shifter |
| pin 6, GND | GND — shared with the supply's ground, which is not optional |
| 5 V | +5 V |

### Routing the header to SPI1

The pads are not connected to anything out of the box. `/dev/spidev0.0` opens,
the controller runs, writes succeed — and pin 19 sits at 0 V, because nothing
has claimed the pad.

NVIDIA's tool for this is jetson-io, and on the Orin Nano Super it fails:

```
RuntimeError: No DTB found for NVIDIA Jetson Orin Nano Engineering Reference
Developer Kit Super!
```

It looks in `/boot/dtb/`, which does not exist on a board that boots its device
tree from a partition. Creating the directory and copying the matching DTB into
it is enough to make the tool run:

```bash
sudo mkdir -p /boot/dtb && sudo cp /boot/tegra234-p3768-0000+p3767-0005-nv-super.dtb /boot/dtb/
```

Pick the file whose `compatible` matches `/proc/device-tree/compatible` exactly
— for this board the `-nv-super` one — or jetson-io refuses with "Multiple DTBs
found". Then generate the overlay *without* applying it:

```bash
sudo python3 /opt/nvidia/jetson-io/config-by-function.py -o dtbo spi1
```

That writes `/boot/jetson-io-hdr40-user-custom.dtbo` and touches nothing else.
`-o dt` would additionally rewrite `extlinux.conf` to boot a different DTB;
this route avoids that. Add one line to the existing `LABEL primary` instead:

```bash
sudo sed -i '/^ *INITRD \/boot\/initrd$/a\      OVERLAYS /boot/jetson-io-hdr40-user-custom.dtbo' /boot/extlinux/extlinux.conf
```

Reboot. The overlay carries five pads and nothing else — `spi1_mosi_pz5`,
`spi1_miso_pz4`, `spi1_sck_pz3`, `spi1_cs0_pz6`, `spi1_cs1_pz7` — so I2C on
pins 3/5 keeps working, which matters because that is the bus the OLED is on.
`config-by-function.py` is additive: it enables what you name on top of what is
already enabled rather than replacing the set.

Add the user to the `spi` group, or `sudo` it, or drop in a udev rule — without
read/write on `/dev/spidev0.0` the ring stays dark and the tab says so.

**Do not trust `pinmux-pins` here.** With the overlay applied and the strip
working, debugfs still reports

```
pin 135 (SPI1_MOSI_PZ5): (MUX UNCLAIMED) (GPIO UNCLAIMED)
```

because that line describes which *driver* has claimed the pin through the
pinctrl framework, not what the hardware register holds. Reading it as hardware
state sent this bring-up chasing a fault that had already been fixed.
`jetson_spi_pinmux.py --dump` reads the registers themselves, and that is the
answer that counts:

```bash
sudo python3 jetson_spi_pinmux.py --dump
```

Pin 19's pinmux register at `0x0243d040` reading `0x00000400` means the pad is
routed to SPI1, whatever debugfs says. `0x00000055` is the unrouted default.

### The overlay is not enough

On this board the overlay did **not** hold across reboots. Measured, not
guessed: after one reboot the registers read `0x00000400` and the ring worked;
after the next they read `0x00000055` and it was dark, with `extlinux.conf`
unchanged in between. So the pads are routed at service start instead, by the
same script that reads them:

```bash
sudo mkdir -p /etc/systemd/system/oled_proxy.service.d
```

```bash
printf '[Service]\nExecStartPre=+/usr/bin/python3 /home/max/jetson_spi_pinmux.py --apply\n' | sudo tee /etc/systemd/system/oled_proxy.service.d/spi-pinmux.conf
```

```bash
sudo systemctl daemon-reload && sudo systemctl restart oled_proxy.service
```

`oled_proxy-spi-pinmux.conf` in this repository is that file with the reasoning
in it. `ExecStartPre` rather than a unit of its own, because ordering between
two units is a thing that can be got wrong and "the line before the one that
needs it" is not. The leading `+` runs it as root — `jetson_spi_pinmux.py` maps
`/dev/mem`, and the proxy should not be given that just to turn a light on.
Writing the same values twice does nothing, so re-running it on every restart
costs nothing either.

The register map comes from [JETGPIO](https://github.com/Rubberazer/JETGPIO),
MIT licensed, which reaches the same conclusion from the other direction: it
routes the pads itself and then uses ordinary spidev, with "no need to change
the device tree, no need to reconfigure via jetson-io".

The overlay can stay in `extlinux.conf` — it is five pads and harmless — but
nothing depends on it.

**The 3.3 V problem.** A WS2812B reads a logic high at 0.7 × VDD, which at 5 V is
3.5 V — above what a 3.3 V header pin can produce. It very often works anyway,
and then fails on a warm day. A 74AHCT125 on the data line is the clean fix;
feeding the strip through a diode so it runs at about 4.3 V is the lazy one.

**Power.** Ten WS2812Bs at full white is about 610 mA, which is more than the
header's 5 V pin should be asked for. `max_ma` (default 500) is the insurance:
before every write the frame is checked against it and, if it would go over, the
whole frame is dimmed uniformly — uniformly on purpose, since dropping only the
brightest LED to fit would change what the picture says. The tab shows when the
cap is biting. Raise it if the strip gets its own supply.

Nothing about the strip can take the rest down. Missing `spidev`, an
unconfigured header, a permissions problem, a failed write — each leaves the
animation running against a driver that drops frames, the OLED and the dashboard
untouched, and the reason printed under `driver` in the tab.

### Settings

Same arrangement as the face: settable at runtime from the LED-STRIP tab, which
builds its fields from the ranges the proxy reports and shows what a save
actually applied. The same thing curl gets:

```bash
curl http://192.168.10.38:11436/led_config
```

```bash
curl -X POST http://192.168.10.38:11436/led_config -H 'Content-Type: application/json' -d '{"mode": "static", "brightness": 20}'
```

| Key | Default | Meaning |
|---|---|---|
| `mode` | `auto` | Which picture wins, before anything below gets a say |
| `brightness` | 45 | Master level, % |
| `sleep_brightness` | 12 | Level while asleep or bored — it is a room, not a lab |
| `spin_s` | 2.5 | Seconds per revolution at the base rate |
| `comet_len` | 4 | Tail length, in LEDs |
| `origin_deg` | 0 | Rotates the whole picture round the ceiling |
| `reverse` | 0 | `1` if the data runs the other way round the ring |
| `tps_high` | 25 | At or above: fast and cyan |
| `tps_low` | 5 | At or below: slow and red |
| `gpu_hot_c` | 70 | Red pulse above this |
| `bored_after_s` | 60 | Quiet this long, model still resident → bored |
| `static_hue` | 140 | Lamp colour, degrees |
| `static_sat` | 55 | Lamp saturation, % |
| `thermal_min_c` | 35 | Bottom of the dial |
| `thermal_max_c` | 80 | Top of the dial |
| `max_ma` | 500 | Power cap |

`origin_deg` and `reverse` are there because a strip gets glued down where it
fits: pixel 0 is wherever the wire happened to arrive, and the data runs
whichever way you started. Set those two once and every scene is oriented,
including the ring drawing on the dashboard.

Accepted values are written to `led_config.json` next to the script and reloaded
at startup, mode included — so the light comes back the way you left it after a
reboot. `LED_FPS` is not in there: like `FACE_FPS`, it is a property of the wire
rather than a preference.

Brightness is gamma corrected at 2.2 before it reaches the LEDs, because a
linear ramp spends most of its range in a narrow band of apparent brightness and
the sleep breathing would read as a step. That means the values above are
perceptual, which is also why the dashboard's ring drawing has to undo the
correction: a screen applies its own curve, and painting the strip's bytes
straight into an SVG corrects twice and renders a lit ring as black.

### Development tools

`led_ring.py` imports nothing but `math` and `ws2812_spi.py` imports `spidev`
lazily, so all of this runs on a laptop:

```bash
python preview_led.py
```

writes `docs/led_preview.gif` and `docs/led_scenes.png` from the real `Ring`.
Tune scenes there rather than on the Jetson.

```bash
python test_led_states.py
```

stubs luma and drives the proxy's real `render_led_frame()` against a synthetic
clock: the scene mapping, the geometry, the WS2812B bit encoding, the power cap,
and the config validation. The strip is never opened, so it also exercises the
degraded path the Jetson takes when SPI is not configured.

```bash
python mock_pi_v2.py
```

serves the dashboard against a fake Pi on port 8099, running the *real* ring in
a thread and cycling it through every scene on a timer — the fastest way to see
a change to a scene without a rack.

---

```bash
python test_models.py
```

runs the real `/models/*` routes against a fake Ollama: grouping, versions,
deleting, a download followed to the end and cancelled, and a disk that is too
small. This one needs flask.

```bash
python mock_pi_v3.py
```

serves the real v5 app on port 8099 against the same fake Ollama, which is the
way to click through the MODELLER tab without a rack.

---

## Setup

### Dependencies

Pi (add `python3-paho-mqtt` if you want the Home Assistant bridge):

```bash
sudo apt install python3-flask python3-rpi.gpio
```

Jetson:

```bash
pip3 install requests psutil pillow luma.oled spidev
```

`spidev` is only needed for the LED ring; without it the proxy still runs and
the LED-STRIP tab reports why the strip is dark. See "The LED ring" for the
header configuration it also needs.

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

`lab_rax_control_v5.py`:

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

`oled_proxy_v6.py` has `UPSTREAM`, `LISTEN`, `STATS_PORT`, `FACE_FPS`,
`LED_COUNT`, `LED_FPS` and the path to the logo bitmap. Neither display's
settings are constants — the face's live in `FACE_DEFAULTS` and the ring's in
`LED_DEFAULTS`, both settable at runtime; see "The OLED face" and "The LED
ring".

`ws2812_spi.py` holds the wire-level constants: `SPI_BUS`, `SPI_DEVICE`,
`SPI_HZ`, `BITS_PER_BIT`, the two bit patterns and the reset padding. They are
one setting in four parts — `BITS_PER_BIT / SPI_HZ` has to come out at 1.25 µs,
and the number of one-bits in each pattern sets the pulse widths. Change any of
them alone and the strip stops decoding. `test_led_states.py` checks all three
numbers, so a mistake here fails a test rather than a rack.

---

## Deployment

Target layout:

| Machine | Path | Contents |
|---|---|---|
| Pi | `~/fan-ctrl/` | `lab_rax_control_v5.py`, `templates/index_v5.html` |
| Pi | `~/ha_labrax/` | `ha_bridge.py`, `ha_bridge.conf` |
| Jetson | `~/` | `oled_proxy.py` (the v5 file, renamed), `oled_face.py`, `led_ring.py`, `ws2812_spi.py`, `jetson_spi_pinmux.py` |
| Jetson | `/etc/systemd/system/oled_proxy.service.d/` | `spi-pinmux.conf`, from `oled_proxy-spi-pinmux.conf` |

```bash
scp lab_rax_control_v5.py rax@192.168.10.16:~/fan-ctrl/
```

```bash
scp templates/index_v5.html rax@192.168.10.16:~/fan-ctrl/templates/
```

The v5 files sit **beside** the older ones rather than replacing them, so the
unit has to be pointed at the new script. A drop-in leaves the original unit
file alone and makes the rollback a single `rm`:

```bash
sudo mkdir -p /etc/systemd/system/lab_rax_control.service.d
```

```bash
printf '[Service]\nExecStart=\nExecStart=/usr/bin/python3 /home/rax/fan-ctrl/lab_rax_control_v5.py\n' | sudo tee /etc/systemd/system/lab_rax_control.service.d/v5.conf
```

Upgrading, copy the older drop-ins (`v3.conf`, `v4.conf`) to the home directory
and then delete them from this one, so there is only one place that says what
runs. The last file in alphabetical order wins, so a forgotten one does no harm
until a rollback, when it decides what you get.

The empty `ExecStart=` is required. `ExecStart` is a list, and without clearing
it first systemd appends the second command instead of replacing the first, and
refuses to start the unit.

```bash
sudo systemctl daemon-reload && sudo systemctl restart lab_rax_control.service
```

To roll back: point `v5.conf` back at `lab_rax_control_v4.py`, `daemon-reload`,
restart. Every earlier pair is still on the Pi, untouched.

Name the file rather than the directory. OpenSSH 9 moved `scp` onto the SFTP
protocol, where `scp -r templates host:~/fan-ctrl/` can nest into
`~/fan-ctrl/templates/templates/` when the destination already exists, instead
of merging the way the old implementation did.

```bash
scp oled_face.py led_ring.py ws2812_spi.py max@192.168.10.38:~/
```

```bash
scp oled_proxy_v6.py max@192.168.10.38:~/oled_proxy.py
```

**All four files, and the three modules first.** `oled_proxy_v6.py` imports
`oled_face`, `led_ring` and `ws2812_spi` at module scope, so a proxy copied over
without them will not start at all — and unlike a missing `spidev`, that is not
a degraded mode, it is a service that never comes up. The preview scripts, the
test scripts and the `mock_pi` files are development tools and are never deployed.

**Mind the rename.** On the Jetson the file is installed as `oled_proxy.py`,
which is also the name of the superseded original sitting next to it in this
directory (untracked — see "Repository contents"). Copying `oled_proxy.py`
instead of `oled_proxy_v6.py` silently downgrades the Jetson: `/stats` stops
carrying `temps_c`, the Pi quietly falls back to its SSH poller, and everything
keeps working well enough that you would not notice. The `source` row on the
dashboard reading `ssh (fallback)` is the tell.

**Restart the Jetson side only while it is idle** — it proxies Ollama on 11435,
so restarting drops any inference in flight. `"status": "idle"` in `/stats`
covers only what goes through the proxy: something else using the GPU directly,
such as a separate `llama-server`, shows up as `gpu_percent` and nothing more.
The restart does not touch that, but it is a reason to look before doing
anything heavier to the machine.

Then check that `/stats` carries `disk`, which means v5 or later. v5 and v6 look
the same there, so tell them apart on the Jetson:
`grep -c hang_up ~/oled_proxy.py` prints 0 for v5.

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
| `/led_config` | GET and **POST**. The same pass-through for the ceiling ring |
| `/ollama/unload` | **POST.** Drop the resident models, or the one named in `{"model": …}`. `409` with nothing loaded or during a benchmark |

Models, same port. Every `POST` takes a JSON body, and does nothing without one.

| Path | Method | Purpose |
|---|---|---|
| `/models/list` | GET | Installed models, versions grouped under their original |
| `/models/state` | GET | The current download, disk space, and a `rev` that goes up when the list has changed |
| `/models/create` | POST | `{"from", "name", "num_ctx"}`. `409` if the name is taken or a benchmark is running |
| `/models/delete` | POST | `{"model"}`. `409` during a benchmark |
| `/models/pull` | POST | `{"model"}`. `409` if a download is already going |
| `/models/pull/cancel` | POST | Stop it |
| `/models/hf?repo=` | GET | The GGUF variants in a Hugging Face repo |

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

Jetson: `:11435` is the Ollama proxy, `:11436` serves the stats feed and both
display configs.

| Endpoint | Method | Purpose |
|---|---|---|
| `/stats` | GET | Everything the Pi dashboard reads, plus `face.*`, `led.*` and `disk` |
| `/face_config` | GET | Current values, defaults, allowed ranges, the mode list and the live mood |
| `/face_config` | POST | Merge new threshold values or a new `mode`; returns `applied` and `rejected` |
| `/led_config` | GET | The same for the ring, plus the live scene, the driver state and the last frame |
| `/led_config` | POST | Merge new ring settings or a new `mode`; returns `applied` and `rejected` |

Both configs answer in the same shape, and both refuse unknown keys,
non-numbers, out-of-range values and unknown modes *individually* rather than
failing the request — one bad field cannot take the rest down with it, and
nothing invalid ever reaches a render loop.

`led.driver_error` is deliberately not called `error`: everything else here uses
that key to mean "this request failed", and a dark strip is a working answer to
a working request.

---

## Repository contents

Only the files that actually run are tracked. The earlier versions
(`lab_rax_control.py`, `oled_proxy.py` and the standalone root `index.html`)
stay untracked on the dev machine as a rollback reference — see `.gitignore`.

Every superseded *version* is tracked, because each new one supersedes the last
without replacing it: the fan logic is identical across all of them, so any pair
stays deployable as a one-line rollback in the systemd unit. `oled_proxy_v2.py`
is the face-less rollback and needs no `oled_face.py`; `oled_proxy_v3.py` is the
ring-less one and needs no `led_ring.py` or `ws2812_spi.py`.

The development tools are tracked but never deployed — they run on the dev
machine and none of them needs luma, spidev or RPi.GPIO. Only the last two need flask:

| Tool | What it does |
|---|---|
| `preview_face.py` | Renders the face to `docs/` |
| `preview_led.py` | Renders the ring to `docs/` |
| `test_face_states.py` | Drives the proxy's real face state machine on a synthetic clock |
| `test_led_states.py` | The same for the ring, plus the SPI encoding and the power cap |
| `test_face_config_http.py` | Starts the real stats server and checks the HTTP contract |
| `test_proxy_stats.py` | Runs the real proxy against a fake Ollama and checks the token counts |
| `mock_pi.py` | Serves `templates/index_v3.html` with fabricated readings on 8099 |
| `mock_pi_v2.py` | The same for `templates/index_v4.html`, with the real `Ring` running behind it |
| `mock_pi_v3.py` | Runs the real `lab_rax_control_v5.py` against a fake Ollama |
| `test_models.py` | Checks the `/models/*` routes the same way |

The mocks are the only way to click through the page without a rack;
`.claude/launch.json` starts them, and is itself untracked with the rest of
`.claude/`.

`docs/` holds the images this README embeds, and they are tracked even though
most of them are generated. `faces.png`, `face_preview.gif`, `led_scenes.png`
and `led_preview.gif` come out of the two preview scripts and are deterministic
— same seed, same settle times, same pixels — so regenerating them produces no
diff unless the face or the scenes themselves changed, which is exactly when the
README should change too. `dashboard.png`, `deskbuddy.png` and `led_strip.png` are
screenshots of the running rack, so they do go stale; retake them with headless
Chrome or Edge against the Pi, adding `#face` or `#led` for the other two.
`models.png` comes from `mock_pi_v3.py`, so that it does not publish what the
rack really has installed:

```bash
msedge --headless=new --virtual-time-budget=6000 --window-size=1180,1560 --screenshot=docs/dashboard.png http://192.168.10.16:5000/
```

`face_config.json` and `led_config.json` are untracked, machine-local state
written by the proxy on the Jetson, like `bench_history.json`.

`bench_history.json` is untracked — it is machine-local data written by the app,
not configuration.

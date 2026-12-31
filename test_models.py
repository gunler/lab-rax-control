"""Drive the real /models/* routes against a fake Ollama.

Covers what the MODELLER tab promises: which models share a file, what may be
created, that a download can be followed and cancelled, and that a disk which is
too small is noticed. Also oled_proxy_v5's disk reading. Needs flask.

    python test_models.py
"""

import os
import sys
import tempfile
import time

# Installs the luma stubs oled_proxy needs, as a side effect.
import test_led_states                              # noqa: F401
import oled_proxy_v5 as P
import mock_pi_v3 as M

APP, O = M.APP, M.OLLAMA
FAILURES = []


def check(label, ok, detail=""):
    print("  %-4s %s%s" % ("ok" if ok else "FAIL", label,
                           "" if ok else "   <- %s" % (detail,)))
    if not ok:
        FAILURES.append(label)


M.sample_models()
M.start_jetson()
web = APP.app.test_client()


def set_disk(free=None):
    disk = O.disk()
    if free is not None:
        disk["free"] = free
    APP.state_set(otop={"disk": disk}, models=M.loaded_models())


def listing():
    return web.get("/models/list").get_json()


def by_name():
    return {m["name"]: m for m in listing()["models"]}


def state():
    return web.get("/models/state").get_json()


def wait_pull(want, seconds=8):
    end = time.time() + seconds
    while time.time() < end:
        pull = state()["pull"]
        if want(pull):
            return pull
        time.sleep(0.03)
    return state()["pull"]


def ended(pull):
    return pull["state"] != "running"


set_disk()

print("listing")
names = [m["name"] for m in listing()["models"]]
check("versions follow their original",
      names.index("llama3.2-16k:latest") == names.index("llama3.2:3b") + 1, names)
v = by_name()["llama3.2-16k:latest"]
check("a version knows its context, limit and original",
      (v["version"], v["num_ctx"], v["max_ctx"], v["root"], v["shared_with"])
      == (True, 16384, 131072, "llama3.2:3b", ["llama3.2:3b"]), v)
check("no num_ctx means the default", by_name()["gemma3:4b"]["num_ctx"] is None)
shows = sum(1 for c in O.calls if c[1] == "/api/show")
listing()
check("unchanged models are not asked about again",
      sum(1 for c in O.calls if c[1] == "/api/show") == shows)

print("create")
create = lambda **b: web.post("/models/create", json=b)
rev = state()["rev"]
r = create(**{"from": "gemma3:4b", "name": "gemma-8k", "num_ctx": 8192})
check("creates", r.status_code == 200, r.get_json())
check("sends only num_ctx, the rest is inherited",
      O.calls and [c for c in O.calls if c[1] == "/api/create"][-1][2]
      == {"model": "gemma-8k", "from": "gemma3:4b",
          "parameters": {"num_ctx": 8192}, "stream": False})
check("shows up with its context", by_name()["gemma-8k:latest"]["num_ctx"] == 8192)
check("rev went up", state()["rev"] > rev)
for label, body, status in (
        ("taken name", {"from": "gemma3:4b", "name": "Gemma-8K:latest", "num_ctx": 4096}, 409),
        ("over the model's max", {"from": "mistral:7b", "name": "m-64k", "num_ctx": 65536}, 400),
        ("under the minimum", {"from": "mistral:7b", "name": "m-0", "num_ctx": 1}, 400),
        ("not a number", {"from": "mistral:7b", "name": "m-x", "num_ctx": "x"}, 400),
        ("bad name", {"from": "mistral:7b", "name": "å ä", "num_ctx": 4096}, 400),
        ("missing original", {"from": "nope", "name": "n", "num_ctx": 4096}, 404)):
    r = create(**body)
    check("refuses: " + label, r.status_code == status, (r.status_code, r.get_json()))

print("delete")
delete = lambda name: web.post("/models/delete", json={"model": name})
r = delete("llama3.2:3b")
check("deletes an original", r.status_code == 200, r.get_json())
v = by_name()["llama3.2-16k:latest"]
check("its version takes over the file", not v["version"] and v["shared_with"] == [], v)
del O.calls[:]
delete("llama3.2-16k:latest")
paths = [c[1] for c in O.calls]
check("a loaded model is unloaded first",
      paths.index("/api/generate") < paths.index("/api/delete"), paths)
r = delete("nope")
check("ollama's own error comes through",
      r.status_code == 502 and "not found" in r.get_json()["error"], r.get_json())
check("nothing happens without a JSON body",
      web.post("/models/delete", data={"model": "gemma3:4b"}).status_code == 400
      and "gemma3:4b" in by_name())

APP.bench_set(state="running")
check("both are refused during a benchmark",
      delete("gemma3:4b").status_code == 409
      and create(**{"from": "gemma3:4b", "name": "z", "num_ctx": 4096}).status_code == 409)
APP.bench_set(state="idle")

print("download")
pull = lambda name: web.post("/models/pull", json={"model": name})
O.pull_bytes_s = 2 * M.GB
rev = state()["rev"]
check("starts", pull("phi4-mini:3.8b").status_code == 200)
check("only one at a time", pull("qwen3:4b").status_code == 409)
p = wait_pull(lambda p: p["speed"])
check("reports size, speed and time left",
      p["total"] == O.pull_size and 0 < p["completed"] and p["speed"] > M.GB
      and p["eta"] is not None, p)
p = wait_pull(ended)
check("finishes", p["state"] == "done", p)
check("is in the list, and rev went up",
      "phi4-mini:3.8b" in by_name() and state()["rev"] > rev)

O.pull_bytes_s = M.GB // 100
pull("qwen3:4b")
wait_pull(lambda p: p["completed"])
web.post("/models/pull/cancel", json={})
p = wait_pull(ended, 2)
check("cancels", p["state"] == "cancelled", p)
time.sleep(0.4)
check("ollama's end of it stopped too", O.aborted == 1, O.aborted)

# Cancelling works by shutting the socket down under a blocked read. Linux, which
# the Pi runs, wakes that read at once. Windows leaves it waiting, so there this
# would test the dev machine rather than the app.
if sys.platform == "win32":
    print("  skip cancels one that has gone quiet   <- needs Linux")
else:
    O.pull_silent = True
    pull("qwen3:4b")
    time.sleep(0.3)
    web.post("/models/pull/cancel", json={})
    p = wait_pull(ended, 2)
    check("cancels one that has gone quiet", p["state"] == "cancelled", p)
    O.pull_silent = False
    time.sleep(0.4)

O.pull_error = "pull model manifest: file does not exist"
pull("finnsinte")
p = wait_pull(ended)
check("ollama's error is shown", p["error"] == O.pull_error, p)
O.pull_error = None

set_disk(free=3 * M.GB)
pull("qwen3:4b")
p = wait_pull(ended)
check("stops when it will not fit",
      p["state"] == "error" and "plats" in p["error"], p)
set_disk()

print("names")
for text, want in (
        ("qwen3:4b", "qwen3:4b"), (" ollama run qwen3 ", "qwen3"),
        ("https://ollama.com/library/gemma3:4b", "gemma3:4b"),
        ("https://ollama.com/user/thing", "user/thing"),
        ("hf.co/bartowski/Llama-GGUF:Q4_K_M", "hf.co/bartowski/Llama-GGUF:Q4_K_M"),
        ("", None), ("a b", None), ("http://evil.example/x/y", None),
        ("../../etc", None)):
    got = APP.parse_pull_name(text)
    check("pull %r" % text, got == want, got)
for text, want in (
        ("a/b-GGUF", "a/b-GGUF"), ("https://huggingface.co/a/b/tree/main", "a/b"),
        ("https://huggingface.co/a/b?show=x#y", "a/b"),
        ("ollama run hf.co/a/b:Q4_K_M", "a/b"), ("bara-namn", None),
        ("a/..%2f..", None), ("", None)):
    got = APP.parse_hf_repo(text)
    check("repo %r" % text, got == want, got)

print("hugging face")
r = web.get("/models/hf?repo=bartowski/Llama-3.2-3B-Instruct-GGUF").get_json()
check("lists the variants, smallest first",
      [v["tag"] for v in r["variants"]] == ["Q4_K_M", "Q5_K_M", "Q6_K", "Q8_0", "F16"], r)
check("counts the split files it left out", r["skipped"] == 2, r)
check("a missing repo is a 404", web.get("/models/hf?repo=a/saknas").status_code == 404)
twins, _ = APP.hf_variants([
    {"type": "file", "path": "a-Q4_K_M.gguf", "size": 2},
    {"type": "file", "path": "b-Q4_K_M.gguf", "size": 1},
    {"type": "file", "path": "odd.gguf", "size": 3}])
check("falls back to the filename when the quantisation is no use",
      [v["tag"] for v in twins] == ["b-Q4_K_M.gguf", "a-Q4_K_M.gguf", "odd.gguf"], twins)

print("disk")
check("taken from /stats", state()["disk"]["source"] == "stats")
real_ssh = APP.ssh
APP.ssh = lambda cmd, timeout=6: (
    "Filesystem     1-blocks         Used    Available Capacity Mounted on\n"
    "/dev/nvme0n1p1 250000000000 80000000000 160000000000      34% /\n")
APP.state_set(otop={"status": "idle"})
d = state()["disk"]
check("falls back to df over ssh", (d or {}).get("free") == 160000000000
      and d["source"] == "ssh", d)
APP.ssh = real_ssh
if os.name == "posix":
    df = os.popen("sh -c '%s'" % APP.DISK_SSH_CMD.replace("'", "'\\''")).read()
    check("the ssh command really works in a shell", APP.parse_df(df) is not None, df)

with tempfile.TemporaryDirectory() as tmp:
    d = P.read_disk(os.path.join(tmp, "finns", "inte"))
    check("the proxy climbs to a folder that exists",
          d and d["path"] == tmp and 0 <= d["free"] <= d["total"], d)
os.environ["OLLAMA_MODELS"] = "/data/ollama"
check("the proxy respects OLLAMA_MODELS", P.ollama_models_dir() == "/data/ollama")

APP.state_set(link=None, otop=None)
check("a missing jetson is an answer, not a crash",
      listing()["error"] and state()["disk"] is None
      and pull("qwen3").status_code == 503)

print("\n%s" % ("%d FAILED: %s" % (len(FAILURES), ", ".join(FAILURES))
                if FAILURES else "all checks passed"))
sys.exit(1 if FAILURES else 0)

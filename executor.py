"""executor.py: where run_python code runs (docs/scaling-plan.md sections 5 and 6).

LocalExecutor: sandbox_run in this container, at most SANDBOX_SLOTS runs at a time (FIFO), one uid per
slot when running as root. HttpExecutor: sends the job's files and code to an executor service
(ROLE=executor) that holds no secrets and has no egress; serve() is that service.
"""
import base64, collections, contextlib, hmac, json, os, re, shutil, stat, tempfile, threading, time
import urllib.error, urllib.parse, urllib.request
from http.server import BaseHTTPRequestHandler

import sandbox_run
from formats import FORMATS
from obs import METRICS


def preamble(view, in_dir, out_dir, helpers):
    """Variables the model's script sees. Paths are relative to wherever the run happens."""
    spec = FORMATS[view["format"]]
    in_path = os.path.join(in_dir, "input" + spec["ext"]) if view["has_input"] else None
    out_path = os.path.join(out_dir, "output" + spec["ext"])
    files = {f["name"]: os.path.join(in_dir, f["stored"]) for f in view.get("files", [])}
    return (f"import sys; sys.path.insert(0, {helpers!r})\n"
            f"INPUT_DIR = {in_dir!r}\n"
            f"INPUT_FILES = {files!r}  # uploaded name -> path (the first one is also INPUT_FILE)\n"
            f"INPUT_FILE = {in_path!r}\nOUTPUT_FILE = {out_path!r}\n"
            f"{spec['in_var']} = {in_path!r}\n{spec['out_var']} = {out_path!r}\n")


class FairSlots:
    """Counting semaphore that serves waiters strictly in arrival order and hands out slot numbers."""
    def __init__(self, n):
        self.cond = threading.Condition()
        self.free, self.waiters = list(range(n)), collections.deque()

    @contextlib.contextmanager
    def slot(self, timeout=None):
        ticket, end = object(), None if timeout is None else time.monotonic() + timeout
        with self.cond:
            self.waiters.append(ticket)
            while self.waiters[0] is not ticket or not self.free:
                left = None if end is None else end - time.monotonic()
                if left is not None and left <= 0:
                    self.waiters.remove(ticket)
                    self.cond.notify_all()
                    raise TimeoutError("no sandbox slot before the job deadline")
                self.cond.wait(left)
            self.waiters.popleft()
            idx = self.free.pop(0)
            self.cond.notify_all()
        try:
            yield idx
        finally:
            with self.cond:
                self.free.append(idx)
                self.cond.notify_all()

    def in_use(self, total):
        return total - len(self.free)

    def waiting(self):
        return len(self.waiters)


class LocalExecutor:
    def __init__(self, cfg):
        self.cfg = cfg
        self.slots = FairSlots(cfg["sandbox_slots"])
        METRICS.gauge("sandbox_slots_in_use", lambda: self.slots.in_use(cfg["sandbox_slots"]))
        METRICS.gauge("sandbox_slot_waiters", self.slots.waiting)

    def run(self, view, in_dir, out_dir, code, timeout=None, cap=64 << 10):
        cfg = self.cfg
        t_wait = time.monotonic()
        with self.slots.slot(timeout) as idx:
            METRICS.observe("sandbox_wait", time.monotonic() - t_wait)
            left = None if timeout is None else timeout - (time.monotonic() - t_wait)
            t = max(1, int(min(cfg["timeout"], left))) if left is not None else cfg["timeout"]
            uid = cfg["uid_base"] + idx if os.geteuid() == 0 and cfg.get("uid_base") else 65534
            t0 = time.monotonic()
            r = sandbox_run.run(preamble(view, in_dir, out_dir, cfg["helpers"]) + code, in_dir, out_dir,
                                timeout=t, mem=cfg["mem_mb"] << 20, cap=cap,
                                extra_ro=[cfg["helpers"]] + cfg["extra_ro"], uid=uid,
                                tmp_root=cfg.get("tmp_root"), cgroup_parent=cfg.get("cgroup"),
                                allow_no_landlock=cfg.get("allow_no_landlock", False))
            METRICS.observe("sandbox_run", time.monotonic() - t0)
            return r


# ------------------------------------------------------------------ remote executor
SAFE_REL = re.compile(r"[\w .()\-]+(/[\w .()\-]+)*")


def pack_dir(d, max_total=400 << 20):
    files, total = {}, 0
    for root, _, names in os.walk(d):
        for n in names:
            p = os.path.join(root, n)
            st = os.lstat(p)
            if not stat.S_ISREG(st.st_mode):
                continue
            total += st.st_size
            if total > max_total:
                raise ValueError("files too large to transfer")
            with open(p, "rb") as f:
                files[os.path.relpath(p, d).replace(os.sep, "/")] = base64.b64encode(f.read()).decode()
    return files


def unpack_dir(d, files, clear=False):
    if clear:
        shutil.rmtree(d, ignore_errors=True)
        os.makedirs(d, exist_ok=True)
    for rel, b64 in files.items():
        if not SAFE_REL.fullmatch(rel) or ".." in rel.split("/"):
            raise ValueError(f"unsafe file name {rel!r}")
        p = os.path.join(d, *rel.split("/"))
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "wb") as f:
            f.write(base64.b64decode(b64, validate=True))


class HttpExecutor:
    """Remote executor. mode="token": Authorization carries EXECUTOR_TOKEN (our own executor service).
    mode="aca-sessions": Azure Container Apps dynamic sessions running the executor image as a custom
    container session pool; Authorization carries an Entra ID token for https://dynamicsessions.io and
    the executor token travels in x-executor-token. Each job gets its own session (identifier=job id),
    so jobs never share a sandbox VM."""
    ACA_SCOPE = "https://dynamicsessions.io/.default"

    def __init__(self, url, token, mode="token", credential=None, timeout_pad=30):
        self.base, self.token, self.mode, self.pad = url.rstrip("/"), token, mode, timeout_pad
        self.credential = credential
        if mode == "aca-sessions" and credential is None:
            from azure.identity import DefaultAzureCredential
            self.credential = DefaultAzureCredential()

    def _request(self, body, session):
        if self.mode == "aca-sessions":
            aad = self.credential.get_token(self.ACA_SCOPE).token
            url = f"{self.base}/run?identifier={urllib.parse.quote(session or 'default', safe='')}"
            headers = {"authorization": f"Bearer {aad}", "x-executor-token": self.token}
        else:
            url, headers = self.base + "/run", {"authorization": f"Bearer {self.token}"}
        return urllib.request.Request(url, body, {"content-type": "application/json", **headers})

    def run(self, view, in_dir, out_dir, code, timeout=None, cap=64 << 10):
        body = json.dumps({"view": view, "code": code, "timeout": timeout, "cap": cap,
                           "inputs": pack_dir(in_dir), "outputs": pack_dir(out_dir)}).encode()
        req = self._request(body, view.get("job_id"))
        t0 = time.monotonic()
        try:
            with urllib.request.urlopen(req, timeout=(timeout or 3600) + self.pad) as r:
                resp = json.load(r)
        except urllib.error.HTTPError as e:
            raise RuntimeError(f"executor HTTP {e.code}: {e.read()[:300].decode('utf-8', 'replace')}") from None
        METRICS.observe("sandbox_remote", time.monotonic() - t0)
        unpack_dir(out_dir, resp["outputs"], clear=True)
        return resp["result"]


class ExecutorHandler(BaseHTTPRequestHandler):
    """ROLE=executor HTTP API: POST /run (files + code in, result + out/ files back), health, metrics."""
    server_version = "docx-executor/0.3"
    executor, token, max_body = None, "", 0  # bound by make_handler

    def log_message(self, fmt, *args):
        pass

    def reply(self, code, obj=None, raw=None, ctype="application/json"):
        data = raw if raw is not None else json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("content-type", ctype)
        self.send_header("content-length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        path = self.path.split("?")[0]
        if path in ("/healthz", "/readyz"):
            return self.reply(200, {"ok": True, "role": "executor"})
        if path == "/metrics":
            return self.reply(200, raw=METRICS.render().encode(), ctype="text/plain; version=0.0.4")
        return self.reply(404, {"error": "not found"})

    def _authorized(self):
        got = self.headers.get("x-executor-token") or self.headers.get("authorization", "").removeprefix("Bearer ")
        return hmac.compare_digest(got.encode(), self.token.encode())

    def do_POST(self):
        if self.path.split("?")[0] != "/run":
            return self.reply(404, {"error": "not found"})
        if not self._authorized():
            return self.reply(401, {"error": "unauthorized"})
        n = int(self.headers.get("content-length") or 0)
        if n <= 0 or n > self.max_body:
            return self.reply(413, {"error": "body too large"})
        try:
            return self.reply(200, self._run(json.loads(self.rfile.read(n))))
        except (ValueError, KeyError, TypeError) as e:
            return self.reply(400, {"error": f"bad request: {e}"[:300]})

    @staticmethod
    def _view(req):
        view = {"format": req["view"]["format"], "has_input": bool(req["view"]["has_input"]),
                "files": [{"name": str(f["name"]), "stored": str(f["stored"])} for f in req["view"].get("files", [])]}
        if view["format"] not in FORMATS or any("/" in f["stored"] or f["stored"].startswith(".") for f in view["files"]):
            raise ValueError("bad view")
        return view

    def _run(self, req):
        view = self._view(req)
        work = tempfile.mkdtemp(prefix="exec-", dir=self.executor.cfg.get("tmp_root"))
        try:
            os.chmod(work, 0o755 if os.geteuid() == 0 else 0o700)
            in_dir, out_dir = os.path.join(work, "in"), os.path.join(work, "out")
            os.makedirs(in_dir); os.makedirs(out_dir)
            unpack_dir(in_dir, req["inputs"]); unpack_dir(out_dir, req["outputs"])
            r = self.executor.run(view, in_dir, out_dir, str(req["code"]), req.get("timeout"),
                                  min(int(req.get("cap") or 64 << 10), 4 << 20))
            return {"result": r, "outputs": pack_dir(out_dir)}
        finally:
            shutil.rmtree(work, ignore_errors=True)


def make_handler(executor, token, max_body):
    return type("BoundExecutorHandler", (ExecutorHandler,), {"executor": executor, "token": token, "max_body": max_body})

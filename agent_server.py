#!/usr/bin/env python3
"""agent_server.py: REST API, roles and housekeeping for the .docx/.xlsx agent (see README.md).

ROLE=all (default): API + worker + local sandbox executor in one process (BACKEND=local).
ROLE=api: HTTP API only. ROLE=worker: agent loop only. ROLE=executor: sandbox service (no secrets).
Job state, blobs and the queue come from jobs.from_env() (BACKEND=local | redis | azure).
Stdlib only in the core; redis/azure packages are imported only when selected.
"""
import base64, email.parser, email.policy, hmac, json, os, re, shutil, signal, socket, sys, tempfile
import threading, time, uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import jobs as jobstore
import sandbox_run
from executor import HttpExecutor, LocalExecutor, make_handler
from formats import FORMATS
from jobs import TERMINAL, Conflict
from obs import METRICS, log
from worker import Worker

HERE = os.path.dirname(os.path.abspath(__file__))
DOCX_MIME = FORMATS["docx"]["mime"]


def load_env_file():
    """KEY=VALUE lines from ENV_FILE, ./.env, or ~/.config/sandbox-run/env (values are never printed)."""
    candidates = ([os.environ["ENV_FILE"]] if os.environ.get("ENV_FILE")
                  else [os.path.join(HERE, ".env"), os.path.expanduser("~/.config/sandbox-run/env")])
    path = next((p for p in candidates if os.path.isfile(p)), None)
    if not path:
        return
    if os.stat(path).st_mode & 0o077:
        print(f"warning: {path} is readable by group/others, chmod 600 it", file=sys.stderr)
    with open(path) as f:
        for line in f:
            k, sep, v = line.strip().partition("=")
            if sep and k and not k.startswith("#"):
                os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))
    print(f"loaded env file {path}", file=sys.stderr)


def _int(name, default):
    return int(os.environ.get(name, str(default)))


def load_tokens():
    """token -> client from API_TOKEN (client 'default'), API_TOKENS='tok:client,...', API_TOKENS_FILE."""
    tokens = {}
    if os.environ.get("API_TOKEN"):
        tokens[os.environ["API_TOKEN"]] = "default"
    for pair in filter(None, os.environ.get("API_TOKENS", "").split(",")):
        tok, _, client = pair.strip().partition(":")
        tokens[tok] = client or "default"
    if os.environ.get("API_TOKENS_FILE"):
        with open(os.environ["API_TOKENS_FILE"]) as f:
            for line in f:
                parts = line.split()
                if len(parts) >= 2 and not parts[0].startswith("#"):
                    tokens[parts[0]] = parts[1]
    if any(not re.fullmatch(r"[\w.-]{1,64}", c) for c in tokens.values()):
        raise SystemExit("client names must match [\\w.-]{1,64}")
    return tokens


def load_config():
    data = os.environ.get("DATA_DIR", os.path.join(tempfile.gettempdir(), "docx-agent"))
    cfg = {
        "here": HERE, "role": os.environ.get("ROLE", "all"), "tokens": load_tokens(),
        "allow_no_auth": os.environ.get("ALLOW_NO_AUTH", "") == "1",
        "provider": os.environ.get("LLM_PROVIDER") or ("anthropic" if os.environ.get("ANTHROPIC_API_KEY") else "openai"),
        "max_steps": _int("MAX_STEPS", 8), "timeout": _int("SANDBOX_TIMEOUT", 60), "mem_mb": _int("SANDBOX_MEM_MB", 1024),
        "max_upload": _int("MAX_UPLOAD_MB", 20) << 20, "max_files": _int("MAX_FILES", 6),
        "max_total": _int("MAX_TOTAL_UPLOAD_MB", 50) << 20, "ttl": _int("JOB_TTL", 3600),
        "llm_concurrency": _int("LLM_CONCURRENCY", _int("MAX_CONCURRENT_JOBS", 8)),
        "sandbox_slots": _int("SANDBOX_SLOTS", max(1, os.cpu_count() or 1)),
        "deadline_s": _int("JOB_DEADLINE_S", 900), "lease_s": _int("LEASE_S", 120),
        "max_attempts": _int("MAX_ATTEMPTS", 3), "retry_base_s": _int("RETRY_BASE_S", 5),
        "max_queue_age": _int("MAX_QUEUE_AGE", 3600),
        "max_queue_depth": _int("MAX_QUEUE_DEPTH", 200), "client_cap": _int("MAX_INFLIGHT_PER_CLIENT", 2),
        "max_active_per_client": _int("MAX_ACTIVE_PER_CLIENT", 50), "small_job_bytes": _int("SMALL_JOB_BYTES", 1 << 20),
        "shutdown_grace": _int("SHUTDOWN_GRACE_S", 30), "janitor_interval": _int("JANITOR_INTERVAL", 60),
        "outline_budget": _int("OUTLINE_BUDGET_BYTES", 60000), "uid_base": _int("SANDBOX_UID_BASE", 61000),
        "result_redirect": os.environ.get("RESULT_REDIRECT", "") == "1",
        "helpers": os.environ.get("HELPERS_DIR", os.path.join(HERE, "sandbox_lib")), "data": data,
        "work_dir": os.path.join(data, "work"), "tmp_root": os.path.join(data, "work"),
        "cgroup": os.environ.get("SANDBOX_CGROUP") or None,
        "docx_version": os.environ.get("DOCX_VERSION", "1.2.0"),
        "openpyxl_version": os.environ.get("OPENPYXL_VERSION", "3.1.5"),
        "extra_ro": [p for p in os.environ.get("SANDBOX_EXTRA_RO", "").split(":") if p],  # e.g. /nix/store
        "executor_url": os.environ.get("EXECUTOR_URL"), "executor_token": os.environ.get("EXECUTOR_TOKEN", ""),
        "node": f"{socket.gethostname()}-{os.getpid()}",
    }
    os.makedirs(cfg["work_dir"], exist_ok=True)
    return cfg


class App:
    """Everything a role needs; created once by main() (tests build their own)."""
    def __init__(self, cfg, store=None, blobs=None, queue=None, executor=None):
        self.cfg = cfg
        if store is None:
            store, blobs, queue = jobstore.from_env(cfg["data"])
        self.store, self.blobs, self.queue = store, blobs, queue
        self.executor = executor
        self.worker = None
        self.draining = threading.Event()
        METRICS.gauge("queue_depth", self.queue.depth)
        METRICS.gauge("draining", lambda: int(self.draining.is_set()))

    def make_executor(self):
        if self.cfg["executor_url"]:
            return HttpExecutor(self.cfg["executor_url"], self.cfg["executor_token"],
                                os.environ.get("EXECUTOR_AUTH", "token"))
        return LocalExecutor(self.cfg)

    def start_worker(self):
        self.executor = self.executor or self.make_executor()
        self.worker = Worker(self.store, self.blobs, self.queue, self.executor, self.cfg)
        self.worker.start()

    def recover(self):
        """Non-durable queue (BACKEND=local): put queued/running jobs from the store back on the queue."""
        if self.queue.durable:
            return
        for job in self.store.list():
            if job["status"] in ("queued", "running"):
                if job["status"] == "running":
                    job = self.store.update(job["id"], {"status": "queued", "worker": None})
                self.queue.enqueue(job["id"], job.get("client", "default"), job.get("priority", 1))
                log("job_recovered", job=job["id"])
        sweep_work_dir(self.cfg["work_dir"])

    def janitor_once(self):
        cfg, now = self.cfg, time.time()
        if not self.store.acquire_leader("janitor", cfg["node"], 3 * cfg["janitor_interval"]):
            return
        for job in self.store.list():
            ended = job.get("finished_at") or job["created"]
            if job["status"] in TERMINAL and ended < now - cfg["ttl"]:
                self.blobs.delete_prefix(f"jobs/{job['id']}/")
                self.store.delete(job["id"])
                METRICS.inc("jobs_expired")
            elif job["status"] == "queued" and job["created"] < now - cfg["max_queue_age"]:
                try:
                    self.store.update(job["id"], {"status": "failed", "finished_at": now,
                                                  "error": "waited too long in the queue"}, expect={"status": "queued"})
                except Conflict:
                    pass

    def janitor(self):
        while not self.draining.wait(self.cfg["janitor_interval"]):
            try:
                self.janitor_once()
            except Exception as e:
                log("janitor_error", error=repr(e))

    def drain(self):
        self.draining.set()
        clean = self.worker.drain(self.cfg["shutdown_grace"]) if self.worker else True
        log("drained", clean=clean)
        return clean


def sweep_work_dir(work_dir):
    """At startup nothing of ours runs yet: leftovers from a crash (job copies, sandbox temp dirs) go."""
    for name in os.listdir(work_dir):
        if name.startswith(("job-", "sbx-", "exec-", "upload-")):
            shutil.rmtree(os.path.join(work_dir, name), ignore_errors=True)


# ------------------------------------------------------------------ request parsing
def parse_upload(ctype, body):
    """-> (instruction, [(filename, bytes), ...], model, format). Several `file` parts (or `files` entries) are allowed."""
    if ctype.lower().startswith("multipart/form-data"):
        return _parse_multipart(ctype, body)
    data = json.loads(body)
    fmt = data.get("format")
    files = []
    if data.get("xlsx_base64"):
        files.append((data.get("filename"), base64.b64decode(data["xlsx_base64"], validate=True)))
        fmt = fmt or "xlsx"
    else:
        single = data.get("file_base64") or data.get("docx_base64")
        if single:
            files.append((data.get("filename"), base64.b64decode(single, validate=True)))
    for item in data.get("files") or []:
        files.append((item.get("filename"), base64.b64decode(item["base64"], validate=True)))
    return str(data.get("instruction", "")), files, data.get("model"), fmt


def _parse_multipart(ctype, body):
    msg = email.parser.BytesParser(policy=email.policy.HTTP).parsebytes(
        b"Content-Type: " + ctype.encode() + b"\r\n\r\n" + body)
    fields, files = {}, []
    for p in msg.iter_parts():
        name = p.get_param("name", header="content-disposition")
        if name in ("file", "files"):
            files.append((p.get_filename(), p.get_payload(decode=True)))
        else:
            fields[name] = p.get_payload(decode=True)
    instr = (fields.get("instruction") or b"").decode("utf-8", "replace")
    model = (fields.get("model") or b"").decode("ascii", "replace") or None
    fmt = (fields.get("format") or b"").decode("ascii", "replace").strip() or None
    return instr, files, model, fmt


def safe_name(filename, ext, taken):
    """Sanitised, unique, extension-correct file name for a stored upload (never a path)."""
    base = os.path.basename(str(filename or "").replace("\\", "/"))
    stem = re.sub(r"[^\w .()-]", "_", os.path.splitext(base)[0]).strip(" .")[:60] or "file"
    name, n = stem + ext, 2
    while name.lower() in taken:
        name, n = f"{stem}_{n}{ext}", n + 1
    taken.add(name.lower())
    return name


class BadRequest(Exception):
    def __init__(self, code, msg):
        super().__init__(msg)
        self.code = code


def validate_request(cfg, instruction, uploads, model, fmt):
    if not instruction.strip() or len(instruction) > 20000:
        raise BadRequest(400, "instruction required (max 20000 chars)")
    if model is not None and not re.fullmatch(r"[\w.:/-]{1,100}", str(model)):
        raise BadRequest(400, "bad model name")
    if fmt is not None:
        fmt = str(fmt).lstrip(".").lower()
        if fmt not in FORMATS:
            raise BadRequest(400, f"unsupported format {fmt!r} (use {', '.join(sorted(FORMATS))})")
    uploads = [(fn, data) for fn, data in uploads if data]
    if len(uploads) > cfg["max_files"]:
        raise BadRequest(400, f"too many files (max {cfg['max_files']})")
    if any(len(data) > cfg["max_upload"] for _, data in uploads):
        raise BadRequest(413, "document too large")
    if sum(len(data) for _, data in uploads) > cfg["max_total"]:
        raise BadRequest(413, "uploads too large in total")
    if fmt is None and uploads and uploads[0][0]:
        ext = os.path.splitext(uploads[0][0])[1].lstrip(".").lower()
        fmt = ext if ext in FORMATS else None
    return uploads, fmt


def stage_uploads(app, jid, uploads, fmt):
    """Validate every upload in a private temp dir, then store it as blobs. -> (fmt, files)."""
    stage = tempfile.mkdtemp(prefix="upload-", dir=app.cfg["work_dir"])
    try:
        stored_files = []
        for i, (filename, data) in enumerate(uploads):
            tmp_in = os.path.join(stage, f"upload{i}.tmp")
            with open(tmp_in, "wb") as f:
                f.write(data)
            fmt = fmt or sandbox_run.detect_ooxml_format(tmp_in) or "docx"
            ext = FORMATS[fmt]["ext"]
            taken = {f["stored"].lower() for f in stored_files} | {"input" + ext}
            shown = safe_name(filename, ext, {f["name"].lower() for f in stored_files})
            stored = "input" + ext if i == 0 else safe_name(filename, ext, taken)
            probs = sandbox_run.validate_ooxml(tmp_in, expected_ext=ext)
            if probs:
                label = f" {shown!r}" if len(uploads) > 1 else ""
                raise BadRequest(400, f"invalid {fmt}{label}: {probs}")
            stored_files.append({"name": shown, "stored": stored, "path": tmp_in})
        for f in stored_files:
            app.blobs.put_file(f"jobs/{jid}/in/{f['stored']}", f.pop("path"))
        return fmt or "docx", stored_files
    finally:
        shutil.rmtree(stage, ignore_errors=True)


def new_job(jid, client, fmt, instruction, model, files, priority):
    return {"id": jid, "client": client, "format": fmt, "instruction": instruction, "model": model,
            "has_input": bool(files), "files": files, "priority": priority, "created": time.time(),
            "status": "queued", "steps": [], "usage": {}, "attempt": 0, "requeues": 0, "version": 0, "error": None,
            "summary": None, "worker": None, "lease_until": 0, "started_at": None, "finished_at": None,
            "deadline_at": None, "cancel_requested": False}


PUBLIC_FIELDS = ("id", "format", "status", "model", "usage", "error", "summary", "steps", "has_input",
                 "attempt", "created", "started_at", "finished_at", "deadline_at")


def public_view(job, queue_depth=None):
    out = {k: job.get(k) for k in PUBLIC_FIELDS}
    out |= {"input_files": [f["name"] for f in job.get("files", [])], "age_s": int(time.time() - job["created"])}
    if job["status"] == "queued" and queue_depth is not None:
        out["queue_depth"] = queue_depth
    return out


# ------------------------------------------------------------------ HTTP API
class Handler(BaseHTTPRequestHandler):
    server_version = "docx-agent/0.3"
    app = None  # set by serve()

    def log_message(self, fmt, *args):  # no headers/bodies in logs
        sys.stderr.write("%s %s\n" % (self.command, self.path.split("?")[0]))

    def reply(self, code, obj=None, raw=None, ctype="application/json", headers=None):
        data = raw if raw is not None else json.dumps(obj, indent=1).encode()
        self.send_response(code)
        self.send_header("content-type", ctype)
        self.send_header("content-length", str(len(data)))
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)

    def client(self):
        """Client ID of the caller, or None after replying 401."""
        cfg = self.app.cfg
        if not cfg["tokens"] and cfg["allow_no_auth"]:
            return "default"
        got = self.headers.get("authorization", "").encode()
        found = None
        for tok, client in cfg["tokens"].items():  # check all: no early exit on the match
            if hmac.compare_digest(got, f"Bearer {tok}".encode()):
                found = client
        if found is None:
            self.reply(401, {"error": "unauthorized"})
        return found

    def _job_for(self, jid, client):
        job = self.app.store.get(jid)
        return job if job and job.get("client", "default") == client else None

    # ---------------------------------------------------------------- POST /jobs
    def do_POST(self):
        if self.path != "/jobs":
            return self.reply(404, {"error": "not found"})
        client = self.client()
        if client is None:
            return None
        try:
            self.reply(202, self._create(client))
        except BadRequest as e:
            headers = {"retry-after": "10"} if e.code in (429, 503) else None
            self.reply(e.code, {"error": str(e)}, headers=headers)

    def _admit(self, client):
        app, cfg = self.app, self.app.cfg
        if app.draining.is_set():
            raise BadRequest(503, "server is shutting down")
        if app.queue.depth() >= cfg["max_queue_depth"]:
            METRICS.inc("admission_rejected", reason="queue_full")
            raise BadRequest(429, "queue is full, retry later")
        if app.store.count_active(client) >= cfg["max_active_per_client"]:
            METRICS.inc("admission_rejected", reason="client_active")
            raise BadRequest(429, f"too many active jobs for this client (max {cfg['max_active_per_client']})")

    def _read_body(self):
        try:
            n = int(self.headers.get("content-length") or 0)
        except ValueError:
            raise BadRequest(400, "invalid content-length") from None
        if n <= 0 or n > self.app.cfg["max_total"] * 4 // 3 + 65536:
            raise BadRequest(413, "missing or too large body")
        try:
            return parse_upload(self.headers.get("content-type", ""), self.rfile.read(n))
        except Exception as e:
            raise BadRequest(400, f"bad request: {type(e).__name__}") from None

    def _create(self, client):
        app = self.app
        self._admit(client)
        instruction, uploads, model, fmt = self._read_body()
        uploads, fmt = validate_request(app.cfg, instruction, uploads, model, fmt)
        jid = uuid.uuid4().hex
        fmt, files = stage_uploads(app, jid, uploads, fmt) if uploads else (fmt or "docx", [])
        total = sum(len(d) for _, d in uploads)
        priority = 0 if len(files) <= 1 and total < app.cfg["small_job_bytes"] else 1
        app.store.create(new_job(jid, client, fmt, instruction, model, files, priority))
        app.queue.enqueue(jid, client, priority)
        METRICS.inc("jobs_created", priority=priority)
        log("job_created", job=jid, client=client, format=fmt, files=len(files), priority=priority)
        return {"id": jid, "status": "queued", "format": fmt}

    # ---------------------------------------------------------------- GET
    def do_GET(self):
        path = self.path.split("?")[0]
        public = {"/": self._ui, "/index.html": self._ui, "/healthz": self._health, "/readyz": self._ready,
                  "/metrics": self._metrics}
        if path in public:
            return public[path]()
        if path == "/jobs":
            return self._list()
        m = re.fullmatch(r"/jobs/([0-9a-f]{32})(/result)?", path)
        if not m:
            return self.reply(404, {"error": "not found"})
        client = self.client()
        if client is None:
            return None
        job = self._job_for(m.group(1), client)
        if not job:
            return self.reply(404, {"error": "no such job"})
        if m.group(2):
            return self._result(job)
        return self.reply(200, public_view(job, self.app.queue.depth() if job["status"] == "queued" else None))

    def _ui(self):
        ui_path = os.path.join(HERE, "ui", "index.html")
        if not os.path.isfile(ui_path):
            return self.reply(404, {"error": "ui not found"})
        with open(ui_path, "rb") as f:
            return self.reply(200, raw=f.read(), ctype="text/html; charset=utf-8")

    def _health(self):
        cfg = self.app.cfg
        return self.reply(200, {"ok": True, "provider": cfg["provider"], "max_steps": cfg["max_steps"],
                                "formats": sorted(FORMATS), "role": cfg["role"],
                                "auth_required": bool(cfg["tokens"] or not cfg["allow_no_auth"])})

    def _ready(self):
        app = self.app
        if app.draining.is_set():
            return self.reply(503, {"ready": False, "reason": "draining"})
        try:
            app.store.ping(); app.queue.ping()
        except Exception as e:
            return self.reply(503, {"ready": False, "reason": type(e).__name__})
        return self.reply(200, {"ready": True})

    def _metrics(self):
        return self.reply(200, raw=METRICS.render().encode(), ctype="text/plain; version=0.0.4")

    def _list(self):
        client = self.client()
        if client is None:
            return None
        q = dict(p.partition("=")[::2] for p in self.path.partition("?")[2].split("&") if p)
        status = q.get("status") or None
        jobs = sorted(self.app.store.list(status=status, client=client), key=lambda j: -j["created"])[:100]
        return self.reply(200, {"jobs": [{k: j.get(k) for k in ("id", "status", "format", "error", "attempt",
                                                                 "created", "finished_at")} for j in jobs]})

    def _result(self, job):
        if job["status"] != "done":
            return self.reply(409, {"error": f"job is {job['status']}"})
        spec = FORMATS[job["format"]]
        key = f"jobs/{job['id']}/result{spec['ext']}"
        if self.app.cfg["result_redirect"]:
            url = self.app.blobs.url(key, 300)
            if url:
                return self.reply(302, {"location": url}, headers={"location": url})
        raw = self.app.blobs.get_bytes(key)
        if raw is None:
            return self.reply(410, {"error": "result expired"})
        return self.reply(200, raw=raw, ctype=spec["mime"],
                          headers={"content-disposition": f'attachment; filename="output{spec["ext"]}"'})

    # ---------------------------------------------------------------- DELETE /jobs/{id}
    def do_DELETE(self):
        m = re.fullmatch(r"/jobs/([0-9a-f]{32})", self.path.split("?")[0])
        if not m:
            return self.reply(404, {"error": "not found"})
        client = self.client()
        if client is None:
            return None
        job = self._job_for(m.group(1), client)
        if not job:
            return self.reply(404, {"error": "no such job"})
        return self.reply(202, {"id": job["id"], "status": self._cancel(job)})

    def _cancel(self, job):
        store = self.app.store
        try:
            if job["status"] == "queued":
                store.update(job["id"], {"status": "cancelled", "finished_at": time.time(),
                                         "error": "cancelled by client"}, expect={"status": "queued"})
                return "cancelled"
            if job["status"] == "running":
                store.update(job["id"], {"cancel_requested": True}, expect={"status": "running"})
                return "cancelling"
        except Conflict:
            pass
        return store.get(job["id"])["status"]


class WorkerHandler(Handler):
    """ROLE=worker: only health, readiness and metrics."""
    def do_GET(self):
        path = self.path.split("?")[0]
        routes = {"/healthz": self._health, "/readyz": self._ready, "/metrics": self._metrics}
        return routes[path]() if path in routes else self.reply(404, {"error": "not found"})

    def do_POST(self):
        return self.reply(404, {"error": "not found"})

    do_DELETE = do_POST


# ------------------------------------------------------------------ main
def serve(handler, host, port):
    httpd = ThreadingHTTPServer((host, port), handler)
    httpd.daemon_threads = True
    return httpd


def install_sigterm(app, httpd):
    def stop():
        app.drain()
        httpd.shutdown()

    def on_signal(signum, frame):
        log("signal", signum=signum)
        threading.Thread(target=stop, daemon=True).start()
    signal.signal(signal.SIGTERM, on_signal)
    signal.signal(signal.SIGINT, on_signal)


def main():
    load_env_file()
    cfg = load_config()
    role = cfg["role"]
    port = int(os.environ.get("PORT", "8000"))
    no_auth = not cfg["tokens"] and cfg["allow_no_auth"]
    host = os.environ.get("HOST") or ("127.0.0.1" if no_auth else "0.0.0.0")
    if role == "executor":
        if not cfg["executor_token"]:
            sys.exit("ROLE=executor needs EXECUTOR_TOKEN")
        handler = make_handler(LocalExecutor(cfg), cfg["executor_token"], _int("EXECUTOR_MAX_BODY_MB", 512) << 20)
        print(f"docx executor on {host}:{port}, slots={cfg['sandbox_slots']}", flush=True)
        return serve(handler, host, port).serve_forever()
    if role not in ("all", "api", "worker"):
        sys.exit(f"unknown ROLE {role!r} (all, api, worker, executor)")
    if role != "worker" and not cfg["tokens"] and not cfg["allow_no_auth"]:
        sys.exit("API_TOKEN (or API_TOKENS / API_TOKENS_FILE) must be set (or ALLOW_NO_AUTH=1 for localhost-only dev)")
    app = App(cfg)
    if role == "all":
        app.recover()
    if role in ("all", "worker"):
        app.start_worker()
    if role in ("all", "api"):
        threading.Thread(target=app.janitor, daemon=True).start()
    handler = type("BoundHandler", (WorkerHandler if role == "worker" else Handler,), {"app": app})
    httpd = serve(handler, host, port)
    install_sigterm(app, httpd)
    print(f"docx agent role={role} on {host}:{port}, backend={os.environ.get('BACKEND', 'local')}, "
          f"provider={cfg['provider']}, auth={'none (localhost only)' if no_auth else 'token'}, "
          f"llm_concurrency={cfg['llm_concurrency']}, sandbox_slots={cfg['sandbox_slots']}", flush=True)
    httpd.serve_forever()
    log("stopped")


if __name__ == "__main__":
    main()

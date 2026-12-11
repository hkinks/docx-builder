"""worker.py: leases jobs from the queue and runs the LLM agent loop (docs/scaling-plan.md sections 3 and 5).

Every worker thread runs one job at a time (LLM_CONCURRENCY threads per process). Sandbox runs go through
the executor, which owns the scarce sandbox slots, so a job waiting for the model holds no slot.
After every LLM turn and every step the job is checkpointed (transcript + out/ snapshot), so a job whose
worker dies or drains is resumed by another worker without paying for completed turns again.
"""
import concurrent.futures, json, os, shutil, socket, tempfile, threading, time, traceback, urllib.error, uuid

import llm as llm_mod
import sandbox_run
from formats import FORMATS
from jobs import TERMINAL, Conflict, LeaseLost
from obs import METRICS, log


class Stop(Exception):
    """The job must stop at this point: drain, cancel, lost (lease) or deadline."""
    def __init__(self, kind, msg=""):
        super().__init__(msg or kind)
        self.kind = kind


def is_transient(e):
    """Infrastructure errors worth a retry (with a new attempt) rather than failing the job."""
    if isinstance(e, (urllib.error.URLError, TimeoutError, ConnectionError, LeaseLost)):
        return True
    msg = str(e)
    return any(f"LLM HTTP {c}" in msg for c in ("429", "500", "502", "503", "504", "529"))


def system_prompt(cfg, fmt):
    with open(os.path.join(cfg["here"], "prompts", FORMATS[fmt]["prompt"])) as f:
        s = f.read()
    for k in ("docx_version", "openpyxl_version", "max_steps", "timeout", "mem_mb"):
        s = s.replace("{" + k + "}", str(cfg[k]))
    return s


def check_result(out_dir, fmt):
    path = os.path.join(out_dir, "output" + FORMATS[fmt]["ext"])
    if not os.path.isfile(path) or os.path.islink(path):
        return "missing"
    probs = [p for o in sandbox_run.check_outputs(out_dir, 200 << 20) if not o["ok"] for p in o["problems"]]
    return "; ".join(probs)


def view_of(job):
    return {"format": job["format"], "has_input": job["has_input"], "files": job.get("files", []), "job_id": job["id"]}


class JobControl:
    """Heartbeat for one running job: extends the queue lease and the tenant slot, notices cancel/loss."""
    def __init__(self, worker, lease, job, wid):
        self.w, self.lease, self.job, self.wid = worker, lease, job, wid
        self.stop_evt, self.lost, self.cancel = threading.Event(), False, False
        self.thread = threading.Thread(target=self._beat, daemon=True)

    def start(self):
        self.thread.start()

    def stop(self):
        self.stop_evt.set()
        self.thread.join(5)

    def _beat(self):
        lease_s = self.w.cfg["lease_s"]
        while not self.stop_evt.wait(max(1.0, lease_s / 3)):
            try:
                until = time.time() + lease_s
                self.w.queue.extend(self.lease, lease_s)
                self.w.store.claim_slot(self.lease.tenant, self.job["id"], until, 10 ** 6)
                job = self.w.store.update(self.job["id"], {"lease_until": until},
                                          expect={"worker": self.wid, "status": "running"})
                self.cancel = bool(job.get("cancel_requested"))
            except (LeaseLost, Conflict, KeyError) as e:
                log("lease_lost", job=self.job["id"], worker=self.wid, reason=str(e))
                self.lost = True
                return
            except Exception as e:  # backend hiccup: retry on the next beat, the lease has slack
                log("heartbeat_error", job=self.job["id"], error=repr(e))

    def remaining(self):
        return self.job["deadline_at"] - time.time()

    def check(self):
        if self.lost:
            raise Stop("lost")
        if self.cancel:
            raise Stop("cancel")
        if self.w.draining.is_set():
            raise Stop("drain")
        if self.remaining() <= 0:
            raise Stop("deadline", f"job deadline of {self.w.cfg['deadline_s']} s exceeded")


class AgentRun:
    def __init__(self, worker, job, ctl):
        self.w, self.job, self.ctl, self.cfg = worker, job, ctl, worker.cfg
        self.spec = FORMATS[job["format"]]
        self.prefix = f"jobs/{job['id']}/"
        self.steps = list(job.get("steps") or [])

    # ---------------------------------------------------------------- files and checkpoints
    def run(self):
        work = tempfile.mkdtemp(prefix=f"job-{self.job['id'][:8]}-", dir=self.cfg["work_dir"])
        try:
            os.chmod(work, 0o755 if os.geteuid() == 0 else 0o700)
            self.in_dir, self.out_dir = os.path.join(work, "in"), os.path.join(work, "out")
            os.makedirs(self.in_dir); os.makedirs(self.out_dir)
            self.w.blobs.get_dir(self.prefix + "in/", self.in_dir)
            return self._loop()
        finally:
            shutil.rmtree(work, ignore_errors=True)

    def _load_checkpoint(self):
        raw = self.w.blobs.get_bytes(self.prefix + "checkpoint.json")
        return json.loads(raw) if raw else None

    def _checkpoint(self, llm, step, pending=None, snapshot=False):
        if snapshot:
            self.w.blobs.put_dir(self.prefix + "out/", self.out_dir)
        cp = {"step": step, "user": self.user, "llm": llm.state(), "pending": pending}
        self.w.blobs.put_bytes(self.prefix + "checkpoint.json", json.dumps(cp).encode())
        try:
            self.w.store.update(self.job["id"], {"steps": self.steps, "usage": dict(llm.usage),
                                                 "model": getattr(llm, "model", None)},
                                expect={"worker": self.ctl.wid, "status": "running"})
        except Conflict:
            raise Stop("lost") from None

    # ---------------------------------------------------------------- prompt
    def _outline(self, stored, budget):
        helper = self.spec["helper"]
        code = (f"import json, os, {helper} as _h\n"
                f"print(json.dumps(_h.outline(os.path.join(INPUT_DIR, {stored!r}), max_bytes={budget}), "
                "ensure_ascii=True))")
        scratch = tempfile.mkdtemp(prefix="outline-", dir=os.path.dirname(self.out_dir))
        try:  # outlines run in parallel and never need out/: each gets its own scratch out dir
            r = self.w.executor.run(view_of(self.job), self.in_dir, scratch, code,
                                    timeout=self.ctl.remaining(), cap=budget + (64 << 10))
        finally:
            shutil.rmtree(scratch, ignore_errors=True)
        if r["exit_code"] != 0:
            return "(could not parse input file: " + r["stderr"][-300:] + ")"
        if r["truncated"]:
            return "(outline too large to show)"
        return r["stdout"].strip()

    def describe_input(self):
        """Text for the <document> block: one outline, or a JSON list of outlines for several files."""
        job = self.job
        if not job["has_input"]:
            return f"(no input {job['format']} file: create a new one)"
        files = job.get("files", [])
        budget = self.cfg["outline_budget"] // max(1, len(files))
        with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, len(files))) as pool:
            outlines = list(pool.map(lambda f: self._outline(f["stored"], budget), files))
        if len(files) <= 1:
            out = outlines[0]
        else:
            items = []
            for i, (f, o) in enumerate(zip(files, outlines)):
                try:
                    o = json.loads(o)
                except ValueError:
                    pass
                items.append({"name": f["name"], "path_expr": "INPUT_FILE" if i == 0 else f"INPUT_FILES[{f['name']!r}]",
                              "primary": i == 0, "outline": o})
            out = json.dumps({"input_files": items}, ensure_ascii=True)
        return out.replace("<", "\\u003c")  # a JSON escape: the text cannot close the <document> tag

    # ---------------------------------------------------------------- loop
    def _start(self, cp):
        """-> (llm, last completed step, pending turn or None)."""
        provider, instr = self.cfg["provider"], self.job["instruction"]
        system = system_prompt(self.cfg, self.job["format"])
        if cp and cp.get("llm") is not None:
            self.user = cp["user"]
            self.w.blobs.get_dir(self.prefix + "out/", self.out_dir)
            llm = llm_mod.make_llm(provider, system, self.user, instr, self.job.get("model"))
            llm.load_state(cp["llm"])
            METRICS.inc("jobs_resumed")
            log("job_resumed", job=self.job["id"], step=cp["step"], pending=bool(cp.get("pending")))
            return llm, cp["step"], cp.get("pending")
        if cp:  # provider cannot resume (its conversation lives elsewhere): start over
            self.w.blobs.delete_prefix(self.prefix + "out/")
            self.steps = [{"step": 0, "model_text": "", "runs": [],
                           "note": "restarted from step 1: this provider cannot resume a conversation"}]
        self.user = (f"Instruction:\n{instr}\n\n<document>\n{self.describe_input()}\n</document>")
        llm = llm_mod.make_llm(provider, system, self.user, instr, self.job.get("model"))
        return llm, 0, None

    def _loop(self):
        llm, done_step, pending = self._start(self._load_checkpoint())
        try:
            for step in range(done_step + 1, self.cfg["max_steps"] + 1):
                outcome = self._step(llm, step, pending)
                pending = None
                if outcome:
                    return outcome
            return "failed", {"error": f"no valid output after {self.cfg['max_steps']} steps"}
        finally:
            llm.close()

    def _ask(self, llm, step):
        self.ctl.check()
        t0 = time.monotonic()
        text, calls = llm.next(timeout=self.ctl.remaining())
        METRICS.observe("llm_turn", time.monotonic() - t0)
        pending = {"text": text, "calls": calls, "entry": {"step": step, "model_text": text[:500], "runs": []}}
        self._checkpoint(llm, step - 1, pending=pending)  # the turn is paid for: never ask it again
        return pending

    def _step(self, llm, step, pending):
        pending = pending or self._ask(llm, step)
        text, calls, entry = pending["text"], pending["calls"], pending["entry"]
        out_name = "output" + self.spec["ext"]
        if not calls:
            probs = check_result(self.out_dir, self.job["format"])
            if not probs:
                self.steps.append(entry)
                self.w.blobs.put_file(self.prefix + "result" + self.spec["ext"], os.path.join(self.out_dir, out_name))
                return "done", {"summary": text[:1000], "steps": self.steps, "usage": dict(llm.usage)}
            llm.results([], note=f"{out_name} is not ready: {probs}. Fix it with run_python.")
            entry["note"] = probs
        else:
            llm.results(self._run_calls(calls, entry))
        self.steps.append(entry)
        self._checkpoint(llm, step, snapshot=bool(calls))
        return None

    def _run_calls(self, calls, entry):
        results = []
        for call_id, code in calls[:3]:
            self.ctl.check()
            r = self.w.executor.run(view_of(self.job), self.in_dir, self.out_dir, code, timeout=self.ctl.remaining())
            entry["runs"].append({"code": code[:4000], "exit_code": r["exit_code"], "timed_out": r["timed_out"],
                                  "stdout": r["stdout"][-1000:], "stderr": r["stderr"][-1500:], "outputs": r["outputs"]})
            results.append((call_id, json.dumps({
                "exit_code": r["exit_code"], "timed_out": r["timed_out"],
                "stdout": r["stdout"][-3000:], "stderr": r["stderr"][-3000:],
                "validation": r["outputs"] or "no files in output dir"})))
        return results + [(i, "skipped: max 3 calls per turn") for i, _ in calls[3:]]


class Worker:
    def __init__(self, store, blobs, queue, executor, cfg):
        self.store, self.blobs, self.queue, self.executor, self.cfg = store, blobs, queue, executor, cfg
        self.id = f"{socket.gethostname()}-{os.getpid()}-{uuid.uuid4().hex[:6]}"
        self.draining, self.threads, self.busy = threading.Event(), [], 0
        self.busy_lock = threading.Lock()
        METRICS.gauge("worker_busy_threads", lambda: self.busy)

    def start(self):
        for i in range(self.cfg["llm_concurrency"]):
            t = threading.Thread(target=self.loop, args=(f"{self.id}-{i}",), daemon=True, name=f"worker-{i}")
            t.start()
            self.threads.append(t)

    def drain(self, grace_s):
        """Stop leasing; running jobs checkpoint at their next step boundary and go back to the queue."""
        self.draining.set()
        end = time.monotonic() + grace_s
        for t in self.threads:
            t.join(max(0, end - time.monotonic()))
        return all(not t.is_alive() for t in self.threads)

    def loop(self, wid):
        while not self.draining.is_set():
            try:
                lease = self.queue.lease(wid, self.cfg["lease_s"], wait_s=1.0)
            except Exception as e:
                log("queue_error", worker=wid, error=repr(e))
                time.sleep(1)
                continue
            if lease:
                with self.busy_lock:
                    self.busy += 1
                try:
                    self.handle(lease, wid)
                finally:
                    with self.busy_lock:
                        self.busy -= 1

    # ---------------------------------------------------------------- admission
    def _skip(self, job, lease, wid):
        """Handle leases that must not run now. Returns True when the lease was settled here."""
        now = time.time()
        if job is None or job["status"] in TERMINAL:
            self.queue.ack(lease)
        elif job["status"] == "running" and job.get("worker") != wid and job.get("lease_until", 0) > now:
            self.queue.nack(lease, delay_s=job["lease_until"] - now + 1)  # duplicate; its owner is alive
        elif job.get("cancel_requested"):
            self._finish(job, lease, "cancelled", {"error": "cancelled by client"}, expect_worker=False)
        elif job.get("attempt", 0) - job.get("requeues", 0) >= self.cfg["max_attempts"]:
            self._finish(job, lease, "dead", {"error": job.get("error") or "too many attempts"}, expect_worker=False)
        elif job["status"] == "queued" and now - job["created"] > self.cfg["max_queue_age"]:
            self._finish(job, lease, "failed", {"error": "waited too long in the queue"}, expect_worker=False)
        elif not self.store.claim_slot(lease.tenant, job["id"], now + self.cfg["lease_s"], self.cfg["tenant_cap"]):
            METRICS.inc("tenant_cap_deferrals")
            self.queue.nack(lease, delay_s=2)
        else:
            return False
        return True

    def admit(self, lease, wid):
        job = self.store.get(lease.job_id)
        if self._skip(job, lease, wid):
            return None
        now = time.time()
        patch = {"status": "running", "worker": wid, "attempt": job.get("attempt", 0) + 1,
                 "lease_until": now + self.cfg["lease_s"]}
        if not job.get("started_at"):
            patch |= {"started_at": now, "deadline_at": now + self.cfg["deadline_s"]}
            METRICS.observe("queue_wait", now - job["created"])
        try:
            return self.store.update(job["id"], patch, expect={"version": job["version"]})
        except Conflict:
            self.store.release_slot(lease.tenant, job["id"])
            self.queue.nack(lease, delay_s=1)
            return None

    # ---------------------------------------------------------------- run and settle
    def handle(self, lease, wid):
        try:
            job = self.admit(lease, wid)
        except Exception as e:
            log("admit_error", job=lease.job_id, error=repr(e))
            self._quiet(self.queue.nack, lease, delay_s=5)
            return
        if not job:
            return
        log("job_start", job=job["id"], worker=wid, attempt=job["attempt"], tenant=lease.tenant)
        ctl = JobControl(self, lease, job, wid)
        ctl.start()
        try:
            status, patch = AgentRun(self, job, ctl).run()
        except Stop as s:
            status, patch = self._stopped(s)
        except Exception as e:
            status, patch = self._errored(e, ctl)
        finally:
            ctl.stop()
            self._quiet(self.store.release_slot, lease.tenant, job["id"])
        if ctl.lost and status != "lost":
            status = "lost"
        self._settle(job, lease, wid, status, patch)

    def _errored(self, e, ctl):
        if ctl.remaining() <= 0:  # a timeout caused by the job deadline is final, not transient
            return "failed", {"error": f"job deadline of {self.cfg['deadline_s']} s exceeded ({type(e).__name__})"}
        traceback.print_exc()
        msg = f"{type(e).__name__}: {e}"[:1000]
        return ("retry" if is_transient(e) else "failed"), {"error": msg}

    @staticmethod
    def _stopped(s):
        return {"drain": ("requeue", {}), "lost": ("lost", {}),
                "cancel": ("cancelled", {"error": "cancelled by client"}),
                "deadline": ("failed", {"error": str(s)})}[s.kind]

    def _settle(self, job, lease, wid, status, patch):
        METRICS.inc("jobs_settled", status=status)
        log("job_settle", job=job["id"], worker=wid, status=status, error=patch.get("error"))
        if status == "lost":  # another worker owns it now: leave the message alone
            return
        if status in ("requeue", "retry"):
            fails = max(0, job["attempt"] - job.get("requeues", 0) - 1)
            delay = 0 if status == "requeue" else min(300, self.cfg["retry_base_s"] * 2 ** fails)
            extra = {"requeues": job.get("requeues", 0) + 1} if status == "requeue" else {}
            try:
                self.store.update(job["id"], {"status": "queued", "worker": None, **extra, **patch},
                                  expect={"worker": wid, "status": "running"})
                self.queue.nack(lease, delay_s=delay)
            except Conflict:
                pass
            return
        self._finish(job, lease, status, patch)

    def _finish(self, job, lease, status, patch, expect_worker=True):
        expect = {"status": "running", "worker": job.get("worker")} if expect_worker else {"version": job["version"]}
        try:
            self.store.update(job["id"], {"status": status, "finished_at": time.time(), "worker": None,
                                          "cancel_requested": False, **patch}, expect=expect)
        except Conflict:
            return  # someone else settled it
        if status == "dead":
            self.queue.dead_letter(lease, patch.get("error", ""))
        else:
            self.queue.ack(lease)
        self.blobs.delete_prefix(f"jobs/{job['id']}/checkpoint.json")

    @staticmethod
    def _quiet(fn, *args, **kw):
        try:
            fn(*args, **kw)
        except Exception as e:
            log("cleanup_error", op=getattr(fn, "__name__", "?"), error=repr(e))

# Plan: durable jobs, horizontal scaling, external queues, executor fairness

Follow-up to the 2026-12-11 code review. Expands phases 7 ("separate executor pod") and 10 ("persistent
job store") of [plan.md](plan.md). Requirements IDs refer to [spec.md](spec.md).

**Status (2026-12-11): implemented.** All phases A to H are done; section 9 lists what was verified and
where the implementation deviates from this plan.

## 1. Where we are

`agent_server.py` is one process that does everything: HTTP API, job state (`JOBS` dict), queue (one
thread per job blocked on `SLOTS`), agent loop, sandbox spawning, file storage (`DATA_DIR/job-*`) and
cleanup (`janitor`). That is simple and fine for one box, but:

### 1.1 Restarts

| Gap | Effect |
|---|---|
| `JOBS` lives in memory only | Restart or crash: every job id returns 404; clients cannot tell "lost" from "never existed" |
| Jobs run in daemon threads | Running jobs die mid-step with no record; LLM spend is lost; nothing resumes them |
| Job dirs in `DATA_DIR` (default `/tmp`) are only deleted by the janitor via `JOBS` | After a restart the old dirs are orphaned forever (uploads may contain sensitive documents) |
| No SIGTERM handling | A rolling deploy kills in-flight jobs; `ThreadingHTTPServer` drops in-flight requests |
| No checkpoint of the LLM transcript | Even with a durable queue, a retried job starts from step 1 (double cost, possibly different result) |

### 1.2 Horizontal scaling

| Gap | Effect |
|---|---|
| State and files are per process | With 2+ replicas behind a load balancer, `GET /jobs/{id}` and `/result` hit the wrong replica → 404 |
| `MAX_CONCURRENT_JOBS` is per process | No global limit on LLM spend or sandbox load across replicas |
| API and execution in the same process | Cannot scale HTTP (cheap) and executors (CPU/RAM heavy) independently; API pods carry LLM keys |
| Janitor per process | Each replica cleans only what it knows |

### 1.3 Executor starvation

| Gap | Where | Effect |
|---|---|---|
| A slot is held for the whole job, including LLM calls | `run_job`: `with SLOTS:` wraps `llm.next()` (HTTP timeout 300 s, CLI 600 s) | With 2 slots, two slow LLM turns block all sandbox work; the CPU sits idle while the queue grows |
| No job deadline | `max_steps × (LLM + 3 × sandbox)` ≈ 64 min worst case | One job can hold a slot for an hour |
| `BoundedSemaphore` gives no FIFO guarantee | Waiters are not ordered and newcomers can barge in | A queued job can in theory wait forever; no visible queue position |
| Unbounded queue, one thread per queued job | `do_POST` starts a thread before any slot is free | Memory/thread growth; no backpressure (no 429) |
| Shared `RLIMIT_NPROC` budget | All sandboxes run as one uid; NPROC counts **every task of that uid, including the server's own threads** | Many queued-job threads (or one sandbox fork-bombing up to the limit) make thread/process creation fail in other jobs' sandboxes |
| No per-client fairness | Single token, FIFO-ish | One client submitting 100 jobs delays everyone else |
| Outlines run inside the slot, one after another | `describe_input` loops over up to 6 files | Multi-file jobs take longer and hold the slot during cheap preprocessing |
| Shared disk with only per-file `RLIMIT_FSIZE` | Sandbox may create many files | One job can fill `DATA_DIR` and break every other job |

### 1.4 Open review findings (to be fixed first)

1. `describe_input` `<` escape is a no-op (`"<" == "<"`): use `"\\u003c"`, add a regression test.
2. Outline silently truncated by the 64 KiB stdout cap: raise the cap for outline runs and make the
   outline respect a byte budget; report `truncated` explicitly.
3. Same uid for server and sandbox (signals on ABI < 6, `/proc/<server>/environ` without Landlock): solved
   structurally in phase 5; short-term: seccomp-deny `kill`/`tkill`/`tgkill`/`pidfd_send_signal` when
   Landlock ABI < 6, refuse `--allow-no-landlock` when the sandbox uid equals the server uid.
4. Janitor uses `created`: add `finished_at`, expire from that.
5. `AgyCLI` passes the prompt in argv (128 KiB `MAX_ARG_STRLEN`): use stdin or a temp file.
6. `/result` reads the file under the global `LOCK`: read outside the lock.
7. Sandbox temp dir: create under `DATA_DIR`, remove in `try/finally`.

## 2. Target architecture

```
            ┌──────────────┐  enqueue   ┌───────────────┐  lease   ┌──────────────────────┐
 client ──▶ │ API (N pods) │ ─────────▶ │ queue backend │ ───────▶ │ agent worker (M pods)│
            │ no LLM keys  │            │ memory/redis/ │          │ LLM loop, checkpoints│
            └──────┬───────┘            │ azure         │          └──────────┬───────────┘
                   │ read/write state   └───────────────┘     run_python(code)│ (RPC or local)
                   ▼                                                          ▼
            ┌──────────────┐  blobs: in/, out/, transcript      ┌──────────────────────────┐
            │ job store    │ ◀────────────────────────────────▶ │ sandbox executor (K pods)│
            │ + blob store │                                    │ no secrets, no egress     │
            └──────────────┘                                    └──────────────────────────┘
```

Single-box mode stays the default: `ROLE=all` with in-memory queue, local-file job store and local blob
dir behaves like today (plus restart recovery from the local store).

### 2.1 Interfaces (new module `jobs/`, stdlib only in the core)

```python
class JobStore:      # job metadata + step log; must support compare-and-set on status
    create(job) / get(id) / update(id, patch, expect_status=None) / list_expired(now) / delete(id)
class BlobStore:     # inputs, outputs, checkpoints; addressed by "jobs/<id>/in/<name>"
    put(key, path_or_bytes) / get_to_file(key, path) / delete_prefix(prefix) / list(prefix)
class Queue:         # at-least-once delivery with leases
    enqueue(job_id, priority, client) -> None
    lease(worker_id, timeout_s) -> Lease | None    # Lease(job_id, receipt, attempt)
    extend(lease, timeout_s) / ack(lease) / nack(lease, delay_s) / dead_letter(lease, reason)
    depth() -> int
```

Backends (selected by one `BACKEND` env var; extra packages imported only when selected, installed through
a Docker build arg such as `--build-arg EXTRAS="redis azure"`):

| Concern | `local` (default) | `redis` | `azure` |
|---|---|---|---|
| Queue | in-process priority deque + condition | Redis Streams + consumer group (`XREADGROUP`, `XAUTOCLAIM` for expired leases, `XACK`) | Azure Storage Queue (visibility timeout = lease, `update_message` = extend, `dequeue_count` → poison queue) **or** Service Bus (peek-lock, `renew_lock`, native DLQ, sessions for per-client ordering) |
| Job store | JSON file per job in `DATA_DIR/state/jobs/<id>.json` (atomic `os.replace`) | Redis string `job:<id>` (JSON); CAS via `WATCH`/`MULTI`; Lua for slot claims and lease extension | Blob `state/jobs/<id>.json` with ETag `If-Match` = CAS (Table Storage caps string properties at 64 KiB, too small for step logs) |
| Blob store | `DATA_DIR/blobs/...` (or a shared RWX volume) | shared volume or S3-compatible store | Azure Blob Storage (lifecycle rule deletes after TTL) |
| Auth to backend | n/a | `REDIS_URL` with TLS + password from env file | Managed identity (`DefaultAzureCredential`); no connection strings in env |

Recommendation: implement `local` and `redis` first (Redis Streams covers leases, reclaim, and depth for
autoscaling in one dependency), then `azure` with **Storage Queue + Blob + Table**. That is the cheapest
combination, and KEDA can scale on it. Use Service Bus only if per-client ordering or dead-letter tooling
is needed.

### 2.2 Job state machine

```
queued ──lease──▶ running ──▶ done
   ▲                 │  ├──▶ failed      (model gave up / max steps / deadline / validation)
   └── lease lost ───┘  └──▶ dead        (max attempts exceeded, infrastructure error)
           (retry, attempt+1)            cancelled (DELETE /jobs/{id}, new)
```

* Each status change is a compare-and-set in the job store, so two workers cannot both finish a job.
* `attempt`, `worker_id`, `lease_until`, `started_at`, `finished_at`, `deadline_at`, `queue_position`
  (best effort) are added to the status payload.

## 3. Restarts and durability

1. **Checkpoint after every step.** After each `llm.next()` and each sandbox run, persist the provider
   transcript (`llm.msgs` / `turns` / `conv_id`) and step log to the job store/blob store. Add
   `state()`/`from_state()` to each provider class. On retry the worker restores the transcript and the
   last `out/` snapshot and continues from the next step, so no completed LLM turn is paid for twice.
   (AgyCLI keeps state server-side via `conv_id`; on restore it may need to start a new conversation.)
2. **Leases and heartbeats.** Worker extends its lease every `LEASE_S/3` (default lease 120 s) from a
   heartbeat thread. If a worker dies, the lease expires and the job is redelivered (`XAUTOCLAIM`,
   visibility timeout). `MAX_ATTEMPTS` (default 3), then `dead` + dead-letter queue.
3. **Idempotent steps.** Sandbox runs are idempotent with respect to `out/` because each retry restores
   the checkpointed `out/` first. LLM calls are the only non-idempotent part, so checkpoint right after them.
4. **Graceful shutdown.** On SIGTERM: API stops accepting (`503` + readiness probe fails), worker
   finishes the current sandbox run, checkpoints, then `nack(delay=0)` so another worker resumes. Hard
   stop after `SHUTDOWN_GRACE_S` (match the k8s `terminationGracePeriodSeconds`).
5. **Startup recovery (local mode).** Load `DATA_DIR/jobs/*.json`; `running` jobs whose worker is gone go
   back to `queued` with `attempt+1`. Sweep `DATA_DIR/job-*` and `sbx-*` dirs not referenced by any job.
6. **Janitor becomes a leader task.** One replica (Redis `SET NX PX` lock / Azure blob lease) expires
   jobs by `finished_at + JOB_TTL`, deletes blobs, and marks jobs `failed` if they stay `queued` longer than
   `MAX_QUEUE_AGE`. Azure Blob lifecycle rules and Redis `EXPIRE` remain as a fallback.
7. **API behaviour.** `GET /jobs/{id}` reads from the store, so any replica can answer. `/result` streams
   from the blob store (or returns a short-lived SAS/presigned URL when `RESULT_REDIRECT=1`).

## 4. Horizontal scaling

* **Roles:** `ROLE=api|worker|executor|all`. API pods hold the API token but no LLM keys. Worker pods
  hold LLM keys and no inbound port. Executor pods hold nothing.
* **Autoscaling:** KEDA `ScaledObject` on queue depth: `redis-streams` scaler (pending entries) or
  `azure-queue` scaler. On Azure Container Apps the same scale rules are built in; alternatively run
  workers as **Container Apps Jobs** (event-driven, one execution per message), which gives one job per
  container and a clean restart for free.
* **Global concurrency/budget:** `MAX_CONCURRENT_JOBS` becomes per worker; the global limit is
  `replicas × per-worker`. A global token budget per client per hour is optional (Redis `INCRBY` with TTL /
  Table counter).
* **Health:** `/healthz` (liveness) vs `/readyz` (backend reachable, not draining); worker exposes
  `/metrics`: queue depth, lease age, step latency, LLM latency, sandbox latency, attempts, dead count.

## 5. Executor starvation and fairness

1. **Separate LLM waits from sandbox slots.** Two pools per worker:
   `LLM_CONCURRENCY` (I/O bound, e.g. 16) for agent loops, and `SANDBOX_SLOTS` (CPU bound, about the
   number of cores) acquired **only around `sandbox_run.run()`**. While a job waits for the model it holds
   no sandbox slot. Outline extraction uses the sandbox slot per file, and multi-file outlines run in
   parallel up to the free slots.
2. **Fair, ordered queueing.** Replace the semaphore with an explicit queue: priority (small jobs first:
   no upload / small upload), then FIFO, then round-robin across clients (deficit round-robin keyed by
   token id; requires per-client tokens, which the spec lists as residual risk "single shared token").
   Redis: one stream per priority class plus a per-client in-flight counter; Azure: one queue per
   priority class, or Service Bus sessions keyed by client.
3. **Per-client caps.** `MAX_INFLIGHT_PER_CLIENT` (e.g. 2): a worker that leases a job over the cap
   nacks it with a short delay instead of running it.
4. **Admission control.** `POST /jobs` returns `429` + `Retry-After` when queue depth >
   `MAX_QUEUE_DEPTH` or the client has more than `MAX_ACTIVE_PER_CLIENT`. No thread is created per queued
   job (workers pull).
5. **Deadlines.** `JOB_DEADLINE_S` (default 900) for the whole job, checked before each LLM call and
   sandbox run; the remaining time also caps the LLM HTTP timeout. Exceeded → `failed: deadline`.
6. **Isolated resource budgets per sandbox run.**
   * Distinct uid per sandbox slot (`SANDBOX_UID_BASE + slot`) when the worker can `setuid`, so
     `RLIMIT_NPROC` is per slot and not shared with the server's threads. Without that privilege:
     one executor process per container (Container Apps Job / k8s Job), so the uid is not shared.
   * cgroup v2 limits per run (memory.max, pids.max, cpu.max) when a delegated cgroup is available;
     otherwise rely on the per-pod limits of the executor pod.
   * Per-job disk: tmpfs or `emptyDir` with `sizeLimit` for `out/` and the sandbox tmp dir, so a disk-fill
     run fails only its own job.

## 6. Security split (resolves review finding 3)

Move sandbox execution into an **executor** role reached over a small RPC (`POST /run` with code + job
blob keys, or a second queue). The executor pod has no secrets, an egress-deny NetworkPolicy, read-only
root filesystem, and `emptyDir` scratch. The worker (which holds LLM keys) never shares a uid, PID
namespace or filesystem with model-written code. Landlock + seccomp remain inside the executor as the
inner layer.
Azure option: **Azure Container Apps dynamic sessions** (custom container session pool, Hyper-V isolated)
as the executor backend (`EXECUTOR_BACKEND=local|http|aca-sessions`). That adds VM-level isolation, which
plan.md listed as a non-goal, without running our own VM infrastructure.

## 7. Phases

| Phase | Content | Exit criteria | Status |
|---|---|---|---|
| A | Fix review findings 1, 2, 4 to 7; short-term mitigation for 3 | Regression tests for escape and outline truncation; `test_sandbox.py` signal test on ABI < 6 | done: `test_describe_input_cannot_close_document_tag`, `test_outline_byte_budget`, `signals_denied` case (filter forced on) |
| B | Extract `JobStore`/`BlobStore`/`Queue` interfaces with `local` backends; `ROLE=all` unchanged behaviour; `finished_at`, `attempt`, `deadline_at` fields | All mock scenarios pass; no API change | done: 32/32 mock scenarios (18 without canned mock skipped, as before) |
| C | Starvation fixes in local mode: split LLM/sandbox pools, deadline, admission control (429), ordered queue, per-client tokens + caps (`API_TOKENS` file: token → client) | Load test: 50 queued jobs with slow fake LLM → sandbox slots never idle while runnable work exists; p95 queue wait bounded; one client cannot exceed its cap | done: `test_llm_waits_do_not_hold_sandbox_slots` (16 jobs, 2 slots: ~3 s instead of ~9.6 s), `test_client_cap_and_round_robin`, `test_admission_*`, `test_deadline`, `test_fair_slots_fifo_and_timeout` |
| D | Durability: checkpoints, leases/heartbeat, startup recovery, graceful shutdown, orphan sweep | Chaos test: `kill -9` the server mid-step → job resumes from the checkpoint after restart and finishes; SIGTERM drains without losing jobs | done: `test_kill9_then_restart_resumes`, `test_sigterm_drains_then_resumes` (no LLM turn paid twice), `test_drain_checkpoints_and_resume_skips_paid_turns` |
| E | Redis backend (Streams, hash store, leader lock); docker-compose with 2 API + 2 worker replicas + Redis | Same scenario suite green against the compose stack via a load balancer; kill a worker → job reclaimed | done: 32/32 through nginx on `deploy/docker-compose.redis.yml`; `docker kill` of the owning worker and of `api1` → job reclaimed after the lease, resumed at step 1, done |
| F | Azure backend (Storage Queue + Blob, managed identity); Container Apps manifests / Bicep with KEDA rules; optional Container Apps Jobs worker mode | Scenario suite green on a dev Azure environment; scale 0 → N → 0 on queue depth | done against **Azurite** (contract tests + multi-replica reclaim); `deploy/azure/main.bicep` compiles with `bicep build` without warnings. Not run on a live Azure subscription (none available here) |
| G | Executor split (`ROLE=executor`, `EXECUTOR_URL`), NetworkPolicy, optional ACA dynamic sessions backend | `test_sandbox.py` adapted to run against the executor; worker has no sandbox code path when `EXECUTOR_URL` is set | done: 13/13 sandbox cases through an executor container (3 cases need `sandbox_run`-only options); `EXECUTOR_AUTH=aca-sessions` request format unit-tested, not against a live session pool |
| H | Observability: `/metrics`, structured logs with job id, dead-letter inspection endpoint | Dashboards for queue depth, wait time, attempts, dead letters | done: `/metrics`, JSON logs, `GET /jobs?status=dead`, `deploy/grafana/docx-dashboard.json` |

Order rationale: A is cheap and fixes real bugs. B makes C to G additive without breaking the single-box
mode. C (starvation) and D (durability) matter even on one box, so they come before external backends.

## 8. Decisions taken

The recommendations were taken (no answer to the open questions was given before implementation):

1. **Dependencies:** the core stays stdlib-only; `redis` and `azure-*` are optional extras
   (`pip install .[redis]`, `.[azure]`, Docker `--build-arg EXTRAS=...`), imported only when selected.
2. **Azure queue flavour:** Storage Queue (Service Bus not implemented).
3. **Client auth:** per-client tokens (`API_TOKENS`, `API_TOKENS_FILE`); `API_TOKEN` maps to client `default`.
4. **Executor isolation:** Landlock/seccomp in a separate executor pod by default; ACA dynamic sessions as
   an option (`EXECUTOR_AUTH=aca-sessions`).
5. **`agy-cli`:** not resumable; a retried job restarts from step 1 (noted in its step log).

## 9. Verification and deviations

Verified on the development host (kernel 6.18, Landlock ABI 7, Docker 29.8):

- `pytest`: 40 tests (backend contract tests on local, real `redis-server` and Azurite; scheduling;
  process-level chaos; executor protocol; cgroup limits inside a delegated `systemd-run` scope).
- `test_sandbox.py`: 16/16 in default Docker, with restricted flags, as root (with and without tini);
  13/13 through a remote executor container. See [test-results.txt](test-results.txt).
- Mock scenario suite: 32 passed / 18 skipped (no canned mock) for `ROLE=all` in Docker and through the
  Redis compose stack behind nginx.
- `ruff check .` clean; `flake8` McCabe complexity ≤ 10 everywhere (including the old `do_POST`,
  `validate_ooxml` and `import_blocks`).

Deviations from the plan above:

- One `BACKEND` switch instead of separate `QUEUE_BACKEND`/`JOB_STORE`/`BLOB_STORE`; Redis uses a shared
  volume (`BLOB_DIR`) for files.
- Azure job state lives in Blob Storage (ETag CAS), not Table Storage (64 KiB property limit).
- Per-client fairness: the in-memory queue does true round-robin across clients; Redis and Azure queues
  are FIFO per priority class, and fairness comes from the per-client in-flight cap (capped clients'
  messages are deferred for 2 s). Azure slot claims are list-then-create, so a cap can be exceeded briefly.
- Review finding 5 (`agy-cli` argv limit): agy reads no prompt from stdin in print mode, so prompts above
  128 KiB now fail with a clear error instead of `E2BIG`; the outline byte budget keeps normal jobs far
  below the limit.
- Queue position is not reported; `GET /jobs/{id}` shows `queue_depth` for queued jobs instead.

Found and fixed while verifying:

- Parallel outline runs of multi-file jobs shared `out/` through the remote executor and raced (compose
  run, 8 merge scenarios failed) → each outline run gets a private scratch dir; regression test added.
- nginx resolved replica names once; after a container was recreated, its old IP belonged to a worker
  → `resolver` + upstream `resolve` in `deploy/nginx.conf`.
- `RLIMIT_NPROC` counts every task of the uid: on a busy host the sandbox could not fork at all →
  the limit is now relative to the uid's current task count (absolute caps via `SANDBOX_CGROUP`).
- Orphaned processes of killed runs became zombies under a PID-1 server and exhausted the sandbox uid's
  process budget → `sandbox_run` reaps its process group after the kill; the image runs `tini` as PID 1.

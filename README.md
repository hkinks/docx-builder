# docx-builder

Create or edit Word documents (`.docx`) and Excel workbooks (`.xlsx`) using natural-language instructions. An LLM writes `python-docx` or `openpyxl` code to fulfill your request, and the server runs that code inside a locked-down Linux child process with **no network access, no secrets, and strict filesystem/resource limits**—inside an ordinary unprivileged container (no VM, no root, no extra capabilities).

- **Architecture & flow diagrams:** [docs/architecture.png](docs/architecture.png) ([draw.io](docs/architecture.drawio)) · [docs/flow.png](docs/flow.png) ([draw.io](docs/flow.drawio))
- **Plan & specification:** [docs/plan.md](docs/plan.md) · [docs/spec.md](docs/spec.md)
- **Benchmark results:** [docs/results-claude-cli/report.md](docs/results-claude-cli/report.md) · [docs/test-results.txt](docs/test-results.txt)

---

## Architecture

![docx-builder architecture](docs/architecture.png)

`docx-builder` splits responsibilities between a parent process and a confined child process. By default both run inside a single unprivileged container (or host):

1. **Parent process (`agent_server.py`)** — stdlib-only HTTP server and job orchestrator. It handles Bearer auth (single token or per-client tokens), validates uploaded zip files, manages job state/TTL cleanup, serves the test Web UI (`ui/index.html`), and retains outbound network access to talk to the configured LLM backend (`anthropic`, `openai`, `agy-cli`, `claude-cli`, or `mock`).
2. **Confined child process (`sandbox_run.py`)** — spawned fresh for every `run_python(code)` call. Before executing a single line of model-generated code, it irreversibly locks itself down with a clean environment, `rlimits`, **Landlock LSM** (filesystem allow-list + TCP/signal scoping), and a hand-built **seccomp-bpf** filter (blocking all sockets including `AF_UNIX`, `io_uring`, namespaces, `ptrace`, and `mount`).

### Scaling Out: Roles and Backends

The same image runs in four roles (`ROLE`), and job state, files and the work queue come from a pluggable backend (`BACKEND`). Details and design rationale are in [docs/scaling-plan.md](docs/scaling-plan.md).

| `ROLE` | Does | Holds |
|---|---|---|
| `all` *(default)* | API + worker + local sandbox in one process | API token, LLM keys |
| `api` | HTTP API, admission control, janitor (leader-elected) | API tokens; no LLM keys |
| `worker` | Leases jobs, runs the LLM loop, checkpoints after every step | LLM keys; no inbound API |
| `executor` | Runs `run_python` code in the sandbox (`POST /run`) | Nothing: no secrets, no egress needed |

| `BACKEND` | Queue | Job state | Files |
|---|---|---|---|
| `local` *(default)* | In-memory, fair (priority + client round-robin) | JSON files in `DATA_DIR/state` (survive restarts) | `DATA_DIR/blobs` |
| `redis` | Redis Streams + consumer group, leases via pending entries, `XAUTOCLAIM` reclaim | Redis (compare-and-set via `WATCH`) | Shared volume (`BLOB_DIR`) |
| `azure` | Azure Storage Queues (visibility timeout = lease, poison queue) | Blob Storage with ETag compare-and-set | Blob Storage (optional SAS download redirect) |

Jobs survive restarts and crashed workers: every LLM turn and step is checkpointed (transcript + `out/` snapshot), leases are extended by a heartbeat, and a job whose worker dies is resumed by another worker from its last checkpoint. `SIGTERM` drains a worker gracefully. LLM waits do not hold sandbox slots (`LLM_CONCURRENCY` vs `SANDBOX_SLOTS`), clients are capped and served round-robin, and `POST /jobs` answers `429` + `Retry-After` when the queue is full. Deployment examples: [deploy/docker-compose.redis.yml](deploy/docker-compose.redis.yml) (nginx, 2 API, 2 workers, Redis, isolated executor), [deploy/k8s/docx-builder.yaml](deploy/k8s/docx-builder.yaml) (KEDA, executor `NetworkPolicy`), [deploy/azure/main.bicep](deploy/azure/main.bicep) (Container Apps, managed identity, queue-scaled workers), and a Grafana dashboard in [deploy/grafana/](deploy/grafana/).

### Trust Boundaries

- **Client → Server:** Authenticated via `API_TOKEN` or per-client `API_TOKENS` (constant-time comparison); a client only sees its own jobs; request and upload sizes and queue admission are bounded.
- **Uploaded document & LLM → Sandbox:** Uploaded document text is treated strictly as untrusted data (extracted inside the sandbox and JSON-escaped inside `<document>` tags). Model-generated code never runs in the parent process.
- **Sandbox → Container/Host:** Enforced by the Linux kernel (Landlock + seccomp-bpf + rlimits + process-group `SIGKILL`). Even if a prompt-injected document hijacks the model, the script has no network, no secrets, and cannot read `/app`, `/etc`, `/proc`, or `$HOME`.

---

## How `.docx` and `.xlsx` Files Are Created and Edited

Both `.docx` and `.xlsx` files are **ZIP archives** (Open Packaging Conventions / OOXML) containing XML parts—`[Content_Types].xml`, `word/document.xml` or `xl/workbook.xml`, styles, sheets, headers/footers, charts, comments, and relationships. Instead of asking an LLM to emit raw XML, `docx-builder` has the model write Python scripts using **`python-docx` 1.2.0** (for Word), **`openpyxl` 3.1.5** (for Excel), **`lxml`**, and preloaded helpers ([sandbox_lib/docxhelpers.py](sandbox_lib/docxhelpers.py) and [sandbox_lib/xlsxhelpers.py](sandbox_lib/xlsxhelpers.py)).

### End-to-End Lifecycle of a Document Job

![docx-builder end-to-end flow](docs/flow.png)

1. **Submit, Pre-Check & Durable Enqueue:**
   - `POST /jobs` maps the token to a client, applies admission control (`429` + `Retry-After` when the queue or the client is full, `503` while draining), and detects the format (`docx` or `xlsx` from the `format` field, filename extension, or ZIP members).
   - Every upload is checked with `sandbox_run.validate_ooxml()` in a private temp dir before it is stored as a blob (`jobs/<id>/in/`), the job document is created and the job is enqueued (small jobs first)—rejecting invalid zips, missing `[Content_Types].xml` or format markers (`word/document.xml` / `xl/workbook.xml`), path traversal entries, macro files (`vbaProject.bin`, `macroEnabled`), and zip bombs (streaming uncompressed size cap).
2. **Lease, Admit & Safe Outline Extraction:**
   - A worker thread (on any replica) leases the job, runs admission checks (cancelled, too many attempts, too old, client in-flight cap), claims it with a compare-and-set (`attempt+1`, deadline) and starts a heartbeat that keeps its lease alive. If a checkpoint exists, it resumes from there instead of starting over.
   - The worker spawns a short sandbox run per upload (in parallel, byte-budgeted) calling `docxhelpers.outline(INPUT_DOCX)` or `xlsxhelpers.outline(INPUT_XLSX)` so the parent server **never parses untrusted XML**.
   - Word outlines include paragraphs, styles, tables, sections, headers/footers, and comments; Excel outlines include sheet names, dimensions, preview rows/formulas, freeze panes, AutoFilters, merged cells, tables, and charts.
3. **LLM Script Generation:**
   - The model receives [prompts/system.md](prompts/system.md) (Word) or [prompts/xlsx.md](prompts/xlsx.md) (Excel) plus the user instruction and the JSON-escaped `<document>` outline.
   - **Word (`.docx`):** Uses `python-docx` + [sandbox_lib/docxhelpers.py](sandbox_lib/docxhelpers.py) (`replace_text_preserving_runs`, `replace_everywhere`, `insert_paragraph_after`, `delete_block`, `set_cell_shading`, `set_table_borders`, `add_page_number_field`, `add_toc`, `add_comment`, `tracked_insert`, `tracked_delete_run`; for combining documents `section_blocks`, `blocks_between`, `import_blocks`, `append_document`, which carry styles, numbering, images and hyperlinks across).
   - **Excel (`.xlsx`):** Uses `openpyxl` + [sandbox_lib/xlsxhelpers.py](sandbox_lib/xlsxhelpers.py) with live Excel formulas (`=SUM`, `=IF`, cross-sheet refs) and helpers (`style_header_row`, `set_range_borders`, `autofit_columns`, `format_range`, `replace_everywhere`, `append_summary_row`, `add_table`, `add_bar_chart`, `add_line_chart`, `add_highlight_rule`, `add_comment`, `set_print_setup`).
4. **Sandboxed Execution & Self-Correction:**
   - Each script runs inside `sandbox_run.py` with preset variables (`INPUT_DOCX`/`OUTPUT_DOCX` or `INPUT_XLSX`/`OUTPUT_XLSX`, plus `INPUT_FILE`, `OUTPUT_FILE`, `INPUT_DIR`).
   - Capped `stdout`, `stderr`, exit code, and output validation results are fed back to the LLM. If a script raises an error or fails validation, the model fixes the failing step and retries (up to `MAX_STEPS`, within `JOB_DEADLINE_S`).
   - A sandbox slot is held only while code runs (FIFO, `SANDBOX_SLOTS`), never while the model thinks. Every LLM turn and every step is checkpointed (transcript + `out/` snapshot), so a crashed or drained worker's job is resumed elsewhere without repeating paid turns.
5. **Post-Run Validation & Download:**
   - When the model finishes, the worker verifies `output.<ext>` exists, is a regular file, and passes `validate_ooxml()`, stores it as the result blob, and settles the job (`done`; or `failed`, `cancelled`, requeued on drain, retried on transient errors, `dead` after `MAX_ATTEMPTS`). The client downloads the verified `.docx` or `.xlsx` from `GET /jobs/{id}/result`; a leader-elected janitor deletes jobs `JOB_TTL` after they finish.

---

## Quick Start

### 1. Run with Docker (recommended)

Build the image:

```bash
docker build -t docx-builder .
```

**Option A — Try it offline with the built-in mock provider (no API key needed):**

```bash
docker run --rm -p 8000:8000 \
  -e API_TOKEN=secret \
  -e LLM_PROVIDER=mock \
  docx-builder
```

**Option B — Connect to an LLM provider (Anthropic, Gemini, OpenAI, Ollama, llama.cpp):**

Put your provider settings in an env file (`chmod 600`; values are never logged and are unreadable by the sandbox):

```bash
mkdir -p ~/.config/sandbox-run
cat > ~/.config/sandbox-run/env <<'EOF'
# Example 1: Anthropic
LLM_PROVIDER=anthropic
ANTHROPIC_API_KEY=sk-ant-...
LLM_MODEL=claude-sonnet-5-5

# Example 2: Google Gemini (via OpenAI-compatible endpoint)
# LLM_PROVIDER=openai
# LLM_BASE_URL=https://generativelanguage.googleapis.com/v1beta/openai
# LLM_MODEL=gemini-2.5-flash-lite
# LLM_API_KEY=your-gemini-key

# Example 3: Local llama.cpp / vLLM / Ollama
# LLM_PROVIDER=openai
# LLM_BASE_URL=http://host.docker.internal:8080/v1
# LLM_MODEL=local
EOF
chmod 600 ~/.config/sandbox-run/env
```

Start the server:

```bash
docker run -d --name docx-builder -p 8000:8000 \
  -e API_TOKEN=secret \
  -e ENV_FILE=/run/secrets/sandbox-run.env \
  -v ~/.config/sandbox-run/env:/run/secrets/sandbox-run.env:ro \
  docx-builder
```

> **Note:** The mounted env file must be readable by UID `10001` inside the container.

### 2. Open the Test Frontend

Visit **http://localhost:8000/** in your browser, enter your `API_TOKEN` in the top bar, and you can:
- Pick a preset or write any instruction
- Drag and drop an existing `.docx` to edit (or leave it empty to create a new document)
- Watch live LLM turns, generated Python code, stdout/stderr, and validation badges
- Download the resulting `output.docx`

---

## REST API

All `/jobs` endpoints require `Authorization: Bearer <API_TOKEN>`.

| Method & Path | Auth | Description |
|---|---|---|
| `GET /` | No | Zero-dependency test web UI ([ui/index.html](ui/index.html)) |
| `GET /healthz` | No | Liveness: `{"ok": true, "provider": "...", "max_steps": ..., "role": "..."}` |
| `GET /readyz` | No | Readiness: `503` while draining or when the backend is unreachable |
| `GET /metrics` | No | Prometheus text: queue depth, queue wait, LLM/sandbox latency, slot use, settled jobs by status, resumes, `429`s |
| `POST /jobs` | Yes | Create a job (`application/json` or `multipart/form-data`) → `202 {"id", "status": "queued"}`; `429` + `Retry-After` when the queue or the client's active jobs are at their limit; `503` while draining |
| `GET /jobs` | Yes | The caller's jobs (`?status=dead` etc.), newest first, max 100 |
| `GET /jobs/{id}` | Yes | Job status (`queued` / `running` / `done` / `failed` / `dead` / `cancelled`), attempt, timestamps, deadline, token usage, summary, and step/sandbox logs |
| `GET /jobs/{id}/result` | Yes | Download the generated file (`409` if not done yet; `302` to a short-lived URL with `RESULT_REDIRECT=1` on Azure) |
| `DELETE /jobs/{id}` | Yes | Cancel: a queued job is cancelled at once, a running job at its next step boundary |

### Example Requests

```bash
# Create a document from scratch (JSON)
curl -s -H 'Authorization: Bearer secret' \
  -H 'Content-Type: application/json' \
  -d '{"instruction": "One-page memo announcing VPN maintenance on Saturday", "model": "haiku"}' \
  http://localhost:8000/jobs

# Create an Excel workbook from scratch (JSON)
curl -s -H 'Authorization: Bearer secret' \
  -H 'Content-Type: application/json' \
  -d '{"format": "xlsx", "instruction": "Monthly budget with 5 categories, SUM formulas, currency formatting, and a bar chart"}' \
  http://localhost:8000/jobs

# Modify an uploaded document or workbook (multipart; format auto-detected from filename/zip)
curl -s -H 'Authorization: Bearer secret' \
  -F instruction='Add a Total column with formulas and sort descending' \
  -F file=@sales.xlsx \
  http://localhost:8000/jobs

# Check status and step logs
curl -s -H 'Authorization: Bearer secret' \
  http://localhost:8000/jobs/$ID

# Download the result (.docx or .xlsx)
curl -s -H 'Authorization: Bearer secret' \
  -o output.xlsx \
  http://localhost:8000/jobs/$ID/result
```

**Combining several documents:** repeat the `file` part (multipart) or send `"files": [{"filename": "b.docx", "base64": "..."}]` in JSON. The first file is the main one (`INPUT_DOCX`/`INPUT_FILE`, stored as `input.docx`); all files are listed in the sandbox variable `INPUT_FILES` (`{uploaded name: path}`, read-only, names sanitised) and in the `<document>` block with one outline each. All files must be the same format and are validated like a single upload. Limits: `MAX_FILES` (6), `MAX_UPLOAD_MB` per file, `MAX_TOTAL_UPLOAD_MB` (50) total. Single-file clients are unchanged.

You can also upload files via JSON using `{"instruction": "...", "file_base64": "...", "format": "xlsx"}` (or `docx_base64` / `xlsx_base64`).

---

## Configuration

Settings can be passed as environment variables or as `KEY=VALUE` lines in `$ENV_FILE`, `./.env`, or `~/.config/sandbox-run/env`.

### Core & Server

| Variable | Default | Description |
|---|---|---|
| `API_TOKEN` | *(required unless `ALLOW_NO_AUTH=1`)* | Bearer token for `/jobs` endpoints (client `default`) |
| `API_TOKENS`, `API_TOKENS_FILE` | *(empty)* | Per-client tokens: `tok1:alice,tok2:bob`, or a file with `token client` lines |
| `ALLOW_NO_AUTH` | `0` | Set to `1` (with no tokens) to disable auth for localhost-only dev (`127.0.0.1`) |
| `PORT` | `8000` | HTTP listen port |
| `DATA_DIR` | `<tmp>/docx-agent` | Local state (`state/`, `blobs/` with `BACKEND=local`) and scratch (`work/`) |
| `JOB_TTL` | `3600` | Seconds after a job *finishes* before it and its files are deleted |
| `MAX_UPLOAD_MB` | `20` | Maximum size of one uploaded file |
| `MAX_FILES` | `6` | Maximum number of uploaded files per job |
| `MAX_TOTAL_UPLOAD_MB` | `50` | Maximum total size of all uploaded files per job |
| `MAX_STEPS` | `8` | Maximum LLM turns per job |

### Scaling, Fairness & Durability

| Variable | Default | Description |
|---|---|---|
| `ROLE` | `all` | `all`, `api`, `worker`, or `executor` (see [Scaling Out](#scaling-out-roles-and-backends)) |
| `BACKEND` | `local` | `local`, `redis` (needs `pip install redis`, image `--build-arg EXTRAS=redis`), or `azure` (`EXTRAS=azure`) |
| `REDIS_URL`, `REDIS_PREFIX` | `redis://127.0.0.1:6379/0`, `docx` | Redis connection and key prefix |
| `BLOB_DIR` | `DATA_DIR/blobs` | File store for `local`/`redis`; must be a volume shared by all replicas with `redis` |
| `AZURE_STORAGE_ACCOUNT` / `AZURE_STORAGE_CONNECTION_STRING`, `AZURE_NAME` | — , `docx` | Managed identity (account name) or connection string (Azurite, dev); queue/container name prefix |
| `LLM_CONCURRENCY` | `8` (or `MAX_CONCURRENT_JOBS`) | Jobs one worker drives at once (mostly waiting on the model) |
| `SANDBOX_SLOTS` | CPU count | Concurrent sandbox runs per worker/executor (FIFO; held only while code runs) |
| `MAX_INFLIGHT_PER_CLIENT` | `2` | Running jobs per client across all workers (others wait, round-robin) |
| `MAX_ACTIVE_PER_CLIENT`, `MAX_QUEUE_DEPTH` | `50`, `200` | Admission limits: beyond them `POST /jobs` returns `429` |
| `SMALL_JOB_BYTES` | `1048576` | Jobs with at most one upload below this size get priority 0 (served first) |
| `JOB_DEADLINE_S` | `900` | Wall-clock budget per job from its first start (LLM and sandbox timeouts shrink to fit) |
| `LEASE_S` | `120` | Queue lease; a heartbeat extends it every `LEASE_S/3`, a dead worker's job is reclaimed after it expires |
| `MAX_ATTEMPTS`, `RETRY_BASE_S` | `3`, `5` | Transient failures (network, LLM 429/5xx) retry with exponential backoff, then the job is `dead` |
| `MAX_QUEUE_AGE` | `3600` | Jobs queued longer than this fail |
| `SHUTDOWN_GRACE_S` | `30` | On `SIGTERM`, running jobs checkpoint and go back to the queue within this time |
| `JANITOR_INTERVAL` | `60` | Cleanup period (one leader-elected replica does it) |
| `OUTLINE_BUDGET_BYTES` | `60000` | Byte budget for the `<document>` outline(s); outlines shrink to fit and report what they omitted |
| `RESULT_REDIRECT` | `0` | `1`: `/result` redirects to a short-lived download URL (Azure SAS) |
| `EXECUTOR_URL`, `EXECUTOR_TOKEN` | *(empty)* | Run sandboxes on a remote `ROLE=executor` service instead of locally |
| `EXECUTOR_AUTH` | `token` | `aca-sessions`: the executor is an Azure Container Apps dynamic sessions pool (Entra ID auth, one session per job) |

### LLM Providers

| Variable | Default | Description |
|---|---|---|
| `LLM_PROVIDER` | `anthropic` if `ANTHROPIC_API_KEY` set, else `openai` | `anthropic`, `openai` (any OpenAI-compatible API), `agy-cli` (local Antigravity CLI subscription), `claude-cli` (local Claude Code CLI), or `mock` |
| `LLM_MODEL` | `claude-sonnet-5-5` / `gemini-4-hydrogen-low` / `local` | Default model; can be overridden per job (`haiku`, `sonnet`, `opus`, `hydrogen`, `carbon`, `neon` aliases) |
| `ANTHROPIC_API_KEY`, `ANTHROPIC_BASE_URL` | `https://api.anthropic.com` | Anthropic Messages API credentials and endpoint |
| `LLM_EFFORT` | `medium` | Reasoning effort for Anthropic (`output_config.effort`) and `claude-cli` |
| `ANTHROPIC_FALLBACKS` | `1` | Enable Anthropic refusal fallback beta for supported models |
| `LLM_BASE_URL`, `LLM_API_KEY` | `http://127.0.0.1:8080/v1` | OpenAI-compatible endpoint and optional Bearer key (OpenAI, Gemini, llama.cpp, vLLM, Ollama) |
| `AGY_BIN`, `AGY_CLI_TIMEOUT` | `agy`, `600` | Binary path and timeout (seconds) for the local `agy-cli` provider |
| `CLAUDE_BIN`, `CLAUDE_CLI_TIMEOUT` | `claude`, `600` | Binary path and timeout (seconds) for the local `claude-cli` provider |

### Sandbox

| Variable | Default | Description |
|---|---|---|
| `SANDBOX_TIMEOUT` | `60` | Wall-clock and CPU limit (seconds) per script execution |
| `SANDBOX_MEM_MB` | `1024` | `RLIMIT_AS` memory cap (MiB) per process |
| `SANDBOX_EXTRA_RO` | *(empty)* | Extra `:`-separated read-only paths for the sandbox (e.g. `/nix/store` on NixOS) |
| `SANDBOX_UID_BASE` | `61000` | When running as root: sandbox slot *n* runs as uid `SANDBOX_UID_BASE + n` (no shared process budget or signals between runs) |
| `SANDBOX_CGROUP` | *(empty)* | Delegated cgroup-v2 directory: each run gets a child cgroup with `memory.max`, `pids.max`, `cpu.max` for its whole process tree |
| `HELPERS_DIR` | `./sandbox_lib` | Directory mounted read-only containing `docxhelpers.py` |

---

## How the Sandbox Works

[sandbox_run.py](sandbox_run.py) (~285 lines, stdlib + `ctypes` only, Linux `x86_64` / `aarch64`) confines each model-written script in an irreversible, inherited kernel sandbox—no root, no user namespaces, no `libseccomp`, and no VM required.

| Layer | Protection |
|---|---|
| **Clean environment** | Runs `python -I -B` in a new session with stdin `/dev/null` and only `PATH`, `HOME`, `TMPDIR`, `LANG`, `INPUT_DIR`, `OUTPUT_DIR`. No host env vars or secrets. |
| **Resource limits** | Caps virtual memory (`RLIMIT_AS`), CPU time, per-file size (`RLIMIT_FSIZE`), process count (`RLIMIT_NPROC`, counted on top of what the uid already runs, so busy hosts or other jobs cannot starve a run), open files (`RLIMIT_NOFILE`), and disables core dumps (`CORE=0`). A watchdog kills the run when its writable dirs exceed a byte or entry budget. Optional per-run cgroup v2 limits cap memory, tasks and CPU for the whole tree. |
| **Landlock LSM** *(kernel ≥ 5.13)* | Strict filesystem allow-list: **read+exec** for Python runtime, system libs, `sandbox_lib`, and the job's `in/` dir; **read+write** (no exec, no symlinks/FIFOs/devices) for `out/` and a private temp dir. Everything else (`/etc`, `/proc`, `/app`, `$HOME`, `/bin/sh`) is denied. ABI 4+ also denies TCP bind/connect; ABI 6+ scopes signals and abstract UNIX sockets (below ABI 6, seccomp denies `kill`/`tgkill`/`pidfd_*` instead, because the sandbox may share the server's uid). Refuses to run without Landlock unless `--allow-no-landlock` is passed, and then also refuses to run as the server's own uid unless `--allow-same-uid` is given. |
| **seccomp-bpf** | Hand-assembled BPF filter verifying architecture (`x86_64`/`aarch64`, kills `x32`). Denies `socket()` for **all** families including `AF_UNIX` (blocks mounted sockets like `docker.sock` or local proxies; `socketpair(AF_UNIX)` stays allowed for `multiprocessing`). Denies `io_uring_*`, `ptrace`, `process_vm_*`, `mount*`, `unshare`, `setns`, namespace flags in `clone`, `bpf`, `keyctl`, `userfaultfd`, `setsid`, `setpgid`, module/kexec syscalls, and returns `ENOSYS` for `clone3` so glibc falls back to `clone`. |
| **Timeout & cleanup** | Kills the entire process group with `SIGKILL` after timeout *or* normal completion (reaping any background child processes). Caps captured stdout/stderr. |
| **Output validation** | Rejects non-regular files (symlinks, FIFOs, devices), enforces total size limits, and checks every `.docx` for valid zip structure, `[Content_Types].xml`, path traversal, macro artifacts (`vbaProject.bin`, `macroEnabled`), and streaming uncompressed size (zip bombs). |

> Because unprivileged containers do not allow mount namespaces, paths cannot be remapped to fixed `/in` and `/out` locations; instead, `agent_server.py` injects `INPUT_DOCX`, `OUTPUT_DOCX`, and `INPUT_DIR` into each script.

### Standalone Sandbox Usage

You can use `sandbox_run.py` directly outside the agent server:

```bash
python3 sandbox_run.py job.py --input in/ --output out/ \
  [--timeout 30 --mem-mb 1024 --fsize-mb 50 --nproc 64 --disk-mb 200 --ro /extra/path --cgroup /sys/fs/cgroup/...]
```

Or from Python:

```python
import sandbox_run
result = sandbox_run.run(code, in_dir, out_dir, timeout=30)
```

### Operational Notes & Limitations

- **Keep secrets out of Python's prefix:** The sandbox can read the Python interpreter's prefix and `site-packages`. Keep the agent code and secrets outside them (e.g. in `/app` or a separate mounted path).
- **Root containers:** If the container runs as UID `0`, each sandbox slot drops to its own UID (`SANDBOX_UID_BASE + slot`, standalone: `65534`); ensure the input directory is readable by it.
- **Process & disk accounting:** `RLIMIT_AS` and `RLIMIT_CPU` apply per process (not per process tree) and `RLIMIT_FSIZE` is per file. For hard totals per run use `SANDBOX_CGROUP` (delegated cgroup v2), and give `DATA_DIR`/the executor's `/tmp` a size-capped tmpfs or `emptyDir`; or run the `executor` role in its own pod.
- **NixOS hosts (outside Docker):** Pass `--ro /nix/store` or set `SANDBOX_EXTRA_RO=/nix/store`.

---

## Testing & Benchmarks

### 1. Sandbox Security Tests

Verifies filesystem isolation, secret blocking, network denial, subprocess confinement, escape syscalls, signal filtering, fork bombs, memory/CPU/file-size/file-count limits, the relative process budget, and macro rejection (16/16 pass in default Docker; see [docs/test-results.txt](docs/test-results.txt)). The same cases also run through a remote executor container:

```bash
docker run --rm docx-builder python test_sandbox.py
# through a ROLE=executor container (read-only root, tmpfs scratch)
docker network create sbx && docker run -d --name ex --network sbx -e ROLE=executor -e EXECUTOR_TOKEN=tok \
  --read-only --tmpfs /tmp:size=1g docx-builder
docker run --rm --network sbx -e SANDBOX_EXECUTOR_URL=http://ex:8000 -e SANDBOX_EXECUTOR_TOKEN=tok docx-builder python test_sandbox.py
```

### 1b. Scaling, Durability & Backend Tests (pytest)

Contract tests run every backend (`local`, real `redis-server`, Azurite for Azure Storage); scheduling tests cover slot starvation, client fairness, admission, deadlines, retries/dead-lettering and drain/resume; chaos tests `kill -9` servers and workers and check that jobs resume from their checkpoint without paying for completed LLM turns again:

```bash
pip install pytest redis azure-storage-queue azure-storage-blob azure-identity python-docx openpyxl
nix-shell -p redis azurite   # or set REDIS_URL / AZURE_STORAGE_CONNECTION_STRING; otherwise those tests skip
pytest -q                    # on NixOS hosts: SANDBOX_EXTRA_RO=/nix/store pytest -q
# per-run cgroup limits need a delegated cgroup:
systemd-run --user --scope -p Delegate=yes env SANDBOX_CGROUP_DELEGATED=1 pytest -q tests/test_executor.py -k cgroup
```

Lint and complexity gates: `ruff check .` and `flake8 .` (McCabe complexity ≤ 10).

### 2. Helper & Check Self-Tests + Offline Scenario Suite

The test suite includes 42 scenarios (incl. 9 multi-document merge scenarios: `merge_*` and `adv_merge_*`, with several input files) (`tests/scenarios/*.json`) covering document creation, editing, and adversarial inputs (prompt injection, huge/garbage uploads), with automatic checks in [tests/checks.py](tests/checks.py) and generated fixtures in [tests/fixtures.py](tests/fixtures.py):

```bash
docker run -d --name sbx-agent -e LLM_PROVIDER=mock -e API_TOKEN=t docx-builder
docker exec sbx-agent python tests/test_checks.py
docker exec -e API_TOKEN=t sbx-agent python tests/run_scenarios.py --out /tmp/results
docker rm -f sbx-agent
```

### 3. Real-Model Scenario Runs

`tests/run_scenarios.py` supports model escalation (try a cheap model first, only escalate failures to a stronger model) and writes `report.md`, `report.json`, and generated `.docx` outputs:

```bash
# Via API key in Docker (Haiku first, Sonnet only on failure)
docker run -d --name sbx-agent -e API_TOKEN=t -e ENV_FILE=/run/secrets/sandbox-run.env \
  -v ~/.config/sandbox-run/env:/run/secrets/sandbox-run.env:ro docx-builder
docker exec -e API_TOKEN=t sbx-agent python tests/run_scenarios.py --models haiku,sonnet --out /tmp/results
docker cp sbx-agent:/tmp/results ./results
```

**Using a local Claude subscription (`claude-cli`, host only — never copy `~/.claude` into an image):**

```bash
nix-shell -p 'python3.withPackages(ps: [ps.python-docx])' --run \
  "SANDBOX_EXTRA_RO=/nix/store LLM_PROVIDER=claude-cli API_TOKEN=t PORT=8765 MAX_STEPS=6 python3 agent_server.py" &
nix-shell -p 'python3.withPackages(ps: [ps.python-docx])' --run \
  "API_TOKEN=t python3 tests/run_scenarios.py --url http://127.0.0.1:8765 --models haiku,sonnet --out results"
```

- **Real-model results ([docs/results-claude-cli/report.md](docs/results-claude-cli/report.md)):** Haiku 5.5 passed 29/31 on the first try and **33/33** after prompt/helper/check refinements (~2.0 LLM steps and ~10 s per job).
- **Mock results ([docs/results-mock/report.md](docs/results-mock/report.md)):** 16 passed, 17 skipped (scenarios without canned mock solutions).

---

## Project Layout

```text
sandbox_run.py          In-container Linux sandbox (Landlock + seccomp-bpf + rlimits + cgroups + zip validation)
agent_server.py         REST API, roles (all/api/worker/executor), admission control, janitor, graceful shutdown
worker.py               Job leasing, LLM agent loop, heartbeat, checkpoints/resume, retries, deadlines
executor.py             Sandbox executors: local FIFO slots, remote HTTP executor (+ ACA dynamic sessions), executor API
llm.py                  LLM provider adapters (Anthropic, OpenAI-compatible, claude-cli, agy-cli) with checkpoint state
jobs/                   Backends: local (files + memory queue), redis (Streams), azure (Storage Queue + Blob)
obs.py, formats.py      Prometheus metrics + JSON logs; supported formats
deploy/                 docker-compose (Redis, nginx, executor), Kubernetes + KEDA, Azure Bicep, Grafana dashboard
sandbox_lib/
  docxhelpers.py        Preloaded python-docx / OOXML helpers (run-safe replace, TOC, comments, revisions, etc.)
  xlsxhelpers.py        Preloaded openpyxl helpers (styled headers, formulas, tables, charts, conditional formatting)
prompts/
  system.md             System prompt and python-docx 1.2.0 cheat sheet
  xlsx.md               System prompt and openpyxl 3.1.5 cheat sheet
ui/
  index.html            Single-file test frontend served at GET /
tests/
  checks.py             Automatic .docx assertions
  fixtures.py           Programmatic .docx fixture generator (no binaries in git)
  run_scenarios.py      End-to-end scenario runner with model escalation
  fake_llm_api.py       Offline fake Anthropic/OpenAI endpoint for adapter testing
  test_backends.py      Queue/store/blob contract tests for local, Redis and Azure (Azurite)
  test_scaling.py       Scheduling, fairness, admission, deadlines, retries, drain/resume, prompt escaping
  test_chaos.py         Process-level crash/drain/multi-replica reclaim and split-executor tests
  test_executor.py      Remote executor protocol (token and ACA sessions) and cgroup limits
  scenarios/            42 JSON scenario definitions (+8 xlsx) with canned mock scripts
test_sandbox.py         16-case sandbox escape & resource-limit test suite (also via a remote executor)
docs/
  architecture.png      Rendered architecture & trust-boundary diagram
  architecture.drawio   Editable diagrams.net source for the architecture diagram
  flow.png              Rendered end-to-end request, sandbox & agentic flow diagram
  flow.drawio           Editable diagrams.net source for the flow diagram
  plan.md, spec.md      Design plan, requirements, API contract, and threat model
  scaling-plan.md       Durable jobs, horizontal scaling, external queues, executor fairness (implemented)
```

## License

[MIT](LICENSE) — free for personal and commercial use.

# docx-builder

Create or edit Word documents (`.docx`) using natural-language instructions. An LLM writes `python-docx` code to fulfill your request, and the server runs that code inside a locked-down Linux child process with **no network access, no secrets, and strict filesystem/resource limits**—inside an ordinary unprivileged container (no VM, no root, no extra capabilities).

- **Architecture & flow diagrams:** [docs/architecture.png](docs/architecture.png) ([draw.io](docs/architecture.drawio)) · [docs/flow.png](docs/flow.png) ([draw.io](docs/flow.drawio))
- **Plan & specification:** [docs/plan.md](docs/plan.md) · [docs/spec.md](docs/spec.md)
- **Benchmark results:** [docs/results-claude-cli/report.md](docs/results-claude-cli/report.md) · [docs/test-results.txt](docs/test-results.txt)

---

## Architecture

![docx-builder architecture](docs/architecture.png)

`docx-builder` splits responsibilities across two processes inside a single unprivileged container (or host):

1. **Parent process (`agent_server.py`)** — stdlib-only HTTP server and job orchestrator. It handles Bearer auth, validates uploaded zip files, manages job state/TTL cleanup, serves the test Web UI (`ui/index.html`), and retains outbound network access to talk to the configured LLM backend (`anthropic`, `openai`, `agy-cli`, `claude-cli`, or `mock`).
2. **Confined child process (`sandbox_run.py`)** — spawned fresh for every `run_python(code)` call. Before executing a single line of model-generated code, it irreversibly locks itself down with a clean environment, `rlimits`, **Landlock LSM** (filesystem allow-list + TCP/signal scoping), and a hand-built **seccomp-bpf** filter (blocking all sockets including `AF_UNIX`, `io_uring`, namespaces, `ptrace`, and `mount`).

### Trust Boundaries

- **Client → Server:** Authenticated via `API_TOKEN` (constant-time HMAC comparison); request and upload sizes are bounded.
- **Uploaded document & LLM → Sandbox:** Uploaded document text is treated strictly as untrusted data (extracted inside the sandbox and JSON-escaped inside `<document>` tags). Model-generated code never runs in the parent process.
- **Sandbox → Container/Host:** Enforced by the Linux kernel (Landlock + seccomp-bpf + rlimits + process-group `SIGKILL`). Even if a prompt-injected document hijacks the model, the script has no network, no secrets, and cannot read `/app`, `/etc`, `/proc`, or `$HOME`.

---

## How `.docx` Files Are Created and Edited

A `.docx` file is a **ZIP archive** (Open Packaging Conventions) containing XML documents—chiefly `[Content_Types].xml`, `word/document.xml` (body paragraphs and tables), styles, numbering definitions, headers/footers, comments, and relationships. Instead of asking an LLM to emit raw XML or fragile Markdown conversions, `docx-builder` has the model write real Python scripts using **`python-docx` 1.2.0**, **`lxml`**, and preloaded helpers in [sandbox_lib/docxhelpers.py](sandbox_lib/docxhelpers.py).

### End-to-End Lifecycle of a Document Job

![docx-builder end-to-end flow](docs/flow.png)

1. **Upload & Pre-Check (if editing an existing file):**
   - `POST /jobs` saves the uploaded file to `<job>/in/input.docx` and runs `sandbox_run.validate_docx()` before queueing—rejecting invalid zips, missing `[Content_Types].xml`, path traversal entries, macro files (`vbaProject.bin`, `macroEnabled`), and zip bombs (streaming uncompressed size cap).
2. **Safe Outline Extraction:**
   - The server spawns a short sandbox run calling `docxhelpers.outline(INPUT_DOCX)` so the parent server **never parses untrusted XML**.
   - The outline returns compact JSON listing every body block (index `i`, style name, truncated text, table dimensions/first row), sections, page orientation/width, headers/footers, comment count, and styles used.
3. **LLM Script Generation:**
   - The model receives [prompts/system.md](prompts/system.md) (environment limits, `python-docx` 1.2.0 cheat sheet, helper reference, and a one-script workflow) plus the user instruction and the JSON-escaped `<document>` outline.
   - **Creating from scratch:** The script calls `docx.Document()`, structures content with built-in Word styles (`Title`, `Heading 1..9`, `List Bullet`, `List Number`, `Table Grid`), configures margins/landscape sections/headers/footers, and calls `doc.save(OUTPUT_DOCX)`.
   - **Editing an existing document:** The script opens `docx.Document(INPUT_DOCX)` and applies surgical changes using [sandbox_lib/docxhelpers.py](sandbox_lib/docxhelpers.py):
     - `replace_text_preserving_runs()` / `replace_everywhere()` — replaces text across split XML runs (`<w:r>`) in body, tables (including merged & nested cells), headers, and footers without wiping bold/italic/font formatting.
     - `insert_paragraph_after()`, `delete_block()`, `find_paragraphs()`, `iter_blocks()` — structural edits in document order.
     - `set_cell_shading()`, `set_table_borders()` — cell background fills and borderless layout tables (e.g. two-column CVs).
     - `add_page_number_field()`, `add_toc()` — native Word `PAGE`/`NUMPAGES` and `TOC` fields.
     - `add_comment()`, `tracked_insert()`, `tracked_delete_run()` — native Word comments and revision marks (`w:ins` / `w:del`).
4. **Sandboxed Execution & Self-Correction:**
   - Each script runs inside `sandbox_run.py` with preset variables `INPUT_DOCX`, `OUTPUT_DOCX`, and `INPUT_DIR`.
   - Capped `stdout`, `stderr`, exit code, and output validation results are fed back to the LLM. If a script raises an error or fails validation, the model fixes the failing step and retries (up to `MAX_STEPS`).
5. **Post-Run Validation & Download:**
   - When the model finishes, `agent_server.py` verifies `output.docx` exists, is a regular file, and passes `validate_docx()`. The job moves to `done`, and the client downloads the verified `.docx` from `GET /jobs/{id}/result`.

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
| `GET /healthz` | No | Returns `{"ok": true, "provider": "...", "max_steps": ...}` |
| `POST /jobs` | Yes | Create a job (`application/json` or `multipart/form-data`) → `202 {"id", "status": "queued"}` |
| `GET /jobs/{id}` | Yes | Job status (`queued` / `running` / `done` / `failed`), token usage, summary, and step/sandbox logs |
| `GET /jobs/{id}/result` | Yes | Download the generated `.docx` (`409` if not done yet) |

### Example Requests

```bash
# Create a document from scratch (JSON)
curl -s -H 'Authorization: Bearer secret' \
  -H 'Content-Type: application/json' \
  -d '{"instruction": "One-page memo announcing VPN maintenance on Saturday", "model": "haiku"}' \
  http://localhost:8000/jobs

# Modify an uploaded document (multipart)
curl -s -H 'Authorization: Bearer secret' \
  -F instruction='Replace Acme Corp with Globex Ltd everywhere' \
  -F file=@report.docx \
  http://localhost:8000/jobs

# Check status and step logs
curl -s -H 'Authorization: Bearer secret' \
  http://localhost:8000/jobs/$ID

# Download the result
curl -s -H 'Authorization: Bearer secret' \
  -o output.docx \
  http://localhost:8000/jobs/$ID/result
```

You can also upload documents via JSON using `{"instruction": "...", "docx_base64": "...", "model": "..."}`.

---

## Configuration

Settings can be passed as environment variables or as `KEY=VALUE` lines in `$ENV_FILE`, `./.env`, or `~/.config/sandbox-run/env`.

### Core & Server

| Variable | Default | Description |
|---|---|---|
| `API_TOKEN` | *(required unless `ALLOW_NO_AUTH=1`)* | Bearer token for `/jobs` endpoints |
| `ALLOW_NO_AUTH` | `0` | Set to `1` (with `API_TOKEN` unset) to disable auth for localhost-only dev (`127.0.0.1`) |
| `PORT` | `8000` | HTTP listen port |
| `DATA_DIR` | system temp dir | Parent directory for per-job `in/` and `out/` folders |
| `JOB_TTL` | `3600` | Seconds before finished jobs and their files are deleted |
| `MAX_CONCURRENT_JOBS` | `2` | Maximum jobs running simultaneously |
| `MAX_UPLOAD_MB` | `20` | Maximum uploaded `.docx` size |
| `MAX_STEPS` | `8` | Maximum LLM turns per job |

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
| `HELPERS_DIR` | `./sandbox_lib` | Directory mounted read-only containing `docxhelpers.py` |

---

## How the Sandbox Works

[sandbox_run.py](sandbox_run.py) (~285 lines, stdlib + `ctypes` only, Linux `x86_64` / `aarch64`) confines each model-written script in an irreversible, inherited kernel sandbox—no root, no user namespaces, no `libseccomp`, and no VM required.

| Layer | Protection |
|---|---|
| **Clean environment** | Runs `python -I -B` in a new session with stdin `/dev/null` and only `PATH`, `HOME`, `TMPDIR`, `LANG`, `INPUT_DIR`, `OUTPUT_DIR`. No host env vars or secrets. |
| **Resource limits** | Caps virtual memory (`RLIMIT_AS`), CPU time, per-file size (`RLIMIT_FSIZE`), process count (`RLIMIT_NPROC`), open files (`RLIMIT_NOFILE`), and disables core dumps (`CORE=0`). |
| **Landlock LSM** *(kernel ≥ 5.13)* | Strict filesystem allow-list: **read+exec** for Python runtime, system libs, `sandbox_lib`, and the job's `in/` dir; **read+write** (no exec, no symlinks/FIFOs/devices) for `out/` and a private temp dir. Everything else (`/etc`, `/proc`, `/app`, `$HOME`, `/bin/sh`) is denied. ABI 4+ also denies TCP bind/connect; ABI 6+ scopes signals and abstract UNIX sockets. Refuses to run without Landlock unless `--allow-no-landlock` is passed. |
| **seccomp-bpf** | Hand-assembled BPF filter verifying architecture (`x86_64`/`aarch64`, kills `x32`). Denies `socket()` for **all** families including `AF_UNIX` (blocks mounted sockets like `docker.sock` or local proxies; `socketpair(AF_UNIX)` stays allowed for `multiprocessing`). Denies `io_uring_*`, `ptrace`, `process_vm_*`, `mount*`, `unshare`, `setns`, namespace flags in `clone`, `bpf`, `keyctl`, `userfaultfd`, `setsid`, `setpgid`, module/kexec syscalls, and returns `ENOSYS` for `clone3` so glibc falls back to `clone`. |
| **Timeout & cleanup** | Kills the entire process group with `SIGKILL` after timeout *or* normal completion (reaping any background child processes). Caps captured stdout/stderr. |
| **Output validation** | Rejects non-regular files (symlinks, FIFOs, devices), enforces total size limits, and checks every `.docx` for valid zip structure, `[Content_Types].xml`, path traversal, macro artifacts (`vbaProject.bin`, `macroEnabled`), and streaming uncompressed size (zip bombs). |

> Because unprivileged containers do not allow mount namespaces, paths cannot be remapped to fixed `/in` and `/out` locations; instead, `agent_server.py` injects `INPUT_DOCX`, `OUTPUT_DOCX`, and `INPUT_DIR` into each script.

### Standalone Sandbox Usage

You can use `sandbox_run.py` directly outside the agent server:

```bash
python3 sandbox_run.py job.py --input in/ --output out/ \
  [--timeout 30 --mem-mb 1024 --fsize-mb 50 --nproc 64 --ro /extra/path]
```

Or from Python:

```python
import sandbox_run
result = sandbox_run.run(code, in_dir, out_dir, timeout=30)
```

### Operational Notes & Limitations

- **Keep secrets out of Python's prefix:** The sandbox can read the Python interpreter's prefix and `site-packages`. Keep the agent code and secrets outside them (e.g. in `/app` or a separate mounted path).
- **Root containers:** If the container runs as UID `0`, the sandbox drops to UID `65534` (`nobody`); ensure the input directory is readable by it.
- **Process & disk accounting:** `RLIMIT_AS` and `RLIMIT_CPU` apply per process (not per process tree), `RLIMIT_NPROC` counts all tasks of the container UID, and `RLIMIT_FSIZE` is per file. For strict multi-tenant hard totals, pair with cgroup v2 limits, a tmpfs/quota mount, or a separate executor pod.
- **NixOS hosts (outside Docker):** Pass `--ro /nix/store` or set `SANDBOX_EXTRA_RO=/nix/store`.

---

## Testing & Benchmarks

### 1. Sandbox Security Tests

Verifies filesystem isolation, secret blocking, network denial, subprocess confinement, escape syscalls, fork bombs, memory/CPU/file-size limits, and macro rejection (12/12 pass in default Docker, Kubernetes-restricted flags `--cap-drop ALL --security-opt no-new-privileges --read-only`, and `--user 0`; see [docs/test-results.txt](docs/test-results.txt)):

```bash
docker run --rm docx-builder python test_sandbox.py
```

### 2. Helper & Check Self-Tests + Offline Scenario Suite

The test suite includes 33 scenarios (`tests/scenarios/*.json`) covering document creation, editing, and adversarial inputs (prompt injection, huge/garbage uploads), with automatic checks in [tests/checks.py](tests/checks.py) and generated fixtures in [tests/fixtures.py](tests/fixtures.py):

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
sandbox_run.py          In-container Linux sandbox (Landlock + seccomp-bpf + rlimits + zip validation)
agent_server.py         Zero-dependency REST API, agent loop, LLM provider adapters, static UI server
sandbox_lib/
  docxhelpers.py        Preloaded python-docx / OOXML helpers (run-safe replace, TOC, comments, revisions, etc.)
prompts/
  system.md             System prompt and python-docx 1.2.0 cheat sheet
ui/
  index.html            Single-file test frontend served at GET /
tests/
  checks.py             Automatic .docx assertions
  fixtures.py           Programmatic .docx fixture generator (no binaries in git)
  run_scenarios.py      End-to-end scenario runner with model escalation
  fake_llm_api.py       Offline fake Anthropic/OpenAI endpoint for adapter testing
  scenarios/            33 JSON scenario definitions + 14 canned mock scripts
test_sandbox.py         12-case sandbox escape & resource-limit test suite
docs/
  architecture.png      Rendered architecture & trust-boundary diagram
  architecture.drawio   Editable diagrams.net source for the architecture diagram
  flow.png              Rendered end-to-end request, sandbox & agentic flow diagram
  flow.drawio           Editable diagrams.net source for the flow diagram
  plan.md, spec.md      Design plan, requirements, API contract, and threat model
```

## License

[MIT](LICENSE) — free for personal and commercial use.

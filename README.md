# docx-builder

Create or edit Word documents (`.docx`) using natural-language instructions. An LLM writes `python-docx` code to fulfill your request, and the server runs that code inside a locked-down Linux child process with **no network access, no secrets, and strict filesystem/resource limits**—inside an ordinary unprivileged container (no VM, no root, no extra capabilities).

- **Architecture diagram:** [docs/architecture.png](docs/architecture.png) ([editable draw.io source](docs/architecture.drawio))
- **Plan & specification:** [docs/plan.md](docs/plan.md) · [docs/spec.md](docs/spec.md)
- **Benchmark results:** [docs/results-claude-cli/report.md](docs/results-claude-cli/report.md) · [docs/test-results.txt](docs/test-results.txt)

---

## How It Works

![docx-builder architecture](docs/architecture.png)

1. You submit a prompt (and optionally upload an existing `.docx`) via the **Web UI** (`http://localhost:8000/`) or **REST API** (`POST /jobs`).
2. The server validates the uploaded zip structure (rejecting macros and zip bombs) and extracts a JSON-escaped document outline *inside the sandbox*—the server never parses untrusted XML itself.
3. The LLM receives the outline inside `<document>` data tags plus [prompts/system.md](prompts/system.md) and writes a Python script using `python-docx`, `lxml`, and preloaded helpers ([sandbox_lib/docxhelpers.py](sandbox_lib/docxhelpers.py)).
4. Each script runs in a fresh confined child process via [sandbox_run.py](sandbox_run.py) (Landlock + seccomp-bpf + rlimits + clean env + wall-clock timeout). Only the parent server keeps outbound network access to call the LLM API; the child is completely cut off.
5. Once the generated `output.docx` passes post-run validation, you download the finished document.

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

Settings can be passed as environment variables or as `KEY=VALUE` lines in `$ENV_FILE` (defaults to `~/.config/sandbox-run/env`).

### Core & Server

| Variable | Default | Description |
|---|---|---|
| `API_TOKEN` | *(required)* | Bearer token for `/jobs` endpoints |
| `PORT` | `8000` | HTTP listen port |
| `DATA_DIR` | system temp dir | Parent directory for per-job `in/` and `out/` folders |
| `JOB_TTL` | `3600` | Seconds before finished jobs and their files are deleted |
| `MAX_CONCURRENT_JOBS` | `2` | Maximum jobs running simultaneously |
| `MAX_UPLOAD_MB` | `20` | Maximum uploaded `.docx` size |
| `MAX_STEPS` | `8` | Maximum LLM turns per job |

### LLM Providers

| Variable | Default | Description |
|---|---|---|
| `LLM_PROVIDER` | `anthropic` if `ANTHROPIC_API_KEY` set, else `openai` | `anthropic`, `openai` (any OpenAI-compatible API), `claude-cli`, or `mock` |
| `LLM_MODEL` | `claude-sonnet-5-5` / `local` | Default model; can be overridden per job (`haiku`, `sonnet`, `opus` aliases supported for Anthropic) |
| `ANTHROPIC_API_KEY`, `ANTHROPIC_BASE_URL` | `https://api.anthropic.com` | Anthropic Messages API credentials and endpoint |
| `LLM_EFFORT` | `medium` | Reasoning effort for Anthropic (`output_config.effort`) and `claude-cli` |
| `ANTHROPIC_FALLBACKS` | `1` | Enable Anthropic refusal fallback beta for supported models |
| `LLM_BASE_URL`, `LLM_API_KEY` | `http://127.0.0.1:8080/v1` | OpenAI-compatible endpoint and optional Bearer key (OpenAI, Gemini, llama.cpp, vLLM, Ollama) |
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
  plan.md, spec.md      Design plan, requirements, API contract, and threat model
```

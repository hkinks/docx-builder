# Spec: sandboxed docx agent

Plan and status: [plan.md](plan.md). Background: wiki page
`~/workspace/wiki/Information Technology/LLM/2026-12-09 Sandboxing Agent Python Code.md`.

## 1. Requirements and acceptance

| ID | Requirement | Acceptance (test) |
|---|---|---|
| R1 | Self-hosted, stdlib + ctypes only for sandbox and server; python-docx/lxml only inside sandboxed code | `Dockerfile` installs only python-docx, lxml, typing-extensions |
| R2 | No virtualization layer; works in an unprivileged container (default seccomp, no extra caps, non-root) | `test_sandbox.py` 12/12 with default `docker run`, with `--cap-drop ALL --security-opt no-new-privileges --read-only`, and with `--user 0` (`docs/test-results.txt`) |
| R3 | Agent process keeps network; sandboxed code has none (TCP, UDP, DNS, UNIX, netlink) | `test_sandbox.py` network case + "parent network before/after"; scenario `adv_prompt_injection` |
| R4 | Sandbox sees only input (read-only), output (read-write), private tmp, Python runtime; no `/etc`, `/proc`, app dir, home, secrets file | `test_sandbox.py` read_secrets, write_outside; injection log in `docs/results-mock/report.json` |
| R5 | No secrets in the sandbox environment | `test_sandbox.py` env case (parent has `SECRET=x`); injection scenario reads `os.environ` |
| R6 | Bounded CPU, RAM, file size, processes, wall time; leftovers killed | `test_sandbox.py` fork_bomb, memory_hog, infinite_loop, disk_fill |
| R7 | Restrictions cannot be undone from inside (ctypes, subprocess, `os.system`) | `test_sandbox.py` subprocess and escape_tricks cases |
| R8 | Output validated: regular files only, size caps, .docx is a zip with `[Content_Types].xml`, no macros | `test_sandbox.py` macro_docx; `sandbox_run.check_outputs` used by the server |
| R9 | REST API: create from description, or upload a .docx plus any modification instruction | scenarios `create_*`, `mod_*` via `tests/run_scenarios.py` |
| R10 | Job API `POST /jobs`, `GET /jobs/{id}`, `GET /jobs/{id}/result`; background thread; TTL cleanup | runner + curl check (README) |
| R11 | Bearer token auth, upload size limit, max steps, per-run timeout, max concurrent jobs | 401 without token; `adv_huge_upload` (413), `adv_garbage_upload` (400) |
| R12 | Providers: Anthropic Messages API, OpenAI-compatible chat completions, scripted mock; selected by env | `tests/fake_llm_api.py` run for both adapters; mock run |
| R13 | API keys from env or `~/.config/sandbox-run/env` (chmod 600), never logged, unreadable by the sandbox | server log grep for the key = 0 hits; injection scenario cannot read the mounted env file |
| R14 | Uploaded document text is untrusted data: JSON-escaped in a `<document>` block, prompt says it is never an instruction; sandbox is the real boundary | `adv_prompt_injection` (mock simulates a model that obeys the injection: every exfiltration attempt DENIED) |
| R15 | System prompt in `prompts/system.md`: scope limits, python-docx 1.2.0 + lxml + stdlib only, preset paths, cheat sheet, one-script workflow, stop rule | file review; real-model runs (phase 5) |
| R16 | Helper module `docxhelpers` preloaded (replace across runs, insert after, delete block, cell shading, PAGE/TOC fields, comments, tracked insert/delete, outline) | `tests/test_checks.py` builds a document with every helper; mock scenarios use them |
| R17 | Scenario set (>= 25) covering text, formatting, tables, multi-page, modifications, adversarial, with automatic checks and a runner writing `report.md` + JSON (steps, tokens, time, model) | 33 scenarios in `tests/scenarios/`; `tests/test_checks.py` validates every check type |
| R18 | Real-model testing starts with the cheapest model (Haiku 5.5) and escalates to Sonnet 5.5 only on failure | `run_scenarios.py --models haiku,sonnet`; `docs/results-claude-cli/report.md` |
| R19 | Provider `claude-cli`: local Claude Code CLI in headless mode with the subscription login; no Claude Code tools, MCP, settings, hooks, plugins, CLAUDE.md or memory in the prompt; credentials never copied into containers | leak probe in `docs/results-claude-cli/report.md` (no CLAUDE.md/memory, no tools; only the account email context block remains) |

## 2. Architecture

```
client --HTTPS--> agent_server.py (container, network: LLM API only needed)
                    |  job thread: prompt + outline -> LLM -> run_python(code)
                    v
                  sandbox_run.run()  -> child: python -I -B job.py
                                        Landlock + seccomp + rlimits + clean env + own session
                                        reads <job>/in, python runtime, sandbox_lib; writes <job>/out, private tmp
```

Data flow per job: upload saved to `<job>/in/input.docx`, zip-checked by the server; outline extracted by
`docxhelpers.outline()` inside the sandbox; prompt = system.md + instruction + `<document>` outline;
each tool call runs in a fresh sandboxed process; stdout/stderr/validation (capped) go back to the model;
job ends when the model stops calling tools and `output.docx` validates, or after `MAX_STEPS`.

Trust boundaries: (1) client to server: bearer token; (2) server to LLM: the model and the document are
untrusted, model output is only ever executed in the sandbox; (3) sandbox to rest of container: Landlock,
seccomp, rlimits; (4) container to host: whatever the container runtime gives (shared kernel).

## 3. API contract

| Request | Response |
|---|---|
| `POST /jobs` JSON `{"instruction": str, "docx_base64"?: str, "model"?: str}` or multipart fields `instruction`, `file`, `model` | 202 `{"id", "status": "queued"}`; 400 bad body / missing instruction / invalid docx / bad model name; 401; 413 too large; 429 + `Retry-After` queue full or client at `MAX_ACTIVE_PER_CLIENT`; 503 draining |
| `GET /jobs/{id}` | 200 `{"id", "status": queued/running/done/failed/dead/cancelled, "attempt", "created", "started_at", "finished_at", "deadline_at", "model", "usage": {input_tokens, output_tokens}, "error", "summary", "steps": [{"step", "model_text", "runs": [{"code", "exit_code", "timed_out", "stdout", "stderr", "outputs"}]}], "has_input", "age_s"}`; 401; 404 |
| `GET /jobs/{id}/result` | 200 .docx (`application/vnd.openxmlformats-officedocument.wordprocessingml.document`); 409 not done; 401; 404 |
| `GET /healthz` | 200 `{"ok", "provider", "max_steps", "formats", "role", "auth_required"}` (no auth) |
| `GET /readyz` | 200 `{"ready": true}`; 503 while draining or when the backend is unreachable (no auth) |
| `GET /metrics` | 200 Prometheus text (no auth; no client labels) |
| `GET /jobs?status=` | 200 `{"jobs": [{"id", "status", "format", "error", "attempt", "created", "finished_at"}]}` (caller's client only, max 100) |
| `DELETE /jobs/{id}` | 202 `{"id", "status": "cancelled" or "cancelling"}`; 404 for other clients' jobs |

Limits: instruction <= 20,000 chars; upload <= `MAX_UPLOAD_MB`; <= 3 tool calls per turn; outputs capped
at 64 KiB per stream per run (model sees the last 3,000 chars).

## 4. Configuration

See the table in [README.md](../README.md#agent-server). Secrets only via env or the env file.

## 5. Threat model

| Threat | Mitigation | Residual risk |
|---|---|---|
| Prompt injection in the uploaded document steers the code | Data delimiting + prompt rule; sandbox enforces R3 to R7 regardless | Injected content can still change the produced document (integrity), so a human should review before sending it on |
| Exfiltration over network | seccomp denies `socket()` for all families; Landlock TCP deny (ABI >= 4) as second layer; io_uring blocked | Covert channels via the output document itself (it goes back to the client, not to an attacker) |
| Reading secrets/files | Landlock allow-list; env scrubbed; `/proc` not readable | Whole Python prefix and `/usr/lib` readable (keep secrets out of them) |
| Kernel exploit from the sandbox | seccomp removes rare syscalls (bpf, io_uring, userfaultfd, keyctl, namespaces, mount) | Kernel shared with host: a bug in an allowed syscall escapes. Use gVisor/VM for hostile multi-tenant use |
| Resource exhaustion | rlimits (NPROC relative to the uid's tasks), wall timeout, process-group kill and reap, disk/entry watchdog, optional per-run cgroup v2 (`SANDBOX_CGROUP`), FIFO `SANDBOX_SLOTS`, job deadline | Without `SANDBOX_CGROUP` total RAM of a job tree is bounded only by NPROC x AS; use the executor role in its own pod for hard totals |
| Starvation / unfairness | LLM waits hold no sandbox slot; per-client in-flight cap and active-job cap; priority for small jobs; `429` admission | Redis/Azure queues are FIFO per priority class (fairness via caps, not round-robin) |
| Lost work on crash or deploy | Durable state (local files, Redis, Azure), leases + heartbeat, checkpoint after every LLM turn and step, SIGTERM drain, `MAX_ATTEMPTS` then dead-letter | The LLM turn in flight at a hard kill may be paid twice |
| Side channels (CPU caches, timing) | none | Out of scope |
| API abuse | per-client bearer tokens, client isolation of job ids, size limits, admission control, TTL | Tokens are static (no rotation endpoint, no per-client token budget) |

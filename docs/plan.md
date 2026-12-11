# Plan: sandboxed docx agent

Background research: wiki page `~/workspace/wiki/Information Technology/LLM/2026-12-09 Sandboxing Agent Python Code.md`
(section "In-container process sandbox (no VM)"). Requirements with IDs: [spec.md](spec.md).

## Goal

Let an LLM create or modify Word documents by writing python-docx code, controlled over a REST API, with
the generated code confined so that a fully hostile model (or a prompt-injected document) cannot reach the
network, secrets or files beyond the job's input and output.

## Scope

- Self-hosted, minimal dependencies (stdlib + ctypes; python-docx/lxml only for the document code).
- Runs inside an ordinary unprivileged container (Docker or Kubernetes, default seccomp, non-root).
- Process-level isolation only: Landlock, seccomp-bpf, rlimits, clean env, timeout (R1 to R8).
- REST job API, pluggable LLM providers, system prompt + helper module, scenario test set.

## Non-goals

- VM-level isolation (gVisor, Kata, Firecracker, microVMs).
- Multi-tenant hostile workloads on shared nodes (see risks in spec.md section 5).
- Formats other than .docx (xlsx/pptx would reuse the same sandbox later).
- UI, user accounts (tenants are token-based only), persistence beyond the job TTL.

## Phases

| Phase | Content | Status |
|---|---|---|
| 1 | `sandbox_run.py` + `test_sandbox.py`, tested in default Docker, restricted flags and as root | done (12/12, `docs/test-results.txt`) |
| 2 | `agent_server.py` REST + loop, Anthropic / OpenAI-compatible / mock providers, env file | done (offline: mock + fake API) |
| 3 | `prompts/system.md`, `sandbox_lib/docxhelpers.py` | done (helpers verified by `tests/test_checks.py`) |
| 4 | 33 scenarios, checks, fixtures, runner with model escalation | done (mock: 16 pass, 17 need a real model) |
| 5 | Run full scenario set with Haiku 5.5, escalate failures to Sonnet 5.5; tune prompt/helpers by failure type | done via `claude-cli` provider (subscription): Haiku 29/31 first try, 33/33 after fixes, `docs/results-claude-cli/report.md`; API-key run still possible |
| 6 | Run with a small local model via llama.cpp (OpenAI-compatible) | next |
| 7 | Deployment: separate executor pod with `NetworkPolicy` deny-all if the agent pod must stay the only networked part; cgroup limits per job | done in phase 11 (`ROLE=executor`, `deploy/k8s`, `SANDBOX_CGROUP`) |
| 8 | Excel (`.xlsx`) support (`openpyxl` 3.1.5, `xlsxhelpers.py`, `prompts/xlsx.md`, multi-format API/UI, 8 scenarios) | done (23/23 mock pass incl. 7/7 xlsx, 48/48 check self-tests) |
| 9 | Multi-document jobs: several uploads per job (`INPUT_FILES`, `MAX_FILES`, `MAX_TOTAL_UPLOAD_MB`), merge helpers in `docxhelpers.py`, prompt section, 9 scenarios (appendices, insert section/paragraph range, table rows, 3-file combine with contents, images/formatting, prompt-injection source, missing section) | done (mock 32/32 pass, check self-tests pass, Haiku 5.5 via claude-cli 9/9) |
| 10 | Optional: persistent job store, metrics, pptx | job store and metrics done in phase 11; pptx later |
| 11 | Durable jobs, horizontal scaling, Redis/Azure queues, executor fairness (supersedes 7 and the job-store part of 10) | done: [scaling-plan.md](scaling-plan.md) (sections 7 and 9) |

## Open questions

1. Is the agent container shared with other workloads? If yes, run the sandbox in a separate executor pod (no network, own cgroup limits) instead of a child process.
2. Kernel on the target nodes: Landlock ABI >= 4 (6.7) and >= 6 (6.12) add TCP and signal/abstract socket scoping. Older kernels still get filesystem rules (5.13+) and the seccomp socket ban.
3. Should uploaded documents be scanned (macros, external relationships) before they reach the model? Currently only zip structure and `vbaProject.bin` are checked.
4. Steps per job are already at the minimum (avg 2.0: one script + DONE) with Haiku; a before/without-helpers baseline was not measured.
5. Retention of job logs: step logs contain model code and document excerpts; TTL 1 h by default.
6. The loop always pushes the model to produce output.docx; for impossible requests (image from URL) Haiku first declined, then wrote a placeholder after the nudge. An explicit "cannot do" outcome (status `refused` with the model's reason) would be cleaner.

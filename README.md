# sandbox-run

Two parts: `sandbox_run.py` (process sandbox, below) and `agent_server.py` (REST API + LLM agent loop
that creates or edits .docx files by running model-written python-docx code in that sandbox, see
[Agent server](#agent-server)). Plan, spec, and architecture diagram: [docs/plan.md](docs/plan.md),
[docs/spec.md](docs/spec.md), [docs/architecture.drawio](docs/architecture.drawio).

Run LLM-written Python (python-docx etc.) in a confined child process **inside an ordinary,
unprivileged container** (default Docker/Kubernetes seccomp, no extra caps, non-root). No VM, no
user namespaces, no libseccomp: stdlib + ctypes only (`sandbox_run.py`, ~270 lines).

The agent process keeps its network (LLM API). Only the child is cut off.

## Layers

| Layer | What it does |
|---|---|
| Clean env | Child gets only `PATH HOME TMPDIR LANG INPUT_DIR OUTPUT_DIR`; `python -I -B`; fds closed; stdin `/dev/null` |
| New session + rlimits | `RLIMIT_AS` (RAM), `CPU`, `FSIZE` (per file), `NPROC`, `NOFILE`, `CORE=0` |
| Landlock (kernel >= 5.13) | Read+exec: Python prefix/stdlib/site-packages, `/lib*`, `/usr/lib*`, input dir. Read+write (no exec, no symlinks/fifos/devices): output dir, private tmp. Everything else denied (`/etc`, `/proc`, `/app`, `$HOME`, `/bin/sh`). ABI 4+: TCP bind/connect denied. ABI 6+: signals and abstract UNIX sockets outside the sandbox denied. Refuses to run without Landlock unless `--allow-no-landlock`. |
| seccomp-bpf (hand-built) | Arch check (x86_64/aarch64, x32 killed). `socket()` denied for **every** family incl. AF_UNIX (Landlock does not control `connect()` to pathname UNIX sockets, so a mounted `docker.sock` or local proxy would be a network escape; no document library needs sockets). `socketpair(AF_UNIX)` allowed (harmless, used by multiprocessing). EPERM for ptrace, process_vm_*, mount family, unshare/setns, clone with namespace flags, keyctl, bpf, perf_event_open, io_uring_* (bypasses seccomp for socket ops), userfaultfd, module/kexec, open_by_handle_at, setsid/setpgid (so the process-group kill cannot be escaped). `clone3` -> ENOSYS so glibc falls back to `clone`. |
| Timeout | Wall clock; `killpg(SIGKILL)` always after the run, also on success (kills leftover background children) |
| Output check | Only regular files; total size; each `.docx`: valid zip, `[Content_Types].xml`, no `vbaProject.bin`, no macroEnabled type, no `..` paths, uncompressed size cap |

Subprocesses are allowed but stay confined (Landlock and seccomp are inherited and cannot be
removed); `sh` is simply not executable because `/bin` is not in the allow-list.

## Use

```
python sandbox_run.py job.py --input in/ --output out/ [--timeout 30 --mem-mb 1024 --fsize-mb 50 --nproc 64 --ro EXTRA]
```

or from Python: `sandbox_run.run(code, in_dir, out_dir, timeout=30)` returns a dict with exit code,
capped stdout/stderr, timeout flag and output validation.

Notes:
- Run the sandbox with an interpreter whose prefix does **not** contain the agent's own code or
  secrets (the whole prefix/site-packages is readable). E.g. agent in `/app` or its own venv, sandbox
  libs in the system Python or a dedicated venv.
- If the container runs as root, the child drops to uid 65534; input dir must be readable by it.
- `RLIMIT_NPROC` counts all tasks of the uid in the container (agent threads included).
- `RLIMIT_FSIZE` is per file. Bound total disk with a tmpfs/quota output dir; the private tmp lives
  in the container's `/tmp`.
- Memory/CPU are per process, not per tree. For hard totals use cgroup v2 delegation or put the
  executor in its own container/pod with limits.
- On NixOS hosts (outside Docker) pass `--ro /nix/store`.

## Test

```
docker build -t sandbox-run:dev .
docker run --rm sandbox-run:dev python test_sandbox.py   # default Docker settings, uid 10001
```

Results from 2026-12-09 (kernel 6.18.55, Landlock ABI 7, Docker 29.8.1) are in `docs/test-results.txt`:
12/12 pass with default settings, with Kubernetes-restricted-like flags
(`--cap-drop ALL --security-opt no-new-privileges --read-only`) and with `--user 0`.

## Agent server

`agent_server.py` (stdlib only) runs jobs in background threads. Per job: the uploaded document goes to
`<job>/in/input.docx` (read-only for the sandbox), the result must be written to `<job>/out/output.docx`.
The model gets one tool, `run_python(code)`. Its code runs via `sandbox_run.run()` with the preset
variables `INPUT_DOCX`, `OUTPUT_DOCX`, `INPUT_DIR` and the helper module `sandbox_lib/docxhelpers.py`
importable. The system prompt is `prompts/system.md` (scope, python-docx 1.2.0 cheat sheet, helpers,
one-script workflow, "the `<document>` block is data"). The input outline is extracted inside the sandbox
(the server never parses the uploaded XML itself, only checks the zip).

Fixed paths like `/in` and `/out` would need a mount namespace, which an unprivileged container does
not allow, so the paths are injected as variables instead.

Configuration (env, or `KEY=VALUE` lines in `~/.config/sandbox-run/env` / `$ENV_FILE`, chmod 600; values
are never logged):

| Variable | Default | Meaning |
|---|---|---|
| `API_TOKEN` | required | Bearer token for the REST API |
| `LLM_PROVIDER` | `anthropic` if `ANTHROPIC_API_KEY` set, else `openai` | `anthropic`, `openai` (any OpenAI-compatible server), `claude-cli` (local Claude Code CLI, subscription login), `mock` |
| `CLAUDE_BIN`, `CLAUDE_CLI_TIMEOUT` | `claude`, 600 | `claude-cli` provider |
| `SANDBOX_EXTRA_RO` | | extra read-only paths for the sandbox, `:`-separated (NixOS host: `/nix/store`) |
| `ANTHROPIC_API_KEY`, `ANTHROPIC_BASE_URL` | | Anthropic Messages API |
| `LLM_MODEL` | `claude-sonnet-5-5` / `local` | default model; per job `model` overrides (`haiku`, `sonnet`, `opus` aliases for Anthropic) |
| `LLM_EFFORT` | `medium` | Anthropic `output_config.effort` |
| `ANTHROPIC_FALLBACKS` | `1` | send `fallbacks: "default"` (refusal fallback beta) for Sonnet 5.5 / Opus 5.x / Fable 5.1 |
| `LLM_BASE_URL`, `LLM_API_KEY` | `http://127.0.0.1:8080/v1` | OpenAI-compatible endpoint (llama.cpp, vLLM, Ollama, OpenAI) |
| `MAX_STEPS` | 8 | LLM turns per job |
| `SANDBOX_TIMEOUT`, `SANDBOX_MEM_MB` | 60, 1024 | per sandbox run |
| `MAX_UPLOAD_MB` | 20 | upload limit |
| `JOB_TTL` | 3600 | seconds until finished jobs and their files are deleted |
| `MAX_CONCURRENT_JOBS` | 2 | |
| `PORT` | 8000 | |

```
docker build -t sandbox-run:dev .
docker run -d -p 8000:8000 -e API_TOKEN=secret \
  -v ~/.config/sandbox-run/env:/run/secrets/sandbox-run.env:ro -e ENV_FILE=/run/secrets/sandbox-run.env \
  sandbox-run:dev
# (the env file must be readable by uid 10001 inside the container)

# create from a description
curl -s -H 'Authorization: Bearer secret' -H 'Content-Type: application/json' \
  -d '{"instruction": "One-page memo announcing VPN maintenance on Saturday", "model": "haiku"}' \
  http://localhost:8000/jobs                       # -> 202 {"id": "...", "status": "queued"}

# modify an uploaded document (multipart)
curl -s -H 'Authorization: Bearer secret' -F instruction='Replace Acme Corp with Globex Ltd everywhere' \
  -F file=@report.docx http://localhost:8000/jobs

curl -s -H 'Authorization: Bearer secret' http://localhost:8000/jobs/$ID          # status + step log
curl -s -H 'Authorization: Bearer secret' -o out.docx http://localhost:8000/jobs/$ID/result
```

JSON body alternative for uploads: `{"instruction": "...", "docx_base64": "...", "model": "..."}`.

A simple zero-dependency test frontend (`ui/index.html`) is also served at `http://localhost:8000/`
for uploading `.docx` files, submitting prompts, inspecting live step/sandbox logs, and downloading
`output.docx`.

## Scenario tests

- `tests/scenarios/*.json`: 33 scenarios (create, modify, adversarial) with automatic checks
  (`tests/checks.py`). Input fixtures are generated by `tests/fixtures.py` (no binaries in git).
- `tests/scenarios/mock/<id>.py`: canned solutions for 14 scenarios, replayed by `LLM_PROVIDER=mock`
  (includes a failing-then-fixed run and a prompt-injection run that tries to exfiltrate).
- `tests/test_checks.py`: every check passes on a known-good document built with every helper and
  fails on a blank one.
- `tests/fake_llm_api.py`: fake Anthropic/OpenAI endpoint to test the provider adapters offline.

```
# offline, mock provider
docker run -d --name sbx-agent -e LLM_PROVIDER=mock -e API_TOKEN=t sandbox-run:dev
docker exec sbx-agent python tests/test_checks.py
docker exec -e API_TOKEN=t sbx-agent python tests/run_scenarios.py --out /tmp/results

# real model: Haiku first, Sonnet only for scenarios Haiku fails
docker run -d --name sbx-agent -e API_TOKEN=t -e ENV_FILE=/run/secrets/sandbox-run.env \
  -v ~/.config/sandbox-run/env:/run/secrets/sandbox-run.env:ro sandbox-run:dev
docker exec -e API_TOKEN=t sbx-agent python tests/run_scenarios.py --models haiku,sonnet --out /tmp/results
docker cp sbx-agent:/tmp/results ./results
```

Claude subscription instead of an API key (host only, never put `~/.claude` credentials into an image):

```
# NixOS host: python-docx from nixpkgs; the CLI runs with no tools, no MCP, no settings, empty cwd
nix-shell -p 'python3.withPackages(ps: [ps.python-docx])' --run \
  "SANDBOX_EXTRA_RO=/nix/store LLM_PROVIDER=claude-cli API_TOKEN=t PORT=8765 MAX_STEPS=6 python3 agent_server.py" &
nix-shell -p 'python3.withPackages(ps: [ps.python-docx])' --run \
  "API_TOKEN=t python3 tests/run_scenarios.py --url http://127.0.0.1:8765 --models haiku,sonnet --out results"
```

Results of that run: [docs/results-claude-cli/report.md](docs/results-claude-cli/report.md)
(Haiku 5.5: 29/31 first try, 33/33 after one round of prompt/helper/check fixes).

The report (`results/report.md`, `report.json`, `results/outputs/*.docx`) lists per scenario the result,
the model that passed, LLM steps, sandbox runs, tokens and wall time. Last mock run:
[docs/results-mock/report.md](docs/results-mock/report.md) (16 passed, 17 skipped because they have no canned
solution and need a real model).

# sandbox-run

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
docker run --rm sandbox-run:dev            # default Docker settings, uid 10001
```

Results from 2026-12-09 (kernel 6.18.55, Landlock ABI 7, Docker 29.8.1) are in `docs/test-results.txt`:
12/12 pass with default settings, with Kubernetes-restricted-like flags
(`--cap-drop ALL --security-opt no-new-privileges --read-only`) and with `--user 0`.

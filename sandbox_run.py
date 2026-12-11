#!/usr/bin/env python3
"""sandbox_run.py: run untrusted Python in a confined child process (no VM, no root).

Layers (all inherited across fork/exec and irreversible): clean env, new session,
rlimits, Landlock (filesystem allow-list, TCP deny, signal/abstract-socket scoping),
seccomp-bpf (no sockets, no namespaces/ptrace/mount/bpf/io_uring/keyctl ...),
wall-clock timeout that kills the whole process group, output validation.
Stdlib + ctypes only. Linux x86_64 / aarch64. Usage: see README.md.
"""
import argparse, ctypes, json, os, resource, shutil, signal, stat, struct, subprocess
import sys, sysconfig, tempfile, threading, time, zipfile, zlib

libc = ctypes.CDLL(None, use_errno=True)
libc.syscall.restype = ctypes.c_long
ARCH = os.uname().machine

# ---------------------------------------------------------------- Landlock
SYS_LL_CREATE, SYS_LL_ADD, SYS_LL_RESTRICT = 444, 445, 446  # same on x86_64 and aarch64
FS = {n: 1 << i for i, n in enumerate(
    "EXECUTE WRITE_FILE READ_FILE READ_DIR REMOVE_DIR REMOVE_FILE MAKE_CHAR MAKE_DIR "
    "MAKE_REG MAKE_SOCK MAKE_FIFO MAKE_BLOCK MAKE_SYM REFER TRUNCATE IOCTL_DEV".split())}
FS_ABI = {1: (1 << 13) - 1, 2: (1 << 14) - 1, 3: (1 << 15) - 1, 4: (1 << 15) - 1}  # >=5: all 16
FILE_ONLY = FS["EXECUTE"] | FS["WRITE_FILE"] | FS["READ_FILE"] | FS["TRUNCATE"] | FS["IOCTL_DEV"]
RO = FS["EXECUTE"] | FS["READ_FILE"] | FS["READ_DIR"]
RW = (FS["READ_FILE"] | FS["READ_DIR"] | FS["WRITE_FILE"] | FS["REMOVE_DIR"] | FS["REMOVE_FILE"]
      | FS["MAKE_DIR"] | FS["MAKE_REG"] | FS["REFER"] | FS["TRUNCATE"])  # no EXECUTE, no symlinks/fifos/devs


class PathBeneath(ctypes.Structure):
    _pack_ = 1
    _fields_ = [("allowed_access", ctypes.c_uint64), ("parent_fd", ctypes.c_int32)]


def landlock_abi():
    abi = libc.syscall(SYS_LL_CREATE, None, ctypes.c_size_t(0), ctypes.c_uint32(1))  # _VERSION flag
    return abi if abi > 0 else 0


def apply_landlock(ro_paths, rw_paths, abi):
    fs_mask = FS_ABI.get(abi, (1 << 16) - 1)
    net = 0b11 if abi >= 4 else 0        # handle BIND_TCP|CONNECT_TCP with no rule = deny all TCP
    scoped = 0b11 if abi >= 6 else 0     # abstract UNIX sockets + signals outside the sandbox
    attr = struct.pack("QQQ", fs_mask, net, scoped)
    fd = libc.syscall(SYS_LL_CREATE, attr, ctypes.c_size_t(len(attr)), ctypes.c_uint32(0))
    if fd < 0:
        raise OSError(ctypes.get_errno(), "landlock_create_ruleset")
    for paths, access in ((ro_paths, RO), (rw_paths, RW)):
        for p in paths:
            try:
                pfd = os.open(p, os.O_PATH | os.O_CLOEXEC)
            except FileNotFoundError:
                continue
            acc = access & fs_mask
            if not os.path.isdir(p):
                acc &= FILE_ONLY
            rule = PathBeneath(acc, pfd)
            if libc.syscall(SYS_LL_ADD, fd, 1, ctypes.byref(rule), 0) < 0:  # 1 = PATH_BENEATH
                raise OSError(ctypes.get_errno(), f"landlock_add_rule {p}")
            os.close(pfd)
    if libc.syscall(SYS_LL_RESTRICT, fd, 0) < 0:
        raise OSError(ctypes.get_errno(), "landlock_restrict_self")
    os.close(fd)


# ---------------------------------------------------------------- seccomp-bpf
AUDIT_ARCH = {"x86_64": 0xC000003E, "aarch64": 0xC00000B7}
NR = {  # name: (x86_64, aarch64)
    "socket": (41, 198), "socketpair": (53, 199), "clone": (56, 220), "clone3": (435, 435),
    "ptrace": (101, 117), "process_vm_readv": (310, 270), "process_vm_writev": (311, 271),
    "mount": (165, 40), "umount2": (166, 39), "pivot_root": (155, 41), "chroot": (161, 51),
    "unshare": (272, 97), "setns": (308, 268), "keyctl": (250, 219), "add_key": (248, 217),
    "request_key": (249, 218), "bpf": (321, 280), "perf_event_open": (298, 241),
    "io_uring_setup": (425, 425), "io_uring_enter": (426, 426), "io_uring_register": (427, 427),
    "userfaultfd": (323, 282), "kexec_load": (246, 104), "init_module": (175, 105),
    "finit_module": (313, 273), "delete_module": (176, 106), "open_by_handle_at": (304, 265),
    "name_to_handle_at": (303, 264), "open_tree": (428, 428), "move_mount": (429, 429),
    "fsopen": (430, 430), "fsconfig": (431, 431), "fsmount": (432, 432), "fspick": (433, 433),
    "mount_setattr": (442, 442), "setsid": (112, 157), "setpgid": (109, 154),
    "acct": (163, 89), "swapon": (167, 224), "quotactl": (179, 60), "reboot": (169, 142),
    "pidfd_getfd": (438, 438), "pidfd_open": (434, 434), "kcmp": (312, 272),
}
SIGNALS = {  # denied when Landlock cannot scope signals (ABI < 6): sandbox shares the server's uid
    "kill": (62, 129), "tkill": (200, 130), "tgkill": (234, 131), "rt_sigqueueinfo": (129, 138),
    "rt_tgsigqueueinfo": (297, 240), "pidfd_send_signal": (424, 424),
}
DENY = [n for n in NR if n not in ("socket", "socketpair", "clone", "clone3")]
LD_W_ABS, JEQ, JSET, JGE, RET = 0x20, 0x15, 0x45, 0x35, 0x06
ALLOW, KILL = 0x7FFF0000, 0x80000000
def ERRNO(e):  # named like the kernel macro SECCOMP_RET_ERRNO(e)
    return 0x00050000 | e


CLONE_NS_MASK = 0x7E020080  # CLONE_NEWNS|NEWCGROUP|NEWUTS|NEWIPC|NEWUSER|NEWPID|NEWNET|NEWTIME


def _ins(code, k, jt=0, jf=0):
    """One classic-BPF instruction (struct sock_filter)."""
    return struct.pack("HBBI", code, jt, jf, k)


def seccomp_program(deny_signals=False):
    nr = {k: v[0 if ARCH == "x86_64" else 1] for k, v in (NR | SIGNALS).items()}
    p = [_ins(LD_W_ABS, 4), _ins(JEQ, AUDIT_ARCH[ARCH], 1, 0), _ins(RET, KILL),  # wrong arch -> kill
         _ins(LD_W_ABS, 0)]
    if ARCH == "x86_64":
        p += [_ins(JGE, 0x40000000, 0, 1), _ins(RET, KILL)]   # x32 ABI -> kill
    for name in DENY + (list(SIGNALS) if deny_signals else []):
        p += [_ins(JEQ, nr[name], 0, 1), _ins(RET, ERRNO(1))]  # EPERM
    p += [_ins(JEQ, nr["socket"], 0, 1), _ins(RET, ERRNO(1)),  # every family, AF_UNIX too
          _ins(JEQ, nr["clone3"], 0, 1), _ins(RET, ERRNO(38)),  # ENOSYS -> glibc falls back to clone
          _ins(JEQ, nr["socketpair"], 0, 4), _ins(LD_W_ABS, 16), _ins(JEQ, 1, 0, 1),  # AF_UNIX pair ok
          _ins(RET, ALLOW), _ins(RET, ERRNO(1)),
          _ins(JEQ, nr["clone"], 0, 4), _ins(LD_W_ABS, 16), _ins(JSET, CLONE_NS_MASK, 0, 1),
          _ins(RET, ERRNO(1)), _ins(RET, ALLOW),
          _ins(RET, ALLOW)]
    return b"".join(p)


def apply_seccomp(deny_signals=False):
    if ARCH not in AUDIT_ARCH:
        raise OSError(f"unsupported arch {ARCH}")
    prog = seccomp_program(deny_signals)
    buf = ctypes.create_string_buffer(prog, len(prog))
    fprog = struct.pack("HxxxxxxP", len(prog) // 8, ctypes.addressof(buf))
    if libc.prctl(22, 2, ctypes.c_char_p(fprog), 0, 0) != 0:  # PR_SET_SECCOMP, MODE_FILTER
        raise OSError(ctypes.get_errno(), "PR_SET_SECCOMP")


# ---------------------------------------------------------------- stage 2 (inside the child)
def _set_limits(lim):
    for res, val in ((resource.RLIMIT_AS, lim["mem"]), (resource.RLIMIT_CPU, lim["cpu"]),
                     (resource.RLIMIT_FSIZE, lim["fsize"]), (resource.RLIMIT_NPROC, lim["nproc"]),
                     (resource.RLIMIT_NOFILE, lim["nofile"]), (resource.RLIMIT_CORE, 0)):
        hard = resource.getrlimit(res)[1]
        val = val if hard == resource.RLIM_INFINITY else min(val, hard)
        resource.setrlimit(res, (val, val))


def _join_cgroup(path):
    if path:  # parent created it and set memory.max / pids.max / cpu.max
        with open(os.path.join(path, "cgroup.procs"), "w") as f:
            f.write(str(os.getpid()))


def stage2(cfg):
    """Runs in the child after fork: lock down, then exec the job. Nothing here returns."""
    try:
        _join_cgroup(cfg.get("cgroup"))
        _set_limits(cfg["limits"])
        same_uid = os.geteuid() != 0
        if not same_uid:  # container runs as root: drop to a throwaway uid
            os.setgroups([]); os.setgid(cfg["uid"]); os.setuid(cfg["uid"])
        if libc.prctl(38, 1, 0, 0, 0) != 0:  # PR_SET_NO_NEW_PRIVS: needed by Landlock and seccomp
            raise OSError(ctypes.get_errno(), "PR_SET_NO_NEW_PRIVS")
        abi = landlock_abi()
        if abi:
            apply_landlock(cfg["ro"], cfg["rw"], abi)
        elif not cfg["allow_no_landlock"]:
            raise OSError("Landlock unavailable (kernel < 5.13 or LSM not enabled); "
                          "use --allow-no-landlock to run with seccomp+rlimits only")
        elif same_uid and not cfg.get("allow_same_uid"):
            raise OSError("refusing to run without Landlock as the server's own uid (its /proc and "
                          "secrets would be readable); run as root to drop to a throwaway uid, or "
                          "pass --allow-same-uid")
        deny_signals = abi < 6 or cfg.get("deny_signals", False)  # ABI 6 scopes signals itself
        apply_seccomp(deny_signals)
        print(f"[sandbox] landlock_abi={abi} seccomp=on signals={'denied' if deny_signals else 'scoped'}",
              file=sys.stderr, flush=True)
        os.execve(sys.executable, [sys.executable, "-I", "-B", cfg["job"]], cfg["env"])
    except BaseException as e:
        print(f"[sandbox] setup failed: {e!r}", file=sys.stderr, flush=True)
        os._exit(125)


# ---------------------------------------------------------------- parent side
def read_capped(stream, cap, out):
    data = bytearray()
    while chunk := stream.read(65536):
        if len(data) < cap:
            data += chunk[: cap - len(data)]
        else:
            out["truncated"] = True  # keep draining so the child never blocks on a full pipe
    out["data"] = data.decode("utf-8", "replace")


OOXML_MARKERS = {".docx": "word/document.xml", ".xlsx": "xl/workbook.xml"}


def detect_ooxml_format(path):
    """Detect 'docx' or 'xlsx' from ZIP member names without decompressing."""
    try:
        with zipfile.ZipFile(path) as z:
            lower = {n.lower() for n in z.namelist()}
            if "xl/workbook.xml" in lower:
                return "xlsx"
            if "word/document.xml" in lower:
                return "docx"
    except (zipfile.BadZipFile, OSError):
        pass
    return None


def _static_problems(names, expected_ext, path):
    lower = {n.lower() for n in names}
    problems = []
    if "[Content_Types].xml" not in names:
        problems.append("missing [Content_Types].xml")
    ext = expected_ext.lower() if expected_ext else os.path.splitext(path)[1].lower()
    marker = OOXML_MARKERS.get(ext)
    if marker and marker not in lower:
        problems.append(f"missing {marker}")
    if any(n.endswith("vbaproject.bin") for n in lower):
        problems.append("contains vbaProject.bin (macros)")
    if any(n.startswith("/") or "\\" in n or ".." in n.split("/") for n in names):
        problems.append("unsafe member path")
    return problems


def _stream_problems(z, infos, max_unzipped):
    """Decompress every member with a running byte cap (declared sizes can lie)."""
    seen = 0
    for info in infos:
        ctypes_xml = info.filename == "[Content_Types].xml"
        buf = bytearray()
        with z.open(info) as member:
            while chunk := member.read(65536):
                seen += len(chunk)
                if seen > max_unzipped:
                    return ["uncompressed size too large (zip bomb?)"]
                if ctypes_xml:
                    buf += chunk
        if ctypes_xml and b"macroEnabled" in buf:
            return ["macro-enabled content type"]
    return []


def validate_ooxml(path, expected_ext=None, max_unzipped=200 << 20):
    try:
        with zipfile.ZipFile(path) as z:
            infos = z.infolist()
            problems = _static_problems([i.filename for i in infos], expected_ext, path)
            if sum(i.file_size for i in infos) > max_unzipped:
                return problems + ["uncompressed size too large (zip bomb?)"]
            return problems + _stream_problems(z, infos, max_unzipped)
    except (zipfile.BadZipFile, RuntimeError, zlib.error, OSError, EOFError) as e:
        return ["not a zip file" if isinstance(e, zipfile.BadZipFile) else f"corrupt or unsupported zip: {type(e).__name__}"]


def validate_docx(path, max_unzipped=200 << 20):
    return validate_ooxml(path, expected_ext=".docx", max_unzipped=max_unzipped)


def validate_xlsx(path, max_unzipped=200 << 20):
    return validate_ooxml(path, expected_ext=".xlsx", max_unzipped=max_unzipped)


def check_outputs(out_dir, max_total):
    results, total = [], 0
    for root, dirs, files in os.walk(out_dir):
        for f in files + dirs:
            p = os.path.join(root, f)
            st = os.lstat(p)
            rel = os.path.relpath(p, out_dir)
            if not (stat.S_ISREG(st.st_mode) or stat.S_ISDIR(st.st_mode)):
                results.append({"file": rel, "ok": False, "problems": ["not a regular file"]})
            elif stat.S_ISREG(st.st_mode):
                total += st.st_size
                ext = os.path.splitext(f)[1].lower()
                probs = validate_ooxml(p, expected_ext=ext) if ext in OOXML_MARKERS else []
                results.append({"file": rel, "ok": not probs, "problems": probs})
    if total > max_total:
        results.append({"file": "*", "ok": False, "problems": [f"total output {total} bytes"]})
    return results


def uid_tasks(uid):
    """Tasks (threads) owned by a real uid: RLIMIT_NPROC counts all of them, not just the sandbox's."""
    total = 0
    for pid in os.listdir("/proc"):
        if not pid.isdigit():
            continue
        try:
            with open(f"/proc/{pid}/status") as f:
                st = dict(line.split(":", 1) for line in f if ":" in line)
        except OSError:
            continue
        if int(st.get("Uid", "-1 0").split()[0]) == uid:
            total += int(st.get("Threads", "1"))
    return total


def dir_usage(*dirs):
    """(bytes, entries) below dirs, not following symlinks."""
    size = count = 0
    stack = [d for d in dirs if os.path.isdir(d)]
    while stack:
        try:
            entries = list(os.scandir(stack.pop()))
        except OSError:
            continue
        for e in entries:
            try:
                is_dir = e.is_dir(follow_symlinks=False)
                st_size = 0 if is_dir else e.stat(follow_symlinks=False).st_size
            except OSError:  # child unlinked/renamed the entry between scandir and stat
                continue
            count += 1
            if is_dir:
                stack.append(e.path)
            else:
                size += st_size
    return size, count


def _chown_tree(path, uid):
    for root, dirs, files in os.walk(path):
        for n in [root] + [os.path.join(root, x) for x in dirs + files]:
            os.lchown(n, uid, uid)


def make_cgroup(parent, mem, nproc, cpus):
    """Child cgroup for one run under a delegated cgroup-v2 dir (memory/pids/cpu totals for the tree)."""
    if not parent:
        return None
    path = tempfile.mkdtemp(prefix="sbx-", dir=parent)
    for name, val in (("memory.max", mem), ("memory.swap.max", 0), ("pids.max", nproc),
                      ("cpu.max", f"{int(cpus * 100000)} 100000")):
        try:
            with open(os.path.join(path, name), "w") as f:
                f.write(str(val))
        except OSError:  # controller not enabled in the parent's subtree_control
            pass
    return path


def remove_cgroup(path):
    for _ in range(20):
        try:
            if path:
                os.rmdir(path)
            return
        except FileNotFoundError:
            return
        except OSError:  # still has (dying) members
            time.sleep(0.05)


def _wait(proc, timeout, watch_dirs, disk, max_files):
    """Wait for the child; return 'timeout', 'disk' or None. Polls usage of the writable dirs."""
    deadline = time.monotonic() + timeout
    while True:
        try:
            proc.wait(min(0.5, max(0.01, deadline - time.monotonic())))
            return None
        except subprocess.TimeoutExpired:
            pass
        if time.monotonic() >= deadline:
            return "timeout"
        size, count = dir_usage(*watch_dirs)
        if size > disk or count > max_files:
            return "disk"


def _nproc_budget(nproc, uid):
    """RLIMIT_NPROC counts every task of the real uid: when the sandbox keeps the server's uid, add
    what that uid already runs, so busy hosts or other jobs do not starve this run (and vice versa)."""
    return nproc if os.geteuid() == 0 else nproc + uid_tasks(os.getuid())


def run(code, in_dir, out_dir, timeout=30, mem=1 << 30, fsize=50 << 20, nproc=64,
        cap=1 << 20, allow_no_landlock=False, extra_ro=(), uid=65534, tmp_root=None,
        disk=None, max_files=10000, cgroup_parent=None, cpus=1.0, allow_same_uid=False,
        deny_signals=False):
    in_dir, out_dir = os.path.realpath(in_dir), os.path.realpath(out_dir)
    os.makedirs(out_dir, exist_ok=True)
    disk = disk or 4 * fsize
    tmp = tempfile.mkdtemp(prefix="sbx-", dir=tmp_root)
    cg = None
    try:
        job = os.path.join(tmp, "job.py")
        with open(job, "w") as f:
            f.write(code)
        if os.geteuid() == 0:
            _chown_tree(tmp, uid); _chown_tree(out_dir, uid)
            os.chmod(job, 0o644)
        cg = make_cgroup(cgroup_parent, mem, nproc, cpus)
        cfg = _config(job, tmp, in_dir, out_dir, uid, extra_ro, cg,
                      {"mem": mem, "cpu": timeout, "fsize": fsize, "nofile": 128,
                       "nproc": _nproc_budget(nproc, uid)},
                      allow_no_landlock=allow_no_landlock, allow_same_uid=allow_same_uid,
                      deny_signals=deny_signals)
        res = _execute(cfg, out_dir, timeout, cap, (out_dir, tmp), disk, max_files)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
        remove_cgroup(cg)
    res["outputs"] = check_outputs(out_dir, max_total=disk)
    return res


def _config(job, tmp, in_dir, out_dir, uid, extra_ro, cg, limits, **flags):
    py = {sys.prefix, sys.base_prefix, sys.exec_prefix, os.path.dirname(os.path.realpath(sys.executable))}
    py |= {sysconfig.get_paths()[k] for k in ("stdlib", "platstdlib", "purelib", "platlib")}
    libs = ["/lib", "/lib64", "/usr/lib", "/usr/lib64", "/etc/ld.so.cache", "/dev/urandom"]
    return {
        "job": job, "uid": uid, "cgroup": cg, **flags,
        "ro": sorted(py) + libs + [in_dir] + list(extra_ro),
        "rw": [out_dir, tmp, "/dev/null"],
        "limits": limits,
        "env": {"PATH": "/usr/local/bin:/usr/bin:/bin", "HOME": tmp, "TMPDIR": tmp,
                "LANG": "C.UTF-8", "INPUT_DIR": in_dir, "OUTPUT_DIR": out_dir},
    }


def _reap_group(pgid, timeout=2.0):
    """Reap this run's orphaned descendants. They are re-parented to us when we are PID 1 (containers
    without an init) or a subreaper, and their zombies would count against RLIMIT_NPROC and pids.max.
    Only this run's process group is waited for (setsid/setpgid are blocked inside the sandbox)."""
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        try:
            pid, _ = os.waitpid(-pgid, os.WNOHANG)
        except ChildProcessError:  # none left (or they were re-parented to someone else)
            return
        if pid == 0:
            time.sleep(0.01)


def _execute(cfg, out_dir, timeout, cap, watch_dirs, disk, max_files):
    t0 = time.monotonic()
    proc = subprocess.Popen(
        [sys.executable, "-I", "-B", os.path.abspath(__file__), "--_stage2", json.dumps(cfg)],
        env={"LANG": "C.UTF-8"}, cwd=out_dir, start_new_session=True,
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    outs = [{"truncated": False}, {"truncated": False}]
    readers = [threading.Thread(target=read_capped, args=(s, cap, o), daemon=True)
               for s, o in ((proc.stdout, outs[0]), (proc.stderr, outs[1]))]
    for r in readers:
        r.start()
    try:
        killed = _wait(proc, timeout, watch_dirs, disk, max_files)
    finally:
        try:
            os.killpg(proc.pid, signal.SIGKILL)  # also kills leftovers; setsid/setpgid are blocked
        except ProcessLookupError:
            pass
        proc.wait()
        _reap_group(proc.pid)
    for r in readers:
        r.join(2)
    stderr = outs[1].get("data", "")
    if killed == "disk":
        stderr += f"\n[sandbox] killed: writable dirs exceeded {disk} bytes or {max_files} entries"
    return {
        "exit_code": proc.returncode, "timed_out": killed == "timeout", "killed": killed,
        "seconds": round(time.monotonic() - t0, 2),
        "stdout": outs[0].get("data", ""), "stderr": stderr,
        "truncated": outs[0]["truncated"] or outs[1]["truncated"],
    }


def main():
    if len(sys.argv) == 3 and sys.argv[1] == "--_stage2":
        stage2(json.loads(sys.argv[2]))
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("script", help="Python file to run ('-' = stdin)")
    ap.add_argument("--input", required=True)
    ap.add_argument("--output", required=True)
    ap.add_argument("--timeout", type=int, default=30, help="wall clock and CPU seconds")
    ap.add_argument("--mem-mb", type=int, default=1024)
    ap.add_argument("--fsize-mb", type=int, default=50)
    ap.add_argument("--nproc", type=int, default=64, help="RLIMIT_NPROC (counts all tasks of the uid)")
    ap.add_argument("--ro", action="append", default=[], help="extra read-only path")
    ap.add_argument("--allow-no-landlock", action="store_true")
    ap.add_argument("--allow-same-uid", action="store_true",
                    help="with --allow-no-landlock: also run as the caller's own uid")
    ap.add_argument("--disk-mb", type=int, default=0, help="cap on bytes in out/ + tmp (default 4 x fsize)")
    ap.add_argument("--cgroup", help="delegated cgroup-v2 dir: one child cgroup per run")
    a = ap.parse_args()
    code = sys.stdin.read() if a.script == "-" else open(a.script).read()
    res = run(code, a.input, a.output, a.timeout, a.mem_mb << 20, a.fsize_mb << 20, a.nproc,
              allow_no_landlock=a.allow_no_landlock, extra_ro=a.ro, disk=a.disk_mb << 20,
              cgroup_parent=a.cgroup, allow_same_uid=a.allow_same_uid)
    print(json.dumps(res, indent=2))
    sys.exit(0 if res["exit_code"] == 0 and all(o["ok"] for o in res["outputs"]) else 1)


if __name__ == "__main__":
    main()

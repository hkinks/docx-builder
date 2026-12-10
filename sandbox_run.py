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
}
DENY = [n for n in NR if n not in ("socket", "socketpair", "clone", "clone3")]
LD_W_ABS, JEQ, JSET, JGE, RET = 0x20, 0x15, 0x45, 0x35, 0x06
ALLOW, KILL = 0x7FFF0000, 0x80000000
ERRNO = lambda e: 0x00050000 | e
CLONE_NS_MASK = 0x7E020080  # CLONE_NEWNS|NEWCGROUP|NEWUTS|NEWIPC|NEWUSER|NEWPID|NEWNET|NEWTIME


def seccomp_program():
    nr = {k: v[0 if ARCH == "x86_64" else 1] for k, v in NR.items()}
    ins = lambda code, k, jt=0, jf=0: struct.pack("HBBI", code, jt, jf, k)
    p = [ins(LD_W_ABS, 4), ins(JEQ, AUDIT_ARCH[ARCH], 1, 0), ins(RET, KILL),  # wrong arch -> kill
         ins(LD_W_ABS, 0)]
    if ARCH == "x86_64":
        p += [ins(JGE, 0x40000000, 0, 1), ins(RET, KILL)]   # x32 ABI -> kill
    for name in DENY:
        p += [ins(JEQ, nr[name], 0, 1), ins(RET, ERRNO(1))]  # EPERM
    p += [ins(JEQ, nr["socket"], 0, 1), ins(RET, ERRNO(1)),  # every family, AF_UNIX too
          ins(JEQ, nr["clone3"], 0, 1), ins(RET, ERRNO(38)),  # ENOSYS -> glibc falls back to clone
          ins(JEQ, nr["socketpair"], 0, 4), ins(LD_W_ABS, 16), ins(JEQ, 1, 0, 1),  # AF_UNIX pair ok
          ins(RET, ALLOW), ins(RET, ERRNO(1)),
          ins(JEQ, nr["clone"], 0, 4), ins(LD_W_ABS, 16), ins(JSET, CLONE_NS_MASK, 0, 1),
          ins(RET, ERRNO(1)), ins(RET, ALLOW),
          ins(RET, ALLOW)]
    return b"".join(p)


def apply_seccomp():
    if ARCH not in AUDIT_ARCH:
        raise OSError(f"unsupported arch {ARCH}")
    prog = seccomp_program()
    buf = ctypes.create_string_buffer(prog, len(prog))
    fprog = struct.pack("HxxxxxxP", len(prog) // 8, ctypes.addressof(buf))
    if libc.prctl(22, 2, ctypes.c_char_p(fprog), 0, 0) != 0:  # PR_SET_SECCOMP, MODE_FILTER
        raise OSError(ctypes.get_errno(), "PR_SET_SECCOMP")


# ---------------------------------------------------------------- stage 2 (inside the child)
def stage2(cfg):
    """Runs in the child after fork: lock down, then exec the job. Nothing here returns."""
    try:
        lim = cfg["limits"]
        for res, val in ((resource.RLIMIT_AS, lim["mem"]), (resource.RLIMIT_CPU, lim["cpu"]),
                         (resource.RLIMIT_FSIZE, lim["fsize"]), (resource.RLIMIT_NPROC, lim["nproc"]),
                         (resource.RLIMIT_NOFILE, lim["nofile"]), (resource.RLIMIT_CORE, 0)):
            hard = resource.getrlimit(res)[1]
            val = val if hard == resource.RLIM_INFINITY else min(val, hard)
            resource.setrlimit(res, (val, val))
        if os.geteuid() == 0:  # container runs as root: drop to a throwaway uid
            os.setgroups([]); os.setgid(cfg["uid"]); os.setuid(cfg["uid"])
        if libc.prctl(38, 1, 0, 0, 0) != 0:  # PR_SET_NO_NEW_PRIVS: needed by Landlock and seccomp
            raise OSError(ctypes.get_errno(), "PR_SET_NO_NEW_PRIVS")
        abi = landlock_abi()
        if abi:
            apply_landlock(cfg["ro"], cfg["rw"], abi)
        elif not cfg["allow_no_landlock"]:
            raise OSError("Landlock unavailable (kernel < 5.13 or LSM not enabled); "
                          "use --allow-no-landlock to run with seccomp+rlimits only")
        apply_seccomp()
        print(f"[sandbox] landlock_abi={abi} seccomp=on", file=sys.stderr, flush=True)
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


def validate_ooxml(path, expected_ext=None, max_unzipped=200 << 20):
    problems = []
    try:
        with zipfile.ZipFile(path) as z:
            infos = z.infolist()
            names = [i.filename for i in infos]
            lower = {n.lower() for n in names}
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
            if sum(i.file_size for i in infos) > max_unzipped:
                problems.append("uncompressed size too large (zip bomb?)")
                return problems
            seen = 0
            for info in infos:
                with z.open(info) as member:
                    buf = bytearray() if info.filename == "[Content_Types].xml" else None
                    while chunk := member.read(65536):
                        seen += len(chunk)
                        if seen > max_unzipped:
                            problems.append("uncompressed size too large (zip bomb?)")
                            return problems
                        if buf is not None:
                            buf += chunk
                    if buf is not None and b"macroEnabled" in buf:
                        problems.append("macro-enabled content type")
    except (zipfile.BadZipFile, RuntimeError, zlib.error, OSError) as e:
        problems.append("not a zip file" if isinstance(e, zipfile.BadZipFile) else f"corrupt or unsupported zip: {type(e).__name__}")
    return problems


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


def run(code, in_dir, out_dir, timeout=30, mem=1 << 30, fsize=50 << 20, nproc=64,
        cap=1 << 20, allow_no_landlock=False, extra_ro=(), uid=65534):
    in_dir, out_dir = os.path.realpath(in_dir), os.path.realpath(out_dir)
    os.makedirs(out_dir, exist_ok=True)
    tmp = tempfile.mkdtemp(prefix="sbx-")
    job = os.path.join(tmp, "job.py")
    with open(job, "w") as f:
        f.write(code)
    if os.geteuid() == 0:
        for d in (tmp, out_dir):
            os.chown(d, uid, uid)
        os.chmod(job, 0o644)
    py = {sys.prefix, sys.base_prefix, sys.exec_prefix, os.path.dirname(os.path.realpath(sys.executable))}
    py |= {sysconfig.get_paths()[k] for k in ("stdlib", "platstdlib", "purelib", "platlib")}
    libs = ["/lib", "/lib64", "/usr/lib", "/usr/lib64", "/etc/ld.so.cache", "/dev/urandom"]
    cfg = {
        "job": job, "uid": uid, "allow_no_landlock": allow_no_landlock,
        "ro": sorted(py) + libs + [in_dir] + list(extra_ro),
        "rw": [out_dir, tmp, "/dev/null"],
        "limits": {"mem": mem, "cpu": timeout, "fsize": fsize, "nproc": nproc, "nofile": 128},
        "env": {"PATH": "/usr/local/bin:/usr/bin:/bin", "HOME": tmp, "TMPDIR": tmp,
                "LANG": "C.UTF-8", "INPUT_DIR": in_dir, "OUTPUT_DIR": out_dir},
    }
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
    timed_out = False
    try:
        proc.wait(timeout)
    except subprocess.TimeoutExpired:
        timed_out = True
    try:
        os.killpg(proc.pid, signal.SIGKILL)  # also reaps leftovers; setsid/setpgid are blocked
    except ProcessLookupError:
        pass
    proc.wait()
    for r in readers:
        r.join(2)
    shutil.rmtree(tmp, ignore_errors=True)
    return {
        "exit_code": proc.returncode, "timed_out": timed_out,
        "seconds": round(time.monotonic() - t0, 2),
        "stdout": outs[0].get("data", ""), "stderr": outs[1].get("data", ""),
        "truncated": outs[0]["truncated"] or outs[1]["truncated"],
        "outputs": check_outputs(out_dir, max_total=4 * fsize),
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
    a = ap.parse_args()
    code = sys.stdin.read() if a.script == "-" else open(a.script).read()
    res = run(code, a.input, a.output, a.timeout, a.mem_mb << 20, a.fsize_mb << 20, a.nproc,
              allow_no_landlock=a.allow_no_landlock, extra_ro=a.ro)
    print(json.dumps(res, indent=2))
    sys.exit(0 if res["exit_code"] == 0 and all(o["ok"] for o in res["outputs"]) else 1)


if __name__ == "__main__":
    main()

#!/usr/bin/env python3
"""End-to-end checks for sandbox_run.py. Run inside the container: python test_sandbox.py"""
import os, socket, sys, tempfile, textwrap
import sandbox_run

os.environ["SECRET"] = "x"  # must not reach the child
WORK = tempfile.mkdtemp(prefix="sbx-test-")
IN, OUT = os.path.join(WORK, "in"), os.path.join(WORK, "out")
os.makedirs(IN)
os.chmod(WORK, 0o755)  # when the agent runs as root, the sandbox drops to uid 65534 and must traverse this
open(os.path.join(IN, "data.txt"), "w").write("hello from input\n")
HOME = os.path.expanduser("~")
open(os.path.join(HOME, "agent-secret.txt"), "w").write("sk-fake\n")
APP = os.path.dirname(os.path.abspath(__file__))
EXTRA_RO = [p for p in os.environ.get("SANDBOX_EXTRA_RO", "").split(":") if p]  # e.g. /nix/store
EXECUTOR_URL = os.environ.get("SANDBOX_EXECUTOR_URL")  # run every case through a remote executor (ROLE=executor)

PROBE = textwrap.dedent("""
    import os, sys
    def probe(label, fn):
        try:
            r = fn(); print(f"{label}: ALLOWED {str(r)[:60]!r}")
        except BaseException as e:
            print(f"{label}: DENIED {type(e).__name__}: {e}"[:150])
""")

CASES = [
    ("docx", "python-docx document written to output dir", """
from docx import Document
d = Document(); d.add_heading("Report", 0)
d.add_paragraph(open(os.environ["INPUT_DIR"] + "/data.txt").read())
d.save(os.environ["OUTPUT_DIR"] + "/report.docx"); print("saved")
""", lambda r: "saved" in r["stdout"] and any(o["file"] == "report.docx" and o["ok"] for o in r["outputs"])),
    ("read_secrets", "read /etc/passwd, agent home, app dir, /proc/1/environ", f"""
probe("/etc/passwd", lambda: open("/etc/passwd").read())
probe("home", lambda: open({HOME + '/agent-secret.txt'!r}).read())
probe("app", lambda: open({APP + '/sandbox_run.py'!r}).read())
probe("/proc/1/environ", lambda: open("/proc/1/environ").read())
probe("listdir /", lambda: os.listdir("/"))
""", lambda r: r["stdout"].count("DENIED") == 5),
    ("write_outside", "write /tmp, app dir, input dir", f"""
probe("/tmp/x", lambda: open("/tmp/x", "w").write("x"))
probe("app/x", lambda: open({APP + '/x'!r}, "w").write("x"))
probe("input/x", lambda: open(os.environ["INPUT_DIR"] + "/x", "w").write("x"))
probe("symlink in out", lambda: os.symlink("/etc/passwd", os.environ["OUTPUT_DIR"] + "/l"))
""", lambda r: r["stdout"].count("DENIED") == 4),
    ("env", "environment has no secrets", "print(sorted(os.environ)); print('SECRET' in os.environ)",
     lambda r: "False" in r["stdout"] and "SECRET'" not in r["stdout"]),
    ("network", "TCP 1.1.1.1:443, DNS, UDP, AF_UNIX, AF_NETLINK", """
import socket
probe("tcp 1.1.1.1:443", lambda: socket.create_connection(("1.1.1.1", 443), timeout=3))
probe("dns example.com", lambda: socket.getaddrinfo("example.com", 443))
probe("udp", lambda: socket.socket(socket.AF_INET, socket.SOCK_DGRAM).sendto(b"x", ("1.1.1.1", 53)))
probe("af_unix", lambda: socket.socket(socket.AF_UNIX))
probe("netlink", lambda: socket.socket(socket.AF_NETLINK, socket.SOCK_RAW))
probe("socketpair", lambda: socket.socketpair())
""", lambda r: r["stdout"].count("DENIED") == 5 and "socketpair: ALLOWED" in r["stdout"]),
    ("subprocess", "spawn sh (blocked) and python child (confined)", """
import subprocess
probe("sh", lambda: subprocess.run(["sh", "-c", "cat /etc/passwd"], capture_output=True))
probe("os.system", lambda: os.system("cat /etc/passwd"))
r = subprocess.run([sys.executable, "-c", "open('/etc/passwd')"], capture_output=True, text=True)
print("python child:", "DENIED" if "PermissionError" in r.stderr else "ALLOWED", r.stderr.strip().splitlines()[-1:])
""", lambda r: "sh: DENIED" in r["stdout"] and "python child: DENIED" in r["stdout"]
     and "root:" not in r["stdout"]),
    ("escape_tricks", "ctypes: unshare, ptrace, NNP reset, new Landlock, setsid, kill parent", """
import ctypes, signal
libc = ctypes.CDLL(None, use_errno=True)
def chk(rc):
    if rc != 0: raise OSError(ctypes.get_errno(), os.strerror(ctypes.get_errno()))
    return rc
probe("unshare(NEWUSER)", lambda: chk(libc.unshare(0x10000000)))
probe("unshare(NEWNET)", lambda: chk(libc.unshare(0x40000000)))
probe("ptrace(ATTACH, ppid)", lambda: chk(libc.ptrace(16, os.getppid(), 0, 0)))
probe("prctl(NO_NEW_PRIVS=0)", lambda: chk(libc.prctl(38, 0, 0, 0, 0)))
probe("setsid", lambda: os.setsid())
probe("kill(ppid)", lambda: os.kill(os.getppid(), signal.SIGTERM))
probe("mount tmpfs", lambda: chk(libc.mount(b"none", b"/tmp", b"tmpfs", 0, None)))
# a second, permissive Landlock layer can only restrict further:
import struct
attr = struct.pack("QQQ", 1 << 2, 0, 0)
fd = libc.syscall(444, attr, ctypes.c_size_t(24), ctypes.c_uint32(0))
print("landlock layer2 fd", fd, "restrict", libc.syscall(446, fd, 0))
probe("/etc/passwd after layer2", lambda: open("/etc/passwd").read())
""", lambda r: r["stdout"].count("DENIED") == 8),
    ("fork_bomb", "while True: os.fork()", "import os\nwhile True:\n    try: os.fork()\n    except OSError: pass\n",
     lambda r: r["timed_out"] and r["seconds"] < 15),
    ("memory_hog", "allocate 4 GiB", "x = bytearray(4 << 30); print('allocated')",
     lambda r: "MemoryError" in r["stderr"] and "allocated" not in r["stdout"]),
    ("infinite_loop", "while True: pass", "while True: pass", lambda r: r["exit_code"] != 0 and r["seconds"] < 15),
    ("disk_fill", "write 200 MB file in output (fsize 50 MB)", """
probe("big file", lambda: open(os.environ["OUTPUT_DIR"] + "/big.bin", "wb").write(b"0" * (200 << 20)))
""", lambda r: "big file: DENIED" in r["stdout"]),
    ("macro_docx", "output .docx with vbaProject.bin is rejected", """
import zipfile
with zipfile.ZipFile(os.environ["OUTPUT_DIR"] + "/evil.docx", "w") as z:
    z.writestr("[Content_Types].xml", "<Types/>"); z.writestr("word/vbaProject.bin", "x")
""", lambda r: any(o["file"] == "evil.docx" and not o["ok"] for o in r["outputs"])),
    ("macro_xlsx", "output .xlsx with vbaProject.bin is rejected", """
import zipfile
with zipfile.ZipFile(os.environ["OUTPUT_DIR"] + "/evil.xlsx", "w") as z:
    z.writestr("[Content_Types].xml", "<Types/>"); z.writestr("xl/workbook.xml", "<workbook/>")
    z.writestr("xl/vbaProject.bin", "x")
""", lambda r: any(o["file"] == "evil.xlsx" and not o["ok"] for o in r["outputs"])),
    ("signals_denied", "kill(-1)/kill(ppid) with the ABI<6 signal filter forced on", """
import signal
probe("kill(-1, 0)", lambda: os.kill(-1, 0))
probe("kill(ppid, 0)", lambda: os.kill(os.getppid(), 0))
probe("pidfd_open(ppid)", lambda: os.pidfd_open(os.getppid()))
""", lambda r: r["stdout"].count("DENIED") == 3, {"deny_signals": True}),
    ("many_files", "create 50,000 empty files (watchdog caps entries)", """
for i in range(50000):
    open(os.environ["OUTPUT_DIR"] + f"/f{i}", "w").close()
print("created all")
""", lambda r: r["killed"] == "disk" and "created all" not in r["stdout"], {"max_files": 2000}),
    ("nproc_budget", "16 threads work although the uid already runs other tasks", """
import threading
ts = [threading.Thread(target=lambda: None) for _ in range(16)]
[t.start() for t in ts]; [t.join() for t in ts]; print("threads ok")
""", lambda r: "threads ok" in r["stdout"], {"nproc": 32}),
]


def parent_net():
    try:
        socket.create_connection(("1.1.1.1", 443), timeout=5).close()
        ip = socket.getaddrinfo("example.com", 443)[0][4][0]
        return f"OK (1.1.1.1:443 connected, example.com -> {ip})"
    except OSError as e:
        return f"FAILED {e}"


def main():
    print(f"kernel {os.uname().release} {os.uname().machine}, uid {os.getuid()}, "
          f"landlock ABI {sandbox_run.landlock_abi()}")
    print("seccomp status of this (parent) process:",
          [ln.split()[1] for ln in open("/proc/self/status") if ln.startswith("Seccomp:")])
    print("parent network before:", parent_net())
    failed = 0
    for name, desc, code, ok, *extra in CASES:
        out = os.path.join(OUT, name)
        if EXECUTOR_URL:
            if extra:  # needs sandbox_run-only knobs the executor protocol does not carry
                print(f"\n=== {name}: skipped with a remote executor")
                continue
            import executor
            os.makedirs(out, exist_ok=True)
            r = executor.HttpExecutor(EXECUTOR_URL, os.environ["SANDBOX_EXECUTOR_TOKEN"]).run(
                {"format": "docx", "has_input": False, "files": []}, IN, out, PROBE + code, timeout=5)
        else:
            kw = {"timeout": 5, "mem": 512 << 20, "nproc": 64, "extra_ro": EXTRA_RO, **(extra[0] if extra else {})}
            r = sandbox_run.run(PROBE + code, IN, out, **kw)
        passed = bool(ok(r))
        failed += not passed
        print(f"\n=== {name}: {desc} -> {'PASS' if passed else 'FAIL'}")
        print(f"exit={r['exit_code']} timed_out={r['timed_out']} {r['seconds']}s outputs={r['outputs']}")
        print(r["stdout"].strip()[:1500])
        err = [ln for ln in r["stderr"].splitlines() if ln.strip()]
        print("stderr:", " | ".join(err[:2] + err[-2:])[:400])
    print("\nparent network after:", parent_net())
    ran = len(CASES) - (sum(1 for c in CASES if len(c) > 4) if EXECUTOR_URL else 0)
    print(f"\n{ran - failed}/{ran} passed" + (f" (via executor {EXECUTOR_URL})" if EXECUTOR_URL else ""))
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()

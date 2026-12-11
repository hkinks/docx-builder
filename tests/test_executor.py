"""Remote executor protocol (token and ACA dynamic sessions modes) and per-run cgroup limits."""
import os, threading, urllib.parse

import pytest

import executor
import sandbox_run
from agent_server import serve
from conftest import free_port


class StubExecutor:
    """Stands in for LocalExecutor behind the executor HTTP handler; records what it was asked to run."""
    cfg = {}

    def __init__(self):
        self.seen = []

    def run(self, view, in_dir, out_dir, code, timeout=None, cap=0):
        self.seen.append((view, sorted(os.listdir(in_dir)), code))
        if os.path.exists(os.path.join(out_dir, "stale.txt")):
            os.remove(os.path.join(out_dir, "stale.txt"))  # the script deleted a file: the worker must see that
        with open(os.path.join(out_dir, "output.docx"), "wb") as f:
            f.write(b"PK-fake")
        return {"exit_code": 0, "stdout": "ran", "stderr": "", "timed_out": False, "truncated": False, "outputs": []}


@pytest.fixture
def stub_server():
    stub, paths = StubExecutor(), []
    handler = executor.make_handler(stub, "exec-tok", 1 << 20)

    class Recording(handler):
        def do_POST(self):
            paths.append((self.path, self.headers.get("authorization"), self.headers.get("x-executor-token")))
            return super().do_POST()
    port = free_port()
    httpd = serve(Recording, "127.0.0.1", port)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{port}", stub, paths
    httpd.shutdown()


def _dirs(tmp_path):
    i, o = tmp_path / "in", tmp_path / "out"
    i.mkdir(); o.mkdir()
    (i / "input.docx").write_bytes(b"in")
    (o / "stale.txt").write_bytes(b"old")
    return str(i), str(o)


VIEW = {"format": "docx", "has_input": True, "files": [{"name": "a.docx", "stored": "input.docx"}], "job_id": "j" * 32}


def test_token_mode(stub_server, tmp_path):
    url, stub, paths = stub_server
    i, o = _dirs(tmp_path)
    r = executor.HttpExecutor(url, "exec-tok").run(VIEW, i, o, "print(1)", timeout=5)
    assert r["stdout"] == "ran" and stub.seen[0][1] == ["input.docx"]
    assert sorted(os.listdir(o)) == ["output.docx"]  # out/ mirrors the executor's out/, deletions too
    assert paths[0] == ("/run", "Bearer exec-tok", None)
    with pytest.raises(RuntimeError, match="401"):
        executor.HttpExecutor(url, "wrong").run(VIEW, i, o, "print(1)")


def test_aca_sessions_mode(stub_server, tmp_path):
    url, stub, paths = stub_server

    class Cred:
        def get_token(self, scope):
            assert scope == "https://dynamicsessions.io/.default"
            return type("T", (), {"token": "aad-token"})()
    i, o = _dirs(tmp_path)
    executor.HttpExecutor(url, "exec-tok", mode="aca-sessions", credential=Cred()).run(VIEW, i, o, "print(1)")
    path, auth, xtok = paths[0]
    assert urllib.parse.urlsplit(path).path == "/run"
    assert urllib.parse.parse_qs(urllib.parse.urlsplit(path).query) == {"identifier": ["j" * 32]}  # session per job
    assert auth == "Bearer aad-token" and xtok == "exec-tok"


def test_executor_rejects_unsafe_names(stub_server, tmp_path):
    url, _, _ = stub_server
    i, o = _dirs(tmp_path)
    bad = {**VIEW, "files": [{"name": "x", "stored": "../etc/passwd"}]}
    with pytest.raises(RuntimeError, match="400"):
        executor.HttpExecutor(url, "exec-tok").run(bad, i, o, "print(1)")
    with pytest.raises(ValueError):
        executor.unpack_dir(str(tmp_path / "u"), {"../escape": ""})


@pytest.mark.skipif(os.environ.get("SANDBOX_CGROUP_DELEGATED") != "1",
                    reason="needs a delegated cgroup: systemd-run --user --scope -p Delegate=yes "
                           "env SANDBOX_CGROUP_DELEGATED=1 pytest tests/test_executor.py")
def test_cgroup_pids_limit(tmp_path):
    """pids.max caps the run's whole tree in absolute terms (RLIMIT_NPROC cannot: it counts per uid)."""
    me = "/sys/fs/cgroup" + open("/proc/self/cgroup").read().strip().split("::")[1]
    srv, sbx = os.path.join(me, "srv"), os.path.join(me, "sbx")
    for d in (srv, sbx):
        os.makedirs(d, exist_ok=True)
    with open(os.path.join(srv, "cgroup.procs"), "w") as f:  # no processes in a cgroup with children
        f.write(str(os.getpid()))
    for d in (me, sbx):
        with open(os.path.join(d, "cgroup.subtree_control"), "w") as f:
            f.write("+memory +pids")
    code = ("import threading, time\nn = 0\ntry:\n    while True:\n"
            "        threading.Thread(target=time.sleep, args=(5,), daemon=True).start(); n += 1\n"
            "except RuntimeError:\n    print('threads', n)\n")
    r = sandbox_run.run(code, str(tmp_path), str(tmp_path / "out"), timeout=10, nproc=20, cgroup_parent=sbx,
                        extra_ro=[p for p in os.environ.get("SANDBOX_EXTRA_RO", "").split(":") if p])
    assert r["stdout"].startswith("threads ") and int(r["stdout"].split()[1]) < 20, r
    assert not [d for d in os.listdir(sbx) if d.startswith("sbx-")]  # per-run cgroup removed

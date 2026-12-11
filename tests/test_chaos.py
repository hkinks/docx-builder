"""Process-level tests: crash recovery, graceful drain, multi-replica reclaim, split executor.

These run agent_server.py as real processes with the real sandbox (on hosts whose Python lives outside the
default read-only paths, e.g. NixOS, export SANDBOX_EXTRA_RO=/nix/store first).
"""
import os, signal, time

import pytest

from conftest import free_port, scenario_instruction

MINUTES = scenario_instruction("create_minutes")  # 2 run_python steps + final answer = 3 LLM turns


def turns(log):
    return len(open(log).read().splitlines()) if os.path.exists(log) else 0


def _submit(srv, instruction=MINUTES):
    code, body = srv.call("/jobs", "POST", {"instruction": instruction})
    assert code == 202, body
    return body["id"]


def _wait_steps(srv, jid, n, timeout=60):
    return srv.wait_job(jid, timeout=timeout, pred=lambda j: len(j["steps"]) >= n and j["status"] == "running")


def test_kill9_then_restart_resumes(server_factory, tmp_path):
    log = str(tmp_path / "turns.log")
    env = {"DATA_DIR": str(tmp_path / "data"), "MOCK_DELAY": "1.5", "MOCK_LOG": log, "LEASE_S": "5"}
    srv = server_factory(env)
    jid = _submit(srv)
    _wait_steps(srv, jid, 1)
    srv.kill(signal.SIGKILL)
    paid = turns(log)
    srv2 = server_factory(env, port=srv.port)
    job = srv2.wait_job(jid)
    assert job["status"] == "done", job
    assert job["attempt"] == 2 and len(job["steps"]) == 3
    # at most the one turn in flight at the kill is paid twice; completed turns are never repeated
    assert turns(log) <= 3 + 1 and paid >= 1
    code, raw = srv2.call(f"/jobs/{jid}/result")
    assert code == 200 and raw[:2] == b"PK"
    assert not [d for d in os.listdir(tmp_path / "data" / "work") if d.startswith(("job-", "sbx-"))]


def test_sigterm_drains_then_resumes(server_factory, tmp_path):
    log = str(tmp_path / "turns.log")
    env = {"DATA_DIR": str(tmp_path / "data"), "MOCK_DELAY": "1.5", "MOCK_LOG": log, "SHUTDOWN_GRACE_S": "20"}
    srv = server_factory(env)
    jid = _submit(srv)
    _wait_steps(srv, jid, 1)
    t0 = time.time()
    assert srv.kill(signal.SIGTERM) == 0 and time.time() - t0 < 20
    assert '"event": "drained", "clean": true' in srv.output()
    srv2 = server_factory(env, port=srv.port)
    job = srv2.wait_job(jid)
    assert job["status"] == "done" and job["attempt"] == 2
    assert turns(log) == 3  # drain checkpoints the paid turn; resume does not ask again


def _replicas(server_factory, tmp_path, backend_env):
    log = str(tmp_path / "turns.log")
    common = {"MOCK_DELAY": "1.5", "MOCK_LOG": log, "LEASE_S": "4", "DATA_DIR": str(tmp_path / "data"), **backend_env}
    api = server_factory({**common, "ROLE": "api"})
    workers = [server_factory({**common, "ROLE": "worker", "DATA_DIR": str(tmp_path / f"w{i}")}) for i in range(2)]
    return api, workers, log


def _kill_owner_and_finish(api, workers):
    jid = _submit(api)
    _wait_steps(api, jid, 1)
    wid = api.owner_lookup(jid)  # worker ids are "<host>-<pid>-<rand>-<thread>"
    owner = [w for w in workers if f"-{w.proc.pid}-" in wid]
    assert len(owner) == 1, (wid, [w.proc.pid for w in workers])
    owner[0].kill(signal.SIGKILL)
    job = api.wait_job(jid, timeout=90)
    assert job["status"] == "done" and job["attempt"] == 2, job
    code, raw = api.call(f"/jobs/{jid}/result")
    assert code == 200 and raw[:2] == b"PK"


@pytest.fixture
def store_reader():
    """Reads the internal job document (worker id) straight from the backend, like an operator would."""
    readers = {}

    def make(backend_env, data_dir):
        old = {k: os.environ.get(k) for k in backend_env}
        os.environ.update(backend_env)
        try:
            import jobs
            store, _, _ = jobs.from_env(data_dir)
        finally:
            for k, v in old.items():
                os.environ.pop(k) if v is None else os.environ.__setitem__(k, v)
        readers["store"] = store
        return lambda jid: (store.get(jid) or {}).get("worker") or ""
    return make


@pytest.mark.parametrize("backend", ["redis", "azure"])
def test_multi_replica_reclaim(server_factory, tmp_path, store_reader, backend, request):
    blob_dir = str(tmp_path / "shared-blobs")
    if backend == "redis":
        prefix = f"chaos{free_port()}"
        env = {"BACKEND": "redis", "REDIS_URL": request.getfixturevalue("redis_url"), "REDIS_PREFIX": prefix,
               "BLOB_DIR": blob_dir}
    else:
        env = {"BACKEND": "azure", "AZURE_STORAGE_CONNECTION_STRING": request.getfixturevalue("azure_conn"),
               "AZURE_NAME": f"chaos{free_port()}"}
    api, workers, log = _replicas(server_factory, tmp_path, env)
    api.owner_lookup = store_reader(env, str(tmp_path / "reader"))
    _kill_owner_and_finish(api, workers)
    assert turns(log) <= 3 + 1


def test_split_executor(server_factory, tmp_path):
    token = "exec-secret"
    ex = server_factory({"ROLE": "executor", "EXECUTOR_TOKEN": token, "DATA_DIR": str(tmp_path / "ex"),
                         "API_TOKEN": ""})
    srv = server_factory({"DATA_DIR": str(tmp_path / "data"), "EXECUTOR_URL": ex.url, "EXECUTOR_TOKEN": token})
    job = srv.wait_job(_submit(srv, scenario_instruction("create_memo")))
    assert job["status"] == "done", job
    assert srv.call(f"/jobs/{job['id']}/result")[1][:2] == b"PK"
    assert ex.call("/run", "POST", {"code": "print(1)"}, token="wrong")[0] == 401

    import executor
    remote = executor.HttpExecutor(ex.url, token)
    in_dir, out_dir = tmp_path / "in", tmp_path / "out"
    in_dir.mkdir(); out_dir.mkdir()
    probe = ("import os, socket\n"
             "for name, fn in [('passwd', lambda: open('/etc/passwd').read()),\n"
             "                 ('net', lambda: socket.create_connection(('1.1.1.1', 443), 2)),\n"
             "                 ('env', lambda: os.environ['EXECUTOR_TOKEN'])]:\n"
             "    try: fn(); print(name, 'ALLOWED')\n"
             "    except Exception as e: print(name, 'DENIED', type(e).__name__)\n"
             "open(OUTPUT_FILE, 'w').write('x')\n")
    r = remote.run({"format": "docx", "has_input": False, "files": []}, str(in_dir), str(out_dir), probe, timeout=20)
    assert r["stdout"].count("DENIED") == 3, r
    assert (out_dir / "output.docx").read_bytes() == b"x"  # outputs travel back to the worker

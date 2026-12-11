"""Shared pytest fixtures: backend services (redis-server, Azurite) and server processes.

redis-server / azurite are started from PATH when present (e.g. `nix-shell -p redis azurite`), or reused
from REDIS_URL / AZURE_STORAGE_CONNECTION_STRING; tests needing them are skipped otherwise.
"""
import json, os, shutil, socket, subprocess, sys, tempfile, time, urllib.request

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "tests"))
AZURITE_KEY = "Eby8vdM02xNOcqFlqUwJPLlmEtlCDXJ1OUzFT50uSRZ6IFsuFq2UVErCz4I6tq/K1SZFPTOtr/KBHBeksoGMGw=="


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def wait_port(port, timeout=20):
    end = time.time() + timeout
    while time.time() < end:
        try:
            socket.create_connection(("127.0.0.1", port), 0.5).close()
            return
        except OSError:
            time.sleep(0.1)
    raise TimeoutError(f"port {port} did not open")


@pytest.fixture(scope="session")
def redis_url():
    if os.environ.get("REDIS_URL"):
        yield os.environ["REDIS_URL"]
        return
    if not shutil.which("redis-server"):
        pytest.skip("redis-server not on PATH and REDIS_URL not set")
    port = free_port()
    p = subprocess.Popen(["redis-server", "--port", str(port), "--save", "", "--appendonly", "no"],
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    wait_port(port)
    yield f"redis://127.0.0.1:{port}/0"
    p.terminate(); p.wait(10)


@pytest.fixture(scope="session")
def azure_conn():
    if os.environ.get("AZURE_STORAGE_CONNECTION_STRING"):
        yield os.environ["AZURE_STORAGE_CONNECTION_STRING"]
        return
    if not shutil.which("azurite"):
        pytest.skip("azurite not on PATH and AZURE_STORAGE_CONNECTION_STRING not set")
    bp, qp, tp = free_port(), free_port(), free_port()
    loc = tempfile.mkdtemp(prefix="azurite-")
    p = subprocess.Popen(["azurite", "--silent", "--location", loc, "--blobPort", str(bp), "--queuePort", str(qp),
                          "--tablePort", str(tp), "--skipApiVersionCheck", "--loose"],
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    wait_port(bp); wait_port(qp)
    yield (f"DefaultEndpointsProtocol=http;AccountName=devstoreaccount1;AccountKey={AZURITE_KEY};"
           f"BlobEndpoint=http://127.0.0.1:{bp}/devstoreaccount1;QueueEndpoint=http://127.0.0.1:{qp}/devstoreaccount1;")
    p.terminate(); p.wait(10)
    shutil.rmtree(loc, ignore_errors=True)


class Server:
    """agent_server.py as a real process (for crash, drain and multi-replica tests)."""
    def __init__(self, env, port=None):
        self.port = port or free_port()
        self.env = {**os.environ, "ENV_FILE": "/nonexistent", "PORT": str(self.port), "LLM_PROVIDER": "mock",
                    "API_TOKEN": "t", **env}
        self.log = tempfile.NamedTemporaryFile(prefix="server-", suffix=".log", delete=False)
        self.proc = subprocess.Popen([sys.executable, os.path.join(ROOT, "agent_server.py")], env=self.env,
                                     stdout=self.log, stderr=subprocess.STDOUT, cwd=ROOT)
        wait_port(self.port)

    @property
    def url(self):
        return f"http://127.0.0.1:{self.port}"

    def call(self, path, method="GET", body=None, token="t"):
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(self.url + path, data, method=method,
                                     headers={"authorization": f"Bearer {token}", "content-type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                raw = r.read()
                return r.status, (json.loads(raw) if r.headers.get_content_type() == "application/json" else raw)
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read() or b"{}")

    def wait_job(self, jid, statuses=("done", "failed", "dead", "cancelled"), timeout=120, pred=None):
        end = time.time() + timeout
        while time.time() < end:
            code, job = self.call(f"/jobs/{jid}")
            if code == 200 and (job["status"] in statuses or (pred and pred(job))):
                return job
            time.sleep(0.2)
        raise TimeoutError(f"job {jid} stuck: {job}")

    def kill(self, sig=9):
        self.proc.send_signal(sig)
        return self.proc.wait(60)

    def output(self):
        with open(self.log.name) as f:
            return f.read()


@pytest.fixture
def server_factory():
    servers = []

    def make(env, port=None):
        s = Server(env, port)
        servers.append(s)
        return s
    yield make
    for s in servers:
        if s.proc.poll() is None:
            s.kill()


def scenario_instruction(sid):
    with open(os.path.join(ROOT, "tests", "scenarios", sid + ".json")) as f:
        return json.load(f)["instruction"]

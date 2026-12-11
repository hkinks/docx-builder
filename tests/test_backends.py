"""Contract tests for JobStore / BlobStore / Queue, run against every backend (local, redis, azure)."""
import time, uuid

import pytest

from jobs import Conflict, LeaseLost
from jobs.local import FileJobStore, LocalBlobStore, MemoryQueue


@pytest.fixture(params=["local", "redis", "azure"])
def backend(request, tmp_path):
    prefix = "t" + uuid.uuid4().hex[:8]
    if request.param == "local":
        return FileJobStore(str(tmp_path / "state")), LocalBlobStore(str(tmp_path / "blobs")), MemoryQueue()
    if request.param == "redis":
        url = request.getfixturevalue("redis_url")
        from jobs.redis_backend import RedisJobStore, RedisQueue, client_from_env
        r = client_from_env(url)
        return RedisJobStore(r, prefix), LocalBlobStore(str(tmp_path / "blobs")), RedisQueue(r, prefix)
    conn = request.getfixturevalue("azure_conn")
    from jobs.azure_backend import AzureBlobStore, AzureJobStore, AzureQueue, service_clients
    qsc, bsc = service_clients(conn)
    blobs = AzureBlobStore(bsc, prefix)
    return AzureJobStore(blobs), blobs, AzureQueue(qsc, prefix)


def job(jid, client="a", status="queued"):
    return {"id": jid, "client": client, "status": status, "created": time.time(), "version": 0, "steps": []}


def test_store_cas(backend):
    store, _, _ = backend
    store.create(job("j1"))
    assert store.get("j1")["status"] == "queued" and store.get("nope") is None
    new = store.update("j1", {"status": "running", "worker": "w1"}, expect={"status": "queued"})
    assert new["version"] == 1 and new["worker"] == "w1"
    with pytest.raises(Conflict):
        store.update("j1", {"status": "done"}, expect={"worker": "w2"})
    with pytest.raises(Conflict):
        store.update("j1", {"status": "done"}, expect={"version": 0})
    with pytest.raises(KeyError):
        store.update("missing", {"status": "done"})
    assert store.count_active("a") == 1
    store.update("j1", {"status": "done"}, expect={"status": ("running", "queued")})
    assert store.count_active("a") == 0
    assert [j["id"] for j in store.list(status="done", client="a")] == ["j1"]
    store.delete("j1")
    assert store.get("j1") is None


def test_store_slots_and_leader(backend):
    store, _, _ = backend
    now = time.time()
    assert store.claim_slot("a", "j1", now + 60, 2) and store.claim_slot("a", "j2", now + 60, 2)
    assert not store.claim_slot("a", "j3", now + 60, 2)
    assert store.claim_slot("a", "j1", now + 90, 2)  # re-claim (extend) is always allowed
    assert store.claim_slot("b", "j9", now + 60, 2)  # other client unaffected
    store.release_slot("a", "j2")
    assert store.claim_slot("a", "j3", now + 60, 2)
    assert store.claim_slot("c", "old", now - 1, 1) and store.claim_slot("c", "new", now + 60, 1)  # expired slot frees
    assert store.acquire_leader("jan", "n1", 30) and store.acquire_leader("jan", "n1", 30)
    assert not store.acquire_leader("jan", "n2", 30)


def test_blobs(backend, tmp_path):
    _, blobs, _ = backend
    blobs.put_bytes("jobs/x/in/input.docx", b"abc")
    assert blobs.get_bytes("jobs/x/in/input.docx") == b"abc" and blobs.get_bytes("jobs/x/none") is None
    d = tmp_path / "out"; d.mkdir(); (d / "a.txt").write_bytes(b"1"); (d / "sub").mkdir(); (d / "sub" / "b").write_bytes(b"2")
    blobs.put_dir("jobs/x/out/", str(d))
    assert blobs.list("jobs/x/out/") == ["jobs/x/out/a.txt", "jobs/x/out/sub/b"]
    (d / "a.txt").unlink()
    blobs.put_dir("jobs/x/out/", str(d))
    assert blobs.list("jobs/x/out/") == ["jobs/x/out/sub/b"]
    back = tmp_path / "back"; back.mkdir()
    blobs.get_dir("jobs/x/out/", str(back))
    assert (back / "sub" / "b").read_bytes() == b"2"
    blobs.delete_prefix("jobs/x/")
    assert blobs.list("jobs/x/") == []


def test_queue_lease_ack_nack(backend):
    _, _, q = backend
    q.enqueue("j1", "a", 1)
    q.enqueue("j0", "a", 0)
    first = q.lease("w1", 30, wait_s=2)
    assert first.job_id == "j0"  # priority 0 first
    second = q.lease("w1", 30, wait_s=2)
    assert second.job_id == "j1" and q.lease("w1", 30, wait_s=0.2) is None
    q.extend(second, 30)
    q.ack(first)
    q.nack(second, delay_s=1)
    assert q.lease("w1", 30, wait_s=0.1) is None  # delayed
    again = q.lease("w1", 30, wait_s=4)
    assert again and again.job_id == "j1"
    q.dead_letter(again, "boom")
    assert any(d["job_id"] == "j1" for d in q.dead())
    assert q.depth() == 0


def test_queue_lease_expiry_redelivers(backend):
    _, _, q = backend
    q.enqueue("j1", "a", 1)
    lease = q.lease("w1", 1, wait_s=2)
    assert lease.job_id == "j1"
    time.sleep(1.6)
    again = q.lease("w2", 1, wait_s=3)
    assert again and again.job_id == "j1"  # redelivered to another worker
    with pytest.raises(LeaseLost):
        q.extend(lease, 30)  # the first worker lost it
    q.nack(lease, delay_s=0)  # stale nack must not disturb w2's lease or enqueue a duplicate
    q.ack(lease)  # stale ack must not delete w2's active entry
    assert q.depth() == 0
    q.extend(again, 30)
    q.ack(again)


def test_memory_queue_round_robin():
    q = MemoryQueue()
    for i in range(4):
        q.enqueue(f"a{i}", "a", 1)
    q.enqueue("b0", "b", 1); q.enqueue("b1", "b", 1)
    order = [q.lease("w", 30, 0).job_id for _ in range(6)]
    assert order == ["a0", "b0", "a1", "b1", "a2", "a3"]


def test_file_store_survives_restart(tmp_path):
    s = FileJobStore(str(tmp_path))
    s.create(job("j1"))
    s.update("j1", {"status": "running"})
    assert FileJobStore(str(tmp_path)).get("j1")["status"] == "running"

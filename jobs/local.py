"""Single-process backends: JSON files for job state, a directory for blobs, an in-memory fair queue.

Job state survives restarts (DATA_DIR/state); the queue does not (`durable = False`): on startup the
server re-enqueues queued/running jobs from the store. Only one process may use one DATA_DIR.
"""
import collections, heapq, itertools, json, os, shutil, threading, time, uuid

from .base import TERMINAL, BlobStore, JobStore, Lease, LeaseLost, Queue, apply_patch, check_expect


def _atomic_write(path, data):
    tmp = f"{path}.{uuid.uuid4().hex[:8]}.tmp"
    with open(tmp, "wb") as f:
        f.write(data)
    os.replace(tmp, path)


class FileJobStore(JobStore):
    def __init__(self, root):
        self.dir = os.path.join(root, "jobs")
        os.makedirs(self.dir, exist_ok=True)
        self.lock = threading.RLock()
        self.jobs, self.slots, self.leaders = {}, collections.defaultdict(dict), {}
        for f in os.listdir(self.dir):
            if f.endswith(".json"):
                try:
                    with open(os.path.join(self.dir, f)) as fh:
                        job = json.load(fh)
                    self.jobs[job["id"]] = job
                except (OSError, ValueError, KeyError):
                    continue

    def _save(self, job):
        _atomic_write(os.path.join(self.dir, job["id"] + ".json"), json.dumps(job).encode())

    def create(self, job):
        with self.lock:
            self.jobs[job["id"]] = job
            self._save(job)

    def get(self, jid):
        with self.lock:
            job = self.jobs.get(jid)
            return json.loads(json.dumps(job)) if job else None  # deep copy

    def update(self, jid, patch, expect=None):
        with self.lock:
            if jid not in self.jobs:
                raise KeyError(jid)
            check_expect(self.jobs[jid], expect)
            self.jobs[jid] = apply_patch(self.jobs[jid], patch)
            self._save(self.jobs[jid])
            return json.loads(json.dumps(self.jobs[jid]))

    def list(self, status=None, tenant=None):
        with self.lock:
            return [json.loads(json.dumps(j)) for j in self.jobs.values()
                    if (status is None or j["status"] == status) and (tenant is None or j.get("tenant") == tenant)]

    def delete(self, jid):
        with self.lock:
            self.jobs.pop(jid, None)
            try:
                os.remove(os.path.join(self.dir, jid + ".json"))
            except FileNotFoundError:
                pass

    def count_active(self, tenant):
        with self.lock:
            return sum(1 for j in self.jobs.values() if j.get("tenant") == tenant and j["status"] not in TERMINAL)

    def claim_slot(self, tenant, jid, until, cap):
        with self.lock:
            slots = self.slots[tenant]
            now = time.time()
            for k in [k for k, t in slots.items() if t < now]:
                del slots[k]
            if jid not in slots and len(slots) >= cap:
                return False
            slots[jid] = until
            return True

    def release_slot(self, tenant, jid):
        with self.lock:
            self.slots[tenant].pop(jid, None)

    def acquire_leader(self, name, holder, ttl_s):
        with self.lock:
            cur = self.leaders.get(name)
            if cur and cur[0] != holder and cur[1] > time.time():
                return False
            self.leaders[name] = (holder, time.time() + ttl_s)
            return True


class LocalBlobStore(BlobStore):
    def __init__(self, root):
        self.root = os.path.realpath(root)
        os.makedirs(self.root, exist_ok=True)

    def path(self, key):
        parts = key.split("/")
        if not key or key.startswith("/") or ".." in parts or "" in parts[:-1]:
            raise ValueError(f"bad blob key {key!r}")
        return os.path.join(self.root, *parts)

    def put_bytes(self, key, data):
        p = self.path(key)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        _atomic_write(p, data)

    def put_file(self, key, path):
        p = self.path(key)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        tmp = f"{p}.{uuid.uuid4().hex[:8]}.tmp"
        shutil.copyfile(path, tmp)
        os.replace(tmp, p)

    def get_bytes(self, key):
        try:
            with open(self.path(key), "rb") as f:
                return f.read()
        except FileNotFoundError:
            return None

    def get_to_file(self, key, path):
        try:
            shutil.copyfile(self.path(key), path)
            return True
        except FileNotFoundError:
            return False

    def list(self, prefix):
        base = self.path(prefix.rstrip("/")) if prefix.rstrip("/") else self.root
        if os.path.isfile(base):
            return [prefix]
        keys = []
        for root, _, files in os.walk(base):
            keys += [os.path.relpath(os.path.join(root, f), self.root).replace(os.sep, "/")
                     for f in files if not f.endswith(".tmp")]
        return sorted(k for k in keys if k.startswith(prefix))

    def delete_prefix(self, prefix):
        p = self.path(prefix.rstrip("/"))
        if os.path.isdir(p):
            shutil.rmtree(p, ignore_errors=True)
        elif os.path.exists(p):
            os.remove(p)


class MemoryQueue(Queue):
    """Priority classes (0 before 1), round-robin across tenants inside a class, leases with expiry."""
    durable = False

    def __init__(self):
        self.cond = threading.Condition()
        self.ready = {0: collections.OrderedDict(), 1: collections.OrderedDict()}  # tenant -> deque
        self.delayed, self.leased, self._dead = [], {}, []
        self.seq = itertools.count()

    def _push(self, item):
        self.ready[item["priority"]].setdefault(item["tenant"], collections.deque()).append(item)

    def enqueue(self, job_id, tenant="default", priority=1, delay_s=0):
        item = {"job_id": job_id, "tenant": tenant, "priority": 0 if priority == 0 else 1}
        with self.cond:
            if delay_s > 0:
                heapq.heappush(self.delayed, (time.monotonic() + delay_s, next(self.seq), item))
            else:
                self._push(item)
            self.cond.notify()

    def _promote(self):
        now = time.monotonic()
        while self.delayed and self.delayed[0][0] <= now:
            self._push(heapq.heappop(self.delayed)[2])
        for receipt in [r for r, (_, exp) in self.leased.items() if exp <= now]:
            self._push(self.leased.pop(receipt)[0])  # lease expired: redeliver

    def _pop(self):
        for prio in (0, 1):
            tenants = self.ready[prio]
            if tenants:
                tenant, items = next(iter(tenants.items()))
                item = items.popleft()
                if items:
                    tenants.move_to_end(tenant)  # round-robin: this tenant goes to the back
                else:
                    del tenants[tenant]
                return item
        return None

    def lease(self, worker_id, lease_s, wait_s=1.0):
        end = time.monotonic() + wait_s
        with self.cond:
            while True:
                self._promote()
                item = self._pop()
                if item:
                    receipt = uuid.uuid4().hex
                    self.leased[receipt] = (item, time.monotonic() + lease_s)
                    return Lease(item["job_id"], receipt, item["tenant"], item["priority"])
                left = end - time.monotonic()
                if left <= 0:
                    return None
                self.cond.wait(min(left, 0.2))

    def extend(self, lease, lease_s):
        with self.cond:
            if lease.receipt not in self.leased:
                raise LeaseLost(lease.job_id)
            self.leased[lease.receipt] = (self.leased[lease.receipt][0], time.monotonic() + lease_s)

    def ack(self, lease):
        with self.cond:
            self.leased.pop(lease.receipt, None)

    def nack(self, lease, delay_s=0):
        with self.cond:
            item = self.leased.pop(lease.receipt, None)
        if item:
            self.enqueue(item[0]["job_id"], item[0]["tenant"], item[0]["priority"], delay_s)

    def dead_letter(self, lease, reason):
        with self.cond:
            item = self.leased.pop(lease.receipt, None)
            self._dead.append({"job_id": lease.job_id, "tenant": lease.tenant, "reason": reason})
            return item

    def depth(self):
        with self.cond:
            return sum(len(d) for c in self.ready.values() for d in c.values()) + len(self.delayed)

    def dead(self):
        with self.cond:
            return list(self._dead)

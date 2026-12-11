"""Redis backends (optional dependency `redis`): Streams queue with leases, JSON job store with CAS.

Queue: one stream per priority class, one consumer group. A lease is a pending entry owned by a
consumer; extending it resets its idle time (only if we still own it, checked atomically in Lua).
Entries idle longer than the lease are reclaimed by any worker with XAUTOCLAIM. Delays use a ZSET.
Blobs are not stored in Redis: use LocalBlobStore on a shared volume (BLOB_DIR) or the Azure backend.
"""
import json, time

import redis

from .base import TERMINAL, JobStore, Lease, LeaseLost, Queue, apply_patch, check_expect

GROUP = "workers"
EXTEND_LUA = """
local p = redis.call('XPENDING', KEYS[1], ARGV[1], ARGV[3], ARGV[3], 1)
if #p == 0 or p[1][2] ~= ARGV[2] then return 0 end
redis.call('XCLAIM', KEYS[1], ARGV[1], ARGV[2], 0, ARGV[3], 'JUSTID')
return 1
"""
REMOVE_LUA = """
local p = redis.call('XPENDING', KEYS[1], ARGV[1], ARGV[3], ARGV[3], 1)
if #p == 0 or p[1][2] ~= ARGV[2] then return 0 end
redis.call('XACK', KEYS[1], ARGV[1], ARGV[3])
redis.call('XDEL', KEYS[1], ARGV[3])
return 1
"""
SLOT_LUA = """
redis.call('ZREMRANGEBYSCORE', KEYS[1], '-inf', ARGV[1])
if redis.call('ZSCORE', KEYS[1], ARGV[2]) then
  redis.call('ZADD', KEYS[1], ARGV[3], ARGV[2]) return 1 end
if redis.call('ZCARD', KEYS[1]) >= tonumber(ARGV[4]) then return 0 end
redis.call('ZADD', KEYS[1], ARGV[3], ARGV[2])
redis.call('PEXPIRE', KEYS[1], 86400000)
return 1
"""


def client_from_env(url):
    return redis.Redis.from_url(url, decode_responses=True, health_check_interval=30)


class RedisQueue(Queue):
    durable = True

    def __init__(self, r, prefix="docx"):
        self.r, self.p = r, prefix
        self.streams = [f"{prefix}:q:p0", f"{prefix}:q:p1"]
        self.delayed, self.dead_key = f"{prefix}:q:delayed", f"{prefix}:q:dead"
        for s in self.streams:
            try:
                self.r.xgroup_create(s, GROUP, id="0", mkstream=True)
            except redis.ResponseError as e:
                if "BUSYGROUP" not in str(e):
                    raise
        self._extend = self.r.register_script(EXTEND_LUA)
        self._remove_script = self.r.register_script(REMOVE_LUA)

    def enqueue(self, job_id, client="default", priority=1, delay_s=0):
        item = {"job_id": job_id, "client": client, "priority": str(0 if priority == 0 else 1)}
        if delay_s > 0:
            self.r.zadd(self.delayed, {json.dumps(item, sort_keys=True): time.time() + delay_s})
        else:
            self.r.xadd(self.streams[int(item["priority"])], item)

    def _promote(self):
        for member in self.r.zrangebyscore(self.delayed, "-inf", time.time(), start=0, num=50):
            if self.r.zrem(self.delayed, member):  # only one worker wins each member
                item = json.loads(member)
                self.r.xadd(self.streams[int(item["priority"])], item)

    @staticmethod
    def _lease_from(stream, msg, worker_id):
        msg_id, fields = msg
        return Lease(fields["job_id"], (stream, msg_id, worker_id), fields.get("client", "default"),
                     int(fields.get("priority", 1)))

    def _reclaim(self, worker_id, lease_s):
        for s in self.streams:
            _, msgs, *_ = self.r.xautoclaim(s, GROUP, worker_id, min_idle_time=int(lease_s * 1000), count=1)
            msgs = [m for m in msgs if m and m[1]]
            if msgs:
                return self._lease_from(s, msgs[0], worker_id)
        return None

    def _read(self, worker_id, block_ms):
        for i, s in enumerate(self.streams):  # p0 first without blocking, then block briefly on p1
            resp = self.r.xreadgroup(GROUP, worker_id, {s: ">"}, count=1,
                                     block=block_ms if i == len(self.streams) - 1 else None)
            if resp:
                return self._lease_from(s, resp[0][1][0], worker_id)
        return None

    def lease(self, worker_id, lease_s, wait_s=1.0):
        end = time.monotonic() + wait_s
        while True:  # short blocking slices, so delayed and expired entries are noticed in time
            self._promote()
            got = self._reclaim(worker_id, lease_s) or self._read(worker_id, int(min(0.5, wait_s) * 1000) or 1)
            if got or time.monotonic() >= end:
                return got

    def extend(self, lease, lease_s):
        stream, msg_id, worker_id = lease.receipt
        if not self._extend(keys=[stream], args=[GROUP, worker_id, msg_id]):
            raise LeaseLost(lease.job_id)

    def _remove(self, lease):
        stream, msg_id, worker_id = lease.receipt
        return bool(self._remove_script(keys=[stream], args=[GROUP, worker_id, msg_id]))

    def ack(self, lease):
        self._remove(lease)

    def nack(self, lease, delay_s=0):
        if self._remove(lease):
            self.enqueue(lease.job_id, lease.client, lease.priority, delay_s)

    def dead_letter(self, lease, reason):
        if self._remove(lease):
            self.r.lpush(self.dead_key, json.dumps({"job_id": lease.job_id, "client": lease.client, "reason": reason}))

    def depth(self):
        n = self.r.zcard(self.delayed)
        for s in self.streams:
            n += self.r.xlen(s) - (self.r.xpending(s, GROUP) or {}).get("pending", 0)
        return n

    def dead(self):
        return [json.loads(x) for x in self.r.lrange(self.dead_key, 0, 999)]

    def ping(self):
        return bool(self.r.ping())


class RedisJobStore(JobStore):
    def __init__(self, r, prefix="docx"):
        self.r, self.p = r, prefix
        self._slot = self.r.register_script(SLOT_LUA)

    def _k(self, jid):
        return f"{self.p}:job:{jid}"

    def _active(self, client):
        return f"{self.p}:active:{client}"

    def create(self, job):
        pipe = self.r.pipeline()
        pipe.set(self._k(job["id"]), json.dumps(job), nx=True)
        pipe.sadd(f"{self.p}:jobs", job["id"])
        pipe.sadd(self._active(job.get("client", "default")), job["id"])
        pipe.execute()

    def get(self, jid):
        raw = self.r.get(self._k(jid))
        return json.loads(raw) if raw else None

    def update(self, jid, patch, expect=None):
        key = self._k(jid)
        with self.r.pipeline() as pipe:
            while True:
                try:
                    pipe.watch(key)
                    raw = pipe.get(key)
                    if raw is None:
                        raise KeyError(jid)
                    doc = json.loads(raw)
                    check_expect(doc, expect)
                    new = apply_patch(doc, patch)
                    pipe.multi()
                    pipe.set(key, json.dumps(new))
                    if new["status"] in TERMINAL:
                        pipe.srem(self._active(new.get("client", "default")), jid)
                    pipe.execute()
                    return new
                except redis.WatchError:
                    continue

    def list(self, status=None, client=None):
        ids = sorted(self.r.smembers(f"{self.p}:jobs"))
        out = []
        for i in range(0, len(ids), 200):
            for raw in self.r.mget([self._k(j) for j in ids[i:i + 200]]):
                job = json.loads(raw) if raw else None
                if job and (status is None or job["status"] == status) and (client is None or job.get("client") == client):
                    out.append(job)
        return out

    def delete(self, jid):
        job = self.get(jid)
        pipe = self.r.pipeline()
        pipe.delete(self._k(jid))
        pipe.srem(f"{self.p}:jobs", jid)
        if job:
            pipe.srem(self._active(job.get("client", "default")), jid)
        pipe.execute()

    def count_active(self, client):
        return self.r.scard(self._active(client))

    def claim_slot(self, client, jid, until, cap):
        return bool(self._slot(keys=[f"{self.p}:slots:{client}"], args=[time.time(), jid, until, cap]))

    def release_slot(self, client, jid):
        self.r.zrem(f"{self.p}:slots:{client}", jid)

    def acquire_leader(self, name, holder, ttl_s):
        key = f"{self.p}:leader:{name}"
        if self.r.set(key, holder, nx=True, px=int(ttl_s * 1000)):
            return True
        if self.r.get(key) == holder:
            self.r.pexpire(key, int(ttl_s * 1000))
            return True
        return False

    def ping(self):
        return bool(self.r.ping())

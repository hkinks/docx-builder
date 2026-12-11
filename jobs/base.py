"""Interfaces for job state, blobs and the work queue (docs/scaling-plan.md section 2.1).

A job is a JSON-able dict (see agent_server.new_job). Every status change goes through JobStore.update
with an `expect` condition, so two workers can never both finish (or both start) the same job.
"""
import dataclasses, time

TERMINAL = ("done", "failed", "dead", "cancelled")


class Conflict(Exception):
    """A compare-and-set condition did not hold (someone else changed the job)."""


class LeaseLost(Exception):
    """The queue lease expired and the message may now belong to another worker."""


@dataclasses.dataclass
class Lease:
    job_id: str
    receipt: object
    client: str = "default"
    priority: int = 1


def check_expect(doc, expect):
    """expect: {field: value or tuple of allowed values}; raise Conflict when one does not match."""
    for k, want in (expect or {}).items():
        allowed = want if isinstance(want, tuple) else (want,)
        if doc.get(k) not in allowed:
            raise Conflict(f"{k}={doc.get(k)!r}, expected {want!r}")


def apply_patch(doc, patch):
    new = {**doc, **patch, "version": doc.get("version", 0) + 1, "updated": time.time()}
    return new


class JobStore:
    def create(self, job): raise NotImplementedError
    def get(self, jid): raise NotImplementedError  # -> dict or None
    def update(self, jid, patch, expect=None): raise NotImplementedError  # -> new dict; Conflict, KeyError
    def list(self, status=None, client=None): raise NotImplementedError
    def delete(self, jid): raise NotImplementedError
    def count_active(self, client): raise NotImplementedError  # queued + running jobs of a client
    def claim_slot(self, client, jid, until, cap): raise NotImplementedError  # per-client in-flight cap
    def release_slot(self, client, jid): raise NotImplementedError
    def acquire_leader(self, name, holder, ttl_s): raise NotImplementedError
    def ping(self): return True


class BlobStore:
    def put_bytes(self, key, data): raise NotImplementedError
    def put_file(self, key, path): raise NotImplementedError
    def get_bytes(self, key): raise NotImplementedError  # -> bytes or None
    def get_to_file(self, key, path): raise NotImplementedError  # -> bool
    def list(self, prefix): raise NotImplementedError  # -> [key]
    def delete_prefix(self, prefix): raise NotImplementedError
    def url(self, key, ttl_s): return None  # short-lived download URL if the backend supports one

    def put_dir(self, prefix, local_dir):
        """Mirror local_dir (regular files only) to prefix; remove keys that no longer exist locally."""
        import os, stat
        keep = set()
        for root, _, files in os.walk(local_dir):
            for f in files:
                p = os.path.join(root, f)
                if stat.S_ISREG(os.lstat(p).st_mode):
                    key = prefix + os.path.relpath(p, local_dir).replace(os.sep, "/")
                    self.put_file(key, p)
                    keep.add(key)
        for key in self.list(prefix):
            if key not in keep:
                self.delete_prefix(key)

    def get_dir(self, prefix, local_dir):
        import os
        for key in self.list(prefix):
            rel = key[len(prefix):]
            if not rel or rel.startswith("/") or ".." in rel.split("/"):
                continue
            dest = os.path.join(local_dir, *rel.split("/"))
            os.makedirs(os.path.dirname(dest), exist_ok=True)
            self.get_to_file(key, dest)


class Queue:
    durable = True  # False: messages are lost on restart, recover them from the JobStore

    def enqueue(self, job_id, client="default", priority=1, delay_s=0): raise NotImplementedError
    def lease(self, worker_id, lease_s, wait_s=1.0): raise NotImplementedError  # -> Lease or None
    def extend(self, lease, lease_s): raise NotImplementedError  # LeaseLost
    def ack(self, lease): raise NotImplementedError
    def nack(self, lease, delay_s=0): raise NotImplementedError
    def dead_letter(self, lease, reason): raise NotImplementedError
    def depth(self): raise NotImplementedError  # waiting messages (not leased)
    def dead(self): return []  # dead-lettered messages, for inspection
    def ping(self): return True

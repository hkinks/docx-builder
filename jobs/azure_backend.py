"""Azure backends (optional: azure-storage-queue, azure-storage-blob, azure-identity).

Queue: Azure Storage Queues, one per priority class plus `<name>-poison`. A lease is a received message;
its visibility timeout is the lease length, update_message() extends it and returns a new pop receipt.
Blobs and job state: one Blob container. Job documents are blobs `state/jobs/<id>.json` updated with
ETag compare-and-set (Table Storage caps string properties at 64 KiB, too small for step logs).
Auth: AZURE_STORAGE_CONNECTION_STRING (Azurite, dev) or AZURE_STORAGE_ACCOUNT + managed identity.
Per-client slot claims are list-then-create, so a client can briefly exceed its cap by a race.
"""
import datetime, json, time

from azure.core import MatchConditions
from azure.core.exceptions import HttpResponseError, ResourceExistsError, ResourceModifiedError, ResourceNotFoundError
from azure.storage.blob import BlobSasPermissions, BlobServiceClient, generate_blob_sas
from azure.storage.queue import QueueServiceClient

from .base import TERMINAL, BlobStore, JobStore, Lease, LeaseLost, Queue, apply_patch, check_expect


def service_clients(conn_str=None, account=None):
    if conn_str:
        return (QueueServiceClient.from_connection_string(conn_str),
                BlobServiceClient.from_connection_string(conn_str))
    from azure.identity import DefaultAzureCredential
    cred = DefaultAzureCredential()
    return (QueueServiceClient(f"https://{account}.queue.core.windows.net", credential=cred),
            BlobServiceClient(f"https://{account}.blob.core.windows.net", credential=cred))


def _receipt_gone(e):
    """404 (message deleted) or 400 PopReceiptMismatch (someone else received it since)."""
    return isinstance(e, ResourceNotFoundError) or getattr(e, "error_code", None) == "PopReceiptMismatch"


def _ensure(create):
    try:
        create()
    except ResourceExistsError:
        pass


class AzureQueue(Queue):
    durable = True

    def __init__(self, qsc, name="docx"):
        self.queues = [qsc.get_queue_client(f"{name}-p0"), qsc.get_queue_client(f"{name}-p1")]
        self.poison = qsc.get_queue_client(f"{name}-poison")
        for q in self.queues + [self.poison]:
            _ensure(q.create_queue)

    def enqueue(self, job_id, client="default", priority=1, delay_s=0):
        prio = 0 if priority == 0 else 1
        body = json.dumps({"job_id": job_id, "client": client, "priority": prio})
        self.queues[prio].send_message(body, visibility_timeout=int(delay_s) or None)

    def lease(self, worker_id, lease_s, wait_s=1.0):
        end = time.monotonic() + wait_s
        while True:
            for q in self.queues:
                for msg in q.receive_messages(max_messages=1, visibility_timeout=int(lease_s)):
                    item = json.loads(msg.content)
                    return Lease(item["job_id"], [q, msg.id, msg.pop_receipt, msg.dequeue_count],
                                 item.get("client", "default"), item.get("priority", 1))
            if time.monotonic() >= end:
                return None
            time.sleep(min(0.5, max(0.05, end - time.monotonic())))

    def extend(self, lease, lease_s):
        q, msg_id, pop, _ = lease.receipt
        try:
            r = q.update_message(msg_id, pop, visibility_timeout=int(lease_s))
        except HttpResponseError as e:
            if _receipt_gone(e):
                raise LeaseLost(lease.job_id) from None
            raise
        lease.receipt[2] = r.pop_receipt

    def ack(self, lease):
        q, msg_id, pop, _ = lease.receipt
        try:
            q.delete_message(msg_id, pop)
        except HttpResponseError as e:
            if not _receipt_gone(e):
                raise

    def nack(self, lease, delay_s=0):
        q, msg_id, pop, _ = lease.receipt
        try:
            q.update_message(msg_id, pop, visibility_timeout=int(delay_s))
        except HttpResponseError as e:
            if not _receipt_gone(e):
                raise

    def dead_letter(self, lease, reason):
        self.poison.send_message(json.dumps({"job_id": lease.job_id, "client": lease.client, "reason": reason}))
        self.ack(lease)

    def depth(self):
        return sum(q.get_queue_properties().approximate_message_count or 0 for q in self.queues)

    def dead(self):
        return [json.loads(m.content) for m in self.poison.peek_messages(max_messages=32)]

    def ping(self):
        self.queues[0].get_queue_properties()
        return True


class AzureBlobStore(BlobStore):
    def __init__(self, bsc, container="docx"):
        self.bsc, self.c = bsc, bsc.get_container_client(container)
        _ensure(self.c.create_container)

    def put_bytes(self, key, data):
        self.c.upload_blob(key, data, overwrite=True)

    def put_file(self, key, path):
        with open(path, "rb") as f:
            self.c.upload_blob(key, f, overwrite=True)

    def get_bytes(self, key):
        try:
            return self.c.download_blob(key).readall()
        except ResourceNotFoundError:
            return None

    def get_to_file(self, key, path):
        try:
            with open(path, "wb") as f:
                self.c.download_blob(key).readinto(f)
            return True
        except ResourceNotFoundError:
            return False

    def list(self, prefix):
        return sorted(b.name for b in self.c.list_blobs(name_starts_with=prefix))

    def delete_prefix(self, prefix):
        for name in self.list(prefix):
            try:
                self.c.delete_blob(name)
            except ResourceNotFoundError:
                pass

    def url(self, key, ttl_s):
        now = datetime.datetime.now(datetime.timezone.utc)
        expiry = now + datetime.timedelta(seconds=ttl_s)
        cred = self.bsc.credential
        kw = ({"account_key": cred.account_key} if getattr(cred, "account_key", None)
              else {"user_delegation_key": self.bsc.get_user_delegation_key(now, expiry)})
        sas = generate_blob_sas(self.bsc.account_name, self.c.container_name, key,
                                permission=BlobSasPermissions(read=True), expiry=expiry, **kw)
        return f"{self.c.get_blob_client(key).url}?{sas}"


class AzureJobStore(JobStore):
    def __init__(self, blobs):
        self.c = blobs.c

    @staticmethod
    def _k(jid):
        return f"state/jobs/{jid}.json"

    def _read(self, key):
        d = self.c.download_blob(key)
        return json.loads(d.readall()), d.properties.etag

    def create(self, job):
        self.c.upload_blob(self._k(job["id"]), json.dumps(job), overwrite=False)
        self.c.upload_blob(f"state/active/{job.get('client', 'default')}/{job['id']}", b"", overwrite=True)

    def get(self, jid):
        try:
            return self._read(self._k(jid))[0]
        except ResourceNotFoundError:
            return None

    def update(self, jid, patch, expect=None):
        while True:
            try:
                doc, etag = self._read(self._k(jid))
            except ResourceNotFoundError:
                raise KeyError(jid) from None
            check_expect(doc, expect)
            new = apply_patch(doc, patch)
            try:
                self.c.upload_blob(self._k(jid), json.dumps(new), overwrite=True, etag=etag,
                                   match_condition=MatchConditions.IfNotModified)
            except ResourceModifiedError:
                continue
            if new["status"] in TERMINAL:
                self._delete_quiet(f"state/active/{new.get('client', 'default')}/{jid}")
            return new

    def _delete_quiet(self, name):
        try:
            self.c.delete_blob(name)
        except ResourceNotFoundError:
            pass

    def list(self, status=None, client=None):
        out = []
        for b in self.c.list_blobs(name_starts_with="state/jobs/"):
            try:
                job = self._read(b.name)[0]
            except ResourceNotFoundError:
                continue
            if (status is None or job["status"] == status) and (client is None or job.get("client") == client):
                out.append(job)
        return out

    def delete(self, jid):
        job = self.get(jid)
        self._delete_quiet(self._k(jid))
        if job:
            self._delete_quiet(f"state/active/{job.get('client', 'default')}/{jid}")

    def count_active(self, client):
        return sum(1 for _ in self.c.list_blobs(name_starts_with=f"state/active/{client}/"))

    def claim_slot(self, client, jid, until, cap):
        prefix, now, live = f"state/slots/{client}/", time.time(), 0
        for b in self.c.list_blobs(name_starts_with=prefix, include=["metadata"]):
            if float((b.metadata or {}).get("until", 0)) < now:
                self._delete_quiet(b.name)
            elif b.name != prefix + jid:
                live += 1
        if live >= cap:
            return False
        self.c.upload_blob(prefix + jid, b"", overwrite=True, metadata={"until": str(until)})
        return True

    def release_slot(self, client, jid):
        self._delete_quiet(f"state/slots/{client}/{jid}")

    def acquire_leader(self, name, holder, ttl_s):
        key, meta = f"state/leader/{name}", {"holder": holder, "until": str(time.time() + ttl_s)}
        try:
            self.c.upload_blob(key, b"", overwrite=False, metadata=meta)
            return True
        except ResourceExistsError:
            pass
        props = self.c.get_blob_client(key).get_blob_properties()
        cur = props.metadata or {}
        if cur.get("holder") != holder and float(cur.get("until", 0)) > time.time():
            return False
        try:
            self.c.get_blob_client(key).set_blob_metadata(meta, etag=props.etag,
                                                          match_condition=MatchConditions.IfNotModified)
            return True
        except ResourceModifiedError:
            return False

    def ping(self):
        self.c.get_container_properties()
        return True

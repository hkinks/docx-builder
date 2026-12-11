"""Job state, blob and queue backends. BACKEND=local (default) | redis | azure; see docs/scaling-plan.md."""
import os

from .base import TERMINAL, BlobStore, Conflict, JobStore, Lease, LeaseLost, Queue  # noqa: F401


def from_env(data_dir):
    """-> (JobStore, BlobStore, Queue) for the configured BACKEND. Optional packages load only when selected."""
    backend = os.environ.get("BACKEND", "local")
    if backend == "local":
        from .local import FileJobStore, LocalBlobStore, MemoryQueue
        return (FileJobStore(os.path.join(data_dir, "state")),
                LocalBlobStore(os.environ.get("BLOB_DIR") or os.path.join(data_dir, "blobs")), MemoryQueue())
    if backend == "redis":
        from .local import LocalBlobStore
        from .redis_backend import RedisJobStore, RedisQueue, client_from_env
        r = client_from_env(os.environ.get("REDIS_URL", "redis://127.0.0.1:6379/0"))
        prefix = os.environ.get("REDIS_PREFIX", "docx")
        blob_dir = os.environ.get("BLOB_DIR")
        if not blob_dir:
            raise SystemExit("BACKEND=redis needs BLOB_DIR (a volume shared by all api/worker replicas)")
        return RedisJobStore(r, prefix), LocalBlobStore(blob_dir), RedisQueue(r, prefix)
    if backend == "azure":
        from .azure_backend import AzureBlobStore, AzureJobStore, AzureQueue, service_clients
        conn, account = os.environ.get("AZURE_STORAGE_CONNECTION_STRING"), os.environ.get("AZURE_STORAGE_ACCOUNT")
        if not (conn or account):
            raise SystemExit("BACKEND=azure needs AZURE_STORAGE_ACCOUNT (managed identity) or "
                             "AZURE_STORAGE_CONNECTION_STRING")
        qsc, bsc = service_clients(conn, account)
        name = os.environ.get("AZURE_NAME", "docx")
        blobs = AzureBlobStore(bsc, name)
        return AzureJobStore(blobs), blobs, AzureQueue(qsc, name)
    raise SystemExit(f"unknown BACKEND {backend!r} (local, redis, azure)")

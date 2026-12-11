FROM python:3.12-slim
# EXTRAS: optional backends, e.g. --build-arg EXTRAS="redis azure" (the core stays stdlib-only)
ARG EXTRAS=""
# tini as PID 1: reaps orphaned processes (zombies would count against process limits) and forwards SIGTERM
RUN apt-get update && apt-get install -y --no-install-recommends tini && rm -rf /var/lib/apt/lists/*
RUN pip install --no-cache-dir python-docx==1.2.0 openpyxl==3.1.5 et-xmlfile==2.0.0 lxml==6.2.1 typing-extensions==4.16.0 \
 && for e in $EXTRAS; do case "$e" in \
      redis) pip install --no-cache-dir redis==8.2.0 ;; \
      azure) pip install --no-cache-dir azure-storage-queue==12.18.2 azure-storage-blob==12.31.1 azure-identity==1.27.1 ;; \
      *) echo "unknown extra $e" >&2; exit 1 ;; \
    esac; done \
 && useradd --create-home --uid 10001 app \
 && mkdir -p /data/blobs && chown -R app /data  # named volumes inherit this ownership
WORKDIR /app
COPY sandbox_run.py agent_server.py worker.py executor.py llm.py formats.py obs.py mock_llm.py test_sandbox.py ./
COPY jobs/ jobs/
COPY sandbox_lib/ sandbox_lib/
COPY prompts/ prompts/
COPY ui/ ui/
COPY tests/ tests/
USER 10001
ENV PORT=8000 HELPERS_DIR=/app/sandbox_lib DATA_DIR=/tmp/docx-agent
EXPOSE 8000
ENTRYPOINT ["/usr/bin/tini", "--"]
CMD ["python", "agent_server.py"]

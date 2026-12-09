FROM python:3.12-slim
RUN pip install --no-cache-dir python-docx==1.2.0 lxml==6.2.1 typing-extensions==4.16.0 \
 && useradd --create-home --uid 10001 app
WORKDIR /app
COPY sandbox_run.py test_sandbox.py ./
USER 10001
CMD ["python", "test_sandbox.py"]

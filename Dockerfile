FROM python:3.12-slim
RUN pip install --no-cache-dir python-docx==1.2.0 openpyxl==3.1.5 et-xmlfile==2.0.0 lxml==6.2.1 typing-extensions==4.16.0 \
 && useradd --create-home --uid 10001 app
WORKDIR /app
COPY sandbox_run.py agent_server.py mock_llm.py test_sandbox.py ./
COPY sandbox_lib/ sandbox_lib/
COPY prompts/ prompts/
COPY ui/ ui/
COPY tests/ tests/
USER 10001
ENV PORT=8000 HELPERS_DIR=/app/sandbox_lib
EXPOSE 8000
CMD ["python", "agent_server.py"]

# Front door + harness in one image. Serves MCP on $PORT (Sim Hours sandbox contract).
FROM python:3.12-slim
RUN apt-get update && apt-get install -y --no-install-recommends git ca-certificates \
    && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY src ./src
COPY templates ./templates
COPY scripts ./scripts
ENV PYTHONPATH=/app/src PORT=8000 HARNESS_WORKDIR=/work PYTHONUNBUFFERED=1
EXPOSE 8000
CMD ["python", "-m", "harness"]

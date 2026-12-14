# Verified Delivery Harness: front door + harness + the apps it builds, in one image.
# Sim Hours sandbox contract: linux/amd64, serves the front door on $PORT, models via
# SIMHOURS_MODEL_*, product repos pushed to SIMHOURS_GIT_REMOTE, files in SIMHOURS_WORKDIR.
FROM --platform=linux/amd64 python:3.12-slim
RUN apt-get update && apt-get install -y --no-install-recommends git ca-certificates \
    && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY src ./src
COPY templates ./templates
COPY checks ./checks
COPY scripts ./scripts
RUN git config --system user.name "delivery-harness[bot]" \
 && git config --system user.email "delivery-harness@users.noreply.github.com" \
 && git config --system init.defaultBranch main
ENV PYTHONPATH=/app/src PORT=8000 PYTHONUNBUFFERED=1 SIMHOURS_WORKDIR=/work
EXPOSE 8000
CMD ["python", "-m", "harness"]

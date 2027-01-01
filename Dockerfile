# syntax=docker/dockerfile:1
# Multi-stage Linux image for the Voxyrn operator console.
# Bind only behind a reverse proxy. VOXYRN_ALLOW_PUBLIC_BIND=1 is for containers.

ARG WITH_LOCAL_LLM=0

FROM rust:1.101 AS rust-builder
WORKDIR /build
COPY rust/ ./
RUN cargo build --release -p voxyrn-py

FROM python:3.12-slim AS runtime
ARG WITH_LOCAL_LLM=0
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    VOXYRN_SERVER=1 \
    VOXYRN_HOST=0.0.0.0 \
    VOXYRN_ALLOW_PUBLIC_BIND=1 \
    VOXYRN_PORT=8787 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

RUN apt-get update && apt-get install -y --no-install-recommends \
      libportaudio2 \
      libsndfile1 \
      ffmpeg \
      chromium \
      chromium-driver \
      xvfb \
      ca-certificates \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements-linux.txt requirements-llm.txt ./
RUN grep -vE '^(llama-cpp-python|--extra-index-url)' requirements-linux.txt > /tmp/reqs.txt \
    && pip install --no-cache-dir -r /tmp/reqs.txt \
    && if [ "$WITH_LOCAL_LLM" = "1" ]; then \
         pip install --no-cache-dir -r requirements-llm.txt; \
       fi

COPY . .
RUN mkdir -p /app/rust/target/release
COPY --from=rust-builder /build/target/release/libvoxyrn_core.so /app/rust/target/release/libvoxyrn_core.so

RUN useradd --system --create-home --home-dir /var/lib/voxyrn --shell /usr/sbin/nologin voxyrn \
    && mkdir -p /app/data /app/logs /app/models /app/chrome_profiles \
    && chown -R voxyrn:voxyrn /app/data /app/logs /app/models /app/chrome_profiles /var/lib/voxyrn

USER voxyrn
EXPOSE 8787
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8787/healthz', timeout=3)"

LABEL org.opencontainers.image.source="https://github.com/mafzalkalwardev/voxyrn" \
      org.opencontainers.image.title="Voxyrn" \
      org.opencontainers.image.description="Self-hosted AI outbound dialer console"

CMD ["python", "-m", "src.web_app"]

# Satori Lite neuron image (satorinet/satori-lite:latest), in two stages.
# Builder stage compiles strfry and installs Python deps with the full toolchain.
# Runtime stage carries only the shared libraries needed at run time.

FROM python:3.10-slim AS builder

RUN apt-get update && \
    apt-get install -y --no-install-recommends \
        ca-certificates \
        build-essential \
        cmake \
        git \
        libflatbuffers-dev \
        libleveldb-dev \
        liblmdb-dev \
        libsecp256k1-dev \
        libssl-dev \
        libzstd-dev \
        zlib1g-dev && \
    rm -rf /var/lib/apt/lists/*

# Build strfry, from the same pinned commit as Dockerfile. -j2 keeps peak RAM
# under the 8GB Docker Desktop default.
ARG STRFRY_COMMIT=e96f967323b5a8ce375e0f3417d17722d8e15402
RUN git init /tmp/strfry && \
    cd /tmp/strfry && \
    git remote add origin https://github.com/hoytech/strfry.git && \
    git fetch --depth 1 origin ${STRFRY_COMMIT} && \
    git checkout FETCH_HEAD && \
    git submodule update --init && \
    make setup-golpe && \
    make -j2 && \
    cp /tmp/strfry/strfry /usr/local/bin/strfry && \
    strip /usr/local/bin/strfry && \
    rm -rf /tmp/strfry

COPY requirements.txt /tmp/requirements.txt
RUN pip install --upgrade pip && \
    pip install --no-cache-dir --retries 10 --timeout 120 -r /tmp/requirements.txt && \
    # pytest, so the dev image built from this file runs tests in the container.
    pip install --no-cache-dir --retries 10 --timeout 120 pytest

# Optional foundation-model adapters (TimesFmAdapter, ChronosAdapter on onnxruntime). CPU-only torch wheel FIRST
# so timesfm does not pull the ~2 GB CUDA build. Hidden by the engine's
# optional-import guard if this layer is removed.
RUN pip install --no-cache-dir --retries 10 --timeout 120 \
        torch --index-url https://download.pytorch.org/whl/cpu && \
    pip install --no-cache-dir --retries 10 --timeout 120 timesfm==2.0.1 onnxruntime==1.23.2

# Strip debug symbols from compiled extensions to reclaim ~150-300 MB.
RUN find /usr/local/lib/python3.10/site-packages -name '*.so' \
        -exec strip --strip-unneeded {} + 2>/dev/null || true && \
    find /usr/local/lib/python3.10/site-packages \
        \( -name '__pycache__' -o -name '*.pyc' \) \
        -exec rm -rf {} + 2>/dev/null || true


# ---- Runtime stage ----
FROM python:3.10-slim AS runtime

# Only the runtime shared libs strfry and the pip stack actually load.
RUN apt-get update && \
    apt-get install -y --no-install-recommends \
        ca-certificates \
        libflatbuffers-dev \
        libgomp1 \
        libleveldb1d \
        liblmdb0 \
        libsecp256k1-2 \
        libssl3 \
        libzstd1 \
        zlib1g && \
    apt-get clean && \
    rm -rf /var/lib/apt/lists/*

# Bring strfry binary + installed Python packages over from the builder.
COPY --from=builder /usr/local /usr/local

RUN mkdir -p /Satori/Lib /Satori/Engine /Satori/Neuron /Satori/Neuron/satorineuron/web

COPY --from=satorilib src/satorilib /Satori/Lib/satorilib
COPY neuron-lite /Satori/Neuron
COPY engine-lite /Satori/Engine
COPY web /Satori/web
# The MCP server an agent runs on the host (not by the neuron): here so a person can docker cp it out of the image
COPY mcp-server /Satori/mcp-server

ENV PYTHONPATH="/Satori/Lib:/Satori/Neuron:/Satori/Engine:/Satori"

# Cache HuggingFace weights (e.g. TimesFM) under the persisted models volume.
ENV HF_HOME="/Satori/Neuron/models/huggingface"

RUN rm -rf /Satori/Neuron/data /Satori/Neuron/models && \
    ln -s /Satori/Engine/db /Satori/Neuron/data && \
    ln -s /Satori/models /Satori/Neuron/models && \
    chmod +x /Satori/Neuron/satorineuron/web/start.sh

WORKDIR /Satori
EXPOSE 24601
CMD ["python", "/Satori/Neuron/start.py"]

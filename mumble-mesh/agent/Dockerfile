FROM python:3.12-slim
RUN apt-get update \
 && apt-get install -y --no-install-recommends libopus0 iproute2 tzdata \
 && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY meshagent ./meshagent
ENV PYTHONUNBUFFERED=1 \
    PROTOCOL_BUFFERS_PYTHON_IMPLEMENTATION=python \
    MESH_CONFIG=/config/mesh.yaml
ENTRYPOINT ["python", "-m", "meshagent"]

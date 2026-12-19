# Final 2 sandbox image: linux/amd64, entrypoint serves the front door on $PORT.
FROM --platform=linux/amd64 python:3.12-slim
RUN apt-get update && apt-get install -y --no-install-recommends git tini ca-certificates \
    && rm -rf /var/lib/apt/lists/* && useradd -m -u 10001 vdh
WORKDIR /opt/vdh
COPY pyproject.toml uv.lock README.md ./
COPY src ./src
RUN pip install --no-cache-dir uv==0.5.* && uv export --frozen --no-dev --no-emit-project -o /tmp/req.txt \
    && pip install --no-cache-dir -r /tmp/req.txt && pip install --no-cache-dir --no-deps . && pip uninstall -y uv
# Container defaults; Sim Hours sets PORT, SIMHOURS_* at run time. VDH_HOME falls back to SIMHOURS_WORKDIR.
ENV PORT=8080 VDH_HOST=0.0.0.0 PYTHONUNBUFFERED=1 SIMHOURS_WORKDIR=/work
RUN mkdir -p /work && chown vdh /work
USER vdh
EXPOSE 8080
# tini forwards SIGTERM so uvicorn shuts down cleanly.
ENTRYPOINT ["/usr/bin/tini", "--", "vdh", "serve"]

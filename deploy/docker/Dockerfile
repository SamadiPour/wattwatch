# Build from the repository root:  docker build -f deploy/docker/Dockerfile -t wattwatch .
FROM python:3.12-slim

# openssl: `wattwatch run` creates the stick-facing self-signed certificate on first start.
RUN apt-get update && apt-get install -y --no-install-recommends openssl tzdata \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY pyproject.toml README.md LICENSE ./
COPY src ./src
RUN pip install --no-cache-dir '.[ble]' \
    && useradd --system --uid 10001 --home-dir /data wattwatch \
    && mkdir -p /data && chown wattwatch /data

USER wattwatch
VOLUME /data
EXPOSE 8883 8080
ENV WATTWATCH_CONFIG=/data/wattwatch.toml \
    PYTHONUNBUFFERED=1
ENTRYPOINT ["wattwatch"]
CMD ["run"]

FROM python:3.11-slim
LABEL component="metrics-engine"
WORKDIR /app
RUN apt-get update && apt-get install -y --no-install-recommends curl \
  && rm -rf /var/lib/apt/lists/*
RUN pip install --no-cache-dir \
    influxdb-client==1.40.0 \
    redis==5.0.1 \
    numpy==1.26.4 \
    PyYAML==6.0.1 \
    aiohttp==3.9.3
COPY analysis/ ./analysis/
RUN mkdir -p /app/logs
CMD ["python3", "analysis/metrics_engine.py"]

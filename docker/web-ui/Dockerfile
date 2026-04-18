FROM python:3.11-slim
LABEL component="web-ui"
WORKDIR /app
RUN apt-get update && apt-get install -y --no-install-recommends curl \
  && rm -rf /var/lib/apt/lists/*
RUN pip install --no-cache-dir flask==3.0.2 redis==5.0.1 PyYAML==6.0.1
COPY web/ ./web/
COPY static/ ./static/
RUN mkdir -p /app/logs
EXPOSE 8050
HEALTHCHECK --interval=15s --timeout=5s --start-period=10s --retries=3 \
  CMD curl -f http://localhost:8050/ || exit 1
CMD ["python3", "web/app.py"]

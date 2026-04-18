FROM python:3.11-slim
LABEL component="mitmproxy"
WORKDIR /app
RUN apt-get update && apt-get install -y --no-install-recommends curl gcc libffi-dev libssl-dev \
  && rm -rf /var/lib/apt/lists/*
RUN pip install --no-cache-dir mitmproxy==10.3.1 influxdb-client==1.40.0 PyYAML==6.0.1
COPY capture/ ./capture/
RUN mkdir -p /app/logs
EXPOSE 8080
CMD ["mitmdump", "--mode", "reverse:http://flask-server:5000", \
     "--listen-host", "0.0.0.0", "--listen-port", "8080", \
     "-s", "capture/addon.py", "--set", "termlog_verbosity=warn"]

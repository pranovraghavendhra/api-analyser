# API Traffic Analyser

Real-time HTTP API traffic monitoring and anomaly detection on a **Raspberry Pi 5**.
Captures every request through a transparent proxy, stores time-series metrics in InfluxDB,
detects latency anomalies via Z-score analysis, and surfaces everything through a live web UI
and Grafana dashboard.

---

## Architecture

```
  Load Generator (aiohttp)
        │
        │  HTTP  :8080
        ▼
  ┌─────────────┐     Flux queries    ┌─────────────┐
  │  mitmproxy  │──────────────────▶  │  InfluxDB   │
  │  + addon.py │                     │  :8086      │
  └─────────────┘                     └──────┬──────┘
        │  reverse proxy                     │
        │  to :5000                          │ poll every 5s
        ▼                                    ▼
  ┌─────────────┐               ┌────────────────────┐
  │  Flask API  │               │  Metrics Engine    │
  │  mock server│               │  P95 / Z-score     │
  │  :5000      │               │  anomaly detection │
  └─────────────┘               └──────────┬─────────┘
                                            │
                          Redis pub/sub     │  Telegram
                          "live_metrics"    │  alerts
                                ▼           │
                         ┌──────────┐       │
                         │  Web UI  │◀──────┘
                         │  :8050   │
                         └──────────┘
                         ┌──────────┐
                         │  Grafana │
                         │  :3000   │
                         └──────────┘
```

---

## Prerequisites

| Requirement | Version |
|---|---|
| Raspberry Pi OS 64-bit Bookworm | Linux 6.12+ |
| Docker Engine | 24+ |
| Docker Compose plugin | v2.x (`docker compose`, not `docker-compose`) |
| Python (host, optional) | 3.11+ |

Install Docker on the Pi:
```bash
curl -fsSL https://get.docker.com | sh
sudo usermod -aG docker raspberrypi
# log out and back in, then verify:
docker run --rm hello-world
```

---

## Installation

```bash
# Clone (or copy) the project
cd /home/raspberrypi
git clone <your-repo-url> api-analyser
cd api-analyser

# Copy the Docker settings file into place
cp config/settings.docker.yaml config/settings.yaml

# Create the logs directory
mkdir -p logs
```

---

## Running — Docker (recommended)

### Start the full stack
```bash
cd /home/raspberrypi/api-analyser
docker compose up -d
```

All seven services start in dependency order. First run builds the four custom images (~2–3 minutes on the Pi 5).

### Watch logs
```bash
docker compose logs -f                  # all services
docker compose logs -f metrics-engine  # one service
```

### Stop
```bash
docker compose down          # stop, keep data volumes
docker compose down -v       # stop and DELETE all data (InfluxDB, Grafana)
```

### Service URLs once running
| Service | URL |
|---|---|
| Web UI (live dashboard) | http://\<pi-ip\>:8050 |
| Grafana | http://\<pi-ip\>:3000 |
| InfluxDB UI | http://\<pi-ip\>:8086 |

---

## Running — Manual (5 terminals, no Docker)

Use the original `settings.yaml` (with `localhost` hostnames, not Docker ones).

```bash
# Terminal 1 — Flask mock API
cd /home/raspberrypi/api-analyser && source venv/bin/activate
python3 api_server/app.py

# Terminal 2 — mitmproxy capture
cd /home/raspberrypi/api-analyser && source venv/bin/activate
mitmdump --mode reverse:http://127.0.0.1:5000 \
         --listen-host 127.0.0.1 --listen-port 8080 \
         -s capture/addon.py --set termlog_verbosity=warn

# Terminal 3 — Load generator
cd /home/raspberrypi/api-analyser && source venv/bin/activate
python3 load_gen.py

# Terminal 4 — Metrics engine
cd /home/raspberrypi/api-analyser && source venv/bin/activate
python3 analysis/metrics_engine.py

# Terminal 5 — Web UI
cd /home/raspberrypi/api-analyser && source venv/bin/activate
python3 web/app.py
```

---

## Configuration Reference (`config/settings.yaml`)

```yaml
flask:
  port: 5000
  endpoints:
    /api/orders:
      latency_ms: 200      # simulated base latency
      failure_rate: 0.10   # 0.0–1.0

load_generator:
  requests_per_second: 10
  duration_seconds: 3600
  concurrency: 5

analysis:
  poll_interval_seconds: 5
  zscore_threshold: 3.0      # standard deviations before anomaly flag
  error_rate_threshold: 0.15 # above this → critical flag

telegram:
  enabled: false             # set to true to enable alerts
  bot_token: ""              # from @BotFather
  chat_id: ""                # group/channel/user ID
```

**Docker vs manual:** The only difference is hostnames. Docker uses service names (`redis`, `influxdb`, `flask-server`). Manual uses `127.0.0.1`/`localhost`.

---

## Grafana Setup

1. Open Grafana at `http://<pi-ip>:3000` (admin / admin).
2. Add an InfluxDB v2 datasource:
   - URL: `http://influxdb:8086` (Docker) or `http://localhost:8086` (manual)
   - Auth: Token → paste the token from `settings.yaml`
   - Org: `apianalyser`
   - Bucket: `api_metrics`
3. Import the dashboard or create panels manually (see Phase 4 docs).

Panels configured:
- Endpoint mean latency (time series, ms)
- Endpoint P95 latency (time series, ms)
- Endpoint error rate (time series, 0.0–1.0)
- Request count per endpoint (time series)

---

## Web UI

The custom dashboard runs at `:8050`. It connects to the Flask SSE `/stream` endpoint which re-publishes Redis messages in real time.

Features:
- Live per-endpoint cards: mean latency, P95, error rate, request count, req/s
- Sparkline per endpoint with hover tooltip
- Latency histogram (bucketed: <50ms / 50–100ms / 100–200ms / 200ms+)
- Per-card last-seen timestamp
- Connection uptime counter
- Anomaly/critical event log with deduplication
- Exponential back-off reconnect on SSE disconnect

---

## Telegram Alerts

1. Create a bot via [@BotFather](https://t.me/BotFather) — note the token.
2. Get your chat ID (send a message to the bot, visit `https://api.telegram.org/bot<token>/getUpdates`).
3. Edit `config/settings.yaml`:
   ```yaml
   telegram:
     enabled: true
     bot_token: "123456:ABC-DEF..."
     chat_id:   "-1001234567890"
   ```
4. Restart the metrics engine:
   ```bash
   docker compose restart metrics-engine   # Docker
   # or restart Terminal 4 manually
   ```

Alerts fire when `critical: true` for any endpoint. A 60-second cooldown per endpoint prevents spam.

---

## Autostart on Boot (systemd)

```bash
sudo cp api-analyser.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable api-analyser.service
sudo systemctl start  api-analyser.service

# Verify
sudo systemctl status api-analyser
journalctl -u api-analyser -f
```

The service starts after Docker and the network are ready. The full pipeline should be live within ~60 seconds of the Pi booting.

---

## Docker Deployment Notes

- **ARM64 images**: all base images (`python:3.11-slim`, `redis:7-alpine`, `influxdb:2.7`, `grafana/grafana-oss`) have official ARM64 variants and will pull correctly on the Pi 5.
- **InfluxDB version**: `influxdb:2.7` is used in Docker (official ARM64 image). `2.8` does not have an official Docker ARM64 image as of this writing.
- **Data persistence**: InfluxDB and Grafana data are stored in named Docker volumes. `docker compose down` preserves them. `docker compose down -v` deletes them.
- **Config isolation**: `settings.yaml` is mounted read-only into every container. Change config, restart affected service — no rebuild needed.

---

## Troubleshooting

| Symptom | Check |
|---|---|
| Web UI shows "AWAITING DATA" | Is `metrics-engine` running? `docker compose logs metrics-engine` |
| No data in Grafana | InfluxDB datasource configured? Check token and org match `settings.yaml` |
| mitmproxy exits immediately | `flask-server` healthcheck passed? Check `docker compose logs flask-server` |
| Telegram alerts not arriving | `telegram.enabled: true`? Token and chat_id correct? Check `docker compose logs metrics-engine` |
| `docker compose up` fails on first run | Make sure you're in `/home/raspberrypi/api-analyser` and `settings.yaml` exists |
| InfluxDB init fails on second run | The `DOCKER_INFLUXDB_INIT_*` env vars only run on first boot. Safe to ignore the warning. |

---

## Project Structure

```
/home/raspberrypi/api-analyser/
├── api_server/
│   └── app.py                  Flask mock API
├── capture/
│   └── addon.py                mitmproxy addon — writes to InfluxDB
├── analysis/
│   ├── metrics_engine.py       P95, Z-score, Redis pub/sub
│   └── telegram_alert.py       Non-blocking Telegram alerting
├── web/
│   └── app.py                  Flask SSE server
├── static/
│   ├── index.html
│   ├── style.css
│   └── dashboard.js
├── config/
│   ├── settings.yaml           Active config (edit this)
│   └── settings.docker.yaml    Docker variant (Docker service hostnames)
├── docker/
│   ├── flask-server/Dockerfile
│   ├── mitmproxy/Dockerfile
│   ├── metrics-engine/Dockerfile
│   └── web-ui/Dockerfile
├── docker-compose.yml
├── api-analyser.service        systemd unit
├── load_gen.py
└── README.md
```

---

## Tech Stack

| Component | Technology |
|---|---|
| Mock API | Flask |
| Load generation | aiohttp + asyncio |
| Traffic capture | mitmproxy |
| Time-series storage | InfluxDB v2 |
| Live streaming | Redis pub/sub |
| Anomaly detection | NumPy (P95, Z-score) |
| Visualisation | Custom Web UI + Grafana |
| Alerting | Telegram Bot API (aiohttp) |
| Containerisation | Docker + Docker Compose |
| Hardware | Raspberry Pi 5, aarch64 |

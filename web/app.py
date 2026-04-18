"""
web/app.py — Live metrics dashboard server.

Serves the single-page dashboard and exposes a /stream endpoint
that subscribes to the Redis live_metrics channel and forwards
events to the browser via Server-Sent Events (SSE).

All configuration is read from config/settings.yaml.
"""

import json
import logging
import os
import time

import redis
import yaml
from flask import Flask, Response, render_template_string, send_from_directory

# ---------------------------------------------------------------------------
# Bootstrap
# ---------------------------------------------------------------------------

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CONFIG_PATH = os.path.join(BASE_DIR, "config", "settings.yaml")
STATIC_DIR = os.path.join(BASE_DIR, "static")
LOG_DIR = os.path.join(BASE_DIR, "logs")
os.makedirs(LOG_DIR, exist_ok=True)


def _load_config(path: str) -> dict:
    """Load and return parsed YAML configuration."""
    with open(path, "r") as fh:
        return yaml.safe_load(fh)


cfg = _load_config(CONFIG_PATH)

# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------

log_level = getattr(logging, cfg.get("logging", {}).get("level", "INFO").upper(), logging.INFO)
log_file = cfg.get("logging", {}).get("file", os.path.join(LOG_DIR, "analyser.log"))

logging.basicConfig(
    level=log_level,
    format="%(asctime)s [%(levelname)s] %(name)s — %(message)s",
    handlers=[
        logging.FileHandler(log_file),
        logging.StreamHandler(),
    ],
)
logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Flask app
# ---------------------------------------------------------------------------

app = Flask(__name__, static_folder=STATIC_DIR)

# ---------------------------------------------------------------------------
# Redis connection
# ---------------------------------------------------------------------------

redis_cfg = cfg.get("redis", {})
REDIS_HOST = redis_cfg.get("host", "localhost")
REDIS_PORT = int(redis_cfg.get("port", 6379))
REDIS_DB = int(redis_cfg.get("db", 0))
REDIS_CHANNEL = redis_cfg.get("channel", "live_metrics")


def _get_redis_client() -> redis.Redis:
    """Return a Redis client instance."""
    return redis.Redis(host=REDIS_HOST, port=REDIS_PORT, db=REDIS_DB, decode_responses=True)


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------


@app.route("/")
def index():
    """Serve the dashboard index page."""
    try:
        return send_from_directory(STATIC_DIR, "index.html")
    except Exception as exc:
        logger.error("Failed to serve index.html: %s", exc)
        return "Dashboard unavailable", 500


@app.route("/static/<path:filename>")
def static_files(filename: str):
    """Serve static assets."""
    try:
        return send_from_directory(STATIC_DIR, filename)
    except Exception as exc:
        logger.error("Failed to serve static file %s: %s", filename, exc)
        return "File not found", 404


@app.route("/stream")
def stream():
    """
    SSE endpoint — subscribes to Redis pub/sub and forwards each message
    to the browser as a text/event-stream response.

    On Redis connection failure, sends an error event and retries after a
    short back-off so the browser reconnects cleanly.
    """

    def _event_generator():
        retry_delay = 2  # seconds between reconnect attempts
        while True:
            try:
                client = _get_redis_client()
                pubsub = client.pubsub()
                pubsub.subscribe(REDIS_CHANNEL)
                logger.info("SSE client subscribed to Redis channel: %s", REDIS_CHANNEL)

                for message in pubsub.listen():
                    if message.get("type") != "message":
                        continue
                    data = message.get("data", "")
                    # Validate JSON before forwarding
                    try:
                        json.loads(data)
                    except (json.JSONDecodeError, TypeError) as parse_err:
                        logger.warning("Skipping malformed Redis message: %s", parse_err)
                        continue

                    yield f"data: {data}\n\n"

            except redis.RedisError as exc:
                logger.error("Redis error in SSE stream: %s — retrying in %ds", exc, retry_delay)
                yield f"event: error\ndata: {{\"error\": \"redis_unavailable\"}}\n\n"
                time.sleep(retry_delay)
            except GeneratorExit:
                logger.info("SSE client disconnected.")
                return
            except Exception as exc:
                logger.exception("Unexpected error in SSE generator: %s", exc)
                yield f"event: error\ndata: {{\"error\": \"internal\"}}\n\n"
                time.sleep(retry_delay)

    return Response(
        _event_generator(),
        mimetype="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
        },
    )


@app.route("/health")
def health():
    """Lightweight health check."""
    try:
        client = _get_redis_client()
        client.ping()
        return {"status": "ok", "redis": "connected"}, 200
    except Exception as exc:
        logger.error("Health check failed: %s", exc)
        return {"status": "degraded", "redis": str(exc)}, 503


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    web_port = 8050
    logger.info("Starting web dashboard on port %d", web_port)
    # threaded=True required for SSE to serve multiple clients; Flask's dev
    # server is fine here — production would use gunicorn with gevent workers.
    app.run(host="0.0.0.0", port=web_port, debug=False, threaded=True)

"""
api_server/app.py
-----------------
Mock API server simulating a realistic backend with 4 endpoints.
Each endpoint has configurable latency and failure rates defined in settings.yaml.
This gives the analyser real traffic to capture and measure.
"""

import logging
import random
import time
import os
import yaml
from flask import Flask, jsonify

# ---------------------------------------------------------------------------
# Logging setup — writes to both console and the project log file
# ---------------------------------------------------------------------------
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    handlers=[
        logging.StreamHandler(),
        logging.FileHandler("/app/logs/api_server.log"),
    ],
)
logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Load configuration
# ---------------------------------------------------------------------------
def load_config() -> dict:
    """Load and return the project settings from settings.yaml."""
    config_path = os.environ.get("SETTINGS_PATH", "/app/config/settings.yaml")
    try:
        with open(config_path, "r") as f:
            config = yaml.safe_load(f)
        logger.info("Configuration loaded successfully from %s", config_path)
        return config
    except FileNotFoundError:
        logger.critical("settings.yaml not found at %s — cannot start", config_path)
        raise
    except yaml.YAMLError as e:
        logger.critical("Failed to parse settings.yaml: %s", e)
        raise


CONFIG = load_config()
ENDPOINTS_CFG = CONFIG["flask"]["endpoints"]

app = Flask(__name__)


# ---------------------------------------------------------------------------
# Helper
# ---------------------------------------------------------------------------
def simulate_endpoint(endpoint_key: str) -> tuple:
    """
    Simulate latency and random failures for a given endpoint.

    Args:
        endpoint_key: The route string, e.g. '/api/users'

    Returns:
        Tuple of (should_fail: bool, latency_ms: float)
    """
    cfg = ENDPOINTS_CFG.get(endpoint_key, {"latency_ms": 50, "failure_rate": 0.0})
    latency_ms = cfg["latency_ms"] + random.uniform(-10, 10)  # small jitter
    latency_ms = max(1, latency_ms)                            # never negative
    time.sleep(latency_ms / 1000.0)
    should_fail = random.random() < cfg["failure_rate"]
    return should_fail, latency_ms


# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------
@app.route("/api/users", methods=["GET"])
def get_users():
    """Return a mock list of users."""
    failed, latency = simulate_endpoint("/api/users")
    if failed:
        logger.warning("/api/users returning 500 (simulated failure)")
        return jsonify({"error": "Internal server error", "endpoint": "/api/users"}), 500
    return jsonify({
        "users": [
            {"id": 1, "name": "Alice", "role": "admin"},
            {"id": 2, "name": "Bob",   "role": "viewer"},
        ],
        "latency_ms": round(latency, 2),
    }), 200


@app.route("/api/products", methods=["GET"])
def get_products():
    """Return a mock product catalogue."""
    failed, latency = simulate_endpoint("/api/products")
    if failed:
        logger.warning("/api/products returning 500 (simulated failure)")
        return jsonify({"error": "Internal server error", "endpoint": "/api/products"}), 500
    return jsonify({
        "products": [
            {"id": 101, "name": "Widget A", "price": 9.99},
            {"id": 102, "name": "Widget B", "price": 24.99},
        ],
        "latency_ms": round(latency, 2),
    }), 200


@app.route("/api/orders", methods=["GET"])
def get_orders():
    """Return mock order data. Intentionally flaky — 10% failure rate."""
    failed, latency = simulate_endpoint("/api/orders")
    if failed:
        logger.warning("/api/orders returning 500 (simulated failure)")
        return jsonify({"error": "Internal server error", "endpoint": "/api/orders"}), 500
    return jsonify({
        "orders": [
            {"id": 9001, "user_id": 1, "total": 49.98, "status": "shipped"},
            {"id": 9002, "user_id": 2, "total": 9.99,  "status": "pending"},
        ],
        "latency_ms": round(latency, 2),
    }), 200


@app.route("/api/health", methods=["GET"])
def health_check():
    """Lightweight health check endpoint. Should always succeed."""
    failed, latency = simulate_endpoint("/api/health")
    if failed:
        return jsonify({"status": "unhealthy"}), 500
    return jsonify({"status": "ok", "latency_ms": round(latency, 2)}), 200


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------
if __name__ == "__main__":
    host = CONFIG["flask"].get("host", "0.0.0.0")
    port = CONFIG["flask"]["port"]
    logger.info("Starting mock API server on %s:%s", host, port)
    app.run(host=host, port=port, debug=CONFIG["flask"]["debug"])

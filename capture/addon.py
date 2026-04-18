"""
capture/addon.py
----------------
mitmproxy addon script that intercepts every HTTP request/response
passing through the proxy, extracts performance metrics, and writes
each request as a time-series data point to InfluxDB.

Run with:
    mitmdump --listen-host 127.0.0.1 --listen-port 8080 \
             --mode reverse:http://127.0.0.1:5000 \
             -s capture/addon.py
"""

import logging
import os
import time
import yaml
from influxdb_client import InfluxDBClient, Point, WritePrecision
from influxdb_client.client.write_api import SYNCHRONOUS
from mitmproxy import http

# ---------------------------------------------------------------------------
# Logging setup
# ---------------------------------------------------------------------------
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    handlers=[
        logging.StreamHandler(),
        logging.FileHandler("/app/logs/capture.log"),
    ],
)
logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Load configuration
# ---------------------------------------------------------------------------
def load_config() -> dict:
    """Load project settings from settings.yaml."""
    config_path = os.environ.get("SETTINGS_PATH", "/app/config/settings.yaml")
    try:
        with open(config_path, "r") as f:
            config = yaml.safe_load(f)
        logger.info("Configuration loaded from %s", config_path)
        return config
    except FileNotFoundError:
        logger.critical("settings.yaml not found at %s", config_path)
        raise
    except yaml.YAMLError as e:
        logger.critical("Failed to parse settings.yaml: %s", e)
        raise


CONFIG = load_config()
INFLUX_CFG = CONFIG["influxdb"]


# ---------------------------------------------------------------------------
# InfluxDB client — initialised once at addon load time
# ---------------------------------------------------------------------------
def init_influx_client():
    """
    Initialise and return the InfluxDB write API.
    Uses SYNCHRONOUS write mode so we know immediately if a write fails.
    """
    try:
        client = InfluxDBClient(
            url=INFLUX_CFG["url"],
            token=INFLUX_CFG["token"],
            org=INFLUX_CFG["org"],
        )
        write_api = client.write_api(write_options=SYNCHRONOUS)
        logger.info("InfluxDB client initialised — url=%s org=%s bucket=%s",
                    INFLUX_CFG["url"], INFLUX_CFG["org"], INFLUX_CFG["bucket"])
        return client, write_api
    except Exception as e:
        logger.critical("Failed to initialise InfluxDB client: %s", e)
        raise


INFLUX_CLIENT, WRITE_API = init_influx_client()


# ---------------------------------------------------------------------------
# mitmproxy Addon class
# ---------------------------------------------------------------------------
class APICapture:
    """
    mitmproxy addon that captures every HTTP request/response pair,
    computes latency, and stores the result in InfluxDB.
    """

    def request(self, flow: http.HTTPFlow) -> None:
        """
        Called when a request arrives at the proxy.
        Attach a start timestamp to the flow so we can compute latency later.
        """
        flow.request.timestamp_start_mono = time.monotonic()

    def response(self, flow: http.HTTPFlow) -> None:
        """
        Called when the response has been received from the upstream server.
        Compute latency, extract metadata, write to InfluxDB.
        """
        try:
            # --- Compute latency -----------------------------------------
            start_mono = getattr(flow.request, "timestamp_start_mono", None)
            if start_mono is not None:
                latency_ms = (time.monotonic() - start_mono) * 1000
            else:
                # Fallback: use mitmproxy's built-in timestamps
                latency_ms = (
                    flow.response.timestamp_end - flow.request.timestamp_start
                ) * 1000

            # --- Extract metadata ----------------------------------------
            method   = flow.request.method
            path     = flow.request.path
            status   = flow.response.status_code
            is_error = 1 if status >= 400 else 0

            logger.info(
                "Captured: %s %s  status=%d  latency=%.1fms",
                method, path, status, latency_ms,
            )

            # --- Build InfluxDB point -------------------------------------
            point = (
                Point("api_request")
                .tag("method", method)
                .tag("path", path)
                .tag("status_class", f"{status // 100}xx")
                .field("latency_ms", round(latency_ms, 3))
                .field("status_code", status)
                .field("is_error", is_error)
            )

            # --- Write to InfluxDB ----------------------------------------
            WRITE_API.write(
                bucket=INFLUX_CFG["bucket"],
                org=INFLUX_CFG["org"],
                record=point,
                write_precision=WritePrecision.NS,
            )

        except Exception as e:
            # Never let a capture failure crash the proxy
            logger.error("Failed to capture/write request: %s", e)


# ---------------------------------------------------------------------------
# Addon registration — mitmproxy discovers this automatically
# ---------------------------------------------------------------------------
addons = [APICapture()]

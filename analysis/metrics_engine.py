"""
metrics_engine.py — Background metrics computation process.

Polls InfluxDB every N seconds, computes per-endpoint statistics
(P95 latency, mean latency, error rate, Z-score anomaly detection),
and publishes a JSON summary to Redis pub/sub for downstream consumers.
"""

import json
import logging
import logging.handlers
import sys
import time
from pathlib import Path
from typing import Any

import numpy as np
import redis
import yaml
from telegram_alert import maybe_alert
from influxdb_client import InfluxDBClient


# ---------------------------------------------------------------------------
# Configuration loading
# ---------------------------------------------------------------------------

def load_config(config_path: str = "config/settings.yaml") -> dict[str, Any]:
    """Load and return the YAML configuration file.

    Args:
        config_path: Path to the settings.yaml file, relative to CWD.

    Returns:
        Parsed configuration dictionary.

    Raises:
        FileNotFoundError: If settings.yaml does not exist.
        yaml.YAMLError: If the file is malformed.
    """
    path = Path(config_path)
    if not path.exists():
        raise FileNotFoundError(f"Config file not found: {path.resolve()}")
    with path.open("r") as fh:
        return yaml.safe_load(fh)


# ---------------------------------------------------------------------------
# Logging setup
# ---------------------------------------------------------------------------

def setup_logging(cfg: dict[str, Any]) -> logging.Logger:
    """Configure root logger with both file and stdout handlers.

    Args:
        cfg: Full application config dict (reads cfg['logging']).

    Returns:
        Configured Logger instance for this module.
    """
    log_cfg = cfg.get("logging", {})
    level_name: str = log_cfg.get("level", "INFO").upper()
    level = getattr(logging, level_name, logging.INFO)
    log_file: str = log_cfg.get("file", "/app/logs/analyser.log")

    Path(log_file).parent.mkdir(parents=True, exist_ok=True)

    formatter = logging.Formatter(
        fmt="%(asctime)s [%(levelname)s] %(name)s — %(message)s",
        datefmt="%Y-%m-%dT%H:%M:%S",
    )

    file_handler = logging.handlers.RotatingFileHandler(
        log_file, maxBytes=5 * 1024 * 1024, backupCount=3
    )
    file_handler.setFormatter(formatter)

    stream_handler = logging.StreamHandler(sys.stdout)
    stream_handler.setFormatter(formatter)

    root = logging.getLogger()
    root.setLevel(level)
    root.addHandler(file_handler)
    root.addHandler(stream_handler)

    return logging.getLogger("metrics_engine")


# ---------------------------------------------------------------------------
# InfluxDB query helpers
# ---------------------------------------------------------------------------

FLUX_QUERY_TEMPLATE = """
from(bucket: "{bucket}")
  |> range(start: -{window}s)
  |> filter(fn: (r) => r._measurement == "api_request")
  |> filter(fn: (r) =>
      r._field == "latency_ms" or
      r._field == "status_code" or
      r._field == "is_error"
  )
  |> pivot(rowKey: ["_time", "path", "method", "status_class"],
           columnKey: ["_field"],
           valueColumn: "_value")
  |> keep(columns: ["_time", "path", "method", "status_class",
                    "latency_ms", "status_code", "is_error"])
"""


def fetch_recent_requests(
    query_api,
    bucket: str,
    window_seconds: int,
    logger: logging.Logger,
) -> list[dict[str, Any]]:
    """Query InfluxDB for all api_request points within the time window.

    Pivots the three fields (latency_ms, status_code, is_error) into
    columns so each row represents one request.

    Args:
        query_api: InfluxDB QueryApi instance.
        bucket: Bucket name to query.
        window_seconds: How many seconds back to look.
        logger: Logger instance.

    Returns:
        List of record dicts with keys: path, method, status_class,
        latency_ms, status_code, is_error.
    """
    flux = FLUX_QUERY_TEMPLATE.format(bucket=bucket, window=window_seconds)
    records: list[dict[str, Any]] = []

    try:
        tables = query_api.query(flux)
        for table in tables:
            for row in table.records:
                values = row.values
                records.append(
                    {
                        "path": values.get("path", "unknown"),
                        "method": values.get("method", "GET"),
                        "status_class": values.get("status_class", "unknown"),
                        "latency_ms": float(values.get("latency_ms") or 0.0),
                        "status_code": int(values.get("status_code") or 0),
                        "is_error": bool(values.get("is_error") or False),
                    }
                )
    except Exception:
        logger.exception("InfluxDB query failed")

    return records


# ---------------------------------------------------------------------------
# Statistics computation
# ---------------------------------------------------------------------------

def compute_endpoint_stats(
    records: list[dict[str, Any]],
    zscore_threshold: float,
    error_rate_threshold: float,
    logger: logging.Logger,
) -> dict[str, dict[str, Any]]:
    """Compute per-endpoint metrics from a flat list of request records.

    For each unique path:
    - request_count     — total requests in window
    - error_count       — requests where is_error is True
    - error_rate        — error_count / request_count
    - mean_latency_ms   — arithmetic mean of latency values
    - p95_latency_ms    — 95th-percentile latency (numpy.percentile)
    - latest_latency_ms — most recent latency value in window
    - zscore            — Z-score of latest_latency vs window distribution
    - anomaly           — True if |zscore| >= zscore_threshold
    - critical          — True if error_rate >= error_rate_threshold

    Z-score is undefined when std == 0 (all latencies identical); in that
    case zscore is 0.0 and anomaly is False.

    Args:
        records: Output of fetch_recent_requests().
        zscore_threshold: Flag anomaly if |z| >= this value.
        error_rate_threshold: Flag critical if error_rate >= this value.
        logger: Logger instance.

    Returns:
        Dict keyed by path, values are per-endpoint stat dicts.
    """
    # Group records by path
    groups: dict[str, list[dict[str, Any]]] = {}
    for rec in records:
        groups.setdefault(rec["path"], []).append(rec)

    stats: dict[str, dict[str, Any]] = {}

    for path, path_records in groups.items():
        latencies = np.array([r["latency_ms"] for r in path_records], dtype=np.float64)
        errors = [r["is_error"] for r in path_records]

        request_count = len(path_records)
        error_count = int(np.sum(errors))
        error_rate = error_count / request_count if request_count > 0 else 0.0

        mean_latency = float(np.mean(latencies))
        p95_latency = float(np.percentile(latencies, 95))
        latest_latency = float(latencies[-1])  # Records arrive in time order

        # Z-score: how many standard deviations is the latest value from mean
        std = float(np.std(latencies))
        if std > 0.0:
            zscore = (latest_latency - mean_latency) / std
        else:
            zscore = 0.0

        anomaly = abs(zscore) >= zscore_threshold
        critical = error_rate >= error_rate_threshold

        if anomaly:
            logger.warning(
                "ANOMALY detected on %s — latest=%.1fms mean=%.1fms "
                "std=%.1fms z=%.2f (threshold=%.1f)",
                path, latest_latency, mean_latency, std, zscore, zscore_threshold,
            )
        if critical:
            logger.warning(
                "CRITICAL error rate on %s — %.1f%% errors (%d/%d) "
                "(threshold=%.1f%%)",
                path, error_rate * 100, error_count, request_count,
                error_rate_threshold * 100,
            )

        stats[path] = {
            "request_count": request_count,
            "error_count": error_count,
            "error_rate": round(error_rate, 4),
            "mean_latency_ms": round(mean_latency, 2),
            "p95_latency_ms": round(p95_latency, 2),
            "latest_latency_ms": round(latest_latency, 2),
            "zscore": round(zscore, 4),
            "anomaly": anomaly,
            "critical": critical,
        }

    return stats


# ---------------------------------------------------------------------------
# Redis publish
# ---------------------------------------------------------------------------

def publish_metrics(
    redis_client: redis.Redis,
    channel: str,
    endpoint_stats: dict[str, dict[str, Any]],
    timestamp: float,
    logger: logging.Logger,
) -> None:
    """Serialise and publish the metrics payload to a Redis channel.

    Payload schema:
    {
        "timestamp": <unix epoch float>,
        "endpoints": {
            "/api/users": { ...stats... },
            ...
        }
    }

    Args:
        redis_client: Connected Redis client.
        channel: Redis pub/sub channel name.
        endpoint_stats: Output of compute_endpoint_stats().
        timestamp: Unix timestamp for this snapshot.
        logger: Logger instance.
    """
    payload = {
        "timestamp": round(timestamp, 3),
        "endpoints": endpoint_stats,
    }
    try:
        message = json.dumps(payload)
        subscriber_count = redis_client.publish(channel, message)
        logger.debug(
            "Published metrics to '%s' — %d endpoint(s), %d subscriber(s)",
            channel, len(endpoint_stats), subscriber_count,
        )
    except Exception:
        logger.exception("Failed to publish metrics to Redis channel '%s'", channel)


# ---------------------------------------------------------------------------
# Main polling loop
# ---------------------------------------------------------------------------

def run_polling_loop(cfg: dict[str, Any], logger: logging.Logger) -> None:
    """Initialise clients and run the metrics polling loop indefinitely.

    Connects to InfluxDB and Redis, then polls on every poll_interval_seconds.
    Handles transient connection errors gracefully — logs and retries next tick.

    Args:
        cfg: Full application config dict.
        logger: Logger instance.
    """
    influx_cfg = cfg["influxdb"]
    redis_cfg = cfg["redis"]
    analysis_cfg = cfg["analysis"]

    poll_interval: int = int(analysis_cfg["poll_interval_seconds"])
    window_seconds: int = int(analysis_cfg["latency_window_seconds"])
    zscore_threshold: float = float(analysis_cfg["zscore_threshold"])
    error_rate_threshold: float = float(analysis_cfg["error_rate_threshold"])
    redis_channel: str = redis_cfg["channel"]
    bucket: str = influx_cfg["bucket"]

    # --- InfluxDB client ---
    logger.info(
        "Connecting to InfluxDB at %s (org=%s, bucket=%s)",
        influx_cfg["url"], influx_cfg["org"], bucket,
    )
    influx_client = InfluxDBClient(
        url=influx_cfg["url"],
        token=influx_cfg["token"],
        org=influx_cfg["org"],
        timeout=10_000,  # 10 s per query
    )
    query_api = influx_client.query_api()

    # --- Redis client ---
    logger.info(
        "Connecting to Redis at %s:%s (db=%s, channel=%s)",
        redis_cfg["host"], redis_cfg["port"], redis_cfg["db"], redis_channel,
    )
    redis_client = redis.Redis(
        host=redis_cfg["host"],
        port=int(redis_cfg["port"]),
        db=int(redis_cfg["db"]),
        socket_connect_timeout=5,
        socket_timeout=5,
        decode_responses=True,
    )

    # Validate Redis connection before entering the loop
    try:
        redis_client.ping()
        logger.info("Redis connection verified (PONG received)")
    except redis.ConnectionError:
        logger.exception("Cannot reach Redis — aborting startup")
        sys.exit(1)

    logger.info(
        "Metrics engine running — poll_interval=%ds window=%ds "
        "zscore_threshold=%.1f error_rate_threshold=%.2f",
        poll_interval, window_seconds, zscore_threshold, error_rate_threshold,
    )

    while True:
        tick_start = time.monotonic()

        try:
            records = fetch_recent_requests(query_api, bucket, window_seconds, logger)

            if not records:
                logger.info("No records returned from InfluxDB — nothing to publish")
            else:
                logger.info("Fetched %d request records from InfluxDB", len(records))
                endpoint_stats = compute_endpoint_stats(
                    records, zscore_threshold, error_rate_threshold, logger
                )
                publish_metrics(
                    redis_client, redis_channel, endpoint_stats, time.time(), logger
                )
                for _path, _ep in endpoint_stats.items():
                    maybe_alert(
                        cfg=cfg,
                        endpoint=_path,
                        is_critical=_ep["critical"],
                        error_rate=_ep["error_rate"],
                        mean_latency_ms=_ep["mean_latency_ms"],
                        timestamp=time.time(),
                    )
                logger.info(
                    "Metrics published for %d endpoint(s): %s",
                    len(endpoint_stats),
                    ", ".join(endpoint_stats.keys()),
                )

        except Exception:
            # Catch-all so a single bad poll never kills the process
            logger.exception("Unexpected error during poll cycle — will retry next tick")

        # Sleep for the remainder of the poll interval
        elapsed = time.monotonic() - tick_start
        sleep_time = max(0.0, poll_interval - elapsed)
        time.sleep(sleep_time)


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    try:
        config = load_config("config/settings.yaml")
    except (FileNotFoundError, yaml.YAMLError) as exc:
        print(f"FATAL: could not load config — {exc}", file=sys.stderr)
        sys.exit(1)

    log = setup_logging(config)
    log.info("=== Metrics Engine starting ===")

    try:
        run_polling_loop(config, log)
    except KeyboardInterrupt:
        log.info("Metrics Engine stopped by user (KeyboardInterrupt)")
    except Exception:
        log.exception("Fatal error in metrics engine — exiting")
        sys.exit(1)

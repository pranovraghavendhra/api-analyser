"""
load_gen.py
-----------
Async load generator using aiohttp + asyncio.
Sends concurrent HTTP requests to the mock API server at a configurable
rate and logs every result. This is the traffic source that mitmproxy
will intercept and analyse.

NOT using threading. NOT using the requests library.
Pure asyncio with aiohttp for proper async concurrency.
"""

import asyncio
import logging
import time
import yaml
import aiohttp

# ---------------------------------------------------------------------------
# Logging setup
# ---------------------------------------------------------------------------
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    handlers=[
        logging.StreamHandler(),
        logging.FileHandler("/home/raspberrypi/api-analyser/logs/load_gen.log"),
    ],
)
logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Load configuration
# ---------------------------------------------------------------------------
def load_config() -> dict:
    """Load and return project settings from settings.yaml."""
    config_path = "/home/raspberrypi/api-analyser/config/settings.yaml"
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
LG_CFG = CONFIG["load_generator"]

# Endpoints to cycle through
ENDPOINTS = ["/api/users", "/api/products", "/api/orders", "/api/health"]

# ---------------------------------------------------------------------------
# Core async worker
# ---------------------------------------------------------------------------
async def send_request(
    session: aiohttp.ClientSession,
    base_url: str,
    endpoint: str,
    worker_id: int,
) -> None:
    """
    Send a single GET request and log the result.

    Args:
        session:    Shared aiohttp session
        base_url:   e.g. http://127.0.0.1:5000
        endpoint:   e.g. /api/users
        worker_id:  Which concurrent worker is sending this
    """
    url = f"{base_url}{endpoint}"
    start = time.monotonic()
    try:
        async with session.get(url, timeout=aiohttp.ClientTimeout(total=10)) as resp:
            elapsed_ms = (time.monotonic() - start) * 1000
            logger.info(
                "worker=%d  %s  status=%d  latency=%.1fms",
                worker_id, endpoint, resp.status, elapsed_ms,
            )
    except aiohttp.ClientError as e:
        elapsed_ms = (time.monotonic() - start) * 1000
        logger.error(
            "worker=%d  %s  ERROR after %.1fms: %s",
            worker_id, endpoint, elapsed_ms, e,
        )
    except asyncio.TimeoutError:
        logger.error("worker=%d  %s  TIMEOUT after 10s", worker_id, endpoint)


# ---------------------------------------------------------------------------
# Worker loop — each worker runs independently at the configured RPS
# ---------------------------------------------------------------------------
async def worker_loop(
    worker_id: int,
    base_url: str,
    rps: float,
    duration: float,
) -> None:
    """
    Continuously send requests for `duration` seconds at `rps` rate.

    Args:
        worker_id:  Identifier for logging
        base_url:   Target base URL
        rps:        Target requests per second for this worker
        duration:   How long to run in seconds
    """
    interval = 1.0 / rps
    deadline = time.monotonic() + duration
    endpoint_index = worker_id % len(ENDPOINTS)  # each worker starts on different endpoint

    connector = aiohttp.TCPConnector(limit=10)
    async with aiohttp.ClientSession(connector=connector) as session:
        while time.monotonic() < deadline:
            endpoint = ENDPOINTS[endpoint_index % len(ENDPOINTS)]
            await send_request(session, base_url, endpoint, worker_id)
            endpoint_index += 1
            await asyncio.sleep(interval)

    logger.info("Worker %d finished", worker_id)


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------
async def main() -> None:
    """Spawn all concurrent workers and wait for them to complete."""
    base_url = f"{LG_CFG['target_host']}:{LG_CFG['target_port']}"
    rps = LG_CFG["requests_per_second"]
    duration = LG_CFG["duration_seconds"]
    concurrency = LG_CFG["concurrency"]

    # Divide RPS across workers
    rps_per_worker = rps / concurrency

    logger.info(
        "Starting load generator: %d workers, %.1f RPS each, target=%s, duration=%ds",
        concurrency, rps_per_worker, base_url, duration,
    )

    tasks = [
        asyncio.create_task(worker_loop(i, base_url, rps_per_worker, duration))
        for i in range(concurrency)
    ]
    await asyncio.gather(*tasks)
    logger.info("Load generation complete")


if __name__ == "__main__":
    asyncio.run(main())

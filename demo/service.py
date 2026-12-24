"""A small real web service to try Infra-Ops on.

It takes a connection from a pool for every request. When LEAK_AFTER_SECONDS is set, it starts
losing connections after that long. Once the pool is empty, most requests fail, and they keep
failing until the process restarts, the way a real connection leak behaves.

Nothing here talks to Infra-Ops. It only exposes metrics and writes logs, like any service.
"""

import json
import logging
import os
import random
import sys
import threading
import time
import urllib.error
import urllib.request
from contextlib import asynccontextmanager

from fastapi import FastAPI, Response
from fastapi.responses import JSONResponse
from prometheus_client import CONTENT_TYPE_LATEST, Counter, Histogram, generate_latest

NAME = os.environ.get("SERVICE_NAME", "demo")
LEAK_AFTER_SECONDS = float(os.environ.get("LEAK_AFTER_SECONDS", "0"))
POOL_SIZE = 10
STARTED = time.monotonic()

REQUESTS = Counter("http_requests_total", "HTTP requests", ["method", "path", "status"])
LATENCY = Histogram("http_request_duration_seconds", "HTTP request duration", ["path"])


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        return json.dumps(
            {"level": record.levelname, "service": NAME, "message": record.getMessage()}
        )


handler = logging.StreamHandler(sys.stdout)
handler.setFormatter(JsonFormatter())
log = logging.getLogger("demo")
log.setLevel(logging.INFO)
log.addHandler(handler)


class Pool:
    """A connection pool whose connections can be lost."""

    def __init__(self, size: int):
        self._free = threading.Semaphore(size)
        self._leaked = 0

    def leaking(self) -> bool:
        return 0 < LEAK_AFTER_SECONDS < time.monotonic() - STARTED

    def acquire(self) -> bool:
        return self._free.acquire(timeout=0.25)

    def release(self) -> None:
        if self.leaking() and self._leaked < POOL_SIZE - 1 and random.random() < 0.2:
            self._leaked += 1
            log.warning("Connection was not returned to the database pool")
            return
        self._free.release()


pool = Pool(POOL_SIZE)


@asynccontextmanager
async def lifespan(_: FastAPI):
    threading.Thread(target=generate_traffic, daemon=True).start()
    yield


app = FastAPI(title=NAME, lifespan=lifespan)


@app.get("/work")
def work() -> Response:
    started = time.monotonic()
    if pool.acquire():
        time.sleep(random.uniform(0.05, 0.15))
        pool.release()
        status, body = 200, {"status": "ok"}
    else:
        log.error("Database connection pool exhausted: no free connection after 250 ms")
        status, body = 500, {"error": "no database connection"}
    REQUESTS.labels("GET", "/work", str(status)).inc()
    LATENCY.labels("/work").observe(time.monotonic() - started)
    return JSONResponse(body, status_code=status)


@app.get("/metrics")
def metrics() -> Response:
    return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)


def generate_traffic() -> None:
    """Send this service real HTTP requests, about 12 a second."""

    def visitor() -> None:
        while True:
            time.sleep(random.uniform(0.2, 0.6))
            try:
                urllib.request.urlopen("http://127.0.0.1:8000/work", timeout=5).close()
            except urllib.error.HTTPError:
                pass  # the service already logged and counted it
            except OSError:
                time.sleep(1)  # still starting

    for _ in range(6):
        threading.Thread(target=visitor, daemon=True).start()


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host="0.0.0.0", port=8000, log_level="warning", access_log=False)

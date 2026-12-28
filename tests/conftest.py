import json
import os
import re
import time
from datetime import UTC, datetime, timedelta

import httpx
import pytest

from infraops.config import Config
from infraops.core.engine import Engine
from infraops.db import Database, migrate
from infraops.models import Base, Service
from infraops.sources.docker import Docker
from infraops.sources.loki import Loki
from infraops.sources.ollama import Ollama
from infraops.sources.prometheus import Prometheus, default_queries


class World:
    """Stands in for the network: the real clients talk to it over HTTP."""

    def __init__(self):
        self.error_pct = 0.0
        self.up = 1
        self.traffic = 10.0
        self.alerts = []
        self.logs = []
        self.restarts = []
        self.docker_status = 204
        self.container = {"Status": "running", "ExitCode": 0, "OOMKilled": False}
        self.restart_count = 0
        self.installed = ["qwen2.5:7b", "nomic-embed-text:latest"]
        self.pull_error = ""
        self.pulled = []
        self.prometheus_down = self.loki_down = self.model_down = False
        self.replies = {}
        self.prompts = []
        self.queries = []

    def prometheus(self, request: httpx.Request) -> httpx.Response:
        if self.prometheus_down:
            raise httpx.ConnectError("down")
        path = request.url.path
        if path.endswith("/alerts"):
            return httpx.Response(200, json={"status": "success", "data": {"alerts": self.alerts}})
        if path.endswith("/targets"):
            targets = [{"labels": {"job": j}, "health": "up"} for j in ("checkout", "catalog")]
            return httpx.Response(
                200, json={"status": "success", "data": {"activeTargets": targets}}
            )
        query = request.url.params.get("query", "")
        if "((" in query:
            return httpx.Response(400, json={"status": "error", "error": "parse error"})
        if query.startswith("min(up"):
            value = self.up
        elif query.startswith("100 *"):
            value = self.error_pct
        elif query.startswith("1000 *"):
            value = 120
        else:
            value = self.traffic
        result = [] if value is None else [{"value": [0, str(value)]}]
        return httpx.Response(
            200, json={"status": "success", "data": {"resultType": "vector", "result": result}}
        )

    def loki(self, request: httpx.Request) -> httpx.Response:
        if self.loki_down:
            raise httpx.ConnectError("down")
        query = request.url.params.get("query", "")
        self.queries.append(query)
        found = re.search(r'\|= (".*")$', query)
        lines = [line for line in self.logs if not found or json.loads(found[1]) in line]
        now = time.time_ns()
        values = [[str(now + n), line] for n, line in enumerate(lines)]
        return httpx.Response(200, json={"data": {"result": [{"values": values}]}})

    def docker(self, request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            self.restarts.append(request.url.path)
            return httpx.Response(self.docker_status, text="" if self.docker_status < 400 else "no")
        if request.url.path.endswith("/json") and "/id-" in request.url.path:
            started = (datetime.now(UTC) - timedelta(seconds=30)).isoformat()
            return httpx.Response(
                200,
                json={
                    "State": {"StartedAt": started, **self.container},
                    "RestartCount": self.restart_count,
                    "HostConfig": {"RestartPolicy": {"Name": "no"}},
                },
            )
        return httpx.Response(
            200,
            json=[
                {
                    "Id": f"id-{name}",
                    "Names": [f"/infraops-{name}-1"],
                    "State": self.container["Status"],
                    "Labels": {"com.docker.compose.service": name},
                }
                for name in ("checkout", "catalog")
            ],
        )

    def ollama(self, request: httpx.Request) -> httpx.Response:
        if self.model_down:
            raise httpx.ConnectError("down")
        if request.url.path == "/api/tags":
            return httpx.Response(200, json={"models": [{"name": n} for n in self.installed]})
        body = json.loads(request.content)
        if request.url.path == "/api/pull":
            self.pulled.append(body["model"])
            if self.pull_error:
                return httpx.Response(200, text=json.dumps({"error": self.pull_error}))
            self.installed.append(body["model"])
            steps = [{"status": "a", "digest": "x", "total": 100, "completed": n} for n in (5, 100)]
            return httpx.Response(200, text="\n".join(json.dumps(s) for s in steps))
        if body["model"] not in {name.removesuffix(":latest") for name in self.installed}:
            return httpx.Response(404, json={"error": "model not found"})
        if request.url.path == "/api/embed":
            return httpx.Response(200, json={"embeddings": [[1.0, 0.0]]})
        self.prompts.append(body["messages"])
        if "format" not in body:
            text = json.dumps({"message": {"content": "All good."}})
            return httpx.Response(200, text=text)
        reply = self.replies[body["format"]["title"]]
        if isinstance(reply, list):
            reply = reply.pop(0) if len(reply) > 1 else reply[0]
        content = reply if isinstance(reply, str) else json.dumps(reply)
        return httpx.Response(200, json={"message": {"content": content}})

    def fail(self):
        self.error_pct = 40.0
        self.logs = [
            json.dumps({"level": "ERROR", "message": f"Pool exhausted after {n} ms"})
            for n in range(30)
        ]

    def recover(self):
        self.error_pct, self.logs = 0.0, []


GOOD_REPLIES = {
    "Hypothesis": {
        "cause": "The connection pool is leaking",
        "reasoning": "The pool runs out.",
        "log_searches": ["Pool exhausted"],
    },
    "Verdict": {"explanation": "The lines match.", "supported": True},
    "Diagnosis": {
        "explanation": "Connections are held in memory.",
        "location": "in_memory_state",
        "lasting_fix": "Return connections in a finally block.",
    },
}


@pytest.fixture
def world():
    world = World()
    world.replies = json.loads(json.dumps(GOOD_REPLIES))
    return world


@pytest.fixture
def config(tmp_path):
    url = os.environ.get("TEST_DATABASE_URL") or f"sqlite:///{tmp_path}/test.db"
    return Config(
        _env_file=None,
        database_url=url,
        docker_host="tcp://docker:2375",
        setup_code="let-me-in",
        public_url="http://testserver",
        ollama_model="qwen2.5:7b",
        notify_webhook_url="",
    )


@pytest.fixture
def db(config):
    database = Database(config.database_url)
    if not config.database_url.startswith("sqlite"):
        from sqlalchemy import text

        with database.engine.begin() as connection:
            connection.execute(text("DROP SCHEMA public CASCADE; CREATE SCHEMA public"))
    migrate(config.database_url)
    assert Base.metadata.tables
    yield database
    database.engine.dispose()


@pytest.fixture
def engine(config, db, world):
    engine = Engine(
        config,
        db,
        prometheus=Prometheus("http://prom", httpx.MockTransport(world.prometheus)),
        loki=Loki("http://loki", httpx.MockTransport(world.loki)),
        docker=Docker(config.docker_host, httpx.MockTransport(world.docker)),
        ollama=Ollama("http://ollama", 5, httpx.MockTransport(world.ollama)),
    )
    engine.queued = []
    submit = engine._investigations.submit

    def remember(*args):
        engine.queued.append(submit(*args))
        return engine.queued[-1]

    engine._investigations.submit = remember
    yield engine
    engine.stop()
    # stop() leaves a running investigation behind on purpose. Here it would still be using the
    # database while the next test wipes it.
    engine._investigations.shutdown(wait=True)


@pytest.fixture
def settle(engine):
    """Wait for background work, without sleeping."""

    def wait():
        while engine.queued:
            engine.queued.pop().result(10)
        engine._fixes.submit(lambda: None).result(10)
        engine._fixes.submit(lambda: None).result(10)

    return wait


@pytest.fixture
def service(db):
    with db.session() as session:
        service = Service(
            name="checkout",
            job="checkout",
            container="checkout",
            allow_restart=True,
            log_selector='{compose_service="checkout"}',
            **default_queries("checkout"),
        )
        session.add(service)
    return service

"""Read-only Prometheus client."""

import math

import httpx

from . import SourceError


class Prometheus:
    def __init__(self, base_url: str, transport: httpx.BaseTransport | None = None):
        self.base_url = base_url
        self._http = httpx.Client(base_url=base_url, timeout=8, transport=transport)

    def _get(self, path: str, params: dict | None = None):
        try:
            response = self._http.get(path, params=params)
            body = response.json()
        except (httpx.HTTPError, ValueError) as error:
            raise SourceError(f"Prometheus can't be reached at {self.base_url}.") from error
        if response.status_code >= 400 or body.get("status") != "success":
            raise SourceError(
                f"Prometheus rejected the query: {body.get('error', 'no reason given')}"
            )
        return body["data"]

    def value(self, query: str) -> float | None:
        """The single number a query returns, or None when there is no data."""
        data = self._get("/api/v1/query", {"query": query})
        if data["resultType"] == "scalar":
            raw = data["result"][1]
        elif data["resultType"] == "vector":
            if not data["result"]:
                return None
            if len(data["result"]) > 1:
                raise SourceError("The query returns several series. Wrap it in sum() or max().")
            raw = data["result"][0]["value"][1]
        else:
            raise SourceError("The query must return a single number.")
        number = float(raw)
        return number if math.isfinite(number) else None

    def firing_alerts(self) -> list[dict]:
        alerts = self._get("/api/v1/alerts")["alerts"]
        return [a for a in alerts if a.get("state") == "firing"]

    def jobs(self) -> dict[str, bool]:
        """Every scraped job, and whether all of its targets are up."""
        jobs: dict[str, bool] = {}
        for target in self._get("/api/v1/targets", {"state": "active"})["activeTargets"]:
            name = target["labels"]["job"]
            jobs[name] = jobs.get(name, True) and target["health"] == "up"
        return dict(sorted(jobs.items()))

    def check(self) -> None:
        self._get("/api/v1/status/buildinfo")


def promql_string(value: str) -> str:
    """Quote a value for a PromQL or LogQL string, so it can't change the query."""
    escaped = value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")
    return f'"{escaped}"'


def default_queries(job: str) -> dict[str, str]:
    """Queries for services that expose the conventional http_* metrics."""
    selector = f"job={promql_string(job)}"
    total = f"sum(rate(http_requests_total{{{selector}}}[1m]))"
    failed = f'sum(rate(http_requests_total{{{selector},status=~"5.."}}[1m]))'
    return {
        "error_query": f"100 * ({failed} or vector(0)) / ({total} > 0)",
        "latency_query": (
            "1000 * histogram_quantile(0.95, sum by (le) "
            f"(rate(http_request_duration_seconds_bucket{{{selector}}}[1m])))"
        ),
        "traffic_query": total,
    }

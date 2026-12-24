"""Read-only Loki client."""

import json
import re
import time
from dataclasses import dataclass

import httpx

from . import SourceError
from .prometheus import promql_string

ERROR_FILTER = r'|~ "(?i)\\b(error|fatal|critical|panic|exception)\\b"'
WARNING_FILTER = r'|~ "(?i)\\b(warn|warning|error|fatal|critical|panic|exception)\\b"'
_VOLATILE = [
    (re.compile(r"\b[0-9a-f]{8}-[0-9a-f-]{27,}\b", re.I), "<id>"),
    (re.compile(r"\b0x[0-9a-f]+\b|\b[0-9a-f]{12,}\b", re.I), "<id>"),
    (re.compile(r"\d+(?:\.\d+)*"), "<n>"),
]


@dataclass(frozen=True)
class LogPattern:
    """A group of log messages that differ only in numbers and ids."""

    pattern: str
    count: int
    example: str


def message_of(line: str) -> str:
    """The human part of a log line: the message field of JSON logs, or the line itself."""
    try:
        record = json.loads(line)
    except ValueError:
        return line.strip()
    if isinstance(record, dict):
        for key in ("message", "msg", "error", "event"):
            if isinstance(record.get(key), str):
                return record[key].strip()
    return line.strip()


def normalise(message: str) -> str:
    for expression, replacement in _VOLATILE:
        message = expression.sub(replacement, message)
    return message[:300]


def group_patterns(lines: list[str]) -> list[LogPattern]:
    groups: dict[str, list[str]] = {}
    for line in lines:
        message = message_of(line)
        groups.setdefault(normalise(message), []).append(message)
    patterns = [LogPattern(p, len(found), found[0][:300]) for p, found in groups.items()]
    return sorted(patterns, key=lambda p: p.count, reverse=True)


class Loki:
    def __init__(self, base_url: str, transport: httpx.BaseTransport | None = None):
        self.base_url = base_url
        self._http = httpx.Client(base_url=base_url, timeout=10, transport=transport)

    def _get(self, path: str, params: dict | None = None):
        try:
            response = self._http.get(path, params=params)
        except httpx.HTTPError as error:
            raise SourceError(f"Loki can't be reached at {self.base_url}.") from error
        if response.status_code >= 400:
            raise SourceError(f"Loki rejected the request: {response.text.strip()[:200]}")
        return response

    def _lines(self, query: str, minutes: int, limit: int) -> list[str]:
        now = time.time_ns()
        response = self._get(
            "/loki/api/v1/query_range",
            {"query": query, "limit": limit, "start": now - minutes * 60 * 10**9, "end": now},
        )
        streams = response.json()["data"]["result"]
        entries = [entry for stream in streams for entry in stream["values"]]
        entries.sort(key=lambda entry: int(entry[0]), reverse=True)
        return [entry[1] for entry in entries]

    def errors(
        self, selector: str, minutes: int, limit: int = 500, warnings: bool = False
    ) -> list[LogPattern]:
        """Recent error messages, grouped so that repeats show up as a count."""
        wanted = WARNING_FILTER if warnings else ERROR_FILTER
        return group_patterns(self._lines(f"{selector} {wanted}", minutes, limit))

    def search(self, selector: str, text: str, minutes: int, limit: int = 200) -> list[LogPattern]:
        """Lines containing the exact text. The text is quoted, never interpreted."""
        return group_patterns(self._lines(f"{selector} |= {promql_string(text)}", minutes, limit))

    def check(self) -> None:
        self._get("/loki/api/v1/labels")

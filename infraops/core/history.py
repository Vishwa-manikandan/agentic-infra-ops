"""The charts on a service's page, computed from its stored readings."""

import math
from dataclasses import dataclass
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..models import Incident, Sample, Service

PERIODS = {
    "1h": ("1 hour", timedelta(hours=1)),
    "24h": ("24 hours", timedelta(hours=24)),
    "7d": ("7 days", timedelta(days=7)),
}
POINTS = 120


@dataclass(frozen=True)
class Point:
    at: datetime
    left: float  # percent of the chart's width
    values: tuple[float | None, ...]  # failing %, response time in ms, requests per second


@dataclass(frozen=True)
class Chart:
    title: str
    empty: str
    line: str  # SVG path in a 100 by 100 box
    area: str
    top: str  # the label of the highest value on the axis
    middle: str
    tops: list[float | None]  # each point's distance from the top, in percent
    texts: list[str]
    limit: float | None = None
    limit_text: str = ""


def nice_ceiling(value: float) -> float:
    """The next round number, so that the axis has readable labels."""
    if value <= 0:
        return 1.0
    size = 10 ** math.floor(math.log10(value))
    return next(step * size for step in (1, 2, 4, 5, 10) if value <= step * size * 1.0001)


def _mean(values: list[float | None]) -> float | None:
    known = [v for v in values if v is not None]
    return sum(known) / len(known) if known else None


def group(rows: list, start: datetime, span: timedelta) -> list[Point]:
    """Average the readings into at most POINTS points, at the times they were really taken."""
    slots: dict[int, list] = {}
    for row in rows:
        slots.setdefault(int((row[0] - start) / span * POINTS), []).append(row)
    points = []
    for slot in sorted(slots):
        found = slots[slot]
        at = found[0][0] + (found[-1][0] - found[0][0]) / 2
        values = tuple(_mean([row[n] for row in found]) for n in (1, 2, 3))
        points.append(Point(at, round(100 * ((at - start) / span), 2), values))
    return points


def draw(
    points: list[Point],
    column: int,
    longest_gap: timedelta,
    *,
    title: str,
    unit: str,
    empty: str,
    limit: float | None = None,
    most: float = math.inf,
) -> Chart:
    values = [p.values[column] for p in points]
    highest = nice_ceiling(max([v for v in values if v is not None] + [1.25 * (limit or 0)]))
    highest = min(highest, most)

    def text(value: float | None) -> str:
        if value is None:
            return "No data"
        return (
            f"{value:.0f}{unit}" if value >= 100 or value == round(value) else f"{value:.1f}{unit}"
        )

    tops = [None if v is None else round(100 - 100 * v / highest, 2) for v in values]
    # A break in the readings is a break in the line, never a straight line across it.
    runs: list[list[tuple[float, float]]] = []
    before: datetime | None = None
    for point, top in zip(points, tops, strict=True):
        if top is None:
            continue
        if before is None or point.at - before > longest_gap:
            runs.append([])
        runs[-1].append((point.left, top))
        before = point.at
    lines = ["M" + "L".join(f"{x} {y}" for x, y in run) + "h0" for run in runs]
    areas = [f"{line}V100H{run[0][0]}Z" for line, run in zip(lines, runs, strict=True)]
    return Chart(
        title=title,
        empty=empty,
        line="".join(lines),
        area="".join(areas),
        top=text(highest),
        middle=text(highest / 2),
        tops=tops,
        texts=[text(v) for v in values],
        limit=None if limit is None else round(100 - 100 * limit / highest, 2),
        limit_text="" if limit is None else f"Limit {limit:g}{unit}",
    )


def build(
    session: Session, service: Service, period: str, interval: int, now: datetime, tz: ZoneInfo
) -> dict:
    span = PERIODS[period][1]
    start = now - span
    rows = session.execute(
        select(Sample.at, Sample.error_pct, Sample.latency_ms, Sample.traffic_rps)
        .where(Sample.service_id == service.id, Sample.at > start, Sample.at <= now)
        .order_by(Sample.at)
    ).all()
    points = group(rows, start, span)
    gap = max(timedelta(seconds=3 * interval), 2.5 * span / POINTS)
    charts = [
        draw(
            points,
            0,
            gap,
            title="Failing requests",
            unit="%",
            empty="No requests in this time",
            limit=service.error_threshold_pct,
            most=100,
        ),
        draw(
            points,
            1,
            gap,
            title="95% of requests answered within",
            unit=" ms",
            empty="No requests in this time",
        ),
        draw(
            points, 2, gap, title="Requests per second", unit="", empty="No readings in this time"
        ),
    ]
    incidents = session.scalars(
        select(Incident).where(Incident.service_id == service.id).order_by(Incident.id.desc())
    ).all()
    bands = []
    for incident in incidents:
        end = incident.resolved_at or now
        if end > start:
            left = max(0.0, 100 * ((incident.opened_at - start) / span))
            bands.append((round(left, 2), round(100 * ((end - start) / span) - left, 2)))
    pattern = "%H:%M" if period != "7d" else "%a %d %b"
    axis = [
        (percent, (start + span * percent / 100).astimezone(tz).strftime(pattern))
        for percent in (0, 25, 50, 75)
    ]
    detail = "%H:%M:%S" if period == "1h" else "%a %H:%M"
    return {
        "charts": charts,
        "lefts": [p.left for p in points],
        "times": [p.at.astimezone(tz).strftime(detail) for p in points],
        "bands": bands,
        "axis": axis,
        "incidents": incidents[:5],
        "incident_count": len(incidents),
    }

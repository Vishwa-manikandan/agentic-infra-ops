"""Everything the overview screen and the question box say, computed from stored readings."""

from dataclasses import dataclass
from datetime import datetime, timedelta
from statistics import median
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from ..db import utcnow
from ..models import (
    OPEN_STATUSES,
    Action,
    ActionStatus,
    Health,
    Incident,
    IncidentStatus,
    Sample,
    Service,
)
from .engine import describe_readings

TICKS = 40
TIMELINE_HOURS = 12
TIMELINE_AHEAD = 3  # hours of room after "now", so a new incident's chip fits at its true time
CHIP_WIDTH = 19.0  # percent of the timeline
LANES = 2


@dataclass
class Gauge:
    value: str  # digits shown as dots; empty when there is nothing to show yet
    unit: str
    pill: str
    note: str
    ticks: list[int]  # heights, 0 to 100
    good: bool = True


@dataclass
class Chip:
    incident: Incident
    left: float
    lane: int


def plural(count: int, noun: str) -> str:
    return f"{count} {noun}" if count == 1 else f"{count} {noun}s"


def _list(names: list[str]) -> str:
    return names[0] if len(names) == 1 else f"{', '.join(names[:-1])} and {names[-1]}"


def _success(samples: list[Sample]) -> float | None:
    """Share of requests that succeeded, weighted by traffic."""
    weighted = [
        (s.traffic_rps, s.error_pct) for s in samples if s.traffic_rps and s.error_pct is not None
    ]
    total = sum(rps for rps, _ in weighted)
    return sum(rps * (100 - pct) for rps, pct in weighted) / total if total else None


def success_gauge(session: Session, now: datetime) -> Gauge:
    samples = session.scalars(select(Sample).where(Sample.at > now - timedelta(hours=2))).all()
    hour_ago = now - timedelta(hours=1)
    recent = [s for s in samples if s.at > hour_ago]
    current, before = _success(recent), _success([s for s in samples if s.at <= hour_ago])
    if current is None:
        return Gauge("", "", "No traffic yet", "Fills in after the first check", [0] * TICKS)
    buckets: list[list[Sample]] = [[] for _ in range(TICKS)]
    for sample in recent:
        position = (sample.at - hour_ago) / timedelta(hours=1)
        buckets[min(int(position * TICKS), TICKS - 1)].append(sample)
    ticks = [round(_success(b) or 0) for b in buckets]
    good = current >= 99
    # Rounding down: 99.7% must not read as a perfect 100.
    note = "of requests in the last hour"
    if before is not None and abs(current - before) >= 1:
        note = f"{current - before:+.0f} points on the hour before"
    pill = "On track" if good else ("Slipping" if current >= 95 else "Failing")
    return Gauge(str(int(round(current, 2))), "%", pill, note, ticks, good)


def recovery_gauge(session: Session, now: datetime) -> Gauge:
    resolved = session.scalars(
        select(Incident)
        .where(
            Incident.status == IncidentStatus.RESOLVED,
            Incident.opened_at > now - timedelta(days=30),
        )
        .order_by(Incident.id)
    ).all()
    minutes = [(i.resolved_at - i.opened_at).total_seconds() / 60 for i in resolved]
    if not minutes:
        return Gauge(
            "", "", "No incidents yet", "Shown after the first one is resolved", [0] * TICKS
        )
    typical = max(1, round(median(minutes)))
    shown = str(typical) if typical < 1000 else str(round(typical / 60))
    unit = "minutes" if typical < 1000 else "hours"
    last = minutes[-TICKS:]
    ticks = [round(100 * m / max(last)) for m in last]
    return Gauge(
        shown,
        unit,
        f"{unit} to recover",
        f"typical of {plural(len(minutes), 'incident')}",
        [0] * (TICKS - len(ticks)) + ticks,
    )


def timeline(session: Session, now: datetime, tz: ZoneInfo) -> dict:
    start = now - timedelta(hours=TIMELINE_HOURS)
    span = timedelta(hours=TIMELINE_HOURS + TIMELINE_AHEAD)
    incidents = session.scalars(
        select(Incident)
        .options(selectinload(Incident.service))
        .where((Incident.opened_at > start) | Incident.status.in_(OPEN_STATUSES))
        .order_by(Incident.opened_at.desc())
    ).all()
    chips: list[Chip] = []
    lane_edges = [101.0] * LANES
    for incident in incidents:  # newest first, so the newest always gets a place
        left = max(0.0, min(100 * ((incident.opened_at - start) / span), 100 - CHIP_WIDTH))
        for lane, edge in enumerate(lane_edges):
            if left + CHIP_WIDTH <= edge:
                chips.append(Chip(incident, round(left, 2), lane))
                lane_edges[lane] = left
                break
    first_hour = start.astimezone(tz).replace(minute=0, second=0, microsecond=0) + timedelta(
        hours=1
    )
    labels = []
    for step in range(0, TIMELINE_HOURS + TIMELINE_AHEAD, 2):
        at = first_hour + timedelta(hours=step)
        left = 100 * ((at - start) / span)
        if left < 97:
            labels.append((round(left, 2), at.strftime("%H:%M")))
    return {
        "chips": chips,
        "labels": labels,
        "now_left": round(100 * (TIMELINE_HOURS / (TIMELINE_HOURS + TIMELINE_AHEAD)), 2),
        "count": len(incidents),
        "hidden": len(incidents) - len(chips),
    }


def pending_actions(session: Session) -> list[Action]:
    return session.scalars(
        select(Action)
        .options(selectinload(Action.incident).selectinload(Incident.service))
        .where(Action.status == ActionStatus.PENDING)
        .order_by(Action.id)
    ).all()


def headline(services: list[Service], open_incidents: list[Incident], approvals: int) -> str:
    """The brief. Written by rules, so it can't be wrong about the numbers."""
    if not services:
        return "Nothing is being watched yet. Add your first service to get started."
    active = [s for s in services if not s.paused]
    if not active:
        return "Every service is paused, so nothing is being checked."
    unknown = [s for s in active if s.health == Health.UNKNOWN]
    if len(unknown) == len(active):
        return f"No readings right now. {unknown[0].health_note}"
    sentences = []
    if open_incidents:
        failing = sorted({i.service.name for i in open_incidents})
        verb = "has an open incident" if len(failing) == 1 else "have open incidents"
        sentences.append(f"{_list(failing)} {verb}.")
        fixing = sum(i.status == IncidentStatus.FIXING for i in open_incidents)
        looking = sum(i.status == IncidentStatus.INVESTIGATING for i in open_incidents)
        stuck = sum(i.status == IncidentStatus.NEEDS_HUMAN for i in open_incidents)
        if approvals:
            what = "A restart is" if approvals == 1 else f"{approvals} restarts are"
            sentences.append(f"{what} waiting for your approval.")
        if stuck:
            sentences.append(
                f"{plural(stuck, 'incident')} {'needs' if stuck == 1 else 'need'} a person."
            )
        if looking:
            sentences.append("I am looking for the cause.")
        if fixing:
            sentences.append("I am watching a restart take effect.")
    healthy = sum(s.health == Health.HEALTHY for s in active)
    if healthy == len(active):
        sentences.append(
            f"{active[0].name} is working normally."
            if healthy == 1
            else f"All {healthy} services are working normally."
        )
        if not open_incidents:
            sentences.append("Nothing needs you right now.")
    elif healthy:
        sentences.append(f"{healthy}\u00a0of\u00a0{len(active)} services are working normally.")
    if unknown:
        sentences.append(f"There are no readings for {_list([s.name for s in unknown])}.")
    return " ".join(sentences)


def build(session: Session, tz: ZoneInfo) -> dict:
    now = utcnow()
    services = session.scalars(select(Service).order_by(Service.name)).all()
    recent = session.scalars(
        select(Incident)
        .options(selectinload(Incident.service))
        .where(Incident.status.in_(OPEN_STATUSES))
        .order_by(Incident.id.desc())
    ).all()
    approvals = pending_actions(session)
    done = session.scalars(
        select(Incident)
        .options(selectinload(Incident.service))
        .where(Incident.status.not_in(OPEN_STATUSES))
        .order_by(Incident.resolved_at.desc())
        .limit(max(0, 4 - len(recent)))
    ).all()
    # Failing services first, so a long list never hides a problem.
    order = {Health.FAILING: 0, Health.UNKNOWN: 1, Health.HEALTHY: 2}
    return {
        "services": sorted(services, key=lambda s: (s.paused, order[Health(s.health)], s.name)),
        "headline": headline(services, recent, len(approvals)),
        "approvals": approvals,
        "open_incidents": recent,
        "list": [*recent[:4], *done],
        "success": success_gauge(session, now),
        "recovery": recovery_gauge(session, now),
        "timeline": timeline(session, now, tz),
        "healthy_count": sum(s.health == Health.HEALTHY and not s.paused for s in services),
        "active_count": sum(not s.paused for s in services),
    }


def facts(session: Session, tz: ZoneInfo) -> str:
    """The current state as plain text, for answering questions."""
    now = utcnow()
    local = now.astimezone(tz)
    midnight = local.replace(hour=0, minute=0, second=0, microsecond=0)
    lines = [f"Time now: {local:%A %d %B %Y, %H:%M}.", "", "Services now:"]
    services = session.scalars(select(Service).order_by(Service.name)).all()
    for s in services:
        state = "paused" if s.paused else s.health
        lines.append(f"- {s.name}: {state}. {s.health_note}. Readings: {describe_readings(s)}.")
    week = session.scalars(
        select(Incident)
        .options(selectinload(Incident.service))
        .where((Incident.opened_at > now - timedelta(days=7)) | Incident.status.in_(OPEN_STATUSES))
        .order_by(Incident.id.desc())
    ).all()
    yesterday = [i for i in week if midnight - timedelta(days=1) <= i.opened_at < midnight]
    today = [i for i in week if i.opened_at >= midnight]
    still_open = [i for i in week if i.is_open]
    lines += [
        "",
        f"Incidents open now: {len(still_open)}. Opened today: {len(today)}. "
        f"Opened yesterday: {len(yesterday)}. Opened in the last 7 days: {len(week)}.",
        "Latest incidents:",
    ]
    for i in week[:12]:
        opened = i.opened_at.astimezone(tz)
        text = f"- {opened:%A %H:%M}: {i.title}. Status: {i.status.replace('_', ' ')}."
        if i.cause:
            text += f" Cause: {i.cause}"
        if i.resolution:
            text += f" Outcome: {i.resolution}."
        elif i.next_step:
            text += f" Next step: {i.next_step}"
        lines.append(text[:500])
    return "\n".join(lines if week else [*lines, "- none"])

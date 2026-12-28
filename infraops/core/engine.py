"""The running system: checks services, opens incidents, investigates and applies fixes.

One Engine runs per process, and one process per database. Network calls happen outside
database transactions, and every status change is a conditional UPDATE, so a person, the
monitor and the investigator can act on the same incident without overwriting each other.
"""

import logging
import math
import threading
from collections import defaultdict
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timedelta

import httpx
from pydantic import BaseModel
from sqlalchemy import delete, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from ..agent import prompts
from ..agent.graph import Outcome, Subject, investigate
from ..config import Config
from ..db import Database, utcnow
from ..models import (
    OPEN_STATUSES,
    Action,
    ActionStatus,
    Health,
    Incident,
    IncidentEvent,
    IncidentStatus,
    Preference,
    Sample,
    Service,
)
from ..sources import SourceError
from ..sources.docker import ContainerState, Docker
from ..sources.loki import LogPattern, Loki
from ..sources.ollama import ModelError, ModelMissing, Ollama
from ..sources.prometheus import Prometheus, promql_string
from .accounts import audit, tidy
from .downloads import ModelDownloads

logger = logging.getLogger("infraops.engine")

BURST_MINUTES = 2
EVIDENCE_MINUTES = 15
CLEAR_CHECKS_TO_RESOLVE = 2
SIMILARITY_THRESHOLD = 0.8
SAMPLE_RETENTION = timedelta(days=7)
AGENT = "Infra-Ops"


class ActionConflict(Exception):
    """Someone or something else changed the incident first."""


@dataclass
class Reading:
    health: Health
    note: str
    error_pct: float | None = None
    latency_ms: float | None = None
    traffic_rps: float | None = None
    # kind -> what was noticed, in plain words
    signals: dict[str, str] = field(default_factory=dict)
    severity: str = "warning"


class Engine:
    def __init__(
        self,
        config: Config,
        db: Database,
        prometheus: Prometheus | None = None,
        loki: Loki | None = None,
        docker: Docker | None = None,
        ollama: Ollama | None = None,
    ):
        self.config = config
        self.db = db
        self.prometheus = prometheus or Prometheus(config.prometheus_url)
        self.loki = loki or Loki(config.loki_url)
        self.docker = docker or Docker(config.docker_host)
        self.ollama = ollama or Ollama(config.ollama_url, config.ollama_timeout_seconds)
        self.downloads = ModelDownloads(self.ollama, self._model_download_ended)
        self.last_check_at: datetime | None = None
        self.last_message: tuple[datetime, str] | None = None  # when, and what went wrong
        self._waiting_for_model: set[int] = set()
        self._checking = threading.Lock()
        self._stop = threading.Event()
        self._wake = threading.Event()
        # Several at once, so a crashed container isn't held up by a slow question to the model.
        # The model itself still answers one question at a time.
        self._investigations = ThreadPoolExecutor(4, thread_name_prefix="investigate")
        self._one_per_incident: defaultdict[int, threading.Lock] = defaultdict(threading.Lock)
        self._fixes = ThreadPoolExecutor(2, thread_name_prefix="fix")
        self._loop: threading.Thread | None = None

    # --- Life cycle ---------------------------------------------------------------------

    def start(self) -> None:
        self.resume_after_restart()
        self._loop = threading.Thread(target=self._run, name="monitor", daemon=True)
        self._loop.start()

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()
        self._investigations.shutdown(wait=False, cancel_futures=True)
        self._fixes.shutdown(wait=True)
        if self._loop:
            self._loop.join(timeout=5)

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                self.prepare_models()
                self.check_all()
            except Exception:
                logger.exception("A check failed; trying again at the next one")
            self._wake.wait(self.preference_int("check_interval", 30))
            self._wake.clear()

    def check_soon(self) -> None:
        self._wake.set()

    def resume_after_restart(self) -> None:
        """Pick up what the last process left unfinished."""
        with self.db.session() as session:
            for action in session.scalars(
                select(Action).where(Action.status == ActionStatus.RUNNING)
            ):
                action.status = ActionStatus.FAILED
                action.result = "Infra-Ops stopped during this restart, so its result is unknown."
                action.finished_at = utcnow()
                self._hand_over(
                    session,
                    action.incident_id,
                    IncidentStatus.FIXING,
                    "The restart was interrupted",
                    f"Check whether {action.target} is running, then investigate again.",
                )
            waiting = session.scalars(
                select(Incident.id).where(Incident.status == IncidentStatus.INVESTIGATING)
            ).all()
        for incident_id in waiting:
            self.queue_investigation(incident_id)

    # --- Preferences --------------------------------------------------------------------

    def preference(self, key: str, default: str) -> str:
        with self.db.session() as session:
            found = session.get(Preference, key)
            return found.value if found else default

    def preference_int(self, key: str, default: int) -> int:
        return int(self.preference(key, str(default)))

    @property
    def model(self) -> str:
        return self.preference("model", self.config.ollama_model)

    def prepare_models(self) -> None:
        """Download what the app needs and Ollama doesn't have yet, in the background."""
        if self.downloads.ensure([self.model, self.config.ollama_embed_model]):
            self._release_waiting()

    def _model_download_ended(self) -> None:
        # Also after a failure: the investigation then hands over and says what went wrong.
        self._release_waiting()
        if not self.downloads.problem:
            self.prepare_models()  # the next missing one

    def _release_waiting(self) -> None:
        for incident_id in list(self._waiting_for_model):
            self._waiting_for_model.discard(incident_id)
            self.queue_investigation(incident_id)

    # --- Checking -----------------------------------------------------------------------

    def check_all(self) -> bool:
        """Read every service once. Returns False if a check was already running."""
        if not self._checking.acquire(blocking=False):
            return False
        try:
            with self.db.session() as session:
                services = session.scalars(select(Service).where(~Service.paused)).all()
            alerts, problem = [], None
            if services:
                try:
                    alerts = self.prometheus.firing_alerts()
                except SourceError as error:
                    problem = str(error)
            for service in services:
                reading = (
                    Reading(Health.UNKNOWN, problem) if problem else self.read(service, alerts)
                )
                self._apply(service.id, reading)
            with self.db.session() as session:
                session.execute(delete(Sample).where(Sample.at < utcnow() - SAMPLE_RETENTION))
                tidy(session)
            self.last_check_at = utcnow()
            return True
        finally:
            self._checking.release()

    def read(self, service: Service, alerts: list[dict]) -> Reading:
        try:
            up = self.prometheus.value(f"min(up{{job={promql_string(service.job)}}})")
            error_pct = self.prometheus.value(service.error_query)
            latency_ms = self.prometheus.value(service.latency_query)
            traffic_rps = self.prometheus.value(service.traffic_query)
        except SourceError as error:
            return Reading(Health.UNKNOWN, str(error)[:300])
        if up is None:
            return Reading(Health.UNKNOWN, f"Prometheus has no job named {service.job}.")

        reading = Reading(Health.HEALTHY, "", error_pct, latency_ms, traffic_rps)
        if up == 0:
            reading.signals["down"] = "The service stopped responding to Prometheus"
            reading.severity = "critical"
        elif error_pct is not None and error_pct >= service.error_threshold_pct:
            reading.signals["errors"] = (
                f"{error_pct:.0f}% of requests are failing (limit {service.error_threshold_pct:g}%)"
            )
            if error_pct >= 4 * service.error_threshold_pct:
                reading.severity = "critical"
        for alert in alerts:
            labels = alert.get("labels", {})
            if labels.get("job") == service.job or labels.get("service") == service.name:
                name = labels.get("alertname", "Alert")
                summary = alert.get("annotations", {}).get("summary", name)
                reading.signals[f"alert:{name}"] = f"Prometheus alert: {summary}"[:300]
                if labels.get("severity") == "critical":
                    reading.severity = "critical"

        log_problem = ""
        if service.log_selector:
            try:
                patterns = self.loki.errors(service.log_selector, BURST_MINUTES)
            except SourceError as error:
                log_problem = str(error)
            else:
                if patterns and patterns[0].count >= service.log_burst_threshold:
                    top = patterns[0]
                    reading.signals["logs"] = (
                        f"The same error was logged {top.count} times in {BURST_MINUTES} minutes: "
                        f"{top.example[:120]}"
                    )
        if reading.signals:
            reading.health = Health.FAILING
            reading.note = next(iter(reading.signals.values()))[:300]
        elif log_problem:
            reading.note = f"Metrics look fine. {log_problem}"[:300]
        else:
            reading.note = "Working normally" if traffic_rps else "Up, with no traffic"
        return reading

    def _apply(self, service_id: int, reading: Reading) -> None:
        opened: int | None = None
        notice: str | None = None
        latest: Incident | None = None
        try:
            with self.db.session() as session:
                service = session.get(Service, service_id)
                if service is None or service.paused:
                    return
                service.health, service.health_note = reading.health, reading.note
                service.error_pct = reading.error_pct
                service.latency_ms = reading.latency_ms
                service.traffic_rps = reading.traffic_rps
                service.checked_at = utcnow()
                if reading.health == Health.UNKNOWN:
                    return
                session.add(
                    Sample(
                        service_id=service.id,
                        error_pct=reading.error_pct,
                        latency_ms=reading.latency_ms,
                        traffic_rps=reading.traffic_rps,
                    )
                )
                latest = session.scalar(
                    select(Incident)
                    .where(Incident.service_id == service.id)
                    .order_by(Incident.id.desc())
                    .limit(1)
                )
                if reading.signals:
                    if latest and latest.is_open:
                        notice = self._still_failing(session, latest, reading)
                    elif not self._muted(latest):
                        opened = self._open(session, service, reading).id
                elif latest:
                    notice = self._looks_clear(session, latest, reading)
        except IntegrityError:
            logger.info("Service %s already has an open incident", service_id)
            return
        if notice:
            self.notify(notice, latest.id)
        if opened:
            self.queue_investigation(opened)

    @staticmethod
    def _muted(latest: Incident | None) -> bool:
        """A dismissed problem stays quiet until the service has been healthy again."""
        return (
            latest is not None
            and latest.status == IncidentStatus.DISMISSED
            and latest.clear_checks < CLEAR_CHECKS_TO_RESOLVE
        )

    def _open(self, session: Session, service: Service, reading: Reading) -> Incident:
        kinds = reading.signals.keys()
        if "down" in kinds:
            title = f"{service.name} is down"
        elif "errors" in kinds:
            title = f"{service.name} is failing requests"
        elif "logs" in kinds:
            title = f"{service.name} is logging repeated errors"
        else:
            title = f"{service.name} has a firing alert"
        incident = Incident(
            service_id=service.id,
            title=title,
            severity=reading.severity,
            signals=[{"kind": k, "text": t} for k, t in reading.signals.items()],
        )
        session.add(incident)
        session.flush()
        for text in reading.signals.values():
            self._event(session, incident.id, "detected", text)
        audit(session, AGENT, f"Opened incident {incident.id}: {title}")
        return incident

    def _still_failing(self, session: Session, incident: Incident, reading: Reading) -> str | None:
        incident.clear_checks = 0
        if incident.status == IncidentStatus.FIXING:
            return self._fix_timed_out(session, incident)
        known = {signal["kind"] for signal in incident.signals}
        fresh = {k: t for k, t in reading.signals.items() if k not in known}
        if fresh:
            incident.signals = [
                *incident.signals,
                *({"kind": k, "text": t} for k, t in fresh.items()),
            ]
            for text in fresh.values():
                self._event(session, incident.id, "detected", text)
        if reading.severity == "critical":
            incident.severity = "critical"
        return None

    def _fix_timed_out(self, session: Session, incident: Incident) -> str | None:
        action = incident.actions[-1] if incident.actions else None
        if not action or action.status != ActionStatus.SUCCEEDED:
            return None  # still running
        waited = utcnow() - action.finished_at
        if waited.total_seconds() < self.config.recovery_timeout_seconds:
            return None
        step = "The restart did not clear the problem. " + (incident.next_step or "")
        if self._hand_over(
            session, incident.id, IncidentStatus.FIXING, "Still failing after the restart", step
        ):
            return f"{incident.title}: the restart did not help. A person needs to look at it."
        return None

    def _looks_clear(self, session: Session, incident: Incident, reading: Reading) -> str | None:
        if incident.status == IncidentStatus.DISMISSED:
            incident.clear_checks += 1
            return None
        if not incident.is_open:
            return None
        fixing = incident.status == IncidentStatus.FIXING
        if fixing:
            if not incident.actions or incident.actions[-1].status != ActionStatus.SUCCEEDED:
                return None
            only_down = all(signal["kind"] == "down" for signal in incident.signals)
            if reading.error_pct is None and not only_down:
                # Up but idle: that does not prove that requests succeed again.
                return self._fix_timed_out(session, incident)
        incident.clear_checks += 1
        if incident.clear_checks < CLEAR_CHECKS_TO_RESOLVE:
            return None
        how = "The restart fixed it" if fixing else "It recovered without a fix from Infra-Ops"
        if not self._move(session, incident.id, OPEN_STATUSES, IncidentStatus.RESOLVED):
            return None
        session.execute(
            update(Incident)
            .where(Incident.id == incident.id)
            .values(resolved_at=utcnow(), resolution=how)
        )
        session.execute(
            update(Action)
            .where(Action.incident_id == incident.id, Action.status == ActionStatus.PENDING)
            .values(status=ActionStatus.EXPIRED, result="No longer needed")
        )
        self._event(session, incident.id, "resolved", how)
        audit(session, AGENT, f"Resolved incident {incident.id}: {incident.title}")
        return f"Resolved: {incident.title}. {how}."

    # --- Investigating ------------------------------------------------------------------

    def queue_investigation(self, incident_id: int) -> Future | None:
        try:
            return self._investigations.submit(self.run_investigation, incident_id)
        except RuntimeError:
            return None  # shutting down; resume_after_restart picks it up

    def run_investigation(self, incident_id: int) -> None:
        with self._one_per_incident[incident_id]:
            self._investigate(incident_id)

    def _investigate(self, incident_id: int) -> None:
        with self.db.session() as session:
            incident = session.get(Incident, incident_id)
            if not incident or incident.status != IncidentStatus.INVESTIGATING:
                return
            service = incident.service
            subject = Subject(
                service=service.name,
                signals=[signal["text"] for signal in incident.signals],
                readings=describe_readings(service),
                can_restart=self.can_restart(service),
            )

        def record(kind: str, title: str, detail: dict) -> None:
            with self.db.session() as session:
                self._event(session, incident_id, kind, title, detail)

        try:
            tools = _InvestigationTools(self, incident_id, service)
            outcome = investigate(subject, tools, record)
        except ModelMissing:
            self._wait_for_model(incident_id)
        except SourceError as error:
            hint = " Fix that, then investigate again."
            self._finish(incident_id, None, f"{error}{hint}")
        except Exception:
            logger.exception("Investigation of incident %s failed", incident_id)
            self._finish(
                incident_id,
                None,
                "The investigation stopped on an unexpected error. The app's log has the details.",
            )
        else:
            self._finish(incident_id, outcome, "")

    def _wait_for_model(self, incident_id: int) -> None:
        """Keep the incident until the model is there, instead of handing it to a person."""
        # Listed first: the download may end at any moment from here on.
        self._waiting_for_model.add(incident_id)
        self.prepare_models()
        if self.downloads.problem:
            self._waiting_for_model.discard(incident_id)
            self._finish(
                incident_id, None, f"{self.downloads.problem} An owner can fix this in Settings."
            )
            return
        title = "Waiting for the AI model to finish downloading"
        with self.db.session() as session:
            told = session.scalar(
                select(IncidentEvent.id).where(
                    IncidentEvent.incident_id == incident_id, IncidentEvent.title == title
                )
            )
            if not told:
                self._event(session, incident_id, "waiting", title)

    def _finish(self, incident_id: int, outcome: Outcome | None, problem: str) -> None:
        with self.db.session() as session:
            incident = session.get(Incident, incident_id)
            if not incident:
                return
            if outcome and outcome.confirmed:
                incident.cause = outcome.cause
                incident.next_step = outcome.next_step
            # Settings may have changed while the model was thinking.
            if (
                outcome
                and outcome.restart
                and self.can_restart(incident.service)
                and self._move(
                    session,
                    incident_id,
                    (IncidentStatus.INVESTIGATING,),
                    IncidentStatus.AWAITING_APPROVAL,
                )
            ):
                target = incident.service.container
                session.add(
                    Action(
                        incident_id=incident_id,
                        kind="restart",
                        target=target,
                        reason=outcome.explanation,
                    )
                )
                notice = f"Approval needed: restart {target}. {incident.title}."
            else:
                if problem:
                    title, step = "The investigation could not finish", problem
                elif outcome.confirmed:
                    title, step = "Cause found, and it needs a person", incident.next_step
                else:
                    title = "A person needs to look at this"
                    step = outcome.next_step
                if not self._hand_over(
                    session, incident_id, IncidentStatus.INVESTIGATING, title, step
                ):
                    return  # resolved or dismissed in the meantime
                notice = f"{incident.title}: {step}"
        self.notify(notice, incident_id)

    def investigate_again(self, incident_id: int, actor: str) -> None:
        with self.db.session() as session:
            if not self._move(
                session, incident_id, (IncidentStatus.NEEDS_HUMAN,), IncidentStatus.INVESTIGATING
            ):
                raise ActionConflict(
                    "This incident has moved on. Its current state is shown below."
                )
            self._event(session, incident_id, "person", f"{actor} asked for a new investigation")
            audit(session, actor, f"Restarted the investigation of incident {incident_id}")
        self.queue_investigation(incident_id)

    # --- Fixing -------------------------------------------------------------------------

    def can_restart(self, service: Service) -> bool:
        return bool(self.docker.enabled and service.allow_restart and service.container)

    def approve(self, action_id: int, actor: str) -> Future:
        with self.db.session() as session:
            action = session.get(Action, action_id)
            if not action:
                raise ActionConflict("That action no longer exists.")
            if not self.can_restart(action.incident.service):
                raise ActionConflict("Restarts are turned off for this service.")
            if action.target != action.incident.service.container:
                raise ActionConflict("The service's container changed. Investigate again.")
            if not self._decide(session, action_id, ActionStatus.RUNNING, actor) or not self._move(
                session,
                action.incident_id,
                (IncidentStatus.AWAITING_APPROVAL,),
                IncidentStatus.FIXING,
            ):
                raise ActionConflict("This was already decided, or the service has recovered.")
            self._event(
                session,
                action.incident_id,
                "person",
                f"{actor} approved restarting {action.target}",
            )
            audit(
                session,
                actor,
                f"Approved restarting {action.target} (incident {action.incident_id})",
            )
        return self._fixes.submit(self._run_action, action_id)

    def restart_now(self, incident_id: int, actor: str) -> Future:
        """A person decides to restart, where the investigation didn't suggest it."""
        with self.db.session() as session:
            incident = session.get(Incident, incident_id)
            if not incident:
                raise ActionConflict("That incident no longer exists.")
            if not self.can_restart(incident.service):
                raise ActionConflict("Restarts are turned off for this service.")
            if not self._move(
                session, incident_id, (IncidentStatus.NEEDS_HUMAN,), IncidentStatus.FIXING
            ):
                raise ActionConflict(
                    "This incident has moved on. Its current state is shown below."
                )
            target = incident.service.container
            incident.clear_checks = 0
            action = Action(
                incident_id=incident_id,
                kind="restart",
                target=target,
                reason=f"{actor} chose to restart it.",
                status=ActionStatus.RUNNING,
                decided_by=actor,
                decided_at=utcnow(),
            )
            session.add(action)
            session.flush()
            action_id = action.id
            self._event(session, incident_id, "person", f"{actor} restarted {target}")
            audit(session, actor, f"Restarted {target} (incident {incident_id})")
        return self._fixes.submit(self._run_action, action_id)

    def reject(self, action_id: int, actor: str) -> None:
        with self.db.session() as session:
            action = session.get(Action, action_id)
            if not action or not self._decide(session, action_id, ActionStatus.REJECTED, actor):
                raise ActionConflict("This was already decided, or the service has recovered.")
            step = action.incident.next_step or "Decide what to do next."
            self._hand_over(
                session,
                action.incident_id,
                IncidentStatus.AWAITING_APPROVAL,
                f"{actor} declined the restart",
                step,
            )
            audit(
                session,
                actor,
                f"Declined restarting {action.target} (incident {action.incident_id})",
            )

    def dismiss(self, incident_id: int, actor: str) -> None:
        with self.db.session() as session:
            allowed = (
                IncidentStatus.INVESTIGATING,
                IncidentStatus.AWAITING_APPROVAL,
                IncidentStatus.NEEDS_HUMAN,
            )
            if not self._move(session, incident_id, allowed, IncidentStatus.DISMISSED):
                raise ActionConflict("This incident can't be dismissed right now.")
            session.execute(
                update(Incident)
                .where(Incident.id == incident_id)
                .values(resolved_at=utcnow(), resolution=f"Dismissed by {actor}", clear_checks=0)
            )
            session.execute(
                update(Action)
                .where(Action.incident_id == incident_id, Action.status == ActionStatus.PENDING)
                .values(status=ActionStatus.EXPIRED, result="The incident was dismissed")
            )
            self._event(session, incident_id, "person", f"{actor} dismissed this incident")
            audit(session, actor, f"Dismissed incident {incident_id}")

    def _run_action(self, action_id: int) -> None:
        with self.db.session() as session:
            action = session.get(Action, action_id)
            incident_id, target = action.incident_id, action.target
        try:
            container = self.docker.restart(target)
            error = None
        except Exception as caught:
            if not isinstance(caught, SourceError):
                logger.exception("Restarting %s failed", target)
            error = str(caught) or type(caught).__name__
        with self.db.session() as session:
            action = session.get(Action, action_id)
            action.finished_at = utcnow()
            if error is None:
                action.status, action.result = ActionStatus.SUCCEEDED, f"Restarted {container}"
                self._event(
                    session,
                    incident_id,
                    "action",
                    f"Restarted {container}",
                    {"note": "Watching the service to confirm that it recovers."},
                )
                audit(session, AGENT, f"Restarted {container} (incident {incident_id})")
            else:
                action.status, action.result = ActionStatus.FAILED, error
                self._hand_over(
                    session, incident_id, IncidentStatus.FIXING, "The restart failed", error
                )
                audit(session, AGENT, f"Could not restart {target} (incident {incident_id})")
        if error is None:
            self.check_soon()
        else:
            self.notify(f"Restarting {target} failed: {error}", incident_id)

    # --- Shared steps -------------------------------------------------------------------

    @staticmethod
    def _decide(session: Session, action_id: int, status: ActionStatus, actor: str) -> bool:
        result = session.execute(
            update(Action)
            .where(Action.id == action_id, Action.status == ActionStatus.PENDING)
            .values(status=status, decided_by=actor, decided_at=utcnow())
        )
        return result.rowcount == 1

    @staticmethod
    def _move(session: Session, incident_id: int, before: tuple, after: IncidentStatus) -> bool:
        session.flush()
        result = session.execute(
            update(Incident)
            .where(Incident.id == incident_id, Incident.status.in_(before))
            .values(status=after)
        )
        return result.rowcount == 1

    def _hand_over(
        self, session: Session, incident_id: int, before: IncidentStatus, title: str, step: str
    ) -> bool:
        if not self._move(session, incident_id, (before,), IncidentStatus.NEEDS_HUMAN):
            return False
        session.execute(update(Incident).where(Incident.id == incident_id).values(next_step=step))
        self._event(session, incident_id, "handover", title, {"note": step})
        return True

    @staticmethod
    def _event(
        session: Session, incident_id: int, kind: str, title: str, detail: dict | None = None
    ) -> None:
        session.add(
            IncidentEvent(
                incident_id=incident_id, kind=kind, title=title[:300], detail=detail or {}
            )
        )

    def notify(self, text: str, incident_id: int | None = None) -> str:
        """Send a message to the webhook. Returns what went wrong, or nothing."""
        if not self.config.notify_webhook_url:
            return "No webhook is set."
        where = f"/incidents/{incident_id}" if incident_id else ""
        problem = ""
        try:
            response = httpx.post(
                self.config.notify_webhook_url,
                json={"text": f"{text} {self.config.public_url}{where}"},
                timeout=8,
            )
            if not response.is_success:
                problem = f"The webhook answered with an error ({response.status_code})."
        except (httpx.HTTPError, httpx.InvalidURL) as error:
            # Never the address: it works like a password.
            problem = f"The webhook can't be reached ({type(error).__name__})."
        if problem:
            logger.warning("A message was not delivered. %s", problem)
        self.last_message = (utcnow(), problem)
        return problem


class _InvestigationTools:
    """What one investigation may use: read-only, and limited to one service."""

    def __init__(self, engine: Engine, incident_id: int, service: Service):
        self.engine, self.incident_id, self.service = engine, incident_id, service

    def container(self) -> ContainerState | None:
        if not self.engine.docker.enabled or not self.service.container:
            return None
        try:
            return self.engine.docker.state(self.service.container)
        except SourceError as error:
            logger.info("Investigating without the container's state: %s", error)
            return None

    def recent_errors(self) -> list[LogPattern]:
        if not self.service.log_selector:
            return []
        # Warnings often name the cause that the errors are only a symptom of.
        return self.engine.loki.errors(self.service.log_selector, EVIDENCE_MINUTES, warnings=True)

    def search_logs(self, text: str) -> list[LogPattern]:
        if not self.service.log_selector:
            return []
        return self.engine.loki.search(self.service.log_selector, text, EVIDENCE_MINUTES)

    def ask[T: BaseModel](self, prompt: str, schema: type[T]) -> T:
        return self.engine.ollama.structured(self.engine.model, prompts.SYSTEM, prompt, schema)

    def similar_incidents(self, text: str) -> list[str]:
        """Past incidents with a known cause, closest first."""
        try:
            embedding = self.engine.ollama.embed(self.engine.config.ollama_embed_model, text)
        except ModelError as error:
            logger.info("Similar incidents are matched by service only: %s", error)
            embedding = None
        with self.engine.db.session() as session:
            session.get(Incident, self.incident_id).embedding = embedding
            past = session.scalars(
                select(Incident)
                .where(
                    Incident.status == IncidentStatus.RESOLVED,
                    Incident.cause.is_not(None),
                    Incident.id != self.incident_id,
                )
                .order_by(Incident.id.desc())
                .limit(200)
            ).all()
            if embedding:
                scored = [(cosine(embedding, i.embedding), i) for i in past if i.embedding]
                scored = [pair for pair in scored if pair[0] >= SIMILARITY_THRESHOLD]
                past = [i for _, i in sorted(scored, key=lambda pair: pair[0], reverse=True)]
            else:
                past = [i for i in past if i.service_id == self.service.id]
            return [f"{i.title}. Cause: {i.cause} Outcome: {i.resolution}." for i in past[:3]]


def cosine(a: list[float], b: list[float]) -> float:
    if len(a) != len(b):
        return 0.0  # the embedding model was changed
    size = math.sqrt(sum(x * x for x in a)) * math.sqrt(sum(y * y for y in b))
    return sum(x * y for x, y in zip(a, b, strict=True)) / size if size else 0.0


def describe_readings(service: Service) -> str:
    parts = []
    if service.error_pct is not None:
        parts.append(f"{service.error_pct:.1f}% of requests failing")
    if service.latency_ms is not None:
        parts.append(f"95th percentile response time {service.latency_ms:.0f} ms")
    if service.traffic_rps is not None:
        parts.append(f"{service.traffic_rps:.1f} requests per second")
    return ", ".join(parts) or "no readings"

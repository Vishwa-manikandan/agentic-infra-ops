"""The signed-in screens."""

import re
import threading
import time
from typing import Annotated

from fastapi import APIRouter, Form, HTTPException
from fastapi.responses import StreamingResponse
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import selectinload

from ..agent import prompts
from ..core import accounts, history, overview
from ..core.accounts import AccountError, audit
from ..core.downloads import plain_name
from ..core.engine import ActionConflict
from ..models import (
    OPEN_STATUSES,
    AccessLink,
    Action,
    AuditEntry,
    Incident,
    LoginSession,
    Preference,
    Service,
    User,
)
from ..sources import SourceError
from ..sources.ollama import ModelError, ModelMissing
from ..sources.prometheus import default_queries, promql_string
from .context import Operator, Owner, OwnerPage, Posting, SignedIn, Visitor

router = APIRouter()
Text = Annotated[str, Form()]
PAGE_SIZE = 25
MODEL_NAME = re.compile(r"[\w.-]+(/[\w.-]+)*(:[\w.-]+)?")


# --- Overview -----------------------------------------------------------------------------


@router.get("/")
def home(who: SignedIn):
    with who.db.session() as session:
        values = overview.build(session, who.tz)
    hour = values_now(who).hour
    greeting = "Good morning" if hour < 12 else "Good afternoon" if hour < 18 else "Good evening"
    return who.page(
        "overview.html",
        section="overview",
        greeting=greeting,
        interval=who.engine.preference_int("check_interval", 30),
        last_check=who.engine.last_check_at,
        downloads=who.engine.downloads,
        **values,
    )


def values_now(who: Visitor):
    return accounts.utcnow().astimezone(who.tz)


@router.post("/check")
def check_now(who: Operator):
    who.engine.check_soon()
    return who.go("/", "Checking every service now.")


_asking = threading.BoundedSemaphore(3)


@router.post("/ask")
def ask(who: Posting, question: Text = ""):
    question = " ".join(question.split())
    if not 2 <= len(question) <= 400:
        raise HTTPException(400, "Write a question of up to 400 characters.")
    if not _asking.acquire(blocking=False):
        raise HTTPException(429, "Other questions are being answered. Try again in a moment.")
    try:
        with who.db.session() as session:
            system = prompts.ASK.format(facts=overview.facts(session, who.tz))
        model = who.engine.model
    except BaseException:
        _asking.release()
        raise

    def answer():
        try:
            yield from who.engine.ollama.stream(model, system, question)
        except ModelMissing as error:
            downloads = who.engine.downloads
            if downloads.active:
                yield (
                    f"The AI model is still downloading ({downloads.percent}%). "
                    "Ask again when it's ready."
                )
            else:
                yield f"I can't answer right now. {downloads.problem or error}"
        except ModelError as error:
            yield f"I can't answer right now. {error}"
        finally:
            _asking.release()

    return StreamingResponse(answer(), media_type="text/plain; charset=utf-8")


# --- Incidents ----------------------------------------------------------------------------


@router.get("/incidents")
def incidents(who: SignedIn, show: str = "all", q: str = "", page: int = 1):
    page = max(1, min(page, 10_000))
    query = select(Incident).join(Service)
    if show == "open":
        query = query.where(Incident.status.in_(OPEN_STATUSES))
    if q.strip():
        term = q.strip()[:100].replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        query = query.where(
            Incident.title.ilike(f"%{term}%", escape="\\")
            | Incident.cause.ilike(f"%{term}%", escape="\\")
        )
    with who.db.session() as session:
        total = session.scalar(select(func.count()).select_from(query.subquery()))
        rows = session.scalars(
            query.options(selectinload(Incident.service))
            .order_by(Incident.id.desc())
            .limit(PAGE_SIZE)
            .offset((page - 1) * PAGE_SIZE)
        ).all()
        watching = session.scalar(select(func.count(Service.id)))
    return who.page(
        "incidents.html",
        section="incidents",
        rows=rows,
        total=total,
        show=show,
        q=q,
        page_number=page,
        pages=max(1, -(-total // PAGE_SIZE)),
        watching=watching,
    )


@router.get("/incidents/{incident_id}")
def incident(who: SignedIn, incident_id: int):
    with who.db.session() as session:
        found = session.scalar(
            select(Incident)
            .options(
                selectinload(Incident.service),
                selectinload(Incident.events),
                selectinload(Incident.actions).selectinload(Action.incident),
            )
            .where(Incident.id == incident_id)
        )
    if not found:
        raise HTTPException(404, "That incident doesn't exist.")
    pending = next((a for a in found.actions if a.status == "pending"), None)
    return who.page(
        "incident.html",
        section="incidents",
        incident=found,
        pending=pending,
        can_restart=found.status == "needs_human" and who.engine.can_restart(found.service),
    )


@router.post("/incidents/{incident_id}/restart")
def restart_now(who: Operator, incident_id: int):
    try:
        who.engine.restart_now(incident_id, who.user.name)
    except ActionConflict as conflict:
        return who.go(f"/incidents/{incident_id}", str(conflict))
    return who.go(f"/incidents/{incident_id}", "Restarting now.")


@router.post("/incidents/{incident_id}/investigate")
def investigate_again(who: Operator, incident_id: int):
    try:
        who.engine.investigate_again(incident_id, who.user.name)
    except ActionConflict as conflict:
        return who.go(f"/incidents/{incident_id}", str(conflict))
    return who.go(f"/incidents/{incident_id}", "Investigating again.")


@router.post("/incidents/{incident_id}/dismiss")
def dismiss(who: Operator, incident_id: int):
    try:
        who.engine.dismiss(incident_id, who.user.name)
    except ActionConflict as conflict:
        return who.go(f"/incidents/{incident_id}", str(conflict))
    return who.go(
        f"/incidents/{incident_id}",
        "Dismissed. You won't hear about this problem again until the service has recovered.",
    )


def _incident_of(who: Visitor, action_id: int) -> str:
    with who.db.session() as session:
        action = session.get(Action, action_id)
        if not action:
            raise HTTPException(404, "That action doesn't exist.")
        return f"/incidents/{action.incident_id}"


@router.post("/actions/{action_id}/approve")
def approve(who: Operator, action_id: int):
    path = _incident_of(who, action_id)
    try:
        who.engine.approve(action_id, who.user.name)
    except ActionConflict as conflict:
        return who.go(path, str(conflict))
    return who.go(path, "Approved. Restarting now.")


@router.post("/actions/{action_id}/reject")
def reject(who: Operator, action_id: int):
    path = _incident_of(who, action_id)
    try:
        who.engine.reject(action_id, who.user.name)
    except ActionConflict as conflict:
        return who.go(path, str(conflict))
    return who.go(path, "Declined. Nothing was restarted.")


# --- Services -----------------------------------------------------------------------------


def _discover(who: Visitor) -> dict:
    """Jobs that Prometheus scrapes and nobody is watching yet, with a matching container."""
    result = {"jobs": [], "containers": [], "problem": ""}
    try:
        jobs = who.engine.prometheus.jobs()
    except SourceError as error:
        result["problem"] = str(error)
        return result
    if who.engine.docker.enabled:
        try:
            result["containers"] = sorted({c["name"] for c in who.engine.docker.containers()})
        except SourceError as error:
            result["problem"] = str(error)
    with who.db.session() as session:
        watched = set(session.scalars(select(Service.job)))
    result["jobs"] = [
        {"name": name, "up": up, "container": name if name in result["containers"] else ""}
        for name, up in jobs.items()
        if name not in watched
    ]
    return result


def _new_service(job: str, container: str, allow_restart: bool) -> Service:
    selector = f"{{compose_service={promql_string(container)}}}" if container else ""
    return Service(
        name=job[:80],
        job=job,
        container=container,
        allow_restart=allow_restart and bool(container),
        log_selector=selector,
        **default_queries(job),
    )


@router.get("/services")
def services(who: SignedIn):
    with who.db.session() as session:
        rows = session.scalars(select(Service).order_by(Service.name)).all()
    return who.page("services.html", section="services", rows=rows)


@router.get("/services/new")
def new_service_page(who: OwnerPage):
    return who.page("service_new.html", section="services", found=_discover(who))


@router.post("/services/watch")
def watch(who: Owner, job: Annotated[list[str] | None, Form()] = None, allow_restart: Text = ""):
    found = {j["name"]: j for j in _discover(who)["jobs"]}
    chosen = [found[name] for name in dict.fromkeys(job or []) if name in found]
    if not chosen:
        return who.go("/services/new", "Choose at least one service to watch.")
    try:
        with who.db.session() as session:
            for item in chosen:
                session.add(_new_service(item["name"], item["container"], allow_restart == "on"))
            names = ", ".join(item["name"] for item in chosen)
            audit(session, who.user.name, f"Started watching {names}")
    except IntegrityError:
        return who.go("/services", "One of those is already being watched.")
    who.engine.check_soon()
    return who.go("/", f"Now watching {names}.")


def _service_form(who: Visitor, service: Service, error: str = ""):
    containers = []
    if who.engine.docker.enabled:
        try:
            containers = sorted({c["name"] for c in who.engine.docker.containers()})
        except SourceError as problem:
            error = error or str(problem)
    return who.page(
        "service_edit.html",
        400 if error else 200,
        section="services",
        service=service,
        containers=containers,
        docker_on=who.engine.docker.enabled,
        error=error,
    )


@router.get("/services/{service_id}")
def service_page(who: SignedIn, service_id: int, period: str = "1h"):
    if period not in history.PERIODS:
        period = "1h"
    interval = who.engine.preference_int("check_interval", 30)
    with who.db.session() as session:
        service = session.get(Service, service_id)
        if not service:
            raise HTTPException(404, "That service doesn't exist.")
        values = history.build(session, service, period, interval, accounts.utcnow(), who.tz)
    return who.page(
        "service.html",
        section="services",
        service=service,
        period=period,
        periods=history.PERIODS,
        **values,
    )


@router.get("/services/{service_id}/edit")
def edit_service_page(who: OwnerPage, service_id: int):
    with who.db.session() as session:
        service = session.get(Service, service_id)
    if not service:
        raise HTTPException(404, "That service doesn't exist.")
    return _service_form(who, service)


@router.post("/services/{service_id}")
def save_service(
    who: Owner,
    service_id: int,
    name: Text = "",
    error_threshold_pct: Annotated[float, Form(ge=0.1, le=100)] = 5,
    log_burst_threshold: Annotated[int, Form(ge=2, le=500)] = 20,
    container: Text = "",
    allow_restart: Text = "",
    paused: Text = "",
    error_query: Text = "",
    latency_query: Text = "",
    traffic_query: Text = "",
    log_selector: Text = "",
):
    with who.db.session() as session:
        service = session.get(Service, service_id)
    if not service:
        raise HTTPException(404, "That service doesn't exist.")
    changes = {
        "name": " ".join(name.split())[:80],
        "error_threshold_pct": error_threshold_pct,
        "log_burst_threshold": log_burst_threshold,
        "container": container.strip()[:120],
        "allow_restart": allow_restart == "on" and bool(container.strip()),
        "paused": paused == "on",
        "error_query": error_query.strip(),
        "latency_query": latency_query.strip(),
        "traffic_query": traffic_query.strip(),
        "log_selector": log_selector.strip()[:300],
    }
    for key, value in changes.items():
        setattr(service, key, value)  # detached copy: shown again if something is wrong
    if not service.name:
        return _service_form(who, service, "Give the service a name.")
    try:
        for label, query in (
            ("failing requests", service.error_query),
            ("response time", service.latency_query),
            ("traffic", service.traffic_query),
        ):
            if not query:
                raise SourceError(f"The {label} query is empty.")
            who.engine.prometheus.value(query)
        if service.log_selector:
            who.engine.loki.errors(service.log_selector, 1, limit=1)
    except SourceError as error:
        return _service_form(who, service, f"Not saved. {error}")
    try:
        with who.db.session() as session:
            stored = session.get(Service, service_id)
            if not stored:
                raise HTTPException(404, "That service doesn't exist.")
            for key, value in changes.items():
                setattr(stored, key, value)
            audit(session, who.user.name, f"Changed the settings of {service.name}")
    except IntegrityError:
        return _service_form(who, service, "Another service already has that name.")
    who.engine.check_soon()
    return who.go(f"/services/{service_id}", f"Saved {service.name}.")


@router.post("/services/{service_id}/delete")
def delete_service(who: Owner, service_id: int):
    with who.db.session() as session:
        service = session.get(Service, service_id)
        if not service:
            raise HTTPException(404, "That service doesn't exist.")
        name = service.name
        session.delete(service)
        audit(session, who.user.name, f"Stopped watching {name} and deleted its history")
    return who.go("/services", f"Stopped watching {name}.")


# --- Activity, team, settings, account ----------------------------------------------------


@router.get("/activity")
def activity(who: SignedIn, page: int = 1):
    page = max(1, min(page, 10_000))
    with who.db.session() as session:
        total = session.scalar(select(func.count(AuditEntry.id)))
        rows = session.scalars(
            select(AuditEntry)
            .order_by(AuditEntry.id.desc())
            .limit(PAGE_SIZE * 2)
            .offset((page - 1) * PAGE_SIZE * 2)
        ).all()
    return who.page(
        "activity.html",
        section="activity",
        rows=rows,
        page_number=page,
        pages=max(1, -(-total // (PAGE_SIZE * 2))),
    )


def _team(who: Visitor, link: str = "", link_for: str = "", purpose: str = "", error: str = ""):
    with who.db.session() as session:
        people = session.scalars(select(User).order_by(User.name)).all()
        invites = session.scalars(
            select(AccessLink).where(
                AccessLink.purpose == "invite",
                AccessLink.used_at.is_(None),
                AccessLink.expires_at > accounts.utcnow(),
            )
        ).all()
    return who.page(
        "team.html",
        400 if error else 200,
        section="team",
        people=people,
        invites=invites,
        link=link,
        link_for=link_for,
        purpose=purpose,
        error=error,
    )


@router.get("/team")
def team(who: SignedIn):
    return _team(who)


@router.post("/team/link")
def make_link(who: Owner, purpose: Text = "invite", email: Text = "", role: Text = ""):
    if purpose not in ("invite", "reset"):
        raise HTTPException(400, "Unknown kind of link.")
    try:
        with who.db.session() as session:
            token = accounts.create_link(
                session,
                actor=who.user,
                purpose=purpose,
                email=email,
                role=role if purpose == "invite" else None,
            )
    except AccountError as error:
        return _team(who, error=str(error))
    return _team(
        who,
        link=f"{who.config.public_url}/join/{token}",
        link_for=email.strip().lower(),
        purpose=purpose,
    )


@router.post("/team/{member_id}")
def change_member(who: Owner, member_id: int, role: Text = "", active: Text = ""):
    try:
        with who.db.session() as session:
            member = accounts.change_member(
                session, actor=who.user, member_id=member_id, role=role, active=active == "on"
            )
    except AccountError as error:
        return _team(who, error=str(error))
    return who.go("/team", f"Saved {member.name}'s access.")


def _connections(who: Visitor) -> tuple[list[dict], list[str]]:
    engine, models = who.engine, []
    rows = []
    for name, address, purpose, check in (
        ("Prometheus", who.config.prometheus_url, "Readings and alerts", engine.prometheus.check),
        ("Loki", who.config.loki_url, "Logs", engine.loki.check),
        ("Docker", who.config.docker_host or "Not set", "Restarts", engine.docker.check),
    ):
        try:
            check()
            rows.append({"name": name, "address": address, "purpose": purpose, "problem": ""})
        except SourceError as error:
            rows.append(
                {"name": name, "address": address, "purpose": purpose, "problem": str(error)}
            )
    problem = ""
    try:
        models = engine.ollama.models()
        if plain_name(engine.model) not in models:
            problem = engine.downloads.problem or f"The model {engine.model} isn't installed yet."
    except ModelError as error:
        problem = str(error)
    rows.append(
        {
            "name": "Ollama",
            "address": who.config.ollama_url,
            "purpose": "The AI model",
            "problem": problem,
            "downloading": engine.downloads.active,
        }
    )
    return rows, models


@router.get("/settings")
def settings(who: OwnerPage):
    connections, models = _connections(who)
    embedding = plain_name(who.config.ollama_embed_model)
    return who.page(
        "settings.html",
        section="settings",
        connections=connections,
        model=plain_name(who.engine.model),
        models=[m for m in models if m != embedding],
        downloads=who.engine.downloads,
        interval=who.engine.preference_int("check_interval", 30),
        notifications=bool(who.config.notify_webhook_url),
        last_message=who.engine.last_message,
    )


@router.post("/settings/test-message")
def send_test_message(who: Owner):
    problem = who.engine.notify(f"Test message from Infra-Ops, sent by {who.user.name}.")
    if problem:
        return who.go("/settings", f"Not sent. {problem} Check NOTIFY_WEBHOOK_URL.")
    return who.go("/settings", "Test message sent.")


@router.post("/settings")
def save_settings(
    who: Owner,
    model: Annotated[str, Form(min_length=1, max_length=120)],
    interval: Annotated[int, Form(ge=15, le=600)],
):
    model = model.strip()
    if not MODEL_NAME.fullmatch(model):
        raise HTTPException(400, "Write a model's name as Ollama shows it, such as qwen2.5:7b.")
    with who.db.session() as session:
        session.merge(Preference(key="model", value=model))
        session.merge(Preference(key="check_interval", value=str(interval)))
        audit(session, who.user.name, f"Set checks to every {interval} seconds, using {model}")
    who.engine.check_soon()
    return who.go("/settings", "Settings saved.")


def _account(who: Visitor, error: str = ""):
    with who.db.session() as session:
        logins = session.scalars(
            select(LoginSession)
            .where(LoginSession.user_id == who.user.id)
            .order_by(LoginSession.last_seen_at.desc())
        ).all()
    return who.page(
        "account.html",
        400 if error else 200,
        section="account",
        logins=logins,
        current=who.login.id,
        zones=sorted(accounts._ZONES),
        error=error,
    )


@router.get("/account")
def account(who: SignedIn):
    return _account(who)


@router.post("/account/profile")
def save_profile(who: Posting, name: Text = "", timezone: Text = "UTC"):
    try:
        with who.db.session() as session:
            user = session.get(User, who.user.id)
            user.name = accounts.clean_name(name)
            user.timezone = accounts.clean_timezone(timezone)
    except AccountError as error:
        return _account(who, str(error))
    return who.go("/account", "Profile saved.")


_password_tries: dict[int, list[float]] = {}


@router.post("/account/password")
def save_password(who: Posting, current: Text = "", password: Text = ""):
    tries = [t for t in _password_tries.get(who.user.id, []) if t > time.monotonic() - 900]
    if len(tries) >= 5:
        return _account(who, "Too many attempts. Wait 15 minutes and try again.")
    try:
        if not accounts.verify_password(who.user.password_hash, current[:200]):
            _password_tries[who.user.id] = [*tries, time.monotonic()]
            raise AccountError("Your current password isn't right.")
        with who.db.session() as session:
            user = session.get(User, who.user.id)
            user.password_hash = accounts.hash_password(password, user.email)
            accounts.end_sessions(session, user.id, keep=who.login.id)
            audit(session, user.name, "Changed their password")
    except AccountError as error:
        return _account(who, str(error))
    return who.go("/account", "Password changed. Your other devices were signed out.")


@router.post("/account/sign-out-others")
def sign_out_others(who: Posting):
    with who.db.session() as session:
        accounts.end_sessions(session, who.user.id, keep=who.login.id)
    return who.go("/account", "Your other devices were signed out.")

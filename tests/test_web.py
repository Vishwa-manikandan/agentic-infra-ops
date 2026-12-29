"""Signing in, permissions, and every page."""

import re
from datetime import UTC, timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from infraops.core import accounts, history
from infraops.db import utcnow
from infraops.models import Incident, LoginSession, Sample, Service, User
from infraops.sources.ollama import Progress
from infraops.web.app import create_app

PASSWORD = "correct horse battery"


@pytest.fixture
def app(config, db, engine):
    return create_app(config, db, engine, run_engine=False)


@pytest.fixture
def anyone(app):
    return TestClient(app, follow_redirects=False)


class Person:
    def __init__(self, app, email="mona@example.com"):
        self.http = TestClient(app, follow_redirects=False)
        self.email = email

    def csrf(self):
        page = self.http.get("/account").text
        return re.search(r'name="csrf" value="([^"]+)"', page)[1]

    def post(self, path, **data):
        return self.http.post(path, data={"csrf": self.csrf(), **data})

    def get(self, path):
        return self.http.get(path)


@pytest.fixture
def owner(app):
    person = Person(app)
    done = person.http.post(
        "/setup",
        data={
            "code": "let-me-in",
            "name": "Mona K",
            "email": person.email,
            "password": PASSWORD,
            "tz": "Asia/Kolkata",
        },
    )
    assert done.headers["location"] == "/services/new"
    return person


@pytest.fixture
def join(app, owner):
    def add(role):
        email = f"{role}@example.com"
        page = owner.post("/team/link", purpose="invite", email=email, role=role).text
        token = re.search(r"/join/([\w-]+)", page)[1]
        person = Person(app, email)
        form = {"name": role.title(), "password": PASSWORD, "tz": "UTC"}
        assert person.http.post(f"/join/{token}", data=form).status_code == 303
        person.token = token
        return person

    return add


@pytest.fixture
def waiting(engine, world, service, settle, db):
    world.fail()
    engine.check_all()
    settle()
    with db.session() as session:
        incident = session.scalar(select(Incident))
        return incident.id, incident.actions[0].id


PAGES = ["/", "/incidents", "/services", "/activity", "/team", "/account", "/settings",
         "/services/new"]  # fmt: skip


@pytest.mark.parametrize("path", [*PAGES, "/incidents/1", "/services/1"])
def test_every_page_needs_a_sign_in(owner, anyone, path):
    response = anyone.get(path)
    assert response.status_code == 303 and response.headers["location"].startswith("/login")


@pytest.mark.parametrize(
    "path",
    ["/check", "/ask", "/actions/1/approve", "/actions/1/reject", "/services/watch", "/services/1",
     "/services/1/delete", "/team/link", "/team/1", "/settings", "/incidents/1/dismiss"],
)  # fmt: skip
def test_every_change_needs_a_sign_in(owner, anyone, path):
    assert anyone.post(path, data={}).status_code in (303, 401)


def test_pages_render_empty_and_with_an_incident(owner, waiting, world):
    for path in [*PAGES, f"/incidents/{waiting[0]}", "/services/1", "/incidents?show=open&q=100%"]:
        assert owner.get(path).status_code == 200, path
    home = owner.get("/").text
    assert "Restart checkout" in home and "A restart is waiting for your approval" in home
    assert owner.get("/incidents/999").status_code == 404


def test_setup_needs_the_code_and_works_once(anyone, owner):
    form = {"code": "wrong", "name": "Eve", "email": "eve@example.com", "password": PASSWORD}
    assert "already finished" in anyone.post("/setup", data=form).text


def test_setup_refuses_a_wrong_code(anyone):
    form = {"code": "wrong", "name": "Eve", "email": "eve@example.com", "password": PASSWORD}
    response = anyone.post("/setup", data=form)
    assert response.status_code == 400 and "setup code" in response.text
    assert anyone.get("/login").headers["location"] == "/setup"


def test_sign_in_and_lockout(owner, anyone):
    good = {"email": "MONA@example.com ", "password": PASSWORD, "next": "//evil.example"}
    response = anyone.post("/login", data=good)
    assert response.headers["location"] == "/"
    cookie = response.headers["set-cookie"]
    assert "HttpOnly" in cookie and "SameSite=lax" in cookie
    for _ in range(accounts.MAX_FAILURES_PER_ACCOUNT):
        anyone.post("/login", data={**good, "password": "nope"})
    assert "Too many attempts" in anyone.post("/login", data=good).text


def test_forms_need_the_token_and_the_right_origin(owner, waiting):
    path = f"/actions/{waiting[1]}/approve"
    assert owner.http.post(path, data={"csrf": "wrong"}).status_code == 403
    assert owner.http.post(path, data={}).status_code == 403
    foreign = {"origin": "http://evil.example"}
    refused = owner.http.post(path, data={"csrf": owner.csrf()}, headers=foreign)
    assert refused.status_code == 403


def test_roles(join, waiting, world, owner, settle):
    viewer, operator = join("viewer"), join("operator")
    incident, action = waiting
    for path in (f"/actions/{action}/approve", f"/incidents/{incident}/dismiss", "/check"):
        assert viewer.post(path).status_code == 403
    assert "Approve restart" not in viewer.get("/").text
    for person in (viewer, operator):
        assert person.get("/settings").status_code == 403
        assert person.post("/team/link", email="x@example.com", role="owner").status_code == 403
        assert person.post("/services/1/delete").status_code == 403
        assert person.post("/team/1", role="viewer").status_code == 403
    assert world.restarts == []
    assert operator.post(f"/actions/{action}/approve").status_code == 303
    settle()
    assert len(world.restarts) == 1
    assert "Operator approved restarting checkout" in owner.get(f"/incidents/{incident}").text


def test_invite_works_once_and_secrets_are_not_stored(join, anyone, db):
    person = join("viewer")
    assert anyone.get(f"/join/{person.token}").status_code == 410
    with db.session() as session:
        user = session.scalar(select(User).where(User.email == person.email))
        assert PASSWORD not in user.password_hash
        cookie = person.http.cookies["infraops"]
        assert cookie not in session.scalars(select(LoginSession.token_hash)).all()


def test_turning_access_off_signs_the_person_out(join, owner, db):
    viewer = join("viewer")
    with db.session() as session:
        member = session.scalar(select(User.id).where(User.email == viewer.email))
    owner.post(f"/team/{member}", role="viewer")
    assert viewer.get("/").status_code == 303
    again = {"email": viewer.email, "password": PASSWORD}
    assert viewer.http.post("/login", data=again).status_code == 400


def test_last_owner_cannot_be_removed(owner):
    assert "at least one owner" in owner.post("/team/1", role="viewer", active="on").text


def test_reset_link_changes_the_password_and_ends_sessions(owner, join, anyone):
    viewer = join("viewer")
    page = owner.post("/team/link", purpose="reset", email=viewer.email).text
    token = re.search(r"/join/([\w-]+)", page)[1]
    assert anyone.post(f"/join/{token}", data={"password": "short"}).status_code == 400
    new = "another long secret"
    assert anyone.post(f"/join/{token}", data={"password": new}).status_code == 303
    assert viewer.get("/").status_code == 303


def test_password_change_and_sign_out(owner):
    wrong = owner.post("/account/password", current="nope", password="a brand new secret")
    assert wrong.status_code == 400
    ok = owner.post("/account/password", current=PASSWORD, password="a brand new secret")
    assert ok.status_code == 303
    assert "Password changed" in owner.get("/account").text
    assert "Password changed" not in owner.get("/account").text
    owner.post("/logout")
    assert owner.get("/").status_code == 303


def test_watching_a_discovered_service(owner, db):
    assert "Container found" in owner.get("/services/new").text
    owner.post("/services/watch", job=["checkout", "not-in-prometheus"], allow_restart="on")
    with db.session() as session:
        services = session.scalars(select(Service)).all()
    assert [s.name for s in services] == ["checkout"]
    assert services[0].allow_restart and services[0].container == "checkout"


def test_a_broken_query_is_not_saved(owner, service, db):
    form = {
        "name": "checkout", "error_threshold_pct": "5", "log_burst_threshold": "20",
        "container": "checkout", "error_query": "sum((", "latency_query": "1000 * x",
        "traffic_query": "sum(x)", "log_selector": "",
    }  # fmt: skip
    response = owner.post(f"/services/{service.id}", **form)
    assert response.status_code == 400 and "parse error" in response.text
    with db.session() as session:
        assert session.get(Service, service.id).error_query == service.error_query
    form["error_query"] = "100 * y"
    assert owner.post(f"/services/{service.id}", **form).status_code == 303
    assert (
        "Check the form"
        in owner.post(f"/services/{service.id}", **{**form, "error_threshold_pct": "lots"}).text
    )


def test_deleting_a_service_removes_its_history(owner, waiting, db):
    owner.post("/services/1/delete")
    with db.session() as session:
        assert session.scalars(select(Incident)).all() == []


def test_log_text_is_shown_as_text(owner, world, service, engine, settle):
    world.fail()
    world.logs = ['{"level":"ERROR","message":"<script>alert(1)</script> Pool exhausted"}'] * 30
    engine.check_all()
    settle()
    page = owner.get("/incidents/1").text
    assert "<script>alert(1)" not in page and "&lt;script&gt;alert(1)" in page


def test_questions_get_the_real_state(owner, waiting, world):
    answer = owner.post("/ask", question="What is failing?")
    assert answer.text == "All good."
    assert "Incidents open now: 1" in world.prompts[-1][0]["content"]
    assert owner.post("/ask", question="").status_code == 400
    world.model_down = True
    assert "can't be reached" in owner.post("/ask", question="And now?").text


def test_health_and_headers(anyone):
    response = anyone.get("/healthz")
    assert response.json() == {"status": "ok"}
    assert "default-src 'self'" in response.headers["content-security-policy"]


def test_secure_cookie_on_https(config, db, engine):
    app = create_app(
        config.model_copy(update={"public_url": "https://ops.example.com"}), db, engine, False
    )
    client = TestClient(app, base_url="https://ops.example.com", follow_redirects=False)
    form = {"code": "let-me-in", "name": "M", "email": "m@example.com", "password": PASSWORD}
    cookie = client.post("/setup", data=form).headers["set-cookie"]
    assert cookie.startswith("__Host-infraops=") and "Secure" in cookie


def test_service_page_draws_the_readings(owner, join, engine, world, service, db):
    now = utcnow()
    with db.session() as session:
        for minutes in (50, 49, 48, 20, 19):  # a long gap, then more readings
            session.add(
                Sample(
                    service_id=service.id,
                    at=now - timedelta(minutes=minutes),
                    error_pct=2.0,
                    latency_ms=None,
                    traffic_rps=4,
                )
            )
        session.flush()
        values = history.build(session, session.get(Service, service.id), "1h", 30, now, UTC)
    failing, response_time, traffic = values["charts"]
    assert failing.line.count("M") == 2  # no line is drawn across missing readings
    assert response_time.line == "" and response_time.texts[0] == "No data"
    assert traffic.top == "4" and failing.limit_text == "Limit 5%"
    for period in ("1h", "24h", "7d", "nonsense"):
        assert owner.get(f"/services/{service.id}?period={period}").status_code == 200
    viewer = join("viewer")
    assert viewer.get(f"/services/{service.id}").status_code == 200
    assert viewer.get(f"/services/{service.id}/edit").status_code == 403
    assert owner.get("/services/999").status_code == 404


def test_only_operators_restart_from_an_incident(owner, join, engine, world, service, settle):
    world.up = 0
    engine.check_all()
    settle()
    assert "Restart checkout" in owner.get("/incidents/1").text
    viewer = join("viewer")
    assert "Restart checkout" not in viewer.get("/incidents/1").text
    assert viewer.post("/incidents/1/restart").status_code == 403
    assert world.restarts == []
    assert join("operator").post("/incidents/1/restart").status_code == 303
    settle()
    assert world.restarts == ["/containers/id-checkout/restart"]


def test_model_and_test_message_settings(owner, engine, world):
    assert owner.post("/settings", model="bad name;", interval="30").status_code == 400
    assert owner.post("/settings", model="llama3.2", interval="30").status_code == 303
    assert engine.model == "llama3.2"
    owner.post("/settings/test-message")
    assert "Not sent. No webhook is set." in owner.get("/settings").text


def test_download_progress_is_shown(owner, engine, world):
    engine.downloads.active, engine.downloads.progress = "qwen2.5:7b", Progress(int(1e9), int(4e9))
    assert "1.0 of 4.0 GB" in owner.get("/").text
    assert "25% done" in owner.get("/settings").text
    world.installed = []
    assert "still downloading (25%)" in owner.post("/ask", question="What is failing?").text

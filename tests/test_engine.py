"""The whole loop: notice, investigate, ask, fix, confirm."""

import time
from datetime import timedelta

import httpx
import pytest
from sqlalchemy import select

from infraops.core.engine import ActionConflict
from infraops.db import utcnow
from infraops.models import Action, Incident, Sample, Service


def latest(db) -> Incident:
    with db.session() as session:
        incident = session.scalar(select(Incident).order_by(Incident.id.desc()).limit(1))
        if incident:
            _ = incident.actions, incident.events, incident.service
        return incident


def count(db) -> int:
    with db.session() as session:
        return len(session.scalars(select(Incident)).all())


@pytest.fixture
def waiting(engine, world, service, settle, db):
    """An incident whose restart waits for approval."""
    world.fail()
    engine.check_all()
    settle()
    incident = latest(db)
    assert incident.status == "awaiting_approval"
    return incident


def test_healthy_service_opens_nothing(engine, service, db):
    engine.check_all()
    assert count(db) == 0
    with db.session() as session:
        assert session.get(Service, service.id).health == "healthy"
        assert len(session.scalars(select(Sample)).all()) == 1


def test_full_loop_from_failure_to_confirmed_recovery(engine, world, waiting, db):
    assert waiting.cause == "The connection pool is leaking"
    assert world.restarts == []  # nothing happens before a person approves
    engine.approve(waiting.actions[0].id, "Mona").result(10)
    assert world.restarts == ["/containers/id-checkout/restart"]
    assert latest(db).status == "fixing"  # restarted is not the same as fixed
    world.recover()
    engine.check_all()
    assert latest(db).status == "fixing"  # one good reading could be luck
    engine.check_all()
    done = latest(db)
    assert (done.status, done.resolution) == ("resolved", "The restart fixed it")
    assert done.actions[0].decided_by == "Mona"


def test_only_one_incident_while_the_problem_lasts(engine, waiting, db):
    engine.check_all()
    engine.check_all()
    assert count(db) == 1


def test_action_runs_once_when_two_people_approve(engine, world, waiting):
    first = engine.approve(waiting.actions[0].id, "Mona")
    with pytest.raises(ActionConflict):
        engine.approve(waiting.actions[0].id, "Sam")
    first.result(10)
    assert len(world.restarts) == 1


def test_decline_restarts_nothing(engine, world, waiting, db):
    engine.reject(waiting.actions[0].id, "Mona")
    incident = latest(db)
    assert incident.status == "needs_human"
    assert incident.next_step == "Return connections in a finally block."
    assert world.restarts == []
    with pytest.raises(ActionConflict):
        engine.approve(waiting.actions[0].id, "Sam")


def test_restart_permission_is_checked_again_at_approval(engine, world, waiting, service, db):
    with db.session() as session:
        session.get(Service, service.id).allow_restart = False
    with pytest.raises(ActionConflict, match="turned off"):
        engine.approve(waiting.actions[0].id, "Mona")
    assert world.restarts == []
    assert latest(db).status == "awaiting_approval"


def test_model_cannot_get_a_restart_where_it_is_not_allowed(engine, world, service, settle, db):
    with db.session() as session:
        session.get(Service, service.id).allow_restart = False
    world.fail()
    engine.check_all()
    settle()
    incident = latest(db)
    assert incident.status == "needs_human" and incident.actions == []


@pytest.mark.parametrize(
    "location", ["configuration", "code_bug", "disk_or_resources", "another_system", "unclear"]
)
def test_no_restart_when_the_fault_is_elsewhere(engine, world, service, settle, db, location):
    world.replies["Diagnosis"]["location"] = location
    world.fail()
    engine.check_all()
    settle()
    incident = latest(db)
    assert incident.status == "needs_human" and incident.actions == []
    assert incident.cause


def test_cause_without_matching_logs_is_never_confirmed(engine, world, service, settle, db):
    world.replies["Hypothesis"]["log_searches"] = ["phrase that is not in the logs"]
    world.fail()  # the model still says supported=True
    engine.check_all()
    settle()
    incident = latest(db)
    assert incident.status == "needs_human" and incident.cause is None
    assert [e.kind for e in incident.events].count("hypothesis") == 3


def test_model_offline_hands_over_with_the_reason(engine, world, service, settle, db):
    world.model_down = True
    world.fail()
    engine.check_all()
    settle()
    incident = latest(db)
    assert incident.status == "needs_human"
    assert "can't be reached" in incident.next_step
    world.model_down = False
    engine.investigate_again(incident.id, "Mona")
    settle()
    assert latest(db).status == "awaiting_approval"


def test_unusable_model_reply_is_retried_once_then_handed_over(engine, world, service, settle, db):
    world.replies["Hypothesis"] = ["not json", world.replies["Hypothesis"]]
    world.fail()
    engine.check_all()
    settle()
    assert latest(db).status == "awaiting_approval"


def test_failed_restart_is_reported(engine, world, waiting, db):
    world.docker_status = 500
    engine.approve(waiting.actions[0].id, "Mona").result(10)
    incident = latest(db)
    assert incident.status == "needs_human" and incident.actions[0].status == "failed"


def test_restart_that_does_not_help_is_not_called_a_fix(engine, waiting, db):
    engine.approve(waiting.actions[0].id, "Mona").result(10)
    engine.check_all()
    assert latest(db).status == "fixing"
    with db.session() as session:
        session.get(Action, waiting.actions[0].id).finished_at = utcnow() - timedelta(minutes=6)
    engine.check_all()
    incident = latest(db)
    assert incident.status == "needs_human"
    assert "did not clear" in incident.next_step


def test_idle_service_after_restart_does_not_count_as_recovered(engine, world, waiting, db):
    engine.approve(waiting.actions[0].id, "Mona").result(10)
    world.recover()
    world.error_pct = None
    for _ in range(3):
        engine.check_all()
    assert latest(db).status == "fixing"


def test_recovery_without_a_fix_withdraws_the_request(engine, world, waiting, db):
    world.recover()
    engine.check_all()
    engine.check_all()
    incident = latest(db)
    assert incident.status == "resolved" and "without a fix" in incident.resolution
    assert incident.actions[0].status == "expired"


def test_dismissed_problem_stays_quiet_until_it_recovers(engine, world, waiting, settle, db):
    engine.dismiss(waiting.id, "Mona")
    engine.check_all()
    assert count(db) == 1
    world.recover()
    engine.check_all()
    engine.check_all()
    world.fail()
    engine.check_all()
    settle()
    assert count(db) == 2


def test_lost_prometheus_is_unknown_not_failing_or_recovered(engine, world, waiting, service, db):
    world.prometheus_down = True
    engine.check_all()
    engine.check_all()
    assert latest(db).status == "awaiting_approval"
    with db.session() as session:
        assert session.get(Service, service.id).health == "unknown"


def test_lost_loki_does_not_hide_failing_requests(engine, world, service, db):
    world.fail()
    world.loki_down = True
    engine.check_all()
    assert count(db) == 1


def test_service_down_and_alerts_and_log_bursts_are_noticed(engine, world, service, db):
    world.fail()
    world.up = 0
    world.alerts = [
        {
            "state": "firing",
            "labels": {"alertname": "Slow", "job": "checkout"},
            "annotations": {"summary": "Slow"},
        },
        {"state": "firing", "labels": {"alertname": "Other", "job": "someone-else"}},
    ]
    engine.check_all()
    kinds = {s["kind"] for s in latest(db).signals}
    assert kinds == {"down", "alert:Slow", "logs"}


def test_a_restarted_app_picks_up_where_it_stopped(engine, world, waiting, settle, db):
    with db.session() as session:
        action = session.get(Action, waiting.actions[0].id)
        action.status = "running"
        action.incident.status = "fixing"
    engine.resume_after_restart()
    incident = latest(db)
    assert incident.status == "needs_human" and incident.actions[0].status == "failed"
    with db.session() as session:
        session.get(Incident, incident.id).status = "investigating"
    engine.resume_after_restart()
    settle()
    assert latest(db).status == "awaiting_approval"


def test_past_incidents_reach_the_model(engine, world, waiting, settle, db):
    engine.approve(waiting.actions[0].id, "Mona").result(10)
    world.recover()
    engine.check_all()
    engine.check_all()
    world.fail()
    engine.check_all()
    settle()
    prompts = [m[-1]["content"] for m in world.prompts if "Similar past" in m[-1]["content"]]
    assert "Outcome: The restart fixed it" in prompts[-1]


def test_log_text_cannot_change_the_query(engine, world, service, settle):
    world.replies["Hypothesis"]["log_searches"] = ['x"} or {job="secrets']
    world.fail()
    engine.check_all()
    settle()
    searched = [q for q in world.queries if "secrets" in q]
    assert searched
    assert all(q == '{compose_service="checkout"} |= "x\\"} or {job=\\"secrets"' for q in searched)


def test_location_codes_are_spelled_out_for_people(engine, world, service, settle, db):
    world.replies["Diagnosis"]["explanation"] = "This points to in_memory_state."
    world.fail()
    engine.check_all()
    settle()
    assert latest(db).actions[0].reason == "This points to in memory state."


# --- Stopped containers, quiet logs, and restarts a person chooses


def stopped(world, code=1, memory=False, status="exited"):
    world.up, world.error_pct = 0, None
    world.container = {"Status": status, "ExitCode": code, "OOMKilled": memory}


@pytest.mark.parametrize(
    ("code", "memory", "words"),
    [
        (1, False, "crashed with exit code 1"),
        (137, True, "ran out of memory"),
        (0, False, "stopped"),
    ],
)
def test_a_stopped_container_is_offered_a_start_without_the_model(
    engine, world, service, settle, db, code, memory, words
):
    stopped(world, code, memory)
    engine.check_all()
    settle()
    incident = latest(db)
    assert incident.status == "awaiting_approval" and words in incident.cause
    assert world.prompts == []
    engine.approve(incident.actions[0].id, "Mona").result(10)
    # Back up, and nobody has used it yet: for a service that was down, that is recovery.
    world.up, world.traffic = 1, None
    world.container = {"Status": "running"}
    engine.check_all()
    engine.check_all()
    assert latest(db).resolution == "The restart fixed it"


def test_a_stopped_container_that_may_not_be_restarted_goes_to_a_person(
    engine, world, service, settle, db
):
    with db.session() as session:
        session.get(Service, service.id).allow_restart = False
    stopped(world)
    engine.check_all()
    settle()
    incident = latest(db)
    assert incident.status == "needs_human" and incident.actions == []
    assert "docker start infraops-checkout-1" in incident.next_step


def test_no_restart_is_offered_for_a_container_that_keeps_crashing(
    engine, world, service, settle, db
):
    world.fail()  # the model says a restart helps
    world.restart_count = 6
    engine.check_all()
    settle()
    incident = latest(db)
    assert incident.status == "needs_human" and incident.actions == []


def test_quiet_logs_are_not_put_to_the_model(engine, world, service, settle, db):
    world.up = 0
    engine.check_all()
    settle()
    incident = latest(db)
    assert incident.status == "needs_human" and incident.cause is None
    assert world.prompts == [] and "logged nothing unusual" in incident.next_step


def test_a_person_can_restart_when_no_cause_was_found(engine, world, service, settle, db):
    world.up = 0
    engine.check_all()
    settle()
    incident = latest(db)
    engine.restart_now(incident.id, "Mona").result(10)
    assert world.restarts == ["/containers/id-checkout/restart"]
    after = latest(db)
    assert after.status == "fixing" and after.actions[0].decided_by == "Mona"
    with pytest.raises(ActionConflict):
        engine.restart_now(incident.id, "Sam")
    with db.session() as session:
        session.get(Service, service.id).allow_restart = False
    with pytest.raises(ActionConflict):
        engine.restart_now(incident.id, "Mona")


# --- Models


def until(condition):
    deadline = time.monotonic() + 10
    while not condition():
        assert time.monotonic() < deadline
        time.sleep(0.01)


def test_an_incident_waits_for_the_model_and_then_goes_on(engine, world, service, settle, db):
    world.installed = []
    world.fail()
    engine.check_all()
    until(lambda: latest(db).status == "awaiting_approval")
    assert "waiting" in [e.kind for e in latest(db).events]
    until(lambda: world.pulled == ["qwen2.5:7b", "nomic-embed-text"])


def test_a_failed_download_hands_over_with_the_reason(engine, world, service, db):
    world.installed, world.pull_error = [], "no space left on device"
    world.fail()
    engine.check_all()
    until(lambda: latest(db).status == "needs_human")
    assert "no space left on device" in latest(db).next_step
    engine.prepare_models()
    assert world.pulled == ["qwen2.5:7b"]  # not again until some time has passed


# --- Messages


def test_messages_link_to_the_incident_and_failures_are_kept(
    engine, world, service, settle, monkeypatch
):
    sent = []

    def post(url, json, timeout):
        sent.append(json["text"])
        return httpx.Response(404 if len(sent) > 1 else 200)

    monkeypatch.setattr(httpx, "post", post)
    engine.config.notify_webhook_url = "https://hooks.example/secret"
    world.fail()
    engine.check_all()
    settle()
    assert sent[0].startswith("Approval needed") and sent[0].endswith("/incidents/1")
    assert engine.last_message[1] == ""
    assert "404" in engine.notify("Again") and "404" in engine.last_message[1]


def test_a_slow_model_does_not_hold_up_a_crashed_container(engine, world, service, settle, db):
    with db.session() as session:
        other = Service(name="catalog", job="catalog", container="catalog", allow_restart=True)
        for name in ("error_query", "latency_query", "traffic_query"):
            setattr(other, name, "up")
        session.add(other)
        session.flush()
        session.add(Incident(service_id=other.id, title="catalog is down"))
        session.add(Incident(service_id=service.id, title="checkout is failing requests"))
    world.fail()
    with engine.ollama._busy:  # the model is taken
        engine.queue_investigation(2)
        world.container = {"Status": "exited", "ExitCode": 1}
        engine.queue_investigation(1).result(10)
    with db.session() as session:
        assert session.get(Incident, 1).status == "awaiting_approval"

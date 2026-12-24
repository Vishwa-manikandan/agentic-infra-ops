"""The whole loop: notice, investigate, ask, fix, confirm."""

from datetime import timedelta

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

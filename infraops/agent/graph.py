"""The investigation, as a LangGraph state machine.

    inspect -+-> collect -+-> hypothesise -> search_logs -> judge -+-> propose -> END
             |            |        ^                               |
             |            |        +---- not supported, try again -+-> give_up -> END
             |            +-> no_leads -> END
             +-> start_again -> END

A stopped container, or logs without a single error or warning, needs no model: the code answers
those itself. For everything else the model suggests and code decides. A cause only counts as
confirmed when a log search the code ran itself found matching lines, whatever the model says.
"""

from collections.abc import Callable
from typing import Protocol, TypedDict

from langgraph.graph import END, START, StateGraph
from pydantic import BaseModel

from ..sources import SourceError
from ..sources.docker import ContainerState
from ..sources.loki import LogPattern
from . import prompts
from .schemas import Diagnosis, Hypothesis, Verdict

MAX_ROUNDS = 3


class Evidence(BaseModel):
    search: str
    matches: int
    example: str = ""


class Subject(BaseModel):
    """What is being investigated."""

    service: str
    signals: list[str]
    readings: str
    can_restart: bool


class Outcome(BaseModel):
    confirmed: bool
    cause: str | None = None
    explanation: str = ""
    restart: bool = False
    next_step: str = ""


class Tools(Protocol):
    def container(self) -> ContainerState | None: ...
    def recent_errors(self) -> list[LogPattern]: ...
    def search_logs(self, text: str) -> list[LogPattern]: ...
    def similar_incidents(self, text: str) -> list[str]: ...
    def ask[T: BaseModel](self, prompt: str, schema: type[T]) -> T: ...


Record = Callable[[str, str, dict], None]


class State(TypedDict, total=False):
    container: ContainerState | None
    logs: list[LogPattern]
    similar: list[str]
    round: int
    rejected: list[str]
    hypothesis: Hypothesis
    evidence: list[Evidence]
    verdict: Verdict
    outcome: Outcome


def _bullets(items: list[str]) -> str:
    return "\n".join(f"- {item}" for item in items) or "- none"


def _matched_lines(evidence: list[Evidence]) -> str:
    """Only what was found. A phrase the service words differently is not counter-evidence."""
    lines = {e.example: e.matches for e in evidence if e.matches}
    return _bullets([f"{count} times: {example}" for example, count in lines.items()])


def why_stopped(container: ContainerState) -> tuple[str, str]:
    """The cause and the lasting fix, read from how Docker says the container ended."""
    code = container.exit_code
    if container.out_of_memory:
        return (
            f"{container.name} ran out of memory and was stopped by the system.",
            "Find what uses the memory, or raise the container's memory limit. "
            "Until then it can happen again.",
        )
    if container.status == "created":
        return (
            f"{container.name} was created but never started.",
            f"Check why it didn't start: docker logs {container.name}",
        )
    if code == 137:
        return (
            f"{container.name} was killed from outside (exit code 137).",
            "Check who or what killed it. If nobody did, the machine may have run out of memory.",
        )
    if code in (0, 143):
        return (
            f"{container.name} was stopped, or finished by itself without an error "
            f"(exit code {code}).",
            "Check whether someone stopped it on purpose before starting it again.",
        )
    return (
        f"{container.name} crashed with exit code {code}.",
        f"Read what it logged last: docker logs --tail 50 {container.name}",
    )


def investigate(subject: Subject, tools: Tools, record: Record) -> Outcome:
    """Run one investigation. `record` is called as each step finishes."""

    def inspect(_: State) -> State:
        container = tools.container()
        if container:
            title = f"The container is {container.status}"
            if container.looping:
                title = (
                    f"The container keeps stopping. Docker restarted it {container.restarts} times"
                )
            elif container.stopped:
                title = f"The container has stopped, with exit code {container.exit_code}"
            record("container", title, {})
        return {"container": container}

    def after_inspecting(state: State) -> str:
        container = state["container"]
        return "start_again" if container and container.stopped else "collect"

    def start_again(state: State) -> State:
        container = state["container"]
        cause, lasting_fix = why_stopped(container)
        try:
            logs = tools.recent_errors()
        except SourceError:
            logs = []  # the container's state is enough to act on
        if not container.starts_itself:
            lasting_fix += (
                ' To have Docker start it after a crash, set "restart: unless-stopped" on it.'
            )
        if not subject.can_restart:
            lasting_fix = f"Start it with: docker start {container.name}. {lasting_fix}"
        explanation = f"{cause} It can't answer until it is started again."
        record(
            "proposal",
            "Starting it again should bring it back"
            if subject.can_restart
            else "It needs to be started, but restarts are turned off for this service",
            {
                "explanation": explanation,
                "lasting_fix": lasting_fix,
                "patterns": [{"text": p.example, "count": p.count} for p in logs[:6]],
            },
        )
        return {
            "outcome": Outcome(
                confirmed=True,
                cause=cause,
                explanation=explanation,
                restart=subject.can_restart,
                next_step=lasting_fix,
            )
        }

    def collect(_: State) -> State:
        logs = tools.recent_errors()
        if not logs:
            record("collect", "Found no errors or warnings in the recent logs", {})
            return {"logs": []}
        summary = "; ".join([*subject.signals, *(p.pattern for p in logs[:3])])
        similar = tools.similar_incidents(summary)
        total = sum(p.count for p in logs)
        record(
            "collect",
            f"Read {total} recent errors and warnings, {len(logs)} of them different",
            {
                "patterns": [{"text": p.example, "count": p.count} for p in logs[:6]],
                "similar": similar,
            },
        )
        return {"logs": logs, "similar": similar, "round": 0, "rejected": []}

    def after_collecting(state: State) -> str:
        return "hypothesise" if state["logs"] else "no_leads"

    def no_leads(state: State) -> State:
        container = state["container"]
        if container and container.looping:
            step = (
                f"{container.name} keeps stopping with exit code {container.exit_code}, so "
                f"another restart won't help. Read what it logged last: "
                f"docker logs --tail 50 {container.name}"
            )
        elif container and container.status == "running":
            step = (
                "The container is running and logged nothing unusual, so the logs don't say why. "
                "Check recent changes and the systems it depends on. If it is stuck, a restart "
                "may help."
            )
        else:
            step = "There is nothing in the logs to go on. Check recent changes first."
        return {"outcome": Outcome(confirmed=False, next_step=step)}

    def hypothesise(state: State) -> State:
        logs = [f"({p.count} times) {p.example}" for p in state["logs"][:12]]
        found = tools.ask(
            prompts.HYPOTHESIS.format(
                service=subject.service,
                signals=_bullets(subject.signals),
                readings=subject.readings,
                logs="\n".join(logs),
                similar=_bullets(state["similar"]),
                rejected=_bullets(state["rejected"]),
            ),
            Hypothesis,
        )
        record("hypothesis", found.cause, {"reasoning": found.reasoning})
        return {"hypothesis": found, "round": state["round"] + 1}

    def search_logs(state: State) -> State:
        evidence = []
        for text in dict.fromkeys(state["hypothesis"].log_searches):
            patterns = tools.search_logs(text)
            evidence.append(
                Evidence(
                    search=text,
                    matches=sum(p.count for p in patterns),
                    example=patterns[0].example if patterns else "",
                )
            )
        hits = sum(1 for e in evidence if e.matches)
        record(
            "evidence",
            f"{hits} of {len(evidence)} log searches found matching lines",
            {"evidence": [e.model_dump() for e in evidence]},
        )
        return {"evidence": evidence}

    def judge(state: State) -> State:
        evidence = state["evidence"]
        cause = state["hypothesis"].cause
        if not any(e.matches for e in evidence):
            verdict = Verdict(supported=False, explanation="No log lines matched this cause.")
        else:
            verdict = tools.ask(
                prompts.VERDICT.format(
                    service=subject.service,
                    cause=cause,
                    evidence=_matched_lines(evidence),
                ),
                Verdict,
            )
        record(
            "verdict",
            "The evidence supports this cause" if verdict.supported else "Ruled this cause out",
            {"explanation": verdict.explanation, "supported": verdict.supported},
        )
        rejected = state["rejected"] if verdict.supported else [*state["rejected"], cause]
        return {"verdict": verdict, "rejected": rejected}

    def after_judging(state: State) -> str:
        if state["verdict"].supported:
            return "propose"
        return "give_up" if state["round"] >= MAX_ROUNDS else "hypothesise"

    def propose(state: State) -> State:
        diagnosis = tools.ask(
            prompts.DIAGNOSIS.format(
                service=subject.service,
                cause=state["hypothesis"].cause,
                evidence=_matched_lines(state["evidence"]),
            ),
            Diagnosis,
        )
        looping = state["container"] is not None and state["container"].looping
        restart = diagnosis.restart_helps and subject.can_restart and not looping
        if diagnosis.restart_helps and looping:
            title = "Docker already keeps restarting it, so another restart won't help"
        elif restart:
            title = "A restart should clear this"
        elif diagnosis.restart_helps:
            title = "A restart should clear this, but restarts are turned off for this service"
        else:
            title = "A restart would not fix this"
        record(
            "proposal",
            title,
            {
                "location": diagnosis.location,
                "explanation": diagnosis.explanation,
                "lasting_fix": diagnosis.lasting_fix,
            },
        )
        return {
            "outcome": Outcome(
                confirmed=True,
                cause=state["hypothesis"].cause,
                explanation=diagnosis.explanation,
                restart=restart,
                next_step=diagnosis.lasting_fix,
            )
        }

    def give_up(_: State) -> State:
        record("gave_up", f"No cause could be confirmed after {MAX_ROUNDS} attempts", {})
        return {
            "outcome": Outcome(
                confirmed=False,
                next_step="No cause could be confirmed from the logs. Check recent changes first.",
            )
        }

    graph = StateGraph(State)
    nodes = (
        inspect,
        start_again,
        collect,
        no_leads,
        hypothesise,
        search_logs,
        judge,
        propose,
        give_up,
    )
    for node in nodes:
        graph.add_node(node.__name__, node)
    graph.add_edge(START, "inspect")
    graph.add_conditional_edges("inspect", after_inspecting, ["start_again", "collect"])
    graph.add_conditional_edges("collect", after_collecting, ["hypothesise", "no_leads"])
    graph.add_edge("hypothesise", "search_logs")
    graph.add_edge("search_logs", "judge")
    graph.add_conditional_edges("judge", after_judging, ["propose", "hypothesise", "give_up"])
    for last in ("start_again", "no_leads", "propose", "give_up"):
        graph.add_edge(last, END)
    return graph.compile().invoke({}, {"recursion_limit": 25})["outcome"]

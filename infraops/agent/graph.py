"""The investigation, as a LangGraph state machine.

    collect -> hypothesise -> search_logs -> judge -+-> propose -> END
                    ^                               |
                    +---- not supported, try again -+-> give_up -> END

The model suggests; code decides. A cause only counts as confirmed when a log search the code
ran itself found matching lines, whatever the model says about it.
"""

from collections.abc import Callable
from typing import Protocol, TypedDict

from langgraph.graph import END, START, StateGraph
from pydantic import BaseModel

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
    evidence: list[Evidence] = []
    diagnosis: Diagnosis | None = None
    restart: bool = False


class Tools(Protocol):
    def recent_errors(self) -> list[LogPattern]: ...
    def search_logs(self, text: str) -> list[LogPattern]: ...
    def similar_incidents(self, text: str) -> list[str]: ...
    def ask[T: BaseModel](self, prompt: str, schema: type[T]) -> T: ...


Record = Callable[[str, str, dict], None]


class State(TypedDict, total=False):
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


def investigate(subject: Subject, tools: Tools, record: Record) -> Outcome:
    """Run one investigation. `record` is called as each step finishes."""

    def collect(_: State) -> State:
        logs = tools.recent_errors()
        summary = "; ".join([*subject.signals, *(p.pattern for p in logs[:3])])
        similar = tools.similar_incidents(summary)
        total = sum(p.count for p in logs)
        title = (
            f"Read {total} recent errors and warnings, {len(logs)} of them different"
            if logs
            else "Found no errors or warnings in the recent logs"
        )
        record(
            "collect",
            title,
            {
                "patterns": [{"text": p.example, "count": p.count} for p in logs[:6]],
                "similar": similar,
            },
        )
        return {"logs": logs, "similar": similar, "round": 0, "rejected": []}

    def hypothesise(state: State) -> State:
        logs = [f"({p.count} times) {p.example}" for p in state["logs"][:12]]
        found = tools.ask(
            prompts.HYPOTHESIS.format(
                service=subject.service,
                signals=_bullets(subject.signals),
                readings=subject.readings,
                logs="\n".join(logs) or "no error lines",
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
        restart = diagnosis.restart_helps and subject.can_restart
        if restart:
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
                evidence=state["evidence"],
                diagnosis=diagnosis,
                restart=restart,
            )
        }

    def give_up(_: State) -> State:
        record("gave_up", f"No cause could be confirmed after {MAX_ROUNDS} attempts", {})
        return {"outcome": Outcome(confirmed=False)}

    graph = StateGraph(State)
    for node in (collect, hypothesise, search_logs, judge, propose, give_up):
        graph.add_node(node.__name__, node)
    graph.add_edge(START, "collect")
    graph.add_edge("collect", "hypothesise")
    graph.add_edge("hypothesise", "search_logs")
    graph.add_edge("search_logs", "judge")
    graph.add_conditional_edges("judge", after_judging, ["propose", "hypothesise", "give_up"])
    graph.add_edge("propose", END)
    graph.add_edge("give_up", END)
    return graph.compile().invoke({}, {"recursion_limit": 25})["outcome"]

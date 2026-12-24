"""What the model is allowed to say. Anything else is rejected."""

from typing import Annotated, Literal, get_args

from pydantic import BaseModel, Field, StringConstraints, field_validator

SearchTerm = Annotated[str, StringConstraints(strip_whitespace=True, min_length=3, max_length=80)]


class Hypothesis(BaseModel):
    cause: str = Field(min_length=5, max_length=300, description="Most likely root cause")
    reasoning: str = Field(min_length=5, max_length=600)
    log_searches: list[SearchTerm] = Field(
        min_length=1,
        max_length=4,
        description="Short exact phrases, copied from the logs, that prove it",
    )


# Field order matters below: the model writes fields in this order, so it has to reason before it
# commits to a decision.


class Verdict(BaseModel):
    explanation: str = Field(min_length=5, max_length=400)
    supported: bool = Field(description="False if the lines point to a different cause")


FaultLocation = Literal[
    "in_memory_state", "configuration", "code_bug", "disk_or_resources", "another_system", "unclear"
]


class Diagnosis(BaseModel):
    """The model says where the fault lives. Code decides whether a restart follows from that."""

    explanation: str = Field(min_length=5, max_length=400)
    location: FaultLocation
    lasting_fix: str = Field(
        min_length=5, max_length=500, description="What a person should change so it stays fixed"
    )

    @field_validator("explanation", "lasting_fix")
    @classmethod
    def _plain_words(cls, text: str) -> str:
        """People read these fields, so the codes for locations are spelled out."""
        for code in get_args(FaultLocation):
            text = text.replace(code, code.replace("_", " "))
        return text

    @property
    def restart_helps(self) -> bool:
        return self.location == "in_memory_state"

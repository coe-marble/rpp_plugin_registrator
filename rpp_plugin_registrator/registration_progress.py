"""Progress records emitted by the coordinating registration thread."""

from dataclasses import dataclass


@dataclass(frozen=True)
class RegistrationProgress:
    phase: str
    completed: int
    total: int
    item: str = ""
    status: str = "running"
    message: str = ""

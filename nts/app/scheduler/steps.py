"""Common step result type returned by each stage implementation."""
from __future__ import annotations

from dataclasses import dataclass


@dataclass
class StepResult:
    status: str                       # progress | stage_done | review | wait | job_done
    completed: int | None = None
    total: int | None = None
    unit_type: str | None = None
    unit_id: str | None = None
    waiting_reason: str | None = None  # waiting_* (review or resource)
    detail: str | None = None
    next_stage: str | None = None
    retry_after_s: float | None = None
    checkpoint_id: str | None = None
    eta_at: str | None = None          # the stage's own evidence-based ETA (with own_eta; None = not estimable yet)
    own_eta: bool = False


class GateError(RuntimeError):
    """Raised when a stage is attempted before its upstream snapshot is committed (AT-03/AT-10)."""

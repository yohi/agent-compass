"""Monotonic shared runtime budget for the multi-stage knowledge pipeline."""

import math
import time


JOB_HARD_TIMEOUT_SECONDS = 90 * 60
SOFT_CUTOFF_SECONDS = 70 * 60
FINALIZATION_RESERVE_SECONDS = JOB_HARD_TIMEOUT_SECONDS - SOFT_CUTOFF_SECONDS
PROVIDER_TIMEOUT_SECONDS = 180
REQUEST_SPACING_SECONDS = 15
RECEIPT_TIMEOUT_SECONDS = 2 * 60
INFERENCE_OPERATION_SECONDS = (
    PROVIDER_TIMEOUT_SECONDS
    + REQUEST_SPACING_SECONDS
    + RECEIPT_TIMEOUT_SECONDS
)


class RuntimeBudget:
    """A process-independent monotonic deadline and bounded effect checks."""

    def __init__(self, deadline_monotonic, *, monotonic=time.monotonic):
        if isinstance(deadline_monotonic, bool) \
                or not isinstance(deadline_monotonic, (int, float)) \
                or not math.isfinite(deadline_monotonic):
            raise ValueError("runtime_deadline_invalid")
        self.deadline_monotonic = float(deadline_monotonic)
        self.soft_deadline_monotonic = (
            self.deadline_monotonic - FINALIZATION_RESERVE_SECONDS
        )
        self._monotonic = monotonic

    def hard_remaining(self):
        return max(0.0, self.deadline_monotonic - self._monotonic())

    def can_start_inference(self, operation_seconds=INFERENCE_OPERATION_SECONDS):
        return self.can_start_before_soft(operation_seconds)

    def can_start_before_soft(self, operation_seconds):
        return (
            isinstance(operation_seconds, (int, float))
            and not isinstance(operation_seconds, bool)
            and math.isfinite(operation_seconds)
            and operation_seconds >= 0
            and self._monotonic() + operation_seconds
            <= self.soft_deadline_monotonic
        )

    def can_start_finalization(self, operation_seconds):
        return (
            isinstance(operation_seconds, (int, float))
            and not isinstance(operation_seconds, bool)
            and math.isfinite(operation_seconds)
            and operation_seconds >= 0
            and operation_seconds <= self.hard_remaining()
        )

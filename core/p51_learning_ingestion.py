from __future__ import annotations

from dataclasses import dataclass
from enum import Enum

from core.p49_outcome_reconciliation import ReconciliationState
from core.p50_automation_result_snapshot import AutomationResultSnapshot


class LearningEligibility(str, Enum):
    VERIFIED = "VERIFIED"  # Reserved for an independently authenticated provider adapter.
    MATCHED_NOT_AUTHENTICATED = "MATCHED_NOT_AUTHENTICATED"
    UNVERIFIED = "UNVERIFIED"
    MISMATCHED = "MISMATCHED"


@dataclass(frozen=True)
class LearningIngestionRecord:
    cycle_id: str
    outcome: str
    financial_result: float | None
    eligibility: LearningEligibility


class LearningIngestionBoundary:
    """Classifies factual snapshots without turning them into learned knowledge."""

    def ingest(self, snapshot: AutomationResultSnapshot | None) -> LearningIngestionRecord:
        if not isinstance(snapshot, AutomationResultSnapshot):
            raise ValueError("invalid automation result snapshot")
        if not isinstance(snapshot.cycle_id, str) or not snapshot.cycle_id.strip():
            raise ValueError("cycle_id is required")
        eligibility = {
            # P49 MATCHED only means caller-supplied fields agree; it does not authenticate a broker source.
            ReconciliationState.MATCHED: LearningEligibility.MATCHED_NOT_AUTHENTICATED,
            ReconciliationState.UNVERIFIED: LearningEligibility.UNVERIFIED,
            ReconciliationState.MISMATCHED: LearningEligibility.MISMATCHED,
        }[snapshot.reconciliation_state]
        return LearningIngestionRecord(
            cycle_id=snapshot.cycle_id,
            outcome=snapshot.outcome,
            financial_result=snapshot.financial_result,
            eligibility=eligibility,
        )

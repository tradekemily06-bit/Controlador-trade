import pytest

from core.p49_outcome_reconciliation import ReconciliationState
from core.p50_automation_result_snapshot import AutomationResultSnapshot
from core.p51_learning_ingestion import LearningEligibility, LearningIngestionBoundary
from core.p52_learning_evidence import LearningEvidenceBoundary


def record(state):
    return LearningIngestionBoundary().ingest(
        AutomationResultSnapshot("cycle-52", "COMPLETED", "WIN", 8.0, state)
    )


def test_only_explicitly_verified_record_becomes_factual_evidence():
    from core.p51_learning_ingestion import LearningIngestionRecord

    trusted_adapter_record = LearningIngestionRecord(
        cycle_id="cycle-52",
        outcome="WIN",
        financial_result=8.0,
        eligibility=LearningEligibility.VERIFIED,
    )
    evidence = LearningEvidenceBoundary().build(trusted_adapter_record)
    assert evidence.factual is True
    assert evidence.cycle_id == "cycle-52"
    assert evidence.outcome == "WIN"


@pytest.mark.parametrize("state", [ReconciliationState.MATCHED, ReconciliationState.UNVERIFIED, ReconciliationState.MISMATCHED])
def test_unverified_or_only_matched_records_are_rejected(state):
    with pytest.raises(ValueError):
        LearningEvidenceBoundary().build(record(state))


def test_invalid_record_fails_closed():
    with pytest.raises(ValueError):
        LearningEvidenceBoundary().build(None)


def test_evidence_is_immutable():
    from core.p51_learning_ingestion import LearningIngestionRecord

    trusted_adapter_record = LearningIngestionRecord(
        cycle_id="cycle-52",
        outcome="WIN",
        financial_result=8.0,
        eligibility=LearningEligibility.VERIFIED,
    )
    evidence = LearningEvidenceBoundary().build(trusted_adapter_record)
    with pytest.raises(Exception):
        evidence.outcome = "LOSS"

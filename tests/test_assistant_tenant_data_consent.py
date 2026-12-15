import pytest

from assistant.tenant_data_consent import TenantAssistantDataConsentStore
from security.sqlite_tenant_storage import SQLiteTenantStorage
from security.tenant_context import TenantContext


def test_assistant_external_data_consent_is_tenant_and_subject_scoped_and_revocable(tmp_path):
    storage = SQLiteTenantStorage(tmp_path / "tenant-consent.sqlite3")
    consents = TenantAssistantDataConsentStore(storage)
    alice = TenantContext("tenant-a", "alice")
    bob = TenantContext("tenant-a", "bob")
    another_tenant = TenantContext("tenant-b", "alice")

    assert consents.status(alice)["granted"] is False
    assert consents.status(bob)["granted"] is False
    assert consents.status(another_tenant)["granted"] is False

    granted = consents.record(
        alice, action="GRANTED", policy_version=consents.POLICY_VERSION
    )
    assert granted["granted"] is True
    assert consents.is_granted(alice) is True
    assert consents.is_granted(bob) is False

    revoked = consents.record(
        alice, action="REVOKED", policy_version=consents.POLICY_VERSION
    )
    assert revoked["granted"] is False
    assert consents.is_granted(alice) is False

    events = storage.get(alice, consents.STORAGE_KEY)
    assert [event["action"] for event in events] == ["GRANTED", "REVOKED"]
    assert events[0]["event_id"] != events[1]["event_id"]


def test_assistant_external_data_consent_rejects_stale_policy_and_untrusted_identity(tmp_path):
    consents = TenantAssistantDataConsentStore(
        SQLiteTenantStorage(tmp_path / "tenant-consent.sqlite3")
    )
    alice = TenantContext("tenant-a", "alice")

    with pytest.raises(ValueError, match="not current"):
        consents.record(alice, action="GRANTED", policy_version="old-policy")

    with pytest.raises(PermissionError):
        consents.status({"tenant_id": "tenant-a", "subject_id": "alice"})


def test_assistant_consent_policy_discloses_scope_and_revocation_limit():
    policy = TenantAssistantDataConsentStore.policy()

    assert policy["provider"] == "OpenAI API"
    assert "contexto fiscal individual" in policy["disclosure"]
    assert "mensagens recentes" in policy["disclosure"]
    assert "não são usados para treinar modelos por padrão, salvo se" in policy["disclosure"]
    assert "30 dias" in policy["disclosure"]
    assert "store=false" in policy["disclosure"]
    assert "não desativa os logs" in policy["disclosure"]
    assert "1.000 eventos" in policy["disclosure"]
    assert policy["provider_data_controls_url"].startswith("https://developers.openai.com/")
    assert "Revogar" in policy["disclosure"]
    assert policy["scope"] == TenantAssistantDataConsentStore.SCOPE

def test_assistant_consent_policy_update_requires_new_grant_but_preserves_history(tmp_path):
    storage = SQLiteTenantStorage(tmp_path / "tenant-consent-policy.sqlite3")
    consents = TenantAssistantDataConsentStore(storage)
    alice = TenantContext("tenant-a", "alice")

    old_version = consents.POLICY_VERSION
    consents.record(alice, action="GRANTED", policy_version=old_version)
    assert consents.is_granted(alice) is True

    consents.POLICY_VERSION = "new-policy-version"
    assert consents.is_granted(alice) is False

    renewed = consents.record(
        alice, action="GRANTED", policy_version=consents.POLICY_VERSION
    )
    assert renewed["granted"] is True
    events = storage.get(alice, consents.STORAGE_KEY)
    assert [event["policy_version"] for event in events] == [
        old_version, "new-policy-version"
    ]


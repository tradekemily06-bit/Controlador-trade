from pathlib import Path


SCRIPT = Path(__file__).with_name("push-subscription.js").read_text(encoding="utf-8")


def test_push_subscription_client_is_explicit_and_does_not_auto_prompt():
    assert 'window.ControladorPush = Object.freeze({ subscribe, unsubscribe })' in SCRIPT
    assert "Notification.requestPermission()" in SCRIPT
    assert "pushManager.subscribe" in SCRIPT
    assert "fetch(" in SCRIPT
    assert "localStorage" in SCRIPT
    assert SCRIPT.count("Notification.requestPermission()") == 1
    assert SCRIPT.index("Notification.requestPermission()") > SCRIPT.index("async function subscribe(")
    assert SCRIPT.index("registration.pushManager.subscribe(") > SCRIPT.index("async function subscribe(")


def test_push_client_uses_authenticated_same_origin_endpoints_and_vapid_public_key():
    assert '"/api/push/public-key"' in SCRIPT
    assert '"/api/push/subscriptions"' in SCRIPT
    assert 'Authorization: `Bearer ${token}`' in SCRIPT
    assert "applicationServerKey" in SCRIPT
    assert 'method: "DELETE"' in SCRIPT
    assert "credentials: \"include\"" not in SCRIPT


def test_push_client_keeps_permission_and_subscription_calls_inside_explicit_method():
    permission_index = SCRIPT.index("Notification.requestPermission()")
    subscribe_index = SCRIPT.index("registration.pushManager.subscribe")
    function_index = SCRIPT.index("async function subscribe(")
    assert permission_index > function_index
    assert subscribe_index > function_index


def test_push_client_supports_explicit_https_api_origin_for_hosted_frontend():
    assert "apiBaseUrl" in SCRIPT
    assert 'base.protocol !== "https:"' in SCRIPT
    assert 'base.username || base.password || base.search || base.hash' in SCRIPT
    assert 'endpoint("/api/push/public-key", apiBaseUrl)' in SCRIPT
    assert 'endpoint("/api/push/subscriptions", apiBaseUrl)' in SCRIPT


def test_push_client_replaces_stale_subscription_after_vapid_key_rotation():
    assert "sameKey(" in SCRIPT
    assert "subscription.options.applicationServerKey" in SCRIPT
    assert "await subscription.unsubscribe()" in SCRIPT
    assert "applicationServerKey" in SCRIPT

from pathlib import Path


SCRIPT = Path(__file__).with_name("push-subscription.js").read_text(encoding="utf-8")


def test_push_subscription_client_is_explicit_and_does_not_auto_prompt():
    assert 'window.ControladorPush = Object.freeze({ subscribe, unsubscribe })' in SCRIPT
    assert "Notification.requestPermission()" in SCRIPT
    assert "pushManager.subscribe" in SCRIPT
    assert "fetch(" in SCRIPT
    assert "localStorage" in SCRIPT
    assert "subscribe()" not in SCRIPT.replace("async function subscribe({ accessToken } = {})", "")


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

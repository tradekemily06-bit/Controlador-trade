from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WEB = (ROOT / "web" / "index.html").read_text(encoding="utf-8")
APP = (ROOT / "app.py").read_text(encoding="utf-8")
SERVICE = (ROOT / "integration" / "ecosystem_configuration_runtime.py").read_text(encoding="utf-8")


def test_single_market_connection_indicator_has_only_the_five_allowed_states():
    assert 'id="marketConnectionIndicator"' in WEB
    assert "new Set(['ONLINE','DESATUALIZADO','DESCONECTADO','ERRO','SIMULAÇÃO'])" in WEB
    assert "marketConnectionState').textContent=state" in WEB
    assert "setInterval(()=>{refreshMarketConnection();},15000)" in WEB
    assert '"/api/market/connection-status"' in APP
    assert "get_market_connection_status" in SERVICE


def test_market_indicator_ignores_out_of_order_polling_responses():
    assert "let marketConnectionRequestSequence=0;" in WEB
    assert "requestSequence!==marketConnectionRequestSequence" in WEB


def test_market_indicator_is_not_based_on_account_registration_or_user_presence():
    assert "get_account_mode()" in SERVICE
    assert "fetch_market_data(" in SERVICE
    assert "last_update" in SERVICE
    assert "execution_allowed" in SERVICE
    assert '"real": "DESABILITADO"' in SERVICE


def test_indicator_starts_fail_closed_without_showing_multiple_statuses():
    assert 'id="marketConnectionState" style="font-size:17px;font-weight:850;margin-top:4px;color:#ff7676">DESCONECTADO</div>' in WEB
    assert "SIMULAÇÃO" in WEB
    assert "e instanceof TypeError?'DESCONECTADO':'ERRO'" in WEB

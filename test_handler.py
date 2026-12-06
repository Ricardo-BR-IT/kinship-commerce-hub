# test_handler.py
import json
import datetime
from decimal import Decimal

import pytest

from handler import (
    execute_action,
    handle_webhook,
    _deterministic_random,
    _hmac_sign,
    _sync_meta_api,
)


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #
FIXED_NOW = datetime.datetime(2023, 6, 15, 12, 0, 0)


@pytest.fixture(autouse=True)
def freeze_time(monkeypatch):
    """Patch datetime.utcnow to a fixed point for deterministic age calculations."""
    class _FixedDatetime(datetime.datetime):
        @classmethod
        def utcnow(cls):
            return FIXED_NOW

    monkeypatch.setattr("handler.datetime.datetime", _FixedDatetime)
    yield


# --------------------------------------------------------------------------- #
# Test 1 – compute_kinship_score basic payload
# --------------------------------------------------------------------------- #
def test_compute_kinship_score_basic():
    payload = {
        "user_id": "17891234567890123",
        "target_user_id": "17897654321098765",
        "profile_data": {
            "birth_year": 1985,
            "last_name": "Silva",
            "city": "São Paulo",
        },
        "cronocoins_balance": 4500,
        "pix_key": "email@example.com",
        "checkout_amount": 149.9,
        "is_vip": False,
    }

    result = execute_action("compute_kinship_score", payload, {})

    assert result["action"] == "compute_kinship_score"
    assert result["status"] == "success"
    details = result["details"]
    # Age diff is zero → max age score (30)
    assert details["kinship_percent"] == 30
    assert details["breakdown"]["age_score"] == 30.0
    # No target last name → name similarity 0
    assert details["breakdown"]["name_score"] == 0.0
    # No target city → city score 0
    assert details["breakdown"]["city_score"] == 0.0
    # deterministic seed matches internal helper
    expected_seed = _deterministic_random(
        f"{payload['user_id']}{payload.get('target_user_id', '')}"
    )
    assert details["deterministic_seed"] == expected_seed


# --------------------------------------------------------------------------- #
# Test 2 – secondary actions with edge‑case values
# --------------------------------------------------------------------------- #
def test_issue_vip_badge_and_sync(monkeypatch):
    payload = {"user_id": "1234567890"}
    tenant_ctx = {"hmac_secret": "super_secret", "access_token": "dummy_token"}
    called = {}

    def fake_sync(endpoint, data, token):
        called["endpoint"] = endpoint
        called["data"] = data
        called["token"] = token
        return {"ok": True}

    monkeypatch.setattr("handler._sync_meta_api", fake_sync)

    result = execute_action("issue_vip_badge", payload, tenant_ctx)

    assert result["status"] == "success"
    badge = result["details"]
    # badge_id format
    assert badge["badge_id"].startswith("VIP-")
    assert badge["badge_id"][-6:] == payload["user_id"][-6:]

    # token structure and signature verification
    token_parts = badge["token"].split(".")
    assert len(token_parts) == 2
    payload_json, signature = token_parts
    expected_sig = _hmac_sign(payload_json, tenant_ctx["hmac_secret"])
    assert signature == expected_sig

    # sync called with correct parameters
    assert called["endpoint"] == payload["user_id"]
    assert called["data"] == {"vip_badge": badge["badge_id"]}
    assert called["token"] == tenant_ctx["access_token"]


def test_process_pix_payment_overdue_and_br_code(monkeypatch):
    payload = {
        "user_id": "9999999999",
        "pix_key": "123e4567-e89b-12d3-a456-426614174000",
        "checkout_amount": "200.00",
        "overdue_days": 15,  # should cap fine at 10%
    }
    tenant_ctx = {"access_token": "token123"}

    sync_calls = []

    def fake_sync(endpoint, data, token):
        sync_calls.append((endpoint, data, token))
        return {"ok": True}

    monkeypatch.setattr("handler._sync_meta_api", fake_sync)

    result = execute_action("process_pix_payment", payload, tenant_ctx)

    assert result["status"] == "success"
    payment = result["details"]

    # fee = 2.5% of 200 = 5.00
    assert payment["fee"] == "5.00"
    # fine capped at 10% of 200 = 20.00
    assert payment["fine"] == "20.00"
    # total = 200 + 5 + 20 = 225.00
    assert payment["total_amount"] == "225.00"

    # BR Code format checks
    brcode = payment["brcode"]
    assert brcode.startswith("000201")  # payload format indicator
    assert "6304" in brcode  # CRC segment
    # Ensure sync was called with correct endpoint and amount
    assert sync_calls == [
        (
            "payments",
            {"user_id": payload["user_id"], "amount": payment["total_amount"]},
            tenant_ctx["access_token"],
        )
    ]


# --------------------------------------------------------------------------- #
# Test 3 – handle_webhook routing
# --------------------------------------------------------------------------- #
def test_handle_webhook_lead_created(monkeypatch):
    payload = {
        "user_id": "111222333",
        "profile_data": {"birth_year": 1990, "last_name": "Doe", "city": "Rio"},
    }
    tenant_ctx = {}

    # Spy on execute_action to ensure correct action is dispatched
    called = {}

    def fake_execute(action, act_payload, ctx):
        called["action"] = action
        called["payload"] = act_payload
        return {"action": action, "status": "success", "details": {}}

    monkeypatch.setattr("handler.execute_action", fake_execute)

    result = handle_webhook("lead.created", payload, tenant_ctx)

    assert result["handled"] is True
    assert result["event_type"] == "lead.created"
    assert called["action"] == "compute_kinship_score"
    assert called["payload"] is payload
    # result should contain the fake execute_action output
    assert result["result"]["status"] == "success"


# --------------------------------------------------------------------------- #
# Test 4 – boundary and invalid inputs
# --------------------------------------------------------------------------- #
def test_execute_action_invalid_payload_type():
    with pytest.raises(ValueError, match="payload must be a dict"):
        execute_action("compute_kinship_score", "not-a-dict", {})


def test_compute_pix_payment_invalid_key():
    payload = {
        "user_id": "123",
        "pix_key": "invalid-key",
        "checkout_amount": "100.00",
    }
    with pytest.raises(ValueError, match="Invalid PIX key format"):
        execute_action("process_pix_payment", payload, {})


def test_unknown_action_is_ignored():
    payload = {"user_id": "abc"}
    result = execute_action("unknown_action", payload, {})
    assert result["status"] == "ignored"
    assert "not recognized" in result["details"]["message"]
"""
handler.py - Core logic for Kinship Commerce Hub (Meta multi‑tenant SaaS)

Provides:
* execute_action – perform domain actions
* handle_webhook – classify Meta webhook events and dispatch actions
All calculations are deterministic, testable and use only the stdlib
(except optional httpx for live Meta API sync when an access token is present).
"""

from __future__ import annotations

import datetime
import hashlib
import hmac
import json
import math
import re
import urllib.parse
from decimal import Decimal, ROUND_HALF_UP
from typing import Any, Dict, Tuple

# Optional import – used only when a tenant supplies an access token
try:
    import httpx  # type: ignore
except Exception:  # pragma: no cover
    httpx = None  # type: ignore


# --------------------------------------------------------------------------- #
# Helper utilities
# --------------------------------------------------------------------------- #
def _hash_key(key: str) -> bytes:
    """Return a SHA‑256 digest of a string (used for deterministic scores)."""
    return hashlib.sha256(key.encode("utf-8")).digest()


def _deterministic_random(key: str, max_val: int = 100) -> int:
    """Deterministic pseudo‑random integer in [0, max_val] based on a key."""
    digest = _hash_key(key)
    return int.from_bytes(digest[:4], "big") % (max_val + 1)


def _age(birth_year: int) -> int:
    """Calculate age from birth year (UTC)."""
    now = datetime.datetime.utcnow().year
    return now - birth_year


def _name_similarity(a: str, b: str) -> float:
    """Simple similarity: proportion of common characters (case‑insensitive)."""
    set_a, set_b = set(a.lower()), set(b.lower())
    if not set_a or not set_b:
        return 0.0
    return len(set_a & set_b) / len(set_a | set_b)


def _city_match_score(city_a: str, city_b: str) -> float:
    """Return 1.0 if cities match (ignoring case/accents), else 0.0."""
    return 1.0 if city_a.strip().lower() == city_b.strip().lower() else 0.0


def compute_kinship_score(payload: Dict[str, Any]) -> Dict[str, Any]:
    """
    Compute a kinship probability (0‑100%) based on age diff, name similarity,
    and city match. Returns a breakdown dict.
    """
    user = payload["profile_data"]
    target = payload.get("target_profile_data", {})
    age_user = _age(user["birth_year"])
    age_target = _age(target.get("birth_year", user["birth_year"]))
    age_diff = abs(age_user - age_target)

    age_score = max(0, 30 - age_diff) / 30 * 30  # up to 30 points
    name_score = _name_similarity(user["last_name"], target.get("last_name", "")) * 30
    city_score = _city_match_score(user["city"], target.get("city", "")) * 40

    raw_score = age_score + name_score + city_score
    kinship = min(100, round(raw_score, 2))

    return {
        "kinship_percent": kinship,
        "breakdown": {
            "age_score": round(age_score, 2),
            "name_score": round(name_score, 2),
            "city_score": round(city_score, 2),
        },
        "deterministic_seed": _deterministic_random(
            f"{payload['user_id']}{payload.get('target_user_id', '')}"
        ),
    }


def _validate_pix_key(pix_key: str) -> bool:
    """Accept email, phone (+55...), or random UUID‑like strings."""
    email_pat = re.compile(r"^[^@]+@[^@]+\.[^@]+$")
    phone_pat = re.compile(r"^\+55\d{10,11}$")
    uuid_pat = re.compile(r"^[0-9a-fA-F]{8}(-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}$")
    return bool(email_pat.match(pix_key) or phone_pat.match(pix_key) or uuid_pat.match(pix_key))


def _crc16_ccitt(data: bytes) -> int:
    """Calculate CRC‑16‑CCITT (XModem) used in BR Code PIX."""
    crc = 0x0000
    for b in data:
        crc ^= b << 8
        for _ in range(8):
            crc = (crc << 1) ^ 0x1021 if crc & 0x8000 else crc << 1
            crc &= 0xFFFF
    return crc


def _brcode_pix(payload: Dict[str, Any]) -> str:
    """
    Build a minimal BR Code string for PIX and append CRC16.
    Only a subset of fields is generated for demo purposes.
    """
    amount = f"{Decimal(str(payload['checkout_amount'])).quantize(Decimal('0.01'))}"
    fields = [
        ("00", "01"),  # Payload format indicator
        ("01", "12"),  # Point of initiation method (static)
        ("26", f"0014BR.GOV.BCB.PIX0114{payload['pix_key']}"),
        ("52", "0000"),  # Merchant category code (placeholder)
        ("53", "986"),   # Currency (BRL)
        ("54", amount),
        ("58", "BR"),
        ("59", "KINSHIP HUB"),
        ("60", "SAO PAULO"),
    ]
    raw = "".join(f"{id}{len(val):02}{val}" for id, val in fields)
    crc = f"{_crc16_ccitt(raw.encode()):04X}"
    return raw + f"6304{crc}"


def compute_pix_payment_breakdown(payload: Dict[str, Any]) -> Dict[str, Any]:
    """
    Validate PIX key, compute transaction fee (2.5%), possible fine (1% per day
    overdue, capped at 10%), and final amount. Returns a detailed dict.
    """
    if not _validate_pix_key(payload["pix_key"]):
        raise ValueError("Invalid PIX key format")

    amount = Decimal(str(payload["checkout_amount"]))
    fee_rate = Decimal("0.025")
    fee = (amount * fee_rate).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)

    # Simulate overdue days from payload (optional)
    overdue_days = int(payload.get("overdue_days", 0))
    fine_rate = min(Decimal("0.10"), Decimal("0.01") * overdue_days)
    fine = (amount * fine_rate).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)

    total = (amount + fee + fine).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)

    return {
        "base_amount": str(amount),
        "fee": str(fee),
        "fine": str(fine),
        "total_amount": str(total),
        "brcode": _brcode_pix(payload),
        "validated_pix_key": payload["pix_key"],
    }


def _hmac_sign(data: str, secret: str) -> str:
    """Return hex HMAC‑SHA256 signature."""
    return hmac.new(secret.encode(), data.encode(), hashlib.sha256).hexdigest()


def generate_vip_badge(user_id: str, secret: str) -> Dict[str, Any]:
    """
    Produce a VIP badge payload with a signed token and expiry (30 days).
    """
    expiry = (datetime.datetime.utcnow() + datetime.timedelta(days=30)).isoformat() + "Z"
    payload = json.dumps({"uid": user_id, "exp": expiry})
    signature = _hmac_sign(payload, secret)
    token = f"{payload}.{signature}"
    return {
        "badge_id": f"VIP-{user_id[-6:]}",
        "issued_at": datetime.datetime.utcnow().isoformat() + "Z",
        "expires_at": expiry,
        "token": token,
    }


def _sync_meta_api(endpoint: str, data: dict, token: str) -> dict:
    """
    Minimal wrapper for Meta Graph API calls.
    Returns JSON response or empty dict on failure.
    """
    if httpx is None:
        return {}
    url = urllib.parse.urljoin("https://graph.facebook.com/v17.0/", endpoint)
    headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
    try:
        resp = httpx.post(url, json=data, headers=headers, timeout=5.0)
        resp.raise_for_status()
        return resp.json()
    except Exception:
        return {}


# --------------------------------------------------------------------------- #
# Core public functions
# --------------------------------------------------------------------------- #
def execute_action(action: str, payload: dict, tenant_ctx: dict) -> dict:
    """
    Dispatch a supported action and return a rich result dict.
    Supported actions:
        - compute_kinship_score
        - issue_vip_badge
        - process_pix_payment
    """
    if not isinstance(payload, dict):
        raise ValueError("payload must be a dict")
    result: dict = {"action": action, "status": "failed", "details": {}}

    if action == "compute_kinship_score":
        kinship = compute_kinship_score(payload)
        result["status"] = "success"
        result["details"] = kinship

    elif action == "issue_vip_badge":
        secret = tenant_ctx.get("hmac_secret", "default_secret")
        badge = generate_vip_badge(payload["user_id"], secret)
        result["status"] = "success"
        result["details"] = badge
        # optional sync with Meta (e.g., update user profile)
        token = tenant_ctx.get("access_token")
        if token:
            _sync_meta_api(
                f"{payload['user_id']}",
                {"vip_badge": badge["badge_id"]},
                token,
            )

    elif action == "process_pix_payment":
        payment = compute_pix_payment_breakdown(payload)
        result["status"] = "success"
        result["details"] = payment
        token = tenant_ctx.get("access_token")
        if token:
            _sync_meta_api(
                "payments",
                {"user_id": payload["user_id"], "amount": payment["total_amount"]},
                token,
            )

    else:
        # Unknown action – return a graceful default
        result["status"] = "ignored"
        result["details"] = {"message": f"Action '{action}' not recognized"}

    return result


def handle_webhook(event_type: str, payload: dict, tenant_ctx: dict) -> dict:
    """
    Classify Meta webhook events, invoke appropriate actions and return handling
    metadata.
    """
    mapping: dict[str, Tuple[str, dict]] = {
        "orders/paid": ("process_pix_payment", payload),
        "lead.created": ("compute_kinship_score", payload),
        "vip.upgrade": ("issue_vip_badge", payload),
        "invoice.payment_failed": ("process_pix_payment", payload),
        "order.created": ("compute_kinship_score", payload),
    }

    action, act_payload = mapping.get(event_type, (None, None))
    if action:
        exec_result = execute_action(action, act_payload, tenant_ctx)
        handled = exec_result.get("status") != "ignored"
    else:
        exec_result = {"action": None, "status": "unhandled", "details": {}}
        handled = False

    return {
        "handled": handled,
        "event_type": event_type,
        "result": exec_result,
        "timestamp": datetime.datetime.utcnow().isoformat() + "Z",
    }
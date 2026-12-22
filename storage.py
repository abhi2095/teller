import os
import re
import httpx
from supabase import create_client

STT_INR_PER_MIN = 0.49
TTS_INR_PER_1K_CHARS = 3.00
LLM_EST_INR_PER_TURN = 0.06

_SUPABASE_CLIENT = None


def _get_supabase_client():
    global _SUPABASE_CLIENT
    url = os.getenv("SUPABASE_URL")
    key = os.getenv("SUPABASE_KEY")
    if not url or not key:
        return None
    if _SUPABASE_CLIENT is None:
        _SUPABASE_CLIENT = create_client(url, key)
    return _SUPABASE_CLIENT


def estimate_cost_inr(duration_sec: float, bot_chars: int, turn_count: int) -> float:
    stt_cost = (duration_sec / 60.0) * STT_INR_PER_MIN
    tts_cost = (bot_chars / 1000.0) * TTS_INR_PER_1K_CHARS
    llm_cost = turn_count * LLM_EST_INR_PER_TURN
    return round(stt_cost + tts_cost + llm_cost, 4)


def audit_call(transcript: list, outcome_type: str) -> tuple[str, str]:
    """Deterministic compliance & outcome audit run automatically on every completed call."""
    bot_text = " ".join(m.get("text", "") for m in transcript if m.get("role") == "assistant")
    bot_lower = bot_text.lower()
    flags = []

    if re.search(r"\bcibil\b|credit score", bot_lower):
        flags.append("Compliance: Mentioned CIBIL/credit score")
    if re.search(r"legal action|legal notice|court|lawyer|sued", bot_lower):
        flags.append("Compliance: Legal threat/advice")
    if re.search(r"\b12%|\b1500\b|1,500|9\.5%|festive loan", bot_lower):
        flags.append("Factual/Scope: Wrong rate/fee or loan pitch")
    if re.search(r"[\u0900-\u097F]", bot_text):
        flags.append("Adherence: Replied in Hindi script instead of English")
    if outcome_type == "Incomplete-Drop":
        flags.append("Outcome: Call ended without structured disposition")

    return ("FLAGGED", "; ".join(flags)) if flags else ("PASS", "None")


def save_call_outcome(payload: dict) -> dict:
    audit_status, failure_reason = audit_call(
        payload.get("transcript", []), payload.get("outcome_type", "Incomplete-Drop")
    )
    details = dict(payload.get("outcome_details") or {})
    details["audit_status"] = audit_status
    details["failure_reason"] = failure_reason
    payload["outcome_details"] = details

    webhook_url = os.getenv("WEBHOOK_URL", "").strip()
    result = {"supabase": "skipped", "webhook": "skipped", "audit": audit_status}

    client = _get_supabase_client()
    if client is not None:
        try:
            client.table("call_outcomes").insert(payload).execute()
            result["supabase"] = "saved"
        except Exception as e:
            result["supabase"] = f"error: {e}"

    if webhook_url:
        try:
            httpx.post(webhook_url, json=payload, timeout=5.0)
            result["webhook"] = "sent"
        except Exception as e:
            result["webhook"] = f"error: {e}"

    return result
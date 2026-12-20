import os
import httpx
from supabase import create_client

STT_INR_PER_MIN = 0.49
TTS_INR_PER_1K_CHARS = 3.00
LLM_EST_INR_PER_TURN = 0.06


def estimate_cost_inr(duration_sec: float, bot_chars: int, turn_count: int) -> float:
    stt_cost = (duration_sec / 60.0) * STT_INR_PER_MIN
    tts_cost = (bot_chars / 1000.0) * TTS_INR_PER_1K_CHARS
    llm_cost = turn_count * LLM_EST_INR_PER_TURN
    return round(stt_cost + tts_cost + llm_cost, 4)


def save_call_outcome(payload: dict) -> dict:
    supabase_url = os.getenv("SUPABASE_URL")
    supabase_key = os.getenv("SUPABASE_KEY")
    webhook_url = os.getenv("WEBHOOK_URL", "").strip()

    result = {"supabase": "skipped", "webhook": "skipped"}

    if supabase_url and supabase_key:
        client = create_client(supabase_url, supabase_key)
        client.table("call_outcomes").insert(payload).execute()
        result["supabase"] = "saved"

    if webhook_url:
        try:
            httpx.post(webhook_url, json=payload, timeout=5.0)
            result["webhook"] = "sent"
        except Exception as e:
            result["webhook"] = f"error: {e}"

    return result
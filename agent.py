import asyncio
import inspect
import logging
import os
import time
from typing import Literal
from dotenv import load_dotenv
from pydantic import BaseModel, ValidationError
from livekit.agents import (
    Agent,
    AgentServer,
    AgentSession,
    JobContext,
    RunContext,
    cli,
    function_tool,
)
from livekit.agents.llm import ChatContext
from livekit.plugins import google, sarvam, silero
from prompt import build_system_prompt, get_active_account
from storage import estimate_cost_inr, save_call_outcome

load_dotenv()

logging.getLogger("hpack").setLevel(logging.WARNING)

BOT_VERSION = os.getenv("BOT_VERSION")
GEMINI_MODEL = os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite")
LLM_TIMEOUT_SEC = max(10.0, float(os.getenv("LLM_TIMEOUT_SEC", "10")))

HAS_SARVAM_REALTIME = hasattr(sarvam, "STTRealtime")
PRELOADED_VAD = None if HAS_SARVAM_REALTIME else silero.VAD.load()
server = AgentServer()


def _build_llm():
    """Initialize Gemini LLM with minimal thinking and a safe read timeout."""
    llm_kwargs = {"model": GEMINI_MODEL}
    llm_params = inspect.signature(google.LLM.__init__).parameters

    try:
        from google.genai import types as genai_types

        if "http_options" in llm_params:
            llm_kwargs["http_options"] = genai_types.HttpOptions(
                timeout=int(LLM_TIMEOUT_SEC * 1000)
            )
        if "thinking_config" in llm_params:
            try:
                llm_kwargs["thinking_config"] = genai_types.ThinkingConfig(
                    thinking_level="minimal"
                )
            except Exception:
                pass
    except Exception:
        pass

    return google.LLM(**llm_kwargs)


def _build_stt_and_vad():
    """Use Sarvam STTRealtime with server VAD (vad=None) to avoid double-VAD lag.
    hi-IN + codemix transcribes both Indian English and short Hindi/Hinglish phrases accurately."""
    if HAS_SARVAM_REALTIME:
        stt_params = inspect.signature(sarvam.STTRealtime.__init__).parameters
        kwargs = {
            "model": "saaras:v4",
            "language": "hi-IN",
            "mode": "codemix",
        }
        if "stream_type" in stt_params:
            kwargs["stream_type"] = "fast"
        if "vad_min_silence_ms" in stt_params:
            kwargs["vad_min_silence_ms"] = 500
        return sarvam.STTRealtime(**kwargs), None

    return (
        sarvam.STT(model="saaras:v4", language="hi-IN", mode="codemix"),
        PRELOADED_VAD,
    )


def _build_tts():
    tts = sarvam.TTS(
        model="bulbul:v3",
        target_language_code="en-IN",
        speaker="shubh",
        pace=1.1,
        temperature=0.7,
    )
    if hasattr(tts, "prewarm"):
        try:
            tts.prewarm()
        except Exception:
            pass
    return tts


def _build_session_conn_kwargs() -> dict:
    """Apply bounded LLM timeout/retry options to AgentSession if supported by the SDK."""
    session_params = inspect.signature(AgentSession.__init__).parameters
    if "conn_options" not in session_params:
        return {}
    try:
        from livekit.agents import APIConnectOptions

        try:
            from livekit.agents.voice import SessionConnectOptions
        except ImportError:
            from livekit.agents.voice.agent_session import SessionConnectOptions

        return {
            "conn_options": SessionConnectOptions(
                llm_conn_options=APIConnectOptions(
                    max_retry=2,
                    retry_interval=0.1,
                    timeout=LLM_TIMEOUT_SEC,
                )
            )
        }
    except Exception:
        return {}


class OutcomePayload(BaseModel):
    outcome_type: Literal[
        "Promise-to-Pay",
        "Already-Paid",
        "Callback-Request",
        "Transfer-to-Human",
        "Could-Not-Understand",
        "Enquiry-Assistance",
    ]
    summary: str
    payment_date: str = ""
    payment_amount: str = ""
    payment_mode: str = ""
    callback_time: str = ""
    transfer_reason: str = ""


class CollectionsAgent(Agent):
    def __init__(self, instructions: str, state: dict, room, account: dict):
        super().__init__(instructions=instructions)
        self.state = state
        self.room = room
        self.account = account

    async def _end_call_cleanly(self, context: RunContext, closing_text: str):
        """Play an uninterruptible goodbye without a 2nd LLM round-trip, drain audio, close session, and disconnect."""
        if self.state.get("hangup_scheduled"):
            return
        self.state["hangup_scheduled"] = True

        # Finish any text the LLM already emitted before this tool call
        try:
            await asyncio.wait_for(context.wait_for_playout(), timeout=5.0)
        except Exception:
            pass

        already_spoke = self.state.get("assistant_spoke_this_turn", False)
        session = context.session

        async def _shutdown_flow():
            try:
                if closing_text and not already_spoke:
                    speech = session.say(closing_text, allow_interruptions=False)
                    await asyncio.wait_for(speech.wait_for_playout(), timeout=10.0)
                # Let final WebRTC audio packets reach the caller's speaker
                await asyncio.sleep(0.8)
            except Exception:
                pass
            finally:
                try:
                    if hasattr(session, "aclose"):
                        await asyncio.wait_for(session.aclose(), timeout=3.0)
                    elif hasattr(session, "shutdown"):
                        session.shutdown(drain=True)
                        await asyncio.sleep(1.0)
                except Exception:
                    pass
                try:
                    await self.room.disconnect()
                except Exception:
                    pass

        asyncio.create_task(_shutdown_flow())

    @function_tool()
    async def verify_identity(self, context: RunContext, year_of_birth: str):
        """Verify the customer's 4-digit year of birth before revealing account balance."""
        cleaned = "".join(ch for ch in year_of_birth if ch.isdigit())
        if cleaned == str(self.account["year_of_birth"]):
            self.state["identity_verified"] = True
            return (
                f"Identity verified. Total outstanding is Rs {self.account['total_outstanding_inr']:,} "
                f"and minimum due is Rs {self.account['minimum_due_inr']:,}. Share this naturally."
            )

        self.state["verify_attempts"] += 1
        if self.state["verify_attempts"] >= 2:
            self.state["logged"] = True
            self.state["outcome_type"] = "Callback-Request"
            self.state["outcome_details"] = {
                "outcome_type": "Callback-Request",
                "summary": "Failed year of birth verification twice; scheduled human callback.",
            }
            await self._end_call_cleanly(
                context,
                "I could not verify your details right now, so a specialist will call you back shortly. Have a good day.",
            )
            return None

        return "Incorrect year of birth. Do NOT reveal any balance. Politely ask them to confirm their year of birth again."

    @function_tool()
    async def transfer_to_human(self, context: RunContext, reason: str):
        """Immediately stop the collections pitch, speak a calm handoff goodbye, and end the call."""
        self.state["logged"] = True
        self.state["outcome_type"] = "Transfer-to-Human"
        self.state["transferred"] = True
        self.state["outcome_details"] = {
            "transfer_reason": reason,
            "summary": f"Transferred: {reason}",
        }
        await self._end_call_cleanly(
            context,
            "I understand. I am ending this call now and arranging for a senior specialist to reach out to you. Take care.",
        )
        return None

    @function_tool()
    async def log_call_outcome(
        self,
        context: RunContext,
        outcome_type: str,
        summary: str,
        payment_date: str = "",
        payment_amount: str = "",
        payment_mode: str = "",
        callback_time: str = "",
        transfer_reason: str = "",
        end_call_now: bool = False,
        closing_message: str = "",
    ):
        """Validate and log the final structured outcome of the collections call.
        When end_call_now=True, pass a brief 1-sentence closing_message (under 15 words) and do NOT speak goodbye beforehand."""
        try:
            validated = OutcomePayload(
                outcome_type=outcome_type,
                summary=summary,
                payment_date=payment_date,
                payment_amount=payment_amount,
                payment_mode=payment_mode,
                callback_time=callback_time,
                transfer_reason=transfer_reason,
            )
        except ValidationError as e:
            return f"Invalid outcome schema: {e}."

        if validated.outcome_type == "Promise-to-Pay" and (not payment_date or not payment_amount):
            return "Missing payment_date or payment_amount. Ask the customer for both before logging."
        if validated.outcome_type == "Promise-to-Pay" and any(
            v in payment_date.lower() for v in ["next week", "soon", "later", "sometime"]
        ):
            return "Date is too vague. Ask for a specific day or date before logging."
        if validated.outcome_type == "Already-Paid" and (not payment_date or not payment_mode):
            return "Missing payment_date or payment_mode. Ask when and via which mode they paid."

        self.state["logged"] = True
        self.state["outcome_type"] = validated.outcome_type
        self.state["transferred"] = validated.outcome_type in (
            "Transfer-to-Human",
            "Could-Not-Understand",
        )
        self.state["outcome_details"] = validated.model_dump()

        if end_call_now:
            first_name = self.account["customer_name"].split()[0]
            default_closing = (
                f"I can only discuss account details directly with {first_name}, so I will reach out to them later. Have a good day."
                if "third-party" in summary.lower()
                else "Thank you for your time. Have a good day."
            )
            await self._end_call_cleanly(
                context, (closing_message or default_closing).strip()
            )
            return None

        return (
            f"Outcome '{validated.outcome_type}' saved. Do NOT repeat details you already confirmed. "
            f"If the customer has no more questions, ask naturally for a 1 to 5 experience rating."
        )

    @function_tool()
    async def save_csat_and_end_call(self, context: RunContext, rating: int):
        """Save the customer's 1-5 experience rating, speak a brief goodbye, and disconnect cleanly."""
        self.state["csat_rating"] = max(1, min(5, rating))
        await self._end_call_cleanly(
            context,
            "Thank you for your feedback and your time today. Have a great day!",
        )
        return None


@server.rtc_session()
async def entrypoint(ctx: JobContext):
    conn_kwargs = _build_session_conn_kwargs()
    stt, vad = _build_stt_and_vad()
    tts = _build_tts()
    llm = _build_llm()
    print(
        f">>> CALL CONNECTED ({BOT_VERSION} | LLM={GEMINI_MODEL} | "
        f"STT={'STTRealtime' if HAS_SARVAM_REALTIME else 'STT'} | "
        f"VAD={'Sarvam-Server' if vad is None else 'Silero'} | "
        f"timeout={LLM_TIMEOUT_SEC}s) — STARTING AGENT <<<"
    )
    start_time = time.time()
    bank_cfg, live_prompt = build_system_prompt()
    active_account = get_active_account(bank_cfg)
    customer_name = active_account["customer_name"]

    call_state = {
        "logged": False,
        "hangup_scheduled": False,
        "assistant_spoke_this_turn": False,
        "outcome_type": "Incomplete-Drop",
        "outcome_details": {},
        "identity_verified": False,
        "verify_attempts": 0,
        "transferred": False,
        "csat_rating": None,
        "transcript": [],
        "bot_chars": 0,
        "turn_count": 0,
    }

    session = AgentSession(
        vad=vad,
        stt=stt,
        llm=llm,
        tts=tts,
        turn_detection=None,
        min_endpointing_delay=0.35,
        preemptive_generation=True,
        user_away_timeout=10.0,
        **conn_kwargs,
    )

    @session.on("conversation_item_added")
    def on_item(ev):
        item = ev.item
        text = getattr(item, "text_content", "") or ""
        role = getattr(item, "role", "unknown")
        if text:
            call_state["transcript"].append({"role": role, "text": text})
            if role == "user":
                call_state["assistant_spoke_this_turn"] = False
            elif role == "assistant":
                call_state["assistant_spoke_this_turn"] = True
                call_state["turn_count"] += 1
                call_state["bot_chars"] += len(text)
                metrics = getattr(item, "metrics", None)
                if metrics:
                    print(f"[Latency Turn {call_state['turn_count']}] {metrics}")

    silence_task_ref: dict[str, asyncio.Task | None] = {"task": None}

    @session.on("user_state_changed")
    def on_user_state(ev):
        if ev.new_state != "away":
            existing = silence_task_ref["task"]
            if existing and not existing.done():
                existing.cancel()
            silence_task_ref["task"] = None
            return

        if call_state["hangup_scheduled"]:
            return

        async def _silence_flow():
            try:
                check_speech = session.say(
                    "Hello, are you there? Can you hear me clearly?",
                    allow_interruptions=True,
                )
                await asyncio.wait_for(check_speech.wait_for_playout(), timeout=6.0)
                await asyncio.sleep(6.0)

                if call_state["hangup_scheduled"]:
                    return

                call_state["hangup_scheduled"] = True
                call_state["outcome_type"] = "Callback-Request"
                call_state["outcome_details"] = {
                    "summary": "No response from customer after 10s + 6s silence checks"
                }
                bye_speech = session.say(
                    "I still cannot hear you clearly, so I will disconnect for now and we can try again later. Goodbye!",
                    allow_interruptions=False,
                )
                await asyncio.wait_for(bye_speech.wait_for_playout(), timeout=8.0)
                await asyncio.sleep(0.8)
                if hasattr(session, "aclose"):
                    await asyncio.wait_for(session.aclose(), timeout=3.0)
                elif hasattr(session, "shutdown"):
                    session.shutdown(drain=True)
                    await asyncio.sleep(1.0)
                await ctx.room.disconnect()
            except asyncio.CancelledError:
                return
            except Exception:
                pass

        silence_task_ref["task"] = asyncio.create_task(_silence_flow())

    saved = {"done": False}

    async def _persist_outcome():
        if saved["done"]:
            return
        saved["done"] = True

        duration = round(time.time() - start_time, 2)
        payload = {
            "bot_version": BOT_VERSION,
            "customer_name": customer_name,
            "outcome_type": call_state["outcome_type"],
            "outcome_details": call_state["outcome_details"],
            "otp_verified": call_state["identity_verified"],
            "transferred_to_human": call_state["transferred"],
            "csat_rating": call_state["csat_rating"],
            "duration_sec": duration,
            "turn_count": call_state["turn_count"],
            "bot_chars": call_state["bot_chars"],
            "estimated_cost_inr": estimate_cost_inr(
                duration, call_state["bot_chars"], call_state["turn_count"]
            ),
            "transcript": call_state["transcript"],
        }
        try:
            res = await asyncio.wait_for(
                asyncio.to_thread(save_call_outcome, payload), timeout=8.0
            )
            print(
                f"[Saved {BOT_VERSION}] {res} | Outcome: {payload['outcome_type']} | "
                f"CSAT: {payload['csat_rating']} | Cost: ₹{payload['estimated_cost_inr']}"
            )
        except Exception as e:
            print(f"[Save Error {BOT_VERSION}] {e}")

    if hasattr(ctx, "add_shutdown_callback"):
        ctx.add_shutdown_callback(_persist_outcome)

    @ctx.room.on("disconnected")
    def on_disconnect():
        if not saved["done"]:
            asyncio.create_task(_persist_outcome())

    async def _warmup_llm():
        """Pre-open Gemini TLS/HTTP connection pool while the fixed greeting plays."""
        try:
            chat_ctx = ChatContext()
            chat_ctx.add_message(role="user", content="ok")
            stream = llm.chat(chat_ctx=chat_ctx)

            async def _read_one():
                async with stream:
                    async for _ in stream:
                        break

            await asyncio.wait_for(_read_one(), timeout=4.0)
        except Exception:
            pass

    agent = CollectionsAgent(
        instructions=live_prompt,
        state=call_state,
        room=ctx.room,
        account=active_account,
    )

    await session.start(agent=agent, room=ctx.room)
    asyncio.create_task(_warmup_llm())
    await session.say(
        f"Hello, am I speaking with {customer_name}?",
        allow_interruptions=True,
    )


if __name__ == "__main__":
    cli.run_app(server)
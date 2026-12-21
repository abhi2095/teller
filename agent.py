import asyncio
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
from livekit.plugins import google, sarvam, silero
from prompt import build_system_prompt
from storage import estimate_cost_inr, save_call_outcome

load_dotenv()

BOT_VERSION = os.getenv("BOT_VERSION", "v3")
MOCK_ACCOUNT = {"otp": "4821", "total_due_inr": 14250, "min_due_inr": 2850}
server = AgentServer()


class OutcomePayload(BaseModel):
    outcome_type: Literal[
        "Promise-to-Pay",
        "Already-Paid",
        "Callback-Request",
        "Transfer-to-Human",
        "Could-Not-Understand",
    ]
    summary: str
    payment_date: str = ""
    payment_amount: str = ""
    payment_mode: str = ""
    callback_time: str = ""
    transfer_reason: str = ""


class CollectionsAgent(Agent):
    def __init__(self, instructions: str, state: dict, room):
        super().__init__(instructions=instructions)
        self.state = state
        self.room = room

    @function_tool()
    async def verify_otp(self, context: RunContext, otp_code: str):
        """Verify the customer's 4-digit OTP before revealing account balance."""
        cleaned = "".join(ch for ch in otp_code if ch.isdigit())
        if cleaned == MOCK_ACCOUNT["otp"]:
            self.state["otp_verified"] = True
            return (
                f"OTP verified. Outstanding balance is Rs {MOCK_ACCOUNT['total_due_inr']} "
                f"and minimum amount due is Rs {MOCK_ACCOUNT['min_due_inr']}."
            )
        return "Invalid OTP. Do NOT reveal any balance. Politely ask the customer to re-check the 4-digit OTP."

    @function_tool()
    async def transfer_to_human(self, context: RunContext, reason: str):
        """Immediately stop the collections pitch and transfer to a human specialist."""
        self.state["logged"] = True
        self.state["outcome_type"] = "Transfer-to-Human"
        self.state["transferred"] = True
        self.state["outcome_details"] = {"transfer_reason": reason, "summary": f"Transferred: {reason}"}

        async def _hangup():
            await asyncio.sleep(4)
            await self.room.disconnect()

        asyncio.create_task(_hangup())
        return "Transfer initiated. Briefly inform the customer a specialist will take over; call will end automatically."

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
    ):
        """Validate and log the final structured outcome of the collections call."""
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
            return "Missing payment_date or payment_amount. Ask the customer before logging Promise-to-Pay."
        if validated.outcome_type == "Promise-to-Pay" and any(
            v in payment_date.lower() for v in ["next week", "soon", "later", "sometime"]
        ):
            return "Date is too vague. Ask the customer for a specific day or date before logging Promise-to-Pay."
        if validated.outcome_type == "Already-Paid" and (not payment_date or not payment_mode):
            return "Missing payment_date or payment_mode. Ask when and via which mode they paid."

        self.state["logged"] = True
        self.state["outcome_type"] = validated.outcome_type
        self.state["transferred"] = validated.outcome_type in ("Transfer-to-Human", "Could-Not-Understand")
        self.state["outcome_details"] = validated.model_dump()

        if end_call_now:
            async def _hangup():
                await asyncio.sleep(4)
                await self.room.disconnect()

            asyncio.create_task(_hangup())
            return f"Outcome '{validated.outcome_type}' recorded. Say a brief goodbye; call will end automatically."

        return f"Outcome '{validated.outcome_type}' recorded cleanly. Proceed to CSAT closing if applicable."

    @function_tool()
    async def save_csat_and_end_call(self, context: RunContext, rating: int):
        """Save the customer's 1-5 experience rating and automatically disconnect the call."""
        self.state["csat_rating"] = max(1, min(5, rating))

        async def _hangup():
            await asyncio.sleep(4)
            await self.room.disconnect()

        asyncio.create_task(_hangup())
        return "Rating saved. Say a brief goodbye now; the call will end automatically."


@server.rtc_session()
async def entrypoint(ctx: JobContext):
    print(f">>> CALL CONNECTED ({BOT_VERSION}) — STARTING AGENT <<<")
    start_time = time.time()
    bank_cfg, live_prompt = build_system_prompt()

    call_state = {
        "logged": False,
        "outcome_type": "Incomplete-Drop",
        "outcome_details": {},
        "otp_verified": False,
        "transferred": False,
        "csat_rating": None,
        "transcript": [],
        "bot_chars": 0,
        "turn_count": 0,
    }

    session = AgentSession(
        vad=silero.VAD.load(),
        stt=sarvam.STT(model="saaras:v4", language="unknown", mode="codemix"),
        llm=google.LLM(model="gemini-3.5-flash-lite"),
        tts=sarvam.TTS(
            model="bulbul:v3",
            target_language_code="en-IN",
            speaker="shubh",
            pace=1.05,
            temperature=0.7,
        ),
        user_away_timeout=10.0,
    )

    @session.on("conversation_item_added")
    def on_item(ev):
        item = ev.item
        text = getattr(item, "text_content", "") or ""
        role = getattr(item, "role", "unknown")
        if text:
            call_state["transcript"].append({"role": role, "text": text})
            if role == "assistant":
                call_state["turn_count"] += 1
                call_state["bot_chars"] += len(text)

    silence_count = {"n": 0}

    @session.on("user_state_changed")
    def on_user_state(ev):
        if ev.new_state == "away":
            silence_count["n"] += 1
            if silence_count["n"] == 1:
                asyncio.create_task(
                    session.generate_reply(
                        instructions="The customer has been silent for 10 seconds. Ask warmly in 1 short sentence: 'Hello, are you there? Can you hear me clearly?'"
                    )
                )
            else:
                call_state["outcome_type"] = "Callback-Request"
                call_state["outcome_details"] = {"summary": "No response from customer after silence check-in"}
                asyncio.create_task(ctx.room.disconnect())

    agent = CollectionsAgent(instructions=live_prompt, state=call_state, room=ctx.room)

    await session.start(agent=agent, room=ctx.room)
    await session.generate_reply(
        instructions=f"Open the call naturally in 1 short sentence by confirming identity only: 'Hello, am I speaking with {bank_cfg['default_customer_name']}?'"
    )

    @ctx.room.on("disconnected")
    def on_disconnect():
        duration = round(time.time() - start_time, 2)
        payload = {
            "bot_version": BOT_VERSION,
            "customer_name": bank_cfg["default_customer_name"],
            "outcome_type": call_state["outcome_type"],
            "outcome_details": call_state["outcome_details"],
            "otp_verified": call_state["otp_verified"],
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
        res = save_call_outcome(payload)
        print(f"[Saved {BOT_VERSION}] {res} | Outcome: {payload['outcome_type']} | CSAT: {payload['csat_rating']} | Cost: ₹{payload['estimated_cost_inr']}")


if __name__ == "__main__":
    cli.run_app(server)
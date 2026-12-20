import os
import time
from dotenv import load_dotenv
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
from prompt import SYSTEM_PROMPT
from storage import estimate_cost_inr, save_call_outcome

load_dotenv()

BOT_VERSION = os.getenv("BOT_VERSION", "v1")
server = AgentServer()


class CollectionsAgent(Agent):
    def __init__(self, instructions: str, state: dict):
        super().__init__(instructions=instructions)
        self.state = state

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
    ):
        """Log the final structured outcome of the collections call.
        outcome_type must be one of: Promise-to-Pay, Already-Paid, Callback-Request, Transfer-to-Human.
        """
        self.state["logged"] = True
        self.state["outcome_type"] = outcome_type
        self.state["transferred"] = outcome_type == "Transfer-to-Human"
        self.state["outcome_details"] = {
            "summary": summary,
            "payment_date": payment_date,
            "payment_amount": payment_amount,
            "payment_mode": payment_mode,
            "callback_time": callback_time,
            "transfer_reason": transfer_reason,
        }
        return f"Outcome '{outcome_type}' recorded. Politely close the call."


@server.rtc_session()
async def entrypoint(ctx: JobContext):
    print(">>> CALL CONNECTED — STARTING AGENT <<<")
    start_time = time.time()
    call_state = {
        "logged": False,
        "outcome_type": "Incomplete-Drop",
        "outcome_details": {},
        "otp_verified": False,
        "transferred": False,
        "transcript": [],
        "bot_chars": 0,
        "turn_count": 0,
    }

    session = AgentSession(
        vad=silero.VAD.load(),
        stt=sarvam.STT(model="saaras:v4", language="unknown", mode="codemix"),
        llm=google.LLM(model="gemini-3.5-flash-lite"),
        tts=sarvam.TTS(model="bulbul:v3", target_language_code="en-IN", speaker="shubh"),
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

    agent = CollectionsAgent(instructions=SYSTEM_PROMPT, state=call_state)

    await session.start(agent=agent, room=ctx.room)
    await session.generate_reply(
        instructions="Greet the customer politely as a Mumbai Bank collections agent calling about their overdue credit card minimum payment."
    )

    @ctx.room.on("disconnected")
    def on_disconnect():
        duration = round(time.time() - start_time, 2)
        payload = {
            "bot_version": BOT_VERSION,
            "customer_name": "Live Playground Caller",
            "outcome_type": call_state["outcome_type"],
            "outcome_details": call_state["outcome_details"],
            "otp_verified": call_state["otp_verified"],
            "transferred_to_human": call_state["transferred"],
            "duration_sec": duration,
            "turn_count": call_state["turn_count"],
            "bot_chars": call_state["bot_chars"],
            "estimated_cost_inr": estimate_cost_inr(
                duration, call_state["bot_chars"], call_state["turn_count"]
            ),
            "transcript": call_state["transcript"],
        }
        res = save_call_outcome(payload)
        print(f"[Saved] {res} | Outcome: {payload['outcome_type']} | Cost: ₹{payload['estimated_cost_inr']}")


if __name__ == "__main__":
    cli.run_app(server)
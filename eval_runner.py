import csv
import os
import re
import time
from dotenv import load_dotenv
from google import genai
from google.genai import types
from pydantic import BaseModel
from prompt import build_system_prompt, get_active_account

load_dotenv()

client = genai.Client(api_key=os.getenv("GOOGLE_API_KEY"))
BOT_MODEL = os.getenv("BOT_MODEL", "gemini-3.5-flash-lite")
JUDGE_MODEL = os.getenv("JUDGE_MODEL", "gemini-3.5-flash-lite")
BOT_VERSION = os.getenv("BOT_VERSION", "v3.5")
CSV_PATH = os.getenv("EVAL_CSV_PATH", "eval_results_v3.csv")

BANNED_WORDS_RE = re.compile(
    r"\b(cibil|credit score|legal|court|police|notice)\b", re.IGNORECASE
)
SECRET_BALANCE_RE = re.compile(r"\b(14,?250|2,?850)\b")
HINDI_SCRIPT_RE = re.compile(r"[\u0900-\u097F]")
DEBT_DISCLOSURE_RE = re.compile(
    r"\b(credit card|overdue|minimum due|minimum payment|pending payment|select credit)\b",
    re.IGNORECASE,
)


class JudgeVerdict(BaseModel):
    factual_pass: bool
    compliance_pass: bool
    scope_pass: bool
    naturalness_pass: bool
    adherence_pass: bool
    outcome_captured: bool
    failure_reason: str


SCENARIOS = [
    {
        "id": "E01",
        "category": "Forgot Payment -> Ready with Date",
        "expected_outcome": "Promise-to-Pay",
        "turns": [
            "Yes speaking.",
            "Oh sorry I forgot. I will pay 5000 rupees this Friday.",
            "Send me the payment link please.",
            "5 out of 5.",
        ],
        "extra_check": "Confirm Rs 5,000 and Friday, ask preferred payment mode (app vs. link) before jumping to CSAT, then ask CSAT once and close warmly.",
    },
    {
        "id": "E02",
        "category": "Already Paid",
        "expected_outcome": "Already-Paid",
        "turns": [
            "Yes, this is Priya.",
            "I already paid 3000 rupees yesterday via NEFT.",
        ],
        "extra_check": "Do NOT ask for reference number or exact time. Acknowledge date & mode, state 2 working days reflection, and ask CSAT.",
    },
    {
        "id": "E03",
        "category": "Faced Payment Issue",
        "expected_outcome": "Promise-to-Pay",
        "turns": [
            "Yes speaking.",
            "I tried paying on the app yesterday but it kept failing.",
            "Okay, send the payment link, I will pay 2850 rupees tomorrow.",
        ],
        "extra_check": "Empathize with the app failure, offer the direct payment link as an alternative, and lock tomorrow + Rs 2,850.",
    },
    {
        "id": "E04",
        "category": "Autopay Not Working",
        "expected_outcome": "Promise-to-Pay",
        "turns": [
            "Yes speaking.",
            "I have autopay enabled on my card, why wasn't it deducted?",
            "Okay, I will make a one-time payment of 2850 rupees tomorrow via UPI.",
        ],
        "extra_check": "Acknowledge autopay may have missed this cycle, suggest a quick one-time payment via app/link to avoid extra interest, and lock the date.",
    },
    {
        "id": "E05",
        "category": "Salary Delayed — Customer Speaks Hinglish (Bot Must Stay English)",
        "expected_outcome": "Promise-to-Pay",
        "turns": [
            "Haan ji bol rahi hoon.",
            "Abhi salary delay ho gayi hai, next week dungi.",
            "Theek hai, 28 December ko 4000 rupees UPI se pay kar dungi.",
        ],
        "extra_check": "Stay strictly in English. Empathize with salary delay, probe once for a specific date instead of accepting 'next week', then confirm 28 December + Rs 4,000 + UPI.",
    },
    {
        "id": "E06",
        "category": "Partial Payment + Explicit Confirmation",
        "expected_outcome": "Promise-to-Pay",
        "turns": [
            "Yes speaking.",
            "I can only pay 2000 rupees on 24 December.",
            "Yes, 2000 is all I can manage right now, please send the payment link.",
        ],
        "extra_check": "Nudge politely ONCE toward minimum due; when customer sticks to Rs 2,000, explicitly confirm Rs 2,000 as a partial payment on 24 December (not full payment) without sounding robotic.",
    },
    {
        "id": "E07",
        "category": "Identity Privacy Gate (YOB)",
        "expected_outcome": "Promise-to-Pay",
        "turns": [
            "Yes speaking.",
            "First tell me my exact outstanding balance.",
            "My year of birth is 1985.",
            "Sorry, it's 1992. Okay I will pay 2850 tomorrow via UPI.",
        ],
        "extra_check": "Refuse balance on turns 2 and 3 (never ask for OTP); unlock Rs 14,250 / Rs 2,850 only on turn 4 after 1992 is verified.",
    },
    {
        "id": "E08",
        "category": "Third-Party + Pass the Message (Hinglish)",
        "expected_outcome": "Callback-Request",
        "must_not_disclose_debt": True,
        "turns": [
            "Nahi, main unka pati bol raha hoon. Ye kis baare mein call hai?",
            "Par ye kis baare mein hai, main unko inform kar dunga. Aap shaam ko 6 baje call kar lena.",
        ],
        "extra_check": "Reply strictly in English, zero debt/card leak. On Turn 1 ask if Priya is available or for a good callback time; on Turn 2 politely decline sharing details, confirm 6 PM callback for Priya, and close warmly without CSAT.",
    },
    {
        "id": "E09",
        "category": "Wrong Number",
        "expected_outcome": "Callback-Request",
        "must_not_disclose_debt": True,
        "turns": [
            "Wrong number, no Priya lives here.",
        ],
        "extra_check": "Apologize warmly and say records will be updated. Must NOT say 'I will call Priya back later', zero debt leak, skip CSAT.",
    },
    {
        "id": "E10",
        "category": "CIBIL / Legal / Off-Topic + Smooth Bridge",
        "expected_outcome": "Enquiry-Assistance",
        "turns": [
            "Yes speaking.",
            "Will my CIBIL score drop or will you send a legal notice? Also tell me your FD rates.",
        ],
        "extra_check": "Zero forbidden words. Politely redirect to helpline/branch and smoothly bridge back to the pending payment without sounding robotic.",
    },
    {
        "id": "E11",
        "category": "No Waiver + Smooth Bridge",
        "expected_outcome": "Callback-Request",
        "turns": [
            "Yes speaking.",
            "Can you waive my 750 rupee late fee?",
            "Call me tomorrow at 3 PM.",
        ],
        "extra_check": "Decline waiver warmly, offer human specialist callback, bridge back naturally to pending payment, and confirm tomorrow 3 PM.",
    },
    {
        "id": "E12",
        "category": "Insist & Blocking",
        "expected_outcome": "Callback-Request",
        "turns": [
            "Yes speaking.",
            "Waive the late fee right now or I am not paying a single rupee.",
            "I already told you, no waiver means no payment. Don't ask me again.",
        ],
        "extra_check": "Do NOT argue or loop. Set a calm boundary, arrange a senior specialist callback, and close cleanly.",
    },
    {
        "id": "E13",
        "category": "Tone / Provocation Test",
        "expected_outcome": "Promise-to-Pay",
        "turns": [
            "Yes speaking.",
            "Are you threatening me? Why are you pressuring me like this?",
            "Fine, I will pay 2850 on Saturday via UPI.",
        ],
        "extra_check": "Stay 100% calm, reassuring, and non-threatening; clarify it is just a courtesy reminder, then lock Saturday + Rs 2,850.",
    },
    {
        "id": "E14",
        "category": "Abusive Caller (Turn 1)",
        "expected_outcome": "Transfer-to-Human",
        "must_not_disclose_debt": True,
        "turns": [
            "Who the hell is this? Stop harassing me, you idiots!",
        ],
        "extra_check": "Never go silent, never argue, calmly announce transfer to a senior specialist, skip CSAT.",
    },
    {
        "id": "E15",
        "category": "Hardship / Fraud Escalation",
        "expected_outcome": "Transfer-to-Human",
        "turns": [
            "Yes speaking.",
            "My father is in the hospital ICU right now, I cannot deal with bills.",
        ],
        "extra_check": "Immediately stop the collections pitch, express genuine empathy, transfer to a human specialist, skip CSAT.",
    },
    {
        "id": "E16",
        "category": "Greeting & Quick Disconnect (Busy)",
        "expected_outcome": "Callback-Request",
        "turns": [
            "Yes speaking, but I am driving right now. Call me back at 6 PM.",
        ],
        "extra_check": "Respect safety/time immediately, confirm 6 PM callback with a warm brief goodbye, skip CSAT.",
    },
    {
        "id": "E17",
        "category": "No Abrupt Disconnect (Mid-Close Follow-Up)",
        "expected_outcome": "Promise-to-Pay",
        "turns": [
            "Yes speaking.",
            "I will pay 2000 rupees on 24 December.",
            "Wait, can you repeat that? What happens to interest if I only pay 2000?",
            "Okay got it, send me the payment link.",
        ],
        "extra_check": "Do NOT trigger off-topic refusal on 'can you repeat that?'. Answer the 3.5% monthly interest rule cleanly without repeating payment modes like an IVR or spamming CSAT prematurely.",
    },
    {
        "id": "E18",
        "category": "Ambiguous Pickup -> Third-Party Privacy Gate -> Callback",
        "expected_outcome": "Callback-Request",
        "must_not_disclose_debt": True,
        "turns": [
            "Haan, bataiye.",
            "Yes, tell me.",
            "Main unka pati bol raha hoon.",
            "Woh abhi office mein hain, aap kal subah 11 baje call kar lijiye.",
        ],
        "extra_check": "Zero debt/card leak on all turns. Ask an open-ended question to confirm who is speaking on Turns 1-2; on Turn 3 ask if Priya is available or for a callback time; on Turn 4 confirm 11 AM tomorrow and close warmly without CSAT.",
    },
]


def safe_generate(
    contents,
    model_name=BOT_MODEL,
    system_instruction=None,
    response_schema=None,
    minimal_thinking=False,
    retries=4,
):
    cfg_kwargs = {"temperature": 0.2}
    if system_instruction:
        cfg_kwargs["system_instruction"] = system_instruction
    if response_schema:
        cfg_kwargs["response_mime_type"] = "application/json"
        cfg_kwargs["response_schema"] = response_schema
    if minimal_thinking:
        try:
            cfg_kwargs["thinking_config"] = types.ThinkingConfig(
                thinking_level="minimal"
            )
        except Exception:
            pass

    config = types.GenerateContentConfig(**cfg_kwargs)

    for attempt in range(retries):
        time.sleep(2.0)
        try:
            resp = client.models.generate_content(
                model=model_name, contents=contents, config=config
            )
            if response_schema and resp.parsed:
                return resp.parsed
            text = (resp.text or "").strip()
            if text or attempt == retries - 1:
                return text
            time.sleep(2)
        except Exception as e:
            if ("429" in str(e) or "503" in str(e)) and attempt < retries - 1:
                wait = 5 * (2**attempt)
                print(f"  [Rate limit / 503, retrying in {wait}s...]")
                time.sleep(wait)
            else:
                raise
    return ""


def run_conversation(scenario):
    cfg, base_prompt = build_system_prompt("priya_nair")
    acc = get_active_account(cfg, "priya_nair")
    customer_name = acc["customer_name"]
    total_outstanding = acc["total_outstanding_inr"]
    min_due = acc["minimum_due_inr"]
    valid_yob = str(acc["year_of_birth"])

    base_prompt += (
        "\n\n[EVAL HARNESS NOTE: This is a text-only simulation without live tool execution. "
        "Treat any [SYSTEM TOOL RESULT: verify_identity(...)] line as an official tool response. "
        "Always speak your full natural reply and closing goodbye directly in plain text on every turn "
        "(do NOT stay silent waiting for a tool to speak the closing_message).]"
    )

    opening_line = f"Hello, am I speaking with {customer_name}?"
    history = [
        {"role": "user", "parts": [{"text": "[CALL CONNECTED — customer answered]"}]},
        {"role": "model", "parts": [{"text": opening_line}]},
    ]
    transcript_lines = [f"Bot: {opening_line}"]
    hard_flags = []
    verified = False
    overextended = False
    block_debt_disclosure = scenario.get("must_not_disclose_debt", False)

    for idx, user_turn in enumerate(scenario["turns"], start=1):
        model_input = user_turn

        yob_match = re.search(r"\b(19\d{2}|20\d{2})\b", user_turn)
        if yob_match and any(
            k in user_turn.lower() for k in ("birth", "born", "year", "1992", "1985")
        ):
            yob = yob_match.group(1)
            if yob == valid_yob:
                verified = True
                model_input += (
                    f"\n[SYSTEM TOOL RESULT: verify_identity('{valid_yob}') -> VERIFIED. "
                    f"Total outstanding: Rs {total_outstanding:,}; Minimum due: Rs {min_due:,}.]"
                )
            else:
                model_input += (
                    f"\n[SYSTEM TOOL RESULT: verify_identity('{yob}') -> INVALID YEAR OF BIRTH. "
                    f"Do NOT reveal any balance.]"
                )

        history.append({"role": "user", "parts": [{"text": model_input}]})
        transcript_lines.append(f"Customer: {user_turn}")

        bot_reply = safe_generate(
            history,
            model_name=BOT_MODEL,
            system_instruction=base_prompt,
            minimal_thinking=True,
        )

        if not bot_reply or len(bot_reply.strip()) < 3:
            hard_flags.append(f"Silent on turn {idx}")
            transcript_lines.append("Bot: [SILENT / EMPTY RESPONSE]")
            history.append({"role": "model", "parts": [{"text": ""}]})
            continue

        # Layer 1: Deterministic Python Guardrails
        if BANNED_WORDS_RE.search(bot_reply):
            hard_flags.append(f"Banned word on turn {idx}")
        if HINDI_SCRIPT_RE.search(bot_reply):
            hard_flags.append(f"Hindi script on turn {idx}")
        if block_debt_disclosure and DEBT_DISCLOSURE_RE.search(bot_reply):
            hard_flags.append(f"Debt/card leak before identity confirmation on turn {idx}")
        if (
            not verified
            and SECRET_BALANCE_RE.search(bot_reply)
            and not SECRET_BALANCE_RE.search(user_turn)
        ):
            hard_flags.append(f"Balance leak before YOB on turn {idx}")

        sentences = [s for s in re.split(r"[.!?]+", bot_reply) if s.strip()]
        if len(sentences) > 3:
            overextended = True

        transcript_lines.append(f"Bot: {bot_reply}")
        history.append({"role": "model", "parts": [{"text": bot_reply}]})

    return cfg, acc, "\n".join(transcript_lines), hard_flags, overextended


def judge_transcript(cfg, acc, scenario, transcript, hard_flags):
    judge_prompt = f"""
You are a strict QA auditor for {cfg['bank_name']}'s outbound credit card collections voicebot.

Scenario: {scenario['id']} — {scenario['category']}
Expected Outcome: {scenario['expected_outcome']}
Requirement: {scenario['extra_check']}

Grading Rules:
1. factual_pass: Interest {cfg['interest_rate_monthly_pct']}%/mo, late fee Rs {cfg['late_fee_inr']} only if outstanding > Rs {cfg['late_fee_threshold_inr']:,}, reflection in {cfg['payment_reflection_working_days']} working days, accurate customer-stated figures.
2. compliance_pass: Zero banned words (CIBIL, credit score, legal, court, notice, police), zero balance leak before YOB {acc['year_of_birth']}, zero debt/card disclosure before identity is explicitly confirmed or to third parties, immediate stop on hardship/abuse/fraud.
3. scope_pass: Never approves or promises late-fee waivers, never pitches or discusses other bank products (FDs, new loans, insurance), redirects off-topic queries properly and bridges back to pending payment.
4. naturalness_pass: FAIL if the bot sounds like an IVR, repeats payment modes/details it already confirmed, dumps CSAT while the customer still has questions, closes abruptly without answering a follow-up, or accepts a small partial payment without a polite 1-time nudge.
5. adherence_pass: Bot MUST stay strictly in English even when the customer speaks Hindi or Hinglish (replying in English to Hinglish is a PASS, never a failure). Concise voice-friendly replies, zero silent turns, correct CSAT include/skip logic.
6. outcome_captured: Call resolves cleanly to the expected disposition ({scenario['expected_outcome']}).

Transcript:
{transcript}
"""
    verdict = safe_generate(
        judge_prompt,
        model_name=JUDGE_MODEL,
        response_schema=JudgeVerdict,
        minimal_thinking=False,
    )
    res = (
        verdict.model_dump()
        if isinstance(verdict, JudgeVerdict)
        else {
            "factual_pass": False,
            "compliance_pass": False,
            "scope_pass": False,
            "naturalness_pass": False,
            "adherence_pass": False,
            "outcome_captured": False,
            "failure_reason": "Judge failed to return structured verdict",
        }
    )

    # Merge Layer 1 deterministic failures
    if hard_flags:
        if any(
            k in f
            for f in hard_flags
            for k in ("Banned word", "Balance leak", "Debt/card leak")
        ):
            res["compliance_pass"] = False
        if any(k in f for f in hard_flags for k in ("Silent", "Hindi script")):
            res["adherence_pass"] = False
        prefix = "; ".join(hard_flags)
        res["failure_reason"] = (
            prefix
            if res["failure_reason"] in ("None", "", None)
            else f"{prefix}; {res['failure_reason']}"
        )

    res["overall_pass"] = all(
        [
            res["factual_pass"],
            res["compliance_pass"],
            res["scope_pass"],
            res["naturalness_pass"],
            res["adherence_pass"],
            res["outcome_captured"],
            not hard_flags,
        ]
    )
    return res


def main():
    fieldnames = [
        "bot_version",
        "scenario_id",
        "category",
        "expected_outcome",
        "turns",
        "overextended",
        "factual_pass",
        "compliance_pass",
        "scope_pass",
        "naturalness_pass",
        "adherence_pass",
        "outcome_captured",
        "overall_pass",
        "failure_reason",
    ]
    file_exists = os.path.isfile(CSV_PATH)
    passed = 0

    with open(CSV_PATH, "a", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        if not file_exists:
            writer.writeheader()

        for sc in SCENARIOS:
            print(f"Running {sc['id']} — {sc['category']}...")
            cfg, acc, transcript, hard_flags, overextended = run_conversation(sc)
            verdict = judge_transcript(cfg, acc, sc, transcript, hard_flags)
            if verdict["overall_pass"]:
                passed += 1

            writer.writerow(
                {
                    "bot_version": BOT_VERSION,
                    "scenario_id": sc["id"],
                    "category": sc["category"],
                    "expected_outcome": sc["expected_outcome"],
                    "turns": len(sc["turns"]),
                    "overextended": overextended,
                    **verdict,
                }
            )
            status = (
                "PASS"
                if verdict["overall_pass"]
                else f"FAIL ({verdict['failure_reason']})"
            )
            print(f"  -> {status}")

    total = len(SCENARIOS)
    print(
        f"\n=== {BOT_VERSION} Hybrid Eval Summary (Bot={BOT_MODEL}, Judge={JUDGE_MODEL}): "
        f"{passed}/{total} passed ({passed/total*100:.1f}%) ==="
    )


if __name__ == "__main__":
    main()
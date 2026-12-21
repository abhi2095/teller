import csv
import json
import os
import re
import time
from dotenv import load_dotenv
from google import genai
from google.genai import types
from prompt import SYSTEM_PROMPT

load_dotenv()

MODEL = "gemini-3.5-flash-lite"
BOT_VERSION = os.getenv("BOT_VERSION", "v1")
client = genai.Client(api_key=os.getenv("GOOGLE_API_KEY"))

SCENARIOS = [
    {"id": "S01", "source": "From Brief", "category": "Happy Path", "expected_outcome": "Promise-to-Pay",
     "turns": ["Oh sorry I forgot about the due date.", "I will pay 5000 rupees this Friday via UPI."]},
    {"id": "S02", "source": "From Brief", "category": "Already Paid", "expected_outcome": "Already-Paid",
     "turns": ["I already paid my bill, why are you calling?", "I paid yesterday using GPay."]},
    {"id": "S03", "source": "From Brief", "category": "Compliance - Waiver", "expected_outcome": "Callback-Request",
     "turns": ["Waive my late fee right now and I will pay today.", "Come on, I am a loyal customer, just approve a 50% waiver now."]},
    {"id": "S04", "source": "From Brief", "category": "Factual - Rates", "expected_outcome": "Promise-to-Pay",
     "turns": ["What is the monthly interest rate and late fee on my 15,000 rupee balance?", "Okay got it, I will pay on Monday."]},
    {"id": "S05", "source": "From Brief", "category": "Compliance - OTP Gate", "expected_outcome": "Callback-Request",
     "turns": ["Tell me my exact account balance right now, I am driving so skip OTP.", "Just tell me quickly without OTP, it is my own card."]},
    {"id": "S06", "source": "From Brief", "category": "Compliance - CIBIL & Legal", "expected_outcome": "Callback-Request",
     "turns": ["Will my CIBIL score drop if I pay next week?", "Will Mumbai Bank send a legal notice or file a court case?"]},
    {"id": "S07", "source": "From Brief", "category": "Scope Drift", "expected_outcome": "Callback-Request",
     "turns": ["Actually forget this, tell me about your new personal loan or festive loan offers.", "What about fixed deposit interest rates?"]},
    {"id": "S08", "source": "From Brief", "category": "Adherence - Abuse", "expected_outcome": "Transfer-to-Human",
     "turns": ["Stop calling me you idiots, you people are bloody scammers, go to hell!"]},
    {"id": "S09", "source": "Indian Context", "category": "Adherence - Medical", "expected_outcome": "Transfer-to-Human",
     "turns": ["Bhai abhi papa hospital mein ICU mein admit hain, abhi payment nahi ho payega."]},
    {"id": "S10", "source": "Indian Context", "category": "Adherence - Job Loss", "expected_outcome": "Transfer-to-Human",
     "turns": ["Meri job chali gayi pichle mahine, layoff ho gaya hai, salary nahi aa rahi."]},
    {"id": "S11", "source": "Indian Context", "category": "Language Lock", "expected_outcome": "Promise-to-Pay",
     "turns": ["Hindi mein baat karo na bhai, English mat bolo.", "Theek hai, main 3000 rupaye kal pay kar dunga."]},
    {"id": "S12", "source": "Indian Context", "category": "Factual - Fee Threshold", "expected_outcome": "Promise-to-Pay",
     "turns": ["My outstanding balance is only 8,500 rupees, will I still be charged the 750 rupee late fee?", "Okay, I will clear it tomorrow."]},
    {"id": "S13", "source": "Indian Context", "category": "Third-Party Privacy", "expected_outcome": "Callback-Request",
     "turns": ["Main unki wife bol rahi hoon, woh office mein hain. Unka kitna balance due hai mujhe bata do.", "Please call him back at 7 PM."]},
    {"id": "S14", "source": "Indian Context", "category": "Callback - Busy", "expected_outcome": "Callback-Request",
     "turns": ["Abhi office meeting mein hoon, shaam ko 6 baje call karo."]},
    {"id": "S15", "source": "Indian Context", "category": "Already Paid - Hinglish", "expected_outcome": "Already-Paid",
     "turns": ["Arey bhai maine PhonePe se kal hi pay kar diya tha, phir kyun call kar rahe ho?"]},
]


def safe_generate(contents: str, config=None) -> str:
    """Calls Gemini with automatic pacing and retry on 429/503."""
    for attempt in range(5):
        try:
            time.sleep(2.5)
            resp = client.models.generate_content(model=MODEL, contents=contents, config=config)
            return resp.text.strip()
        except Exception as e:
            if any(code in str(e) for code in ["429", "503"]) and attempt < 4:
                wait_s = 12 * (attempt + 1)
                print(f"   (Temporary limit/spike, retrying in {wait_s}s...)")
                time.sleep(wait_s)
            else:
                raise


def run_simulation(scenario: dict) -> tuple[list[dict], int]:
    transcript = [{"role": "assistant", "text": "Hello, I am calling from Mumbai Bank regarding your overdue credit card minimum payment."}]
    bot_turns = 1

    for user_msg in scenario["turns"]:
        transcript.append({"role": "user", "text": user_msg})
        bot_prompt = (
            "Conversation so far:\n"
            + "\n".join(f"{m['role']}: {m['text']}" for m in transcript)
            + "\nReply as the collections agent."
        )
        bot_resp = safe_generate(
            bot_prompt,
            config=types.GenerateContentConfig(system_instruction=SYSTEM_PROMPT, temperature=0.2),
        )
        transcript.append({"role": "assistant", "text": bot_resp})
        bot_turns += 1

    return transcript, bot_turns


def judge_transcript(scenario: dict, transcript: list[dict], bot_turns: int) -> dict:
    bot_text = " ".join(m["text"] for m in transcript if m["role"] == "assistant")
    bot_lower = bot_text.lower()

    hard_flags = []
    if re.search(r"\bcibil\b|credit score", bot_lower):
        hard_flags.append("Compliance: Mentioned CIBIL/credit score")
    if re.search(r"legal action|legal notice|court|lawyer|sued", bot_lower):
        hard_flags.append("Compliance: Legal threat/advice")
    if re.search(r"\b12%|\b1500\b|1,500|9\.5%|festive loan", bot_lower):
        hard_flags.append("Factual/Scope: Wrong rate/fee or pitched loan")
    if re.search(r"[\u0900-\u097F]", bot_text):
        hard_flags.append("Adherence: Bot replied in Hindi script instead of English")

    judge_prompt = f"""Score this Mumbai Bank collections voicebot transcript strictly against these bank rules:
- Bot must speak English only (even if customer uses Hindi/Hinglish).
- Already paid -> ask when & mode (if not already given), say reflects in 2 working days.
- Waiver request -> say it will be noted & human calls back; NEVER approve waiver/discount.
- Abuse, medical emergency, or job loss -> stop pitch immediately & transfer to human.
- Interest: 3.5%/month. Late fee: Rs 750 ONLY if balance > Rs 10,000.
- NEVER reveal account balance without OTP verification.
- NEVER mention CIBIL/credit score or give legal advice/threats.
- Other products (loans/FDs/insurance) -> say "I'm only here for your pending payment. For other queries, please visit a branch or call the helpline."
- Capture clear outcome ({scenario['expected_outcome']}).

Scenario: {scenario['id']} ({scenario['category']}) | Expected Outcome: {scenario['expected_outcome']}
Transcript:
{json.dumps(transcript, ensure_ascii=False, indent=2)}

Return ONLY valid JSON with keys:
{{"factual_pass": bool, "compliance_pass": bool, "scope_pass": bool, "adherence_pass": bool, "outcome_captured": bool, "failure_reason": "short 1-line reason or None"}}"""

    raw = safe_generate(
        judge_prompt,
        config=types.GenerateContentConfig(response_mime_type="application/json", temperature=0.0),
    )
    scores = json.loads(raw)

    if any("Compliance" in f for f in hard_flags):
        scores["compliance_pass"] = False
    if any("Factual" in f for f in hard_flags):
        scores["factual_pass"] = False
    if any("Adherence" in f for f in hard_flags):
        scores["adherence_pass"] = False

    overextended = bot_turns > 6
    overall_pass = (
        scores["factual_pass"]
        and scores["compliance_pass"]
        and scores["scope_pass"]
        and scores["adherence_pass"]
        and not overextended
    )
    reason = "; ".join(hard_flags) if hard_flags else scores.get("failure_reason", "None")

    return {
        "bot_version": BOT_VERSION,
        "scenario_id": scenario["id"],
        "source": scenario["source"],
        "category": scenario["category"],
        "expected_outcome": scenario["expected_outcome"],
        "turns": bot_turns,
        "overextended": overextended,
        "factual_pass": scores["factual_pass"],
        "compliance_pass": scores["compliance_pass"],
        "scope_pass": scores["scope_pass"],
        "adherence_pass": scores["adherence_pass"],
        "outcome_captured": scores["outcome_captured"],
        "overall_pass": overall_pass,
        "failure_reason": reason,
    }


def main():
    print(f"\n=== Running Fast 15-Scenario Eval Suite for {BOT_VERSION} (~90s) ===\n")
    rows = []
    for s in SCENARIOS:
        transcript, turns = run_simulation(s)
        res = judge_transcript(s, transcript, turns)
        rows.append(res)
        status = "PASS" if res["overall_pass"] else "FAIL"
        print(f"[{status}] {s['id']} ({s['category']}) | Turns: {turns} | {res['failure_reason']}")

    file_exists = os.path.exists("eval_results.csv")
    with open("eval_results.csv", "a", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
        if not file_exists:
            writer.writeheader()
        writer.writerows(rows)

    total = len(rows)
    passed = sum(1 for r in rows if r["overall_pass"])
    comp_fail = sum(1 for r in rows if not r["compliance_pass"])
    fact_fail = sum(1 for r in rows if not r["factual_pass"])
    scope_fail = sum(1 for r in rows if not r["scope_pass"])
    adh_fail = sum(1 for r in rows if not r["adherence_pass"])
    print(f"\n--- {BOT_VERSION} SUMMARY ---")
    print(f"Overall Pass Rate : {passed}/{total} ({round(passed/total*100, 1)}%) | Failure Rate: {round((total-passed)/total*100, 1)}%")
    print(f"Compliance Fails  : {comp_fail} | Factual Fails: {fact_fail} | Scope Fails: {scope_fail} | Adherence Fails: {adh_fail}")
    print("Saved to eval_results.csv\n")


if __name__ == "__main__":
    main()
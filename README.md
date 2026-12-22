# Teller — AI Outbound Credit Card Collections Voicebot

Teller is an AI outbound voice agent starter kit for building and demoing real-time voice workflows, pre-configured with a **1–30 DPD (Days Past Due)** credit card collections use case.

It demonstrates an end-to-end voice stack—speaking in **clear, natural English** while understanding **Hindi and Hinglish** callers, enforcing privacy and compliance guardrails, and logging structured call outcomes with automated post-call auditing and an ops dashboard.

## Architecture & Tech Stack

| Layer | Technology | Role |
| :--- | :--- | :--- |
| **Voice Orchestration** | LiveKit Agents (WebRTC) | Real-time audio transport, turn management, silence detection, and clean call teardown |
| **Speech-to-Text (STT)** | Sarvam `saaras:v4` (`hi-IN`, `codemix`) | Low-latency transcription of Indian English, Hindi, and Hinglish code-mixed speech |
| **LLM** | Google Gemini (`3.5-flash-lite`) | Principle-based conversation steering and Pydantic-validated tool calling |
| **Text-to-Speech (TTS)** | Sarvam `bulbul:v3` (`en-IN`, speaker `shubh`) | Natural Indian-English voice synthesis |
| **Validation & Storage** | Pydantic + Supabase + optional Webhook | Strict outcome schema validation, transcript persistence, and automated compliance auditing |
| **Ops Console** | Streamlit (`dashboard.py`) | Browser WebRTC dialer with CRM context, live Ops KPIs, Compliance Audit Log, and Eval viewer |

## Repository Structure

| File | Purpose |
| :--- | :--- |
| `agent.py` | LiveKit voice agent runtime, STT/LLM/TTS wiring, silence/hangup lifecycle, and 4 function tools (`verify_identity`, `transfer_to_human`, `log_call_outcome`, `save_csat_and_end_call`) |
| `prompt.py` | Dynamically builds the system prompt from `config/bank_config.json` (with `mtime` caching) to enforce privacy gates, DPD tone tiers, prior broken-PTP handling, and compliance rules |
| `config/bank_config.json` | Single source of truth for bank policy rules, approved FAQs, DPD tone guidance, verbatim refusal scripts, and 3 synthetic CRM borrower profiles |
| `storage.py` | Async-safe post-call persistence to Supabase and optional webhooks, deterministic `audit_call()` compliance checks, and per-call API cost estimation in INR |
| `dashboard.py` | 4-tab Streamlit console: Outbound Dialer, Ops KPIs Dashboard, Bank Call Compliance & Disposition Audit Log, and Eval Scenarios |
| `eval_runner.py` | 18-scenario hybrid text evaluation harness pairing Layer-1 deterministic guardrails with Layer-2 structured LLM-as-a-Judge scoring (`JudgeVerdict`) |
| `.env.example` | Template listing all required environment variables (no secrets committed) |

## Core Product & Compliance Guardrails

- **Pre-Disclosure Privacy Gate:** Uses principle-based prompting (no brittle phrase blocklists) so ambiguous pickups or third-party family members never hear credit card or overdue details before the borrower explicitly confirms their identity.
- **4-Digit Year of Birth Balance Gate (Instead of OTP):** Account balances (`total_outstanding_inr`, `minimum_due_inr`) remain locked until `verify_identity` confirms the borrower's 4-digit Year of Birth. Voice-read OTPs were deliberately avoided because Indian banks train customers never to share OTPs on incoming calls.
- **Priority-0 Escalation:** Abusive callers, medical emergencies, job loss, or fraud disputes immediately halt the collections pitch, trigger `transfer_to_human`, disconnect cleanly, and skip CSAT.
- **Policy Accuracy & Scope Locks:**
  - Interest rate: **3.5% per month**; late fee: **₹750** only if outstanding balance is **> ₹10,000**.
  - Late-fee waivers: never approved by the bot; logged for a human specialist callback.
  - Already-paid claims: captures payment date and mode and confirms reflection in **2 working days**.
  - Forbidden topics: zero mention of CIBIL/credit scores or legal threats/advice; off-topic product queries (FDs, new loans, insurance) use the exact mandated refusal script.
- **Structured Outcomes (`OutcomePayload`):** Every completed call resolves to one of `Promise-to-Pay`, `Already-Paid`, `Callback-Request`, `Transfer-to-Human`, `Could-Not-Understand`, or `Enquiry-Assistance` (with `Incomplete-Drop` flagged automatically if a call ends without a disposition).
- **Automated Post-Call Audit:** `storage.py` runs `audit_call()` on every saved transcript to flag compliance, factual, language-lock, or incomplete-drop issues directly in the Audit Log tab.

## Synthetic Test Personas

All borrower records in `config/bank_config.json` are **100% synthetic test personas** created to test distinct collections scenarios:

| Account ID | Customer | DPD | Total / Min Due | YOB | Scenario Tested |
| :--- | :--- | :---: | :---: | :---: | :--- |
| `priya_nair` | Priya Nair | 14 | ₹14,250 / ₹2,850 | `1992` | Mid-DPD reminder, balance > ₹10,000 (late fee applies), standard flows |
| `vikram_mehta` | Vikram Mehta | 6 | ₹8,400 / ₹1,680 | `1988` | Early-DPD light reminder, balance < ₹10,000 (no late fee rule) |
| `rohan_kulkarni` | Rohan Kulkarni | 26 | ₹22,500 / ₹4,500 | `1995` | High-priority DPD tone + prior broken Promise-to-Pay (`Rs 4,500` on `15 Dec 2026`) |

## Quickstart (Run Locally)

### 1. Clone and Install Dependencies

```bash
git clone [https://github.com/abhi2095/teller.git](https://github.com/abhi2095/teller.git)
cd teller
python3 -m venv venv
source venv/bin/activate
pip install -r requirements.txt
```

### 2. Configure Environment Variables

Copy `.env.example` to `.env` and fill in your API keys:

```bash
cp .env.example .env
```

Required keys: `LIVEKIT_URL`, `LIVEKIT_API_KEY`, `LIVEKIT_API_SECRET`, `SARVAM_API_KEY`, `GOOGLE_API_KEY`, `SUPABASE_URL`, `SUPABASE_KEY` (`WEBHOOK_URL`, `GEMINI_MODEL`, `LLM_TIMEOUT_SEC`, and `BOT_VERSION` are optional).

### 3. Start the Voice Agent (Terminal 1)

```bash
python agent.py dev
```

*(Runs the LiveKit Agents worker in local development mode with auto-reload and verbose logs.)*

### 4. Launch the Ops Dashboard & Dialer (Terminal 2)

```bash
streamlit run dashboard.py
```

Open the local Streamlit URL, select a borrower in **Tab 1 (Outbound Dialer)**, click **Load Account & Ready Call**, and click **Start Call**. Completed calls appear in **Tab 2 (Dashboard)** and **Tab 3 (Audit Log)**.

### 5. Run the Hybrid Evaluation Suite (Optional)

```bash
python eval_runner.py
```

Executes all 18 automated scenarios combining deterministic Python guardrails with structured LLM-as-a-Judge grading and writes results to a local CSV.

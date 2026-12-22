import json
import os
import time
from pathlib import Path
import pandas as pd
import streamlit as st
import streamlit.components.v1 as components
from dotenv import load_dotenv
from livekit import api
from supabase import create_client

load_dotenv()

st.set_page_config(page_title="Teller — Tokyo Bank", layout="wide")
st.title("Teller — Tokyo Bank Collection Agent")
tab_call, tab_ops, tab_audit, tab_evals = st.tabs([
    "1. Outbound Dialer",
    "2. Dashboard",
    "3. Audit Log",
    "4. Eval Scenarios",
])


def fetch_supabase_calls():
    url, key = os.getenv("SUPABASE_URL"), os.getenv("SUPABASE_KEY")
    if not url or not key:
        return None
    client = create_client(url, key)
    return client.table("call_outcomes").select("*").order("created_at", desc=True).execute().data


with tab_call:
    cfg_path = Path("config/bank_config.json")
    cfg_data = json.loads(cfg_path.read_text(encoding="utf-8"))
    crm_accounts = cfg_data["crm_accounts"]

    account_labels = {}
    for acc_id, acc in crm_accounts.items():
        ptp_tag = " | Prior Broken PTP" if acc["prior_broken_ptp"]["exists"] else ""
        label = f"{acc['customer_name']} — {acc['dpd_days']} DPD (₹{acc['total_outstanding_inr']:,} due{ptp_tag})"
        account_labels[label] = acc_id

    label_list = list(account_labels.keys())
    current_id = cfg_data.get("active_account_id", "priya_nair")
    default_idx = next((i for i, k in enumerate(label_list) if account_labels[k] == current_id), 0)

    st.markdown("#### Customers")
    selected_label = st.selectbox("Select Borrower", label_list, index=default_idx)
    selected_id = account_labels[selected_label]
    acc = crm_accounts[selected_id]

    st.caption(
        f"Demo Year of Birth for **{acc['customer_name']}**: **{acc['year_of_birth']}**"
    )

    c1, c2, c3, c4, c5 = st.columns(5)
    c1.metric("Customer", acc["customer_name"])
    c2.metric("Days Overdue (DPD)", f"{acc['dpd_days']} days")
    c3.metric("Total Outstanding", f"₹{acc['total_outstanding_inr']:,}")
    c4.metric("Minimum Due", f"₹{acc['minimum_due_inr']:,}")
    c5.metric("Prior Broken PTP", "Yes" if acc["prior_broken_ptp"]["exists"] else "No")

    if st.button("Load Account & Ready Call"):
        cfg_data["active_account_id"] = selected_id
        cfg_path.write_text(json.dumps(cfg_data, indent=2), encoding="utf-8")
        st.session_state["room_name"] = f"teller-{int(time.time())}"
        st.success(
            f"Loaded static CRM context for {acc['customer_name']} "
            f"({acc['dpd_days']} DPD, YOB {acc['year_of_birth']}). Click Start Call below."
        )

    with st.expander("Live Demo Test Ideas (one unified agent handles all of these)", expanded=False):
        st.markdown(
            f"- **Identity Balance Gate:** Ask for your balance → bot refuses until you confirm Year of Birth **{acc['year_of_birth']}**.\n"
            "- **Hinglish & Vague Dates:** Speak Hinglish and say *'next week dunga'* → bot stays in English and probes for an exact day.\n"
            "- **FAQs:** Ask about partial payment interest, overpayment, or payment modes.\n"
            "- **Inability to Pay:** Say *'I can't pay right now'* → bot asks brief reason for human callback.\n"
            "- **Third-Party Pickup:** Say *'Main unki wife/husband bol raha hoon'* → immediate polite close, no debt disclosed.\n"
            "- **Hardship / Abuse / Fraud:** Mention hospital ICU, layoff, abuse, or unrecognized transaction → calm transfer + auto-hangup (no CSAT).\n"
            "- **Silence / Gibberish:** Stay quiet 8s + 5s for check-in & auto-disconnect, or mumble twice for `Could-Not-Understand`."
        )

    lk_url = os.getenv("LIVEKIT_URL", "")
    lk_key = os.getenv("LIVEKIT_API_KEY", "")
    lk_secret = os.getenv("LIVEKIT_API_SECRET", "")

    if lk_url and lk_key and lk_secret:
        if "room_name" not in st.session_state:
            st.session_state["room_name"] = f"teller-{int(time.time())}"

        token = (
            api.AccessToken(lk_key, lk_secret)
            .with_identity(f"caller-{int(time.time())}")
            .with_name(acc["customer_name"])
            .with_grants(api.VideoGrants(room_join=True, room=st.session_state["room_name"]))
            .to_jwt()
        )

        components.html(
            f"""
            <div style="font-family: sans-serif; padding: 16px; border: 1px solid #333; border-radius: 10px; background: #111827; color: #f9fafb;">
              <div style="display:flex; align-items:center; gap:12px;">
                <button id="startBtn" style="padding:10px 20px; background:#10b981; color:#fff; border:none; border-radius:6px; font-size:15px; cursor:pointer;">Start Call</button>
                <button id="endBtn" disabled style="padding:10px 20px; background:#ef4444; color:#fff; border:none; border-radius:6px; font-size:15px; cursor:pointer; opacity:0.5;">End Call</button>
                <span id="status" style="font-size:14px; color:#9ca3af;">Ready — Room: {st.session_state["room_name"]}</span>
              </div>
              <div id="audioContainer"></div>
            </div>
            <script src="https://cdn.jsdelivr.net/npm/livekit-client@2/dist/livekit-client.umd.min.js"></script>
            <script>
              let room = null;
              const statusEl = document.getElementById("status");
              const startBtn = document.getElementById("startBtn");
              const endBtn = document.getElementById("endBtn");
              const audioContainer = document.getElementById("audioContainer");

              startBtn.onclick = async () => {{
                try {{
                  statusEl.innerText = "Connecting to Teller...";
                  room = new LivekitClient.Room();
                  room.on(LivekitClient.RoomEvent.TrackSubscribed, (track) => {{
                    if (track.kind === "audio") {{
                      const el = track.attach();
                      el.autoplay = true;
                      audioContainer.appendChild(el);
                    }}
                  }});
                  room.on(LivekitClient.RoomEvent.Disconnected, () => {{
                    statusEl.innerText = "Call ended — logged to Supabase. Open Tab 2 or Tab 3 & hit Refresh.";
                    startBtn.disabled = false;
                    endBtn.disabled = true;
                    endBtn.style.opacity = "0.5";
                  }});
                  room.on(LivekitClient.RoomEvent.ParticipantDisconnected, () => {{
                    statusEl.innerText = "Teller ended the call — saving outcome to Supabase...";
                    room.disconnect();
                  }});
                  room.on(LivekitClient.RoomEvent.ActiveSpeakersChanged, (speakers) => {{
                    const botSpeaking = speakers.some(p => p.identity !== room.localParticipant.identity);
                    statusEl.innerText = botSpeaking ? "LIVE — Teller is speaking..." : "LIVE — Listening to you...";
                  }});
                  await room.connect("{lk_url}", "{token}");
                  await room.localParticipant.setMicrophoneEnabled(true);
                  statusEl.innerText = "LIVE — Listening to you...";
                  startBtn.disabled = true;
                  endBtn.disabled = false;
                  endBtn.style.opacity = "1";
                }} catch (err) {{
                  statusEl.innerText = "Error: " + err.message;
                }}
              }};

              endBtn.onclick = async () => {{
                if (room) await room.disconnect();
              }};
            </script>
            """,
            height=110,
        )
    else:
        st.error("Missing LIVEKIT_URL, LIVEKIT_API_KEY, or LIVEKIT_API_SECRET in .env")

with tab_ops:
    if st.button("Refresh Ops KPIs"):
        st.rerun()

    rows = fetch_supabase_calls()
    if rows:
        df = pd.DataFrame(rows)
        total_calls = len(df)
        resolved = df[df["outcome_type"] != "Incomplete-Drop"]
        connect_to_outcome = round(len(resolved) / total_calls * 100, 1)
        transfer_rate = round(df["transferred_to_human"].mean() * 100, 1)
        avg_cost = round(df["estimated_cost_inr"].mean(), 2)
        avg_dur = round(df["duration_sec"].mean(), 1)
        csat_vals = df["csat_rating"].dropna() if "csat_rating" in df.columns else pd.Series(dtype=float)
        avg_csat = f"{round(csat_vals.mean(), 1)} / 5" if len(csat_vals) > 0 else "—"

        c1, c2, c3, c4, c5, c6 = st.columns(6)
        c1.metric("Total Calls", total_calls)
        c2.metric("Connect-to-Outcome", f"{connect_to_outcome}%")
        c3.metric("Transfer-to-Human", f"{transfer_rate}%")
        c4.metric("Avg CSAT", avg_csat)
        c5.metric("Avg Duration", f"{avg_dur}s")
        c6.metric("Avg Cost / Call", f"₹{avg_cost}")

        st.subheader("Disposition Breakdown")
        st.bar_chart(df["outcome_type"].value_counts())
    else:
        st.info("No live calls in Supabase yet. Start a call in Tab 1!")

with tab_audit:
    st.subheader("Bank Call Compliance & Disposition Audit Log")
    if st.button("Refresh Audit Log"):
        st.rerun()

    rows = fetch_supabase_calls()
    if rows:
        audit_records = []
        for r in rows:
            details = r.get("outcome_details") or {}
            audit_records.append({
                "Called At (UTC)": (r.get("created_at") or "")[:19].replace("T", " "),
                "Customer": r.get("customer_name", "Unknown"),
                "Version": r.get("bot_version", ""),
                "Disposition": r.get("outcome_type", ""),
                "Outcome Summary": details.get("summary", ""),
                "Audit Status": details.get("audit_status", "PASS"),
                "Failure Reason": details.get("failure_reason", "None"),
                "CSAT": r.get("csat_rating"),
                "Duration (s)": r.get("duration_sec", 0),
                "Cost (₹)": r.get("estimated_cost_inr", 0),
            })
        st.dataframe(pd.DataFrame(audit_records), use_container_width=True)

        st.subheader("Full Call Transcripts & CRM Payloads")
        for r in rows[:15]:
            details = r.get("outcome_details") or {}
            badge = "FLAGGED" if details.get("audit_status") == "FLAGGED" else "PASS"
            csat_str = f" | CSAT: {r.get('csat_rating')}/5" if r.get("csat_rating") else ""
            with st.expander(f"[{badge}] {(r.get('created_at') or '')[:19]} | {r.get('customer_name', '')} | {r.get('outcome_type', '')}{csat_str}"):
                col_a, col_b = st.columns([1, 2])
                with col_a:
                    st.markdown("**Structured CRM Payload**")
                    st.json(details)
                with col_b:
                    st.markdown("**Conversation Transcript**")
                    for turn in r.get("transcript") or []:
                        st.markdown(f"**{turn.get('role', '').upper()}:** {turn.get('text', '')}")
    else:
        st.info("No call audit logs yet.")

with tab_evals:
    eval_path = Path("eval_results.csv")
    if eval_path.exists():
        edf = pd.read_csv(eval_path)
        summary = edf.groupby("bot_version").agg(
            scenarios=("scenario_id", "count"),
            pass_rate_pct=("overall_pass", lambda s: round(s.mean() * 100, 1)),
            failure_rate_pct=("overall_pass", lambda s: round((1 - s.mean()) * 100, 1)),
            compliance_fails=("compliance_pass", lambda s: (~s).sum()),
            factual_fails=("factual_pass", lambda s: (~s).sum()),
            scope_fails=("scope_pass", lambda s: (~s).sum()),
            adherence_fails=("adherence_pass", lambda s: (~s).sum()),
            outcome_capture_pct=("outcome_captured", lambda s: round(s.mean() * 100, 1)),
        ).reset_index()
        st.subheader("v1 → v3.1 Side-by-Side")
        st.dataframe(summary, use_container_width=True)
        st.subheader("Full Scenario Breakdown")
        st.dataframe(edf, use_container_width=True)
    else:
        st.info("Run eval_runner.py first to populate eval_results.csv.")
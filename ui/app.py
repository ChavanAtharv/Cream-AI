"""SchemeSaathi Streamlit Web Application.

Features:
1. Live Profile Chips: filter schemes by age, gender, occupation, income, category, and area,
   with a dynamic 'Why you match' explanation under each scheme card.
2. Natural Language Chat: calls FastAPI /ask (grounded RAG with citations) or /agent (LangGraph agent
   with comparison tools and approval flow).
3. Citation viewer and feedback (thumbs up / thumbs down) persistence.
"""

import json
import logging
import os
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

import requests
import streamlit as st

PROJECT_ROOT = Path(__file__).resolve().parent.parent

# Ensure project root is first in sys.path
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

# Remove ui directory from sys.path so 'import app' resolves to the project's 'app' package
ui_dir = str(Path(__file__).resolve().parent)
while ui_dir in sys.path:
    sys.path.remove(ui_dir)

from app.agent_loop import (  # noqa: E402
    NO_TOOL_INFO_ANSWER,
    is_status_only_answer,
    resolve_final_answer,
)
from app.tools import compare_schemes  # noqa: E402
from app.validation import (  # noqa: E402
    MAX_QUESTION_LENGTH,
    MIN_QUESTION_LENGTH,
    validate_question,
)

logger = logging.getLogger("schemesaathi.ui")

RECORDS_FILE = PROJECT_ROOT / "data" / "records.json"
FEEDBACK_FILE = PROJECT_ROOT / "data" / "feedback.json"


def _get_api_base_url() -> str:
    """Normalize API_URL to handle local, Docker, and Render service hostnames."""
    raw = os.getenv("API_URL", "http://127.0.0.1:8000").strip().rstrip("/")
    if not raw.startswith(("http://", "https://")):
        if "onrender.com" in raw:
            return f"https://{raw}"
        if any(h in raw for h in ("localhost", "127.0.0.1", "0.0.0.0", "api:")) or ":" in raw:
            return f"http://{raw}"
        # On Render, free services without protocol map to https://<host>.onrender.com
        return f"https://{raw}.onrender.com"
    return raw


API_BASE_URL = _get_api_base_url()

REQUEST_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/124.0.0.0 Safari/537.36 SchemeSaathi-UI/1.0"
    ),
    "Accept": "application/json",
}


def _sanitize_for_log(text: str) -> str:
    """Truncate and strip potential API tokens before logging."""
    cleaned = re.sub(r"Bearer\s+[A-Za-z0-9._-]+", "Bearer [REDACTED]", text or "")
    cleaned = re.sub(r"(?:gsk_|AIza|sk-)[A-Za-z0-9_-]{8,}", "[REDACTED_KEY]", cleaned)
    return cleaned[:400]


def _extract_validation_summary(raw_text: str) -> str:
    """Parse FastAPI HTTP 422 JSON payload into a concise human-readable message."""
    try:
        payload = json.loads(raw_text or "")
    except (TypeError, ValueError):
        return ""

    detail = payload.get("detail") if isinstance(payload, dict) else None
    if isinstance(detail, list):
        messages = []
        for item in detail:
            if isinstance(item, dict):
                msg = str(item.get("msg") or "").strip()
                msg = re.sub(r"^Value error,\s*", "", msg)
                if msg and msg not in messages:
                    messages.append(msg)
        return "; ".join(messages)
    if isinstance(detail, str):
        return detail.strip()
    return ""


def _format_api_error(status_code: int, raw_text: str) -> str:
    """Format API error concisely without raw JSON dumps or Cloudflare HTML."""
    logger.warning(
        "Backend API error status=%s detail=%s",
        status_code,
        _sanitize_for_log(raw_text),
    )

    text_lower = (raw_text or "").lower()
    if "<!doctype html" in text_lower or "<html" in text_lower:
        if status_code == 429:
            return (
                "Backend service is temporarily rate-limited or waking up from sleep. "
                "Please wait 10–15 seconds and try again."
            )
        if status_code in (502, 503, 504):
            return (
                f"Backend service is waking up (HTTP {status_code}). "
                "Please wait a few seconds and retry."
            )
        return f"Backend returned HTTP {status_code}. The container may still be initializing."

    if status_code == 422:
        summary = _extract_validation_summary(raw_text)
        if summary:
            return (
                f"Validation error: {summary}. "
                f"Please enter {MIN_QUESTION_LENGTH}–{MAX_QUESTION_LENGTH} characters and try again."
            )
        return (
            f"Validation error: Question must be {MIN_QUESTION_LENGTH}–{MAX_QUESTION_LENGTH} "
            "non-space characters."
        )

    try:
        payload = json.loads(raw_text or "")
        detail = payload.get("detail") if isinstance(payload, dict) else None
        if isinstance(detail, str) and detail.strip():
            return f"Service error (HTTP {status_code}): {detail.strip()}"
    except (TypeError, ValueError):
        pass

    clean = (raw_text or "").strip()
    if len(clean) > 300:
        clean = clean[:300] + "..."
    return f"Service error (HTTP {status_code}): {clean}"


def extract_agent_outcome(data: dict) -> tuple[bool, dict | None, str]:
    """Parse /agent JSON payload into (awaiting_approval, pending_info, final_answer)."""
    if not isinstance(data, dict):
        return False, None, NO_TOOL_INFO_ANSWER

    is_awaiting = data.get("status") == "awaiting_approval" or bool(
        data.get("awaiting_approval")
    )
    pending = data.get("pending") or data.get("pending_action")
    if is_awaiting and pending:
        return True, pending, ""

    steps = data.get("steps") or []
    answer = resolve_final_answer(data.get("answer", ""), steps)
    if is_status_only_answer(answer):
        for step in reversed(steps):
            obs = str(step.get("observation") or "").strip()
            if obs and not obs.startswith("Tool error:") and not is_status_only_answer(obs):
                return False, None, obs
        return False, None, NO_TOOL_INFO_ANSWER
    return False, None, answer


def make_api_request(
    endpoint: str, method: str = "POST", json_payload: dict = None, timeout: int = 35
):
    """Attempt request against primary API_BASE_URL and candidate fallbacks."""
    candidates = [
        API_BASE_URL,
        "https://schemesaathi-api-tqtz.onrender.com",
        "http://schemesaathi-api:8000",
        "http://127.0.0.1:8000",
        "http://localhost:8000",
    ]
    seen = set()
    unique_urls = []
    for u in candidates:
        clean = (u or "").strip().rstrip("/")
        if clean and clean not in seen:
            seen.add(clean)
            unique_urls.append(clean)

    last_error = None
    for base in unique_urls:
        target = f"{base}/{endpoint.lstrip('/')}"
        try:
            if method.upper() == "POST":
                resp = requests.post(
                    target,
                    json=json_payload,
                    headers=REQUEST_HEADERS,
                    timeout=timeout,
                )
            else:
                resp = requests.get(
                    target,
                    headers=REQUEST_HEADERS,
                    timeout=timeout,
                )
            # If a candidate returns a Cloudflare HTML challenge or gateway error, try next candidate
            is_html = (
                "<!doctype html" in resp.text[:100].lower()
                or "<html" in resp.text[:100].lower()
            )
            if resp.status_code in (429, 502, 503, 504) and is_html:
                last_error = RuntimeError(
                    f"{base} returned HTTP {resp.status_code} HTML challenge"
                )
                continue
            return resp
        except Exception as e:
            last_error = e
            continue
    raise last_error or RuntimeError(f"Could not reach {endpoint}")


st.set_page_config(
    page_title="SchemeSaathi — Government Scheme Discovery",
    page_icon="🇮🇳",
    layout="wide",
)


@st.cache_data(ttl=60)
def load_all_records():
    """Load records from API if available, else from local JSON."""
    try:
        response = make_api_request("records?limit=100", method="GET", timeout=5)
        if response.status_code == 200:
            return response.json()
    except Exception:
        pass
    if RECORDS_FILE.exists():
        try:
            return json.loads(RECORDS_FILE.read_text(encoding="utf-8"))
        except Exception:
            pass
    return []


def save_feedback(question: str, answer: str, rating: str, mode: str):
    """Save thumbs up/down user feedback."""
    feedback_entry = {
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "mode": mode,
        "question": question,
        "answer": answer,
        "rating": rating,
    }
    entries = []
    if FEEDBACK_FILE.exists():
        try:
            entries = json.loads(FEEDBACK_FILE.read_text(encoding="utf-8"))
        except Exception:
            entries = []
    entries.append(feedback_entry)
    FEEDBACK_FILE.parent.mkdir(parents=True, exist_ok=True)
    FEEDBACK_FILE.write_text(json.dumps(entries, indent=2), encoding="utf-8")


def evaluate_match(record, age_band, gender, occupation, income_band, category, area):
    """Determine if a scheme matches selected profile chips and why."""
    reasons = []
    name = record.get("scheme_name", "").lower()
    eligibility = (record.get("eligibility") or "").lower()
    cat = (record.get("category") or "").lower()

    # Occupation match
    if occupation != "All Occupations":
        occ_lower = occupation.lower()
        if "farmer" in occ_lower and ("farmer" in eligibility or "pm-kisan" in name or "kcc" in name or "kmy" in name):
            reasons.append("Designed specifically for farmer households and agricultural cultivation")
        elif "street vendor" in occ_lower and ("vendor" in eligibility or "svanidhi" in name):
            reasons.append("Directly benefits street vendors with collateral-free working capital")
        elif "artisan" in occ_lower and ("artisan" in eligibility or "craftsman" in eligibility or "vishwakarma" in name):
            reasons.append("Supports traditional artisans and craftsmen with toolkit and credit support")
        elif "student" in occ_lower and ("student" in eligibility or "internship" in name or "scholarship" in name):
            reasons.append("Open to university and college students seeking internship/scholarship")
        elif "unorganized" in occ_lower and ("unorganized" in eligibility or "pension" in name or "insurance" in cat):
            reasons.append("Provides financial safety net for unorganized workers")
        elif occ_lower not in eligibility and occ_lower not in cat:
            return False, ""

    # Age band match
    if age_band != "All Ages":
        if "18-40" in age_band:
            if "18-40" in eligibility or "18–40" in eligibility or "apy" in name:
                reasons.append("Matches the 18–40 entry age bracket")
            elif "18-50" in eligibility or "18–50" in eligibility:
                reasons.append("Falls within the eligible 18–50 age range")
            elif "60" in eligibility and "after" not in eligibility:
                return False, ""
        elif "18-50" in age_band:
            if "18-50" in eligibility or "18–50" in eligibility or "18-40" in eligibility or "18–40" in eligibility:
                reasons.append("Eligible under the adult entry criteria")
        elif "60+" in age_band:
            if "60" in eligibility or "pension" in eligibility or "pension" in cat:
                reasons.append("Provides pension benefits starting at or after age 60")
            elif "18-40" in eligibility or "18–40" in eligibility:
                return False, ""
        elif "Youth" in age_band:
            if "student" in eligibility or "intern" in name or "youth" in eligibility:
                reasons.append("Targeted at youth and student applicants")

    # Income band match
    if income_band != "All Incomes":
        if "Taxpayer" in income_band and "Non-Taxpayer" not in income_band:
            if "income-tax payers are excluded" in eligibility or "income tax" in eligibility:
                return False, ""
        elif "Non-Taxpayer" in income_band:
            if "income-tax payers are excluded" in eligibility or "small and marginal" in eligibility:
                reasons.append("Meets non-taxpayer / small-holder eligibility criteria")

    # Area match
    if area != "All Areas":
        if area == "Rural":
            if "urban" in name and "rural" not in name and "awaas yojana - urban" in name:
                return False, ""
            if "gramin" in name or "rural" in eligibility or "agriculture" in cat:
                reasons.append("Covers rural residences and village households")
        elif area == "Urban":
            if "gramin" in name:
                return False, ""
            if "urban" in name or "svanidhi" in name or "urban" in eligibility:
                reasons.append("Covers urban municipalities and towns")

    # Gender
    if gender == "Female":
        if "women" in eligibility or "girl" in eligibility or "sukanya" in name or "matru" in name:
            reasons.append("Special priority/mandate for female applicants")

    # If no specific tag triggered but not disqualified
    if not reasons:
        reasons.append("General criteria match based on selected demographic profile")

    return True, "; ".join(reasons)


# --- Header ---
st.title("🇮🇳 SchemeSaathi (योजना साथी)")
st.caption(
    "AI-powered discovery, live profile matching, and grounded guidance for Indian Central Government Schemes."
)

tab_match, tab_chat, tab_compare = st.tabs(
    ["🎯 Profile Matcher", "💬 Ask SchemeSaathi", "⚖️ Scheme Comparator"]
)

records = load_all_records()

# --- TAB 1: Profile Matcher ---
with tab_match:
    st.subheader("Profile Chips — Live Scheme Eligibility Matcher")
    st.write(
        "Select your demographic details below to filter schemes and view instant personalized match rationales."
    )

    c1, c2, c3 = st.columns(3)
    with c1:
        age_band = st.selectbox(
            "Age Band",
            ["All Ages", "18-40 (Youth/Working)", "18-50 (Adult)", "60+ (Senior)", "Youth/Students"],
            index=0,
            key="chip_age",
        )
        gender = st.selectbox(
            "Gender",
            ["All Genders", "Female", "Male", "Transgender"],
            index=0,
            key="chip_gender",
        )
    with c2:
        occupation = st.selectbox(
            "Occupation",
            [
                "All Occupations",
                "Farmer",
                "Street Vendor",
                "Artisan / Craftsman",
                "Student / Researcher",
                "Unorganized / Self-Employed",
            ],
            index=0,
            key="chip_occupation",
        )
        income_band = st.selectbox(
            "Income Band",
            ["All Incomes", "Non-Taxpayer / Low Income", "Income Taxpayer"],
            index=0,
            key="chip_income",
        )
    with c3:
        category = st.selectbox(
            "Category",
            ["All Categories", "General", "OBC", "SC", "ST", "Minority"],
            index=0,
            key="chip_category",
        )
        area = st.selectbox(
            "Area / Residence",
            ["All Areas", "Rural", "Urban"],
            index=0,
            key="chip_area",
        )

    # Filter records live
    matched_schemes = []
    for r in records:
        is_match, why = evaluate_match(r, age_band, gender, occupation, income_band, category, area)
        if is_match:
            matched_schemes.append((r, why))

    st.markdown(f"### Matching Schemes ({len(matched_schemes)} found)")
    if not matched_schemes:
        st.info("No schemes matched all selected criteria. Try broadening your filters.")
    else:
        for rec, why in matched_schemes:
            with st.container(border=True):
                col_title, col_cat = st.columns([3, 1])
                with col_title:
                    st.markdown(f"#### {rec.get('scheme_name')}")
                with col_cat:
                    cat_val = rec.get("category")
                    if cat_val:
                        st.caption(f"🏷️ {cat_val}")

                st.markdown(f"**Ministry:** {rec.get('ministry') or 'Not specified'}")
                st.markdown(f"**Benefit:** {rec.get('benefit') or 'Not specified'}")
                st.markdown(f"**Eligibility:** {rec.get('eligibility') or 'Not specified'}")

                # Signature feature: 'Why you match' line
                st.success(f"💡 **Why you match:** {why}")

                if rec.get("source_url"):
                    st.markdown(f"[Official Scheme Portal]({rec.get('source_url')})")

def _append_user_message_once(question: str) -> None:
    """Append a user message unless the trailing unanswered turn is already identical."""
    history = st.session_state.chat_history
    if history and history[-1].get("role") == "user" and history[-1].get("content") == question:
        return
    history.append({"role": "user", "content": question})


def _record_chat_failure(question: str, selected_mode: str, error_msg: str, status_code: int = 0) -> None:
    """Store failure metadata for display and retry without duplicating history entries."""
    st.session_state.failed_request = {
        "question": question,
        "mode": selected_mode,
        "error": error_msg,
        "status_code": status_code,
        "is_validation": status_code == 422,
    }


def _apply_agent_response(data: dict) -> None:
    """Apply a successful /agent JSON response to session state."""
    st.session_state.agent_thread_id = data.get("thread_id") or st.session_state.agent_thread_id
    awaiting, pending, answer = extract_agent_outcome(data)
    if awaiting and pending:
        st.session_state.pending_approval = pending
        return
    st.session_state.pending_approval = None
    st.session_state.chat_history.append(
        {"role": "assistant", "content": answer, "citations": []}
    )


def _submit_chat_question(question: str, selected_mode: str) -> None:
    """Validate guard state, send at most one API request, and update chat state."""
    if st.session_state.chat_in_flight:
        return

    st.session_state.failed_request = None
    st.session_state.last_user_question = question
    _append_user_message_once(question)
    st.session_state.chat_in_flight = True
    try:
        if "RAG" in selected_mode:
            resp = make_api_request(
                "ask",
                method="POST",
                json_payload={"question": question, "top_k": 4},
                timeout=35,
            )
            if resp.status_code == 200:
                data = resp.json()
                answer = (data.get("answer") or "").strip() or NO_TOOL_INFO_ANSWER
                citations = data.get("citations", [])
                st.session_state.chat_history.append(
                    {"role": "assistant", "content": answer, "citations": citations}
                )
            else:
                err_msg = _format_api_error(resp.status_code, resp.text)
                _record_chat_failure(question, selected_mode, err_msg, resp.status_code)
        else:  # Agent mode
            payload = {"question": question, "auto_approve": False}
            if st.session_state.agent_thread_id:
                payload["thread_id"] = st.session_state.agent_thread_id
            resp = make_api_request("agent", method="POST", json_payload=payload, timeout=35)
            if resp.status_code == 200:
                _apply_agent_response(resp.json())
            else:
                if resp.status_code == 409 and not st.session_state.pending_approval:
                    st.session_state.agent_thread_id = None
                err_msg = _format_api_error(resp.status_code, resp.text)
                _record_chat_failure(question, selected_mode, err_msg, resp.status_code)
    except Exception as ex:
        logger.warning("Failed to reach SchemeSaathi backend: %s", ex)
        err_msg = "Could not reach SchemeSaathi backend. Please check your connection and try again."
        _record_chat_failure(question, selected_mode, err_msg)
    finally:
        st.session_state.chat_in_flight = False


def _submit_agent_approval(approve: bool, selected_mode: str) -> None:
    """Resume a paused LangGraph agent turn after user approve/reject click."""
    if st.session_state.chat_in_flight:
        return

    st.session_state.chat_in_flight = True
    try:
        resp = make_api_request(
            "agent",
            method="POST",
            json_payload={
                "thread_id": st.session_state.agent_thread_id,
                "approve": approve,
            },
            timeout=30,
        )
        if resp.status_code == 200:
            st.session_state.failed_request = None
            _apply_agent_response(resp.json())
        else:
            err_msg = _format_api_error(resp.status_code, resp.text)
            if resp.status_code == 409:
                st.session_state.pending_approval = None
            _record_chat_failure(
                st.session_state.last_user_question or "",
                selected_mode,
                err_msg,
                resp.status_code,
            )
    except Exception as ex:
        logger.warning("Error resuming agent approval: %s", ex)
        _record_chat_failure(
            st.session_state.last_user_question or "",
            selected_mode,
            "Could not reach SchemeSaathi backend while resuming agent action.",
        )
    finally:
        st.session_state.chat_in_flight = False


# --- TAB 2: Chat & AI Agent ---
with tab_chat:
    st.subheader("Grounded Scheme Q&A")
    st.caption("Ask specific questions backed by official scheme guidelines and PDF documentation.")

    mode = st.radio(
        "Response Mode",
        ["RAG Search (/ask)", "Autonomous Agent (/agent)"],
        horizontal=True,
        key="chat_mode_radio",
    )

    if "chat_history" not in st.session_state:
        st.session_state.chat_history = []
    if "agent_thread_id" not in st.session_state:
        st.session_state.agent_thread_id = None
    if "pending_approval" not in st.session_state:
        st.session_state.pending_approval = None
    if "chat_in_flight" not in st.session_state:
        st.session_state.chat_in_flight = False
    if "failed_request" not in st.session_state:
        st.session_state.failed_request = None
    if "chat_validation_error" not in st.session_state:
        st.session_state.chat_validation_error = None
    if "last_user_question" not in st.session_state:
        st.session_state.last_user_question = None

    chat_container = st.container()
    with chat_container:
        # Render committed conversation messages
        for msg in st.session_state.chat_history:
            with st.chat_message(msg["role"]):
                st.markdown(msg["content"])
                if msg.get("citations"):
                    with st.expander("📚 Citations & Official Sources"):
                        for c in msg["citations"]:
                            st.markdown(
                                f"- **[{c['number']}] {c['title']}** (Page {c['page']}) — `{c['file']}`\n  *Source: {c['source']}*"
                            )
                if "feedback_given" in msg:
                    st.caption(f"Feedback recorded: {msg['feedback_given']}")

        # Check if waiting for human-in-the-loop approval from /agent
        if st.session_state.pending_approval:
            pending = st.session_state.pending_approval
            with st.container(border=True):
                st.warning("⚠️ **Human Approval Required by Agent**")
                st.markdown(f"The agent proposes to run tool: **`{pending.get('tool')}`**")
                st.code(json.dumps(pending.get("input"), indent=2))
                c_app, c_rej = st.columns(2)
                if c_app.button(
                    "✅ Approve Tool Execution",
                    use_container_width=True,
                    disabled=st.session_state.chat_in_flight,
                    key="approve_tool_btn",
                ):
                    with st.spinner("Executing approved tool..."):
                        _submit_agent_approval(True, mode)
                    st.rerun()
                if c_rej.button(
                    "❌ Reject Tool Execution",
                    use_container_width=True,
                    disabled=st.session_state.chat_in_flight,
                    key="reject_tool_btn",
                ):
                    with st.spinner("Cancelling tool execution..."):
                        _submit_agent_approval(False, mode)
                    st.rerun()

        # Render failed request banner with retry path without duplicating chat history
        if st.session_state.failed_request:
            failed = st.session_state.failed_request
            with st.chat_message("assistant"):
                if failed.get("is_validation"):
                    st.warning(failed["error"])
                else:
                    st.error(failed["error"])
                col_retry, col_dismiss, _ = st.columns([1.5, 1.5, 7])
                with col_retry:
                    if st.button(
                        "🔄 Retry",
                        key="retry_failed_chat_btn",
                        disabled=st.session_state.chat_in_flight,
                    ):
                        with st.spinner("Retrying request..."):
                            _submit_chat_question(failed["question"], mode)
                        st.rerun()
                with col_dismiss:
                    if st.button("Dismiss", key="dismiss_failed_chat_btn"):
                        st.session_state.failed_request = None
                        st.rerun()

        # Thumbs up/down feedback on the latest valid assistant answer
        if (
            st.session_state.chat_history
            and st.session_state.chat_history[-1]["role"] == "assistant"
            and not st.session_state.failed_request
            and not st.session_state.pending_approval
        ):
            last_idx = len(st.session_state.chat_history) - 1
            last_msg = st.session_state.chat_history[last_idx]
            if "feedback_given" not in last_msg:
                col_fb1, col_fb2, col_fb3 = st.columns([1, 1, 8])
                with col_fb1:
                    if st.button("👍 Helpful", key=f"up_{last_idx}"):
                        save_feedback(
                            st.session_state.last_user_question or "Query",
                            last_msg["content"],
                            "positive",
                            mode,
                        )
                        last_msg["feedback_given"] = "👍 Helpful"
                        st.rerun()
                with col_fb2:
                    if st.button("👎 Not helpful", key=f"down_{last_idx}"):
                        save_feedback(
                            st.session_state.last_user_question or "Query",
                            last_msg["content"],
                            "negative",
                            mode,
                        )
                        last_msg["feedback_given"] = "👎 Not helpful"
                        st.rerun()

    # Chat input and inline validation alert
    user_query = st.chat_input(
        "E.g., Can a farmer paying income tax receive PM-KISAN?",
        key="chat_question_input",
        disabled=bool(st.session_state.chat_in_flight),
    )
    validation_slot = st.empty()

    if user_query is not None:
        if st.session_state.chat_in_flight:
            st.session_state.chat_validation_error = (
                "A request is already in progress. Please wait for it to finish."
            )
        else:
            is_valid, cleaned_query, val_err = validate_question(user_query)
            if not is_valid:
                st.session_state.chat_validation_error = val_err
            else:
                st.session_state.chat_validation_error = None
                with st.spinner("Consulting SchemeSaathi knowledge base..."):
                    _submit_chat_question(cleaned_query, mode)
                st.rerun()

    if st.session_state.chat_validation_error:
        validation_slot.warning(st.session_state.chat_validation_error)

# --- TAB 3: Scheme Comparator ---
with tab_compare:
    st.subheader("Side-by-Side Scheme Comparison")
    st.write("Compare 2 to 4 schemes across benefits, eligibility conditions, and required documents.")

    scheme_names_list = [r.get("scheme_name") for r in records if r.get("scheme_name")]
    selected_schemes = st.multiselect(
        "Select schemes to compare (2 to 4)",
        options=scheme_names_list,
        default=scheme_names_list[:2] if len(scheme_names_list) >= 2 else [],
        max_selections=4,
        key="comparator_schemes_multiselect",
    )

    if st.button("Compare Schemes", key="comparator_execute_btn"):
        if len(selected_schemes) < 2:
            st.warning("Please select at least 2 schemes to compare.")
        else:
            try:
                table_md = compare_schemes(selected_schemes, records=records)
                st.markdown(table_md)
            except Exception as e:
                st.error(f"Comparison error: {e}")

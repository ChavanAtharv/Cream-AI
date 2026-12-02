"""Tests for SchemeSaathi Streamlit UI components and profile matching."""

import json
import logging
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from streamlit.testing.v1 import AppTest

import ui.app as ui_app
from ui.app import _format_api_error, evaluate_match, extract_agent_outcome

UI_APP_PATH = str(Path(__file__).resolve().parent.parent / "ui" / "app.py")


def test_evaluate_match_farmer_profile():
    pm_kisan_record = {
        "id": "PM_KISAN",
        "scheme_name": "Pradhan Mantri Kisan Samman Nidhi (PM-KISAN)",
        "category": "Agriculture, Rural & Environment",
        "eligibility": "Eligible landholding farmer families; income-tax payers are excluded.",
    }

    # Match farmer
    is_match, why = evaluate_match(
        pm_kisan_record,
        age_band="All Ages",
        gender="All Genders",
        occupation="Farmer",
        income_band="All Incomes",
        category="All Categories",
        area="All Areas",
    )
    assert is_match is True
    assert "farmer" in why.lower()

    # Mismatch vendor
    is_match, why = evaluate_match(
        pm_kisan_record,
        age_band="All Ages",
        gender="All Genders",
        occupation="Street Vendor",
        income_band="All Incomes",
        category="All Categories",
        area="All Areas",
    )
    assert is_match is False


def test_evaluate_match_age_exclusion():
    apy_record = {
        "id": "APY",
        "scheme_name": "Atal Pension Yojana (APY)",
        "category": "Banking, Financial Services and Insurance",
        "eligibility": "Indian citizens aged 18–40 with a savings bank account.",
    }

    # 18-40 should match
    is_match, _ = evaluate_match(
        apy_record,
        age_band="18-40 (Youth/Working)",
        gender="All Genders",
        occupation="All Occupations",
        income_band="All Incomes",
        category="All Categories",
        area="All Areas",
    )
    assert is_match is True

    # 60+ should not match
    is_match, _ = evaluate_match(
        apy_record,
        age_band="60+ (Senior)",
        gender="All Genders",
        occupation="All Occupations",
        income_band="All Incomes",
        category="All Categories",
        area="All Areas",
    )
    assert is_match is False


def _mock_get_records():
    resp = MagicMock(status_code=200)
    resp.json.return_value = []
    return resp


def _mock_response(status_code=200, payload=None, text=None):
    resp = MagicMock(status_code=status_code)
    if payload is not None:
        resp.json.return_value = payload
        resp.text = text if text is not None else json.dumps(payload)
    else:
        resp.text = text or ""
        resp.json.side_effect = ValueError("not json")
    return resp


@pytest.mark.parametrize("mode_label", ["RAG Search (/ask)", "Autonomous Agent (/agent)"])
@pytest.mark.parametrize("bad_text", ["hi", "   ", "  ab  ", "x" * 501])
def test_invalid_or_blank_question_rejected_without_api_call(mode_label, bad_text):
    with patch("requests.get", return_value=_mock_get_records()), patch(
        "requests.post"
    ) as mock_post:
        at = AppTest.from_file(UI_APP_PATH).run()
        at.radio(key="chat_mode_radio").set_value(mode_label).run()
        at.chat_input(key="chat_question_input").set_value(bad_text).run()

    assert mock_post.call_count == 0
    assert at.session_state["chat_history"] == []
    assert any(
        "at least 3 characters" in w.value or "at most 500 characters" in w.value
        for w in at.warning
    )


def test_valid_question_trimmed_and_submitted_once_rag_mode():
    ok_resp = _mock_response(
        200,
        {
            "answer": "Farmers receive Rs 6,000 annually.",
            "citations": [
                {
                    "number": 1,
                    "title": "PM-KISAN Guidelines",
                    "page": 2,
                    "file": "pm_kisan.pdf",
                    "source": "https://pmkisan.gov.in",
                }
            ],
        },
    )
    with patch("requests.get", return_value=_mock_get_records()), patch(
        "requests.post", return_value=ok_resp
    ) as mock_post:
        at = AppTest.from_file(UI_APP_PATH).run()
        at.chat_input(key="chat_question_input").set_value("  what is pm kisan?  ").run()
        # Trigger another Streamlit rerun; no extra POST or duplication may occur
        at.run()

    assert mock_post.call_count == 1
    assert mock_post.call_args.kwargs["json"]["question"] == "what is pm kisan?"
    history = at.session_state["chat_history"]
    assert len(history) == 2
    assert history[0] == {"role": "user", "content": "what is pm kisan?"}
    assert history[1]["content"] == "Farmers receive Rs 6,000 annually."


@pytest.mark.parametrize("mode_label", ["RAG Search (/ask)", "Autonomous Agent (/agent)"])
def test_failed_request_preserved_not_duplicated_on_rerun_and_retry_succeeds(mode_label):
    fail_resp = _mock_response(503, {"detail": "LLM provider unavailable"})
    if "RAG" in mode_label:
        success_resp = _mock_response(200, {"answer": "Recovered answer.", "citations": []})
    else:
        success_resp = _mock_response(
            200,
            {
                "status": "done",
                "thread_id": "t1",
                "answer": "Recovered agent answer.",
                "steps": [],
            },
        )

    with patch("requests.get", return_value=_mock_get_records()), patch(
        "requests.post", side_effect=[fail_resp, success_resp]
    ) as mock_post:
        at = AppTest.from_file(UI_APP_PATH).run()
        at.radio(key="chat_mode_radio").set_value(mode_label).run()
        at.chat_input(key="chat_question_input").set_value("what is apy eligibility").run()

        assert mock_post.call_count == 1
        assert len(at.session_state["chat_history"]) == 1
        assert at.session_state["chat_history"][0] == {
            "role": "user",
            "content": "what is apy eligibility",
        }
        assert at.session_state["failed_request"] is not None
        assert "LLM provider unavailable" in at.session_state["failed_request"]["error"]

        # Rerunning must NOT duplicate the user message, error, or call the API again
        at.run()
        assert mock_post.call_count == 1
        assert len(at.session_state["chat_history"]) == 1
        assert len(at.error) == 1

        # Clicking Retry must reuse the single preserved user message and succeed
        at.button(key="retry_failed_chat_btn").click().run()
        assert mock_post.call_count == 2
        assert at.session_state["failed_request"] is None
        assert len(at.session_state["chat_history"]) == 2
        assert at.session_state["chat_history"][0]["content"] == "what is apy eligibility"
        assert "Recovered" in at.session_state["chat_history"][1]["content"]


def test_double_submission_blocked_while_in_flight():
    from streamlit.testing.v1.errors import AppTestError

    with patch("requests.get", return_value=_mock_get_records()), patch(
        "requests.post"
    ) as mock_post:
        at = AppTest.from_file(UI_APP_PATH).run()
        at.session_state["chat_in_flight"] = True
        at.run()

        assert at.chat_input(key="chat_question_input").disabled is True
        with pytest.raises(AppTestError, match="Cannot update a disabled chat_input widget"):
            at.chat_input(key="chat_question_input").set_value("what is pm kisan?")

    assert mock_post.call_count == 0
    assert at.session_state["chat_history"] == []

    # Also verify backend-guard layer against re-entrant programmatic submission
    fake_state = MagicMock()
    fake_state.chat_in_flight = True
    fake_state.chat_history = []
    with patch.object(ui_app.st, "session_state", fake_state), patch(
        "requests.post"
    ) as mock_post:
        ui_app._submit_chat_question("what is pm kisan?", "RAG Search (/ask)")
    assert mock_post.call_count == 0
    assert fake_state.chat_history == []


def test_rag_http_422_response_displays_concise_validation_error_without_duplication():
    raw_422 = json.dumps(
        {
            "detail": [
                {
                    "type": "string_too_short",
                    "loc": ["body", "question"],
                    "msg": "String should have at least 3 characters",
                    "input": "abc",
                    "ctx": {"min_length": 3},
                }
            ]
        }
    )
    resp_422 = _mock_response(422, text=raw_422)
    with patch("requests.get", return_value=_mock_get_records()), patch(
        "requests.post", return_value=resp_422
    ) as mock_post:
        at = AppTest.from_file(UI_APP_PATH).run()
        at.chat_input(key="chat_question_input").set_value("valid question").run()
        at.run()

    assert mock_post.call_count == 1
    assert len(at.session_state["chat_history"]) == 1
    assert len(at.warning) == 1
    assert "Validation error:" in at.warning[0].value
    assert '"loc"' not in at.warning[0].value


def test_agent_mode_handles_awaiting_approval_and_displays_real_answer():
    awaiting_resp = _mock_response(
        200,
        {
            "status": "awaiting_approval",
            "thread_id": "thread-apy-1",
            "pending": {
                "tool": "ask_documents",
                "input": "what is the apy deadline",
                "message": "Do you approve running this tool?",
            },
        },
    )
    final_resp = _mock_response(
        200,
        {
            "status": "done",
            "thread_id": "thread-apy-1",
            "answer": (
                "The available APY guidelines do not specify an application deadline; "
                "eligibility covers Indian citizens aged 18 to 40 years.\n\n"
                "Sources: Atal Pension Yojana Guidelines (page 2) https://www.myscheme.gov.in/schemes/apy"
            ),
            "steps": [
                {
                    "action": "ask_documents",
                    "input": "what is the apy deadline",
                    "observation": "Age 18 to 40 years; no application deadline mentioned.",
                }
            ],
        },
    )

    with patch("requests.get", return_value=_mock_get_records()), patch(
        "requests.post", side_effect=[awaiting_resp, final_resp]
    ) as mock_post:
        at = AppTest.from_file(UI_APP_PATH).run()
        at.radio(key="chat_mode_radio").set_value("Autonomous Agent (/agent)").run()
        at.chat_input(key="chat_question_input").set_value("what is the apy deadline").run()

        assert mock_post.call_count == 1
        assert at.session_state["pending_approval"] is not None
        assert len(at.session_state["chat_history"]) == 1  # user message only, NOT "Done."

        # Approve tool execution
        at.button(key="approve_tool_btn").click().run()
        assert mock_post.call_count == 2
        assert at.session_state["pending_approval"] is None
        history = at.session_state["chat_history"]
        assert len(history) == 2
        assert history[1]["content"] != "Done."
        assert "do not specify an application deadline" in history[1]["content"]
        assert "https://www.myscheme.gov.in/schemes/apy" in history[1]["content"]


def test_http_422_formatted_concisely_and_secrets_redacted_in_logs(caplog):
    raw_422 = json.dumps(
        {
            "detail": [
                {
                    "type": "string_too_short",
                    "loc": ["body", "question"],
                    "msg": "String should have at least 3 characters",
                    "input": "hi",
                    "ctx": {"min_length": 3},
                }
            ]
        }
    )
    with caplog.at_level(logging.WARNING):
        formatted = _format_api_error(422, raw_422)
        secret_msg = _format_api_error(503, '{"detail": "Auth failed Bearer gsk_supersecret123456"}')

    assert formatted.startswith("Validation error:")
    assert "String should have at least 3 characters" in formatted
    assert '"loc"' not in formatted and "{" not in formatted
    assert "Service error (HTTP 503):" in secret_msg
    assert "gsk_supersecret123456" not in caplog.text


def test_extract_agent_outcome_never_falls_back_to_done():
    awaiting, pending, ans = extract_agent_outcome(
        {"status": "awaiting_approval", "pending": {"tool": "ask_documents", "input": "q"}}
    )
    assert awaiting is True and pending["tool"] == "ask_documents" and ans == ""

    awaiting, pending, ans = extract_agent_outcome(
        {
            "status": "done",
            "answer": "Done.",
            "steps": [
                {
                    "action": "ask_documents",
                    "input": "apy",
                    "observation": "APY entry age is 18-40 years.\nSources: APY Guidelines (page 2) url",
                }
            ],
        }
    )
    assert awaiting is False
    assert "APY entry age is 18-40 years." in ans

    awaiting, _, ans = extract_agent_outcome({"status": "done", "answer": "Done.", "steps": []})
    assert awaiting is False
    assert ans != "Done."
    assert "could not find" in ans.lower()

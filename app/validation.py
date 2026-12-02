"""Shared question input validation constants and helpers."""

from typing import Optional

MIN_QUESTION_LENGTH = 3
MAX_QUESTION_LENGTH = 500


def validate_question(raw_question: Optional[str]) -> tuple[bool, str, str]:
    """Trim whitespace and enforce shared question length constraints.

    Returns:
        (is_valid, cleaned_question, error_message)
    """
    cleaned = (raw_question or "").strip()
    if not cleaned:
        return (
            False,
            "",
            f"Please enter a question (at least {MIN_QUESTION_LENGTH} characters).",
        )
    if len(cleaned) < MIN_QUESTION_LENGTH:
        return (
            False,
            cleaned,
            f"Question must be at least {MIN_QUESTION_LENGTH} characters "
            "(excluding spaces).",
        )
    if len(cleaned) > MAX_QUESTION_LENGTH:
        return (
            False,
            cleaned,
            f"Question must be at most {MAX_QUESTION_LENGTH} characters "
            f"(currently {len(cleaned)}).",
        )
    return True, cleaned, ""

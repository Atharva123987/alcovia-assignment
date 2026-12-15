"""Small contact-format validators shared by the admin trial form (and later the parent form)."""

import re

_EMAIL = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def clean_phone(raw: str | None) -> str | None:
    """Strip spaces/dashes/dots/parentheses. Returns the cleaned number (optional leading +, 10-15 digits) or None if invalid."""
    s = re.sub(r"[\s().-]", "", raw or "")
    return s if re.fullmatch(r"\+?\d{10,15}", s) else None


def clean_email(raw: str | None) -> str | None:
    s = (raw or "").strip().lower()
    return s if _EMAIL.fullmatch(s) else None

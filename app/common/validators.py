"""Reusable input normalization and validation rules shared by schemas and scripts."""

import re

from bson import ObjectId
from bson.errors import InvalidId

PASSWORD_MIN_LENGTH = 8
PASSWORD_MAX_LENGTH = 128

# International format: optional leading "+", 8 to 15 digits, first digit non-zero (E.164 length).
_PHONE_PATTERN = re.compile(r"^\+?[1-9]\d{7,14}$")
_PHONE_SEPARATORS = re.compile(r"[\s\-().]")


def normalize_email(email: str) -> str:
    """Canonical form used for storage and uniqueness checks."""
    return email.strip().lower()


def normalize_phone(phone: str) -> str:
    """Strip common separators and validate the result. Raises ValueError if invalid."""
    cleaned = _PHONE_SEPARATORS.sub("", phone.strip())
    if not _PHONE_PATTERN.fullmatch(cleaned):
        raise ValueError(
            "Enter a valid phone number with 8 to 15 digits, optionally starting with '+'."
        )
    return cleaned


def validate_password_strength(password: str) -> str:
    """Enforce the platform password policy. Raises ValueError describing the first failure."""
    if len(password) < PASSWORD_MIN_LENGTH:
        raise ValueError(f"Password must be at least {PASSWORD_MIN_LENGTH} characters long.")
    if len(password) > PASSWORD_MAX_LENGTH:
        raise ValueError(f"Password must not exceed {PASSWORD_MAX_LENGTH} characters.")
    if password != password.strip():
        raise ValueError("Password must not start or end with whitespace.")
    if not re.search(r"[A-Z]", password):
        raise ValueError("Password must include at least one uppercase letter.")
    if not re.search(r"[a-z]", password):
        raise ValueError("Password must include at least one lowercase letter.")
    if not re.search(r"\d", password):
        raise ValueError("Password must include at least one number.")
    if not re.search(r"[^A-Za-z0-9]", password):
        raise ValueError("Password must include at least one special character.")
    return password


def parse_object_id(value: str) -> ObjectId | None:
    """Parse a client-supplied identifier. Returns None for malformed ids (treated as not found)."""
    try:
        return ObjectId(value)
    except (InvalidId, TypeError):
        return None

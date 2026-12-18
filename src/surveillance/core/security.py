"""Authentication, RBAC, and property-level tenant isolation."""

from __future__ import annotations

import hashlib
import hmac
import secrets
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from uuid import UUID

import jwt
from pydantic import BaseModel

from surveillance.config import get_settings


class Role(StrEnum):
    """System RBAC roles."""

    ADMIN = "admin"
    OPERATOR = "operator"
    REVIEWER = "reviewer"
    VIEWER = "viewer"


class AuthError(PermissionError):
    """Raised when authentication or property-level authorization fails."""


class TokenPayload(BaseModel):
    """Decoded JWT claims with authorized property scopes."""

    sub: str
    username: str
    role: Role
    property_ids: list[str]
    exp: int


_HASH_ALGO = "pbkdf2_sha256"
# OWASP (2023+) recommendation for PBKDF2-HMAC-SHA256.
PBKDF2_ITERATIONS = 600_000
# Hashes written before the iteration count was stored in the hash string.
_LEGACY_ITERATIONS = 120_000


def _derive(password: str, salt_hex: str, iterations: int) -> str:
    return hashlib.pbkdf2_hmac(
        "sha256", password.encode("utf-8"), salt_hex.encode("utf-8"), iterations
    ).hex()


def hash_password(password: str) -> str:
    """Hash a password as ``pbkdf2_sha256$<iterations>$<salt>$<hash>``."""
    if not password:
        raise ValueError("Password must not be empty.")
    salt_hex = secrets.token_hex(16)
    digest = _derive(password, salt_hex, PBKDF2_ITERATIONS)
    return f"{_HASH_ALGO}${PBKDF2_ITERATIONS}${salt_hex}${digest}"


def verify_password(password: str, stored_hash: str) -> bool:
    """Verify a password against a stored hash. Never raises for bad input; returns False."""
    if not password or not stored_hash:
        return False
    parts = stored_hash.split("$")
    if len(parts) == 4 and parts[0] == _HASH_ALGO and parts[1].isdigit():
        iterations, salt_hex, expected = int(parts[1]), parts[2], parts[3]
    elif len(parts) == 3 and parts[0] == _HASH_ALGO:
        iterations, salt_hex, expected = _LEGACY_ITERATIONS, parts[1], parts[2]
    else:
        return False
    return hmac.compare_digest(_derive(password, salt_hex, iterations), expected)


def create_access_token(
    user_id: str | UUID,
    username: str,
    role: Role,
    property_ids: list[str | UUID],
    expires_minutes: int | None = None,
) -> str:
    """Issue a signed JWT carrying role and authorized property IDs."""
    settings = get_settings()
    ttl = expires_minutes or settings.jwt_expire_minutes
    exp_dt = datetime.now(UTC) + timedelta(minutes=ttl)
    payload = {
        "sub": str(user_id),
        "username": username,
        "role": role.value,
        "property_ids": [str(pid) for pid in property_ids],
        "exp": int(exp_dt.timestamp()),
    }
    return jwt.encode(payload, settings.jwt_secret_key, algorithm=settings.jwt_algorithm)


def decode_access_token(token: str) -> TokenPayload:
    """Decode and validate a JWT access token."""
    settings = get_settings()
    try:
        raw = jwt.decode(token, settings.jwt_secret_key, algorithms=[settings.jwt_algorithm])
        return TokenPayload(**raw)
    except jwt.PyJWTError as exc:
        raise AuthError(f"Invalid or expired token: {exc}") from exc


def authorize_property_access(
    actor: TokenPayload,
    property_id: str | UUID,
    required_roles: set[Role] | None = None,
) -> None:
    """Enforce RBAC role and strict property-level tenant isolation."""
    if required_roles and actor.role not in required_roles:
        raise AuthError(f"Role '{actor.role}' is not permitted for this operation.")
    if actor.role == Role.ADMIN:
        return
    if str(property_id) not in actor.property_ids:
        raise AuthError(f"Actor '{actor.username}' lacks access to property '{property_id}'.")

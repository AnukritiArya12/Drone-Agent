"""Authentication endpoints."""

from __future__ import annotations

from fastapi import APIRouter, HTTPException, status
from pydantic import BaseModel, Field

from surveillance.api.deps import Actor, Db, RuntimeDep, audit
from surveillance.core.security import create_access_token, verify_password
from surveillance.db.repositories import UserRepository

router = APIRouter(prefix="/auth", tags=["auth"])


class LoginRequest(BaseModel):
    username: str = Field(min_length=1, max_length=64)
    password: str = Field(min_length=1, max_length=256)


@router.post("/token")
def login(body: LoginRequest, conn: Db, runtime: RuntimeDep) -> dict:
    """Exchange username/password for a bearer token."""
    found = UserRepository(conn).get_by_username(body.username)
    if found is None or not found[0].is_active or not verify_password(body.password, found[1]):
        audit(conn, f"username:{body.username}", "auth.login_failed", "user", body.username)
        # Same message for unknown user and wrong password: no account enumeration.
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Invalid username or password.")
    user = found[0]
    ttl = runtime.settings.jwt_expire_minutes
    token = create_access_token(user.id, user.username, user.role, list(user.property_ids), ttl)
    audit(conn, str(user.id), "auth.login", "user", str(user.id))
    return {
        "access_token": token,
        "token_type": "bearer",
        "expires_in": ttl * 60,
        "user": _user_json(user.id, user.username, user.role.value, user.property_ids),
    }


@router.get("/me")
def me(actor: Actor) -> dict:
    return _user_json(actor.sub, actor.username, actor.role.value, actor.property_ids)


def _user_json(user_id: object, username: str, role: str, property_ids: list) -> dict:  # type: ignore[type-arg]
    return {
        "id": str(user_id),
        "username": username,
        "role": role,
        "property_ids": [str(p) for p in property_ids],
    }

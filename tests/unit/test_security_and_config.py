"""Unit tests for configuration, password hashing, JWT, and RBAC tenant isolation."""

import hashlib
from uuid import uuid4

import pytest
from pydantic import ValidationError

from surveillance.config import PROJECT_ROOT, Settings
from surveillance.core import security
from surveillance.core.security import (
    AuthError,
    Role,
    authorize_property_access,
    create_access_token,
    decode_access_token,
    hash_password,
    verify_password,
)
from surveillance.schemas.property import GeoPolygon


def test_password_hash_and_verify() -> None:
    hashed = hash_password("StrongPatrolPass!2026")
    assert hashed.startswith(f"pbkdf2_sha256${security.PBKDF2_ITERATIONS}$")
    assert verify_password("StrongPatrolPass!2026", hashed) is True
    assert verify_password("wrong-password", hashed) is False
    # Empty or malformed input is rejected without raising.
    assert verify_password("", hashed) is False
    assert verify_password("x", "garbage") is False


def test_legacy_password_hashes_still_verify() -> None:
    salt = "a" * 32
    digest = hashlib.pbkdf2_hmac("sha256", b"OldPass!1", salt.encode(), 120_000).hex()
    assert verify_password("OldPass!1", f"pbkdf2_sha256${salt}${digest}") is True


def test_production_requires_strong_jwt_secret() -> None:
    with pytest.raises(ValidationError):
        Settings(app_env="production", _env_file=None)
    Settings(app_env="production", jwt_secret_key="x" * 40, _env_file=None)


def test_settings_resolve_relative_paths_against_project_root() -> None:
    s = Settings(_env_file=None)
    assert s.skills_dir == PROJECT_ROOT / "skills"
    assert s.database_url == f"sqlite:///{(PROJECT_ROOT / 'data' / 'surveillance.db').as_posix()}"


def test_jwt_and_property_tenant_isolation() -> None:
    prop_a = uuid4()
    prop_b = uuid4()
    token = create_access_token(
        user_id=uuid4(),
        username="operator_a",
        role=Role.OPERATOR,
        property_ids=[prop_a],
    )
    actor = decode_access_token(token)
    assert actor.username == "operator_a"
    assert actor.role == Role.OPERATOR

    # Allowed property succeeds
    authorize_property_access(actor, prop_a, required_roles={Role.OPERATOR, Role.ADMIN})

    # Unauthorized property fails
    with pytest.raises(AuthError):
        authorize_property_access(actor, prop_b)

    # Disallowed role fails
    with pytest.raises(AuthError):
        authorize_property_access(actor, prop_a, required_roles={Role.ADMIN})


def test_geopolygon_validation() -> None:
    with pytest.raises(ValueError):
        GeoPolygon(coordinates=[[[0.0, 0.0], [1.0, 0.0]]])

    poly = GeoPolygon(coordinates=[[[0.0, 0.0], [1.0, 0.0], [1.0, 1.0], [0.0, 1.0], [0.0, 0.0]]])
    assert poly.type == "Polygon"

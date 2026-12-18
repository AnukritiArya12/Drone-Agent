"""Shared test configuration."""

from __future__ import annotations

from collections.abc import Iterator

import pytest

from surveillance.core import security


@pytest.fixture(autouse=True)
def fast_password_hashing(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Production uses 600k PBKDF2 iterations; tests only need correctness, not cost.

    The iteration count is stored inside each hash, so verification stays consistent.
    """
    monkeypatch.setattr(security, "PBKDF2_ITERATIONS", 1_000)
    yield

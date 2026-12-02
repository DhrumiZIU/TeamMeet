"""Shared pytest setup: each test module starts with an empty in-process rate-limit store,
so logins made by earlier modules don't push later ones into HTTP 429 when the whole suite runs."""
import pytest

from app.core.security import ratelimit


@pytest.fixture(autouse=True, scope="module")
def _fresh_rate_limits():
    ratelimit.reset()
    yield

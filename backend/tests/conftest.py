# Shared test setup: the hardened auth endpoints now require a signed JWT, so
# every test run needs a JWT_SECRET configured on the settings singleton
# (the app reads app.config.settings at request time). Individual tests may
# override it (with try/finally) but this guarantees a sane default.
#
# Also disable the in-memory rate limiter + auto-ban for the whole suite: all
# TestClient requests share one client IP ("testclient"), so an IP-scope bucket
# (register 5/hr, login 10/min) would exhaust across unrelated tests. The rate
# limiter + IP-ban logic is covered directly by test_security_hardening.py which
# toggles it back on.

import os
import pytest

from app.config import settings
from app.services import security_controls as sc

settings.jwt_secret = os.getenv("TEST_JWT_SECRET", "test-secret-for-uitests")


@pytest.fixture(autouse=True)
def _disable_rate_limiter_for_tests():
    sc.RATE_LIMIT_ENABLED = False
    sc._RATE.clear()
    yield
    sc.RATE_LIMIT_ENABLED = True
    sc._RATE.clear()


@pytest.fixture(autouse=True)
def _isolate_sandbox_registry():
    """Never let the operator's environment decide what the suite tests.

    `SANDBOX_ADMIN_URL` / `SANDBOX_ADMIN_API_TOKEN` switch the AI-sandbox attach from the legacy
    single-service path to the server registry. A developer (or a deploy shell) with those exported
    would otherwise see the legacy tests fail with "choose a sandbox server", which is a property of
    the shell, not of the code. Tests that need the registry set it themselves through monkeypatch.
    """
    from app.config import settings
    saved = (settings.sandbox_admin_url, settings.sandbox_admin_api_token)
    settings.sandbox_admin_url = ""
    settings.sandbox_admin_api_token = ""
    yield
    settings.sandbox_admin_url, settings.sandbox_admin_api_token = saved

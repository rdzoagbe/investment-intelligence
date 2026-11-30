from __future__ import annotations

import pytest


@pytest.fixture(autouse=True)
def isolated_db(tmp_path, monkeypatch):
    """Every test gets its own SQLite file and no external network by default."""
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setenv("AUTH_DB_PATH", str(tmp_path / "test.db"))
    monkeypatch.delenv("SEC_USER_AGENT", raising=False)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.delenv("ASSISTANT_PROVIDER", raising=False)
    monkeypatch.delenv("JOB_TOKEN", raising=False)
    monkeypatch.setenv("MARKET_DATA_MODE", "demo")
    monkeypatch.setenv("FUNDAMENTALS_MODE", "demo")
    monkeypatch.delenv("RENDER", raising=False)
    # The dashboard's fire-and-forget snapshot thread could outlive the test and write to
    # another test's database; tests of that hook enable it explicitly.
    monkeypatch.setenv("DASHBOARD_DAILY_SNAPSHOT", "false")
    monkeypatch.setenv("WARM_CACHES_ON_START", "false")
    monkeypatch.delenv("TIINGO_API_KEY", raising=False)
    monkeypatch.delenv("TIINGO_LICENSE", raising=False)
    monkeypatch.delenv("OWNER_USER_IDS", raising=False)
    for name in ("SMTP_HOST", "SMTP_PORT", "SMTP_USER", "SMTP_PASSWORD", "SMTP_FROM", "PUBLIC_APP_URL", "EMAIL_MAX_PER_DAY"):
        monkeypatch.delenv(name, raising=False)
    from app import fundamentals, history, market_data, ratelimit, tiingo
    tiingo.reset_for_tests()
    from app import emailer
    emailer.reset_for_tests()
    with fundamentals._SEC_CACHE_LOCK:
        fundamentals._SEC_CACHE.clear()
    ratelimit.reset()
    history._CACHE.clear()
    market_data._CACHE.clear()
    market_data._FX_CACHE.clear()
    market_data._HEALTH.update(last_success=None, last_error=None, last_error_at=None, consecutive_failures=0, backoff_until=None)

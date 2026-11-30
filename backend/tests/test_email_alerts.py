from __future__ import annotations

import smtplib

import pytest
from fastapi.testclient import TestClient

from app import db, emailer, monitoring
from app.main import app


class FakeSMTP:
    sent: list = []
    fail = False
    calls: list = []

    def __init__(self, host, port, timeout=None, context=None):
        self.host, self.port, self.tls, self.context = host, port, False, context
        FakeSMTP.calls.append(("connect", host, port, type(self).__name__))
    def __enter__(self): return self
    def __exit__(self, *a): return False
    def starttls(self, context=None): self.tls = True; FakeSMTP.calls.append(("starttls",))
    def login(self, user, password):
        assert self.tls or self.port == 465, "credentials must never be sent without TLS"
        FakeSMTP.calls.append(("login", user))
    def send_message(self, message):
        if FakeSMTP.fail: raise smtplib.SMTPException("boom with secret-pass")
        FakeSMTP.sent.append(message)


class FakeSMTPSSL(FakeSMTP):
    pass


@pytest.fixture(autouse=True)
def smtp(monkeypatch):
    FakeSMTP.sent, FakeSMTP.fail, FakeSMTP.calls = [], False, []
    monkeypatch.setattr(emailer.smtplib, "SMTP", FakeSMTP)
    monkeypatch.setattr(emailer.smtplib, "SMTP_SSL", FakeSMTPSSL)
    monkeypatch.setenv("SMTP_HOST", "smtp.example.com")
    monkeypatch.setenv("SMTP_USER", "resend")
    monkeypatch.setenv("SMTP_PASSWORD", "secret-pass")
    monkeypatch.setenv("SMTP_FROM", "alerts@example.com")
    return FakeSMTP


def register(client, email="owner@example.com"):
    r = client.post("/api/auth/register", json={"name": "Owner", "email": email, "password": "long-enough-1", "accept_terms": True})
    assert r.status_code == 200, r.text
    data = r.json()
    return {"Authorization": f"Bearer {data['access_token']}"}, data["user"]


def code_from_mail():
    body = FakeSMTP.sent[-1].get_content()
    return body.split("code is ")[1][:6]


def opt_in(client, headers):
    assert client.post("/api/me/email-alerts/request", headers=headers).status_code == 200
    r = client.post("/api/me/email-alerts/confirm", headers=headers, json={"code": code_from_mail()})
    assert r.status_code == 200 and r.json()["enabled"] is True


def test_off_by_default_and_unavailable_without_smtp(monkeypatch):
    monkeypatch.delenv("SMTP_HOST")
    client = TestClient(app)
    h, _ = register(client)
    s = client.get("/api/me/email-alerts", headers=h).json()
    assert s["available"] is False and s["enabled"] is False and s["address"] == "o***@example.com"
    assert client.post("/api/me/email-alerts/request", headers=h).status_code == 400
    assert FakeSMTP.sent == []


def test_requires_login():
    client = TestClient(app)
    for method, path in (("get", ""), ("post", "/request"), ("post", "/confirm"), ("post", "/test"), ("delete", "")):
        assert getattr(client, method)("/api/me/email-alerts" + path).status_code == 401


def test_confirmation_flow_sends_code_only_to_account_address_over_tls():
    client = TestClient(app)
    h, user = register(client)
    assert client.post("/api/me/email-alerts/request", headers=h).status_code == 200
    mail = FakeSMTP.sent[-1]
    assert mail["To"] == user["email"] and "alerts@example.com" in mail["From"]
    assert ("starttls",) in FakeSMTP.calls and ("login", "resend") in FakeSMTP.calls
    assert client.get("/api/me/email-alerts", headers=h).json()["enabled"] is False  # not on until confirmed
    wrong = "000000" if code_from_mail() != "000000" else "111111"
    r = client.post("/api/me/email-alerts/confirm", headers=h, json={"code": wrong})
    assert r.status_code == 400 and "not correct" in r.json()["detail"]
    ok = client.post("/api/me/email-alerts/confirm", headers=h, json={"code": code_from_mail()})
    assert ok.status_code == 200 and ok.json()["enabled"] is True


def test_port_465_uses_implicit_ssl(monkeypatch):
    monkeypatch.setenv("SMTP_PORT", "465")
    client = TestClient(app)
    h, _ = register(client)
    client.post("/api/me/email-alerts/request", headers=h)
    assert ("connect", "smtp.example.com", 465, "FakeSMTPSSL") in FakeSMTP.calls and ("starttls",) not in FakeSMTP.calls


def test_code_is_stored_hashed_expires_and_locks_after_wrong_guesses():
    client = TestClient(app)
    h, user = register(client)
    client.post("/api/me/email-alerts/request", headers=h)
    good = code_from_mail()
    row = db.fetch_one("SELECT email_code_hash FROM users WHERE id=?", (user["id"],))
    assert good not in str(row["email_code_hash"])
    wrong = "123456" if good != "123456" else "654321"
    for _ in range(emailer.CODE_MAX_ATTEMPTS):
        assert client.post("/api/me/email-alerts/confirm", headers=h, json={"code": wrong}).status_code == 400
    locked = client.post("/api/me/email-alerts/confirm", headers=h, json={"code": good})
    assert locked.status_code == 400  # even the right code no longer works: ask for a new one
    assert client.get("/api/me/email-alerts", headers=h).json()["enabled"] is False
    client.post("/api/me/email-alerts/request", headers=h)
    db.execute("UPDATE users SET email_code_expires = 1 WHERE id=?", (user["id"],))
    r = client.post("/api/me/email-alerts/confirm", headers=h, json={"code": code_from_mail()})
    assert r.status_code == 400 and "expired" in r.json()["detail"]


def test_bad_code_format_rejected():
    client = TestClient(app)
    h, _ = register(client)
    assert client.post("/api/me/email-alerts/confirm", headers=h, json={"code": "12ab56"}).status_code == 422


def test_request_and_test_emails_are_rate_limited():
    client = TestClient(app)
    h, _ = register(client)
    for _ in range(3):
        assert client.post("/api/me/email-alerts/request", headers=h).status_code == 200
    assert client.post("/api/me/email-alerts/request", headers=h).status_code == 429


def test_send_failure_is_reported_without_secrets_and_clears_the_code():
    client = TestClient(app)
    h, user = register(client)
    FakeSMTP.fail = True
    r = client.post("/api/me/email-alerts/request", headers=h)
    assert r.status_code == 400 and "secret-pass" not in r.text
    assert db.fetch_one("SELECT email_code_hash FROM users WHERE id=?", (user["id"],))["email_code_hash"] is None
    status = client.get("/api/status").json()["email"]
    assert status["configured"] is True and status["last_error"] == "SMTPException" and "secret-pass" not in str(status) and "smtp.example.com" not in str(status)


def test_digest_goes_only_to_opted_in_users_once_per_run(monkeypatch):
    client = TestClient(app)
    h1, u1 = register(client, "one@example.com")
    h2, u2 = register(client, "two@example.com")
    opt_in(client, h1)
    FakeSMTP.sent.clear()
    for uid in (u1["id"], u2["id"]):
        db.execute("INSERT INTO alert_rules (user_id, symbol, kind, threshold, active, created_at) VALUES (?, 'AAPL', 'SCORE_ABOVE', 1, 1, 0)", (uid,))
        db.execute("INSERT INTO alert_rules (user_id, symbol, kind, threshold, active, created_at) VALUES (?, 'MSFT', 'SCORE_ABOVE', 1, 1, 0)", (uid,))
    monkeypatch.setattr(monitoring, "take_snapshot", lambda *a, **k: 0)
    result = monitoring.run_daily_job()
    assert result["alerts_created"] >= 4 and result["emails_sent"] == 1 and result["emails_failed"] == 0
    assert len(FakeSMTP.sent) == 1 and FakeSMTP.sent[0]["To"] == "one@example.com"
    body = FakeSMTP.sent[0].get_content()
    assert "AAPL" in body and "MSFT" in body and "investment advice" in body
    FakeSMTP.sent.clear()
    again = monitoring.run_daily_job()  # cooldown: no new alerts, so no second email
    assert again["emails_sent"] == 0 and FakeSMTP.sent == []


def test_email_failure_never_breaks_the_daily_job(monkeypatch):
    client = TestClient(app)
    h, u = register(client)
    opt_in(client, h)
    db.execute("INSERT INTO alert_rules (user_id, symbol, kind, threshold, active, created_at) VALUES (?, 'AAPL', 'SCORE_ABOVE', 1, 1, 0)", (u["id"],))
    monkeypatch.setattr(monitoring, "take_snapshot", lambda *a, **k: 0)
    FakeSMTP.fail = True
    result = monitoring.run_daily_job()
    assert result["alerts_created"] == 1 and result["emails_sent"] == 0 and result["emails_failed"] == 1


def test_disable_stops_digests_and_daily_cap_applies(monkeypatch):
    client = TestClient(app)
    h, u = register(client)
    opt_in(client, h)
    assert client.delete("/api/me/email-alerts", headers=h).json()["enabled"] is False
    assert emailer.send_digest(int(u["id"]), ["x"]) is False
    monkeypatch.setenv("EMAIL_MAX_PER_DAY", "1")
    emailer.reset_for_tests()
    emailer.send("o@example.com", "s", "b")
    with pytest.raises(emailer.EmailError):
        emailer.send("o@example.com", "s", "b")


def test_header_injection_is_not_possible():
    emailer.send("victim@example.com", "Hello\r\nBcc: attacker@example.com", "body")
    mail = FakeSMTP.sent[-1]
    assert mail["Bcc"] is None and "\n" not in str(mail["Subject"])
    with pytest.raises(emailer.EmailError):
        emailer.send("victim@example.com\r\nBcc: a@example.com", "s", "b")


def test_non_owner_cannot_use_email_alerts_in_private_mode(monkeypatch):
    client = TestClient(app)
    h1, u1 = register(client, "owner2@example.com")
    h2, _ = register(client, "other2@example.com")
    monkeypatch.setenv("OWNER_USER_IDS", str(u1["id"]))
    assert client.get("/api/me/email-alerts", headers=h1).status_code == 200
    assert client.post("/api/me/email-alerts/request", headers=h2).status_code == 403

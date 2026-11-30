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
    connect_exc: BaseException | None = None
    send_exc: BaseException | None = None

    def __init__(self, host, port, timeout=None, context=None):
        if FakeSMTP.connect_exc is not None: raise FakeSMTP.connect_exc
        self.host, self.port, self.tls, self.context = host, port, False, context
        FakeSMTP.calls.append(("connect", host, port, type(self).__name__))
    def __enter__(self): return self
    def __exit__(self, *a): return False
    def starttls(self, context=None): self.tls = True; FakeSMTP.calls.append(("starttls",))
    def login(self, user, password):
        assert self.tls or self.port == 465, "credentials must never be sent without TLS"
        FakeSMTP.calls.append(("login", user))
    def send_message(self, message):
        if FakeSMTP.send_exc is not None: raise FakeSMTP.send_exc
        if FakeSMTP.fail: raise smtplib.SMTPException("boom with secret-pass")
        FakeSMTP.sent.append(message)


class FakeSMTPSSL(FakeSMTP):
    pass


@pytest.fixture(autouse=True)
def smtp(monkeypatch):
    FakeSMTP.sent, FakeSMTP.fail, FakeSMTP.calls = [], False, []
    FakeSMTP.connect_exc = FakeSMTP.send_exc = None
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


def test_disable_stops_digests_and_daily_caps_apply(monkeypatch):
    client = TestClient(app)
    h, u = register(client)
    opt_in(client, h)
    assert client.delete("/api/me/email-alerts", headers=h).json()["enabled"] is False
    db.execute("INSERT INTO alert_events(user_id,rule_id,symbol,message,is_read,created_at) VALUES (?,?,?,?,?,?)", (u["id"], None, "AAPL", "x", 0, 0))
    assert emailer.send_pending_digest(int(u["id"])) == "none"
    monkeypatch.setenv("EMAIL_MAX_PER_DAY", "1")
    emailer.reset_for_tests()
    emailer.send("o@example.com", "s", "b", kind="digest")
    with pytest.raises(emailer.EmailError):
        emailer.send("o@example.com", "s", "b", kind="digest")
    emailer.send("o@example.com", "s", "b", kind="confirm")  # confirmation mails have their own budget


def test_confirmation_spam_cannot_use_up_the_digest_budget(monkeypatch):
    monkeypatch.setenv("EMAIL_MAX_CONFIRM_PER_DAY", "2")
    emailer.send("a@example.com", "s", "b")
    emailer.send("a@example.com", "s", "b")
    with pytest.raises(emailer.EmailError):
        emailer.send("a@example.com", "s", "b")
    emailer.send("a@example.com", "s", "b", kind="digest")  # digests unaffected


def test_failed_send_gives_back_its_own_reservation(monkeypatch):
    monkeypatch.setenv("EMAIL_MAX_PER_DAY", "1")
    FakeSMTP.fail = True
    with pytest.raises(emailer.EmailError):
        emailer.send("a@example.com", "s", "b", kind="digest")
    FakeSMTP.fail = False
    emailer.send("a@example.com", "s", "b", kind="digest")  # the failed attempt did not consume the cap


def make_rule(uid, symbol="AAPL"):
    db.execute("INSERT INTO alert_rules (user_id, symbol, kind, threshold, active, created_at) VALUES (?, ?, 'SCORE_ABOVE', 1, 1, 0)", (uid, symbol))


def test_alerts_created_while_the_app_was_open_are_still_emailed(monkeypatch):
    client = TestClient(app)
    h, u = register(client)
    opt_in(client, h)
    FakeSMTP.sent.clear()
    make_rule(u["id"])
    assert client.get("/api/me/alerts", headers=h).status_code == 200  # the page load creates the event (cooldown starts)
    monkeypatch.setattr(monitoring, "take_snapshot", lambda *a, **k: 0)
    result = monitoring.run_daily_job()  # finds nothing new itself, but must still email the pending event
    assert result["emails_sent"] == 1 and "AAPL" in FakeSMTP.sent[0].get_content()


def test_failed_digest_is_retried_and_old_alerts_are_not_emailed(monkeypatch):
    client = TestClient(app)
    h, u = register(client)
    db.execute("INSERT INTO alert_events(user_id,rule_id,symbol,message,is_read,created_at) VALUES (?,?,?,?,?,?)", (u["id"], None, "OLD", "old alert before opt-in", 0, 0))
    opt_in(client, h)
    FakeSMTP.sent.clear()
    make_rule(u["id"])
    monkeypatch.setattr(monitoring, "take_snapshot", lambda *a, **k: 0)
    FakeSMTP.fail = True
    assert monitoring.run_daily_job()["emails_failed"] == 1
    FakeSMTP.fail = False
    assert monitoring.run_daily_job()["emails_sent"] == 1
    body = FakeSMTP.sent[-1].get_content()
    assert "AAPL" in body and "old alert before opt-in" not in body
    assert monitoring.run_daily_job()["emails_sent"] == 0  # delivered once, not again


def test_hung_email_server_stops_after_three_failures(monkeypatch):
    client = TestClient(app)
    monkeypatch.setattr(monitoring, "take_snapshot", lambda *a, **k: 0)
    for i in range(5):
        h, u = register(client, f"bulk{i}@example.com")
        opt_in(client, h)
        make_rule(u["id"])
    FakeSMTP.fail = True
    emailer.reset_for_tests()
    FakeSMTP.calls.clear()
    result = monitoring.run_daily_job()
    assert result["emails_failed"] == 3 and result["emails_skipped"] == 2


def test_confirmation_mail_requests_are_limited_per_network_address():
    client = TestClient(app)
    codes = 0
    from app.auth import create_user, issue_token
    for i in range(12):
        user, _ = create_user("Bulk", f"ipcheck{i}@example.com", "long-enough-1", terms_accepted_at=1)  # skips the sign-up limiter
        h = {"Authorization": f"Bearer {issue_token(int(user['id']), 0)}"}
        r = client.post("/api/me/email-alerts/request", headers=h)
        codes += r.status_code == 200
        if r.status_code == 429:
            break
    assert codes == emailer.REQUEST_PER_IP[0] and r.status_code == 429


def test_one_click_unsubscribe(monkeypatch):
    monkeypatch.setenv("PUBLIC_API_URL", "https://api.example.com")
    client = TestClient(app)
    h, u = register(client)
    opt_in(client, h)
    FakeSMTP.sent.clear()
    make_rule(u["id"])
    monkeypatch.setattr(monitoring, "take_snapshot", lambda *a, **k: 0)
    assert monitoring.run_daily_job()["emails_sent"] == 1
    mail = FakeSMTP.sent[0]
    url = mail["List-Unsubscribe"].strip("<>")
    assert url.startswith("https://api.example.com/api/email/unsubscribe?u=") and mail["List-Unsubscribe-Post"] == "List-Unsubscribe=One-Click"
    assert url in mail.get_content()
    path = url.replace("https://api.example.com", "")
    assert client.get("/api/me/email-alerts", headers=h).json()["enabled"] is True
    page = client.get(path)  # opening the link (e.g. a mail scanner) must NOT unsubscribe
    assert page.status_code == 200 and "<form" in page.text and client.get("/api/me/email-alerts", headers=h).json()["enabled"] is True
    assert client.post(path.replace("t=", "t=0")).status_code == 200 and "not valid" in client.post(path.replace("t=", "t=0")).text
    assert client.get("/api/me/email-alerts", headers=h).json()["enabled"] is True  # bad token changes nothing
    assert "Done" in client.post(path).text
    assert client.get("/api/me/email-alerts", headers=h).json()["enabled"] is False


def test_unsubscribe_works_on_a_private_site_and_non_owners_can_withdraw(monkeypatch):
    client = TestClient(app)
    h1, u1 = register(client, "own@example.com")
    h2, u2 = register(client, "non@example.com")
    opt_in(client, h2)
    monkeypatch.setenv("OWNER_USER_IDS", str(u1["id"]))
    assert client.get("/api/me/email-alerts", headers=h2).status_code == 403
    assert client.delete("/api/me/email-alerts", headers=h2).status_code == 200  # consent can always be withdrawn
    token = emailer.unsubscribe_token(int(u1["id"]))
    assert client.get(f"/api/email/unsubscribe?u={u1['id']}&t={token}").status_code == 200  # public path
    assert client.delete("/api/me/email-alerts").status_code == 401  # but never without a login


def test_digest_function_never_raises_on_unexpected_errors(monkeypatch):
    client = TestClient(app)
    h, u = register(client)
    opt_in(client, h)
    make_rule(u["id"])
    db.execute("INSERT INTO alert_events(user_id,rule_id,symbol,message,is_read,created_at) VALUES (?,?,?,?,?,?)", (u["id"], None, "AAPL", "x", 0, 0))
    monkeypatch.setattr(emailer, "send", lambda *a, **k: (_ for _ in ()).throw(ValueError("odd")))
    assert emailer.send_pending_digest(int(u["id"])) == "failed"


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


def test_migration_backfills_watermark_for_already_opted_in_users():
    client = TestClient(app)
    h, u = register(client)
    opt_in(client, h)
    for i in range(3):
        db.execute("INSERT INTO alert_events(user_id,rule_id,symbol,message,is_read,created_at) VALUES (?,?,?,?,?,?)", (u["id"], None, "AAPL", f"old {i}", 0, 0))
    newest = db.fetch_one("SELECT MAX(id) AS m FROM alert_events WHERE user_id=?", (u["id"],))["m"]
    with db.connection() as conn:  # simulate a database from before the column existed
        conn.execute("ALTER TABLE users DROP COLUMN email_last_event")
    db._initialised.clear()  # next connection re-runs the migration
    row = db.fetch_one("SELECT email_last_event FROM users WHERE id=?", (u["id"],))
    assert row["email_last_event"] == newest
    FakeSMTP.sent.clear()
    assert emailer.send_pending_digest(int(u["id"])) == "none"  # nothing old is emailed


def test_digest_counts_as_sent_even_if_saving_the_watermark_fails(monkeypatch):
    client = TestClient(app)
    h, u = register(client)
    opt_in(client, h)
    db.execute("INSERT INTO alert_events(user_id,rule_id,symbol,message,is_read,created_at) VALUES (?,?,?,?,?,?)", (u["id"], None, "AAPL", "new", 0, 0))
    real = db.execute
    def flaky(query, params=()):
        if "email_last_event=?" in query: raise RuntimeError("locked")
        return real(query, params)
    monkeypatch.setattr(db, "execute", flaky)
    assert emailer.send_pending_digest(int(u["id"])) == "sent"


def test_errors_explain_the_real_reason_without_leaking_anything():
    secret = "secret-pass"
    cases = [
        (smtplib.SMTPAuthenticationError(535, secret.encode()), "rejected the login"),
        (smtplib.SMTPRecipientsRefused({"a@b.com": (550, secret.encode())}), "refused the sender or recipient"),
        (TimeoutError(secret), "Could not reach the email server"),
    ]
    for exc, expected in cases:
        FakeSMTP.connect_exc, FakeSMTP.send_exc = (exc, None) if isinstance(exc, TimeoutError) else (None, exc)
        with pytest.raises(emailer.EmailError) as caught:
            emailer.send("a@example.com", "s", "b")
        assert expected in caught.value.detail and secret not in caught.value.detail and "a@example.com" not in caught.value.detail
        assert expected not in str(caught.value) and "SMTP_" not in str(caught.value)  # what anyone may see stays generic
        emailer.reset_for_tests()
    assert emailer.health()["last_error"] == "none"


def test_alert_address_override_only_for_owners_of_a_private_site(monkeypatch):
    client = TestClient(app)
    h1, u1 = register(client, "yahoo-owner@example.com")
    h2, u2 = register(client, "other-user@example.com")
    monkeypatch.setenv("EMAIL_ALERTS_TO", "inbox@example.org")
    # Public site: the override is ignored (nobody else's inbox can be targeted or spammed).
    assert client.get("/api/me/email-alerts", headers=h1).json()["address"] == "y***@example.com"
    monkeypatch.setenv("OWNER_USER_IDS", str(u1["id"]))
    assert client.get("/api/me/email-alerts", headers=h1).json()["address"] == "i***@example.org"
    assert emailer.recipient(int(u2["id"]), "other-user@example.com") == "other-user@example.com"  # not an owner
    assert client.post("/api/me/email-alerts/request", headers=h1).status_code == 200
    assert FakeSMTP.sent[-1]["To"] == "inbox@example.org"
    assert client.post("/api/me/email-alerts/confirm", headers=h1, json={"code": code_from_mail()}).status_code == 200
    FakeSMTP.sent.clear()
    db.execute("INSERT INTO alert_events(user_id,rule_id,symbol,message,is_read,created_at) VALUES (?,?,?,?,?,?)", (u1["id"], None, "AAPL", "alert text", 0, 0))
    assert emailer.send_pending_digest(int(u1["id"])) == "sent" and FakeSMTP.sent[0]["To"] == "inbox@example.org"


def test_invalid_override_is_ignored(monkeypatch):
    monkeypatch.setenv("OWNER_USER_IDS", "1")
    monkeypatch.setenv("EMAIL_ALERTS_TO", "not an address\r\nBcc: x@example.com")
    assert emailer.recipient(1, "me@example.com") == "me@example.com"


def test_detailed_hints_only_for_the_owner_of_a_private_site(monkeypatch):
    client = TestClient(app)
    h1, u1 = register(client, "boss@example.com")
    h2, u2 = register(client, "guest@example.com")
    FakeSMTP.connect_exc = TimeoutError("x")
    public = client.post("/api/me/email-alerts/request", headers=h2).json()["detail"]
    assert "SMTP_" not in public and "Render" not in public  # public site: generic message for everyone
    monkeypatch.setenv("OWNER_USER_IDS", str(u1["id"]))
    emailer.reset_for_tests()
    owner = client.post("/api/me/email-alerts/request", headers=h1).json()["detail"]
    assert "SMTP_HOST" in owner and "2587" in owner


def test_confirmation_is_bound_to_the_address_that_received_the_code(monkeypatch):
    client = TestClient(app)
    h, u = register(client, "bound@example.com")
    monkeypatch.setenv("OWNER_USER_IDS", str(u["id"]))
    opt_in(client, h)  # confirmed at the account address
    assert client.get("/api/me/email-alerts", headers=h).json()["enabled"] is True
    monkeypatch.setenv("EMAIL_ALERTS_TO", "elsewhere@example.org")  # destination changes afterwards
    assert client.get("/api/me/email-alerts", headers=h).json()["enabled"] is False  # must confirm again
    FakeSMTP.sent.clear()
    db.execute("INSERT INTO alert_events(user_id,rule_id,symbol,message,is_read,created_at) VALUES (?,?,?,?,?,?)", (u["id"], None, "AAPL", "x", 0, 0))
    assert emailer.send_pending_digest(int(u["id"])) == "none" and FakeSMTP.sent == []
    assert client.post("/api/me/email-alerts/test", headers=h).status_code == 400
    opt_in(client, h)  # new code goes to the new address
    assert FakeSMTP.sent[-1]["To"] == "elsewhere@example.org"
    monkeypatch.delenv("EMAIL_ALERTS_TO")
    assert client.get("/api/me/email-alerts", headers=h).json()["enabled"] is False  # and back again needs a new code

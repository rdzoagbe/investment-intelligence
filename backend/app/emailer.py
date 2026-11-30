"""Alert emails over standard SMTP (works with Resend, Brevo, Gmail app passwords, ...).

Safety rules built in:
  * Opt-in with confirmation: a user only gets alert emails after entering a 6-digit code that
    was sent to their account address. Nobody can sign up with someone else's address and have
    that person emailed.
  * Plain-text only, one digest per user per daily run, a global daily cap (EMAIL_MAX_PER_DAY),
    and a per-user limit on confirmation / test emails.
  * TLS is mandatory (STARTTLS or implicit SSL); credentials come from environment variables
    and never appear in logs, responses or the status page.
  * Messages are built with email.message.EmailMessage, which refuses header injection.

Free Render web services cannot use SMTP ports 25, 465 or 587 (render.com/docs/free); Resend also
accepts 2587 (STARTTLS), which is not blocked. EMAIL_ALERTS_TO (personal deployments only) sends alert
emails to that address instead of each account's own, for example the login address of a provider's
free test sender; it only applies to owner accounts of a private site (OWNER_USER_IDS).

Environment: SMTP_HOST, SMTP_PORT (default 587; 465 means implicit SSL), SMTP_USER, SMTP_PASSWORD,
SMTP_FROM (defaults to SMTP_USER), optional PUBLIC_APP_URL shown in the footer, PUBLIC_API_URL (or
Render's RENDER_EXTERNAL_URL) for the one-click unsubscribe link, EMAIL_MAX_PER_DAY (digests, default 100)
and EMAIL_MAX_CONFIRM_PER_DAY (confirmation / test mails, default 30; kept separate so sign-up spam
can never use up the digest budget).
"""
from __future__ import annotations

import hashlib
import hmac
import logging
import os
import re
import secrets
import smtplib
import ssl
import threading
import time
from email.message import EmailMessage
from email.utils import formataddr

from . import auth, db, ratelimit, tiingo

log = logging.getLogger("investment_intelligence")

CODE_TTL_SECONDS = 15 * 60
CODE_MAX_ATTEMPTS = 5
REQUEST_PER_USER = (3, 60 * 60)   # confirmation codes / test emails
APP_NAME = "Investment Intelligence"
_ADDRESS = re.compile(r"^[^@\s<>\",;]+@[^@\s<>\",;]+\.[^@\s<>\",;]+$")


class EmailError(Exception):
    """Sending failed or email is not available. str(error) is safe to show to anyone; `detail`
    (settings names, hosts' behaviour) is for the site owner only."""

    def __init__(self, message: str, detail: str = "") -> None:
        super().__init__(message)
        self.detail = detail or message


def _bare(sender: str) -> str:
    """The address inside 'Name <addr>', or the value itself."""
    match = re.search(r"<([^<>]+)>\s*$", sender)
    return (match.group(1) if match else sender).strip()


def _config() -> dict[str, object] | None:
    host = os.getenv("SMTP_HOST", "").strip()
    user = os.getenv("SMTP_USER", "").strip()
    password = os.getenv("SMTP_PASSWORD", "")
    sender = os.getenv("SMTP_FROM", "").strip() or user
    if not host or not password or not _ADDRESS.match(_bare(sender)):
        return None
    try:
        port = int(os.getenv("SMTP_PORT", "587"))
    except ValueError:
        return None
    return {"host": host, "port": port, "user": user, "password": password, "sender": sender}


def configured() -> bool:
    return _config() is not None


_LOCK = threading.Lock()
_SENT: dict[str, list[float]] = {"digest": [], "confirm": []}
_HEALTH: dict[str, object] = {"last_success": None, "last_error": None, "last_error_at": None}


def _cap(kind: str) -> int:
    name, default = ("EMAIL_MAX_PER_DAY", 100) if kind == "digest" else ("EMAIL_MAX_CONFIRM_PER_DAY", 30)
    try:
        return max(1, int(os.getenv(name, str(default))))
    except ValueError:
        return default


def health() -> dict[str, object]:
    """Status for the Settings page. Contains no addresses and no secret values."""
    now = time.time()
    fmt = lambda t: time.strftime("%Y-%m-%d %H:%M:%S UTC", time.gmtime(t)) if isinstance(t, (int, float)) else "never"  # noqa: E731
    with _LOCK:
        digests = sum(1 for t in _SENT["digest"] if now - t < 86400)
        confirms = sum(1 for t in _SENT["confirm"] if now - t < 86400)
        h = dict(_HEALTH)
    return {"configured": configured(), "digests_last_day": f"{digests} of {_cap('digest')}", "confirmations_last_day": f"{confirms} of {_cap('confirm')}",
            "last_success": fmt(h["last_success"]), "last_error": h["last_error"] or "none", "last_error_at": fmt(h["last_error_at"])}


def reset_for_tests() -> None:
    with _LOCK:
        _SENT["digest"].clear()
        _SENT["confirm"].clear()
        _HEALTH.update(last_success=None, last_error=None, last_error_at=None)


def _clean(text: str, limit: int = 2000) -> str:
    return re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]", "", text)[:limit]


def _hint(exc: BaseException) -> str:
    """A plain-words reason for the user. Never includes the server's reply, addresses or credentials."""
    if isinstance(exc, smtplib.SMTPAuthenticationError):
        return "The email service rejected the login. Check SMTP_USER and SMTP_PASSWORD."
    if isinstance(exc, (smtplib.SMTPRecipientsRefused, smtplib.SMTPSenderRefused)):
        return ("The email service refused the sender or recipient address. With a provider's free test sender only your own "
                "account address is allowed: set EMAIL_ALERTS_TO to it, or send from a verified domain.")
    if isinstance(exc, (smtplib.SMTPConnectError, smtplib.SMTPServerDisconnected, TimeoutError, ConnectionError, OSError, ssl.SSLError)):
        return ("Could not reach the email server. Check SMTP_HOST and SMTP_PORT. Free Render services block ports 25, 465 and 587 "
                "(Resend also accepts 2587).")
    return "The email could not be sent. Check the server's email settings."


def recipient(user_id: int, account_email: str) -> str:
    """Where this account's alert emails go: its own address, or EMAIL_ALERTS_TO for owners of a private site."""
    override = os.getenv("EMAIL_ALERTS_TO", "").strip()
    if override and _ADDRESS.match(override) and str(user_id) in tiingo.owner_ids():
        return override
    return account_email


def _api_base() -> str:
    base = (os.getenv("PUBLIC_API_URL", "") or os.getenv("RENDER_EXTERNAL_URL", "")).strip().rstrip("/")
    return base if base.startswith("https://") else ""


def _unsub_key() -> bytes:
    return hashlib.sha256(("email-unsubscribe:" + auth.JWT_SECRET).encode()).digest()


def unsubscribe_token(user_id: int) -> str:
    return hmac.new(_unsub_key(), f"unsub:{user_id}".encode(), hashlib.sha256).hexdigest()


def unsubscribe_valid(user_id: int, token: str) -> bool:
    return hmac.compare_digest(unsubscribe_token(user_id), token or "")


def unsubscribe_url(user_id: int) -> str:
    base = _api_base()
    return f"{base}/api/email/unsubscribe?u={user_id}&t={unsubscribe_token(user_id)}" if base else ""


def send(to: str, subject: str, body: str, kind: str = "confirm", unsubscribe: str = "") -> None:
    """Send one plain-text email. Raises EmailError (safe message) on any failure.

    kind "digest" (alert digests) and "confirm" (codes, test mails) have separate daily budgets."""
    cfg = _config()
    if cfg is None:
        raise EmailError("Email is not set up on this server.")
    if not _ADDRESS.match(to or ""):
        raise EmailError("The account email address is not valid.")
    now = time.time()
    with _LOCK:
        sent = _SENT["digest" if kind == "digest" else "confirm"]
        sent[:] = [t for t in sent if now - t < 86400]
        if len(sent) >= _cap(kind):
            raise EmailError("The daily email limit of this server was reached. Try again tomorrow.")
        sent.append(now)
    footer = f"\n\n--\n{APP_NAME} is a research and education tool. Nothing here is investment advice."
    url = os.getenv("PUBLIC_APP_URL", "").strip()
    if url.startswith("https://"):
        footer += f"\nOpen the app: {url}"
    if unsubscribe:
        footer += f"\nStop these emails with one click: {unsubscribe}"
    message = EmailMessage()
    message["Subject"] = _clean(subject, 200).replace("\r", " ").replace("\n", " ")
    sender = str(cfg["sender"])
    message["From"] = sender if "<" in sender else formataddr((APP_NAME, sender))
    message["To"] = to
    if unsubscribe:
        message["List-Unsubscribe"] = f"<{unsubscribe}>"
        message["List-Unsubscribe-Post"] = "List-Unsubscribe=One-Click"
    message.set_content(_clean(body, 8000) + footer)
    context = ssl.create_default_context()
    try:
        if int(cfg["port"]) == 465:  # type: ignore[arg-type]
            client: smtplib.SMTP = smtplib.SMTP_SSL(str(cfg["host"]), 465, timeout=10, context=context)
        else:
            client = smtplib.SMTP(str(cfg["host"]), int(cfg["port"]), timeout=10)  # type: ignore[arg-type]
        with client:
            if int(cfg["port"]) != 465:  # type: ignore[arg-type]
                client.starttls(context=context)  # TLS is mandatory: never send credentials in the clear
            if cfg["user"]:
                client.login(str(cfg["user"]), str(cfg["password"]))
            client.send_message(message)
    except (smtplib.SMTPException, OSError, ssl.SSLError) as exc:
        detail = _hint(exc)
        with _LOCK:
            try:
                sent.remove(now)  # give back THIS call's reservation, not another thread's
            except ValueError:
                pass
            _HEALTH.update(last_error=type(exc).__name__, last_error_at=time.time())
        log.warning("email send failed: %s", type(exc).__name__)
        raise EmailError("The email could not be sent. The site owner can see the reason in the server's email settings.", detail) from exc
    with _LOCK:
        _HEALTH.update(last_success=time.time())


# --- per-user opt-in --------------------------------------------------------------------
def mask(address: str) -> str:
    local, _, domain = address.partition("@")
    return f"{local[:1]}***@{domain}" if local and domain else "***"


def _code_hash(user_id: int, code: str) -> str:
    key = hashlib.sha256(("email-code:" + auth.JWT_SECRET).encode()).digest()
    return hmac.new(key, f"{user_id}:{code}".encode(), hashlib.sha256).hexdigest()


def _opted_in(row: dict, user_id: int, account_email: str) -> bool:
    """Opted in AND the code was confirmed at the address mail goes to now. If the destination changed
    since (e.g. EMAIL_ALERTS_TO was set or removed) a fresh confirmation is needed."""
    if not row.get("email_alerts"):
        return False
    confirmed = str(row.get("email_confirmed_to") or account_email).strip().lower()
    return confirmed == recipient(user_id, account_email).strip().lower()


def status(user: dict) -> dict[str, object]:
    uid = int(user["id"])
    row = db.fetch_one("SELECT email_alerts, email_confirmed_to FROM users WHERE id=?", (uid,)) or {}
    return {"available": configured(), "enabled": _opted_in(row, uid, str(user["email"])), "address": mask(recipient(uid, str(user["email"])))}


REQUEST_PER_IP = (10, 60 * 60)


def request_code(user: dict, ip: str = "") -> None:
    uid = int(user["id"])
    if not configured():
        raise EmailError("Email is not set up on this server yet.")
    ratelimit.enforce(f"email:request:{uid}", *REQUEST_PER_USER, message="Too many email requests. Please try again later.")
    if ip:
        ratelimit.enforce(f"email:ip:{ip}", *REQUEST_PER_IP, message="Too many email requests from this network. Please try again later.")
    code = f"{secrets.randbelow(10**6):06d}"
    db.execute("UPDATE users SET email_code_hash=?, email_code_expires=?, email_code_attempts=0 WHERE id=?",
               (_code_hash(uid, code), int(time.time()) + CODE_TTL_SECONDS, uid))
    try:
        send(recipient(uid, str(user["email"])), f"{APP_NAME}: your confirmation code",
             f"Your confirmation code is {code}\n\nIt is valid for 15 minutes. Enter it in the app to turn on email alerts.\n"
             "If you did not ask for this, ignore this email: no alerts will be sent.")
    except EmailError:
        db.execute("UPDATE users SET email_code_hash=NULL, email_code_expires=NULL, email_code_attempts=0 WHERE id=?", (uid,))
        raise


def confirm(user: dict, code: str) -> None:
    uid = int(user["id"])
    code = (code or "").strip()
    row = db.fetch_one("SELECT email_code_hash, email_code_expires, email_code_attempts FROM users WHERE id=?", (uid,)) or {}
    stored, expires = row.get("email_code_hash"), row.get("email_code_expires")
    if not stored or not expires or int(expires) < time.time():
        raise EmailError("That code has expired. Ask for a new one.")
    # Count the attempt BEFORE comparing, atomically, so parallel guesses cannot exceed the limit.
    counted = db.fetch_one("UPDATE users SET email_code_attempts = email_code_attempts + 1 WHERE id=? AND email_code_attempts < ? RETURNING email_code_attempts",
                           (uid, CODE_MAX_ATTEMPTS))
    if counted is None:
        db.execute("UPDATE users SET email_code_hash=NULL, email_code_expires=NULL WHERE id=?", (uid,))
        raise EmailError("Too many wrong codes. Ask for a new one.")
    if not re.fullmatch(r"\d{6}", code) or not hmac.compare_digest(str(stored), _code_hash(uid, code)):
        raise EmailError("That code is not correct.")
    # Only alerts created from now on are emailed: older ones were never consented to.
    db.execute("UPDATE users SET email_alerts=1, email_confirmed_to=?, email_code_hash=NULL, email_code_expires=NULL, email_code_attempts=0, "
               "email_last_event=(SELECT COALESCE(MAX(id), 0) FROM alert_events WHERE user_id=?) WHERE id=?",
               (recipient(uid, str(user["email"])).strip().lower(), uid, uid))


def disable(user_id: int) -> None:
    db.execute("UPDATE users SET email_alerts=0, email_confirmed_to=NULL, email_code_hash=NULL, email_code_expires=NULL, email_code_attempts=0 WHERE id=?", (user_id,))


def send_test(user: dict) -> None:
    uid = int(user["id"])
    if not status(user)["enabled"]:
        raise EmailError("Turn on email alerts first.")
    ratelimit.enforce(f"email:request:{uid}", *REQUEST_PER_USER, message="Too many email requests. Please try again later.")
    send(recipient(uid, str(user["email"])), f"{APP_NAME}: test alert", "This is a test. Email alerts are working. You will receive one digest after each daily scan when an alert fires.")


def send_pending_digest(user_id: int) -> str:
    """Email every alert not yet emailed to an opted-in user, as ONE digest. Never raises.

    Returns "sent", "none" (nothing pending / not opted in) or "failed". The per-user watermark
    only moves after a successful send, so a failed digest is retried by the next run, and alerts
    created while the user had the app open (not by the daily job) are included too."""
    try:
        if not configured():
            return "none"
        row = db.fetch_one("SELECT email, email_alerts, email_confirmed_to, email_last_event FROM users WHERE id=?", (user_id,))
        if not row or not _opted_in(row, user_id, str(row["email"])):
            return "none"
        events = db.fetch_all("SELECT id, message FROM alert_events WHERE user_id=? AND id>? ORDER BY id", (user_id, int(row.get("email_last_event") or 0)))
        if not events:
            return "none"
        lines = "\n".join(f"- {_clean(str(e['message']), 500)}" for e in events[:20])
        extra = f"\n(and {len(events) - 20} more in the app)" if len(events) > 20 else ""
        n = len(events)
        send(recipient(user_id, str(row["email"])), f"{APP_NAME}: {n} alert{'s' if n != 1 else ''}",
             f"New alerts:\n\n{lines}{extra}\n\nTurn email alerts off any time under Alerts > Email alerts, or with the link below.",
             kind="digest", unsubscribe=unsubscribe_url(user_id))
        try:
            db.execute("UPDATE users SET email_last_event=? WHERE id=?", (int(events[-1]["id"]), user_id))
        except Exception as exc:  # noqa: BLE001 - the email WAS sent; at worst the next run repeats it
            log.warning("digest watermark not saved: %s", type(exc).__name__)
        return "sent"
    except Exception as exc:  # noqa: BLE001 - email must never break the daily job
        if not isinstance(exc, EmailError):
            log.warning("digest failed: %s", type(exc).__name__)
        return "failed"

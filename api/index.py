import os
import re
import ssl
import json
import hmac
import html
import time
import uuid
import smtplib
import random
import threading
import urllib.request
import urllib.error
from pathlib import Path
from datetime import datetime, timezone, timedelta
from email.message import EmailMessage
from email.utils import formataddr, make_msgid, formatdate
from concurrent.futures import ThreadPoolExecutor, as_completed

from flask import (
    Flask,
    request,
    render_template,
    redirect,
    url_for,
    jsonify,
    session,
    Response,
    stream_with_context,
)

try:
    import bleach
except ImportError:  # pragma: no cover
    bleach = None

BASE_DIR = Path(__file__).resolve().parent.parent
app = Flask(
    __name__,
    template_folder=str(BASE_DIR / "templates"),
    static_folder=str(BASE_DIR / "static"),
    static_url_path="/static",
)

handler = app
application = app

SESSION_SECRET = os.environ.get("SESSION_SECRET", "").strip()
LOGIN_PASSWORD = os.environ.get("LOGIN_PASSWORD", "").strip()
RESEND_API_KEY = os.environ.get("RESEND_API_KEY", "").strip()
FROM_EMAIL = os.environ.get("FROM_EMAIL", "").strip()

if len(SESSION_SECRET) < 32:
    raise RuntimeError("Set SESSION_SECRET in Vercel to at least 32 characters.")
if not LOGIN_PASSWORD:
    raise RuntimeError("Set LOGIN_PASSWORD in Vercel.")

IS_VERCEL = bool(os.environ.get("VERCEL"))
IS_HTTPS_DEFAULT = os.environ.get("FLASK_ENV") == "production" or IS_VERCEL

app.secret_key = SESSION_SECRET
app.config.update(
    SESSION_COOKIE_SECURE=IS_HTTPS_DEFAULT,
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    PERMANENT_SESSION_LIFETIME=timedelta(hours=12),
    MAX_CONTENT_LENGTH=1_000_000,
)

SMTP_HOST = "smtp.gmail.com"
SMTP_PORT = 465
SMTP_TIMEOUT = 25
RESEND_ENDPOINT = "https://api.resend.com/emails"
MAX_RECIPIENTS = 25
MAX_WORKERS = 2

EMAIL_RE = re.compile(
    r"^[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+$"
)
SPINTAX_RE = re.compile(r"\{([^{}]+)\}")
DANGEROUS_TAG_RE = re.compile(
    r"(?is)<\s*(script|iframe|object|embed|form|input|button|textarea|select|meta|link|base)[^>]*>.*?<\s*/\s*\1\s*>|<\s*(script|iframe|object|embed|form|input|button|textarea|select|meta|link|base)[^>]*/?\s*>"
)
EVENT_ATTR_RE = re.compile(r"""(?i)\s+on[a-z]+\s*=\s*(?:"[^"]*"|'[^']*'|[^\s>]+)""")
JS_URI_RE = re.compile(r"""(?i)(href|src)\s*=\s*["']?\s*javascript:[^"'>\s]*["']?""")

ALLOWED_HTML_TAGS = [
    "p",
    "br",
    "strong",
    "b",
    "em",
    "i",
    "u",
    "ul",
    "ol",
    "li",
    "a",
    "span",
    "div",
    "h1",
    "h2",
    "h3",
    "h4",
    "blockquote",
]
ALLOWED_HTML_ATTRS = {
    "a": ["href", "title", "target", "rel"],
    "span": ["style"],
    "p": ["style"],
    "div": ["style"],
}

_login_lock = threading.Lock()
_login_failures: dict[str, list[float]] = {}
MAX_LOGIN_ATTEMPTS = 8
LOGIN_WINDOW_SECONDS = 300


def _client_ip() -> str:
    forwarded = request.headers.get("X-Forwarded-For", "")
    if forwarded:
        return forwarded.split(",")[0].strip()[:64]
    return (request.remote_addr or "unknown")[:64]


def _is_login_rate_limited(ip: str) -> bool:
    now = time.time()
    with _login_lock:
        attempts = [t for t in _login_failures.get(ip, []) if now - t < LOGIN_WINDOW_SECONDS]
        _login_failures[ip] = attempts
        return len(attempts) >= MAX_LOGIN_ATTEMPTS


def _record_login_failure(ip: str) -> None:
    now = time.time()
    with _login_lock:
        attempts = [t for t in _login_failures.get(ip, []) if now - t < LOGIN_WINDOW_SECONDS]
        attempts.append(now)
        _login_failures[ip] = attempts


def _clear_login_failures(ip: str) -> None:
    with _login_lock:
        _login_failures.pop(ip, None)


def clean(v, limit=250):
    return str(v or "").replace("\r", " ").replace("\n", " ").strip()[:limit]


def valid_email(v):
    return isinstance(v, str) and len(v.strip()) <= 254 and bool(EMAIL_RE.fullmatch(v.strip()))


def logged_in():
    return session.get("authenticated") is True


def error(msg, status=400):
    return jsonify({"success": False, "message": msg}), status


def event_line(d):
    return json.dumps(d, ensure_ascii=False) + "\n"


def generate_ref_code():
    date_part = datetime.now(timezone.utc).strftime("%Y%m%d")
    rand_part = uuid.uuid4().hex[:6].upper()
    return f"REF-{date_part}-{rand_part}"


def sanitize_html(raw_html: str) -> str:
    text = str(raw_html or "")
    if bleach is not None:
        return bleach.clean(
            text,
            tags=ALLOWED_HTML_TAGS,
            attributes=ALLOWED_HTML_ATTRS,
            protocols=["http", "https", "mailto"],
            strip=True,
        ).strip()
    cleaned = DANGEROUS_TAG_RE.sub("", text)
    cleaned = EVENT_ATTR_RE.sub("", cleaned)
    cleaned = JS_URI_RE.sub(r'\1="#"', cleaned)
    return cleaned.strip()


def html_to_text(v: str) -> str:
    sanitized = sanitize_html(v)
    with_breaks = re.sub(r"(?i)<\s*br\s*/?\s*>", "\n", sanitized)
    with_blocks = re.sub(r"(?i)</\s*(p|div|li|h[1-4]|blockquote)\s*>", "\n", with_breaks)
    if bleach is not None:
        plain = bleach.clean(with_blocks, tags=[], attributes={}, strip=True)
    else:
        plain = re.sub(r"<[^>]*>", " ", with_blocks)
    unescaped = html.unescape(plain)
    collapsed_spaces = re.sub(r"[ \t]+", " ", unescaped)
    return re.sub(r"\n{3,}", "\n\n", collapsed_spaces).strip()


def apply_spintax(text: str) -> str:
    result = str(text or "")
    for _ in range(40):
        match = SPINTAX_RE.search(result)
        if not match:
            break
        choices = [c.strip() for c in match.group(1).split("|") if c.strip() != ""]
        picked = random.choice(choices) if choices else ""
        result = result[: match.start()] + picked + result[match.end() :]
    return result.replace("{", "").replace("}", "")


def normalize_recipient(item):
    if isinstance(item, str):
        item = {"email": item}
    if not isinstance(item, dict):
        return None
    addr = str(item.get("email", "")).strip().lower()
    if not valid_email(addr):
        return None
    local_part, _, _ = addr.partition("@")
    out = {
        "email": addr,
        "ref_code": generate_ref_code(),
    }
    for k in ("name", "hi", "hello", "thanks"):
        out[k] = clean(item.get(k, ""), 150)
    if not out["name"]:
        out["name"] = local_part
    if not out["hi"]:
        out["hi"] = "Hi"
    if not out["hello"]:
        out["hello"] = "Hello"
    if not out["thanks"]:
        out["thanks"] = "Thanks"
    return out


def personalize(v, r, is_html=False):
    res = apply_spintax(str(v or ""))
    for k in ("hi", "hello", "thanks", "name", "email", "ref_code"):
        val = r.get(k, "")
        if is_html and k in ("name", "hi", "hello", "thanks", "email", "ref_code"):
            val = html.escape(val)
        res = res.replace("{{" + k + "}}", val)
    return sanitize_html(res) if is_html else res


def append_ref_footer(body, is_html, ref_code, raw_template):
    safe_ref = html.escape(ref_code)
    if "{{ref_code}}" in str(raw_template or ""):
        return sanitize_html(body) if is_html else body
    if is_html:
        footer = (
            '<div style="margin-top:16px;padding-top:8px;border-top:1px solid #e5e7eb;'
            f'color:#666666;font-size:12px;">Ref: {safe_ref}</div>'
        )
        return sanitize_html(f"{body}\n{footer}")
    return f"{body.rstrip()}\n\n---\nRef: {ref_code}"


def send_via_resend(to_email, sender_name, subject, body, is_html, r):
    rendered_subject = clean(personalize(subject, r, is_html=False), 250)
    rendered_body = append_ref_footer(
        personalize(body, r, is_html=is_html),
        is_html,
        r["ref_code"],
        body,
    )
    payload = {
        "from": f"{clean(sender_name, 100)} <{FROM_EMAIL}>",
        "to": [to_email],
        "reply_to": FROM_EMAIL,
        "subject": rendered_subject,
        "text": html_to_text(rendered_body) if is_html else rendered_body,
    }
    if is_html:
        payload["html"] = rendered_body
    req = urllib.request.Request(
        RESEND_ENDPOINT,
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Authorization": f"Bearer {RESEND_API_KEY}",
            "Content-Type": "application/json",
            "User-Agent": "SecureMailConsole/1.0",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"Resend delivery failed (HTTP {e.code}).")
    except urllib.error.URLError:
        raise RuntimeError("Network error while connecting to Resend API.")


def send_via_gmail(gmail, password, sender_name, subject, body, is_html, r):
    time.sleep(random.uniform(0.4, 0.9))
    gmail_clean = gmail.strip().lower()
    _, _, domain_part = gmail_clean.partition("@")
    domain = domain_part or "gmail.com"
    clean_pass = re.sub(r"\s+", "", str(password or ""))

    msg = EmailMessage()
    msg["Subject"] = clean(personalize(subject, r, is_html=False), 250)
    msg["From"] = formataddr((clean(sender_name, 200), gmail_clean))
    msg["To"] = r["email"]
    msg["Reply-To"] = gmail_clean
    msg["Date"] = formatdate(localtime=True)
    msg["Message-ID"] = make_msgid(domain=domain)
    msg["X-Entity-Ref-ID"] = r["ref_code"]

    content = append_ref_footer(
        personalize(body, r, is_html=is_html),
        is_html,
        r["ref_code"],
        body,
    )
    if is_html:
        msg.set_content(html_to_text(content) or "Please view in an HTML-capable email client.")
        msg.add_alternative(content, subtype="html")
    else:
        msg.set_content(content)

    ctx = ssl.create_default_context()
    with smtplib.SMTP_SSL(SMTP_HOST, SMTP_PORT, context=ctx, timeout=SMTP_TIMEOUT) as smtp:
        smtp.ehlo()
        smtp.login(gmail_clean, clean_pass)
        refused = smtp.send_message(msg, from_addr=gmail_clean, to_addrs=[r["email"]])
        if refused:
            raise smtplib.SMTPRecipientsRefused(refused)
    return True


@app.after_request
def add_security_headers(resp):
    resp.headers.setdefault("X-Content-Type-Options", "nosniff")
    resp.headers.setdefault("X-Frame-Options", "DENY")
    resp.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    return resp


@app.errorhandler(404)
def not_found(e):
    if request.path.startswith("/send-batch") or request.path.startswith("/health"):
        return jsonify({"success": False, "message": "Not found"}), 404
    return redirect(url_for("home"))


@app.errorhandler(413)
def payload_too_large(e):
    return jsonify({"success": False, "message": "Request payload is too large."}), 413


@app.errorhandler(500)
def server_error(e):
    if request.path.startswith("/send-batch") or request.path.startswith("/health"):
        return jsonify({"success": False, "message": "Server error, please try again."}), 500
    return render_template("login.html", error="Something went wrong. Please login again."), 500


@app.route("/login", methods=["GET", "POST"])
def login():
    if logged_in():
        return redirect(url_for("home"))
    if request.method == "GET":
        return render_template("login.html", error=None)

    ip = _client_ip()
    if _is_login_rate_limited(ip):
        return render_template("login.html", error="Too many failed attempts. Wait a few minutes."), 429

    submitted_pw = str(request.form.get("password", ""))
    if not hmac.compare_digest(submitted_pw, LOGIN_PASSWORD):
        _record_login_failure(ip)
        return render_template("login.html", error="Incorrect password."), 401

    _clear_login_failures(ip)
    session.clear()
    session.permanent = True
    session["authenticated"] = True
    return redirect(url_for("home"))


@app.route("/logout", methods=["GET", "POST"])
def logout():
    session.clear()
    return redirect(url_for("login"))


@app.route("/")
def home():
    if not logged_in():
        return redirect(url_for("login"))
    return render_template("index.html")


@app.route("/health")
def health():
    mode = "Resend" if (RESEND_API_KEY and FROM_EMAIL) else "Gmail SMTP"
    return jsonify(
        {
            "status": "ok",
            "mode": mode,
            "max_recipients": MAX_RECIPIENTS,
            "workers": MAX_WORKERS,
        }
    )


@app.route("/favicon.ico")
def favicon():
    return Response("", status=204)


@app.route("/sw.js")
def sw():
    return Response("", mimetype="application/javascript")


@app.route("/send-batch", methods=["POST"])
def send_batch():
    if not logged_in():
        return jsonify({"success": False, "message": "Please log in again.", "login_required": True}), 401

    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return error("Invalid JSON request.")

    sender_name = clean(data.get("sender_name", ""))
    gmail = clean(data.get("gmail", ""), 254).lower()
    password = str(data.get("password", "")).strip()
    subject = clean(data.get("subject", ""), 250)
    body = str(data.get("body", "")).strip()
    is_html = bool(data.get("is_html", False))
    consent = bool(data.get("consent", False))
    raw_recipients = data.get("recipients", [])

    use_resend = bool(RESEND_API_KEY and FROM_EMAIL)

    if not consent:
        return error("Please confirm recipient consent before sending.")
    if not sender_name:
        return error("Sender name is required.")
    if not subject or not body:
        return error("Subject and message body are required.")
    if not use_resend and (not valid_email(gmail) or not gmail.endswith("@gmail.com") or not password):
        return error("Enter valid @gmail.com and App Password, or setup Resend in Vercel.")
    if len(body) > 100_000:
        return error("Email body is too large.")
    if not isinstance(raw_recipients, list):
        return error("Recipients must be a list.")

    recipients, seen, invalid = [], set(), 0
    for item in raw_recipients:
        r = normalize_recipient(item)
        if not r:
            invalid += 1
        elif r["email"] not in seen:
            seen.add(r["email"])
            recipients.append(r)

    if not recipients:
        return error("No valid recipients found.")
    if len(recipients) > MAX_RECIPIENTS:
        return error(f"Maximum {MAX_RECIPIENTS} unique recipients per batch.")

    @stream_with_context
    def generate():
        lock = threading.Lock()
        total = len(recipients)
        state = {"sent": 0, "failed": 0}

        yield event_line(
            {
                "type": "start",
                "total": total,
                "sent": 0,
                "failed": 0,
                "remaining": total,
                "invalid_skipped": invalid,
            }
        )
        try:
            with ThreadPoolExecutor(max_workers=min(MAX_WORKERS, total)) as pool:
                if use_resend:
                    jobs = {
                        pool.submit(
                            send_via_resend,
                            r["email"],
                            sender_name,
                            subject,
                            body,
                            is_html,
                            r,
                        ): r
                        for r in recipients
                    }
                else:
                    jobs = {
                        pool.submit(
                            send_via_gmail,
                            gmail,
                            password,
                            sender_name,
                            subject,
                            body,
                            is_html,
                            r,
                        ): r
                        for r in recipients
                    }

                for future in as_completed(jobs):
                    r = jobs[future]
                    try:
                        future.result()
                        with lock:
                            state["sent"] += 1
                            sent_now = state["sent"]
                            failed_now = state["failed"]
                        item = {
                            "type": "progress",
                            "recipient": r["email"],
                            "ref_code": r["ref_code"],
                            "result": "sent",
                        }
                    except Exception as exc:
                        with lock:
                            state["failed"] += 1
                            sent_now = state["sent"]
                            failed_now = state["failed"]
                        item = {
                            "type": "progress",
                            "recipient": r["email"],
                            "ref_code": r["ref_code"],
                            "result": "failed",
                            "error": clean(str(exc), 200) or "Delivery failed.",
                        }

                    item.update(
                        {
                            "total": total,
                            "sent": sent_now,
                            "failed": failed_now,
                            "remaining": max(0, total - sent_now - failed_now),
                        }
                    )
                    yield event_line(item)
        except Exception:
            yield event_line({"type": "error", "message": "Batch processing error occurred."})
            return

        yield event_line(
            {
                "type": "complete",
                "success": state["failed"] == 0,
                "message": "Batch sending finished.",
                "total": total,
                "sent": state["sent"],
                "failed": state["failed"],
                "remaining": 0,
            }
        )

    resp = Response(generate(), content_type="application/x-ndjson; charset=utf-8")
    resp.headers["Cache-Control"] = "no-store, no-cache, no-transform"
    resp.headers["X-Content-Type-Options"] = "nosniff"
    resp.headers["X-Accel-Buffering"] = "no"
    return resp


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=5000, debug=False)

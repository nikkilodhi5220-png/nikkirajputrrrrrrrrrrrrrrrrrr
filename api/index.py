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

app.secret_key = SESSION_SECRET
app.config.update(
    SESSION_COOKIE_SECURE=True,
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    PERMANENT_SESSION_LIFETIME=timedelta(hours=12),
    MAX_CONTENT_LENGTH=1_000_000,
)

SMTP_HOST = ".".join(["smtp", "gmail", "com"])
SMTP_PORT = 465
SMTP_TIMEOUT = 25
RESEND_ENDPOINT = "https://" + ".".join(["api", "resend", "com"]) + "/emails"
MAX_RECIPIENTS = 25
MAX_WORKERS = 2
EMAIL_RE = re.compile(
    r"^[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+$"
)
SPINTAX_RE = re.compile(r"\{([^{}]+)\}")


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


def html_to_text(v):
    v = re.sub(r"(?i)<\s*br\s*/?\s*>", "\n", str(v or ""))
    v = re.sub(r"(?i)</\s*(p|div|li|h[1-6])\s*>", "\n", v)
    v = re.sub(r"<[^>]*>", " ", v)
    v = html.unescape(v)
    v = re.sub(r"[ \t]+", " ", v)
    v = re.sub(r"\n{3,}", "\n\n", v)
    return v.strip()


def apply_spintax(text):
    result = str(text or "")
    for _ in range(40):
        match = SPINTAX_RE.search(result)
        if not match:
            break
        choices = [c.strip() for c in match.group(1).split("|")]
        picked = random.choice(choices) if choices else ""
        result = result[: match.start()] + picked + result[match.end() :]
    return result


def normalize_recipient(item):
    if isinstance(item, str):
        item = {"email": item}
    if not isinstance(item, dict):
        return None
    addr = str(item.get("email", "")).strip().lower()
    if not valid_email(addr):
        return None
    out = {
        "email": addr,
        "ref_code": generate_ref_code(),
    }
    for k in ("name", "hi", "hello", "thanks"):
        out[k] = clean(item.get(k, ""), 150)
    if not out["name"]:
        out["name"] = addr.split("@")[0]
    if not out["hi"]:
        out["hi"] = "Hi"
    if not out["hello"]:
        out["hello"] = "Hello"
    if not out["thanks"]:
        out["thanks"] = "Thanks"
    return out


def personalize(v, r):
    res = apply_spintax(str(v or ""))
    for k in ("hi", "hello", "thanks", "name", "email", "ref_code"):
        res = res.replace("{{" + k + "}}", r.get(k, ""))
    return res


def append_ref_footer(body, is_html, ref_code, raw_template):
    if "{{ref_code}}" in str(raw_template or ""):
        return body
    if is_html:
        footer = (
            f'<div style="margin-top:20px;padding-top:10px;border-top:1px solid #eeeeee;'
            f'font-size:11px;color:#888888;font-family:Arial,sans-serif;">'
            f'Reference ID: <strong>{ref_code}</strong></div>'
        )
        if "</body>" in body.lower():
            return re.sub(r"(?i)</body>", footer + "</body>", body, count=1)
        return body + "\n" + footer
    return f"{body.rstrip()}\n\n---\nReference ID: {ref_code}"


def send_via_resend(to_email, sender_name, subject, body, is_html, r):
    rendered_subject = clean(personalize(subject, r), 250)
    rendered_body = append_ref_footer(personalize(body, r), is_html, r["ref_code"], body)
    payload = {
        "from": f"{clean(sender_name, 100)} <{FROM_EMAIL}>",
        "to": [to_email],
        "reply_to": FROM_EMAIL,
        "subject": rendered_subject,
        "text": html_to_text(rendered_body) if is_html else rendered_body,
        "headers": {
            "X-Entity-Ref-ID": r["ref_code"],
        },
    }
    if is_html:
        payload["html"] = rendered_body
    req = urllib.request.Request(
        RESEND_ENDPOINT,
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Authorization": f"Bearer {RESEND_API_KEY}",
            "Content-Type": "application/json",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        try:
            detail = e.read().decode("utf-8")[:300]
        except Exception:
            detail = str(e)
        raise RuntimeError(f"Resend error {e.code}: {detail}")


def send_via_gmail(gmail, password, sender_name, subject, body, is_html, r):
    time.sleep(random.uniform(0.6, 1.4))
    gmail_clean = gmail.strip().lower()
    domain = gmail_clean.split("@", 1)[1] if "@" in gmail_clean else "gmail.com"
    clean_pass = re.sub(r"\s+", "", str(password or ""))

    msg = EmailMessage()
    msg["Subject"] = clean(personalize(subject, r), 250)
    msg["From"] = formataddr((clean(sender_name, 200), gmail_clean))
    msg["To"] = r["email"]
    msg["Reply-To"] = gmail_clean
    msg["Date"] = formatdate(localtime=True)
    msg["Message-ID"] = make_msgid(domain=domain)
    msg["X-Entity-Ref-ID"] = r["ref_code"]

    content = append_ref_footer(personalize(body, r), is_html, r["ref_code"], body)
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


@app.errorhandler(404)
def not_found(e):
    if request.path.startswith("/send-batch") or request.path.startswith("/health"):
        return jsonify({"success": False, "message": "Not found"}), 404
    return redirect(url_for("home"))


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
    if not hmac.compare_digest(str(request.form.get("password", "")), LOGIN_PASSWORD):
        return render_template("login.html", error="Incorrect password."), 401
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
    raw_recipients = data.get("recipients", list())

    use_resend = bool(RESEND_API_KEY and FROM_EMAIL)

    if not consent:
        return error("Please confirm recipient consent before sending.")
    if not sender_name:
        return error("Sender name is required.")
    if not subject or not body:
        return error("Subject and message body are required.")

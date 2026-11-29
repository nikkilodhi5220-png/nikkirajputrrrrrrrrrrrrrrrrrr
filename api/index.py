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
from datetime import timedelta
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

SMTP_HOST = "smtp.gmail.com"
SMTP_PORT = 465
SMTP_TIMEOUT = 25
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


def generate_ref_code(prefix="REF"):
    safe_prefix = re.sub(r"[^A-Za-z0-9-]", "", clean(prefix, 20)) or "REF"
    return f"{safe_prefix}-{uuid.uuid4().hex[:8].upper()}"


def normalize_recipient(item, ref_prefix="REF"):
    if isinstance(item, str):
        item = {"email": item}
    if not isinstance(item, dict):
        return None
    addr = str(item.get("email", "")).strip().lower()
    if not valid_email(addr):
        return None
    out = {"email": addr}
    for k in ("name", "hi", "hello", "thanks", "ref_code"):
        out[k] = clean(item.get(k, ""), 150)
    if not out["name"]:
        out["name"] = addr.split("@")[0]
    if not out["hi"]:
        out["hi"] = "Hi"
    if not out["hello"]:
        out["hello"] = "Hello"
    if not out["thanks"]:
        out["thanks"] = "Thanks"
    if not out["ref_code"]:
        out["ref_code"] = generate_ref_code(ref_prefix)
    return out


def personalize(v, r):
    res = apply_spintax(str(v or ""))
    for k in ("hi", "hello", "thanks", "name", "email", "ref_code"):
        res = res.replace("{{" + k + "}}", r.get(k, ""))
    return res


def send_via_resend(to_email, sender_name, subject, body, is_html, r):
    rendered_subject = clean(personalize(subject, r), 250)
    rendered_body = personalize(body, r)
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
        "https://api.resend.com/emails",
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
    time.sleep(random.uniform(0.3, 0.8))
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

    content = personalize(body, r)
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
    password = str(data.get("app_password", "")).strip()
    subject = clean(data.get("subject", ""), 250)
    body = str(data.get("body", ""))
    is_html = data.get("is_html") is True
    ref_prefix = clean(data.get("ref_prefix", "REF"), 20) or "REF"
    incoming = data.get("recipients", [])
    use_resend = bool(RESEND_API_KEY and FROM_EMAIL)

    if not sender_name or not subject or not body.strip():
        return error("Sender name, subject and body are required.")
    if not use_resend and (not valid_email(gmail) or not gmail.endswith("@gmail.com") or not password):
        return error("Enter valid @gmail.com and App Password, or setup Resend in Vercel.")
    if len(body) > 100_000:
        return error("Email body is too large.")
    if not isinstance(incoming, list):
        return error("Recipients must be a list.")
    if data.get("consent_confirmed") is not True:
        return error("Confirm recipients have permission to receive this email.")

    recipients, seen, invalid = [], set(), 0
    for item in incoming:
        r = normalize_recipient(item, ref_prefix=ref_prefix)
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
        total, sent, failed = len(recipients), 0, 0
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
                        sent += 1
                        item = {
                            "type": "progress",
                            "recipient": r["email"],
                            "ref_code": r["ref_code"],
                            "result": "sent",
                        }
                    except Exception as exc:
                        failed += 1
                        item = {
                            "type": "progress",
                            "recipient": r["email"],
                            "ref_code": r["ref_code"],
                            "result": "failed",
                            "error": str(exc)[:250],
                        }
                    item.update(
                        {
                            "total": total,
                            "sent": sent,
                            "failed": failed,
                            "remaining": total - sent - failed,
                        }
                    )
                    yield event_line(item)
        except Exception as exc:
            yield event_line({"type": "error", "message": f"Error: {str(exc)[:250]}"})
            return

        yield event_line(
            {
                "type": "complete",
                "success": failed == 0,
                "message": "Batch sending finished.",
                "total": total,
                "sent": sent,
                "failed": failed,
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

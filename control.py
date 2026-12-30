
import os
import re
import secrets
import threading
from datetime import datetime
from functools import wraps
from urllib.parse import urlparse

from flask import (
    Flask, request, redirect, url_for, session,
    render_template_string, jsonify
)
from playwright.sync_api import sync_playwright


# ==================================================
# CONFIGURATION
# ==================================================

APP_HOST = "0.0.0.0"
APP_PORT = int(os.environ.get("PORT", "5000"))

STAGING_HOST = "corpus.swecha.org"
LOGIN_URL = "https://corpus.swecha.org/login"
PROOFREADING_URL = (
    "https://corpus.swecha.org/tools/audio-proofreading"
)

CONTROL_USERNAME = os.environ.get("CONTROL_USERNAME", "")
CONTROL_PASSWORD = os.environ.get("CONTROL_PASSWORD", "")
FLASK_SECRET_KEY = os.environ.get("FLASK_SECRET_KEY", "")

SWECHA_PHONE = os.environ.get("SWECHA_PHONE", "")
SWECHA_PASSWORD = os.environ.get("SWECHA_PASSWORD", "")

TEST_DECISIONS = ["yes", "no", "yes", "no", "yes"]

CHECK_INTERVAL = 5
LOGIN_WAIT_SECONDS = 5
PAGE_RENDER_WAIT_SECONDS = 5
BATCH_LOAD_WAIT_SECONDS = 8


# ==================================================
# FLASK APP
# ==================================================

app = Flask(__name__)

if not FLASK_SECRET_KEY:
    raise RuntimeError("FLASK_SECRET_KEY is missing.")

app.secret_key = FLASK_SECRET_KEY

app.config.update(
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SECURE=True,
    SESSION_COOKIE_SAMESITE="Lax",
)

state_lock = threading.Lock()
worker_thread = None
stop_event = threading.Event()

state = {
    "running": False,
    "browser": "Stopped",
    "error": "",
    "current_url": "",
    "page_title": "",
    "yes_count": 0,
    "no_count": 0,
    "pairs": 0,
    "actioned_count": 0,
    "submission_status": "Not submitted",
    "last_check": "",
    "logs": [],
}


# ==================================================
# LOGGING
# ==================================================

def add_log(message, level="INFO"):
    timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    line = f"[{timestamp}] [{level}] {message}"

    with state_lock:
        state["logs"].append(line)
        state["logs"] = state["logs"][-300:]

    print(line, flush=True)


def update_state(**kwargs):
    with state_lock:
        state.update(kwargs)


def get_state():
    with state_lock:
        return dict(state)


# ==================================================
# STRICT STAGING HOST PROTECTION
# ==================================================

def check_staging_url(url):
    parsed = urlparse(url)

    if parsed.scheme != "https":
        raise RuntimeError("Blocked navigation: HTTPS required.")

    if parsed.hostname != STAGING_HOST:
        raise RuntimeError(
            f"Blocked unauthorized host: {parsed.hostname}"
        )


def install_host_guard(context):
    def guard(route):
        parsed = urlparse(route.request.url)

        if parsed.scheme != "https" or parsed.hostname != STAGING_HOST:
            add_log(
                f"Blocked request to unauthorized host: "
                f"{parsed.hostname}",
                "ERROR"
            )
            route.abort()
            return

        route.continue_()

    context.route("**/*", guard)


# ==================================================
# DASHBOARD AUTHENTICATION
# ==================================================

def login_required(function):
    @wraps(function)
    def wrapper(*args, **kwargs):
        if not session.get("logged_in"):
            return redirect(url_for("login"))
        return function(*args, **kwargs)
    return wrapper


def csrf_token():
    if "csrf_token" not in session:
        session["csrf_token"] = secrets.token_urlsafe(32)
    return session["csrf_token"]


def csrf_protect():
    submitted = request.form.get("csrf_token", "")
    expected = session.get("csrf_token", "")

    return bool(
        submitted
        and expected
        and secrets.compare_digest(submitted, expected)
    )


# ==================================================
# DASHBOARD
# ==================================================

PAGE = """
<!doctype html>
<html>
<head>
<title>SwechaAgent Control</title>
<meta name="viewport" content="width=device-width, initial-scale=1">
<style>
body {
    font-family: Arial, sans-serif;
    background: #f4f6f8;
    padding: 24px;
}
.container {
    max-width: 900px;
    margin: auto;
    background: white;
    padding: 24px;
    border-radius: 12px;
}
button {
    padding: 10px 18px;
    margin: 5px;
    border: 0;
    border-radius: 6px;
    cursor: pointer;
}
.start { background: #1677d2; color: white; }
.stop { background: #d33; color: white; }
.logout { background: #555; color: white; }
pre {
    background: #111827;
    color: #d1fae5;
    padding: 15px;
    border-radius: 8px;
    white-space: pre-wrap;
    overflow-wrap: anywhere;
    max-height: 450px;
    overflow-y: auto;
}
.warning {
    padding: 12px;
    background: #fff3cd;
    border-radius: 8px;
}
.error {
    padding: 12px;
    background: #fee2e2;
    border-radius: 8px;
}
</style>
</head>
<body>
<div class="container">

<h1>SwechaAgent Control</h1>

<div class="warning">
<strong>STAGING TEST MODE</strong><br>
Authorized host: korpus.swecha.org<br>
Fixed test sequence: Yes, No, Yes, No, Yes<br>
Audio is not played or evaluated.<br>
This version is diagnostic-only. It does not submit records.
</div>

{% if status.error %}
<div class="error">
<strong>Worker error:</strong> {{ status.error }}
</div>
{% endif %}

<p><strong>Worker:</strong> {{ status.browser }}</p>
<p><strong>Running:</strong> {{ status.running }}</p>
<p><strong>URL:</strong> {{ status.current_url }}</p>
<p><strong>Page:</strong> {{ status.page_title }}</p>
<p><strong>Yes buttons:</strong> {{ status.yes_count }}</p>
<p><strong>No buttons:</strong> {{ status.no_count }}</p>
<p><strong>Record pairs:</strong> {{ status.pairs }}</p>
<p><strong>Actioned records:</strong> {{ status.actioned_count }}/5</p>
<p><strong>Submission:</strong> {{ status.submission_status }}</p>
<p><strong>Last check:</strong> {{ status.last_check }}</p>

<form method="post" action="/start">
<input type="hidden" name="csrf_token" value="{{ token }}">
<button class="start">Start staging diagnostic</button>
</form>

<form method="post" action="/stop">
<input type="hidden" name="csrf_token" value="{{ token }}">
<button class="stop">Stop worker</button>
</form>

<form method="post" action="/logout">
<input type="hidden" name="csrf_token" value="{{ token }}">
<button class="logout">Logout</button>
</form>

<h2>Activity log</h2>
<pre>{{ logs }}</pre>

</div>
<script>
setTimeout(() => location.reload(), 10000);
</script>
</body>
</html>
"""

LOGIN_PAGE = """
<!doctype html>
<html>
<head>
<title>SwechaAgent Login</title>
<meta name="viewport" content="width=device-width, initial-scale=1">
<style>
body {
    font-family: Arial, sans-serif;
    background: #f4f6f8;
    padding: 30px;
}
.box {
    max-width: 380px;
    margin: 60px auto;
    background: white;
    padding: 25px;
    border-radius: 12px;
}
input {
    box-sizing: border-box;
    width: 100%;
    padding: 12px;
    margin: 8px 0;
}
button {
    width: 100%;
    padding: 12px;
    background: #1677d2;
    color: white;
    border: 0;
    border-radius: 6px;
}
</style>
</head>
<body>
<div class="box">
<h2>SwechaAgent Login</h2>
{% if error %}<p>{{ error }}</p>{% endif %}
<form method="post">
<input type="hidden" name="csrf_token" value="{{ token }}">
<input name="username" placeholder="Dashboard username" required>
<input name="password" type="password"
       placeholder="Dashboard password" required>
<button type="submit">Login</button>
</form>
</div>
</body>
</html>
"""


# ==================================================
# DASHBOARD ROUTES
# ==================================================

@app.route("/login", methods=["GET", "POST"])
def login():
    error = ""

    if request.method == "POST":
        if not csrf_protect():
            return "Invalid CSRF token", 400

        username = request.form.get("username", "")
        password = request.form.get("password", "")

        if (
            CONTROL_USERNAME
            and CONTROL_PASSWORD
            and secrets.compare_digest(username, CONTROL_USERNAME)
            and secrets.compare_digest(password, CONTROL_PASSWORD)
        ):
            session.clear()
            session["logged_in"] = True
            session["csrf_token"] = secrets.token_urlsafe(32)
            return redirect(url_for("dashboard"))

        error = "Invalid dashboard credentials."

    return render_template_string(
        LOGIN_PAGE,
        error=error,
        token=csrf_token()
    )


@app.route("/")
@login_required
def dashboard():
    status = get_state()

    return render_template_string(
        PAGE,
        status=status,
        logs="\n".join(status["logs"]),
        token=csrf_token()
    )


@app.route("/status")
@login_required
def status_route():
    return jsonify(get_state())


@app.route("/start", methods=["POST"])
@login_required
def start():
    global worker_thread

    if not csrf_protect():
        return "Invalid CSRF token", 400

    if get_state()["running"]:
        add_log("Worker is already running.")
        return redirect(url_for("dashboard"))

    stop_event.clear()

    worker_thread = threading.Thread(
        target=worker_loop,
        daemon=True
    )
    worker_thread.start()

    add_log("Staging diagnostic start requested.")
    return redirect(url_for("dashboard"))


@app.route("/stop", methods=["POST"])
@login_required
def stop():
    stop_event.set()
    update_state(running=False)
    add_log("Stop requested.")
    return redirect(url_for("dashboard"))


@app.route("/logout", methods=["POST"])
@login_required
def logout():
    if not csrf_protect():
        return "Invalid CSRF token", 400

    session.clear()
    return redirect(url_for("login"))


# ==================================================
# PAGE DETECTION
# ==================================================

def is_login_screen(page):
    check_staging_url(page.url)

    if urlparse(page.url).path.rstrip("/") == "/login":
        return True

    try:
        password_visible = page.locator(
            'input[type="password"]'
        ).first.is_visible(timeout=1500)
    except Exception:
        password_visible = False

    return password_visible


def verify_login(page):
    page.wait_for_timeout(LOGIN_WAIT_SECONDS * 1000)
    check_staging_url(page.url)

    if is_login_screen(page):
        raise RuntimeError(
            "Login verification failed. Check Railway credentials."
        )

    add_log("Staging login verified.")


# ==================================================
# BATCH LOADING
# ==================================================

def load_batch_if_available(page):
    check_staging_url(page.url)

    if is_login_screen(page):
        raise RuntimeError("Login screen is still displayed.")

    load_button = page.get_by_role(
        "button",
        name=re.compile(r"^Load batch$", re.I)
    )

    if load_button.count() and load_button.first.is_visible():
        add_log("Load batch button found.")
        load_button.first.click()
        page.wait_for_timeout(BATCH_LOAD_WAIT_SECONDS * 1000)
        check_staging_url(page.url)
        add_log("Batch load action completed.")
    else:
        add_log("Load batch button not present.")


# ==================================================
# DIAGNOSTICS
# ==================================================

def inspect_record_controls(page):
    check_staging_url(page.url)

    result = page.locator("button").evaluate_all("""
        buttons => buttons.map((button, index) => {
            const ancestors = [];
            let node = button;

            for (let i = 0; node && i < 6; i++, node = node.parentElement) {
                ancestors.push({
                    tag: node.tagName,
                    role: node.getAttribute("role"),
                    testid: node.getAttribute("data-testid"),
                    className: String(node.className || "").slice(0, 120),
                    text: (node.innerText || "").trim().slice(0, 180)
                });
            }

            return {
                index,
                text: (button.innerText || "").trim(),
                ariaLabel: button.getAttribute("aria-label"),
                disabled: button.disabled,
                ancestors
            };
        })
    """)

    for item in result:
        add_log("BUTTON DOM: " + str(item))


def inspect_proofreading_page(page):
    check_staging_url(page.url)

    if is_login_screen(page):
        raise RuntimeError("Session returned to login.")

    yes_count = page.get_by_role(
        "button",
        name=re.compile(r"^Yes$", re.I)
    ).count()

    no_count = page.get_by_role(
        "button",
        name=re.compile(r"^No$", re.I)
    ).count()

    pairs = min(yes_count, no_count)

    update_state(
        current_url=page.url,
        page_title=page.title(),
        yes_count=yes_count,
        no_count=no_count,
        pairs=pairs,
        last_check=datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    )

    add_log(
        f"Diagnostics: Yes={yes_count}, No={no_count}, pairs={pairs}"
    )


# ==================================================
# BROWSER SESSION
# ==================================================

def run_browser_session():
    if not SWECHA_PHONE or not SWECHA_PASSWORD:
        raise RuntimeError("Missing Swecha login environment variables.")

    check_staging_url(LOGIN_URL)
    check_staging_url(PROOFREADING_URL)

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(
            headless=True,
            args=["--no-sandbox"]
        )

        context = browser.new_context()
        install_host_guard(context)

        page = context.new_page()

        try:
            add_log(f"Opening staging login: {LOGIN_URL}")

            page.goto(
                LOGIN_URL,
                wait_until="domcontentloaded",
                timeout=60000
            )

            check_staging_url(page.url)

            phone_field = page.locator(
                'input[type="tel"], '
                'input[name*="phone" i], '
                'input[placeholder*="phone" i]'
            ).first

            password_field = page.locator(
                'input[type="password"]'
            ).first

            phone_field.wait_for(state="visible", timeout=20000)
            password_field.wait_for(state="visible", timeout=20000)

            phone_field.fill(SWECHA_PHONE)
            password_field.fill(SWECHA_PASSWORD)

            login_button = page.get_by_role(
                "button",
                name=re.compile(r"^Login$", re.I)
            ).last

            login_button.click()
            add_log("Login form submitted.")

            verify_login(page)

            page.goto(
                PROOFREADING_URL,
                wait_until="domcontentloaded",
                timeout=60000
            )

            check_staging_url(page.url)
            page.wait_for_timeout(PAGE_RENDER_WAIT_SECONDS * 1000)

            if is_login_screen(page):
                raise RuntimeError("Proofreading page requires login.")

            add_log(f"Proofreading page opened: {page.url}")

            load_batch_if_available(page)
            inspect_record_controls(page)
            inspect_proofreading_page(page)

            add_log(
                "Diagnostic complete. No Yes/No answers were clicked "
                "and no records were submitted."
            )

            while not stop_event.is_set():
                inspect_proofreading_page(page)
                page.wait_for_timeout(CHECK_INTERVAL * 1000)

        finally:
            context.close()
            browser.close()
            add_log("Browser closed.")


# ==================================================
# WORKER
# ==================================================

def worker_loop():
    update_state(
        running=True,
        browser="Starting",
        error="",
        current_url="",
        page_title="",
        yes_count=0,
        no_count=0,
        pairs=0,
        actioned_count=0,
        submission_status="Not submitted"
    )

    add_log("Background worker started.")
    add_log("Authorized host: " + STAGING_HOST)
    add_log("Fixed test cases: " + ", ".join(TEST_DECISIONS))
    add_log("Diagnostic-only mode. Submission disabled.")

    try:
        update_state(browser="Launching Chromium")
        run_browser_session()

    except Exception as exc:
        update_state(error=str(exc))
        add_log("Worker error: " + str(exc), "ERROR")

    finally:
        update_state(
            running=False,
            browser="Stopped"
        )
        add_log("Worker stopped.")


# ==================================================
# STARTUP
# ==================================================

if __name__ == "__main__":
    if not CONTROL_USERNAME or not CONTROL_PASSWORD:
        raise RuntimeError(
            "Set CONTROL_USERNAME and CONTROL_PASSWORD in Railway."
        )

    if not FLASK_SECRET_KEY:
        raise RuntimeError("Set FLASK_SECRET_KEY in Railway.")

    app.run(
        host=APP_HOST,
        port=APP_PORT,
        debug=False
    )

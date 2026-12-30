
import os
import time
import threading
import secrets
import hmac
from datetime import datetime
from urllib.parse import urlparse

from flask import (
    Flask,
    request,
    redirect,
    session,
    render_template_string,
    abort,
)

from playwright.sync_api import sync_playwright


# ==================================================
# CONFIGURATION
# ==================================================

CONTROL_USERNAME = os.getenv("CONTROL_USERNAME", "")
CONTROL_PASSWORD = os.getenv("CONTROL_PASSWORD", "")
FLASK_SECRET_KEY = os.getenv("FLASK_SECRET_KEY", "")

SWECHA_PHONE = os.getenv("SWECHA_PHONE", "")
SWECHA_PASSWORD = os.getenv("SWECHA_PASSWORD", "")

BASE_URL = "https://corpus.swecha.org"
TARGET_URL = BASE_URL + "/tools/audio-proofreading"

ALLOWED_HOST = "corpus.swecha.org"

RESTART_INTERVAL = 600
INITIAL_LOAD_TIMEOUT = 30
POLL_INTERVAL = 1

EXPECTED_RECORDS = 5


# ==================================================
# FLASK
# ==================================================

app = Flask(__name__)

if not FLASK_SECRET_KEY:
    raise RuntimeError("FLASK_SECRET_KEY is missing.")

app.secret_key = FLASK_SECRET_KEY

app.config.update(
    SESSION_COOKIE_SECURE=True,
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
)

state_lock = threading.Lock()
stop_event = threading.Event()
worker_thread = None

state = {
    "running": False,
    "message": "Ready.",
    "records_detected": 0,
    "records_status": "Waiting",
    "last_check": "Never",
    "last_restart": "Never",
    "completed_batches": 0,
}


def update_state(**kwargs):
    with state_lock:
        state.update(kwargs)


def get_state():
    with state_lock:
        return dict(state)


def now():
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def check_host(url):
    parsed = urlparse(url)

    if parsed.scheme != "https":
        raise RuntimeError(
            "Only HTTPS staging navigation is allowed."
        )

    if parsed.hostname != ALLOWED_HOST:
        raise RuntimeError(
            "Blocked navigation outside corpus.swecha.org."
        )


def csrf_token():
    if "csrf_token" not in session:
        session["csrf_token"] = secrets.token_urlsafe(32)

    return session["csrf_token"]


def validate_csrf():
    submitted = request.form.get("csrf_token", "")
    expected = session.get("csrf_token", "")

    if not submitted or not expected:
        abort(403)

    if not hmac.compare_digest(submitted, expected):
        abort(403)


def authenticated():
    return session.get("authenticated") is True


# ==================================================
# DASHBOARD HTML
# ==================================================

LOGIN_HTML = """
<!DOCTYPE html>
<html>
<head>
<title>Swecha Agent Login</title>
<meta name="viewport" content="width=device-width, initial-scale=1">

<style>
body {
    background: #101827;
    color: white;
    font-family: Arial;
    display: flex;
    justify-content: center;
    align-items: center;
    min-height: 100vh;
    margin: 0;
}

.box {
    background: #1d293b;
    padding: 30px;
    border-radius: 14px;
    width: 320px;
}

input, button {
    width: 100%;
    box-sizing: border-box;
    padding: 13px;
    margin-top: 12px;
    border: 0;
    border-radius: 7px;
}

button {
    background: #2563eb;
    color: white;
    font-weight: bold;
}

.error {
    color: #f87171;
}
</style>
</head>

<body>
<div class="box">

<h2>Swecha Agent</h2>

<form method="POST">

<input type="hidden"
       name="csrf_token"
       value="{{ csrf_token }}">

<input name="username"
       placeholder="Dashboard username"
       required>

<input name="password"
       type="password"
       placeholder="Dashboard password"
       required>

<button type="submit">Sign in</button>

</form>

{% if error %}
<p class="error">{{ error }}</p>
{% endif %}

</div>
</body>
</html>
"""


DASHBOARD_HTML = """
<!DOCTYPE html>
<html>
<head>

<title>Swecha Agent Dashboard</title>

<meta name="viewport"
      content="width=device-width, initial-scale=1">

<meta http-equiv="refresh" content="3">

<style>

body {
    background: #101827;
    color: white;
    font-family: Arial;
    margin: 0;
    padding: 24px;
}

.container {
    max-width: 650px;
    margin: auto;
}

.card {
    background: #1d293b;
    padding: 22px;
    border-radius: 13px;
    margin-top: 18px;
}

.status {
    font-size: 23px;
    font-weight: bold;
}

.message {
    color: #cbd5e1;
    overflow-wrap: anywhere;
}

button {
    padding: 13px 22px;
    border: 0;
    border-radius: 8px;
    color: white;
    font-weight: bold;
    cursor: pointer;
    margin: 5px;
}

.start {
    background: #16a34a;
}

.stop {
    background: #dc2626;
}

.logout {
    background: #475569;
}

.good {
    color: #4ade80;
}

.wait {
    color: #facc15;
}

a {
    color: #93c5fd;
}

</style>
</head>

<body>

<div class="container">

<h1>Swecha Agent</h1>

<div class="card">

<div class="status">
{{ "RUNNING" if data.running else "STOPPED" }}
</div>

<p class="message">{{ data.message }}</p>

</div>


<div class="card">

<h3>Question detection</h3>

<p>
Yes/No controls:
<strong>{{ data.records_detected }} / 5</strong>
</p>

<p>
Status:
<strong class="{{ 'good' if data.records_detected == 5 else 'wait' }}">
{{ data.records_status }}
</strong>
</p>

<p>Last check: {{ data.last_check }}</p>

</div>


<div class="card">

<h3>Session information</h3>

<p>Completed batches: {{ data.completed_batches }}</p>

<p>Last browser restart: {{ data.last_restart }}</p>

</div>


<div class="card">

<form method="POST"
      action="/start"
      style="display:inline">

<input type="hidden"
       name="csrf_token"
       value="{{ csrf_token }}">

<button class="start">START</button>

</form>


<form method="POST"
      action="/stop"
      style="display:inline">

<input type="hidden"
       name="csrf_token"
       value="{{ csrf_token }}">

<button class="stop">STOP</button>

</form>


<form method="POST"
      action="/logout"
      style="display:inline">

<input type="hidden"
       name="csrf_token"
       value="{{ csrf_token }}">

<button class="logout">LOG OUT</button>

</form>

</div>


<div class="card">

<p>Authorized staging page:</p>

<a href="{{ target_url }}"
   target="_blank"
   rel="noopener noreferrer">
{{ target_url }}
</a>

</div>

</div>

</body>
</html>
"""


# ==================================================
# DASHBOARD ROUTES
# ==================================================

@app.route("/", methods=["GET", "POST"])
def index():

    if authenticated():
        return render_template_string(
            DASHBOARD_HTML,
            data=get_state(),
            target_url=TARGET_URL,
            csrf_token=csrf_token(),
        )

    error = ""

    if request.method == "POST":

        validate_csrf()

        username = request.form.get("username", "")
        password = request.form.get("password", "")

        if (
            CONTROL_USERNAME
            and CONTROL_PASSWORD
            and hmac.compare_digest(
                username, CONTROL_USERNAME
            )
            and hmac.compare_digest(
                password, CONTROL_PASSWORD
            )
        ):

            session.clear()
            session["authenticated"] = True
            csrf_token()

            return redirect("/")

        error = "Incorrect dashboard login."

    return render_template_string(
        LOGIN_HTML,
        error=error,
        csrf_token=csrf_token(),
    )


@app.route("/logout", methods=["POST"])
def logout():

    if not authenticated():
        return redirect("/")

    validate_csrf()

    session.clear()

    return redirect("/")


# ==================================================
# SWECHA LOGIN
# ==================================================

def sign_in(page):

    if not SWECHA_PHONE or not SWECHA_PASSWORD:
        raise RuntimeError(
            "Swecha credentials missing in Railway variables."
        )

    phone = page.locator(
        'input[placeholder="Enter 10-digit phone number"]'
    )

    password = page.locator(
        'input[placeholder="Enter your password"]'
    )

    if phone.count() != 1 or password.count() != 1:
        raise RuntimeError(
            "Could not identify staging login fields."
        )

    phone.fill(SWECHA_PHONE.strip())
    password.fill(SWECHA_PASSWORD)

    buttons = page.locator(
        'button[type="submit"]'
    ).filter(has_text="Login")

    login_button = None

    for i in range(buttons.count()):

        candidate = buttons.nth(i)

        if candidate.is_visible() and candidate.is_enabled():
            login_button = candidate
            break

    if login_button is None:
        raise RuntimeError(
            "Enabled Login button not found."
        )

    update_state(
        message="Submitting staging login..."
    )

    login_button.click()

    page.wait_for_timeout(4000)

    check_host(page.url)

    if page.locator(
        'input[placeholder="Enter your password"]'
    ).count() > 0:

        raise RuntimeError(
            "Login form is still visible."
        )

    update_state(
        message="Staging login appears successful."
    )


# ==================================================
# YES / NO CONTROL DETECTION
# ==================================================

def detect_questions(page):
    """
    Diagnostic only.

    Counts visible Yes and No buttons.
    Does not choose answers or submit results.
    """

    yes_buttons = page.get_by_role(
        "button",
        name="Yes",
        exact=False,
    )

    no_buttons = page.get_by_role(
        "button",
        name="No",
        exact=False,
    )

    yes_count = 0
    no_count = 0

    for i in range(yes_buttons.count()):

        try:
            if yes_buttons.nth(i).is_visible():
                yes_count += 1
        except Exception:
            pass

    for i in range(no_buttons.count()):

        try:
            if no_buttons.nth(i).is_visible():
                no_count += 1
        except Exception:
            pass

    return min(
        yes_count,
        no_count,
        EXPECTED_RECORDS,
    )


# ==================================================
# WAIT FOR QUESTIONS
# ==================================================

def wait_for_questions(page, timeout_seconds):

    start_time = time.time()

    update_state(
        records_detected=0,
        records_status="Waiting for questions",
        message="Waiting for five Yes/No questions...",
    )

    while time.time() - start_time < timeout_seconds:

        if stop_event.is_set():
            return False

        check_host(page.url)

        count = detect_questions(page)

        update_state(
            records_detected=count,

            records_status=(
                "Five questions detected"
                if count == EXPECTED_RECORDS
                else f"Waiting... {count}/5"
            ),

            last_check=now(),

            message=(
                "Five question controls detected. "
                "Awaiting validated proofreading decisions."
                if count == EXPECTED_RECORDS
                else "Waiting for all five question controls."
            ),
        )

        if count == EXPECTED_RECORDS:
            return True

        page.wait_for_timeout(
            POLL_INTERVAL * 1000
        )

    update_state(
        records_status="Question detection timed out",
        message="Could not detect all five Yes/No questions.",
    )

    return False


# ==================================================
# BROWSER SESSION
# ==================================================

def run_browser_session(playwright):

    browser = playwright.chromium.launch(
        headless=True,
        args=["--no-sandbox"],
    )

    context = browser.new_context()
    page = context.new_page()

    try:

        # Fix: define the timer inside this function.
        session_start = time.time()

        update_state(
            message="Opening staging page..."
        )

        page.goto(
            TARGET_URL,
            wait_until="domcontentloaded",
            timeout=60000,
        )

        check_host(page.url)

        if "/login" in page.url:
            sign_in(page)

        page.goto(
            TARGET_URL,
            wait_until="domcontentloaded",
            timeout=60000,
        )

        check_host(page.url)

        if "/login" in page.url:
            raise RuntimeError(
                "Staging session is not authenticated."
            )

        update_state(
            message="Audio proofreading page opened."
        )

        while not stop_event.is_set():

            if time.time() - session_start >= RESTART_INTERVAL:
                break

            loaded = wait_for_questions(
                page,
                INITIAL_LOAD_TIMEOUT,
            )

            if stop_event.is_set():
                break

            if loaded:

                update_state(
                    message=(
                        "Five questions are ready. "
                        "No answers have been selected or submitted."
                    )
                )

                # Monitoring only; wait for page changes.
                while not stop_event.is_set():

                    check_host(page.url)

                    if time.time() - session_start >= RESTART_INTERVAL:
                        break

                    if detect_questions(page) != EXPECTED_RECORDS:
                        break

                    update_state(last_check=now())

                    page.wait_for_timeout(1000)

            else:
                page.wait_for_timeout(1000)

    finally:

        try:
            context.close()
        except Exception:
            pass

        try:
            browser.close()
        except Exception:
            pass


# ==================================================
# WORKER
# ==================================================

def browser_worker():

    update_state(
        running=True,
        message="Starting browser...",
        records_detected=0,
        records_status="Waiting",
    )

    try:

        with sync_playwright() as playwright:

            while not stop_event.is_set():

                run_browser_session(playwright)

                if stop_event.is_set():
                    break

                update_state(
                    last_restart=now(),
                    records_detected=0,
                    records_status="Restarting",
                    message="Restarting browser session...",
                )

    except Exception as exc:

        update_state(
            message=f"Browser error: {str(exc)}",
            records_status="Browser error",
        )

    finally:

        update_state(
            running=False,
            message=(
                "Browser stopped."
                if stop_event.is_set()
                else get_state()["message"]
            ),
        )


# ==================================================
# START / STOP
# ==================================================

@app.route("/start", methods=["POST"])
def start():

    global worker_thread

    if not authenticated():
        return redirect("/")

    validate_csrf()

    if worker_thread and worker_thread.is_alive():

        update_state(
            message="Browser is already running."
        )

        return redirect("/")

    if not SWECHA_PHONE or not SWECHA_PASSWORD:

        update_state(
            message="Set Swecha credentials in Railway variables."
        )

        return redirect("/")

    stop_event.clear()

    worker_thread = threading.Thread(
        target=browser_worker,
        daemon=True,
    )

    worker_thread.start()

    update_state(
        message="Browser startup requested."
    )

    return redirect("/")


@app.route("/stop", methods=["POST"])
def stop():

    if not authenticated():
        return redirect("/")

    validate_csrf()

    stop_event.set()

    update_state(
        running=False,
        message="Stop requested. Closing browser...",
    )

    return redirect("/")


# ==================================================
# HEALTH CHECK
# ==================================================

@app.route("/health")
def health():

    return {
        "status": "ok",
        "service": "Swecha Agent",
    }


# ==================================================
# GUNICORN ENTRY
# ==================================================

if __name__ == "__main__":

    app.run(
        host="0.0.0.0",
        port=int(os.getenv("PORT", "5000")),
    )

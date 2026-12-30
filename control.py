
import os
import re
import secrets
import threading
from datetime import datetime
from functools import wraps
from urllib.parse import urlparse

from flask import (
    Flask,
    request,
    redirect,
    url_for,
    session,
    render_template_string,
    jsonify,
)

from playwright.sync_api import (
    sync_playwright,
    TimeoutError as PlaywrightTimeoutError,
)


# ==================================================
# CONFIGURATION
# ==================================================

APP_HOST = "0.0.0.0"
APP_PORT = int(os.environ.get("PORT", "5000"))

# Authorized staging host ONLY.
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

CHECK_INTERVAL = 5
LOGIN_WAIT_SECONDS = 5
PAGE_RENDER_WAIT_SECONDS = 5
BATCH_LOAD_WAIT_SECONDS = 8

# Fixed test inputs. These are NOT genuine proofreading judgments.
TEST_DECISIONS = ["yes", "no", "yes", "no", "yes"]


# ==================================================
# FLASK APP AND STATE
# ==================================================

app = Flask(__name__)

if not FLASK_SECRET_KEY:
    raise RuntimeError(
        "FLASK_SECRET_KEY is missing. Set it in Railway Variables."
    )

app.secret_key = FLASK_SECRET_KEY

app.config.update(
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SECURE=True,
    SESSION_COOKIE_SAMESITE="Lax",
)

state_lock = threading.Lock()
worker_thread = None

state = {
    "running": False,
    "browser": "Stopped",
    "error": "",
    "current_url": "",
    "page_title": "",
    "yes_count": 0,
    "no_count": 0,
    "pairs": 0,
    "logs": [],
    "last_check": "",
    "test_mode": True,
    "actioned_count": 0,
    "submission_status": "Not submitted",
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
# DASHBOARD HTML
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
            margin: 0;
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

        .start {
            background: #1677d2;
            color: white;
        }

        .stop {
            background: #d33;
            color: white;
        }

        .logout {
            background: #555;
            color: white;
        }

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
            margin: 12px 0;
        }

        .error {
            padding: 12px;
            background: #fee2e2;
            border-radius: 8px;
            margin: 12px 0;
        }
    </style>
</head>

<body>
<div class="container">

    <h1>SwechaAgent Control</h1>

    <div class="warning">
        <strong>STAGING TEST MODE</strong><br>
        Authorized host: corpus.swecha.org<br>
        Audio is not played or evaluated.<br>
        Automatic classification and submission are disabled.
    </div>

    {% if status.error %}
    <div class="error">
        <strong>Worker error:</strong> {{ status.error }}
    </div>
    {% endif %}

    <p><strong>Worker:</strong> {{ status.browser }}</p>
    <p><strong>Running:</strong> {{ status.running }}</p>
    <p><strong>Current URL:</strong> {{ status.current_url }}</p>
    <p><strong>Page title:</strong> {{ status.page_title }}</p>
    <p><strong>Yes buttons:</strong> {{ status.yes_count }}</p>
    <p><strong>No buttons:</strong> {{ status.no_count }}</p>
    <p><strong>Record pairs:</strong> {{ status.pairs }}</p>
    <p><strong>Actioned records:</strong> {{ status.actioned_count }}/5</p>
    <p><strong>Submission:</strong> {{ status.submission_status }}</p>
    <p><strong>Last check:</strong> {{ status.last_check }}</p>

    <form method="post" action="/start">
        <input type="hidden" name="csrf_token" value="{{ token }}">
        <button class="start">Start staging monitor</button>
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

    {% if error %}
        <p>{{ error }}</p>
    {% endif %}

    <form method="post">

        <input type="hidden" name="csrf_token" value="{{ token }}">

        <input
            name="username"
            placeholder="Dashboard username"
            required
        >

        <input
            name="password"
            type="password"
            placeholder="Dashboard password"
            required
        >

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
            and secrets.compare_digest(
                username, CONTROL_USERNAME
            )
            and secrets.compare_digest(
                password, CONTROL_PASSWORD
            )
        ):
            session.clear()
            session["logged_in"] = True
            session["csrf_token"] = secrets.token_urlsafe(32)

            return redirect(url_for("dashboard"))

        error = "Invalid dashboard credentials."

    return render_template_string(
        LOGIN_PAGE,
        error=error,
        token=csrf_token(),
    )


@app.route("/")
@login_required
def dashboard():

    status = get_state()

    return render_template_string(
        PAGE,
        status=status,
        logs="\n".join(status["logs"]),
        token=csrf_token(),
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

    with state_lock:
        already_running = state["running"]

    if already_running:
        add_log("Worker is already running.")
        return redirect(url_for("dashboard"))

    worker_thread = threading.Thread(
        target=worker_loop,
        daemon=True,
    )

    worker_thread.start()

    add_log("Staging monitor start requested.")

    return redirect(url_for("dashboard"))


@app.route("/stop", methods=["POST"])
@login_required
def stop():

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
# URL SAFETY
# ==================================================

def check_staging_url(url):

    parsed = urlparse(url)

    if parsed.scheme != "https":
        raise RuntimeError(
            "Blocked navigation: HTTPS is required."
        )

    if parsed.hostname != STAGING_HOST:
        raise RuntimeError(
            f"Blocked unauthorized host: {parsed.hostname}"
        )


# ==================================================
# LOGIN PAGE DETECTION
# ==================================================

def is_login_screen(page):

    current_url = page.url
    parsed = urlparse(current_url)

    if parsed.hostname != STAGING_HOST:
        raise RuntimeError(
            f"Unexpected host after navigation: {parsed.hostname}"
        )

    if parsed.path.rstrip("/") == "/login":
        return True

    try:
        body_text = page.locator("body").inner_text(
            timeout=5000
        ).lower()
    except Exception:
        body_text = ""

    password_visible = False

    try:
        password_field = page.locator(
            'input[type="password"]'
        ).first

        password_visible = (
            password_field.count() > 0
            and password_field.is_visible()
        )

    except Exception:
        password_visible = False

    login_text_present = (
        "welcome back" in body_text
        or "sign in to continue" in body_text
    )

    return password_visible and login_text_present


def verify_login(page):

    add_log("Verifying Swecha staging login.")

    page.wait_for_timeout(
        LOGIN_WAIT_SECONDS * 1000
    )

    check_staging_url(page.url)

    current_url = page.url

    if is_login_screen(page):

        add_log(
            "Login verification failed: still on login screen.",
            "ERROR",
        )

        add_log(
            f"Login verification URL: {current_url}",
            "ERROR",
        )

        raise RuntimeError(
            "Swecha login failed. Check SWECHA_PHONE and "
            "SWECHA_PASSWORD in Railway Variables."
        )

    add_log(
        f"Login verified. Current URL: {current_url}"
    )

    return True


# ==================================================
# PAGE DIAGNOSTICS
# ==================================================

def inspect_proofreading_page(page):

    check_staging_url(page.url)

    if is_login_screen(page):

        raise RuntimeError(
            "Proofreading page redirected to login. "
            "The Swecha session is not authenticated."
        )

    yes_count = page.get_by_role(
        "button",
        name=re.compile(r"^Yes$", re.I),
    ).count()

    no_count = page.get_by_role(
        "button",
        name=re.compile(r"^No$", re.I),
    ).count()

    pairs = min(yes_count, no_count)

    title = page.title()

    update_state(
        current_url=page.url,
        page_title=title,
        yes_count=yes_count,
        no_count=no_count,
        pairs=pairs,
        last_check=datetime.now().strftime(
            "%Y-%m-%d %H:%M:%S"
        ),
    )

    add_log(
        f"Page diagnostics: Yes={yes_count}, "
        f"No={no_count}, pairs={pairs}"
    )

    return pairs


# ==================================================
# BATCH LOADING AND DIAGNOSTICS
# ==================================================

def load_batch_if_available(page):

    check_staging_url(page.url)

    if is_login_screen(page):
        raise RuntimeError(
            "Cannot load batch: login screen is still displayed."
        )

    add_log(f"Page title: {page.title()}")

    buttons_before = page.locator(
        "button"
    ).all_text_contents()

    add_log(
        f"Buttons before batch load: {buttons_before}"
    )

    load_button = page.get_by_role(
        "button",
        name=re.compile(r"^Load batch$", re.I),
    )

    if (
        load_button.count() > 0
        and load_button.first.is_visible()
    ):

        add_log("Load batch button found.")

        load_button.first.click()

        page.wait_for_timeout(
            BATCH_LOAD_WAIT_SECONDS * 1000
        )

        add_log("Batch load click completed.")

    else:

        add_log(
            "Load batch button not found or not visible.",
            "WARNING",
        )

    buttons_after = page.locator(
        "button"
    ).all_text_contents()

    add_log(
        f"Buttons after batch load: {buttons_after}"
    )

    body_text = page.locator("body").inner_text()

    add_log(
        "Page text preview: "
        + body_text[:1200].replace("\n", " | ")
    )

    check_staging_url(page.url)

    if is_login_screen(page):

        raise RuntimeError(
            "The page returned to login during batch loading."
        )


# ==================================================
# BROWSER SESSION
# ==================================================

def run_browser_session():

    if not SWECHA_PHONE or not SWECHA_PASSWORD:

        raise RuntimeError(
            "Missing SWECHA_PHONE or SWECHA_PASSWORD "
            "environment variable."
        )

    with sync_playwright() as playwright:

        browser = playwright.chromium.launch(
            headless=True,
            args=["--no-sandbox"],
        )

        context = browser.new_context()

        page = context.new_page()

        try:

            # ------------------------------------------
            # OPEN LOGIN PAGE
            # ------------------------------------------

            add_log(
                "Opening authorized staging login page."
            )

            check_staging_url(LOGIN_URL)

            page.goto(
                LOGIN_URL,
                wait_until="domcontentloaded",
                timeout=60000,
            )

            check_staging_url(page.url)

            add_log(
                f"Login page opened. URL: {page.url}"
            )

            # ------------------------------------------
            # FIND LOGIN FIELDS
            # ------------------------------------------

            phone_field = page.locator(
                'input[type="tel"], '
                'input[name*="phone" i], '
                'input[placeholder*="phone" i]'
            ).first

            password_field = page.locator(
                'input[type="password"]'
            ).first

            phone_field.wait_for(
                state="visible",
                timeout=20000,
            )

            password_field.wait_for(
                state="visible",
                timeout=20000,
            )

            add_log("Login fields located.")

            # Do not log the phone number or password.
            phone_field.fill(SWECHA_PHONE)
            password_field.fill(SWECHA_PASSWORD)

            # ------------------------------------------
            # SUBMIT LOGIN
            # ------------------------------------------

            login_button = page.get_by_role(
                "button",
                name=re.compile(r"^Login$", re.I),
            ).last

            if not login_button.is_visible():
                raise RuntimeError(
                    "Swecha Login button is not visible."
                )

            login_button.click()

            add_log(
                "Login form submitted. Checking authentication."
            )

            # Do not assume that clicking Login means success.
            verify_login(page)

            # ------------------------------------------
            # OPEN PROOFREADING PAGE
            # ------------------------------------------

            add_log(
                "Opening authorized proofreading page."
            )

            check_staging_url(PROOFREADING_URL)

            page.goto(
                PROOFREADING_URL,
                wait_until="domcontentloaded",
                timeout=60000,
            )

            check_staging_url(page.url)

            page.wait_for_timeout(
                PAGE_RENDER_WAIT_SECONDS * 1000
            )

            # Confirm that the protected page did not
            # redirect us back to login.
            if is_login_screen(page):

                raise RuntimeError(
                    "Proofreading page redirected to login. "
                    "Authentication was not retained."
                )

            add_log(
                f"Proofreading page opened: {page.url}"
            )

            # ------------------------------------------
            # LOAD BATCH / DIAGNOSTICS
            # ------------------------------------------

            load_batch_if_available(page)

            # ------------------------------------------
            # MONITOR
            # ------------------------------------------

            add_log(
                "Monitoring page. No automatic classification "
                "or submission."
            )

            while get_state()["running"]:

                try:

                    inspect_proofreading_page(page)

                except PlaywrightTimeoutError:

                    add_log(
                        "Page inspection timed out.",
                        "WARNING",
                    )

                page.wait_for_timeout(
                    CHECK_INTERVAL * 1000
                )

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
        submission_status="Not submitted",
    )

    add_log("Background worker started.")

    add_log(
        "TEST CASES: " + ", ".join(TEST_DECISIONS)
    )

    add_log("Staging monitor mode enabled.")

    add_log(
        "No automatic classification or submission."
    )

    try:

        update_state(
            browser="Launching Chromium"
        )

        run_browser_session()

    except Exception as exc:

        message = str(exc)

        update_state(
            error=message,
        )

        add_log(
            f"Worker stopped because of error: {message}",
            "ERROR",
        )

    finally:

        update_state(
            running=False,
            browser="Stopped",
        )

        add_log("Worker stopped.")


# ==================================================
# STARTUP
# ==================================================

if __name__ == "__main__":

    if not CONTROL_USERNAME or not CONTROL_PASSWORD:

        raise RuntimeError(
            "Set CONTROL_USERNAME and CONTROL_PASSWORD "
            "in Railway Variables."
        )

    if not FLASK_SECRET_KEY:

        raise RuntimeError(
            "Set FLASK_SECRET_KEY in Railway Variables."
        )

    app.run(
        host=APP_HOST,
        port=APP_PORT,
        debug=False,
    )


import os
import re
import secrets
import logging
import threading
from datetime import datetime
from functools import wraps
from urllib.parse import urlparse

from flask import (
    Flask, request, redirect, url_for,
    session, render_template_string, jsonify
)
from playwright.sync_api import sync_playwright, TimeoutError as PlaywrightTimeoutError

# ==================================================
# CONFIGURATION
# ==================================================

APP_HOST = "0.0.0.0"
APP_PORT = int(os.environ.get("PORT", "5000"))

# Authorized staging host ONLY.
STAGING_HOST = "corpus.swecha.org"
LOGIN_URL = "https://corpus.swecha.org/login"
PROOFREADING_URL = "https://corpus.swecha.org/tools/audio-proofreading"

CONTROL_USERNAME = os.environ.get("CONTROL_USERNAME", "")
CONTROL_PASSWORD = os.environ.get("CONTROL_PASSWORD", "")
FLASK_SECRET_KEY = os.environ.get("FLASK_SECRET_KEY", "")

SWECHA_PHONE = os.environ.get("SWECHA_PHONE", "")
SWECHA_PASSWORD = os.environ.get("SWECHA_PASSWORD", "")

CHECK_INTERVAL = 5

if not FLASK_SECRET_KEY:
    raise RuntimeError("FLASK_SECRET_KEY is missing.")

# ==================================================
# FLASK
# ==================================================

app = Flask(__name__)
app.secret_key = FLASK_SECRET_KEY

app.config.update(
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SECURE=True,
    SESSION_COOKIE_SAMESITE="Lax",
    PERMANENT_SESSION_LIFETIME=3600
)

# ==================================================
# LOGGING AND STATE
# ==================================================

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s"
)

logger = logging.getLogger("SwechaAgent")

state_lock = threading.Lock()
worker_thread = None
stop_event = threading.Event()

state = {
    "running": False,
    "browser": "Not launched",
    "login": "Not checked",
    "proofreading": "Not checked",
    "current_url": "",
    "yes_controls": 0,
    "no_controls": 0,
    "question_pairs": 0,
    "last_check": "Never",
    "last_restart": "Never",
    "completed_batches": 0,
    "error": "",
    "logs": []
}


def add_log(message, level="INFO"):
    timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    entry = f"{timestamp} [{level}] {message}"

    logger.log(getattr(logging, level, logging.INFO), message)

    with state_lock:
        state["logs"].append(entry)
        state["logs"] = state["logs"][-200:]


def update_state(**kwargs):
    with state_lock:
        state.update(kwargs)


def get_state():
    with state_lock:
        result = dict(state)
        result["logs"] = list(state["logs"])
        return result


# ==================================================
# SECURITY
# ==================================================

def csrf_token():
    if "csrf_token" not in session:
        session["csrf_token"] = secrets.token_urlsafe(32)
    return session["csrf_token"]


def valid_csrf():
    supplied = request.form.get("csrf_token", "")
    expected = session.get("csrf_token", "")

    return bool(
        supplied and expected
        and secrets.compare_digest(supplied, expected)
    )


def login_required(func):
    @wraps(func)
    def wrapper(*args, **kwargs):
        if not session.get("authenticated"):
            return redirect(url_for("login"))
        return func(*args, **kwargs)
    return wrapper


# ==================================================
# HOST RESTRICTION
# ==================================================

def check_staging_url(url):
    parsed = urlparse(url)

    return (
        parsed.scheme == "https"
        and parsed.hostname == STAGING_HOST
    )


def safe_goto(page, url):
    if not check_staging_url(url):
        raise RuntimeError(
            f"Navigation blocked. Only {STAGING_HOST} is allowed."
        )

    page.goto(
        url,
        wait_until="domcontentloaded",
        timeout=45000
    )

    if not check_staging_url(page.url):
        raise RuntimeError(
            "Page redirected outside the authorized staging host."
        )

    update_state(current_url=page.url)


# ==================================================
# LOGIN HELPERS
# ==================================================

def first_visible(page, selectors):
    for selector in selectors:
        locator = page.locator(selector)

        try:
            count = min(locator.count(), 10)

            for index in range(count):
                element = locator.nth(index)

                if element.is_visible():
                    return element

        except Exception:
            continue

    return None


def find_phone_input(page):
    return first_visible(page, [
        'input[type="tel"]',
        'input[name*="phone" i]',
        'input[id*="phone" i]',
        'input[placeholder*="phone" i]',
        'input[type="text"]'
    ])


def find_password_input(page):
    return first_visible(page, [
        'input[type="password"]'
    ])


def inspect_login_controls(page):
    try:
        return page.locator(
            "button, [role='button'], input[type='submit'], a"
        ).evaluate_all("""
            elements => elements.filter(el => {
                const r = el.getBoundingClientRect();
                const s = getComputedStyle(el);

                return r.width > 0 &&
                       r.height > 0 &&
                       s.display !== 'none' &&
                       s.visibility !== 'hidden';
            }).map(el => ({
                tag: el.tagName,
                text: (
                    el.innerText ||
                    el.getAttribute('aria-label') ||
                    el.getAttribute('title') ||
                    ''
                ).trim().slice(0, 60),
                type: el.getAttribute('type')
            })).slice(0, 30)
        """)

    except Exception as exc:
        add_log(
            f"Login diagnostics failed: {exc}",
            "WARNING"
        )
        return []


def click_login_button(page):
    password = page.locator('input[type="password"]')

    if password.count() != 1:
        raise RuntimeError(
            f"Expected one password input; found {password.count()}."
        )

    # Find the nearest ancestor containing exactly one visible Login button.
    button_index = password.evaluate("""
        password => {
            let current = password.parentElement;

            while (current && current !== document.body) {
                const buttons = Array.from(
                    current.querySelectorAll(
                        'button, [role="button"], input[type="submit"]'
                    )
                ).filter(el => {
                    const r = el.getBoundingClientRect();
                    const s = getComputedStyle(el);

                    const text = (
                        el.innerText ||
                        el.getAttribute('aria-label') ||
                        el.value ||
                        ''
                    ).trim();

                    return r.width > 0 &&
                           r.height > 0 &&
                           s.display !== 'none' &&
                           s.visibility !== 'hidden' &&
                           /^login$/i.test(text);
                });

                if (buttons.length === 1) {
                    return Array.from(
                        document.querySelectorAll(
                            'button, [role="button"], input[type="submit"]'
                        )
                    ).indexOf(buttons[0]);
                }

                current = current.parentElement;
            }

            return -1;
        }
    """)

    if button_index < 0:
        raise RuntimeError(
            "Could not uniquely identify the Login button. "
            "No button was clicked."
        )

    buttons = page.locator(
        'button, [role="button"], input[type="submit"]'
    )

    button = buttons.nth(button_index)

    if not button.is_visible():
        raise RuntimeError("Identified Login button is not visible.")

    button.click(timeout=15000)
    add_log("Clicked the uniquely identified Login button.")


# ==================================================
# PROOFREADING DIAGNOSTICS
# ==================================================

def inspect_proofreading_page(page):
    yes_count = 0
    no_count = 0

    try:
        yes_count = page.get_by_role(
            "button",
            name=re.compile(r"^\s*Yes\s*$", re.I)
        ).count()

        no_count = page.get_by_role(
            "button",
            name=re.compile(r"^\s*No\s*$", re.I)
        ).count()

    except Exception as exc:
        add_log(
            f"Control inspection warning: {exc}",
            "WARNING"
        )

    pairs = min(yes_count, no_count)

    update_state(
        yes_controls=yes_count,
        no_controls=no_count,
        question_pairs=pairs,
        last_check=datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        current_url=page.url
    )

    add_log(
        f"Page diagnostics: Yes={yes_count}, "
        f"No={no_count}, pairs={pairs}"
    )


# ==================================================
# BROWSER SESSION
# ==================================================

def run_browser_session():
    if not SWECHA_PHONE or not SWECHA_PASSWORD:
        raise RuntimeError(
            "SWECHA_PHONE or SWECHA_PASSWORD is missing in Railway."
        )

    update_state(
        browser="Launching",
        login="Not checked",
        proofreading="Not checked",
        yes_controls=0,
        no_controls=0,
        question_pairs=0,
        last_restart=datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        current_url="",
        error=""
    )

    add_log("Starting one browser session.")

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(
            headless=True,
            args=["--no-sandbox"]
        )

        context = None

        try:
            update_state(browser="Browser launched")
            add_log("Chromium launched successfully.")

            context = browser.new_context(
                viewport={"width": 1440, "height": 1000}
            )

            page = context.new_page()

            add_log("Opening authorized staging login page.")
            safe_goto(page, LOGIN_URL)
            add_log("Staging login page opened.")

            phone_input = find_phone_input(page)
            password_input = find_password_input(page)

            if not phone_input:
                raise RuntimeError("Phone input not found.")

            if not password_input:
                raise RuntimeError("Password input not found.")

            add_log("Login fields located.")

            phone_input.fill(SWECHA_PHONE)
            password_input.fill(SWECHA_PASSWORD)

            diagnostics = inspect_login_controls(page)
            add_log(f"LOGIN CONTROL DIAGNOSTICS: {diagnostics}")

            click_login_button(page)

            try:
                page.wait_for_load_state(
                    "domcontentloaded",
                    timeout=15000
                )
            except PlaywrightTimeoutError:
                pass

            page.wait_for_timeout(3000)

            if page.locator('input[type="password"]').count() > 0:
                update_state(login="Login not confirmed")

                raise RuntimeError(
                    "Password field remains visible after login. "
                    "Check the login response."
                )

            update_state(login="Login appears successful")
            add_log("Login appears successful.")

            add_log("Opening proofreading page.")
            safe_goto(page, PROOFREADING_URL)

            page.wait_for_timeout(4000)

            update_state(proofreading="Page opened")
            add_log("Proofreading page opened.")

            # Monitor the page without making proofreading decisions.
            while not stop_event.is_set():

                if not check_staging_url(page.url):
                    raise RuntimeError(
                        "Browser navigated outside staging hostname."
                    )

                if page.is_closed():
                    raise RuntimeError("Browser page was closed.")

                inspect_proofreading_page(page)

                stop_event.wait(CHECK_INTERVAL)

        finally:
            add_log("Closing browser session.")

            if context:
                try:
                    context.close()
                except Exception:
                    pass

            try:
                browser.close()
            except Exception:
                pass

            add_log("Browser session closed.")


# ==================================================
# WORKER
# ==================================================

def worker_loop():
    update_state(running=True, error="")
    add_log("Background worker started.")

    try:
        run_browser_session()

    except Exception as exc:
        message = str(exc)
        update_state(error=message)
        add_log(
            f"Worker stopped because of error: {message}",
            "ERROR"
        )

    finally:
        update_state(
            running=False,
            browser="Stopped"
        )

        add_log(
            "Worker stopped. No automatic retry scheduled."
        )


# ==================================================
# START / STOP
# ==================================================

def start_worker():
    global worker_thread

    if worker_thread and worker_thread.is_alive():
        return False

    stop_event.clear()

    worker_thread = threading.Thread(
        target=worker_loop,
        daemon=True,
        name="SwechaBrowserWorker"
    )

    worker_thread.start()
    return True


def stop_worker():
    stop_event.set()


# ==================================================
# DASHBOARD
# ==================================================

PAGE = """
<!DOCTYPE html>
<html>
<head>
    <title>Swecha Agent</title>
    <meta name="viewport" content="width=device-width, initial-scale=1">

    <style>
        body {
            font-family: Arial, sans-serif;
            background: #f4f6f8;
            margin: 0;
            padding: 24px;
            color: #222;
        }

        .container {
            max-width: 950px;
            margin: auto;
        }

        .card {
            background: white;
            padding: 22px;
            margin-bottom: 18px;
            border-radius: 12px;
            box-shadow: 0 2px 8px rgba(0,0,0,.06);
        }

        .status {
            font-size: 20px;
            font-weight: bold;
        }

        .green { color: #16803c; }
        .red { color: #c62828; }

        button {
            border: 0;
            padding: 11px 18px;
            border-radius: 7px;
            cursor: pointer;
            font-size: 15px;
            margin: 4px;
        }

        .start { background: #16803c; color: white; }
        .stop { background: #c62828; color: white; }
        .logout { background: #555; color: white; }

        .diagnostic {
            display: grid;
            grid-template-columns: repeat(
                auto-fit,
                minmax(170px, 1fr)
            );
            gap: 12px;
        }

        .metric {
            background: #f1f4f7;
            padding: 14px;
            border-radius: 8px;
            overflow-wrap: anywhere;
        }

        .metric strong {
            display: block;
            font-size: 19px;
            margin-top: 8px;
        }

        .logs {
            background: #111827;
            color: #d1fae5;
            padding: 15px;
            border-radius: 8px;
            height: 350px;
            overflow-y: auto;
            white-space: pre-wrap;
            font-family: monospace;
            font-size: 12px;
        }

        .muted {
            color: #666;
            font-size: 13px;
        }

        .error {
            color: #c62828;
            overflow-wrap: anywhere;
        }

        .url {
            overflow-wrap: anywhere;
            font-size: 13px;
        }
    </style>
</head>

<body>
<div class="container">

    <div class="card">
        <h1>Swecha Agent</h1>

        <div class="status {{ 'green' if data.running else 'red' }}">
            {{ 'RUNNING' if data.running else 'STOPPED' }}
        </div>

        <br>

        <form method="POST" action="/start" style="display:inline">
            <input type="hidden" name="csrf_token" value="{{ token }}">
            <button class="start" type="submit">Start Agent</button>
        </form>

        <form method="POST" action="/stop" style="display:inline">
            <input type="hidden" name="csrf_token" value="{{ token }}">
            <button class="stop" type="submit">Stop Agent</button>
        </form>

        <form method="POST" action="/logout" style="display:inline">
            <input type="hidden" name="csrf_token" value="{{ token }}">
            <button class="logout" type="submit">Logout</button>
        </form>
    </div>

    <div class="card">
        <h2>Browser diagnostics</h2>

        <div class="diagnostic">
            <div class="metric">
                Yes controls
                <strong id="yes">{{ data.yes_controls }}</strong>
            </div>

            <div class="metric">
                No controls
                <strong id="no">{{ data.no_controls }}</strong>
            </div>

            <div class="metric">
                Question pairs
                <strong id="pairs">{{ data.question_pairs }} / 5</strong>
            </div>

            <div class="metric">
                Browser
                <strong id="browser">{{ data.browser }}</strong>
            </div>

            <div class="metric">
                Login
                <strong id="login">{{ data.login }}</strong>
            </div>

            <div class="metric">
                Proofreading page
                <strong id="proofreading">{{ data.proofreading }}</strong>
            </div>
        </div>

        <p>
            Current URL:
            <span class="url" id="current_url">{{ data.current_url }}</span>
        </p>

        <p>
            Last check:
            <span id="last_check">{{ data.last_check }}</span>
        </p>

        <p>
            Last browser start:
            <span id="last_restart">{{ data.last_restart }}</span>
        </p>

        <p>
            Completed batches:
            {{ data.completed_batches }}
        </p>

        <p class="error" id="error">{{ data.error }}</p>

        <p class="muted">
            Diagnostics only. A human reviewer must make proofreading
            decisions and submit reviewed work.
        </p>
    </div>

    <div class="card">
        <h2>Live worker logs</h2>

        <div class="logs" id="logs">{{ data.logs | join('\\n') }}</div>

        <p class="muted">
            Worker messages refresh automatically.
        </p>
    </div>

</div>

<script>
async function refreshDashboard() {
    try {
        const response = await fetch("/status");

        if (!response.ok) return;

        const d = await response.json();

        document.getElementById("yes").textContent = d.yes_controls;
        document.getElementById("no").textContent = d.no_controls;

        document.getElementById("pairs").textContent =
            d.question_pairs + " / 5";

        document.getElementById("browser").textContent = d.browser;
        document.getElementById("login").textContent = d.login;

        document.getElementById("proofreading").textContent =
            d.proofreading;

        document.getElementById("current_url").textContent =
            d.current_url || "";

        document.getElementById("last_check").textContent =
            d.last_check;

        document.getElementById("last_restart").textContent =
            d.last_restart;

        document.getElementById("error").textContent =
            d.error || "";

        const logBox = document.getElementById("logs");

        const wasAtBottom =
            logBox.scrollTop + logBox.clientHeight >=
            logBox.scrollHeight - 30;

        logBox.textContent = d.logs.join("\\n");

        if (wasAtBottom) {
            logBox.scrollTop = logBox.scrollHeight;
        }

    } catch (e) {
        // Keep dashboard available if refresh fails.
    }
}

setInterval(refreshDashboard, 3000);
</script>

</body>
</html>
"""


LOGIN_PAGE = """
<!DOCTYPE html>
<html>
<head>
    <title>Swecha Agent Login</title>
    <meta name="viewport" content="width=device-width, initial-scale=1">

    <style>
        body {
            font-family: Arial, sans-serif;
            background: #f4f6f8;
            padding: 30px;
        }

        .card {
            background: white;
            max-width: 400px;
            margin: 60px auto;
            padding: 25px;
            border-radius: 12px;
        }

        input {
            width: 100%;
            box-sizing: border-box;
            padding: 12px;
            margin: 8px 0 16px;
        }

        button {
            width: 100%;
            padding: 12px;
            background: #16803c;
            color: white;
            border: 0;
            border-radius: 7px;
        }

        .error { color: #c62828; }
    </style>
</head>

<body>
<div class="card">
    <h2>Swecha Agent Login</h2>

    {% for message in messages %}
        <p class="error">{{ message }}</p>
    {% endfor %}

    <form method="POST" action="/login">
        <input type="hidden" name="csrf_token" value="{{ token }}">

        <label>Username</label>
        <input
            name="username"
            required
            autocomplete="username"
        >

        <label>Password</label>
        <input
            type="password"
            name="password"
            required
            autocomplete="current-password"
        >

        <button type="submit">Login</button>
    </form>
</div>
</body>
</html>
"""


# ==================================================
# ROUTES
# ==================================================

@app.route("/")
@login_required
def dashboard():
    return render_template_string(
        PAGE,
        data=get_state(),
        token=csrf_token()
    )


@app.route("/login", methods=["GET", "POST"])
def login():
    messages = []

    if request.method == "POST":

        if not valid_csrf():
            messages.append(
                "Invalid session token. Refresh and try again."
            )

        elif not CONTROL_USERNAME or not CONTROL_PASSWORD:
            messages.append(
                "Dashboard credentials are not configured."
            )

        else:
            username = request.form.get("username", "")
            password = request.form.get("password", "")

            valid_user = secrets.compare_digest(
                username, CONTROL_USERNAME
            )

            valid_password = secrets.compare_digest(
                password, CONTROL_PASSWORD
            )

            if valid_user and valid_password:
                session.clear()
                session.permanent = True
                session["authenticated"] = True
                csrf_token()

                return redirect(url_for("dashboard"))

            messages.append("Invalid username or password.")

    return render_template_string(
        LOGIN_PAGE,
        token=csrf_token(),
        messages=messages
    )


@app.route("/start", methods=["POST"])
@login_required
def start():
    if not valid_csrf():
        return "Invalid CSRF token", 400

    if start_worker():
        add_log("Agent start requested.")
    else:
        add_log(
            "Worker is already running.",
            "WARNING"
        )

    return redirect(url_for("dashboard"))


@app.route("/stop", methods=["POST"])
@login_required
def stop():
    if not valid_csrf():
        return "Invalid CSRF token", 400

    stop_worker()
    add_log("Agent stop requested.")

    return redirect(url_for("dashboard"))


@app.route("/logout", methods=["POST"])
@login_required
def logout():
    if not valid_csrf():
        return "Invalid CSRF token", 400

    session.clear()
    return redirect(url_for("login"))


@app.route("/status")
@login_required
def status():
    return jsonify(get_state())


# ==================================================
# MAIN
# ==================================================

if __name__ == "__main__":
    app.run(
        host=APP_HOST,
        port=APP_PORT,
        debug=False
    )


import os
import re
import time
import secrets
import threading
from collections import deque
from datetime import datetime
from functools import wraps

from flask import (
    Flask, request, session, redirect, url_for,
    render_template_string, jsonify, abort
)
from playwright.sync_api import sync_playwright


# ============================================================
# CONFIGURATION
# ============================================================

BASE_URL = "https://corpus.swecha.org"
LOGIN_URL = BASE_URL + "/login"
PROOFREADING_URL = BASE_URL + "/tools/audio-proofreading"

ALLOWED_HOST = "corpus.swecha.org"

CONTROL_USERNAME = os.getenv("CONTROL_USERNAME", "")
CONTROL_PASSWORD = os.getenv("CONTROL_PASSWORD", "")

SWECHA_PHONE = os.getenv("SWECHA_PHONE", "")
SWECHA_PASSWORD = os.getenv("SWECHA_PASSWORD", "")

SECRET_KEY = os.getenv("FLASK_SECRET_KEY") or secrets.token_hex(32)

RESTART_INTERVAL = 600
POLL_INTERVAL = 2

MAX_LOG_LINES = 300

# ============================================================
# FLASK APP
# ============================================================

app = Flask(__name__)
app.secret_key = SECRET_KEY

app.config.update(
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SECURE=True,
    SESSION_COOKIE_SAMESITE="Lax",
    PERMANENT_SESSION_LIFETIME=3600,
)

# ============================================================
# SHARED WORKER STATE
# ============================================================

state_lock = threading.Lock()
log_lock = threading.Lock()

logs = deque(maxlen=MAX_LOG_LINES)

worker_thread = None
stop_event = threading.Event()

state = {
    "running": False,
    "message": "Agent stopped.",
    "yes_count": 0,
    "no_count": 0,
    "questions": 0,
    "completed_batches": 0,
    "last_check": "Never",
    "last_restart": "Never",
    "browser_status": "Not started",
    "login_status": "Not checked",
    "page_status": "Not checked",
}


def add_log(message, level="INFO"):
    """Add a timestamped, dashboard-visible log message."""

    timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    # Avoid accidentally logging credentials.
    safe_message = str(message)

    for secret in (SWECHA_PHONE, SWECHA_PASSWORD,
                   CONTROL_USERNAME, CONTROL_PASSWORD):
        if secret:
            safe_message = safe_message.replace(secret, "[REDACTED]")

    line = f"{timestamp} [{level}] {safe_message}"

    with log_lock:
        logs.append(line)

    print(line, flush=True)


def update_state(**kwargs):
    with state_lock:
        state.update(kwargs)


def get_state():
    with state_lock:
        return dict(state)


# ============================================================
# AUTHENTICATION AND CSRF
# ============================================================

def get_csrf_token():
    if "csrf_token" not in session:
        session["csrf_token"] = secrets.token_urlsafe(32)

    return session["csrf_token"]


def check_csrf():
    supplied = request.form.get("csrf_token") or request.headers.get(
        "X-CSRF-Token", ""
    )

    expected = session.get("csrf_token", "")

    if not expected or not secrets.compare_digest(supplied, expected):
        abort(403)


def login_required(function):
    @wraps(function)
    def wrapper(*args, **kwargs):
        if not session.get("authenticated"):
            if request.path.startswith("/api/"):
                return jsonify({"error": "Not logged in"}), 401

            return redirect(url_for("login"))

        return function(*args, **kwargs)

    return wrapper


LOGIN_TEMPLATE = """
<!DOCTYPE html>
<html>
<head>
    <meta name="viewport" content="width=device-width, initial-scale=1">
    <title>Swecha Agent Login</title>
    <style>
        body {
            background: #111827;
            color: white;
            font-family: Arial, sans-serif;
            display: flex;
            justify-content: center;
            align-items: center;
            min-height: 100vh;
            margin: 0;
        }
        .panel {
            width: 330px;
            padding: 28px;
            background: #1f2937;
            border-radius: 14px;
        }
        input, button {
            width: 100%;
            box-sizing: border-box;
            padding: 12px;
            margin-top: 12px;
            border-radius: 7px;
            border: 1px solid #374151;
        }
        input {
            background: #111827;
            color: white;
        }
        button {
            background: #2563eb;
            color: white;
            border: none;
            cursor: pointer;
        }
        .error { color: #f87171; }
    </style>
</head>
<body>
    <div class="panel">
        <h2>Swecha Agent</h2>
        <p>Dashboard login</p>

        {% if error %}
            <p class="error">{{ error }}</p>
        {% endif %}

        <form method="POST">
            <input type="hidden" name="csrf_token" value="{{ csrf }}">

            <input name="username"
                   placeholder="Dashboard username"
                   autocomplete="username"
                   required>

            <input name="password"
                   type="password"
                   placeholder="Dashboard password"
                   autocomplete="current-password"
                   required>

            <button type="submit">Login</button>
        </form>
    </div>
</body>
</html>
"""


@app.route("/login", methods=["GET", "POST"])
def login():
    error = None
    csrf = get_csrf_token()

    if request.method == "POST":
        check_csrf()

        username = request.form.get("username", "")
        password = request.form.get("password", "")

        if (
            CONTROL_USERNAME
            and CONTROL_PASSWORD
            and secrets.compare_digest(username, CONTROL_USERNAME)
            and secrets.compare_digest(password, CONTROL_PASSWORD)
        ):
            session.clear()
            session["authenticated"] = True
            session["csrf_token"] = secrets.token_urlsafe(32)
            session.permanent = True

            return redirect(url_for("dashboard"))

        error = "Incorrect dashboard username or password."

    return render_template_string(
        LOGIN_TEMPLATE,
        error=error,
        csrf=csrf,
    )


@app.route("/logout", methods=["POST"])
@login_required
def logout():
    check_csrf()
    session.clear()
    return redirect(url_for("login"))


# ============================================================
# DASHBOARD
# ============================================================

DASHBOARD_TEMPLATE = """
<!DOCTYPE html>
<html>
<head>
    <meta name="viewport" content="width=device-width, initial-scale=1">
    <title>Swecha Agent</title>

    <style>
        * { box-sizing: border-box; }

        body {
            margin: 0;
            padding: 22px;
            background: #0b1120;
            color: #e5e7eb;
            font-family: Arial, sans-serif;
        }

        .container {
            max-width: 1050px;
            margin: auto;
        }

        .panel {
            background: #172033;
            border: 1px solid #293449;
            border-radius: 12px;
            padding: 18px;
            margin-bottom: 16px;
        }

        h1 { margin-top: 0; }

        .status {
            font-size: 20px;
            font-weight: bold;
        }

        .green { color: #4ade80; }
        .red { color: #f87171; }
        .yellow { color: #facc15; }

        .buttons {
            display: flex;
            gap: 10px;
            flex-wrap: wrap;
        }

        button {
            border: 0;
            border-radius: 7px;
            padding: 11px 18px;
            cursor: pointer;
            color: white;
            font-weight: bold;
        }

        .start { background: #15803d; }
        .stop { background: #b91c1c; }
        .logout { background: #475569; }

        .logbox {
            height: 360px;
            overflow-y: auto;
            background: #080d18;
            border: 1px solid #293449;
            border-radius: 8px;
            padding: 12px;
            font-family: monospace;
            font-size: 12px;
            white-space: pre-wrap;
            overflow-wrap: anywhere;
        }

        .metric {
            display: inline-block;
            margin: 8px 20px 8px 0;
        }

        .small {
            color: #9ca3af;
            font-size: 13px;
        }

        a { color: #93c5fd; }
    </style>
</head>

<body>
<div class="container">

    <div class="panel">
        <h1>Swecha Agent</h1>
        <div id="mainStatus" class="status yellow">Loading...</div>
        <p id="message">Connecting to agent...</p>

        <div class="buttons">
            <button class="start" onclick="sendAction('/api/start')">
                Start Agent
            </button>

            <button class="stop" onclick="sendAction('/api/stop')">
                Stop Agent
            </button>

            <form method="POST" action="/logout">
                <input type="hidden" name="csrf_token" value="{{ csrf }}">
                <button class="logout" type="submit">Logout</button>
            </form>
        </div>
    </div>

    <div class="panel">
        <h2>Browser diagnostics</h2>

        <div class="metric">
            <strong>Yes controls:</strong>
            <span id="yesCount">0</span>
        </div>

        <div class="metric">
            <strong>No controls:</strong>
            <span id="noCount">0</span>
        </div>

        <div class="metric">
            <strong>Question pairs:</strong>
            <span id="questions">0 / 5</span>
        </div>

        <p>Browser: <span id="browserStatus">Not started</span></p>
        <p>Login: <span id="loginStatus">Not checked</span></p>
        <p>Proofreading page: <span id="pageStatus">Not checked</span></p>
        <p>Last check: <span id="lastCheck">Never</span></p>
        <p>Last browser restart: <span id="lastRestart">Never</span></p>
        <p>Completed batches: <span id="batches">0</span></p>
    </div>

    <div class="panel">
        <h2>Live worker logs</h2>
        <p class="small">
            New browser and worker messages will appear here automatically.
        </p>

        <div id="logs" class="logbox">Waiting for logs...</div>

        <div class="buttons" style="margin-top:12px">
            <button class="logout" onclick="refreshLogs()">Refresh logs</button>
            <button class="logout" onclick="clearLogs()">Clear display</button>
        </div>
    </div>

    <div class="panel small">
        Monitoring only. This dashboard does not make proofreading decisions
        or submit answers. Staging website:
        <a href="https://corpus.swecha.org/tools/audio-proofreading"
           target="_blank" rel="noopener">
           Open Audio Proofreading
        </a>
    </div>

</div>

<script>
const csrfToken = {{ csrf | tojson }};

async function sendAction(path) {
    try {
        const response = await fetch(path, {
            method: "POST",
            headers: { "X-CSRF-Token": csrfToken }
        });

        const result = await response.json();

        if (!response.ok) {
            alert(result.error || "Request failed");
        }

        refreshStatus();
        refreshLogs();
    } catch (error) {
        alert("Could not contact the dashboard.");
    }
}

let previousLogs = "";

async function refreshStatus() {
    try {
        const response = await fetch("/api/status");
        if (!response.ok) return;

        const s = await response.json();

        const main = document.getElementById("mainStatus");
        main.textContent = s.running ? "RUNNING" : "STOPPED";
        main.className = "status " + (s.running ? "green" : "red");

        document.getElementById("message").textContent = s.message;
        document.getElementById("yesCount").textContent = s.yes_count;
        document.getElementById("noCount").textContent = s.no_count;
        document.getElementById("questions").textContent =
            s.questions + " / 5";

        document.getElementById("browserStatus").textContent =
            s.browser_status;
        document.getElementById("loginStatus").textContent =
            s.login_status;
        document.getElementById("pageStatus").textContent =
            s.page_status;
        document.getElementById("lastCheck").textContent = s.last_check;
        document.getElementById("lastRestart").textContent = s.last_restart;
        document.getElementById("batches").textContent =
            s.completed_batches;

    } catch (error) {
        document.getElementById("message").textContent =
            "Unable to read worker status.";
    }
}

async function refreshLogs() {
    try {
        const response = await fetch("/api/logs");
        if (!response.ok) return;

        const data = await response.json();
        const box = document.getElementById("logs");

        const newContent = data.logs.join("\\n");

        if (newContent !== previousLogs) {
            box.textContent = newContent || "No logs yet.";
            box.scrollTop = box.scrollHeight;
            previousLogs = newContent;
        }
    } catch (error) {
        // The next polling cycle will retry.
    }
}

async function clearLogs() {
    try {
        await fetch("/api/logs/clear", {
            method: "POST",
            headers: { "X-CSRF-Token": csrfToken }
        });

        previousLogs = "";
        refreshLogs();
    } catch (error) {}
}

refreshStatus();
refreshLogs();

setInterval(refreshStatus, 3000);
setInterval(refreshLogs, 3000);
</script>

</body>
</html>
"""


@app.route("/")
@login_required
def dashboard():
    return render_template_string(
        DASHBOARD_TEMPLATE,
        csrf=get_csrf_token(),
    )


# ============================================================
# API ENDPOINTS
# ============================================================

@app.route("/api/status")
@login_required
def api_status():
    return jsonify(get_state())


@app.route("/api/logs")
@login_required
def api_logs():
    with log_lock:
        current_logs = list(logs)

    return jsonify({"logs": current_logs})


@app.route("/api/logs/clear", methods=["POST"])
@login_required
def clear_logs():
    check_csrf()

    with log_lock:
        logs.clear()

    return jsonify({"success": True})


@app.route("/api/start", methods=["POST"])
@login_required
def start_agent():
    check_csrf()

    global worker_thread

    if worker_thread and worker_thread.is_alive():
        return jsonify({
            "success": True,
            "message": "Worker is already running."
        })

    if not SWECHA_PHONE or not SWECHA_PASSWORD:
        add_log("Missing SWECHA_PHONE or SWECHA_PASSWORD environment variable.", "ERROR")
        return jsonify({
            "error": "Swecha login environment variables are missing."
        }), 400

    stop_event.clear()

    worker_thread = threading.Thread(
        target=worker_loop,
        daemon=True,
        name="SwechaBrowserWorker",
    )

    worker_thread.start()

    add_log("Agent start requested.")

    return jsonify({
        "success": True,
        "message": "Agent started."
    })


@app.route("/api/stop", methods=["POST"])
@login_required
def stop_agent():
    check_csrf()

    stop_event.set()

    update_state(
        running=False,
        message="Stop requested. Browser is closing.",
    )

    add_log("Stop requested by dashboard user.")

    return jsonify({
        "success": True,
        "message": "Stop requested."
    })


# ============================================================
# PLAYWRIGHT HELPERS
# ============================================================

def check_allowed_url(page):
    """Prevent the browser from working on another hostname."""

    from urllib.parse import urlparse

    hostname = urlparse(page.url).hostname

    if hostname != ALLOWED_HOST:
        raise RuntimeError(
            "Navigation blocked: browser left the approved staging host."
        )


def first_visible(page, selectors):
    for selector in selectors:
        locator = page.locator(selector)

        try:
            count = locator.count()

            for index in range(min(count, 10)):
                item = locator.nth(index)

                if item.is_visible():
                    return item

        except Exception:
            continue

    return None


def safe_error(error):
    """Return a short error message without credentials."""

    message = str(error).replace("\\n", " ")

    for secret in (SWECHA_PHONE, SWECHA_PASSWORD):
        if secret:
            message = message.replace(secret, "[REDACTED]")

    return message[:350]


def inspect_yes_no_controls(page):
    """
    Inspect visible buttons only.

    Does not read transcripts, audio contents, cookies,
    passwords, or other form values.
    """

    result = page.locator(
        "button, [role='button']"
    ).evaluate_all("""
        elements => {
            const visible = elements.filter(el => {
                const rect = el.getBoundingClientRect();
                const style = window.getComputedStyle(el);

                return rect.width > 0 &&
                       rect.height > 0 &&
                       style.display !== 'none' &&
                       style.visibility !== 'hidden';
            });

            const labels = visible.map(el => {
                return (
                    el.innerText ||
                    el.getAttribute('aria-label') ||
                    el.getAttribute('title') ||
                    ''
                ).trim().slice(0, 60);
            });

            const isYes = text =>
                /(^|\\\\W)yes($|\\\\W)/i.test(text);

            const isNo = text =>
                /(^|\\\\W)no($|\\\\W)/i.test(text);

            return {
                yes: labels.filter(isYes).length,
                no: labels.filter(isNo).length,
                examples: labels.filter(
                    text => isYes(text) || isNo(text)
                ).slice(0, 12)
            };
        }
    """)

    return result


# ============================================================
# BROWSER SESSION
# ============================================================

def run_browser_session():
    session_start = time.time()

    add_log("Starting Playwright browser session.")

    update_state(
        browser_status="Starting browser...",
        login_status="Not checked",
        page_status="Not checked",
        message="Launching headless browser.",
        yes_count=0,
        no_count=0,
        questions=0,
    )

    with sync_playwright() as playwright:

        browser = playwright.chromium.launch(
            headless=True,
            args=["--no-sandbox", "--disable-dev-shm-usage"],
        )

        context = browser.new_context(
            viewport={"width": 1440, "height": 1000},
        )

        page = context.new_page()
        page.set_default_timeout(15000)

        update_state(browser_status="Browser launched")
        add_log("Chromium launched successfully.")

        try:
            # --------------------------------------------
            # Open staging login page
            # --------------------------------------------

            add_log("Opening staging login page.")

            page.goto(
                LOGIN_URL,
                wait_until="domcontentloaded",
                timeout=45000,
            )

            check_allowed_url(page)

            update_state(page_status="Staging login page opened")
            add_log("Staging login page opened.")

            page.wait_for_timeout(1500)

            # --------------------------------------------
            # Find login inputs
            # --------------------------------------------

            phone_input = first_visible(page, [
                'input[placeholder*="phone" i]',
                'input[name*="phone" i]',
                'input[type="tel"]',
                'input[type="text"]',
            ])

            password_input = first_visible(page, [
                'input[type="password"]',
                'input[name*="password" i]',
            ])

            if phone_input is None:
                raise RuntimeError(
                    "Could not locate the staging phone-number input."
                )

            if password_input is None:
                raise RuntimeError(
                    "Could not locate the staging password input."
                )

            add_log("Login form inputs located.")

            # --------------------------------------------
            # Fill and submit login form
            # --------------------------------------------

            phone_input.fill(SWECHA_PHONE)
            password_input.fill(SWECHA_PASSWORD)

            login_button = first_visible(page, [
                'button[type="submit"]',
                'input[type="submit"]',
            ])

            if login_button is None:
                raise RuntimeError(
                    "Could not locate the staging login submit button."
                )

            add_log("Submitting staging login form.")

            login_button.click()

            page.wait_for_timeout(5000)
            check_allowed_url(page)

            # Check whether the login form is still visible.
            password_still_visible = first_visible(page, [
                'input[type="password"]',
            ])

            if password_still_visible is not None:
                update_state(login_status="Login not confirmed")
                add_log(
                    "Login may not have succeeded. Check the staging login page and selectors.",
                    "WARNING",
                )
            else:
                update_state(login_status="Login appears successful")
                add_log("Staging login appears successful.")

            # --------------------------------------------
            # Open proofreading page
            # --------------------------------------------

            add_log("Opening Audio Proofreading page.")

            page.goto(
                PROOFREADING_URL,
                wait_until="domcontentloaded",
                timeout=45000,
            )

            check_allowed_url(page)
            page.wait_for_timeout(4000)

            update_state(page_status="Audio Proofreading page opened")
            add_log("Audio Proofreading page opened.")

            # --------------------------------------------
            # Monitor controls without clicking them
            # --------------------------------------------

            add_log(
                "Monitoring visible Yes/No controls. "
                "No answers will be selected or submitted."
            )

            update_state(
                message="Monitoring proofreading controls.",
            )

            while not stop_event.is_set():

                if time.time() - session_start >= RESTART_INTERVAL:
                    add_log("Browser restart interval reached.")
                    break

                check_allowed_url(page)

                counts = inspect_yes_no_controls(page)

                yes_count = counts["yes"]
                no_count = counts["no"]

                question_count = min(
                    yes_count,
                    no_count,
                    5,
                )

                now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

                update_state(
                    yes_count=yes_count,
                    no_count=no_count,
                    questions=question_count,
                    last_check=now,
                    message=(
                        f"Detected {question_count} of 5 "
                        "Yes/No question pairs."
                    ),
                )

                if question_count > 0:
                    add_log(
                        f"Detected {yes_count} Yes controls and "
                        f"{no_count} No controls. "
                        f"Question pairs: {question_count}/5."
                    )
                else:
                    add_log(
                        "No visible Yes/No button pairs detected. "
                        f"Visible matching labels: {counts['examples']}"
                    )

                page.wait_for_timeout(POLL_INTERVAL * 1000)

        finally:
            add_log("Closing browser session.")

            try:
                context.close()
            except Exception:
                pass

            try:
                browser.close()
            except Exception:
                pass

            update_state(browser_status="Browser closed")


# ============================================================
# BACKGROUND WORKER
# ============================================================

def worker_loop():
    add_log("Background worker started.")

    update_state(
        running=True,
        message="Starting browser worker.",
    )

    try:
        while not stop_event.is_set():

            try:
                now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

                update_state(
                    running=True,
                    last_restart=now,
                    message="Starting browser session.",
                )

                run_browser_session()

                if stop_event.is_set():
                    break

                add_log("Browser session ended. Restarting shortly.")

                for _ in range(5):
                    if stop_event.is_set():
                        break
                    time.sleep(1)

            except Exception as error:
                add_log(
                    "Browser worker error: " + safe_error(error),
                    "ERROR",
                )

                update_state(
                    message="Browser error. Check live worker logs.",
                )

                for _ in range(10):
                    if stop_event.is_set():
                        break
                    time.sleep(1)

    finally:
        update_state(
            running=False,
            message="Agent stopped.",
            yes_count=0,
            no_count=0,
            questions=0,
        )

        add_log("Background worker stopped.")


# ============================================================
# STARTUP
# ============================================================

@app.route("/health")
def health():
    return jsonify({
        "status": "ok",
        "service": "SwechaAgent",
    })


if __name__ == "__main__":
    app.run(
        host="0.0.0.0",
        port=int(os.getenv("PORT", "5000")),
        debug=False,
        threaded=True,
    )

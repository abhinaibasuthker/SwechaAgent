
import os
import time
import threading
import traceback

from flask import Flask, request, redirect, session, render_template_string
from werkzeug.security import check_password_hash
from playwright.sync_api import sync_playwright, TimeoutError as PlaywrightTimeoutError


# --------------------------------------------------
# CONFIGURATION
# --------------------------------------------------

CONTROL_USERNAME = os.getenv("CONTROL_USERNAME", "")
CONTROL_PASSWORD = os.getenv("CONTROL_PASSWORD", "")
FLASK_SECRET_KEY = os.getenv("FLASK_SECRET_KEY", "change-this-secret")

SWECHA_PHONE = os.getenv("SWECHA_PHONE", "")
SWECHA_PASSWORD = os.getenv("SWECHA_PASSWORD", "")

BASE_URL = "https://corpus.swecha.org"
TARGET_URL = BASE_URL + "/tools/audio-proofreading"

RESTART_INTERVAL = 600  # 10 minutes


# --------------------------------------------------
# FLASK APP
# --------------------------------------------------

app = Flask(__name__)
app.secret_key = FLASK_SECRET_KEY

state_lock = threading.Lock()
worker_thread = None
stop_event = threading.Event()

state = {
    "running": False,
    "message": "Ready. Sign in to the dashboard and press Start.",
    "started_at": None,
    "last_restart": None,
    "completed_batches": 0,
}


def update_state(**kwargs):
    with state_lock:
        state.update(kwargs)


def get_state():
    with state_lock:
        return dict(state)


# --------------------------------------------------
# DASHBOARD LOGIN
# --------------------------------------------------

def dashboard_authenticated():
    return session.get("authenticated") is True


LOGIN_HTML = """
<!DOCTYPE html>
<html>
<head>
    <title>Swecha Control Login</title>
    <meta name="viewport" content="width=device-width, initial-scale=1">
    <style>
        body {
            background: #101827;
            color: white;
            font-family: Arial, sans-serif;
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
            box-sizing: border-box;
            width: 100%;
            padding: 12px;
            margin-top: 12px;
            border-radius: 7px;
            border: 0;
        }
        button {
            background: #2563eb;
            color: white;
            cursor: pointer;
            font-weight: bold;
        }
        .error { color: #f87171; }
    </style>
</head>
<body>
<div class="box">
    <h2>Swecha Control</h2>
    <form method="POST">
        <input name="username" placeholder="Dashboard username" required>
        <input name="password" type="password"
               placeholder="Dashboard password" required>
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
    <meta name="viewport" content="width=device-width, initial-scale=1">
    <meta http-equiv="refresh" content="3">
    <style>
        body {
            background: #101827;
            color: white;
            font-family: Arial, sans-serif;
            margin: 0;
            padding: 25px;
        }
        .container {
            max-width: 650px;
            margin: auto;
        }
        .card {
            background: #1d293b;
            padding: 22px;
            border-radius: 14px;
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
        .start { background: #16a34a; }
        .stop { background: #dc2626; }
        .logout { background: #475569; }
        a { color: #93c5fd; }
    </style>
</head>
<body>
<div class="container">
    <h1>Swecha Agent</h1>

    <div class="card">
        <div class="status">{{ "RUNNING" if data.running else "STOPPED" }}</div>
        <p class="message">{{ data.message }}</p>
        <p>Completed batches: {{ data.completed_batches }}</p>
        <p>Last browser restart: {{ data.last_restart or "Not yet restarted" }}</p>
    </div>

    <div class="card">
        <form method="POST" action="/start" style="display:inline">
            <button class="start">START</button>
        </form>
        <form method="POST" action="/stop" style="display:inline">
            <button class="stop">STOP</button>
        </form>
        <form method="POST" action="/logout" style="display:inline">
            <button class="logout">LOG OUT</button>
        </form>
    </div>

    <div class="card">
        <p>Staging site:</p>
        <a href="{{ target_url }}" target="_blank">{{ target_url }}</a>
    </div>
</div>
</body>
</html>
"""


@app.route("/", methods=["GET", "POST"])
def index():
    if dashboard_authenticated():
        return render_template_string(
            DASHBOARD_HTML,
            data=get_state(),
            target_url=TARGET_URL
        )

    error = ""

    if request.method == "POST":
        username = request.form.get("username", "")
        password = request.form.get("password", "")

        if (
            username == CONTROL_USERNAME
            and password == CONTROL_PASSWORD
            and CONTROL_USERNAME
            and CONTROL_PASSWORD
        ):
            session["authenticated"] = True
            return redirect("/")

        error = "Incorrect dashboard login."

    return render_template_string(LOGIN_HTML, error=error)


@app.route("/logout", methods=["POST"])
def logout():
    session.clear()
    return redirect("/")


# --------------------------------------------------
# SWECHA LOGIN
# --------------------------------------------------

def sign_in(page):
    if not SWECHA_PHONE or not SWECHA_PASSWORD:
        raise RuntimeError("Swecha credentials are missing from Railway variables.")

    phone = page.locator(
        'input[placeholder="Enter 10-digit phone number"]'
    )

    password = page.locator(
        'input[placeholder="Enter your password"]'
    )

    if phone.count() != 1 or password.count() != 1:
        raise RuntimeError("Could not uniquely identify the Swecha login fields.")

    phone.fill(SWECHA_PHONE.strip())
    password.fill(SWECHA_PASSWORD)

    page.wait_for_timeout(1000)

    login_buttons = page.locator('button[type="submit"]').filter(
        has_text="Login"
    )

    enabled_button = None

    for i in range(login_buttons.count()):
        candidate = login_buttons.nth(i)

        if candidate.is_visible() and candidate.is_enabled():
            enabled_button = candidate

    if enabled_button is None:
        raise RuntimeError("No enabled Login button found after entering credentials.")

    update_state(message="Submitting Swecha staging login...")

    enabled_button.click()

    try:
        page.wait_for_function(
            """() => {
                const password = document.querySelector(
                    'input[placeholder="Enter your password"]'
                );
                return !password || password.offsetParent === null;
            }""",
            timeout=15000
        )
    except PlaywrightTimeoutError:
        pass

    page.wait_for_timeout(2000)

    if "corpus.swecha.org" not in page.url:
        raise RuntimeError("Unexpected redirect after Swecha login.")

    password_still_visible = (
        page.locator('input[placeholder="Enter your password"]').count() > 0
        and page.locator('input[placeholder="Enter your password"]').first.is_visible()
    )

    if password_still_visible:
        raise RuntimeError(
            "Login form is still visible. Check the staging login response."
        )

    update_state(message="Swecha login appears successful.")


# --------------------------------------------------
# BROWSER SESSION
# --------------------------------------------------

def run_browser_session(playwright):
    browser = playwright.chromium.launch(
        headless=True,
        args=["--no-sandbox"]
    )

    context = browser.new_context()
    page = context.new_page()

    try:
        update_state(message="Opening Swecha staging site...")

        page.goto(
            TARGET_URL,
            wait_until="domcontentloaded",
            timeout=60000
        )

        if "corpus.swecha.org" not in page.url:
            raise RuntimeError("Unexpected website host. Stopping for safety.")

        if "/login" in page.url:
            sign_in(page)

        update_state(message="Opening audio proofreading page...")

        page.goto(
            TARGET_URL,
            wait_until="domcontentloaded",
            timeout=60000
        )

        if "corpus.swecha.org" not in page.url:
            raise RuntimeError("Unexpected redirect. Stopping for safety.")

        if "/login" in page.url:
            raise RuntimeError("Session is not authenticated.")

        update_state(
            running=True,
            message="Browser is ready on the staging proofreading page."
        )

        # Keep the browser session alive until stop or restart.
        while not stop_event.is_set():
            page.wait_for_timeout(1000)

            if "corpus.swecha.org" not in page.url:
                raise RuntimeError("Browser navigated outside the allowed staging host.")

        return

    finally:
        try:
            context.close()
        except Exception:
            pass

        try:
            browser.close()
        except Exception:
            pass


# --------------------------------------------------
# BACKGROUND WORKER
# --------------------------------------------------

def browser_worker():
    update_state(
        running=True,
        message="Starting browser...",
        started_at=time.strftime("%Y-%m-%d %H:%M:%S")
    )

    try:
        with sync_playwright() as playwright:
            while not stop_event.is_set():

                update_state(message="Starting a new browser session...")

                try:
                    run_browser_session(playwright)

                except Exception as exc:
                    update_state(
                        running=False,
                        message=f"Browser error: {str(exc)}"
                    )
                    break

                if stop_event.is_set():
                    break

                update_state(
                    last_restart=time.strftime("%Y-%m-%d %H:%M:%S"),
                    message="Restarting browser after 10-minute session."
                )

                # Wait before restarting; stop can interrupt this wait.
                if stop_event.wait(RESTART_INTERVAL):
                    break

    except Exception as exc:
        update_state(
            running=False,
            message=f"Worker error: {str(exc)}"
        )

    finally:
        update_state(running=False)


# --------------------------------------------------
# START / STOP
# --------------------------------------------------

@app.route("/start", methods=["POST"])
def start():
    global worker_thread

    if not dashboard_authenticated():
        return redirect("/")

    if worker_thread and worker_thread.is_alive():
        update_state(message="Browser is already running.")
        return redirect("/")

    if not SWECHA_PHONE or not SWECHA_PASSWORD:
        update_state(message="Set SWECHA_PHONE and SWECHA_PASSWORD in Railway.")
        return redirect("/")

    stop_event.clear()

    worker_thread = threading.Thread(
        target=browser_worker,
        daemon=True
    )

    worker_thread.start()

    update_state(message="Browser startup requested.")
    return redirect("/")


@app.route("/stop", methods=["POST"])
def stop():
    if not dashboard_authenticated():
        return redirect("/")

    stop_event.set()

    update_state(
        running=False,
        message="Stop requested. Browser is shutting down."
    )

    return redirect("/")


@app.route("/health")
def health():
    return {"status": "ok"}


# --------------------------------------------------
# GUNICORN ENTRY POINT
# --------------------------------------------------

if __name__ == "__main__":
    app.run(
        host="0.0.0.0",
        port=int(os.getenv("PORT", "5000"))
    )

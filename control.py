
import os
import time
import threading
from datetime import datetime

from flask import (
    Flask, request, redirect, session,
    render_template_string
)
from playwright.sync_api import (
    sync_playwright,
    TimeoutError as PlaywrightTimeoutError
)


# ==================================================
# CONFIGURATION
# ==================================================

CONTROL_USERNAME = os.getenv("CONTROL_USERNAME", "")
CONTROL_PASSWORD = os.getenv("CONTROL_PASSWORD", "")
FLASK_SECRET_KEY = os.getenv("FLASK_SECRET_KEY", "change-this-secret")

SWECHA_PHONE = os.getenv("SWECHA_PHONE", "")
SWECHA_PASSWORD = os.getenv("SWECHA_PASSWORD", "")

BASE_URL = "https://corpus.swecha.org"
TARGET_URL = BASE_URL + "/tools/audio-proofreading"

RESTART_INTERVAL = 600
INITIAL_LOAD_TIMEOUT = 10
NEXT_BATCH_LOAD_TIMEOUT = 8
POLL_INTERVAL = 1


# ==================================================
# FLASK
# ==================================================

app = Flask(__name__)
app.secret_key = FLASK_SECRET_KEY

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


# ==================================================
# DASHBOARD LOGIN
# ==================================================

def authenticated():
    return session.get("authenticated") is True


LOGIN_HTML = """
<!DOCTYPE html>
<html>
<head>
<title>Swecha Agent Login</title>
<meta name="viewport" content="width=device-width, initial-scale=1">
<style>
body {
    background:#101827;color:white;font-family:Arial;
    display:flex;justify-content:center;align-items:center;
    min-height:100vh;margin:0;
}
.box {
    background:#1d293b;padding:30px;border-radius:14px;
    width:320px;
}
input,button {
    width:100%;box-sizing:border-box;padding:13px;
    margin-top:12px;border:0;border-radius:7px;
}
button {background:#2563eb;color:white;font-weight:bold;}
.error {color:#f87171;}
</style>
</head>
<body>
<div class="box">
<h2>Swecha Agent</h2>
<form method="POST">
<input name="username" placeholder="Dashboard username" required>
<input name="password" type="password"
placeholder="Dashboard password" required>
<button type="submit">Sign in</button>
</form>
{% if error %}<p class="error">{{ error }}</p>{% endif %}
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
    background:#101827;color:white;font-family:Arial;
    margin:0;padding:24px;
}
.container {max-width:650px;margin:auto;}
.card {
    background:#1d293b;padding:22px;
    border-radius:13px;margin-top:18px;
}
.status {font-size:23px;font-weight:bold;}
.message {color:#cbd5e1;overflow-wrap:anywhere;}
button {
    padding:13px 22px;border:0;border-radius:8px;
    color:white;font-weight:bold;cursor:pointer;margin:5px;
}
.start {background:#16a34a;}
.stop {background:#dc2626;}
.logout {background:#475569;}
.good {color:#4ade80;}
.wait {color:#facc15;}
a {color:#93c5fd;}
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
<h3>Audio record detection</h3>
<p>Records detected:
<strong>{{ data.records_detected }} / 5</strong></p>
<p>Status:
<strong class="{{ 'good' if data.records_detected == 5 else 'wait' }}">
{{ data.records_status }}
</strong></p>
<p>Last check: {{ data.last_check }}</p>
</div>

<div class="card">
<h3>Session information</h3>
<p>Completed batches: {{ data.completed_batches }}</p>
<p>Last browser restart: {{ data.last_restart }}</p>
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
<p>Staging page:</p>
<a href="{{ target_url }}" target="_blank">{{ target_url }}</a>
</div>

</div>
</body>
</html>
"""


@app.route("/", methods=["GET", "POST"])
def index():

    if authenticated():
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
            CONTROL_USERNAME
            and CONTROL_PASSWORD
            and username == CONTROL_USERNAME
            and password == CONTROL_PASSWORD
        ):
            session["authenticated"] = True
            return redirect("/")

        error = "Incorrect dashboard login."

    return render_template_string(LOGIN_HTML, error=error)


@app.route("/logout", methods=["POST"])
def logout():
    session.clear()
    return redirect("/")


# ==================================================
# SWECHA LOGIN
# ==================================================

def sign_in(page):

    if not SWECHA_PHONE or not SWECHA_PASSWORD:
        raise RuntimeError("Swecha credentials missing in Railway variables.")

    phone = page.locator(
        'input[placeholder="Enter 10-digit phone number"]'
    )

    password = page.locator(
        'input[placeholder="Enter your password"]'
    )

    if phone.count() != 1 or password.count() != 1:
        raise RuntimeError("Could not identify login fields.")

    phone.fill(SWECHA_PHONE.strip())
    password.fill(SWECHA_PASSWORD)

    page.wait_for_timeout(1000)

    buttons = page.locator('button[type="submit"]').filter(
        has_text="Login"
    )

    enabled_button = None

    for i in range(buttons.count()):
        candidate = buttons.nth(i)

        if candidate.is_visible() and candidate.is_enabled():
            enabled_button = candidate

    if enabled_button is None:
        raise RuntimeError("Enabled Login button not found.")

    update_state(message="Submitting Swecha staging login...")

    enabled_button.click()
    page.wait_for_timeout(4000)

    if "corpus.swecha.org" not in page.url:
        raise RuntimeError("Unexpected redirect after login.")

    if page.locator(
        'input[placeholder="Enter your password"]'
    ).is_visible():
        raise RuntimeError("Login form is still visible.")

    update_state(message="Swecha login appears successful.")


# ==================================================
# RECORD DETECTION
# ==================================================

def detect_records(page):
    """
    Detect visible audio elements and likely record containers.
    This is a diagnostic detector, not a submission mechanism.
    """

    audio_count = page.locator("audio").count()

    visible_audio = 0

    for i in range(audio_count):
        try:
            if page.locator("audio").nth(i).is_visible():
                visible_audio += 1
        except Exception:
            pass

    # Check common audio source elements.
    source_count = page.locator("audio source").count()

    # Count visible audio-related buttons as supporting evidence.
    play_buttons = page.locator(
        'button[aria-label*="play" i], '
        'button[title*="play" i]'
    ).count()

    # Do not assume audio count equals record count.
    # Return the best direct signal available.
    detected = max(visible_audio, source_count)

    return min(detected, 5), {
        "audio_elements": visible_audio,
        "audio_sources": source_count,
        "play_buttons": play_buttons,
    }


def wait_for_records(page, timeout_seconds, phase):

    update_state(
        records_detected=0,
        records_status="Loading records...",
        message=f"{phase}: waiting for audio records..."
    )

    start_time = time.time()
    best_count = 0

    while time.time() - start_time < timeout_seconds:

        if stop_event.is_set():
            return 0

        count, details = detect_records(page)

        best_count = max(best_count, count)

        update_state(
            records_detected=count,
            records_status=(
                "All five audio elements detected"
                if count >= 5
                else f"Loading... {count}/5 detected"
            ),
            last_check=now(),
            message=(
                f"{phase}: checking audio records. "
                f"Audio elements: {details['audio_elements']}, "
                f"sources: {details['audio_sources']}."
            )
        )

        if count >= 5:
            update_state(
                records_status="Five audio elements detected",
                message="Five audio elements detected. Ready for human review."
            )
            return count

        page.wait_for_timeout(POLL_INTERVAL * 1000)

    if best_count == 0:
        update_state(
            records_status="No audio elements detected",
            message=(
                "No audio elements detected yet. "
                "The page may use a different audio player structure."
            )
        )
    else:
        update_state(
            records_status=f"Partial detection: {best_count}/5",
            message=(
                f"Detected {best_count} audio elements. "
                "The page may still be loading or use a different structure."
            )
        )

    return best_count


# ==================================================
# BROWSER SESSION
# ==================================================

def run_browser_session(playwright):

    browser = playwright.chromium.launch(
        headless=True,
        args=["--no-sandbox"]
    )

    context = browser.new_context()
    page = context.new_page()

    try:

        update_state(message="Opening Swecha staging page...")

        page.goto(
            TARGET_URL,
            wait_until="domcontentloaded",
            timeout=60000
        )

        if "corpus.swecha.org" not in page.url:
            raise RuntimeError("Unexpected website host.")

        if "/login" in page.url:
            sign_in(page)

        update_state(message="Opening audio proofreading page...")

        page.goto(
            TARGET_URL,
            wait_until="domcontentloaded",
            timeout=60000
        )

        if "corpus.swecha.org" not in page.url:
            raise RuntimeError("Unexpected website redirect.")

        if "/login" in page.url:
            raise RuntimeError("Swecha session is not authenticated.")

        # Allow the SPA and audio records to finish loading.
        wait_for_records(
            page,
            INITIAL_LOAD_TIMEOUT,
            "Initial page load"
        )

        update_state(
            running=True,
            message="Browser is ready. Waiting for human review."
        )

        # Keep the page open and monitor it.
        session_start = time.time()

        while not stop_event.is_set():

            if time.time() - session_start >= RESTART_INTERVAL:
                update_state(
                    message="10-minute session completed. Restarting browser."
                )
                break

            if "corpus.swecha.org" not in page.url:
                raise RuntimeError("Browser navigated outside staging host.")

            page.wait_for_timeout(1000)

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

                try:

                    run_browser_session(playwright)

                except Exception as exc:

                    update_state(
                        running=False,
                        message=f"Browser error: {str(exc)}"
                    )
                    return

                if stop_event.is_set():
                    break

                update_state(
                    last_restart=now(),
                    records_detected=0,
                    records_status="Waiting for restarted browser",
                    message="Restarting browser session..."
                )

    except Exception as exc:

        update_state(
            running=False,
            message=f"Worker error: {str(exc)}"
        )

    finally:

        update_state(
            running=False,
            message=(
                "Browser stopped."
                if stop_event.is_set()
                else get_state()["message"]
            )
        )


# ==================================================
# START / STOP
# ==================================================

@app.route("/start", methods=["POST"])
def start():

    global worker_thread

    if not authenticated():
        return redirect("/")

    if worker_thread and worker_thread.is_alive():
        update_state(message="Browser is already running.")
        return redirect("/")

    if not SWECHA_PHONE or not SWECHA_PASSWORD:
        update_state(
            message="Set SWECHA_PHONE and SWECHA_PASSWORD in Railway variables."
        )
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

    if not authenticated():
        return redirect("/")

    stop_event.set()

    update_state(
        running=False,
        message="Stop requested. Closing browser..."
    )

    return redirect("/")


@app.route("/health")
def health():
    return {"status": "ok"}


# ==================================================
# GUNICORN ENTRY
# ==================================================

if __name__ == "__main__":

    app.run(
        host="0.0.0.0",
        port=int(os.getenv("PORT", "5000"))
    )

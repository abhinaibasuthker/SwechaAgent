
import os
import threading
import time
from functools import wraps

from flask import (
    Flask, jsonify, render_template_string,
    request, session, redirect, url_for
)
from playwright.sync_api import sync_playwright

app = Flask(__name__)

app.secret_key = os.environ.get("FLASK_SECRET_KEY", "")

CONTROL_USERNAME = os.environ.get("CONTROL_USERNAME", "")
CONTROL_PASSWORD = os.environ.get("CONTROL_PASSWORD", "")

if not app.secret_key or not CONTROL_USERNAME or not CONTROL_PASSWORD:
    raise RuntimeError(
        "Set FLASK_SECRET_KEY, CONTROL_USERNAME and CONTROL_PASSWORD "
        "in Railway Variables before starting."
    )

URL = "https://corpus.swecha.org/tools/audio-proofreading"
RESTART_EVERY = 600

stop_event = threading.Event()
worker_thread = None
lock = threading.Lock()

status = {
    "running": False,
    "message": "Stopped",
    "batches": 0
}

LOGIN_HTML = """
<h2>Swecha Dashboard Login</h2>
<form method="post">
    <input name="username" placeholder="Username" required>
    <br><br>
    <input name="password" type="password"
           placeholder="Password" required>
    <br><br>
    <button type="submit">Login</button>
    {% if error %}<p style="color:red">{{ error }}</p>{% endif %}
</form>
"""

DASHBOARD_HTML = """
<!DOCTYPE html>
<html>
<head>
<title>Swecha Cloud Control</title>
<meta name="viewport" content="width=device-width, initial-scale=1">
<style>
body {
    font-family: Arial;
    background: #f2f4f8;
    text-align: center;
    padding: 40px 15px;
}
.panel {
    background: white;
    padding: 30px;
    border-radius: 15px;
    max-width: 420px;
    margin: auto;
    box-shadow: 0 3px 15px #ccc;
}
button {
    padding: 15px 35px;
    margin: 12px;
    border: none;
    border-radius: 8px;
    color: white;
    font-size: 18px;
    cursor: pointer;
}
.start { background: #168447; }
.stop { background: #d93636; }
</style>
</head>
<body>
<div class="panel">
<h2>Swecha Cloud Control</h2>
<h3 id="state">Loading...</h3>
<p id="message"></p>
<p id="batches"></p>
<button class="start" onclick="control('start')">START</button>
<button class="stop" onclick="control('stop')">STOP</button>
<br><a href="/logout">Logout</a>
</div>
<script>
async function control(action) {
    await fetch('/' + action, {method: 'POST'});
    update();
}
async function update() {
    const response = await fetch('/status');
    if (response.status === 401) {
        location.href = '/login';
        return;
    }
    const data = await response.json();
    document.getElementById('state').innerText =
        data.running ? 'RUNNING' : 'STOPPED';
    document.getElementById('message').innerText = data.message;
    document.getElementById('batches').innerText =
        'Completed batches: ' + data.batches;
}
setInterval(update, 2000);
update();
</script>
</body>
</html>
"""


def login_required(function):
    @wraps(function)
    def wrapper(*args, **kwargs):
        if not session.get("logged_in"):
            if request.path == "/status":
                return jsonify({"error": "Login required"}), 401
            return redirect(url_for("login"))
        return function(*args, **kwargs)
    return wrapper


@app.route("/login", methods=["GET", "POST"])
def login():
    error = None

    if request.method == "POST":
        username = request.form.get("username", "")
        password = request.form.get("password", "")

        if (
            username == CONTROL_USERNAME
            and password == CONTROL_PASSWORD
        ):
            session.clear()
            session["logged_in"] = True
            return redirect(url_for("home"))

        error = "Incorrect username or password"

    return render_template_string(LOGIN_HTML, error=error)


@app.route("/logout")
def logout():
    session.clear()
    return redirect(url_for("login"))


@app.route("/")
@login_required
def home():
    return render_template_string(DASHBOARD_HTML)


def update_status(message):
    with lock:
        status["message"] = message


def automation_worker():
    browser = None
    context = None

    try:
        with sync_playwright() as p:
            while not stop_event.is_set():
                update_status("Starting cloud browser...")

                browser = p.chromium.launch(headless=True)
                context = browser.new_context()
                page = context.new_page()

                page.goto(
                    URL,
                    wait_until="domcontentloaded",
                    timeout=60000
                )

                session_started = time.time()
                update_status(
                    "Browser ready. Waiting for authorized manual review."
                )

                while not stop_event.is_set():
                    if time.time() - session_started >= RESTART_EVERY:
                        update_status("Restarting browser session...")
                        break
                    page.wait_for_timeout(1000)

                context.close()
                browser.close()
                context = None
                browser = None

    except Exception as error:
        update_status(f"Worker error: {error}")

    finally:
        try:
            if context:
                context.close()
            if browser:
                browser.close()
        except Exception:
            pass

        with lock:
            status["running"] = False
            if stop_event.is_set():
                status["message"] = "Stopped by user"


@app.route("/start", methods=["POST"])
@login_required
def start():
    global worker_thread

    with lock:
        if status["running"]:
            return jsonify({"message": "Already running"})

        stop_event.clear()
        status["running"] = True
        status["message"] = "Starting cloud worker..."
        status["batches"] = 0

        worker_thread = threading.Thread(
            target=automation_worker,
            daemon=True
        )
        worker_thread.start()

    return jsonify({"message": "Started"})


@app.route("/stop", methods=["POST"])
@login_required
def stop():
    stop_event.set()
    update_status("Stopping cloud worker...")
    return jsonify({"message": "Stop requested"})


@app.route("/status")
@login_required
def get_status():
    with lock:
        return jsonify(status)


if __name__ == "__main__":
    app.run(
        host="0.0.0.0",
        port=int(os.environ.get("PORT", 5000)),
        debug=False
    )

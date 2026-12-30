import os
import re
import time
import threading

from flask import Flask, request, redirect, session, url_for, render_template_string
from playwright.sync_api import sync_playwright

app = Flask(__name__)

app.secret_key = os.environ.get("FLASK_SECRET_KEY", "")
app.config.update(
    SESSION_COOKIE_SECURE=True,
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
)

CONTROL_USERNAME = os.environ.get("CONTROL_USERNAME", "")
CONTROL_PASSWORD = os.environ.get("CONTROL_PASSWORD", "")

SWECHA_PHONE = os.environ.get("SWECHA_PHONE", "")
SWECHA_PASSWORD = os.environ.get("SWECHA_PASSWORD", "")

SWECHA_URL = "https://corpus.swecha.org/tools/audio-proofreading"
RESTART_SECONDS = 600

if not app.secret_key or not CONTROL_USERNAME or not CONTROL_PASSWORD:
    raise RuntimeError("Set FLASK_SECRET_KEY, CONTROL_USERNAME and CONTROL_PASSWORD in Railway Variables.")

state = {
    "running": False,
    "message": "Stopped",
    "completed_batches": 0,
}

state_lock = threading.Lock()
stop_event = threading.Event()
worker_thread = None


def update_state(**values):
    with state_lock:
        state.update(values)


def find_visible_input(page, selectors):
    """Return the first visible input matching one of the selectors."""
    for selector in selectors:
        locator = page.locator(selector).first
        try:
            if locator.is_visible(timeout=1500):
                return locator
        except Exception:
            pass
    return None


def sign_in(page):
    if not SWECHA_PHONE or not SWECHA_PASSWORD:
        raise RuntimeError("SWECHA_PHONE or SWECHA_PASSWORD is missing from Railway Variables.")

    phone_input = find_visible_input(page, [
        'input[type="tel"]',
        'input[autocomplete="tel"]',
        'input[name*="phone" i]',
        'input[id*="phone" i]',
        'input[placeholder*="phone" i]',
        'input[type="text"]',
    ])

    password_input = find_visible_input(page, [
        'input[type="password"]',
    ])

    if phone_input is None or password_input is None:
        raise RuntimeError("Could not identify the phone and password fields on the staging login page.")

    phone_input.fill(SWECHA_PHONE.strip())
    password_input.fill(SWECHA_PASSWORD)

    login_button = page.get_by_role(
        "button",
        name=re.compile(r"log\s*in|login|sign\s*in", re.IGNORECASE)
    ).first

    try:
        if login_button.is_visible(timeout=2000):
            login_button.click()
        else:
            raise RuntimeError("Login button not found.")
    except Exception:
        submit_button = page.locator('button[type="submit"], input[type="submit"]').first
        if submit_button.is_visible(timeout=2000):
            submit_button.click()
        else:
            raise RuntimeError("Could not find the Login button.")

    page.wait_for_timeout(5000)

    # A visible password field usually means the login form is still present.
    remaining_password = page.locator('input[type="password"]').first
    try:
        if remaining_password.is_visible(timeout=1000):
            raise RuntimeError(
                "The login form is still visible. Check the credentials or login-page selectors."
            )
    except RuntimeError:
        raise
    except Exception:
        pass


def browser_worker():
    update_state(running=True, message="Starting cloud browser...")
    stop_event.clear()

    try:
        while not stop_event.is_set():
            with sync_playwright() as playwright:
                browser = playwright.chromium.launch(
                    headless=True,
                    args=["--no-sandbox", "--disable-dev-shm-usage"],
                )

                try:
                    page = browser.new_page()
                    update_state(message="Opening the isolated Swecha staging site...")
                    page.goto(SWECHA_URL, wait_until="domcontentloaded", timeout=60000)

                    update_state(message="Signing in to the staging site...")
                    sign_in(page)

                    update_state(
                        running=True,
                        message="Signed in. Cloud browser is open for human review."
                    )

                    # Keep the browser open; restart it every 10 minutes.
                    end_time = time.time() + RESTART_SECONDS
                    while time.time() < end_time and not stop_event.is_set():
                        time.sleep(1)

                finally:
                    browser.close()

            if not stop_event.is_set():
                update_state(message="Restarting cloud browser...")

        update_state(running=False, message="Stopped.")

    except Exception as error:
        # Do not log or display credentials.
        update_state(
            running=False,
            message=f"Browser stopped: {str(error)}"
        )


def login_required():
    return session.get("logged_in") is True


@app.route("/login", methods=["GET", "POST"])
def login():
    error = ""

    if request.method == "POST":
        username = request.form.get("username", "")
        password = request.form.get("password", "")

        if username == CONTROL_USERNAME and password == CONTROL_PASSWORD:
            session["logged_in"] = True
            return redirect(url_for("dashboard"))

        error = "Incorrect dashboard username or password."

    return render_template_string("""
    <!doctype html>
    <html>
    <head><title>Swecha Cloud Control Login</title></head>
    <body style="font-family:Arial;background:#f3f4f6;padding:50px;">
      <div style="max-width:360px;margin:auto;background:white;padding:30px;border-radius:12px;">
        <h2>Swecha Cloud Control</h2>
        <form method="post">
          <p><input name="username" placeholder="Dashboard username" required
             style="width:100%;padding:12px;box-sizing:border-box;"></p>
          <p><input name="password" type="password" placeholder="Dashboard password" required
             style="width:100%;padding:12px;box-sizing:border-box;"></p>
          <button style="padding:12px 24px;">Login</button>
        </form>
        <p style="color:red;">{{ error }}</p>
      </div>
    </body>
    </html>
    """, error=error)


@app.route("/logout")
def logout():
    session.clear()
    return redirect(url_for("login"))


@app.route("/")
def dashboard():
    if not login_required():
        return redirect(url_for("login"))

    with state_lock:
        current = dict(state)

    return render_template_string("""
    <!doctype html>
    <html>
    <head>
      <title>Swecha Cloud Control</title>
      <meta name="viewport" content="width=device-width, initial-scale=1">
    </head>
    <body style="font-family:Arial;background:#f3f4f6;padding:30px;">
      <div style="max-width:540px;margin:30px auto;background:white;padding:30px;
                  border-radius:16px;text-align:center;box-shadow:0 4px 18px #0001;">
        <h1>Swecha Cloud Control</h1>
        <h2>{{ "RUNNING" if current.running else "STOPPED" }}</h2>
        <p>{{ current.message }}</p>
        <p>Completed batches: {{ current.completed_batches }}</p>
        <form action="/start" method="post" style="display:inline-block;margin:12px;">
          <button style="background:#16834a;color:white;padding:18px 35px;border:0;
                         border-radius:10px;font-size:18px;">START</button>
        </form>
        <form action="/stop" method="post" style="display:inline-block;margin:12px;">
          <button style="background:#d93636;color:white;padding:18px 35px;border:0;
                         border-radius:10px;font-size:18px;">STOP</button>
        </form>
        <p><a href="/logout">Logout</a></p>
      </div>
    </body>
    </html>
    """, current=current)


@app.route("/start", methods=["POST"])
def start():
    global worker_thread

    if not login_required():
        return redirect(url_for("login"))

    if worker_thread is None or not worker_thread.is_alive():
        stop_event.clear()
        worker_thread = threading.Thread(target=browser_worker, daemon=True)
        worker_thread.start()

    return redirect(url_for("dashboard"))


@app.route("/stop", methods=["POST"])
def stop():
    if not login_required():
        return redirect(url_for("login"))

    stop_event.set()
    update_state(running=False, message="Stopping cloud browser...")
    return redirect(url_for("dashboard"))


@app.route("/status")
def status():
    if not login_required():
        return redirect(url_for("login"))

    with state_lock:
        return dict(state)


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 5000)))

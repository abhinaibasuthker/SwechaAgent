"""
SwechaAgent Railway staging dashboard + Playwright worker (no database required).
Configure all secrets strictly through Railway Variables / environment variables.
Intended strictly for isolated staging/test environments (TEST_MODE=true).
"""
import os
import re
import secrets
import threading
import time
from datetime import datetime
from functools import wraps
from pathlib import Path
from urllib.parse import urlparse
from flask import Flask, redirect, render_template_string, request, session, url_for
from playwright.sync_api import sync_playwright

TARGET_BASE_URL = os.environ.get("TARGET_BASE_URL", "").rstrip("/")
parsed_base = urlparse(TARGET_BASE_URL)
if parsed_base.scheme != "https" or not parsed_base.hostname:
    raise RuntimeError("Set an explicit HTTPS TARGET_BASE_URL in environment variables.")

ALLOWED_HOSTS = {
    h.strip().lower()
    for h in os.environ.get("ALLOWED_HOSTS", "").split(",")
    if h.strip()
} or {parsed_base.hostname.lower()}

LOGIN_URL = f"{TARGET_BASE_URL}/login"
TOOLS_URL = f"{TARGET_BASE_URL}/tools"
PROOFREADING_URL = f"{TARGET_BASE_URL}/tools/audio-proofreading"

FLASK_SECRET_KEY = os.environ.get("FLASK_SECRET_KEY", "")
CONTROL_USERNAME = os.environ.get("CONTROL_USERNAME", "")
CONTROL_PASSWORD = os.environ.get("CONTROL_PASSWORD", "")
SWECHA_PHONE = os.environ.get("SWECHA_PHONE", "")
SWECHA_PASSWORD = os.environ.get("SWECHA_PASSWORD", "")

TEST_MODE = os.environ.get("TEST_MODE", "true").lower() == "true"
ALLOW_TEST_SUBMISSION = os.environ.get("ALLOW_TEST_SUBMISSION", "true").lower() == "true"
SESSION_RESTART_MINUTES = int(
    os.environ.get("SESSION_RESTART_MINUTES", os.environ.get("REPEAT_INTERVAL_MINUTES", "15"))
)
ACTION_WAIT_MS = int(os.environ.get("ACTION_WAIT_MS", "900"))
BATCH_SIZE = int(os.environ.get("BATCH_SIZE", "5"))
EMPTY_BATCH_WAIT_SEC = int(os.environ.get("EMPTY_BATCH_WAIT_SEC", "20"))
MAX_CONSECUTIVE_ERRORS = int(os.environ.get("MAX_CONSECUTIVE_ERRORS", "5"))
ARTIFACT_DIR = Path(os.environ.get("ARTIFACT_DIR", "/tmp/swecha_artifacts"))

if not FLASK_SECRET_KEY or not CONTROL_USERNAME or not CONTROL_PASSWORD:
    raise RuntimeError("Set FLASK_SECRET_KEY, CONTROL_USERNAME, and CONTROL_PASSWORD.")
if not TEST_MODE:
    raise RuntimeError("This build is restricted to TEST_MODE=true.")

ARTIFACT_DIR.mkdir(parents=True, exist_ok=True)

app = Flask(__name__)
app.secret_key = FLASK_SECRET_KEY
app.config.update(
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SECURE=True,
    SESSION_COOKIE_SAMESITE="Lax",
)

lock = threading.Lock()
stop_event = threading.Event()
worker_thread = None
state = {
    "desired_running": False,
    "running": False,
    "status": "Stopped",
    "batch_number": 0,
    "consecutive_errors": 0,
    "last_error": "",
    "logs": [],
}


def add_log(msg: str) -> None:
    ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    line = f"[{ts}] {msg}"
    with lock:
        state["logs"].append(line)
        state["logs"] = state["logs"][-80:]
    print(line, flush=True)


def check_allowed_url(url: str) -> None:
    parsed = urlparse(url)
    if parsed.scheme != "https" or (parsed.hostname or "").lower() not in ALLOWED_HOSTS:
        raise RuntimeError(f"Blocked navigation to unauthorized URL: {url}")


def capture_failure_artifacts(page, label: str) -> None:
    if page is None:
        return
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    safe_label = re.sub(r"[^a-zA-Z0-9_-]+", "_", label)[:40]
    png_path = ARTIFACT_DIR / f"{stamp}_{safe_label}.png"
    html_path = ARTIFACT_DIR / f"{stamp}_{safe_label}.html"
    try:
        page.screenshot(path=str(png_path), full_page=True)
        html_path.write_text(page.content(), encoding="utf-8", errors="replace")
    except Exception:
        pass


def submit_batch_if_ready(page, batch_no: int) -> bool:
    if not ALLOW_TEST_SUBMISSION:
        add_log(f"Batch {batch_no} blocked (ALLOW_TEST_SUBMISSION=false)")
        return False

    submit_btn = page.get_by_role(
        "button", name=re.compile(r"submit\s*all(\s*\(?\d+\)?)?", re.I)
    ).first
    if submit_btn.count() and submit_btn.is_visible() and submit_btn.is_enabled():
        submit_btn.scroll_into_view_if_needed(timeout=5000)
        submit_btn.click(timeout=5000)
        page.wait_for_timeout(2500)
        add_log(f"Batch {batch_no} submitted")
        return True

    return False


def login_and_open_proofreading(page) -> None:
    check_allowed_url(LOGIN_URL)
    page.goto(LOGIN_URL, wait_until="domcontentloaded", timeout=60000)
    page.locator('input[type="tel"], input[name*="phone" i]').first.fill(SWECHA_PHONE)
    page.locator('input[type="password"]').first.fill(SWECHA_PASSWORD)
    page.get_by_role("button", name=re.compile(r"^(login|sign in)$", re.I)).last.click()
    page.wait_for_timeout(4000)
    check_allowed_url(page.url)

    check_allowed_url(TOOLS_URL)
    page.goto(TOOLS_URL, wait_until="domcontentloaded", timeout=60000)
    audio_card = page.get_by_text("Audio Proofreading")
    if audio_card.count() and audio_card.first.is_visible():
        audio_card.first.click(timeout=5000)
    else:
        check_allowed_url(PROOFREADING_URL)
        page.goto(PROOFREADING_URL, wait_until="domcontentloaded", timeout=60000)
    page.wait_for_timeout(3000)
    check_allowed_url(page.url)


def run_session_window() -> None:
    if not SWECHA_PHONE or not SWECHA_PASSWORD:
        raise RuntimeError("Set SWECHA_PHONE and SWECHA_PASSWORD in Railway Variables.")

    session_deadline = time.monotonic() + max(60, SESSION_RESTART_MINUTES * 60)
    last_submitted_batch = 0
    idle_cycles = 0

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True, args=["--no-sandbox"])
        context = browser.new_context(viewport={"width": 1440, "height": 900})
        page = context.new_page()
        page.on("console", lambda msg: add_log(f"Console {msg.type}: {msg.text}") if msg.type == "error" else None)
        page.on("pageerror", lambda err: add_log(f"PageError: {err}"))

        try:
            login_and_open_proofreading(page)

            while not stop_event.is_set() and time.monotonic() < session_deadline:
                check_allowed_url(page.url)

                yes_initial = page.get_by_role("button", name=re.compile(r"^Yes$", re.I))
                submit_initial = page.get_by_role(
                    "button", name=re.compile(r"submit\s*all(\s*\(?\d+\)?)?", re.I)
                )

                if not yes_initial.count():
                    if submit_initial.count() and submit_initial.first.is_visible() and submit_initial.first.is_enabled():
                        with lock:
                            batch_no = max(1, state["batch_number"])
                        if batch_no != last_submitted_batch:
                            if submit_batch_if_ready(page, batch_no):
                                last_submitted_batch = batch_no
                                idle_cycles = 0
                                page.wait_for_timeout(2000)
                                continue

                    load_btn = page.get_by_role("button", name=re.compile(r"^Load batch$", re.I))
                    if load_btn.count() and load_btn.first.is_visible() and load_btn.first.is_enabled():
                        add_log("Clicking Load batch")
                        load_btn.first.click(timeout=5000)
                        page.wait_for_timeout(3500)
                        idle_cycles = 0
                    else:
                        idle_cycles += 1
                        add_log(
                            f"No Yes/Load batch controls at {page.url} "
                            f"(idle {idle_cycles}); waiting {EMPTY_BATCH_WAIT_SEC}s"
                        )
                        if idle_cycles >= 3:
                            capture_failure_artifacts(page, f"idle_{state['batch_number']}")
                        if stop_event.wait(EMPTY_BATCH_WAIT_SEC):
                            break
                    continue

                idle_cycles = 0
                with lock:
                    state["batch_number"] += 1
                    batch_no = state["batch_number"]

                answered = 0
                while not stop_event.is_set() and time.monotonic() < session_deadline and answered < BATCH_SIZE:
                    yes_btns = page.get_by_role("button", name=re.compile(r"^Yes$", re.I))
                    if not yes_btns.count():
                        break
                    target_yes = yes_btns.first
                    target_yes.scroll_into_view_if_needed(timeout=5000)
                    target_yes.click(timeout=5000)
                    answered += 1
                    page.wait_for_timeout(ACTION_WAIT_MS)

                if stop_event.is_set() or time.monotonic() >= session_deadline:
                    break

                submitted = submit_batch_if_ready(page, batch_no)
                if submitted:
                    last_submitted_batch = batch_no
                elif not ALLOW_TEST_SUBMISSION:
                    break

                with lock:
                    state["consecutive_errors"] = 0

                if stop_event.wait(3):
                    break

            if not stop_event.is_set() and time.monotonic() >= session_deadline:
                add_log(f"Restarting browser session after {SESSION_RESTART_MINUTES}m")
        except Exception as exc:
            add_log(f"Session exception at {page.url}: {exc}")
            capture_failure_artifacts(page, f"batch_{state['batch_number']}")
            raise
        finally:
            context.close()
            browser.close()


def worker_loop() -> None:
    with lock:
        state["running"] = True
        state["status"] = f"Running (restarts every {SESSION_RESTART_MINUTES}m)"
        state["consecutive_errors"] = 0
        state["last_error"] = ""
    add_log("Worker started")
    try:
        while not stop_event.is_set():
            try:
                run_session_window()
            except Exception as exc:
                with lock:
                    state["consecutive_errors"] += 1
                    err_count = state["consecutive_errors"]
                    state["last_error"] = str(exc)
                add_log(f"Error ({err_count}/{MAX_CONSECUTIVE_ERRORS}): {exc}")

                if err_count >= MAX_CONSECUTIVE_ERRORS:
                    add_log("Stopped after repeated errors")
                    break

                backoff = min(120, 10 * (2 ** (err_count - 1)))
                if stop_event.wait(backoff):
                    break
                continue

            if stop_event.is_set():
                break
            if stop_event.wait(5):
                break
    finally:
        with lock:
            state["running"] = False
            state["desired_running"] = False
            state["status"] = "Stopped"
        add_log("Worker stopped")


def csrf_token() -> str:
    if "csrf" not in session:
        session["csrf"] = secrets.token_urlsafe(32)
    return session["csrf"]


def login_required(fn):
    @wraps(fn)
    def wrapper(*args, **kwargs):
        if not session.get("auth"):
            return redirect(url_for("login"))
        return fn(*args, **kwargs)
    return wrapper


@app.route("/login", methods=["GET", "POST"])
def login():
    error = ""
    if request.method == "POST":
        if not secrets.compare_digest(request.form.get("csrf", ""), session.get("csrf", "")):
            return "Invalid CSRF token", 400
        u = request.form.get("username", "")
        p = request.form.get("password", "")
        if secrets.compare_digest(u, CONTROL_USERNAME) and secrets.compare_digest(p, CONTROL_PASSWORD):
            session.clear()
            session["auth"] = True
            return redirect(url_for("index"))
        error = "Invalid credentials"
    return render_template_string(
        "<h2>SwechaAgent Login</h2><p style='color:red'>{{e}}</p>"
        "<form method='post'><input type='hidden' name='csrf' value='{{t}}'>"
        "<input name='username' placeholder='Username' required><br>"
        "<input name='password' type='password' placeholder='Password' required><br>"
        "<button type='submit'>Login</button></form>",
        e=error,
        t=csrf_token(),
    )


@app.route("/")
@login_required
def index():
    with lock:
        snap = {
            "status": state["status"],
            "batch": state["batch_number"],
            "errors": state["consecutive_errors"],
            "error": state["last_error"],
            "logs": "\n".join(state["logs"]),
        }
    return render_template_string(
        "<!doctype html><html><head><meta http-equiv='refresh' content='8'>"
        "<title>SwechaAgent Control</title></head><body style='font-family:sans-serif;max-width:860px;margin:24px auto'>"
        "<h1>SwechaAgent Control</h1>"
        "<p>Status: <b>{{s.status}}</b> · Batches: <b>{{s.batch}}</b> · Errors: <b>{{s.errors}}</b> · Repeat: <b>{{r}}m</b></p>"
        "{% if s.error %}<p style='color:#b91c1c'>Error: {{s.error}}</p>{% endif %}"
        "<form method='post' action='/start' style='display:inline'><input type='hidden' name='csrf' value='{{t}}'><button>Start</button></form> "
        "<form method='post' action='/stop' style='display:inline'><input type='hidden' name='csrf' value='{{t}}'><button>Stop</button></form>"
        "<pre style='background:#0f172a;color:#e2e8f0;padding:14px;border-radius:8px;max-height:420px;overflow:auto'>{{s.logs}}</pre>"
        "</body></html>",
        s=snap,
        r=SESSION_RESTART_MINUTES,
        t=csrf_token(),
    )


@app.route("/start", methods=["POST"])
@login_required
def start():
    global worker_thread
    if not secrets.compare_digest(request.form.get("csrf", ""), session.get("csrf", "")):
        return "Invalid CSRF token", 400
    with lock:
        if worker_thread and worker_thread.is_alive():
            return redirect(url_for("index"))
        stop_event.clear()
        state["desired_running"] = True
        worker_thread = threading.Thread(target=worker_loop, daemon=True)
        worker_thread.start()
    return redirect(url_for("index"))


@app.route("/stop", methods=["POST"])
@login_required
def stop():
    if not secrets.compare_digest(request.form.get("csrf", ""), session.get("csrf", "")):
        return "Invalid CSRF token", 400
    stop_event.set()
    add_log("Stop requested")
    return redirect(url_for("index"))

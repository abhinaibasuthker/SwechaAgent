"""
SwechaAgent Railway staging dashboard + Playwright worker (no database required).
Configure all secrets strictly through Railway Variables / environment variables.
Intended strictly for isolated staging/test environments (TEST_MODE=true).
"""
import os
import random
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
ALLOW_TEST_SUBMISSION = os.environ.get("ALLOW_TEST_SUBMISSION", "false").lower() == "true"
SESSION_RESTART_MINUTES = int(
    os.environ.get("SESSION_RESTART_MINUTES", os.environ.get("REPEAT_INTERVAL_MINUTES", "15"))
)
DECISION_MODE = os.environ.get("DECISION_MODE", "random")
TEST_DECISIONS = [
    x.strip().lower()
    for x in os.environ.get("TEST_DECISIONS", "yes,no,yes,no,yes").split(",")
    if x.strip().lower() in {"yes", "no"}
]
DEFAULT_SKIP_REASON = os.environ.get(
    "TEST_SKIP_REASON",
    "Automated staging test: synthetic test decision; audio was not evaluated.",
)
ACTION_WAIT_MS = int(os.environ.get("ACTION_WAIT_MS", "900"))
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
        state["logs"] = state["logs"][-200:]
    print(line, flush=True)


def check_allowed_url(url: str) -> None:
    parsed = urlparse(url)
    if parsed.scheme != "https" or (parsed.hostname or "").lower() not in ALLOWED_HOSTS:
        raise RuntimeError(f"Blocked navigation to unauthorized URL: {url}")


def pick_decision(index: int) -> str:
    if DECISION_MODE == "random":
        return random.choice(["yes", "no"])
    return TEST_DECISIONS[index % len(TEST_DECISIONS)]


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
        add_log(f"Saved failure artifacts: {png_path.name}, {html_path.name}")
    except Exception as diag_exc:
        add_log(f"Artifact capture skipped: {diag_exc}")


def find_visible_card(page):
    """Return the first card/container that holds a visible Yes or No control, or None."""
    card_selectors = [
        "[data-testid*='record' i], [data-testid*='item' i], [class*='card' i], [class*='row' i]",
    ]
    for sel in card_selectors:
        cards = page.locator(sel)
        total = min(cards.count(), 25)
        for i in range(total):
            card = cards.nth(i)
            has_yes = card.get_by_role("button", name=re.compile(r"^Yes$", re.I)).count() > 0
            has_no = card.get_by_role("button", name=re.compile(r"^No$", re.I)).count() > 0
            if has_yes or has_no:
                return card
    return None


def perform_no_skip_other(page, batch_no: int, idx: int) -> None:
    scope = find_visible_card(page) or page

    no_btn = scope.get_by_role("button", name=re.compile(r"^No$", re.I)).first
    no_btn.scroll_into_view_if_needed(timeout=5000)
    no_btn.click(timeout=5000)
    add_log(f"Batch {batch_no} Record {idx}: NO clicked")
    page.wait_for_timeout(ACTION_WAIT_MS)

    # Dismiss any modal/dialog or look for Skip across the page (not just inside a narrow card scope)
    skip_btn = page.get_by_role("button", name=re.compile(r"skip", re.I)).first
    clicked_skip = False
    try:
        skip_btn.wait_for(state="visible", timeout=10000)
        skip_btn.scroll_into_view_if_needed(timeout=5000)
        skip_btn.click(timeout=5000)
        clicked_skip = True
        page.wait_for_timeout(ACTION_WAIT_MS)
    except Exception:
        add_log(f"Batch {batch_no} Record {idx}: Skip not visible after NO; checking reason strip")

    other_candidates = [
        page.get_by_role("button", name=re.compile(r"other", re.I)),
        page.get_by_role("radio", name=re.compile(r"other", re.I)),
        page.get_by_role("option", name=re.compile(r"other", re.I)),
        page.locator("label, [role='button'], span, div").filter(
            has_text=re.compile(r"^\s*other\b", re.I)
        ),
    ]

    clicked_other = False
    for loc in other_candidates:
        try:
            target = loc.first
            target.wait_for(state="visible", timeout=2500)
            target.scroll_into_view_if_needed(timeout=3000)
            target.click(timeout=4000)
            clicked_other = True
            break
        except Exception:
            continue

    if not clicked_other:
        selects = page.locator("select")
        for i in range(selects.count()):
            sel = selects.nth(i)
            if sel.is_visible():
                options = sel.locator("option").all_inner_texts()
                match = next((o for o in options if re.search(r"other", o, re.I)), None)
                if match:
                    sel.select_option(label=match)
                    clicked_other = True
                    break

    if not clicked_other:
        if clicked_skip:
            add_log(f"Batch {batch_no} Record {idx}: NO -> Skip (no 'other' control visible; continuing)")
        else:
            add_log(f"Batch {batch_no} Record {idx}: NO only (no Skip or 'other' control; continuing)")
        return

    page.wait_for_timeout(ACTION_WAIT_MS)

    # Optional reason input if the UI prompts for text after selecting "other"
    reason_input = page.locator("textarea, input[placeholder*='reason' i]").first
    if reason_input.count() and reason_input.is_visible():
        reason_input.fill(DEFAULT_SKIP_REASON)
        confirm = page.get_by_role(
            "button", name=re.compile(r"^(confirm|submit|save|skip)$", re.I)
        ).first
        if confirm.count() and confirm.is_visible():
            confirm.click(timeout=5000)
            page.wait_for_timeout(ACTION_WAIT_MS)

    add_log(f"Batch {batch_no} Record {idx}: NO -> Skip -> other completed")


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

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True, args=["--no-sandbox"])
        context = browser.new_context(viewport={"width": 1440, "height": 900})
        page = context.new_page()
        try:
            login_and_open_proofreading(page)

            while not stop_event.is_set() and time.monotonic() < session_deadline:
                yes_initial = page.get_by_role("button", name=re.compile(r"^Yes$", re.I))
                no_initial = page.get_by_role("button", name=re.compile(r"^No$", re.I))
                if not yes_initial.count() and not no_initial.count():
                    load_btn = page.get_by_role("button", name=re.compile(r"^Load batch$", re.I))
                    if load_btn.count() and load_btn.first.is_visible():
                        load_btn.first.click(timeout=5000)
                        page.wait_for_timeout(3000)
                        add_log("Clicked Load batch.")
                    else:
                        if stop_event.wait(3):
                            break
                        continue

                with lock:
                    state["batch_number"] += 1
                    batch_no = state["batch_number"]
                add_log(f"Batch {batch_no} opened: {page.url}")

                idx = 0
                max_steps_per_batch = 200
                while not stop_event.is_set() and time.monotonic() < session_deadline and idx < max_steps_per_batch:
                    yes_btns = page.get_by_role("button", name=re.compile(r"^Yes$", re.I))
                    no_btns = page.get_by_role("button", name=re.compile(r"^No$", re.I))
                    if not yes_btns.count() and not no_btns.count():
                        break

                    choice = pick_decision(idx)
                    idx += 1

                    if choice == "yes" and yes_btns.count():
                        target_yes = yes_btns.first
                        target_yes.scroll_into_view_if_needed(timeout=5000)
                        target_yes.click(timeout=5000)
                        add_log(f"Record {idx}: YES clicked")
                        page.wait_for_timeout(ACTION_WAIT_MS)
                    elif no_btns.count():
                        perform_no_skip_other(page, batch_no, idx)
                    else:
                        break

                if stop_event.is_set() or time.monotonic() >= session_deadline:
                    break

                if ALLOW_TEST_SUBMISSION:
                    submit_btn = page.get_by_role("button", name=re.compile(r"^Submit all\s*\d*$", re.I))
                    if submit_btn.count() and submit_btn.first.is_enabled():
                        submit_btn.first.click(timeout=5000)
                        add_log(f"Batch {batch_no}: clicked Submit all")
                        page.wait_for_timeout(2000)
                else:
                    add_log("Batch finished; submission blocked (ALLOW_TEST_SUBMISSION=false).")
                    break

                with lock:
                    state["consecutive_errors"] = 0

            if not stop_event.is_set() and time.monotonic() >= session_deadline:
                add_log(f"Reached {SESSION_RESTART_MINUTES}m session window — restarting full browser session.")
        except Exception as exc:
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
    add_log("Cloud worker started.")
    try:
        while not stop_event.is_set():
            try:
                run_session_window()
            except Exception as exc:
                with lock:
                    state["consecutive_errors"] += 1
                    err_count = state["consecutive_errors"]
                    state["last_error"] = str(exc)
                add_log(f"Session error ({err_count}/{MAX_CONSECUTIVE_ERRORS}): {exc}")

                if err_count >= MAX_CONSECUTIVE_ERRORS:
                    add_log("Circuit breaker tripped: too many consecutive errors. Stopping worker.")
                    break

                backoff = min(120, 10 * (2 ** (err_count - 1)))
                add_log(f"Backing off for {backoff}s before retry...")
                if stop_event.wait(backoff):
                    break
                continue

            if stop_event.is_set():
                break
            if not ALLOW_TEST_SUBMISSION:
                add_log("Paused after batch because ALLOW_TEST_SUBMISSION=false.")
                break
            add_log("Restarting agent from Login in 5 seconds...")
            if stop_event.wait(5):
                break
    finally:
        with lock:
            state["running"] = False
            state["desired_running"] = False
            state["status"] = "Stopped"
        add_log("Cloud worker stopped.")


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
    add_log("Stop requested from dashboard.")
    return redirect(url_for("index"))

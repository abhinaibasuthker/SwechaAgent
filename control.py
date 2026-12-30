import os
import re
import secrets
import sqlite3
import threading
import time
from datetime import datetime
from functools import wraps
from urllib.parse import urlparse

from flask import (
    Flask, request, redirect, url_for, session,
    render_template_string, jsonify,
)
from playwright.sync_api import (
    sync_playwright,
    TimeoutError as PlaywrightTimeoutError,
)

# ============================================================
# CONFIGURATION
# ============================================================

APP_HOST = "0.0.0.0"
APP_PORT = int(os.environ.get("PORT", "5000"))

# Exact HTTPS hosts only. The login and work pages use different
# subdomains, so both are explicitly allowed.
ALLOWED_HOSTS = {
    host.strip().lower()
    for host in os.environ.get(
        "ALLOWED_HOSTS",
        "corpus.swecha.org,corpus.swecha.org",
    ).split(",")
    if host.strip()
}

LOGIN_URL = os.environ.get(
    "LOGIN_URL", "https://corpus.swecha.org/login"
)
PROOFREADING_URL = os.environ.get(
    "PROOFREADING_URL",
    "https://corpus.swecha.org/tools/audio-proofreading",
)

CONTROL_USERNAME = os.environ.get("CONTROL_USERNAME", "")
CONTROL_PASSWORD = os.environ.get("CONTROL_PASSWORD", "")
FLASK_SECRET_KEY = os.environ.get("FLASK_SECRET_KEY", "")
SWECHA_PHONE = os.environ.get("SWECHA_PHONE", "")
SWECHA_PASSWORD = os.environ.get("SWECHA_PASSWORD", "")

CHECK_INTERVAL = int(os.environ.get("CHECK_INTERVAL", "4"))
PAGE_RENDER_WAIT_SECONDS = int(
    os.environ.get("PAGE_RENDER_WAIT_SECONDS", "4")
)
BATCH_LOAD_WAIT_SECONDS = int(
    os.environ.get("BATCH_LOAD_WAIT_SECONDS", "6")
)
ACTION_WAIT_MS = int(os.environ.get("ACTION_WAIT_MS", "900"))

# This agent is intended for an isolated staging/test environment.
# Keep submission disabled until you have verified that the account
# and data are genuinely test-only. Set ALLOW_TEST_SUBMISSION=true
# in Railway Variables only for that isolated test environment.
TEST_MODE = os.environ.get("TEST_MODE", "true").lower() == "true"
ALLOW_TEST_SUBMISSION = (
    os.environ.get("ALLOW_TEST_SUBMISSION", "false").lower() == "true"
)

TEST_DECISIONS = [
    item.strip().lower()
    for item in os.environ.get(
        "TEST_DECISIONS", "yes,no,yes,no,yes"
    ).split(",")
    if item.strip().lower() in {"yes", "no"}
]

DEFAULT_SKIP_REASON = os.environ.get(
    "TEST_SKIP_REASON",
    "Automated staging test: synthetic test decision; "
    "audio was not evaluated.",
)

# Mount a Railway Volume at /data and set DATABASE_PATH=/data/swecha.db
DATABASE_PATH = os.environ.get(
    "DATABASE_PATH",
    "/data/swecha.db" if os.path.isdir("/data") else "swecha.db",
)

if not FLASK_SECRET_KEY:
    raise RuntimeError("FLASK_SECRET_KEY is missing.")
if not CONTROL_USERNAME or not CONTROL_PASSWORD:
    raise RuntimeError("CONTROL_USERNAME and CONTROL_PASSWORD are required.")
if not TEST_MODE:
    raise RuntimeError(
        "This build is restricted to TEST_MODE=true. "
        "Use an isolated staging/test environment."
    )
if not TEST_DECISIONS:
    raise RuntimeError("TEST_DECISIONS must contain yes and/or no.")

# ============================================================
# FLASK + DATABASE
# ============================================================

app = Flask(__name__)
app.secret_key = FLASK_SECRET_KEY
app.config.update(
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SECURE=True,
    SESSION_COOKIE_SAMESITE="Lax",
)

db_lock = threading.Lock()
worker_guard = threading.Lock()
worker_thread = None
stop_event = threading.Event()


def db_connect():
    connection = sqlite3.connect(DATABASE_PATH, timeout=20)
    connection.row_factory = sqlite3.Row
    return connection


def init_database():
    parent = os.path.dirname(os.path.abspath(DATABASE_PATH))
    os.makedirs(parent, exist_ok=True)

    with db_connect() as db:
        db.execute("""
            CREATE TABLE IF NOT EXISTS settings (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            )
        """)
        db.execute("""
            CREATE TABLE IF NOT EXISTS logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                created_at TEXT NOT NULL,
                level TEXT NOT NULL,
                message TEXT NOT NULL
            )
        """)
        defaults = {
            "desired_running": "0",
            "running": "0",
            "browser": "Stopped",
            "error": "",
            "current_url": "",
            "page_title": "",
            "yes_count": "0",
            "no_count": "0",
            "pairs": "0",
            "actioned_count": "0",
            "submission_status": "Not submitted",
            "last_check": "",
            "batch_number": "0",
        }
        for key, value in defaults.items():
            db.execute(
                "INSERT OR IGNORE INTO settings(key, value) VALUES (?, ?)",
                (key, value),
            )


def set_values(**values):
    with db_lock, db_connect() as db:
        for key, value in values.items():
            db.execute(
                """
                INSERT INTO settings(key, value) VALUES (?, ?)
                ON CONFLICT(key) DO UPDATE SET value=excluded.value
                """,
                (key, str(value)),
            )


def get_values():
    with db_lock, db_connect() as db:
        rows = db.execute("SELECT key, value FROM settings").fetchall()
    result = {row["key"]: row["value"] for row in rows}

    for key in (
        "desired_running", "running", "yes_count", "no_count",
        "pairs", "actioned_count", "batch_number",
    ):
        result[key] = (
            result.get(key, "0") == "1"
            if key in ("desired_running", "running")
            else int(result.get(key, "0") or 0)
        )
    return result


def add_log(message, level="INFO"):
    timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    with db_lock, db_connect() as db:
        db.execute(
            "INSERT INTO logs(created_at, level, message) VALUES (?, ?, ?)",
            (timestamp, level, str(message)[:4000]),
        )
        db.execute("""
            DELETE FROM logs
            WHERE id NOT IN (
                SELECT id FROM logs ORDER BY id DESC LIMIT 300
            )
        """)
    print(f"[{timestamp}] [{level}] {message}", flush=True)


def get_logs():
    with db_lock, db_connect() as db:
        rows = db.execute(
            "SELECT created_at, level, message "
            "FROM logs ORDER BY id DESC LIMIT 200"
        ).fetchall()
    return [
        f'[{row["created_at"]}] [{row["level"]}] {row["message"]}'
        for row in reversed(rows)
    ]


init_database()

# ============================================================
# DASHBOARD AUTH + CSRF
# ============================================================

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


def csrf_valid():
    submitted = request.form.get("csrf_token", "")
    expected = session.get("csrf_token", "")
    return bool(
        submitted and expected
        and secrets.compare_digest(submitted, expected)
    )


LOGIN_PAGE = """
<!doctype html>
<html><head>
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>SwechaAgent Login</title>
<style>
body{font-family:Arial;background:#f3f4f6;padding:24px}
.box{max-width:380px;margin:60px auto;background:white;padding:26px;
border-radius:12px}
input,button{box-sizing:border-box;width:100%;padding:12px;margin:8px 0}
button{background:#1769aa;color:white;border:0;border-radius:7px}
.error{color:#b91c1c}
</style></head><body><div class="box">
<h2>SwechaAgent</h2>
{% if error %}<p class="error">{{ error }}</p>{% endif %}
<form method="post">
<input type="hidden" name="csrf_token" value="{{ token }}">
<input name="username" placeholder="Dashboard username" required>
<input name="password" type="password" placeholder="Dashboard password" required>
<button type="submit">Login</button>
</form></div></body></html>
"""

DASHBOARD_PAGE = """
<!doctype html>
<html><head>
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>SwechaAgent Control</title>
<style>
body{font-family:Arial,sans-serif;background:#f3f4f6;margin:0;padding:22px}
main{max-width:950px;margin:auto;background:white;padding:24px;border-radius:12px}
button{padding:11px 18px;margin:5px;border:0;border-radius:7px;cursor:pointer}
.start{background:#1677d2;color:white}.stop{background:#c62828;color:white}
.logout{background:#555;color:white}
.notice{background:#fff4d6;padding:13px;border-radius:8px}
.error{background:#fee2e2;padding:13px;border-radius:8px}
pre{background:#111827;color:#d1fae5;padding:15px;border-radius:8px;
white-space:pre-wrap;overflow-wrap:anywhere;max-height:460px;overflow:auto}
.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(210px,1fr));gap:8px}
.metric{background:#f8fafc;padding:12px;border:1px solid #e5e7eb;border-radius:8px}
small{color:#555}
</style></head><body><main>
<h1>SwechaAgent Control</h1>
<div class="notice">
<strong>TEST MODE ONLY</strong><br>
Synthetic Yes/No decisions are used. Audio is not evaluated.
Submission is {% if allow_submit %}<strong>enabled by Railway configuration</strong>{% else %}
<strong>disabled</strong>{% endif %}.
</div>
{% if status.error %}<div class="error"><b>Worker error:</b> {{ status.error }}</div>{% endif %}
<div class="grid">
<div class="metric"><b>Worker</b><br>{{ status.browser }}</div>
<div class="metric"><b>Desired running</b><br>{{ status.desired_running }}</div>
<div class="metric"><b>Actually running</b><br>{{ status.running }}</div>
<div class="metric"><b>Batch number</b><br>{{ status.batch_number }}</div>
<div class="metric"><b>Current URL</b><br>{{ status.current_url }}</div>
<div class="metric"><b>Page title</b><br>{{ status.page_title }}</div>
<div class="metric"><b>Yes buttons</b><br>{{ status.yes_count }}</div>
<div class="metric"><b>No buttons</b><br>{{ status.no_count }}</div>
<div class="metric"><b>Record pairs</b><br>{{ status.pairs }}</div>
<div class="metric"><b>Actioned records</b><br>{{ status.actioned_count }}</div>
<div class="metric"><b>Submission</b><br>{{ status.submission_status }}</div>
<div class="metric"><b>Last check</b><br>{{ status.last_check }}</div>
</div>
<form method="post" action="/start">
<input type="hidden" name="csrf_token" value="{{ token }}">
<button class="start">Start</button></form>
<form method="post" action="/stop">
<input type="hidden" name="csrf_token" value="{{ token }}">
<button class="stop">Stop</button></form>
<form method="post" action="/logout">
<input type="hidden" name="csrf_token" value="{{ token }}">
<button class="logout">Logout</button></form>
<h2>Activity log</h2><pre>{{ logs }}</pre>
<small>Dashboard refreshes every 8 seconds.</small>
</main><script>setTimeout(()=>location.reload(),8000);</script></body></html>
"""

# ============================================================
# DASHBOARD ROUTES
# ============================================================

@app.route("/login", methods=["GET", "POST"])
def login():
    error = ""
    if request.method == "POST":
        if not csrf_valid():
            return "Invalid CSRF token", 400
        username = request.form.get("username", "")
        password = request.form.get("password", "")
        if (
            secrets.compare_digest(username, CONTROL_USERNAME)
            and secrets.compare_digest(password, CONTROL_PASSWORD)
        ):
            session.clear()
            session["logged_in"] = True
            session["csrf_token"] = secrets.token_urlsafe(32)
            return redirect(url_for("dashboard"))
        error = "Invalid dashboard credentials."
    return render_template_string(
        LOGIN_PAGE, error=error, token=csrf_token()
    )


@app.route("/")
@login_required
def dashboard():
    return render_template_string(
        DASHBOARD_PAGE,
        status=get_values(),
        logs="\\n".join(get_logs()),
        token=csrf_token(),
        allow_submit=ALLOW_TEST_SUBMISSION,
    )


@app.route("/status")
@login_required
def status_route():
    result = get_values()
    result["logs"] = get_logs()
    return jsonify(result)


@app.route("/start", methods=["POST"])
@login_required
def start():
    if not csrf_valid():
        return "Invalid CSRF token", 400
    set_values(desired_running="1", error="")
    stop_event.clear()
    add_log("Start requested from dashboard.")
    ensure_worker_started()
    return redirect(url_for("dashboard"))


@app.route("/stop", methods=["POST"])
@login_required
def stop():
    if not csrf_valid():
        return "Invalid CSRF token", 400
    set_values(desired_running="0")
    stop_event.set()
    add_log("Stop requested. Worker will stop after the current safe step.")
    return redirect(url_for("dashboard"))


@app.route("/logout", methods=["POST"])
@login_required
def logout():
    if not csrf_valid():
        return "Invalid CSRF token", 400
    session.clear()
    return redirect(url_for("login"))

# ============================================================
# BROWSER SAFETY + PAGE HELPERS
# ============================================================

def check_allowed_url(url):
    parsed = urlparse(url)
    hostname = (parsed.hostname or "").lower()
    if parsed.scheme != "https" or hostname not in ALLOWED_HOSTS:
        raise RuntimeError(f"Blocked navigation to unauthorized URL: {url}")


def page_text(page):
    try:
        return page.locator("body").inner_text(timeout=5000)
    except Exception:
        return ""


def is_login_screen(page):
    check_allowed_url(page.url)
    parsed = urlparse(page.url)
    if parsed.path.rstrip("/").lower() == "/login":
        return True
    body = page_text(page).lower()
    try:
        password_visible = page.locator(
            'input[type="password"]'
        ).first.is_visible()
    except Exception:
        password_visible = False
    return password_visible and (
        "welcome back" in body or "sign in to continue" in body
    )


def ensure_authenticated(page):
    if is_login_screen(page):
        raise RuntimeError(
            "Session is not authenticated or has expired. "
            "Worker stopped; press Start to log in again."
        )


def visible_count(locator):
    try:
        return sum(1 for item in locator.all() if item.is_visible())
    except Exception:
        return 0


def click_visible(locator, description, timeout=5000):
    locator.first.wait_for(state="visible", timeout=timeout)
    locator.first.click(timeout=timeout)
    add_log(f"Clicked: {description}")


def inspect_page(page):
    ensure_authenticated(page)
    yes = page.get_by_role("button", name=re.compile(r"^Yes$", re.I))
    no = page.get_by_role("button", name=re.compile(r"^No$", re.I))
    yes_count = visible_count(yes)
    no_count = visible_count(no)
    pairs = min(yes_count, no_count)
    set_values(
        current_url=page.url,
        page_title=page.title(),
        yes_count=yes_count,
        no_count=no_count,
        pairs=pairs,
        last_check=datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    )
    return yes_count, no_count, pairs


def click_next_question_if_present(page):
    """Advance only when a clearly labelled Next control is visible."""
    candidates = [
        page.get_by_role("button", name=re.compile(
            r"^(next question|next|continue)$", re.I
        )),
        page.get_by_role("link", name=re.compile(
            r"^(next question|next|continue)$", re.I
        )),
    ]
    for locator in candidates:
        try:
            if visible_count(locator):
                locator.first.click(timeout=3000)
                page.wait_for_timeout(ACTION_WAIT_MS)
                add_log("Advanced to the next question.")
                return True
        except Exception:
            pass
    add_log(
        "No explicit Next control found; waiting for the page to advance.",
        "INFO",
    )
    page.wait_for_timeout(ACTION_WAIT_MS)
    return False


# ============================================================
# SKIP -> OTHER -> REASON
# ============================================================

def find_visible_exact_text(scope, text):
    loc = scope.get_by_text(text, exact=True)
    try:
        for item in loc.all():
            if item.is_visible():
                return item
    except Exception:
        pass
    return None


def select_other_option(page):
    # Prefer a dialog if the site opens one; otherwise use the page.
    dialogs = page.get_by_role("dialog")
    scope = dialogs.first if visible_count(dialogs) else page

    # Native select dropdown.
    try:
        selects = scope.locator("select")
        for select in selects.all():
            if select.is_visible():
                options = select.locator("option").all_text_contents()
                if any(option.strip().lower() == "other" for option in options):
                    select.select_option(label="Other")
                    add_log('Selected "Other" from dropdown.')
                    return scope
    except Exception:
        pass

    # Accessible radio/checkbox/button controls.
    for role in ("radio", "checkbox", "option", "button"):
        try:
            option = scope.get_by_role(
                role, name=re.compile(r"^Other$", re.I)
            )
            if visible_count(option):
                option.first.click(timeout=4000)
                add_log('Selected "Other".')
                return scope
        except Exception:
            pass

    # Label or exact text fallback.
    try:
        label = scope.get_by_label(re.compile(r"^Other$", re.I))
        if visible_count(label):
            label.first.check()
            add_log('Selected "Other" using its label.')
            return scope
    except Exception:
        pass

    text_item = find_visible_exact_text(scope, "Other")
    if text_item:
        text_item.click(timeout=4000)
        add_log('Clicked exact "Other" text.')
        return scope

    raise RuntimeError(
        'Skip dialog appeared, but an unambiguous "Other" option '
        "could not be located. No further action was taken."
    )


def fill_skip_reason(scope):
    reason = DEFAULT_SKIP_REASON.strip()
    if not reason:
        raise RuntimeError("TEST_SKIP_REASON is empty.")

    # Try labelled reason controls first.
    candidates = [
        scope.get_by_label(re.compile(r"reason", re.I)),
        scope.get_by_placeholder(re.compile(r"reason", re.I)),
        scope.locator("textarea"),
        scope.locator('input[type="text"]'),
        scope.get_by_role("textbox"),
    ]

    for locator in candidates:
        try:
            for field in locator.all():
                if field.is_visible() and field.is_enabled():
                    field.fill(reason, timeout=4000)
                    add_log("Filled the Skip reason field with the configured test reason.")
                    return
        except Exception:
            continue

    raise RuntimeError(
        "Selected Other, but no visible reason textbox was found. "
        "Worker stopped rather than confirming an incomplete skip."
    )


def confirm_skip(scope):
    # Restrict confirmation to the dialog when one exists.
    labels = (
        r"^(confirm|submit|save|apply|continue|skip)$"
    )
    buttons = scope.get_by_role("button", name=re.compile(labels, re.I))

    for button in buttons.all():
        try:
            if button.is_visible() and button.is_enabled():
                button.click(timeout=4000)
                add_log("Confirmed the Skip/Other reason.")
                return
        except Exception:
            continue

    raise RuntimeError(
        "Skip reason was filled, but no visible confirmation button "
        "could be identified. Nothing was submitted."
    )


def perform_no_skip(page):
    add_log("Test decision is NO: opening Skip workflow.")

    no_button = page.get_by_role(
        "button", name=re.compile(r"^No$", re.I)
    )
    if not visible_count(no_button):
        raise RuntimeError("No button is not visible.")

    no_button.first.click(timeout=5000)
    page.wait_for_timeout(ACTION_WAIT_MS)

    # Some interfaces show Skip after No; others open the dialog directly.
    skip_button = page.get_by_role(
        "button", name=re.compile(r"^Skip$", re.I)
    )
    dialogs = page.get_by_role("dialog")

    if visible_count(skip_button):
        skip_button.first.click(timeout=4000)
        add_log("Clicked Skip.")
        page.wait_for_timeout(ACTION_WAIT_MS)
    elif visible_count(dialogs):
        add_log("Skip dialog opened directly after No.")

    scope = select_other_option(page)
    page.wait_for_timeout(300)
    fill_skip_reason(scope)
    confirm_skip(scope)
    page.wait_for_timeout(ACTION_WAIT_MS)

    # After a successful Other + reason confirmation, advance if the
    # application exposes an explicit Next control.
    click_next_question_if_present(page)


# ============================================================
# RECORD PROCESSING
# ============================================================

def get_decision(index):
    return TEST_DECISIONS[index % len(TEST_DECISIONS)]


def process_visible_records(page, decision_index):
    """
    Applies synthetic test inputs only. It does not listen to or judge
    audio. The sequence is deterministic and configurable in Railway.
    """
    yes_locator = page.get_by_role(
        "button", name=re.compile(r"^Yes$", re.I)
    )
    no_locator = page.get_by_role(
        "button", name=re.compile(r"^No$", re.I)
    )

    # Re-query after every action because the DOM may re-render.
    processed = 0
    max_per_pass = 50

    while processed < max_per_pass:
        if get_values()["desired_running"] is not True:
            add_log("Stop requested; leaving record loop.")
            return decision_index, processed

        yes_buttons = [
            item for item in yes_locator.all()
            if item.is_visible() and item.is_enabled()
        ]
        no_buttons = [
            item for item in no_locator.all()
            if item.is_visible() and item.is_enabled()
        ]

        if not yes_buttons and not no_buttons:
            break

        decision = get_decision(decision_index)
        decision_index += 1

        if decision == "yes":
            if not yes_buttons:
                add_log(
                    "Configured YES decision, but no visible Yes button exists.",
                    "WARNING",
                )
                break
            yes_buttons[0].click(timeout=5000)
            add_log("Applied synthetic YES test input.")
            page.wait_for_timeout(ACTION_WAIT_MS)
        else:
            if not no_buttons:
                add_log(
                    "Configured NO decision, but no visible No button exists.",
                    "WARNING",
                )
                break
            perform_no_skip(page)

        processed += 1
        set_values(actioned_count=processed)

    return decision_index, processed


def all_segments_actioned(page):
    body = page_text(page).lower()

    if "all segments actioned" in body:
        return True

    # Common progress formats, e.g. "5 / 5 actioned".
    matches = re.findall(
        r"(\d+)\s*/\s*(\d+)\s+actioned", body
    )
    if matches:
        done, total = matches[-1]
        return int(total) > 0 and int(done) >= int(total)

    return False


# ============================================================
# BATCH LOAD + SUBMISSION
# ============================================================

def load_batch(page):
    ensure_authenticated(page)
    load_button = page.get_by_role(
        "button", name=re.compile(r"^Load batch$", re.I)
    )

    if visible_count(load_button):
        load_button.first.click(timeout=5000)
        page.wait_for_timeout(BATCH_LOAD_WAIT_SECONDS * 1000)
        add_log("Load batch clicked.")
        return True

    add_log("Load batch button is not currently visible.", "WARNING")
    return False


def submit_batch(page):
    ensure_authenticated(page)

    if not ALLOW_TEST_SUBMISSION:
        set_values(submission_status="Blocked: ALLOW_TEST_SUBMISSION=false")
        add_log(
            "Batch submission blocked. Set ALLOW_TEST_SUBMISSION=true "
            "only for an isolated staging test account.",
            "WARNING",
        )
        return False

    body = page_text(page)
    match = re.search(r"Submit all\s+(\d+)", body, re.I)
    submit_name = (
        re.compile(r"^Submit all\s+\d+$", re.I)
        if match else re.compile(r"^Submit all$", re.I)
    )
    submit_button = page.get_by_role("button", name=submit_name)

    if not visible_count(submit_button):
        add_log("Submit All button not found.", "WARNING")
        return False

    submit_button.first.click(timeout=6000)
    add_log("Clicked Submit All in configured test mode.")
    page.wait_for_timeout(1500)

    # Confirm only when the page reports an explicit success message.
    body_after = page_text(page).lower()
    if (
        "transcripts submitted successfully" in body_after
        or "submission successfully confirmed" in body_after
        or "successfully submitted" in body_after
    ):
        set_values(submission_status="Confirmed")
        add_log("Submission success message detected.")
        return True

    # Some sites show a confirmation dialog before final submission.
    confirm = page.get_by_role(
        "button",
        name=re.compile(r"^(confirm|submit|yes, submit)$", re.I),
    )
    if visible_count(confirm):
        confirm.first.click(timeout=4000)
        page.wait_for_timeout(1500)
        body_after = page_text(page).lower()
        if (
            "transcripts submitted successfully" in body_after
            or "submission successfully confirmed" in body_after
            or "successfully submitted" in body_after
        ):
            set_values(submission_status="Confirmed")
            add_log("Submission success message detected after confirmation.")
            return True

    set_values(submission_status="Unconfirmed")
    add_log(
        "Submit action was attempted, but no success message was detected.",
        "WARNING",
    )
    return False


# ============================================================
# LOGIN + BROWSER WORKER SESSION
# ============================================================

def login_to_swecha(page):
    add_log("Opening staging login page.")
    check_allowed_url(LOGIN_URL)
    page.goto(LOGIN_URL, wait_until="domcontentloaded", timeout=60000)
    check_allowed_url(page.url)

    phone = page.locator(
        'input[type="tel"], input[name*="phone" i], '
        'input[placeholder*="phone" i], input[type="text"]'
    ).first
    password = page.locator('input[type="password"]').first

    phone.wait_for(state="visible", timeout=20000)
    password.wait_for(state="visible", timeout=20000)

    phone.fill(SWECHA_PHONE)
    password.fill(SWECHA_PASSWORD)

    login_button = page.get_by_role(
        "button", name=re.compile(r"^(login|sign in)$", re.I)
    )
    if not visible_count(login_button):
        raise RuntimeError("Login/Sign in button was not found.")

    login_button.last.click(timeout=5000)
    page.wait_for_timeout(5000)

    check_allowed_url(page.url)
    if is_login_screen(page):
        raise RuntimeError(
            "Swecha login failed. Check SWECHA_PHONE and SWECHA_PASSWORD."
        )
    add_log("Swecha login appears successful.")


def run_browser_session():
    if not SWECHA_PHONE or not SWECHA_PASSWORD:
        raise RuntimeError(
            "SWECHA_PHONE and SWECHA_PASSWORD must be set in Railway Variables."
        )

    decision_index = 0
    batch_number = get_values()["batch_number"]

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(
            headless=True,
            args=["--no-sandbox"],
        )
        context = browser.new_context()
        page = context.new_page()

        try:
            login_to_swecha(page)

            check_allowed_url(PROOFREADING_URL)
            page.goto(
                PROOFREADING_URL,
                wait_until="domcontentloaded",
                timeout=60000,
            )
            page.wait_for_timeout(PAGE_RENDER_WAIT_SECONDS * 1000)
            ensure_authenticated(page)
            add_log(f"Proofreading page opened: {page.url}")

            while get_values()["desired_running"] is True:
                ensure_authenticated(page)

                # If a batch is not loaded, attempt to load one.
                yes_count, no_count, pairs = inspect_page(page)
                body = page_text(page).lower()

                if pairs == 0 and "load batch" in body:
                    if not load_batch(page):
                        page.wait_for_timeout(CHECK_INTERVAL * 1000)
                        continue
                    batch_number += 1
                    set_values(batch_number=batch_number, actioned_count=0)
                    add_log(
                        f"Batch {batch_number} loaded. "
                        f"Visible Yes={inspect_page(page)[0]}, "
                        f"No={inspect_page(page)[1]}."
                    )

                # Process visible record controls using synthetic test inputs.
                decision_index, processed = process_visible_records(
                    page, decision_index
                )
                inspect_page(page)

                if all_segments_actioned(page):
                    add_log("All segments actioned.")
                    set_values(actioned_count=processed)

                    submitted = submit_batch(page)
                    if submitted:
                        add_log(f"Batch {batch_number} completed.")
                        set_values(submission_status="Confirmed")
                        page.wait_for_timeout(1500)
                        # Continue to the next batch if available.
                        load_batch(page)
                        batch_number += 1
                        set_values(batch_number=batch_number, actioned_count=0)
                        continue

                    if not ALLOW_TEST_SUBMISSION:
                        add_log(
                            "Waiting: submission is disabled by configuration."
                        )
                        break
                else:
                    # If controls remain, give the page time to update.
                    page.wait_for_timeout(CHECK_INTERVAL * 1000)

        finally:
            try:
                context.close()
            finally:
                browser.close()
            add_log("Browser session closed.")


# ============================================================
# WORKER LIFECYCLE + RECOVERY
# ============================================================

def worker_loop():
    set_values(
        running="1",
        browser="Starting Chromium",
        error="",
    )
    add_log("Cloud worker started.")

    try:
        set_values(browser="Launching browser")
        run_browser_session()

    except Exception as exc:
        message = str(exc)
        set_values(error=message, desired_running="0")
        add_log(f"Worker error: {message}", "ERROR")

    finally:
        set_values(running="0", browser="Stopped")
        add_log("Worker stopped.")


def ensure_worker_started():
    global worker_thread
    with worker_guard:
        if worker_thread and worker_thread.is_alive():
            return
        if get_values()["desired_running"] is not True:
            return
        stop_event.clear()
        worker_thread = threading.Thread(
            target=worker_loop,
            name="SwechaAgentWorker",
            daemon=True,
        )
        worker_thread.start()


@app.before_request
def recover_worker_after_restart():
    # If Railway restarts the process while the persisted desired state
    # is Running, recreate the worker on the first incoming request.
    if request.endpoint not in {"login", "static"}:
        if get_values()["desired_running"] is True:
            ensure_worker_started()


# ============================================================
# MAIN
# ============================================================

if __name__ == "__main__":
    add_log("SwechaAgent Flask dashboard starting.")
    add_log(f"Database path: {DATABASE_PATH}")
    add_log(f"Allowed hosts: {', '.join(sorted(ALLOWED_HOSTS))}")
    add_log(f"Test submission enabled: {ALLOW_TEST_SUBMISSION}")
    if get_values()["desired_running"] is True:
        ensure_worker_started()

    app.run(
        host=APP_HOST,
        port=APP_PORT,
        debug=False,
        threaded=True,
    )

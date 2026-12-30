
import os
import time
import threading

from flask import (
    Flask,
    request,
    redirect,
    session,
    url_for,
    render_template_string,
    jsonify,
)

from playwright.sync_api import sync_playwright

app = Flask(__name__)

# ==========================================
# CONFIGURATION
# ==========================================

app.secret_key = os.environ.get("FLASK_SECRET_KEY", "")

app.config.update(
    SESSION_COOKIE_SECURE=True,
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
)

CONTROL_USERNAME = os.environ.get("CONTROL_USERNAME", "")
CONTROL_PASSWORD = os.environ.get("CONTROL_PASSWORD", "")

SWECHA_URL = "https://corpus.swecha.org/tools/audio-proofreading"

if not all([
    app.secret_key,
    CONTROL_USERNAME,
    CONTROL_PASSWORD,
]):
    raise RuntimeError(
        "Missing dashboard environment variables."
    )

# ==========================================
# STATE
# ==========================================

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


def get_state():
    with state_lock:
        return dict(state)


def login_required():
    return session.get("logged_in") is True


# ==========================================
# LOGIN PAGE INSPECTION
# ==========================================

def inspect_login_page(page):

    print("\n========== LOGIN STRUCTURE INSPECTION ==========")

    print("Page URL:", page.url)
    print("Page title:", page.title())

    # Inspect phone and password fields.
    # Never read or print their values.

    details = page.locator(
        'input[type="tel"], input[type="password"]'
    ).evaluate_all("""
        elements => elements.map(el => {

            let parents = [];
            let node = el;

            for (let i = 0; node && i < 6; i++) {

                parents.push({
                    tag: node.tagName,
                    id: node.id,
                    className: String(
                        node.className || ""
                    ).slice(0, 200),
                    role: node.getAttribute("role")
                });

                node = node.parentElement;
            }

            return {
                type: el.type,
                placeholder: el.placeholder,
                parents: parents
            };
        })
    """)

    print("\nFIELD STRUCTURE:")

    for item in details:
        print(item)

    # Inspect buttons.

    buttons = page.locator("button").evaluate_all("""
        elements => elements.map((el, index) => ({
            index: index,
            text: (el.innerText || "").trim(),
            type: el.type,
            id: el.id,
            className: String(
                el.className || ""
            ).slice(0, 200),
            disabled: el.disabled,
            formAttribute: el.getAttribute("form")
        }))
    """)

    print("\nBUTTON STRUCTURE:")

    for item in buttons:
        print(item)

    # Inspect form count.

    form_count = page.locator("form").count()

    print("\nFORM COUNT:", form_count)

    # Inspect visible text without collecting input values.

    visible_text = page.locator("body").inner_text()

    print("\nPAGE TEXT (first 1500 characters):")
    print(visible_text[:1500])

    print("\n========== END INSPECTION ==========")

    return {
        "input_count": len(details),
        "button_count": len(buttons),
        "form_count": form_count,
    }


# ==========================================
# CLOUD BROWSER WORKER
# ==========================================

def browser_worker():

    update_state(
        running=True,
        message="Starting cloud browser..."
    )

    stop_event.clear()

    try:

        with sync_playwright() as playwright:

            browser = playwright.chromium.launch(
                headless=True,
                args=[
                    "--no-sandbox",
                    "--disable-dev-shm-usage",
                ],
            )

            try:

                page = browser.new_page()

                update_state(
                    message="Opening Swecha staging website..."
                )

                page.goto(
                    SWECHA_URL,
                    wait_until="domcontentloaded",
                    timeout=60000,
                )

                page.wait_for_timeout(3000)

                # Staging-domain protection.

                if "corpus.swecha.org" not in page.url:
                    raise RuntimeError(
                        "Unexpected redirect: " + page.url
                    )

                update_state(
                    message="Inspecting login page structure..."
                )

                results = inspect_login_page(page)

                update_state(
                    running=False,
                    message=(
                        "Inspection complete. "
                        f"Inputs: {results['input_count']}, "
                        f"Buttons: {results['button_count']}, "
                        f"Forms: {results['form_count']}. "
                        "Check Railway logs."
                    ),
                )

            finally:

                browser.close()

    except Exception as error:

        print("BROWSER ERROR:", str(error))

        update_state(
            running=False,
            message="Browser error: " + str(error)
        )


# ==========================================
# DASHBOARD LOGIN
# ==========================================

@app.route("/login", methods=["GET", "POST"])
def login():

    error = ""

    if request.method == "POST":

        username = request.form.get("username", "")
        password = request.form.get("password", "")

        if (
            username == CONTROL_USERNAME
            and password == CONTROL_PASSWORD
        ):

            session.clear()
            session["logged_in"] = True

            return redirect(url_for("dashboard"))

        error = "Incorrect dashboard login."

    return render_template_string("""
    <!DOCTYPE html>
    <html>

    <head>
        <title>Swecha Cloud Login</title>
        <meta name="viewport" content="width=device-width, initial-scale=1">
    </head>

    <body style="
        font-family:Arial;
        background:#f3f4f6;
        padding:40px;
    ">

    <div style="
        max-width:360px;
        margin:auto;
        background:white;
        padding:30px;
        border-radius:12px;
    ">

        <h2>Swecha Cloud Control</h2>

        <form method="post">

            <p>
                <input
                    name="username"
                    placeholder="Dashboard username"
                    required
                    style="width:100%;padding:12px;box-sizing:border-box;"
                >
            </p>

            <p>
                <input
                    name="password"
                    type="password"
                    placeholder="Dashboard password"
                    required
                    style="width:100%;padding:12px;box-sizing:border-box;"
                >
            </p>

            <button style="padding:12px 24px;">
                Login
            </button>

        </form>

        <p style="color:red;">{{ error }}</p>

    </div>

    </body>
    </html>
    """, error=error)


# ==========================================
# LOGOUT
# ==========================================

@app.route("/logout")
def logout():

    session.clear()

    return redirect(url_for("login"))


# ==========================================
# DASHBOARD
# ==========================================

@app.route("/")
def dashboard():

    if not login_required():
        return redirect(url_for("login"))

    current = get_state()

    return render_template_string("""
    <!DOCTYPE html>

    <html>

    <head>

        <title>Swecha Cloud Control</title>

        <meta name="viewport" content="width=device-width, initial-scale=1">

        <style>

            body {
                font-family: Arial;
                background: #f3f4f6;
                padding: 30px;
            }

            .container {
                max-width: 550px;
                margin: 40px auto;
                background: white;
                padding: 35px;
                border-radius: 16px;
                text-align: center;
                box-shadow: 0 4px 18px #0001;
            }

            button {
                padding: 18px 40px;
                border: none;
                border-radius: 10px;
                color: white;
                font-size: 18px;
                cursor: pointer;
                margin: 10px;
            }

            .start {
                background: #16834a;
            }

            .stop {
                background: #d93636;
            }

        </style>

    </head>

    <body>

    <div class="container">

        <h1>Swecha Cloud Control</h1>

        <h2 id="running">
            {{ "RUNNING" if current.running else "STOPPED" }}
        </h2>

        <p id="message">{{ current.message }}</p>

        <p>
            Completed batches:
            <span id="batches">{{ current.completed_batches }}</span>
        </p>

        <form action="/start" method="post">
            <button class="start">START</button>
        </form>

        <form action="/stop" method="post">
            <button class="stop">STOP</button>
        </form>

        <p><a href="/logout">Logout</a></p>

    </div>

    <script>

        async function refreshStatus() {

            try {

                const response = await fetch("/status");

                if (!response.ok) return;

                const data = await response.json();

                document.getElementById("running").innerText =
                    data.running ? "RUNNING" : "STOPPED";

                document.getElementById("message").innerText =
                    data.message;

                document.getElementById("batches").innerText =
                    data.completed_batches;

            } catch (error) {

                console.log("Status refresh failed");

            }
        }

        setInterval(refreshStatus, 3000);

    </script>

    </body>
    </html>
    """, current=current)


# ==========================================
# START
# ==========================================

@app.route("/start", methods=["POST"])
def start():

    global worker_thread

    if not login_required():
        return redirect(url_for("login"))

    if worker_thread is None or not worker_thread.is_alive():

        stop_event.clear()

        worker_thread = threading.Thread(
            target=browser_worker,
            daemon=True,
        )

        worker_thread.start()

    return redirect(url_for("dashboard"))


# ==========================================
# STOP
# ==========================================

@app.route("/stop", methods=["POST"])
def stop():

    if not login_required():
        return redirect(url_for("login"))

    stop_event.set()

    update_state(
        running=False,
        message="Stop requested."
    )

    return redirect(url_for("dashboard"))


# ==========================================
# STATUS
# ==========================================

@app.route("/status")
def status():

    if not login_required():
        return jsonify({"error": "Unauthorized"}), 401

    return jsonify(get_state())


# ==========================================
# APPLICATION START
# ==========================================

if __name__ == "__main__":

    app.run(
        host="0.0.0.0",
        port=int(os.environ.get("PORT", 5000)),
    )

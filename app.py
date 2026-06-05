"""
Truck Loading WhatsApp Bot — Flask Application
================================================
Assumptions & Design Decisions
--------------------------------
1. SQLite is used as the database engine. For concurrent multi-user production
   workloads, migrate to PostgreSQL by swapping the sqlite3 calls with SQLAlchemy.
2. Twilio WhatsApp Sandbox (or approved number) is required. Set credentials in .env.
3. Media URLs from Twilio (plate photos) are stored as-is. Twilio hosts them for
   a limited period; for long-term storage add an S3/GCS upload step in step 2.
4. Loading time is stored as a free-text string (e.g. "14:30" or "2:30 PM") since
   supervisors type naturally on WhatsApp. Normalise to HH:MM if reporting needs it.
5. Excel exports are generated synchronously. For >10 000 rows consider Celery/RQ.
6. The /download/<filename> route is protected by a signed token (HMAC-SHA256)
   that expires after DOWNLOAD_LINK_TTL_SECONDS (default 3600). Pass ?token=<tok>.
7. Phone numbers are stored verbatim as received from Twilio (e.g. whatsapp:+91...).
8. DB is initialised automatically on first run via init_db().
9. Debug mode is OFF by default; set DEBUG=true in .env to enable.
10. PORT defaults to 5000; override with PORT= in .env.
"""

import os
import hmac
import hashlib
import sqlite3
import time
import logging
from datetime import datetime

import pandas as pd
from dotenv import load_dotenv
from flask import Flask, request, send_from_directory, abort
from twilio.twiml.messaging_response import MessagingResponse

load_dotenv()

# ─────────────────────────────────────────────
#  CONFIG
# ─────────────────────────────────────────────

SECRET_KEY            = os.getenv("SECRET_KEY", "change-me-in-production")
DB_PATH               = os.getenv("DB_PATH", "truck_system.db")
EXPORTS_DIR           = os.getenv("EXPORTS_DIR", "exports")
DOWNLOAD_LINK_TTL_SEC = int(os.getenv("DOWNLOAD_LINK_TTL_SECONDS", 3600))
PORT                  = int(os.getenv("PORT", 5000))
DEBUG                 = os.getenv("DEBUG", "false").lower() == "true"

os.makedirs(EXPORTS_DIR, exist_ok=True)

logging.basicConfig(
    level=logging.DEBUG if DEBUG else logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)
log = logging.getLogger(__name__)

app = Flask(__name__)


# ─────────────────────────────────────────────
#  DATABASE — INIT + HELPERS
# ─────────────────────────────────────────────

def get_conn():
    """Return a sqlite3 connection with row_factory set so columns are name-accessible."""
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")   # safer for concurrent reads
    return conn


def init_db():
    """Create all tables if they don't already exist. Safe to call on every startup."""
    with get_conn() as conn:
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS transporter_details (
                id                    INTEGER PRIMARY KEY AUTOINCREMENT,
                transporter_name      TEXT NOT NULL,
                operator_name         TEXT NOT NULL,
                operator_phone_number TEXT NOT NULL,
                address               TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS loading_teams (
                id                   INTEGER PRIMARY KEY AUTOINCREMENT,
                team_name            TEXT NOT NULL,
                members_name         TEXT NOT NULL,
                address              TEXT NOT NULL,
                members_phone_number TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS active_sessions (
                supervisor_phone TEXT PRIMARY KEY,
                current_step     INTEGER NOT NULL DEFAULT 0,
                plate_photo_url  TEXT,
                tons_loaded      REAL,
                loading_group    TEXT,
                loading_time     TEXT,
                transporter_name TEXT,
                bay_number       TEXT,
                status           TEXT,
                supervisor_name  TEXT
            );

            CREATE TABLE IF NOT EXISTS truck_loads (
                id               INTEGER PRIMARY KEY AUTOINCREMENT,
                plate_photo_url  TEXT,
                transporter_name TEXT NOT NULL,
                loading_group    TEXT NOT NULL,
                supervisor_name  TEXT NOT NULL,
                bay_number       TEXT NOT NULL,
                status           TEXT NOT NULL DEFAULT 'Completed',
                tons_loaded      REAL NOT NULL,
                loading_time     TEXT NOT NULL,
                record_date_time TEXT NOT NULL
            );
        """)
    log.info("Database initialised at %s", DB_PATH)


# ── Session helpers ──────────────────────────────────────────────────────────

def get_session(phone):
    with get_conn() as conn:
        row = conn.execute(
            "SELECT * FROM active_sessions WHERE supervisor_phone = ?", (phone,)
        ).fetchone()
    return row   # sqlite3.Row (dict-like) or None


def update_session(phone, step, photo=None, tons=None, group=None,
                   time_val=None, transporter=None, bay=None, status=None,
                   supervisor_name=None):
    with get_conn() as conn:
        conn.execute("""
            INSERT INTO active_sessions (
                supervisor_phone, current_step, plate_photo_url, tons_loaded,
                loading_group, loading_time, transporter_name, bay_number,
                status, supervisor_name
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(supervisor_phone) DO UPDATE SET
                current_step     = excluded.current_step,
                plate_photo_url  = COALESCE(excluded.plate_photo_url,  active_sessions.plate_photo_url),
                tons_loaded      = COALESCE(excluded.tons_loaded,      active_sessions.tons_loaded),
                loading_group    = COALESCE(excluded.loading_group,    active_sessions.loading_group),
                loading_time     = COALESCE(excluded.loading_time,     active_sessions.loading_time),
                transporter_name = COALESCE(excluded.transporter_name, active_sessions.transporter_name),
                bay_number       = COALESCE(excluded.bay_number,       active_sessions.bay_number),
                status           = COALESCE(excluded.status,           active_sessions.status),
                supervisor_name  = COALESCE(excluded.supervisor_name,  active_sessions.supervisor_name)
        """, (phone, step, photo, tons, group, time_val, transporter, bay, status, supervisor_name))


def delete_session(phone):
    with get_conn() as conn:
        conn.execute("DELETE FROM active_sessions WHERE supervisor_phone = ?", (phone,))


# ── Directory helpers ────────────────────────────────────────────────────────

def get_transporters():
    with get_conn() as conn:
        return conn.execute(
            "SELECT id, transporter_name FROM transporter_details ORDER BY id ASC"
        ).fetchall()


def get_loading_teams():
    with get_conn() as conn:
        return conn.execute(
            "SELECT id, team_name FROM loading_teams ORDER BY id ASC"
        ).fetchall()


# ─────────────────────────────────────────────
#  DOWNLOAD TOKEN HELPERS
# ─────────────────────────────────────────────

def make_download_token(filename: str) -> str:
    """Generate an HMAC-SHA256 token tied to filename + expiry timestamp."""
    expires = int(time.time()) + DOWNLOAD_LINK_TTL_SEC
    payload = f"{filename}:{expires}"
    sig = hmac.new(SECRET_KEY.encode(), payload.encode(), hashlib.sha256).hexdigest()
    return f"{expires}.{sig}"


def verify_download_token(filename: str, token: str) -> bool:
    """Return True if the token is valid and not expired."""
    try:
        expires_str, sig = token.split(".", 1)
        expires = int(expires_str)
    except (ValueError, AttributeError):
        return False
    if time.time() > expires:
        return False
    payload = f"{filename}:{expires}"
    expected = hmac.new(SECRET_KEY.encode(), payload.encode(), hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, sig)


# ─────────────────────────────────────────────
#  EXCEL EXPORT
# ─────────────────────────────────────────────

def generate_multi_sheet_excel(host_url: str) -> tuple[str, str]:
    """
    Build a 3-sheet Excel workbook and return (filename, signed_download_url).
    Sheets:
      • Loading Records      — every truck_loads row
      • Loading Teams        — loading_teams directory
      • Transporters         — transporter_details directory
    """
    with get_conn() as conn:
        df_loads = pd.read_sql_query(
            """SELECT plate_photo_url   AS [Photo URL],
                      transporter_name  AS [Transporter],
                      loading_group     AS [Loading Team],
                      supervisor_name   AS [Supervisor],
                      bay_number        AS [Bay],
                      status            AS [Status],
                      tons_loaded       AS [Tons],
                      loading_time      AS [Load Time],
                      record_date_time  AS [Recorded At]
               FROM truck_loads
               ORDER BY id DESC""", conn)

        df_teams = pd.read_sql_query(
            """SELECT team_name            AS [Team Name],
                      members_name         AS [Members],
                      address              AS [Address],
                      members_phone_number AS [Phone]
               FROM loading_teams ORDER BY id ASC""", conn)

        df_transporters = pd.read_sql_query(
            """SELECT transporter_name      AS [Company],
                      operator_name         AS [Operator],
                      operator_phone_number AS [Operator Phone],
                      address               AS [Address]
               FROM transporter_details ORDER BY id ASC""", conn)

    filename = f"truck_report_{datetime.now().strftime('%Y%m%d_%H%M%S')}.xlsx"
    filepath = os.path.join(EXPORTS_DIR, filename)

    with pd.ExcelWriter(filepath, engine="openpyxl") as writer:
        df_loads.to_excel(writer,        index=False, sheet_name="Loading Records")
        df_teams.to_excel(writer,        index=False, sheet_name="Loading Teams")
        df_transporters.to_excel(writer, index=False, sheet_name="Transporters")

    token = make_download_token(filename)
    url   = f"{host_url.rstrip('/')}/download/{filename}?token={token}"
    log.info("Excel export created: %s", filename)
    return filename, url


# ─────────────────────────────────────────────
#  STATIC MESSAGE TEMPLATES
# ─────────────────────────────────────────────

DASHBOARD = (
    "📋 *Truck Loading System*\n\n"
    "Reply with your choice:\n"
    "1️⃣ Log New Truck Loading Entry\n"
    "2️⃣ View Today's Summary\n"
    "3️⃣ Export Excel Report\n"
    "4️⃣ 🔐 Admin Panel\n\n"
    "🛠️ *Quick Admin Commands* (send anytime):\n"
    "👉 `add team: Name, Members, Address, Phone`\n"
    "👉 `add transporter: Name, Operator, Phone, Address`\n\n"
    "❌ Type *clear* to return here anytime."
)

ADMIN_MENU = (
    "🔐 *Admin Panel*\n\n"
    "1️⃣ 👥 Loading Teams Directory\n"
    "2️⃣ 🏢 Transporter Directory\n\n"
    "❌ Type *clear* to return to dashboard."
)


# ─────────────────────────────────────────────
#  ROUTES
# ─────────────────────────────────────────────

@app.route("/download/<filename>")
def download_file(filename):
    """Serve an export file after validating the signed token."""
    token = request.args.get("token", "")
    if not verify_download_token(filename, token):
        abort(403)
    return send_from_directory(EXPORTS_DIR, filename, as_attachment=True)


@app.route("/webhook", methods=["POST"])
def whatsapp_webhook():
    incoming_msg  = request.values.get("Body", "").strip()
    sender        = request.values.get("From", "")
    num_media     = int(request.values.get("NumMedia", 0))
    media_url     = request.values.get("MediaUrl0", "") if num_media > 0 else None
    media_type    = request.values.get("MediaContentType0", "") if num_media > 0 else ""

    response = MessagingResponse()
    msg      = response.message()

    log.debug("MSG from %s | step=? | body=%r | media=%s", sender, incoming_msg[:60], media_type)

    # ── GLOBAL ADMIN INTERCEPTORS ────────────────────────────────────────────

    lower = incoming_msg.lower()

    if lower.startswith("add team:"):
        try:
            parts  = incoming_msg[9:].split(",")
            if len(parts) != 4:
                raise ValueError("Need exactly 4 comma-separated fields.")
            t_name, m_name, addr, phone = [p.strip() for p in parts]
            with get_conn() as conn:
                conn.execute(
                    "INSERT INTO loading_teams (team_name, members_name, address, members_phone_number) VALUES (?,?,?,?)",
                    (t_name, m_name, addr, phone)
                )
            msg.body(f"✅ Loading Team *{t_name}* added.")
        except Exception as e:
            log.warning("add team failed: %s", e)
            msg.body("❌ Format: `add team: Team Name, Members, Address, Phone`")
        return str(response)

    if lower.startswith("add transporter:"):
        try:
            parts = incoming_msg[16:].split(",")
            if len(parts) != 4:
                raise ValueError("Need exactly 4 comma-separated fields.")
            t_name, o_name, o_phone, addr = [p.strip() for p in parts]
            with get_conn() as conn:
                conn.execute(
                    "INSERT INTO transporter_details (transporter_name, operator_name, operator_phone_number, address) VALUES (?,?,?,?)",
                    (t_name, o_name, o_phone, addr)
                )
            msg.body(f"✅ Transporter *{t_name}* added.")
        except Exception as e:
            log.warning("add transporter failed: %s", e)
            msg.body("❌ Format: `add transporter: Company, Operator, Phone, Address`")
        return str(response)

    # ── SESSION BOOTSTRAP ────────────────────────────────────────────────────

    session = get_session(sender)

    if session is None or lower == "clear":
        delete_session(sender)
        update_session(sender, step=0)
        msg.body(DASHBOARD)
        return str(response)

    current_step = session["current_step"]
    log.debug("step=%d for %s", current_step, sender)

    # ── STEP 0: MAIN MENU ────────────────────────────────────────────────────

    if current_step == 0:
        if incoming_msg == "1":
            update_session(sender, step=1)
            msg.body("👤 *Step 1 of 7 — Supervisor Name*\n\nEnter your full name.")

        elif incoming_msg == "2":
            with get_conn() as conn:
                row = conn.execute(
                    "SELECT COUNT(*) AS cnt, SUM(tons_loaded) AS total FROM truck_loads WHERE DATE(record_date_time) = DATE('now')"
                ).fetchone()
            cnt   = row["cnt"]   or 0
            total = row["total"] or 0.0
            msg.body(
                f"📊 *Today's Summary*\n\n"
                f"🚛 Trucks Loaded : {cnt}\n"
                f"⚖️ Total Tons    : {total:.1f} t\n\n"
                f"Send *clear* to return."
            )

        elif incoming_msg == "3":
            try:
                _, url = generate_multi_sheet_excel(request.host_url)
                msg.body("📊 *Excel Report Ready* — tap the link to download (valid 1 hour):\n\n" + url)
            except Exception as e:
                log.exception("Excel generation failed")
                msg.body(f"❌ Export failed: {e}")

        elif incoming_msg == "4":
            update_session(sender, step=40)
            msg.body(ADMIN_MENU)

        else:
            msg.body("⚠️ Reply with 1, 2, 3, or 4.")

    # ── STEP 40: ADMIN PANEL ─────────────────────────────────────────────────

    elif current_step == 40:
        if incoming_msg == "1":
            with get_conn() as conn:
                teams = conn.execute(
                    "SELECT id, team_name, members_name, address, members_phone_number FROM loading_teams ORDER BY id ASC"
                ).fetchall()
            if not teams:
                msg.body("⚠️ No teams yet. Use:\n`add team: Name, Members, Address, Phone`")
            else:
                lines = [f"👥 *Loading Teams* ({len(teams)} total)\n"]
                for t in teams:
                    lines.append(
                        f"🔹 *#{t['id']} — {t['team_name']}*\n"
                        f"   👤 {t['members_name']}\n"
                        f"   📍 {t['address']}\n"
                        f"   📞 {t['members_phone_number']}"
                    )
                lines.append("\n❌ Type *clear* to return.")
                msg.body("\n\n".join(lines))
            update_session(sender, step=40)

        elif incoming_msg == "2":
            with get_conn() as conn:
                tps = conn.execute(
                    "SELECT id, transporter_name, operator_name, operator_phone_number, address FROM transporter_details ORDER BY id ASC"
                ).fetchall()
            if not tps:
                msg.body("⚠️ No transporters yet. Use:\n`add transporter: Company, Operator, Phone, Address`")
            else:
                lines = [f"🏢 *Transporters* ({len(tps)} total)\n"]
                for t in tps:
                    lines.append(
                        f"🔹 *#{t['id']} — {t['transporter_name']}*\n"
                        f"   👷 {t['operator_name']}\n"
                        f"   📞 {t['operator_phone_number']}\n"
                        f"   📍 {t['address']}"
                    )
                lines.append("\n❌ Type *clear* to return.")
                msg.body("\n\n".join(lines))
            update_session(sender, step=40)

        else:
            msg.body("⚠️ Reply 1 or 2.\n\n" + ADMIN_MENU)

    # ── STEP 1: SUPERVISOR NAME ──────────────────────────────────────────────

    elif current_step == 1:
        name = incoming_msg.strip()
        if len(name) < 2:
            msg.body("⚠️ Please enter your full name (at least 2 characters).")
        else:
            update_session(sender, step=2, supervisor_name=name)
            msg.body("📸 *Step 2 of 7 — Plate Photo*\n\nSend a clear image of the vehicle's number plate.")

    # ── STEP 2: PLATE PHOTO ──────────────────────────────────────────────────

    elif current_step == 2:
        if num_media == 0:
            msg.body("⚠️ No image received. Please send a photo of the number plate.")
        elif not media_type.startswith("image/"):
            msg.body(f"⚠️ That looks like a {media_type} file. Please send an *image* of the plate.")
        else:
            update_session(sender, step=3, photo=media_url)
            companies = get_transporters()
            if not companies:
                msg.body("⚠️ No transporters registered. An admin must add one first.\n`add transporter: ...`")
                delete_session(sender)
            else:
                lines = ["🏢 *Step 3 of 7 — Select Transporter*\n"]
                for i, row in enumerate(companies, 1):
                    lines.append(f"{i}. {row['transporter_name']}")
                msg.body("\n".join(lines))

    # ── STEP 3: SELECT TRANSPORTER ───────────────────────────────────────────

    elif current_step == 3:
        companies = get_transporters()
        try:
            idx = int(incoming_msg) - 1
            if not (0 <= idx < len(companies)):
                raise IndexError
            name = companies[idx]["transporter_name"]
            update_session(sender, step=4, transporter=name)
            teams = get_loading_teams()
            if not teams:
                msg.body("⚠️ No loading teams registered. An admin must add one first.")
                delete_session(sender)
            else:
                lines = ["👥 *Step 4 of 7 — Select Loading Team*\n"]
                for i, row in enumerate(teams, 1):
                    lines.append(f"{i}. {row['team_name']}")
                msg.body("\n".join(lines))
        except (ValueError, IndexError):
            msg.body(f"⚠️ Reply with a number between 1 and {len(companies)}.")

    # ── STEP 4: SELECT LOADING TEAM ──────────────────────────────────────────

    elif current_step == 4:
        teams = get_loading_teams()
        try:
            idx = int(incoming_msg) - 1
            if not (0 <= idx < len(teams)):
                raise IndexError
            name = teams[idx]["team_name"]
            update_session(sender, step=5, group=name)
            msg.body("⚖️ *Step 5 of 7 — Tons Loaded*\n\nEnter the weight in tons (e.g. 12.5).")
        except (ValueError, IndexError):
            msg.body(f"⚠️ Reply with a number between 1 and {len(teams)}.")

    # ── STEP 5: TONS LOADED ───────────────────────────────────────────────────

    elif current_step == 5:
        try:
            tons = float(incoming_msg.replace(",", "."))
            if tons <= 0 or tons > 100:
                raise ValueError("Out of range.")
            update_session(sender, step=6, tons=tons)
            msg.body("🕐 *Step 6 of 7 — Loading Time*\n\nEnter the time (e.g. 14:30 or 2:30 PM).")
        except ValueError:
            msg.body("⚠️ Enter a positive number up to 100 (e.g. 12.5).")

    # ── STEP 6: LOADING TIME ─────────────────────────────────────────────────

    elif current_step == 6:
        if not incoming_msg.strip():
            msg.body("⚠️ Please enter the loading time.")
        else:
            update_session(sender, step=7, time_val=incoming_msg.strip())
            msg.body("🏗️ *Step 7 of 7 — Bay Number*\n\nEnter the bay number or name (e.g. Bay 3 or A2).")

    # ── STEP 7: BAY → SAVE RECORD ────────────────────────────────────────────

    elif current_step == 7:
        bay = incoming_msg.strip()
        if not bay:
            msg.body("⚠️ Please enter the bay number to finish.")
        else:
            update_session(sender, step=8, bay=bay, status="Completed")
            s = get_session(sender)

            with get_conn() as conn:
                conn.execute(
                    """INSERT INTO truck_loads
                       (plate_photo_url, transporter_name, loading_group, supervisor_name,
                        bay_number, status, tons_loaded, loading_time, record_date_time)
                       VALUES (?,?,?,?,?,?,?,?,?)""",
                    (
                        s["plate_photo_url"], s["transporter_name"], s["loading_group"],
                        s["supervisor_name"], bay, "Completed",
                        s["tons_loaded"], s["loading_time"],
                        datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                    )
                )

            delete_session(sender)
            msg.body(
                f"✅ *Entry Saved!*\n\n"
                f"👤 Supervisor  : {s['supervisor_name']}\n"
                f"🏢 Transporter : {s['transporter_name']}\n"
                f"👥 Team        : {s['loading_group']}\n"
                f"⚖️ Tons        : {s['tons_loaded']}\n"
                f"🕐 Time        : {s['loading_time']}\n"
                f"🏗️ Bay         : {bay}\n\n"
                f"Send *clear* to return to the dashboard."
            )

    else:
        # Unknown step — reset
        delete_session(sender)
        update_session(sender, step=0)
        msg.body("⚠️ Something went wrong. Restarting.\n\n" + DASHBOARD)

    return str(response)


# ─────────────────────────────────────────────
#  ENTRY POINT
# ─────────────────────────────────────────────

init_db()   # ← add this line here

if __name__ == "__main__":
    init_db()
    log.info("Starting Truck Loading Bot on port %d (debug=%s)", PORT, DEBUG)
    app.run(host="0.0.0.0", port=PORT, debug=DEBUG)




# 🚛 Truck Loading WhatsApp Bot

A Flask-based WhatsApp bot (via Twilio) for logging truck loading entries at
industrial sites. Supervisors chat on WhatsApp; records land in SQLite and can
be exported as multi-sheet Excel reports.

---

## Table of Contents
1. [Architecture](#architecture)
2. [Assumptions & Design Decisions](#assumptions--design-decisions)
3. [Quick Start (Local)](#quick-start-local)
4. [Deploying to Production](#deploying-to-production)
5. [WhatsApp Flow Reference](#whatsapp-flow-reference)
6. [Admin Commands](#admin-commands)
7. [API / Routes](#api--routes)
8. [Database Schema](#database-schema)
9. [Excel Export](#excel-export)
10. [Known Limitations & Future Work](#known-limitations--future-work)

---

## Architecture

```
WhatsApp user
     │  (Twilio webhook)
     ▼
Flask /webhook  ──►  SQLite (truck_system.db)
     │
     ├── active_sessions   (per-user wizard state)
     ├── truck_loads        (completed entries)
     ├── loading_teams      (directory)
     └── transporter_details (directory)
                              │
                              ▼
                    /download/<file>?token=...  (signed Excel export)
```

---

## Assumptions & Design Decisions

| # | Decision | Rationale |
|---|----------|-----------|
| 1 | **SQLite** as database | Sufficient for single-server deployments handling tens of thousands of records. Swap to PostgreSQL via SQLAlchemy for multi-instance deployments. |
| 2 | **Plate photos stored as Twilio URLs** | Twilio media URLs expire; for permanent storage add an S3/GCS upload in step 2 and store your own URL instead. |
| 3 | **Loading time as free text** | Supervisors type naturally ("2:30 PM", "14:30", "afternoon"). Add a parsing step if structured time queries are needed. |
| 4 | **Tons capped at 100** | Reasonable upper bound for most trucks. Adjust the validation in step 5 if your site loads heavier vehicles. |
| 5 | **Download links are HMAC-signed + time-limited** | Prevents unauthorised access to exported data. Default TTL is 1 hour (override via `DOWNLOAD_LINK_TTL_SECONDS`). |
| 6 | **Excel export is synchronous** | Fine for <10,000 rows. For larger datasets wire up Celery + Redis and return a "processing…" message instead. |
| 7 | **WAL journal mode** on SQLite | Allows concurrent reads while a write is in progress — important when multiple supervisors are active. |
| 8 | **`sqlite3.Row` factory** | Columns accessed by name (`row["tons_loaded"]`) not position, so adding columns won't silently break unpacking. |
| 9 | **`init_db()` is idempotent** | Uses `CREATE TABLE IF NOT EXISTS`; safe to run on every deploy. |
| 10 | **Media-type check on photo step** | Rejects audio/video/PDF sent by mistake; only `image/*` content types are accepted. |
| 11 | **Gunicorn with 2 workers** | Default in Procfile. Increase workers for higher traffic; keep SQLite WAL mode or migrate to Postgres first. |
| 12 | **No Twilio request signature validation** | Add `twilio.request_validator` middleware in production to reject spoofed webhook calls. |

---

## Quick Start (Local)

### Prerequisites
- Python 3.11+
- A [Twilio account](https://www.twilio.com) with WhatsApp Sandbox enabled
- [ngrok](https://ngrok.com) (or similar) to expose localhost

### Steps

```bash
# 1. Clone / unzip the project
cd truck_bot

# 2. Create a virtual environment
python -m venv venv
source venv/bin/activate        # Windows: venv\Scripts\activate

# 3. Install dependencies
pip install -r requirements.txt

# 4. Configure environment
cp .env.example .env
# Edit .env and fill in SECRET_KEY, Twilio credentials, etc.

# 5. Initialise the database
python init_db.py

# 6. Start the server
python app.py

# 7. Expose it to the internet (separate terminal)
ngrok http 5000
```

Copy the `https://xxxx.ngrok.io/webhook` URL into your Twilio WhatsApp Sandbox
settings as the "When a message comes in" webhook (HTTP POST).

---

## Deploying to Production

### Render (free tier works)
1. Push the project to a GitHub repository.
2. Create a new **Web Service** on [render.com](https://render.com).
3. Set **Build Command**: `pip install -r requirements.txt`
4. Set **Start Command**: `gunicorn app:app --bind 0.0.0.0:$PORT`
5. Add all environment variables from `.env.example` in the Render dashboard.
6. On first deploy, open the Render shell and run `python init_db.py`.
7. Point your Twilio webhook to `https://<your-app>.onrender.com/webhook`.

### Railway / Heroku
Same steps; the `Procfile` is already configured.

> ⚠️ **Persistent storage note**: Render/Railway/Heroku have ephemeral filesystems.
> The SQLite file and exports directory will be lost on redeploy.
> Use a persistent disk (Render Disk, Railway Volume) or migrate to PostgreSQL +
> cloud storage for the exports.

---

## WhatsApp Flow Reference

```
[clear / first message]
        │
        ▼
   📋 DASHBOARD (step 0)
   ├─ 1 → Log Entry (steps 1–7)
   ├─ 2 → Today's Summary
   ├─ 3 → Export Excel
   └─ 4 → Admin Panel (step 40)

   Log Entry flow:
   Step 1  Enter supervisor full name
   Step 2  Send plate photo (image/* only)
   Step 3  Select transporter (numbered list)
   Step 4  Select loading team (numbered list)
   Step 5  Enter tons loaded (positive float, max 100)
   Step 6  Enter loading time (free text)
   Step 7  Enter bay number → record saved ✅
```

---

## Admin Commands

These work **at any point** in a conversation (they bypass the wizard):

| Command | Effect |
|---------|--------|
| `add team: Name, Members, Address, Phone` | Adds a new loading team |
| `add transporter: Company, Operator, Phone, Address` | Adds a new transporter |

Inside the Admin Panel (option 4 from dashboard):
- **1** — View all loading teams
- **2** — View all transporter companies

---

## API / Routes

| Method | Path | Description |
|--------|------|-------------|
| `POST` | `/webhook` | Twilio WhatsApp webhook |
| `GET`  | `/download/<filename>?token=<tok>` | Download a signed Excel export |

---

## Database Schema

### `truck_loads`
| Column | Type | Notes |
|--------|------|-------|
| id | INTEGER PK | Auto-increment |
| plate_photo_url | TEXT | Twilio media URL |
| transporter_name | TEXT | |
| loading_group | TEXT | Team name |
| supervisor_name | TEXT | |
| bay_number | TEXT | |
| status | TEXT | Always "Completed" |
| tons_loaded | REAL | |
| loading_time | TEXT | Free text |
| record_date_time | TEXT | `YYYY-MM-DD HH:MM:SS` |

### `active_sessions`
Temporary wizard state per phone number. Deleted when a flow completes or user types *clear*.

### `loading_teams` / `transporter_details`
Lookup directories populated via admin commands.

---

## Excel Export

The exported workbook contains three sheets:

| Sheet | Contents |
|-------|----------|
| Loading Records | All entries from `truck_loads`, newest first |
| Loading Teams | Full `loading_teams` directory |
| Transporters | Full `transporter_details` directory |

Download links are HMAC-SHA256 signed and expire after `DOWNLOAD_LINK_TTL_SECONDS` (default 3600 s).

---

## Known Limitations & Future Work

- **No Twilio signature validation** — add `twilio.request_validator` to harden the webhook.
- **Media URLs expire** — integrate AWS S3 or Google Cloud Storage to persist plate photos.
- **Single-file SQLite** — fine for one server; use PostgreSQL for horizontal scaling.
- **Synchronous Excel export** — move to a task queue (Celery/RQ) for large datasets.
- **No supervisor authentication** — any WhatsApp number can log entries; add a PIN or phone-whitelist if needed.
- **Loading time is unstructured** — parse and normalise to ISO 8601 if you need time-based analytics.

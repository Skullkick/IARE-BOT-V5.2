"""
Temporary/local SQLite databases used by the bot.

This module centralizes all short-lived, node-local storage that the bot
relies on for day-to-day operation. The current server restarts roughly
every 24 hours, so all data in these databases is considered ephemeral and
can be lost at restart. Nothing here should be treated as a durable source
of truth.

Datastores managed in this file:
- user_sessions.db: Per-chat temporary session blobs and cached user_id.
- total_users.db: List of usernames that have interacted with the bot.
- reports.db: Pending and replied user reports for maintainers.
- labuploads.db: Transient state for lab PDF uploads (subject/week/title).
- credentials.db: Local copy of usernames/passwords and banned usernames.

Notes
- All functions are async to match the surrounding bot codebase, though the
    underlying sqlite3 calls are synchronous. Callers can await to keep a
    coherent async flow.
- Do not store sensitive data here long-term; this layer is for convenience
    and UX only.
"""

import sqlite3, json
import os
import fnmatch
from datetime import datetime, timedelta
from pytz import timezone
from METHODS.crypto_helper import encrypt_password, decrypt_password
DATA_DIR = os.environ.get("DATA_DIR", "").strip() or "."
os.makedirs(DATA_DIR, exist_ok=True)

DATABASE_FILE = os.path.join(DATA_DIR, "user_sessions.db")

TOTAL_USERS_DATABASE_FILE = os.path.join(DATA_DIR, "total_users.db")

REPORTS_DATABASE_FILE = os.path.join(DATA_DIR, "reports.db")

LAB_UPLOAD_DATABASE_FILE = os.path.join(DATA_DIR, "labuploads.db")

CREDENTIALS_DATABASE = os.path.join(DATA_DIR, "credentials.db")


async def create_all_tdatabase_tables():
    """Create all required tables across the temporary/local databases.

    This is a convenience initializer that ensures every lightweight
    datastore used by the bot exists with the expected schema before use.
    Safe to call multiple times; each table is created with
    ``CREATE TABLE IF NOT EXISTS``.
    """
    await create_user_sessions_tables()
    await create_total_users_table()
    await create_reports_table()
    await create_lab_upload_table()
    await create_tables_credentials()
    await create_banned_users_table()
    await create_scheduled_announcements_table()
    await create_update_announcements_table()
    await create_update_announcement_seen_table()
    await create_issue_tracker_tables()
async def create_user_sessions_tables():
    """
    Create the ``sessions`` table in ``user_sessions.db`` if missing.

    Schema
    - chat_id: INTEGER PRIMARY KEY — Telegram chat id
    - session_data: TEXT — JSON-encoded session payload
    - user_id: TEXT — Optional cached user id
    """
    with sqlite3.connect(DATABASE_FILE) as conn:
        cursor = conn.cursor()
        # Create a table to store user sessions
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS sessions (
                chat_id INTEGER PRIMARY KEY,
                session_data TEXT,
                user_id TEXT
            )
        """)
        conn.commit()

#The usernames accessed this bot
async def create_total_users_table():
    """
    Create the ``users`` table in ``total_users.db`` if missing.

    Tracks unique usernames that have interacted with the bot. Auto-migrates
    existing tables to include ``last_seen`` and ``date`` for rolling DAU queries.
    """
    with sqlite3.connect(TOTAL_USERS_DATABASE_FILE) as conn:
        cursor = conn.cursor()
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS users (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                username TEXT UNIQUE,
                last_seen TEXT,
                date TEXT
            )
        """)
        cursor.execute("PRAGMA table_info(users)")
        cols = [row[1] for row in cursor.fetchall()]
        if "last_seen" not in cols:
            cursor.execute("ALTER TABLE users ADD COLUMN last_seen TEXT")
        if "date" not in cols:
            cursor.execute("ALTER TABLE users ADD COLUMN date TEXT")
        conn.commit()


async def create_reports_table():
    """Create the ``pending_reports`` table in ``reports.db`` if missing.

    Stores both pending (reply_status = 0) and replied (reply_status = 1)
    reports. Maintainers can fetch pending items for triage and update the
    reply fields when responding.

    Columns
    - unique_id: TEXT PRIMARY KEY — Stable id for a report thread
    - user_id: TEXT — Sender identifier (free-form)
    - message: TEXT — Original report content
    - chat_id: INTEGER — Chat the report came from
    - replied_message: TEXT — Maintainer reply text (if any)
    - replied_maintainer: TEXT — Who replied
    - reply_status: BOOLEAN — 0 = pending, 1 = replied
    - submitted_date: TEXT — Submission timestamp in Indian timezone (Asia/Kolkata)
    - replied_date: TEXT — Reply timestamp in Indian timezone (Asia/Kolkata)
    """
    with sqlite3.connect(REPORTS_DATABASE_FILE) as conn:
        cursor = conn.cursor()
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS pending_reports(
                       unique_id TEXT PRIMARY KEY,
                       user_id TEXT,
                       message TEXT,
                       chat_id INTEGER,
                       replied_message TEXT,
                       replied_maintainer TEXT,
                       reply_status BOOLEAN,
                       submitted_date TEXT,
                       replied_date TEXT
            )
        """)
        # Auto-migration for existing databases
        cursor.execute("PRAGMA table_info(pending_reports)")
        columns = [row[1] for row in cursor.fetchall()]
        if "submitted_date" not in columns:
            cursor.execute("ALTER TABLE pending_reports ADD COLUMN submitted_date TEXT")
        if "replied_date" not in columns:
            cursor.execute("ALTER TABLE pending_reports ADD COLUMN replied_date TEXT")
        conn.commit()

async def create_lab_upload_table():
    """Create the ``lab_upload_info`` table in ``labuploads.db`` if missing.

    Holds in-progress selections for lab uploads on a per-chat basis:
    subject choice, week index, chosen title, and flags that steer the
    upload workflow.

    Columns
    - chat_id: TEXT PRIMARY KEY — Telegram chat id
    - title: TEXT — Experiment title (optional)
    - subject: TEXT — Subject code/identifier
    - week_index: INTEGER — Selected week index
    - pdf_status: TEXT — Workflow state/flag for PDF reception
    - get_title: BOOLEAN — Whether to prompt/expect a title
    """
    with sqlite3.connect(LAB_UPLOAD_DATABASE_FILE) as conn:
        cursor = conn.cursor()
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS lab_upload_info (
                chat_id TEXT PRIMARY KEY,
                title TEXT,
                subject TEXT,
                week_index INTEGER,
                pdf_status TEXT,
                get_title BOOLEAN DEFAULT 0,
                updated_at TEXT
            )
        """)
        cursor.execute("PRAGMA table_info(lab_upload_info)")
        cols = [row[1] for row in cursor.fetchall()]
        if "updated_at" not in cols:
            cursor.execute("ALTER TABLE lab_upload_info ADD COLUMN updated_at TEXT")
        conn.commit()

async def create_tables_credentials():
    """
    Create the necessary tables to store credentials in ``credentials.db``.

    Tables
    - credentials(chat_id INTEGER PRIMARY KEY, username TEXT, password TEXT)
    - banned_users(username TEXT PRIMARY KEY) — created by a sibling helper
    """
    with sqlite3.connect(CREDENTIALS_DATABASE) as conn:
        cursor = conn.cursor()
        # Create a table to store user sessions
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS credentials (
                chat_id INTEGER PRIMARY KEY,
                username TEXT,
                password TEXT
            )
        """)
        conn.commit()


async def create_banned_users_table():
    """
    Create the ``banned_users`` table in ``credentials.db`` if missing.
    """
    with sqlite3.connect(CREDENTIALS_DATABASE) as conn:
        cursor = conn.cursor()
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS banned_users (
                username TEXT PRIMARY KEY
            )
        """)
        conn.commit()

async def fetch_usernames_total_users_db(only_active_24h: bool = True):
    """Return usernames from ``total_users.db``.

    :param only_active_24h: If True (default), only return users active in the
                            rolling past 24 hours. If False, returns all-time users.
    :return: List of usernames (strings). Empty list if none found.
    """
    with sqlite3.connect(TOTAL_USERS_DATABASE_FILE) as conn:
        cursor = conn.cursor()
        cursor.execute("PRAGMA table_info(users)")
        cols = [row[1] for row in cursor.fetchall()]

        if only_active_24h and "last_seen" in cols:
            cutoff = (datetime.now(timezone("Asia/Kolkata")) - timedelta(hours=24)).strftime("%Y-%m-%d %H:%M:%S")
            cursor.execute("SELECT username FROM users WHERE last_seen >= ? ORDER BY last_seen DESC", (cutoff,))
            usernames = [row[0] for row in cursor.fetchall()]
            # Fallback for legacy databases without timestamps populated
            if not usernames:
                cursor.execute("SELECT COUNT(*) FROM users WHERE last_seen IS NOT NULL")
                if cursor.fetchone()[0] == 0:
                    cursor.execute("SELECT username FROM users")
                    usernames = [row[0] for row in cursor.fetchall()]
        else:
            cursor.execute("SELECT username FROM users")
            usernames = [row[0] for row in cursor.fetchall()]
    return usernames


async def fetch_number_of_total_users_db(only_active_24h: bool = True):
    """Return the count of distinct usernames stored in ``total_users.db``.

    :param only_active_24h: If True (default), returns count of users active in
                            the rolling past 24 hours. If False, returns all-time count.
    :return: Total number of users as an integer.
    """
    with sqlite3.connect(TOTAL_USERS_DATABASE_FILE) as conn:
        cursor = conn.cursor()
        cursor.execute("PRAGMA table_info(users)")
        cols = [row[1] for row in cursor.fetchall()]

        if only_active_24h and "last_seen" in cols:
            cutoff = (datetime.now(timezone("Asia/Kolkata")) - timedelta(hours=24)).strftime("%Y-%m-%d %H:%M:%S")
            cursor.execute("SELECT COUNT(*) FROM users WHERE last_seen >= ?", (cutoff,))
            total_count = cursor.fetchone()[0]
            # Fallback for legacy databases without timestamps populated
            if total_count == 0:
                cursor.execute("SELECT COUNT(*) FROM users WHERE last_seen IS NOT NULL")
                if cursor.fetchone()[0] == 0:
                    cursor.execute("SELECT COUNT(*) FROM users")
                    total_count = cursor.fetchone()[0]
        else:
            cursor.execute("SELECT COUNT(*) FROM users")
            total_count = cursor.fetchone()[0]
    return total_count


async def fetch_daily_active_users_today():
    """Return count of users active on the current calendar day in IST."""
    today_ist = datetime.now(timezone("Asia/Kolkata")).strftime("%Y-%m-%d")
    with sqlite3.connect(TOTAL_USERS_DATABASE_FILE) as conn:
        cursor = conn.cursor()
        cursor.execute("PRAGMA table_info(users)")
        cols = [row[1] for row in cursor.fetchall()]
        if "date" in cols:
            cursor.execute("SELECT COUNT(*) FROM users WHERE date = ?", (today_ist,))
            return cursor.fetchone()[0]
        return 0


async def clear_total_users_db():
    """Clear all rows from the ``users`` table in ``total_users.db``."""
    with sqlite3.connect(TOTAL_USERS_DATABASE_FILE) as conn:
        cursor = conn.cursor()
        cursor.execute("DELETE FROM users")
        conn.commit()


async def fetch_row_count_total_users():
    """Alias for fetch_number_of_total_users_db."""
    return await fetch_number_of_total_users_db()
        

async def store_user_session(chat_id, session_data, user_id):
    """
    Store the user session data in ``user_sessions.db``.

    Parameters:
        chat_id (int): The chat ID of the user.
        session_data (str): JSON-formatted string containing the session data.
        user_id (str): Optional cached user identifier to store alongside.
    """
    with sqlite3.connect(DATABASE_FILE) as conn:
        cursor = conn.cursor()
        cursor.execute("INSERT OR REPLACE INTO sessions (chat_id, session_data, user_id) VALUES (?, ?, ?)",
                       (chat_id, session_data, user_id))
        
        conn.commit()

async def load_user_session(chat_id):
    """Load and decode a user's session from ``user_sessions.db``.

    The stored JSON is parsed to a dict. If the payload does not contain a
    ``username`` key, ``None`` is returned to signal an incomplete session.

    :param chat_id: Telegram chat id.
    :return: Dict with session fields or ``None`` if not found/incomplete.
    """
    with sqlite3.connect(DATABASE_FILE) as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT session_data FROM sessions WHERE chat_id=?", (chat_id,))
        result = cursor.fetchone()
        if result:
            session_data = json.loads(result[0])
            # Check if the session data contains the 'username'
            if 'username' in session_data:
                return session_data
            else:
                return None

async def load_username(chat_id):
    """Fetch the full ``sessions`` row for a chat id.

    Useful when callers need all stored columns (``chat_id, session_data, user_id``)
    without parsing. Returns ``None`` if the chat id is not present.

    :param chat_id: Telegram chat id.
    :return: Tuple row or ``None``.
    """
    with sqlite3.connect(DATABASE_FILE) as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM sessions WHERE chat_id=?", (chat_id,))
        row = cursor.fetchone()
        if row:
            return row
        else:
            return None

async def delete_user_session(chat_id):
    """
    Delete the user session data from the SQLite database.

    Parameters:
        chat_id (int): The chat ID of the user.
    """
    with sqlite3.connect(DATABASE_FILE) as conn:
        cursor = conn.cursor()
        cursor.execute("DELETE FROM sessions WHERE chat_id=?", (chat_id,))
        conn.commit()

async def clear_sessions_table():
    """
    Clear all rows from the ``sessions`` table in ``user_sessions.db``.

    Warning: This removes every stored session for every user.
    """
    with sqlite3.connect(DATABASE_FILE) as conn:
        cursor = conn.cursor()
        cursor.execute("DELETE FROM sessions")
        conn.commit()

async def store_username(username):
    """
    Store or update a username in the total_users table with the current IST timestamp.

    Parameters:
        username (str): The username to store/update.
    """
    if not username:
        return
    now_ist = datetime.now(timezone("Asia/Kolkata"))
    timestamp_str = now_ist.strftime("%Y-%m-%d %H:%M:%S")
    date_str = now_ist.strftime("%Y-%m-%d")

    with sqlite3.connect(TOTAL_USERS_DATABASE_FILE) as conn:
        cursor = conn.cursor()
        cursor.execute("PRAGMA table_info(users)")
        cols = [row[1] for row in cursor.fetchall()]
        if "last_seen" in cols and "date" in cols:
            cursor.execute("""
                INSERT INTO users (username, last_seen, date) VALUES (?, ?, ?)
                ON CONFLICT(username) DO UPDATE SET 
                    last_seen = excluded.last_seen,
                    date = excluded.date
            """, (username, timestamp_str, date_str))
        else:
            cursor.execute("INSERT OR IGNORE INTO users (username) VALUES (?)", (username,))
        conn.commit()


async def store_lab_info(chat_id, title=None, subject_code=None, week_index=None, get_title: bool = False, **kwargs):
    """Store or update transient lab-upload selections for a chat.

    - If a row for ``chat_id`` exists, only non-None fields are updated.
    - If no row exists, a new one is inserted. When ``get_title`` is True,
      ``title`` is expected and will be stored as well.

    :param chat_id: Chat ID of the user.
    :param title: Title of the experiment (optional; used when ``get_title``).
    :param subject_code: Selected subject/subject code.
    :param week_index: Selected week index.
    :param get_title: Whether to store/update the ``title`` value now.
    """
    if subject_code is None:
        subject_code = kwargs.get('subject_index') or kwargs.get('subjects')
    if week_index is None:
        week_index = kwargs.get('weeks')

    now_ist = datetime.now(timezone("Asia/Kolkata")).strftime("%Y-%m-%d %H:%M:%S")

    with sqlite3.connect(LAB_UPLOAD_DATABASE_FILE) as conn:
        cursor = conn.cursor()
        cursor.execute('SELECT * FROM lab_upload_info WHERE chat_id = ?', (chat_id,))
        existing_data = cursor.fetchone()
        if existing_data:
            if subject_code is not None:
                cursor.execute('UPDATE lab_upload_info SET subject = ?, updated_at = ? WHERE chat_id = ?', (subject_code, now_ist, chat_id))
            if week_index is not None:
                cursor.execute('UPDATE lab_upload_info SET week_index = ?, updated_at = ? WHERE chat_id = ?', (week_index, now_ist, chat_id))
            if get_title is True:
                if title is not None:
                    cursor.execute('UPDATE lab_upload_info SET title = ?, updated_at = ? WHERE chat_id = ?', (title, now_ist, chat_id))
        else:
            if get_title is True:
                cursor.execute('INSERT INTO lab_upload_info (chat_id, title, subject, week_index, updated_at) VALUES (?, ?, ?, ?, ?)',
                        (chat_id, title, subject_code, week_index, now_ist))
            else:
                cursor.execute('INSERT INTO lab_upload_info (chat_id, subject, week_index, updated_at) VALUES (?, ?, ?, ?)',
                        (chat_id, subject_code, week_index, now_ist))

        conn.commit()


async def cleanup_stale_lab_uploads(max_age_hours: int = 24) -> int:
    """Purge abandoned lab upload staging rows older than max_age_hours."""
    cutoff = (datetime.now(timezone("Asia/Kolkata")) - timedelta(hours=max_age_hours)).strftime("%Y-%m-%d %H:%M:%S")
    with sqlite3.connect(LAB_UPLOAD_DATABASE_FILE) as conn:
        cursor = conn.cursor()
        cursor.execute("PRAGMA table_info(lab_upload_info)")
        cols = [r[1] for r in cursor.fetchall()]
        if "updated_at" in cols:
            cursor.execute("DELETE FROM lab_upload_info WHERE updated_at IS NOT NULL AND updated_at < ?", (cutoff,))
            deleted = cursor.rowcount
            conn.commit()
            return max(0, deleted)
        return 0

async def store_subject_code(chat_id,subject_code):
    """Persist the selected subject code for a given chat.

    :param chat_id: Chat id of the user.
    :param subject_code: Selected subject code to store.
    """
    with sqlite3.connect(LAB_UPLOAD_DATABASE_FILE) as conn:
        cursor = conn.cursor()
        cursor.execute('SELECT * FROM lab_upload_info WHERE chat_id = ?', (chat_id,))
        existing_data = cursor.fetchone()
        if existing_data:
            cursor.execute('UPDATE lab_upload_info SET subject = ? WHERE chat_id = ?', (subject_code, chat_id))
        conn.commit()
async def delete_subject_code(chat_id):
    """Clear the stored subject code for the given chat, if present.

    :param chat_id: Chat id of the user whose subject code is to be cleared.
    :return: True if a row existed and was updated, else False.
    """
    with sqlite3.connect(LAB_UPLOAD_DATABASE_FILE) as conn:
        cursor = conn.cursor()
        cursor.execute('SELECT * FROM lab_upload_info WHERE chat_id = ?', (chat_id,))
        existing_data = cursor.fetchone()
        if existing_data:
            cursor.execute('UPDATE lab_upload_info SET subject = ? WHERE chat_id = ?', (None, chat_id))
            return True
        else:
            return False


async def store_week_index(chat_id,week_index):
    """Persist the selected week index for a given chat.

    :param chat_id: Chat id of the user.
    :param week_index: Selected week index to store.
    """
    with sqlite3.connect(LAB_UPLOAD_DATABASE_FILE) as conn:
        cursor = conn.cursor()
        cursor.execute('SELECT * FROM lab_upload_info WHERE chat_id = ?', (chat_id,))
        existing_data = cursor.fetchone()
        if existing_data:
            cursor.execute('UPDATE lab_upload_info SET week_index = ? WHERE chat_id = ?', (week_index, chat_id))
        conn.commit()

async def store_title(chat_id,title):
    """Store or upsert the experiment title for a given chat.

    :param chat_id: Chat id of the user.
    :param title: Experiment title to store.
    """
    with sqlite3.connect(LAB_UPLOAD_DATABASE_FILE) as conn:
        cursor = conn.cursor()
        cursor.execute('SELECT * FROM lab_upload_info WHERE chat_id = ?', (chat_id,))
        existing_data = cursor.fetchone()
        if existing_data:
            cursor.execute('UPDATE lab_upload_info SET title = ? WHERE chat_id = ?', (title, chat_id))
        else:
            cursor.execute('INSERT INTO lab_upload_info (chat_id, title) VALUES (?, ?)',
            (chat_id, title))
        conn.commit()

async def store_pdf_status(chat_id,status):
    """Store or upsert the PDF intake status flag for a chat.

    :param chat_id: Chat id of the user.
    :param status: Status/flag value to store.
    """
    with sqlite3.connect(LAB_UPLOAD_DATABASE_FILE) as conn:
        cursor = conn.cursor()
        cursor.execute('SELECT * FROM lab_upload_info WHERE chat_id = ?', (chat_id,))
        existing_data = cursor.fetchone()
        if existing_data:
            cursor.execute('UPDATE lab_upload_info SET pdf_status = ? WHERE chat_id = ?', (status, chat_id))
        else:
            cursor.execute('INSERT INTO lab_upload_info (chat_id, pdf_status) VALUES (?, ?)',
            (chat_id, status))
        conn.commit()

async def store_title_status(chat_id,status):
    """Store or upsert the "prompt for title" flag for a chat.

    :param chat_id: Chat id of the user.
    :param status: Boolean-like flag indicating whether to get the title.
    """
    with sqlite3.connect(LAB_UPLOAD_DATABASE_FILE) as conn:
        cursor = conn.cursor()
        cursor.execute('SELECT * FROM lab_upload_info WHERE chat_id = ?', (chat_id,))
        existing_data = cursor.fetchone()
        if existing_data:
            cursor.execute('UPDATE lab_upload_info SET get_title = ? WHERE chat_id = ?', (status, chat_id))
        else:
            cursor.execute('INSERT INTO lab_upload_info (chat_id, get_title) VALUES (?, ?)',
            (chat_id, status))
        conn.commit()

async def fetch_required_lab_info(chat_id):
    """Fetch the trio (title, subject, week_index) for the given chat.

    :param chat_id: Chat id of the user.
    :return: Tuple (title, subject, week_index) or ``None`` if not found.
    """
    with sqlite3.connect(LAB_UPLOAD_DATABASE_FILE) as conn:
        cursor = conn.cursor()
        cursor.execute('SELECT title,subject, week_index FROM lab_upload_info WHERE chat_id = ?', (chat_id,))
        lab_info = cursor.fetchone()
        if lab_info:
            return lab_info
        else:
            return None

async def  fetch_title_lab_info(chat_id):
    """Fetch only the title from ``lab_upload_info`` for the given chat.

    :param chat_id: Chat id of the user.
    :return: Tuple containing the title, or ``None`` if not found.
    """
    with sqlite3.connect(LAB_UPLOAD_DATABASE_FILE) as conn:
        cursor = conn.cursor()
        cursor.execute('SELECT title FROM lab_upload_info WHERE chat_id = ?', (chat_id,))
        title_info = cursor.fetchone()
        if title_info:
            return title_info
        else:
            return None


async def fetch_pdf_status(chat_id):
    """Get the stored PDF intake status flag for a chat.

    :param chat_id: Chat id of the user.
    :return: Stored status value or ``None`` if not present.
    """
    with sqlite3.connect(LAB_UPLOAD_DATABASE_FILE) as conn:
        cursor = conn.cursor()
        cursor.execute('SELECT pdf_status FROM lab_upload_info WHERE chat_id = ?',(chat_id,))
        pdf_status = cursor.fetchone()
        if pdf_status:
            return pdf_status[0]
        else:
            return None

async def fetch_title_status(chat_id):
    """Get the stored "prompt for title" flag for a chat.

    :param chat_id: Chat id of the user.
    :return: Boolean-like value or ``None`` if not present.
    """
    with sqlite3.connect(LAB_UPLOAD_DATABASE_FILE) as conn:
        cursor = conn.cursor()
        cursor.execute('SELECT get_title FROM lab_upload_info WHERE chat_id = ?',(chat_id,))
        title_status = cursor.fetchone()
        if title_status:
            return title_status[0]
        else:
            return None

async def delete_title_status_info(chat_id):
    """Clear the stored "prompt for title" flag for the given chat.

    :param chat_id: Chat id of the user.
    :return: True if a row existed and was updated, else False.
    """

    with sqlite3.connect(LAB_UPLOAD_DATABASE_FILE) as conn:
        cursor = conn.cursor()
        cursor.execute('SELECT * FROM lab_upload_info WHERE chat_id = ?', (chat_id,))
        existing_data = cursor.fetchone()
        if existing_data:
            cursor.execute('UPDATE lab_upload_info SET get_title = ? WHERE chat_id = ?', (None, chat_id))
            return True
        else:
            return False
async def delete_pdf_status_info(chat_id):
    """Clear the stored PDF intake status for the given chat.

    :param chat_id: Chat id of the user.
    :return: True if a row existed and was updated, else False.
    """
    with sqlite3.connect(LAB_UPLOAD_DATABASE_FILE) as conn:
        cursor = conn.cursor()
        cursor.execute('SELECT * FROM lab_upload_info WHERE chat_id = ?', (chat_id,))
        existing_data = cursor.fetchone()
        if existing_data:
            cursor.execute('UPDATE lab_upload_info SET pdf_status = ? WHERE chat_id = ?', (None, chat_id))
            return True
        else:
            return False

async def delete_indexes_and_title_info(chat_id):
    """Clear title, subject, and week index selections for the given chat.

    :param chat_id: Chat id of the user.
    :return: True if a row existed and was updated; otherwise, None.
    """
    with sqlite3.connect(LAB_UPLOAD_DATABASE_FILE) as conn:
        cursor = conn.cursor()
        cursor.execute('SELECT * FROM lab_upload_info WHERE chat_id = ?', (chat_id,))
        existing_data = cursor.fetchone()
        if existing_data:
            cursor.execute('UPDATE lab_upload_info SET title = ?, subject = ?, week_index = ? WHERE chat_id = ?', (None,None,None, chat_id))
            conn.commit()
            return True

async def delete_lab_upload_data(chat_id):
    """Delete the entire ``lab_upload_info`` row for the given chat id."""
    with sqlite3.connect(LAB_UPLOAD_DATABASE_FILE) as conn:
        cursor = conn.cursor()
        cursor.execute("DELETE FROM lab_upload_info WHERE chat_id=?",(chat_id,))
        conn.commit()

async def delete_subjects_and_weeks_data(chat_id):
    """Delete lab upload selections for the given chat id (called by settings button)."""
    await delete_lab_upload_data(chat_id)

async def delete_labs_subjects_weeks_all_users():
    """
    Clear the entire ``lab_upload_info`` table for all users/chats.
    """
    with sqlite3.connect(LAB_UPLOAD_DATABASE_FILE) as conn:
        cursor = conn.cursor()
        cursor.execute("DELETE FROM lab_upload_info")
        conn.commit()

async def store_credentials_in_database(chat_id, username, password):
    """Upsert a chat's credentials into ``credentials.db``.

    If a row for ``chat_id`` exists it is updated, otherwise a new row is
    inserted.

    :param chat_id: Chat id of the user.
    :param username: Username to store.
    :param password: Password to store.
    """
    encrypted_password = encrypt_password(password)
    with sqlite3.connect(CREDENTIALS_DATABASE) as conn:
        cursor = conn.cursor()
        # Check if the chat_id already exists
        cursor.execute('SELECT * FROM credentials WHERE chat_id = ?', (chat_id,))
        existing_row = cursor.fetchone()
        if existing_row:
            # If chat_id exists, update the row
            cursor.execute('UPDATE credentials SET username = ?, password = ? WHERE chat_id = ?',
                           (username, encrypted_password, chat_id))
        else:
            # If chat_id does not exist, insert a new row
            cursor.execute("INSERT INTO credentials (chat_id, username, password) VALUES (?, ?, ?)",
                           (chat_id, username, encrypted_password))
        conn.commit()

async def fetch_row_count_credentials_database():
    """
    This Function is used to fetch the number of rows present in the credentials database.
    """
    with sqlite3.connect(CREDENTIALS_DATABASE) as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT COUNT(*) FROM credentials")
        total_count = cursor.fetchone()[0]
    return total_count

async def fetch_credentials_from_database(chat_id):
    """
    This Function is used to fetch the username and password based on the chat_id of the user from the database.
    :param chat_id: Chat_id of the user based on the message
    :return: returns tuple containing username and password"""
    with sqlite3.connect(CREDENTIALS_DATABASE) as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT username,password FROM credentials WHERE chat_id = ?", (chat_id,))
        credentials = cursor.fetchone()
        if credentials is None:
            return None,None
        return credentials[0], decrypt_password(credentials[1])

async def fetch_username_from_credentials(chat_id):
    """
    This Function is used to fetch the username from the local database
    :param chat_id: Chat_id of the user
    :return: Returns the username"""
    with sqlite3.connect(CREDENTIALS_DATABASE) as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT username FROM credentials WHERE chat_id = ?",(chat_id,))
        username = cursor.fetchone()
        if username is None:
            return None
        return username[0]

async def check_chat_id_in_database(chat_id):
    """
    This Function is used to check whether the chat_id is present in the database or not.
    If the chat_id is present in the database then it returns true
    :chat_id: Chat id of the user based on the message recieved
    :return: return a boolean value"""
    with sqlite3.connect(CREDENTIALS_DATABASE) as conn:
        cursor = conn.cursor()
        cursor.execute(
            "SELECT EXISTS (SELECT 1 FROM credentials WHERE chat_id = ?)",
            (chat_id,)
        )
        result = cursor.fetchone()
        return bool(result[0]) if result else False
    
async def delete_user_credentials(chat_id):
    """
    Delete the user credentials data from the SQLite database.

    Parameters:
        chat_id (int): The chat ID of the user.
    """
    try:
        with sqlite3.connect(CREDENTIALS_DATABASE) as conn:
            cursor = conn.cursor()
            cursor.execute("DELETE FROM credentials WHERE chat_id=?", (chat_id,))
            conn.commit()
            return True
    except Exception as e:
        print(f"Error removing creddentials from the database : {e}")
        return False

async def clear_credentials_table():
    """
    This function is used to clear all the rows in credentials table in the database
    """
    with sqlite3.connect(CREDENTIALS_DATABASE) as conn:
        cursor = conn.cursor()
        cursor.execute("DELETE FROM credentials")
        conn.commit()
        return True


async def get_chat_ids_of_the_banned_username(username):
    """
    This Function is used to get the chat_id of the banned username from the credentails database
    :param username: Username of the user
    :return: Returns chat id of the username
    """
    with sqlite3.connect(CREDENTIALS_DATABASE) as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT chat_id FROM credentials WHERE LOWER(username) LIKE LOWER(?) || '%'",(f"{username}",))
        chat_ids = [row[0] for row in cursor.fetchall()]
        return chat_ids

async def delete_banned_username_credentials_data(username):
    """
    This function is used to delete the row of banned user from the credentials database
    :username: Username of the banned user
    """
    with sqlite3.connect(CREDENTIALS_DATABASE) as conn:
        cursor = conn.cursor()
        cursor.execute("DELETE FROM credentials WHERE LOWER(?) LIKE LOWER(username || '%')",(f"{username}",))
        print("deleted successfully")
        conn.commit()
async def fetch_row_count_banned_user_database():
    """
    This function is used to fetch the number of rows present in the banned users database
    :return: Returns the number of rows in int.
    """
    with sqlite3.connect(CREDENTIALS_DATABASE) as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT COUNT(*) FROM banned_users")
        total_count = cursor.fetchone()[0]
    return total_count

async def clear_banned_usernames_table():
    """
    This function is used to clear all the rows in banned_users table in the database
    """
    with sqlite3.connect(CREDENTIALS_DATABASE) as conn:
        cursor = conn.cursor()
        cursor.execute("DELETE FROM banned_users")
        conn.commit()
        return True

async def store_banned_username(username):
    """
    This Function is used to store the banned username in the database
    :param username : Username of the banned user.
    Note : Store the banned username by converting it to lowercase or uppercase
    """
    banned_username = username.lower()  # Convert username to lowercase
    with sqlite3.connect(CREDENTIALS_DATABASE) as conn:
        cursor = conn.cursor()
        try:
            # Check if the username already exists in the database
            cursor.execute('SELECT 1 FROM banned_users WHERE username = ?', (banned_username,))
            if cursor.fetchone() is None:
                # Insert the username if it does not exist in the database
                cursor.execute('INSERT INTO banned_users (username) VALUES (?)', (banned_username,))
                conn.commit()
        except sqlite3.IntegrityError as e:
            print(f"Error storing banned users to local database: {e}")

async def get_all_banned_usernames():
    """
    This Function is used to get all the banned usernames
    :return: Returns a tuple containing all the usernames
    """
    with sqlite3.connect(CREDENTIALS_DATABASE) as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM banned_users")
        # print(cursor.fetchall())
        banned_usernames = [row[0] for row in cursor.fetchall()]
        return banned_usernames

async def remove_banned_username(username):
    """
    This Function is used to remove the banned username,
    Basically this means unban of the user
    :param username : Username of the user
    Note : While deleting send the username in the same letter case when it is stored in the database
    """
    with sqlite3.connect(CREDENTIALS_DATABASE) as conn:
        cursor = conn.cursor()
        cursor.execute('DELETE FROM banned_users WHERE username = ?',(username,))
        conn.commit()

delete_banned_username = remove_banned_username

async def get_bool_banned_username(username):
    """
    This function is used to know whether a username is banned username or not.
    :param username: Username of the user.
    :return: Boolean value.
    True - User is banned
    False - User is not banned
    """
    with sqlite3.connect(CREDENTIALS_DATABASE) as conn:
        cursor = conn.cursor()
        cursor.execute('SELECT * FROM banned_users WHERE LOWER(?) LIKE LOWER(username || "%")',(f"{username}",))
        row = cursor.fetchone()
        if row:
            return True
        else:
            return False
async def fetch_row_count_reports_database():
    """
    This function is used to fetch the number of rows present in the reports database
    :return: Returns the number of rows in int.
    """
    with sqlite3.connect(REPORTS_DATABASE_FILE) as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT COUNT(*) FROM pending_reports")
        total_count = cursor.fetchone()[0]
    return total_count

async def store_reports(unique_id, user_id=None, message=None, chat_id=None, 
                        replied_message=None, replied_maintainer=None, reply_status=None,
                        submitted_date=None, replied_date=None):
    """Insert or update a user report in ``reports.db``.

    If a report with the same ``unique_id`` already exists, only the
    non-None fields provided will be updated. Otherwise, a new record is
    inserted. Automatically captures current Indian timezone (IST) for
    submitted_date on insert, and replied_date on reply resolution.

    :param unique_id: Stable report/thread identifier.
    :param user_id: Sender identifier (optional).
    :param message: The original report text (optional for updates).
    :param chat_id: Chat id from which the report came (optional for updates).
    :param replied_message: Maintainer reply text (optional).
    :param replied_maintainer: Who replied (optional).
    :param reply_status: 0 for pending, 1 for replied.
    :param submitted_date: Timestamp in Indian timezone (Asia/Kolkata).
    :param replied_date: Timestamp in Indian timezone (Asia/Kolkata).
    """
    try:
        from pytz import timezone
        from datetime import datetime
        now_ist = datetime.now(timezone("Asia/Kolkata")).strftime("%Y-%m-%d %H:%M:%S")

        with sqlite3.connect(REPORTS_DATABASE_FILE) as conn:
            c = conn.cursor()
            
            # Check if the report with the unique_id already exists
            c.execute("SELECT * FROM pending_reports WHERE unique_id = ?", (unique_id,))
            existing_report = c.fetchone()
            
            if existing_report:
                # Update existing report fields if they are provided
                if user_id is not None:
                    c.execute("UPDATE pending_reports SET user_id = ? WHERE unique_id = ?", (user_id, unique_id))
                if message is not None:
                    c.execute("UPDATE pending_reports SET message = ? WHERE unique_id = ?", (message, unique_id))
                if chat_id is not None:
                    c.execute("UPDATE pending_reports SET chat_id = ? WHERE unique_id = ?", (chat_id, unique_id))
                if replied_message is not None:
                    c.execute("UPDATE pending_reports SET replied_message = ? WHERE unique_id = ?", (replied_message, unique_id))
                if replied_maintainer is not None:
                    c.execute("UPDATE pending_reports SET replied_maintainer = ? WHERE unique_id = ?", (replied_maintainer, unique_id))
                if reply_status is not None:
                    c.execute("UPDATE pending_reports SET reply_status = ? WHERE unique_id = ?", (reply_status, unique_id))
                if submitted_date is not None:
                    c.execute("UPDATE pending_reports SET submitted_date = ? WHERE unique_id = ?", (submitted_date, unique_id))
                if reply_status in (1, True, "1"):
                    effective_reply_date = replied_date or now_ist
                    c.execute("UPDATE pending_reports SET replied_date = ? WHERE unique_id = ?", (effective_reply_date, unique_id))
                elif replied_date is not None:
                    c.execute("UPDATE pending_reports SET replied_date = ? WHERE unique_id = ?", (replied_date, unique_id))
            else:
                # Insert new report if it doesn't exist
                effective_submitted_date = submitted_date or now_ist
                c.execute("""
                    INSERT INTO pending_reports (
                        unique_id, user_id, message, chat_id, 
                        replied_message, replied_maintainer, reply_status,
                        submitted_date, replied_date
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """, (unique_id, user_id, message, chat_id, replied_message, replied_maintainer, reply_status, effective_submitted_date, replied_date))
            
            conn.commit()
    except Exception as e:
        print(f"Error storing the report message {e}")

async def load_reports(unique_id):
    """Fetch a single report row by ``unique_id`` from ``reports.db``.

    :param unique_id: The report/thread identifier.
    :return: Tuple row if found; otherwise None.
    """
    with sqlite3.connect(REPORTS_DATABASE_FILE ) as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM pending_reports WHERE unique_id=?",(unique_id,))
        row = cursor.fetchone()
        return row
    
async def load_allreports():
    """Return all pending reports (``reply_status = 0``).

    :return: List of tuples (unique_id, user_id, message, chat_id, submitted_date).
    """
    with sqlite3.connect(REPORTS_DATABASE_FILE) as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT unique_id, user_id, message, chat_id, submitted_date FROM pending_reports WHERE reply_status = 0")
        all_messages = cursor.fetchall()
        return all_messages

async def load_all_replied_reports():
    """Return all replied reports (``reply_status = 1``).

    :return: List of tuples for every replied report.
    """
    with sqlite3.connect(REPORTS_DATABASE_FILE) as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM pending_reports WHERE reply_status = 1")
        all_messages = cursor.fetchall()
        return all_messages



async def delete_report(unique_id):
    """Delete the report row that matches ``unique_id`` from ``reports.db``."""
    with sqlite3.connect(REPORTS_DATABASE_FILE) as conn:
        cursor = conn.cursor()
        cursor.execute("DELETE FROM pending_reports WHERE unique_id=?",(unique_id,))
        conn.commit()
async def clear_reports():
    """Clear all rows from the ``pending_reports`` table."""
    with sqlite3.connect(REPORTS_DATABASE_FILE) as conn:
        cursor = conn.cursor()
        cursor.execute("DELETE FROM pending_reports")
        conn.commit()

async def pg_bool_to_sqlite_bool(pgbool):
    """
    Convert a Python/PG boolean into an integer suitable for SQLite.

    :param pgbool: Truthy/falsy value.
    :return: 1 if truthy else 0.
    """
    return 1 if pgbool else 0


_UNSET = object()


def _now_ist_str() -> str:
    return datetime.now(timezone("Asia/Kolkata")).strftime("%Y-%m-%d %H:%M:%S")


def parse_schedule_time_ist(raw_time: str) -> str:
    """Parse an IST schedule timestamp into normalized 'YYYY-MM-DD HH:MM:SS' format.

    Accepts 'YYYY-MM-DD HH:MM', 'YYYY-MM-DD HH:MM:SS', 'YYYY-MM-DDTHH:MM',
    or 'HH:MM' (today in Asia/Kolkata, or tomorrow if HH:MM has already passed).
    """
    text = str(raw_time or "").strip()
    if not text:
        raise ValueError("Scheduled time cannot be empty.")

    ist = timezone("Asia/Kolkata")
    now_ist = datetime.now(ist)

    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%dT%H:%M"):
        try:
            dt = datetime.strptime(text, fmt)
            return dt.strftime("%Y-%m-%d %H:%M:%S")
        except ValueError:
            continue

    for time_fmt in ("%H:%M:%S", "%H:%M"):
        try:
            t_obj = datetime.strptime(text, time_fmt).time()
            candidate = now_ist.replace(hour=t_obj.hour, minute=t_obj.minute, second=t_obj.second, microsecond=0)
            if candidate <= now_ist:
                candidate = candidate + timedelta(days=1)
            return candidate.strftime("%Y-%m-%d %H:%M:%S")
        except ValueError:
            continue

    raise ValueError("Invalid time format. Use 'YYYY-MM-DD HH:MM' or 'HH:MM' (IST).")


def matches_username_pattern(username, patterns) -> bool:
    """Return True if username matches any case-insensitive prefix or wildcard pattern."""
    if not username:
        return False
    uname = str(username).strip().lower()
    if not uname:
        return False
    for pat in patterns:
        if any(ch in pat for ch in ("*", "?", "[")):
            if fnmatch.fnmatchcase(uname, pat):
                return True
        elif uname.startswith(pat):
            return True
    return False


def fetch_sqlite_pattern_chat_ids(username_pattern: str):
    """Return set of chat_ids from SQLite credentials and sessions matching ``username_pattern``."""
    patterns = [p.strip().lower() for p in str(username_pattern or "").split(",") if p.strip()]
    if not patterns:
        return set()
    matched = set()
    for db_file, sql in (
        (CREDENTIALS_DATABASE, "SELECT chat_id, username FROM credentials"),
        (DATABASE_FILE, "SELECT chat_id, user_id FROM sessions"),
    ):
        try:
            with sqlite3.connect(db_file) as conn:
                cursor = conn.cursor()
                cursor.execute(sql)
                for cid, uname in cursor.fetchall():
                    if cid and matches_username_pattern(uname, patterns):
                        matched.add(int(cid))
        except Exception:
            pass
    return matched


async def create_scheduled_announcements_table():
    """Create ``scheduled_announcements`` table in ``reports.db`` if missing."""
    with sqlite3.connect(REPORTS_DATABASE_FILE) as conn:
        cursor = conn.cursor()
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS scheduled_announcements (
                schedule_id TEXT PRIMARY KEY,
                announcement_text TEXT NOT NULL,
                target TEXT NOT NULL,
                recipient_chat_id INTEGER,
                username_pattern TEXT,
                scheduled_at TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending',
                created_by INTEGER,
                created_at TEXT,
                updated_at TEXT,
                sent_at TEXT,
                result_summary TEXT
            )
        """)
        conn.commit()


async def create_update_announcements_table():
    """Create ``update_announcements`` table in ``reports.db`` if missing."""
    with sqlite3.connect(REPORTS_DATABASE_FILE) as conn:
        cursor = conn.cursor()
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS update_announcements (
                update_id TEXT PRIMARY KEY,
                announcement_text TEXT NOT NULL,
                is_active INTEGER NOT NULL DEFAULT 1,
                created_by INTEGER,
                created_at TEXT
            )
        """)
        conn.commit()


async def create_update_announcement_seen_table():
    """Create ``update_announcement_seen`` table in ``reports.db`` if missing."""
    with sqlite3.connect(REPORTS_DATABASE_FILE) as conn:
        cursor = conn.cursor()
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS update_announcement_seen (
                update_id TEXT NOT NULL,
                chat_id INTEGER NOT NULL,
                seen_at TEXT,
                PRIMARY KEY (update_id, chat_id)
            )
        """)
        conn.commit()


def _row_to_scheduled_dict(row) -> dict:
    return {
        "schedule_id": row[0],
        "announcement_text": row[1],
        "target": row[2],
        "recipient_chat_id": row[3],
        "username_pattern": row[4],
        "scheduled_at": row[5],
        "status": row[6],
        "created_by": row[7],
        "created_at": row[8],
        "updated_at": row[9],
        "sent_at": row[10],
        "result_summary": row[11],
    }


async def store_scheduled_announcement(
    schedule_id: str,
    announcement_text: str,
    target: str,
    scheduled_at: str,
    recipient_chat_id=None,
    username_pattern=None,
    status: str = "pending",
    created_by=None,
    created_at=None,
    updated_at=None,
    sent_at=None,
    result_summary=None,
):
    """Insert or replace a scheduled announcement row in SQLite."""
    now_str = _now_ist_str()
    created_ts = created_at or now_str
    updated_ts = updated_at or now_str
    with sqlite3.connect(REPORTS_DATABASE_FILE) as conn:
        cursor = conn.cursor()
        cursor.execute("""
            INSERT OR REPLACE INTO scheduled_announcements (
                schedule_id, announcement_text, target, recipient_chat_id,
                username_pattern, scheduled_at, status, created_by,
                created_at, updated_at, sent_at, result_summary
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (
            schedule_id,
            announcement_text,
            target,
            recipient_chat_id,
            username_pattern,
            scheduled_at,
            status,
            created_by,
            created_ts,
            updated_ts,
            sent_at,
            result_summary,
        ))
        conn.commit()


async def fetch_scheduled_announcement(schedule_id: str):
    """Fetch a single scheduled announcement dict by ``schedule_id``."""
    with sqlite3.connect(REPORTS_DATABASE_FILE) as conn:
        cursor = conn.cursor()
        cursor.execute("""
            SELECT schedule_id, announcement_text, target, recipient_chat_id,
                   username_pattern, scheduled_at, status, created_by,
                   created_at, updated_at, sent_at, result_summary
            FROM scheduled_announcements
            WHERE schedule_id = ?
        """, (schedule_id,))
        row = cursor.fetchone()
        return _row_to_scheduled_dict(row) if row else None


async def fetch_scheduled_announcements(status: str = None, limit: int = 50):
    """Fetch scheduled announcements optionally filtered by status, ordered by scheduled_at."""
    with sqlite3.connect(REPORTS_DATABASE_FILE) as conn:
        cursor = conn.cursor()
        if status and status != "all":
            cursor.execute("""
                SELECT schedule_id, announcement_text, target, recipient_chat_id,
                       username_pattern, scheduled_at, status, created_by,
                       created_at, updated_at, sent_at, result_summary
                FROM scheduled_announcements
                WHERE status = ?
                ORDER BY scheduled_at ASC
                LIMIT ?
            """, (status, limit))
        else:
            cursor.execute("""
                SELECT schedule_id, announcement_text, target, recipient_chat_id,
                       username_pattern, scheduled_at, status, created_by,
                       created_at, updated_at, sent_at, result_summary
                FROM scheduled_announcements
                ORDER BY scheduled_at DESC
                LIMIT ?
            """, (limit,))
        return [_row_to_scheduled_dict(row) for row in cursor.fetchall()]


async def fetch_due_scheduled_announcements(now_ist: str = None):
    """Return pending scheduled announcements whose ``scheduled_at <= now_ist``."""
    cutoff = now_ist or _now_ist_str()
    with sqlite3.connect(REPORTS_DATABASE_FILE) as conn:
        cursor = conn.cursor()
        cursor.execute("""
            SELECT schedule_id, announcement_text, target, recipient_chat_id,
                   username_pattern, scheduled_at, status, created_by,
                   created_at, updated_at, sent_at, result_summary
            FROM scheduled_announcements
            WHERE status = 'pending' AND scheduled_at <= ?
            ORDER BY scheduled_at ASC
        """, (cutoff,))
        return [_row_to_scheduled_dict(row) for row in cursor.fetchall()]


async def update_scheduled_announcement(
    schedule_id: str,
    announcement_text=_UNSET,
    scheduled_at=_UNSET,
    target=_UNSET,
    recipient_chat_id=_UNSET,
    username_pattern=_UNSET,
    status=_UNSET,
    sent_at=_UNSET,
    result_summary=_UNSET,
) -> bool:
    """Update provided fields on a scheduled announcement row."""
    updates = []
    params = []
    field_map = [
        ("announcement_text", announcement_text),
        ("scheduled_at", scheduled_at),
        ("target", target),
        ("recipient_chat_id", recipient_chat_id),
        ("username_pattern", username_pattern),
        ("status", status),
        ("sent_at", sent_at),
        ("result_summary", result_summary),
    ]
    for col, val in field_map:
        if val is not _UNSET:
            updates.append(f"{col} = ?")
            params.append(val)
    if not updates:
        return False
    updates.append("updated_at = ?")
    params.append(_now_ist_str())
    params.append(schedule_id)

    with sqlite3.connect(REPORTS_DATABASE_FILE) as conn:
        cursor = conn.cursor()
        cursor.execute(
            f"UPDATE scheduled_announcements SET {', '.join(updates)} WHERE schedule_id = ?",
            params,
        )
        conn.commit()
        return cursor.rowcount > 0


async def set_update_announcement(
    update_id: str,
    announcement_text: str,
    created_by=None,
    created_at: str = None,
    active: bool = True,
):
    """Store a post-update announcement (deactivating prior ones when active=True)."""
    ts = created_at or _now_ist_str()
    with sqlite3.connect(REPORTS_DATABASE_FILE) as conn:
        cursor = conn.cursor()
        if active:
            cursor.execute("UPDATE update_announcements SET is_active = 0 WHERE is_active = 1")
        cursor.execute("""
            INSERT OR REPLACE INTO update_announcements (
                update_id, announcement_text, is_active, created_by, created_at
            ) VALUES (?, ?, ?, ?, ?)
        """, (update_id, announcement_text, 1 if active else 0, created_by, ts))
        conn.commit()


async def deactivate_update_announcements():
    """Mark all post-update announcements inactive."""
    with sqlite3.connect(REPORTS_DATABASE_FILE) as conn:
        cursor = conn.cursor()
        cursor.execute("UPDATE update_announcements SET is_active = 0 WHERE is_active = 1")
        conn.commit()


async def fetch_active_update_announcement():
    """Return the latest active post-update announcement dict, or None."""
    with sqlite3.connect(REPORTS_DATABASE_FILE) as conn:
        cursor = conn.cursor()
        cursor.execute("""
            SELECT update_id, announcement_text, is_active, created_by, created_at
            FROM update_announcements
            WHERE is_active = 1
            ORDER BY created_at DESC
            LIMIT 1
        """)
        row = cursor.fetchone()
        if not row:
            return None
        return {
            "update_id": row[0],
            "announcement_text": row[1],
            "is_active": bool(row[2]),
            "created_by": row[3],
            "created_at": row[4],
        }


async def has_seen_update_announcement(update_id: str, chat_id: int) -> bool:
    """Return True if ``chat_id`` already received ``update_id``."""
    with sqlite3.connect(REPORTS_DATABASE_FILE) as conn:
        cursor = conn.cursor()
        cursor.execute(
            "SELECT 1 FROM update_announcement_seen WHERE update_id = ? AND chat_id = ?",
            (update_id, int(chat_id)),
        )
        return cursor.fetchone() is not None


async def mark_update_announcement_seen(update_id: str, chat_id: int, seen_at: str = None):
    """Record that ``chat_id`` has received ``update_id``."""
    ts = seen_at or _now_ist_str()
    with sqlite3.connect(REPORTS_DATABASE_FILE) as conn:
        cursor = conn.cursor()
        cursor.execute("""
            INSERT OR IGNORE INTO update_announcement_seen (update_id, chat_id, seen_at)
            VALUES (?, ?, ?)
        """, (update_id, int(chat_id), ts))
        conn.commit()


async def count_update_announcement_seen(update_id: str) -> int:
    """Return total users who have received ``update_id``."""
    with sqlite3.connect(REPORTS_DATABASE_FILE) as conn:
        cursor = conn.cursor()
        cursor.execute(
            "SELECT COUNT(*) FROM update_announcement_seen WHERE update_id = ?",
            (update_id,),
        )
        row = cursor.fetchone()
        return int(row[0]) if row else 0


async def fetch_seen_chat_ids(update_id: str):
    """Return a set of chat_ids that have already seen ``update_id``."""
    with sqlite3.connect(REPORTS_DATABASE_FILE) as conn:
        cursor = conn.cursor()
        cursor.execute(
            "SELECT chat_id FROM update_announcement_seen WHERE update_id = ?",
            (update_id,),
        )
        return {int(row[0]) for row in cursor.fetchall()}


async def create_issue_tracker_tables():
    """Create ``issue_tracker`` and ``bot_metadata`` tables in ``reports.db`` if missing."""
    with sqlite3.connect(REPORTS_DATABASE_FILE) as conn:
        cursor = conn.cursor()
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS issue_tracker (
                issue_id TEXT PRIMARY KEY,
                title TEXT NOT NULL,
                error_signature TEXT,
                severity TEXT NOT NULL DEFAULT 'medium',
                status TEXT NOT NULL DEFAULT 'open',
                proposed_fix TEXT,
                admin_suggestion TEXT,
                commit_hash TEXT,
                included_in_digest INTEGER NOT NULL DEFAULT 0,
                created_at TEXT,
                fixed_at TEXT,
                updated_at TEXT
            )
        """)
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS bot_metadata (
                meta_key TEXT PRIMARY KEY,
                meta_value TEXT,
                updated_at TEXT
            )
        """)
        conn.commit()


def _row_to_issue_dict(row):
    if not row:
        return None
    return {
        "issue_id": row[0],
        "title": row[1],
        "error_signature": row[2],
        "severity": row[3],
        "status": row[4],
        "proposed_fix": row[5],
        "admin_suggestion": row[6],
        "commit_hash": row[7],
        "included_in_digest": bool(row[8]),
        "created_at": row[9],
        "fixed_at": row[10],
        "updated_at": row[11],
    }


async def upsert_tracked_issue(
    issue_id: str,
    title: str,
    error_signature: str = None,
    severity: str = "medium",
    status: str = "open",
    proposed_fix: str = None,
    admin_suggestion: str = None,
    commit_hash: str = None,
):
    """Insert or update a tracked issue in SQLite ``issue_tracker``."""
    ts = _now_ist_str()
    fixed_at = ts if status == "fixed" else None
    with sqlite3.connect(REPORTS_DATABASE_FILE) as conn:
        cursor = conn.cursor()
        cursor.execute("""
            INSERT INTO issue_tracker (
                issue_id, title, error_signature, severity, status,
                proposed_fix, admin_suggestion, commit_hash,
                included_in_digest, created_at, fixed_at, updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?)
            ON CONFLICT(issue_id) DO UPDATE SET
                title = COALESCE(excluded.title, issue_tracker.title),
                error_signature = COALESCE(excluded.error_signature, issue_tracker.error_signature),
                severity = COALESCE(excluded.severity, issue_tracker.severity),
                status = excluded.status,
                proposed_fix = COALESCE(excluded.proposed_fix, issue_tracker.proposed_fix),
                admin_suggestion = COALESCE(excluded.admin_suggestion, issue_tracker.admin_suggestion),
                commit_hash = COALESCE(excluded.commit_hash, issue_tracker.commit_hash),
                fixed_at = COALESCE(excluded.fixed_at, issue_tracker.fixed_at),
                updated_at = excluded.updated_at
        """, (issue_id, title, error_signature, severity, status, proposed_fix, admin_suggestion, commit_hash, ts, fixed_at, ts))
        conn.commit()
    return await fetch_tracked_issue(issue_id)


async def fetch_tracked_issue(issue_id: str):
    """Fetch a single tracked issue from SQLite."""
    with sqlite3.connect(REPORTS_DATABASE_FILE) as conn:
        cursor = conn.cursor()
        cursor.execute("""
            SELECT issue_id, title, error_signature, severity, status,
                   proposed_fix, admin_suggestion, commit_hash,
                   included_in_digest, created_at, fixed_at, updated_at
            FROM issue_tracker WHERE issue_id = ?
        """, (issue_id,))
        return _row_to_issue_dict(cursor.fetchone())


async def list_tracked_issues(status: str = None, limit: int = 50):
    """List tracked issues from SQLite."""
    with sqlite3.connect(REPORTS_DATABASE_FILE) as conn:
        cursor = conn.cursor()
        if status and status != "all":
            cursor.execute("""
                SELECT issue_id, title, error_signature, severity, status,
                       proposed_fix, admin_suggestion, commit_hash,
                       included_in_digest, created_at, fixed_at, updated_at
                FROM issue_tracker WHERE status = ?
                ORDER BY updated_at DESC LIMIT ?
            """, (status, int(limit)))
        else:
            cursor.execute("""
                SELECT issue_id, title, error_signature, severity, status,
                       proposed_fix, admin_suggestion, commit_hash,
                       included_in_digest, created_at, fixed_at, updated_at
                FROM issue_tracker
                ORDER BY updated_at DESC LIMIT ?
            """, (int(limit),))
        return [_row_to_issue_dict(r) for r in cursor.fetchall()]


async def fetch_undigested_fixed_issues():
    """Return fixed issues in SQLite not yet included in the 9 PM daily digest."""
    with sqlite3.connect(REPORTS_DATABASE_FILE) as conn:
        cursor = conn.cursor()
        cursor.execute("""
            SELECT issue_id, title, error_signature, severity, status,
                   proposed_fix, admin_suggestion, commit_hash,
                   included_in_digest, created_at, fixed_at, updated_at
            FROM issue_tracker
            WHERE status = 'fixed' AND included_in_digest = 0
            ORDER BY fixed_at ASC
        """)
        return [_row_to_issue_dict(r) for r in cursor.fetchall()]


async def mark_issues_digested(issue_ids):
    """Mark tracked issues as included_in_digest = 1 in SQLite."""
    if not issue_ids:
        return
    with sqlite3.connect(REPORTS_DATABASE_FILE) as conn:
        cursor = conn.cursor()
        placeholders = ",".join("?" for _ in issue_ids)
        cursor.execute(
            f"UPDATE issue_tracker SET included_in_digest = 1 WHERE issue_id IN ({placeholders})",
            list(issue_ids),
        )
        conn.commit()


async def get_bot_metadata(meta_key: str):
    """Read a metadata value from SQLite ``bot_metadata``."""
    with sqlite3.connect(REPORTS_DATABASE_FILE) as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT meta_value FROM bot_metadata WHERE meta_key = ?", (meta_key,))
        row = cursor.fetchone()
        return row[0] if row else None


async def set_bot_metadata(meta_key: str, meta_value: str):
    """Persist a metadata key-value pair in SQLite ``bot_metadata``."""
    ts = _now_ist_str()
    with sqlite3.connect(REPORTS_DATABASE_FILE) as conn:
        cursor = conn.cursor()
        cursor.execute("""
            INSERT INTO bot_metadata (meta_key, meta_value, updated_at)
            VALUES (?, ?, ?)
            ON CONFLICT(meta_key) DO UPDATE SET
                meta_value = excluded.meta_value,
                updated_at = excluded.updated_at
        """, (meta_key, str(meta_value), ts))
        conn.commit()

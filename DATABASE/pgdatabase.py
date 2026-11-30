"""
Persistent PostgreSQL database helpers for the bot.

This module encapsulates all interactions with the primary Postgres
datastore. Unlike the temporary SQLite caches, data written here is
intended to persist across server restarts until explicitly cleared.

Environment variables used for the connection:
- POSTGRES_USER_ID
- POSTGRES_PASSWORD
- POSTGRES_DATABASE
- POSTGRES_HOST
- POSTGRES_PORT

Tables managed here (created on demand):
- user_credentials: Core user record, preferences, and optional lab data.
- banned_users: List of banned usernames.
- bot_managers: Admins/maintainers and their access flags.
- pending_reports: User reports and maintainer replies.
- index_values: JSON-encoded HTML index mappings for scraping pages
    (attendance, biometric, PAT). Stored as rows keyed by ``name``.
- cgpa_tracker / cie_tracker: Tracker state for CGPA and CIE.
"""
import asyncpg, os, json, logging, re
from contextlib import asynccontextmanager
from typing import Optional
from METHODS.crypto_helper import encrypt_password, decrypt_password

logger = logging.getLogger(__name__)

def _clean_env(val):
    if val is None:
        return None
    cleaned = str(val).strip().strip('"').strip("'")
    return cleaned if cleaned else None

# Database Credentials
DATABASE_URL = _clean_env(os.environ.get("DATABASE_URL"))
USER_CRED = _clean_env(os.environ.get("POSTGRES_USER_ID"))
PASSWORD_CRED = _clean_env(os.environ.get("POSTGRES_PASSWORD"))
DATABASE_CRED = _clean_env(os.environ.get("POSTGRES_DATABASE"))
HOST_CRED = _clean_env(os.environ.get("POSTGRES_HOST"))
PORT_CRED = _clean_env(os.environ.get("POSTGRES_PORT"))

_pg_pool: Optional[asyncpg.Pool] = None

def _get_pg_dsn() -> Optional[str]:
    """Resolve PostgreSQL DSN from DATABASE_URL or individual credentials."""
    url = _clean_env(os.environ.get("DATABASE_URL"))
    if url:
        # Heroku/Render use postgres:// which asyncpg requires to be postgresql://
        if url.startswith("postgres://"):
            url = url.replace("postgres://", "postgresql://", 1)
        return url
    return None

async def init_pg_pool(min_size: int = 2, max_size: int = 15) -> Optional[asyncpg.Pool]:
    """Initialize the global PostgreSQL connection pool."""
    global _pg_pool
    if _pg_pool is not None and not _pg_pool._closed:
        return _pg_pool

    dsn = _get_pg_dsn()
    user = _clean_env(os.environ.get("POSTGRES_USER_ID")) or USER_CRED
    password = _clean_env(os.environ.get("POSTGRES_PASSWORD")) or PASSWORD_CRED
    database = _clean_env(os.environ.get("POSTGRES_DATABASE")) or DATABASE_CRED
    host = _clean_env(os.environ.get("POSTGRES_HOST")) or HOST_CRED
    port = _clean_env(os.environ.get("POSTGRES_PORT")) or PORT_CRED or "5432"

    try:
        if dsn:
            masked = re.sub(r":([^:@]+)@", ":****@", dsn)
            logger.info("Attempting PostgreSQL connection via DATABASE_URL: %s", masked)
            _pg_pool = await asyncpg.create_pool(dsn=dsn, min_size=min_size, max_size=max_size)
        elif user and password and database and host:
            logger.info("Attempting PostgreSQL connection to host: %s:%s (user: %s, db: %s)", host, port, user, database)
            _pg_pool = await asyncpg.create_pool(
                user=user,
                password=password,
                database=database,
                host=host,
                port=port,
                min_size=min_size,
                max_size=max_size
            )
        else:
            logger.warning("PostgreSQL credentials not configured. Connection pool not initialized.")
            return None
        logger.info("PostgreSQL connection pool initialized successfully.")
        return _pg_pool
    except Exception as e:
        logger.error("Failed to initialize PostgreSQL pool: %s", e)
        if "[Errno 101]" in str(e) or "Network is unreachable" in str(e) or "2406:" in str(e):
            logger.error(
                "PostgreSQL host returned 'Network is unreachable' (IPv6). "
                "Your Docker/server environment does not have IPv6 routing enabled. "
                "If using Supabase, switch to the Supabase Connection Pooler host (e.g., aws-0-ap-south-1.pooler.supabase.com on port 6543 or 5432) "
                "or use Coolify's built-in PostgreSQL."
            )
        return None

async def close_pg_pool():
    """Gracefully terminate the connection pool on bot shutdown."""
    global _pg_pool
    if _pg_pool and not _pg_pool._closed:
        await _pg_pool.close()
        _pg_pool = None
        logger.info("PostgreSQL connection pool closed.")

class _PooledConnectionProxy:
    """Wrapper that delegates all operations to an acquired asyncpg connection
    and releases it back to the pool upon calling .close()."""
    def __init__(self, pool: asyncpg.Pool, conn: asyncpg.Connection):
        self._pool = pool
        self._conn = conn
        self._released = False

    async def close(self):
        if not self._released:
            self._released = True
            await self._pool.release(self._conn)

    def __getattr__(self, name):
        return getattr(self._conn, name)

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb):
        await self.close()

async def connect_pg_database():
    """Acquire and return a pooled connection to PostgreSQL.

    Returns a pooled connection proxy whose .close() method releases
    the connection back to the pool rather than closing the socket.
    Falls back to a one-off connection if pooling is unavailable.
    """
    global _pg_pool
    if _pg_pool is None or _pg_pool._closed:
        await init_pg_pool()

    if _pg_pool and not _pg_pool._closed:
        raw_conn = await _pg_pool.acquire()
        return _PooledConnectionProxy(_pg_pool, raw_conn)

    # Fallback to direct connection if pooling is unavailable
    dsn = _get_pg_dsn()
    if dsn:
        return await asyncpg.connect(dsn=dsn)
    return await asyncpg.connect(
        user=USER_CRED,
        password=PASSWORD_CRED,
        database=DATABASE_CRED,
        host=HOST_CRED,
        port=PORT_CRED
    )

# async def create_user_credentials_table():  
#     """This function is used to create a table in postgres database if it dosent exist"""
#     conn = await connect_pg_database() 
#     try:
#         await conn.execute(
#             '''
#             CREATE TABLE IF NOT EXISTS user_credentials (
#                 chat_id BIGINT PRIMARY KEY,
#                 username VARCHAR(25),
#                 password VARCHAR(30),
#                 pat_student BOOLEAN DEFAULT false
#             )
#             '''
#         )
#         return True
#     except Exception as e:
#         print(f"Error creating table: {e}")
#         return False
#     finally:
        
#         await conn.close()

async def create_all_pgdatabase_tables():
    """
    Create all required tables in the Postgres database if they do not exist.

    Creates: ``user_credentials``, ``banned_users``, ``bot_managers``,
    ``pending_reports``, ``index_values``, ``cgpa_tracker``, ``cie_tracker``.

    """
    if _pg_pool is None:
        logger.warning("PostgreSQL pool is not initialized. Skipping PostgreSQL table creation.")
        return False

    await create_user_credentials_table()
    await create_banned_users_table()
    await create_bot_managers_tables()
    await create_reports_table()
    await create_indexes_table()
    await create_cgpa_tracker_table()
    await create_cie_tracker_table()
    await create_scheduled_announcements_table()
    await create_update_announcements_table()
    await create_update_announcement_seen_table()
    await create_issue_tracker_tables()

async def create_user_credentials_table():
    """Create the ``user_credentials`` table if it does not exist.

    Columns
    - chat_id BIGINT PRIMARY KEY
    - username VARCHAR(25)
    - password VARCHAR(30)
    - pat_student BOOLEAN DEFAULT FALSE
    - attendance_threshold INTEGER DEFAULT 75
    - biometric_threshold INTEGER DEFAULT 75
    - traditional_ui BOOLEAN DEFAULT TRUE
    - extract_title BOOLEAN DEFAULT TRUE
    - lab_subjects_data TEXT (JSON-serialized)
    - lab_weeks_data TEXT (JSON-serialized)
    """

    connection = await connect_pg_database()
    try:
        await connection.execute(
            """
            CREATE TABLE IF NOT EXISTS user_credentials (
                chat_id BIGINT PRIMARY KEY,
                username  VARCHAR(25),
                password TEXT,
                pat_student  BOOLEAN DEFAULT FALSE,
                attendance_threshold INTEGER DEFAULT 75,
                biometric_threshold INTEGER DEFAULT 75,
                traditional_ui BOOLEAN DEFAULT TRUE,
                extract_title BOOLEAN DEFAULT TRUE,
                lab_subjects_data TEXT,
                lab_weeks_data TEXT
            )

            """)
        # Ensure existing Postgres deployments migrate password column to TEXT for Fernet tokens
        try:
            await connection.execute("ALTER TABLE user_credentials ALTER COLUMN password TYPE TEXT;")
        except Exception:
            pass
        
    except Exception as e:
        print(f"error while creating the user_credentials table {e}")
        return False
    finally:
        await connection.close()


async def create_reports_table():
    """Create the ``pending_reports`` table if it does not exist.

    Stores pending and replied user reports. Maintainers can update reply
    details and status.

    Columns
    - unique_id VARCHAR(75) PRIMARY KEY
    - user_id VARCHAR(25)
    - message TEXT
    - chat_id BIGINT
    - replied_message TEXT
    - replied_maintainer TEXT
    - reply_status BOOLEAN (False = pending, True = replied)
    - submitted_date TEXT
    - replied_date TEXT
    """
    connection = await connect_pg_database()
    try:  
        await connection.execute("""
        CREATE TABLE IF NOT EXISTS pending_reports(
            unique_id VARCHAR(75) PRIMARY KEY,
            user_id VARCHAR(25),
            message TEXT,
            chat_id BIGINT,
            replied_message TEXT,
            replied_maintainer TEXT,
            reply_status BOOLEAN,
            submitted_date TEXT,
            replied_date TEXT
        )
    """)
        try:
            await connection.execute("ALTER TABLE pending_reports ADD COLUMN IF NOT EXISTS submitted_date TEXT")
            await connection.execute("ALTER TABLE pending_reports ADD COLUMN IF NOT EXISTS replied_date TEXT")
        except Exception:
            pass
        return True
    except Exception as e:
        print(f"error creating report table : {e}")
        return False
    finally:
        await connection.close()

async def create_banned_users_table():
    """Create the ``banned_users`` table if it does not exist."""
    connection = await connect_pg_database()
    
    # Create the banned_users table in the PSQL database.
    try:
        await connection.execute(
            '''
            CREATE TABLE IF NOT EXISTS banned_users (
                username TEXT PRIMARY KEY
                )
            ''')
        return True

    except Exception as e:
        print(f"Error creating banned_users table : {e}")
        return False

    finally:
        await connection.close()

async def create_bot_managers_tables():
    """Create the ``bot_managers`` table if it does not exist.

    Tracks admins/maintainers and granular access flags used by the bot's
    management features.
    """
    # Connect to PostgreSQL database
    connection = await connect_pg_database()
    try:
        # Create table in database
        await connection.execute('''
            CREATE TABLE IF NOT EXISTS bot_managers (
            chat_id BIGINT PRIMARY KEY,
            admin BOOLEAN DEFAULT FALSE,
            maintainer BOOLEAN DEFAULT FALSE,
            name VARCHAR(60),
            control_access VARCHAR(60),
            access_users BOOLEAN DEFAULT TRUE,
            announcement BOOLEAN DEFAULT FALSE,
            configure BOOLEAN DEFAULT FALSE,
            show_reports BOOLEAN DEFAULT FALSE,
            reply_reports BOOLEAN DEFAULT FALSE,
            clear_reports BOOLEAN DEFAULT FALSE,
            ban_username BOOLEAN DEFAULT FALSE,
            unban_username BOOLEAN DEFAULT FALSE,
            manage_maintainers BOOLEAN DEFAULT FALSE,
            logs BOOLEAN DEFAULT FALSE
            )''')
        return True

    except Exception as e:
        print(f"Error creating table: {e}")
        return False
    finally:
        await connection.close()

async def create_indexes_table():
    """
    Create the ``index_values`` table for storing JSON index mappings.

    The table lives in Postgres. Each row represents a named set of HTML
    index values used by the scraper to parse server-provided pages.
    Common names include ``ATTENDANCE_INDEX_VALUES``,
    ``BIOMETRIC_INDEX_VALUES``, and ``PAT_INDEX_VALUES``.
    """
    connection = await connect_pg_database()
    try:
        await connection.execute(
            """
            CREATE TABLE IF NOT EXISTS index_values(
            name VARCHAR(40) PRIMARY KEY,
            index_ VARCHAR(350)
            )
            """)
        return True
    except Exception as e:
        print(f"error in creating the indexes_table {e}")
        return False
    finally:
        await connection.close()

async def create_cgpa_tracker_table():
    """
    Create the ``cgpa_tracker`` table in Postgres if missing.

    Stores per-chat tracker state for CGPA notifications.
    """
    connection = await connect_pg_database()
    try:
        await connection.execute(
            """
            CREATE TABLE IF NOT EXISTS cgpa_tracker(
                chat_id BIGINT PRIMARY KEY,
                status BOOLEAN DEFAULT FALSE,
                current_cgpa VARCHAR(10)
            )
            """)
        return True
    except Exception as e:
        print(f"error in creating the cgpa_tracker {e}")
        return False
    finally:
        await connection.close()

async def create_cie_tracker_table():
    """
    Create the ``cie_tracker`` table in Postgres if missing.

    Stores per-chat tracker state for CIE notifications.
    """
    connection = await connect_pg_database()
    try:
        await connection.execute(
            """
            CREATE TABLE IF NOT EXISTS cie_tracker(
                chat_id BIGINT PRIMARY KEY,
                status BOOLEAN DEFAULT FALSE,
                current_cie VARCHAR(10)
            )
            """)
        return True
    except Exception as e:
        print(f"error in creating the cie_tracker {e}")
        return False
    finally:
        await connection.close()


async def check_chat_id_in_pgb(chat_id):
    """
    Check if a ``chat_id`` exists in ``user_credentials``.

    :param chat_id: Telegram chat id.
    :return: True if a row exists; otherwise False.
    """
    connection = await connect_pg_database()
    try:
        
        result = await connection.fetchval(
            "SELECT EXISTS (SELECT 1 FROM user_credentials WHERE chat_id = $1)",
            chat_id
        )
        return result
    except Exception as e:
        return False
    finally:
        await connection.close()


async def get_username(chat_id):
    """Retrieve the stored ``username`` for a given ``chat_id``.

    :param chat_id: Telegram chat id.
    :return: Username string or None if not found.
    """
    connection = await connect_pg_database()
    try:
        
        result = await connection.fetchval(
            "SELECT username FROM user_credentials WHERE chat_id = $1",
            chat_id
        )
        return result
    except Exception as e:
        print(f"Error retrieving username from database: {e}")
        return None
    finally:
        if connection:
            await connection.close()

async def store_banned_username(username):
    """
    This Function is used to store the banned username in the database
    :param username : Username of the banned user.
    Note : Store the banned username by converting it to lowercase or uppercase
    """
    connection = await connect_pg_database()
    try:
        await connection.execute(
            "INSERT INTO banned_users (username) VALUES (LOWER($1))", username.lower()
        )
        return True
    except Exception as e:
        print("error occured while storing the banned username into pgdatabase")
        return False
    finally:
        await connection.close()

async def set_pat_attendance_indexes(pat_attendance_indexes):
    """Upsert the index values for parsing the PAT attendance table.

    :param pat_attendance_indexes: Dict containing index positions, e.g.::
        {
          'course_name': <int>,
          'attendance_percentage': <int>,
          'conducted_classes': <int>,
          'attended_classes': <int>,
          'status': <int>
        }

    Stored under the ``name`` key ``PAT_INDEX_VALUES`` in ``index_values``.
    """

    connection = await connect_pg_database()
    name = "PAT_INDEX_VALUES"
    try:
        data = await connection.fetchrow("SELECT * FROM index_values WHERE name = $1", name)
        if data:
            await connection.execute("UPDATE index_values SET index_ = $1 WHERE name = $2", json.dumps(pat_attendance_indexes), name)
        else:
            await connection.execute("INSERT INTO index_values (name, index_) VALUES ($1, $2)", name, json.dumps(pat_attendance_indexes))
    except Exception as e:
        print(f"Error updating pat attendance index values : {e}")

async def store_cgpa_tracker_details(chat_id:int,status:bool,current_cgpa:str):
    """
    This function is used to store the cgpa_tracker details
    :param chat_id: Chat id of the user
    :param status: Boolean value which is used to stop the tracker
    :param current_cgpa: Current cgpa of the user
    table name: cgpa_tracker
    """
    connection = await connect_pg_database()
    chat_id = int(chat_id)
    current_cgpa = str(current_cgpa)
    try:
        data = await connection.fetchrow("SELECT * FROM cgpa_tracker WHERE chat_id = $1", chat_id)
        if data:
            await connection.execute("UPDATE cgpa_tracker SET status = $1,current_cgpa = $2 WHERE chat_id = $3", status,current_cgpa,chat_id)
        else:
            await connection.execute("INSERT INTO cgpa_tracker (chat_id,status,current_cgpa) VALUES ($1, $2, $3)",chat_id,status,current_cgpa)
        return True
    except Exception as e:
        print(f"Error storing cgpa tracker values : {e}")

async def store_cie_tracker_details(chat_id: int, status: bool, current_cie: str):
    """
    This function is used to store the cie_tracker details
    :param chat_id: Chat id of the user
    :param status: Boolean value which is used to stop the tracker
    :param current_cie: Current cie of the user
    table name: cie_tracker
    """
    connection = await connect_pg_database()
    chat_id = int(chat_id)
    current_cie = str(current_cie)
    try:
        data = await connection.fetchrow("SELECT * FROM cie_tracker WHERE chat_id = $1", chat_id)
        if data:
            await connection.execute("UPDATE cie_tracker SET status = $1, current_cie = $2 WHERE chat_id = $3", status, current_cie, chat_id)
        else:
            await connection.execute("INSERT INTO cie_tracker (chat_id, status, current_cie) VALUES ($1, $2, $3)", chat_id, status, current_cie)
        return True
    except Exception as e:
        print(f"Error storing cie tracker values: {e}")


async def remove_cgpa_tracker_details(chat_id):
    """
    This function is used to remove the row in cgpa_tracker table based on the chat_id
    :param chat_id: Chat id of the user

    """

    connection = await connect_pg_database()

    try:
        await connection.execute(
            "DELETE FROM cgpa_tracker WHERE chat_id = $1",(chat_id)
        )
        return True

    except Exception as e:
        print(f"error while removing the cgpa tracker details {e}. ")
        return False
    finally:
        await connection.close()


async def remove_cie_tracker_details(chat_id: int):
    """
    This function is used to remove the row in cie_tracker table based on the chat_id.
    :param chat_id: Chat id of the user
    """
    connection = await connect_pg_database()

    try:
        await connection.execute(
            "DELETE FROM cie_tracker WHERE chat_id = $1", chat_id
        )
        return True

    except Exception as e:
        print(f"Error while removing the cie tracker details: {e}.")
        return False
    finally:
        await connection.close()


async def set_attendance_indexes(all_attendance_indexes):
    """Upsert the index values for parsing the main attendance table.

    :param all_attendance_indexes: Dict containing index positions, e.g.::
        {
          'course_name': <int>,
          'attendance_percentage': <int>,
          'conducted_classes': <int>,
          'attended_classes': <int>,
          'status': <int>
        }

    Stored under the ``name`` key ``ATTENDANCE_INDEX_VALUES`` in ``index_values``.
    """

    connection = await connect_pg_database()
    name = "ATTENDANCE_INDEX_VALUES"
    try:
        data = await connection.fetchrow("SELECT * FROM index_values WHERE name = $1", name)
        if data:
            await connection.execute("UPDATE index_values SET index_ = $1 WHERE name = $2", json.dumps(all_attendance_indexes), name)
        else:
            await connection.execute("INSERT INTO index_values (name, index_) VALUES ($1, $2)", name, json.dumps(all_attendance_indexes))
    except Exception as e:
        print(f"Error updating the attendance index values : {e}")

async def set_biometric_indexes(all_biometric_index):
    """Upsert the index values for parsing biometric entries.

    :param all_biometric_index: Dict containing index positions, e.g.::
        {
          'status': <int>,
          'intime': <int>,
          'outtime': <int>
        }

    Stored under the ``name`` key ``BIOMETRIC_INDEX_VALUES`` in ``index_values``.
    """

    connection = await connect_pg_database()
    name = "BIOMETRIC_INDEX_VALUES"
    try:
        data = await connection.fetchrow("SELECT * FROM index_values WHERE name = $1", name)
        if data:
            await connection.execute("UPDATE index_values SET index_ = $1 WHERE name = $2", json.dumps(all_biometric_index), name)
        else:
            await connection.execute("INSERT INTO index_values (name, index_) VALUES ($1, $2)", name, json.dumps(all_biometric_index))
    except Exception as e:
        print(f"Error updating biometric index values : {e}")


async def get_all_banned_usernames():
    """
    This Function is used to get all the banned usernames
    :return: Returns a tuple containing all the usernames
    """
    connection = await connect_pg_database()
    try:
        banned_usernames = await connection.fetch(
            " SELECT * FROM banned_users "
        )
        if banned_usernames:
            return banned_usernames
        else:
            return None
    except Exception as e:
        print(f"error while retriving the data {e}")
        return False
    finally:
        await connection.close()

async def get_all_user_settings():
    """Return per-user settings columns from ``user_credentials`` for all users.

    Selected columns: ``chat_id``, ``attendance_threshold``,
    ``biometric_threshold``, ``traditional_ui``, ``extract_title``.

    :return: List of records or None if table is empty.
    """

    connection = await connect_pg_database()

    try:
        user_setting_values = await connection.fetch(
            """
                SELECT chat_id,attendance_threshold, biometric_threshold,
                traditional_ui, extract_title FROM user_credentials
            """
        )
        if user_setting_values:
            return user_setting_values
        else:
            return None
    except Exception as e:
        print(f"Error while returning the user setting values {e}. ")
        return False
    finally:
        await connection.close()

async def get_all_index_values():
    """Return all rows from the ``index_values`` table.

    Useful for broadcasting current index configurations to workers.
    :return: List of records or None.
    """
    connection = await connect_pg_database()

    try:
        index_values = await connection.fetch(
            """
                SELECT * FROM index_values
            """
        )
        if index_values:
            return index_values
        else:
            return None
    except Exception as e:
        print(f"Error while returning the index values {e}. ")
        return False
    finally:
        await connection.close()


async def get_all_cgpa_trackers():
    """Return all stored rows from ``cgpa_tracker``.

    :return: List of records or None.
    """
    connection = await connect_pg_database()
    try:
        query = "SELECT * FROM cgpa_tracker"
        result = await connection.fetch(query)
        if result:
            return result
        else:
            return None
    except Exception as e:
        print(f"Error retrieving cgpa tracker data from database: {e}")
        return False
    finally:
        await connection.close()

async def get_all_cie_tracker_data():
    """Return all stored rows from ``cie_tracker``.

    :return: List of records or None.
    """
    connection = await connect_pg_database()
    try:
        query = "SELECT * FROM cie_tracker"
        result = await connection.fetch(query)
        if result:
            return result
        else:
            return None
    except Exception as e:
        print(f"Error retrieving cie tracker data from the database : {e}")
    finally:
        await connection.close()

async def store_as_admin(name,chat_id):
    """
    Perform storing the user as admin.
    :param chat_id: chat id based on the message
    :param name: Name of the user
    """
    connection = await connect_pg_database()
    try:
        async with connection.transaction():
            await connection.execute("""INSERT INTO bot_managers 
            (chat_id,admin,name,control_access) VALUES ($1,$2,$3,$4)""",chat_id,True,name,'Full')
        return True
    except Exception as e:
        print(f"error in store_as_admin function {e}")
        return False
    
    finally:
        await connection.close()

async def store_as_maintainer(name,chat_id):

    """
    Perform storing the user as maintainer
    :param chat_id: Chat id of the maintainer.
    :param name: Name of the user"""

    connection = await connect_pg_database()
    try:
        async with connection.transaction():
            await connection.execute("INSERT INTO bot_managers (chat_id,maintainer,name,control_access) VALUES ($1,$2,$3,$4)",int(chat_id),True,name,'limited')
        return True

    except Exception as e:
        print(f"error in maintainer table{e}")
        return False

    finally:
        await connection.close()

async def update_access_data_pgdatabase(maintainer_chat_id,access_data,announcement,configure,show_reports,reply_reports,clear_reports,ban_username,unban_username,manage_maintainers,logs):
    """Update access flags for a maintainer/admin in ``bot_managers``.

    :param maintainer_chat_id: Chat id of the manager whose access is updated.
    :param access_data: Toggle access to users list/features.
    :param announcement: Allow broadcasting announcements.
    :param configure: Allow configuration changes.
    :param show_reports: Allow viewing reports.
    :param reply_reports: Allow replying to reports.
    :param clear_reports: Allow clearing reports.
    :param ban_username: Allow banning users.
    :param unban_username: Allow unbanning users.
    :param manage_maintainers: Allow managing maintainers.
    :param logs: Allow viewing logs.
    """
    connection = await connect_pg_database()
    try:
        await connection.execute('''
            UPDATE bot_managers
            SET access_users = $1,
                announcement = $2,
                configure = $3,
                show_reports = $4,
                reply_reports = $5,
                clear_reports = $6,
                ban_username = $7,
                unban_username = $8,
                manage_maintainers = $9,
                logs = $10
            WHERE chat_id = $11
        ''', access_data, announcement, configure, show_reports, reply_reports, clear_reports, ban_username, unban_username, manage_maintainers, logs, int(maintainer_chat_id))
        
    finally:
        await connection.close()

async def store_reports(unique_id: str, user_id: str = None, message: str = None, chat_id: str = None, 
                        replied_message: str = None, replied_maintainer: str = None, reply_status: str = None,
                        submitted_date: str = None, replied_date: str = None) -> bool:
    """
    This function is used to store the reports sent by the user with Indian timezone timestamps.

    :param unique_id: Unique id which is generated for the specific report
    :param user_id: User ID of the user
    :param message: Report sent by the user
    :param chat_id: Chat ID of the user
    :param replied_message: Replied message
    :param replied_maintainer: Replied maintainer
    :param reply_status: Reply status
    :param submitted_date: Submission timestamp in Indian timezone (Asia/Kolkata)
    :param replied_date: Reply timestamp in Indian timezone (Asia/Kolkata)
    """
    from pytz import timezone
    from datetime import datetime
    now_ist = datetime.now(timezone("Asia/Kolkata")).strftime("%Y-%m-%d %H:%M:%S")

    connection = await connect_pg_database()
    try:
        existing_report = await connection.fetchrow("SELECT * FROM pending_reports WHERE unique_id = $1", unique_id)
        if existing_report:
            # Update existing report fields if they are provided
            if user_id is not None:
                await connection.execute("UPDATE pending_reports SET user_id = $1 WHERE unique_id = $2", user_id, unique_id)
            if message is not None:
                await connection.execute("UPDATE pending_reports SET message = $1 WHERE unique_id = $2", message, unique_id)
            if chat_id is not None:
                await connection.execute("UPDATE pending_reports SET chat_id = $1 WHERE unique_id = $2", chat_id, unique_id)
            if replied_message is not None:
                await connection.execute("UPDATE pending_reports SET replied_message = $1 WHERE unique_id = $2", replied_message, unique_id)
            if replied_maintainer is not None:
                await connection.execute("UPDATE pending_reports SET replied_maintainer = $1 WHERE unique_id = $2", replied_maintainer, unique_id)
            if reply_status is not None:
                await connection.execute("UPDATE pending_reports SET reply_status = $1 WHERE unique_id = $2", reply_status, unique_id)
            if submitted_date is not None:
                await connection.execute("UPDATE pending_reports SET submitted_date = $1 WHERE unique_id = $2", submitted_date, unique_id)
            if reply_status in (1, True, "1", "true", "True"):
                effective_reply_date = replied_date or now_ist
                await connection.execute("UPDATE pending_reports SET replied_date = $1 WHERE unique_id = $2", effective_reply_date, unique_id)
            elif replied_date is not None:
                await connection.execute("UPDATE pending_reports SET replied_date = $1 WHERE unique_id = $2", replied_date, unique_id)
        else:
            effective_submitted_date = submitted_date or now_ist
            # Insert new report if it doesn't exist
            await connection.execute(
                """INSERT INTO pending_reports (
                    unique_id, user_id, message, chat_id, 
                    replied_message, replied_maintainer, reply_status,
                    submitted_date, replied_date
                ) VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9)""",
                unique_id, user_id, message, chat_id, replied_message, replied_maintainer, reply_status,
                effective_submitted_date, replied_date
            )
        return True

    except Exception as e:
        print(f"Error in maintainer table: {e}")
        return False

    finally:
        await connection.close()
async def clear_banned_users_database():
    """Delete all rows from the ``banned_users`` table."""
    connection = await connect_pg_database()
    try:
        # Execute the SQL command to delete banned users data
        await connection.execute("DELETE FROM banned_users")
        print("Index values removed successfully! from the database")
        return True
        # handles the exceptional errors .
    except Exception as e:
        print(f"Error while clearing banned user values from the database: {e}")
        return False
    
    finally:
        # Close the database connection
        await connection.close()

async def total_users_pg_database(bot,chat_id):
    """Return the total number of rows in ``user_credentials``.

    On error, sends a message via ``bot`` to the provided ``chat_id``.
    """
    connection = await connect_pg_database()
    try:
        query = "SELECT COUNT(*) FROM user_credentials"
        result = await connection.fetchval(query)
        return result
    except Exception as e:
        await bot.send_message(chat_id, f"Error retrieving data: {e}")
        return None
    finally:
        await connection.close()
async def get_all_chat_ids():
    """Return a list of all ``chat_id`` values from ``user_credentials``."""
    conn = await connect_pg_database()
    try:
        query = "SELECT chat_id FROM user_credentials"
        result = await conn.fetch(query)
        # Returns the data in list.
        return [record['chat_id'] for record in result]
    except Exception as e:
        print(f"Error fetching chat IDs: {e}")
        return []
    finally:
        await conn.close()

async def get_all_credentials():
    """Return every row from ``user_credentials``.

    :return: List of records or None if empty.
    """
    connection = await connect_pg_database()
    try:
        if connection:
            query = "SELECT * FROM user_credentials"
            result = await connection.fetch(query)
            if result:
                return result
            else:
                return None
        else:
            print("Database connection not established.")
            return None
    except asyncpg.PostgresError as e:
        print(f"Error retrieving data from database: {e}")
        return None
    finally:
        if connection:
            await connection.close()
async def get_pat_student(chat_id):
    """Check whether ``pat_student`` is True/False for the given ``chat_id``."""
    connection = await connect_pg_database()
    try:
        
        result = await connection.fetchrow(
            "SELECT pat_student FROM user_credentials WHERE chat_id = $1",
            chat_id
        )
        if result:
            return result['pat_student']
        else:
            return False
    except Exception as e:
        print(f"Error retrieving credentials from database: {e}")
        return False
    finally:
        if connection:
            await connection.close()
async def set_pat_student_true(chat_id):
    """Set the ``pat_student`` column to True for the given ``chat_id``."""
    connection = await connect_pg_database()
    try:
        # Execute UPDATE query to set pat_student to True for the specified user_id
        await connection.execute('''
            UPDATE user_credentials
            SET pat_student = TRUE
            WHERE chat_id = $1
        ''', chat_id)
        return True
    except asyncpg.PostgresError as e:
        print(f"Error setting pat_student to True: {e}")
        return False
    finally:
        await connection.close()

async def update_all_the_threshold_values(attendance_threshold, biometric_threshold, traditional_ui, extract_title, chat_id):
    """Update thresholds and UI flags for a single user.

    :param attendance_threshold: New attendance threshold (int).
    :param biometric_threshold: New biometric threshold (int).
    :param traditional_ui: Toggle for traditional UI (bool).
    :param extract_title: Toggle for extracting lab title (bool).
    :param chat_id: Target user's chat id.
    """

    connection = await connect_pg_database()

    try:
        await connection.execute("""
            UPDATE user_credentials 
                SET attendance_threshold = $1,
                biometric_threshold = $2,
                traditional_ui = $3,
                extract_title = $4 
            WHERE chat_id = $5 
        """,attendance_threshold, biometric_threshold, traditional_ui, extract_title, chat_id)
        return True 
    except Exception as e:
        print(f"error while upadating the default threshold values {e}")
        return False
    finally:
        await connection.close() 

async def update_user_credentials_table_database():
    """
    This function is used to alter the table present in the credentials table in postgres database
    """
    connection = await connect_pg_database()
    try:
        
            await connection.execute('''

                ALTER TABLE user_credentials
                ADD COLUMN IF NOT EXISTS attendance_threshold INTEGER DEFAULT 75,
                ADD COLUMN IF NOT EXISTS biometric_threshold INTEGER DEFAULT 75,
                ADD COLUMN IF NOT EXISTS traditional_ui BOOLEAN DEFAULT FALSE,
                ADD COLUMN IF NOT EXISTS extract_title BOOLEAN DEFAULT TRUE
                ''')
            return True
    except Exception as e:
        print(" error as occured during the creation of table. ")
        return False
    
    finally:
        await connection.close()

async def store_lab_info(chat_id,subjects,weeks):
    """Store or update lab subject/week lists for a user.

    Values are JSON-serialized and saved into ``user_credentials`` under
    ``lab_subjects_data`` and ``lab_weeks_data``.

    :param chat_id: Chat ID of the user.
    :param subjects: List of subject entries.
    :param weeks: List of week entries.
    """
    
    subjects = json.dumps(subjects) # Serializing the data so that it can be stored.
    weeks = json.dumps(weeks)
    connection = await connect_pg_database()
    
    try:
        existing_data = await connection.execute('SELECT * FROM user_credentials WHERE chat_id = $1', chat_id)
        existing_data = connection.fetchone()
        if existing_data:

            if weeks is not None:
                connection.execute('UPDATE user_credentials SET lab_weeks_data = $1 WHERE chat_id = $2', weeks, chat_id)
            if subjects is not None:
                connection.execute('UPDATE user_credentials SET lab_subjects_data = $1 WHERE chat_id = $2', subjects, chat_id)
        else:
            connection.execute('INSERT INTO user_credentials (chat_id, lab_subjects_data, lab_weeks_data) VALUES ($1, $2, $3)',
                        chat_id,subjects,weeks)
            
    except Exception as e:
        print(f"error while executing the store_lab_info function : {e}")
        return False
    finally:
        await connection.close()


async def save_credentials_to_databse(chat_id, username, password):
    """Insert a new credentials row into ``user_credentials``."""
    connection = await connect_pg_database() 
    try:
        encrypted_pw = encrypt_password(password)
        await connection.execute(
            "INSERT INTO user_credentials (chat_id, username, password) VALUES ($1, $2, $3)",
            chat_id, username, encrypted_pw
        )
        return True
    except Exception as e:
        print(f"Error saving to database: {e}")
        return False
    finally:
        if connection:
            await connection.close()


async def retrieve_credentials_from_database(chat_id):
    """Retrieve ``(username, password)`` for the given ``chat_id``.

    Returns a tuple of strings, or ``(None, None)`` if not found.
    """
    connection = await connect_pg_database()
    try:
        
        result = await connection.fetchrow(
            "SELECT username, password FROM user_credentials WHERE chat_id = $1",
            chat_id
        )
        if result:
            return result['username'], decrypt_password(result['password'])
        else:
            return None, None
    except Exception as e:
        print(f"Error retrieving credentials from database: {e}")
        return None, None
    finally:
        if connection:
            await connection.close()
async def delete_labs_data_for_user(chat_id: int) -> bool:
    """
    Deletes the lab data stored for a user

    :param chat_id: Chat id of the user
    :return: Bool

    Labs Data :
    - subjects
    - weeks
    """
    connection = await connect_pg_database()

    try:
        await connection.execute(
            """
                UPDATE user_credentials SET lab_subjects_data = NULL, lab_weeks_data = NULL WHERE chat_id = $1
            """, chat_id)
        return True

    except Exception as e:
        print(f"error while deleting lab_subjects_data,lab_weeks_data from user credentials table of the pg_database {e}")
        return False

    finally:
        await connection.close()


async def delete_labs_data_for_all():
    """
    This is used to delete all the labs data for every user in the database
    """
    connection = await connect_pg_database()

    try:
        await connection.execute(
            """
                UPDATE user_credentials SET lab_subjects_data = NULL, lab_weeks_data = NULL
            """)
        return True

    except Exception as e:
        print(f"failed to delete lab_subjects_data and lab_weeks_data from user credentials table by the admin {e}. ")
        return False

    finally:
        await connection.close()

async def get_tables_and_columns():
    """
    This function prints all tables and their columns from the PostgreSQL database in a visual format.
    """

    connection = await connect_pg_database()  # Assuming this function connects to the PostgreSQL database

    try:
        # Fetch all tables and their columns
        tables_query = """
            SELECT table_name, column_name
            FROM information_schema.columns
            WHERE table_schema = 'public'
            ORDER BY table_name, ordinal_position
        """

        async with connection.transaction():
            tables_columns = {}
            async for row in connection.cursor(tables_query):
                table_name = row['table_name']
                column_name = row['column_name']
                
                if table_name in tables_columns:
                    tables_columns[table_name].append(column_name)
                else:
                    tables_columns[table_name] = [column_name]

            # Print tables and their columns in a visual format
            for table, columns in tables_columns.items():
                print(f"+{'=' * (len(table) + 2)}+")
                print(f"| {table} |")
                print(f"+{'=' * (len(table) + 2)}+")
                for column in columns:
                    print(f"| {column} |")
                    print(f"+{'-' * (len(column) + 2)}+")
                print()

    except Exception as e:
        print(f"Error while fetching tables and columns: {e}")

    finally:
        await connection.close()

async def sqlite_bool_to_pg_bool(sqlbool):
    """
    This function is used to convert the boolean values from 1 to True, and 0 to False
    :return: returns boolean values in the form of True and False
    """
    return True if sqlbool else False

async def remove_saved_credentials(bot,chat_id):
    """Delete a user's credentials row and notify them via the bot."""
    connection = await connect_pg_database()
    try:
        
        await connection.execute("DELETE FROM user_credentials WHERE chat_id = $1", chat_id)
        
        await bot.send_message(chat_id,"Data deleted successfully!")
    
    except Exception as e:
        await bot.send_message(chat_id,f"Error deleting data: {e}")
    
    finally:
        await connection.close()

async def remove_saved_credentials_silent(chat_id):
    """
    This Function is mainly used to remove saved credentials of the banned usernames
    :param chat_id: Chat id of the banned username
    """
    connection = await connect_pg_database()
    try:
        await connection.execute("DELETE FROM user_credentials WHERE chat_id = $1", chat_id)
        return True
    except Exception as e:
        print(f"Error deleting data: {e}")
        return False
    finally:
        await connection.close()

async def remove_banned_username(username):
    """
    This Function is used to remove the banned username,
    Basically this means unban of the user
    :param username : Username of the user
    Note : While deleting send the username in the same letter case when it is stored in the database
    """
    connection = await connect_pg_database()
    try:
        await connection.execute('DELETE FROM banned_users WHERE username = $1',username)
        return True
    except Exception as e:
        print("error in removing banned user")
        return False
    
    finally:
        await connection.close()

async def remove_maintainer(chat_id):
    """
    Remove a maintainer based on the chat_id
    :param chat_id: Chat id of the maintainer
    """
    connection = await connect_pg_database()
    try:
        await connection.execute("DELETE FROM bot_managers WHERE chat_id= $1 AND maintainer = $2",int(chat_id),True)
        return True
    except Exception as e:
        print(f"error raised while relieving the maintainer from his duty {e}")
        return False
    finally:
        await connection.close()

async def remove_admin(chat_id):
    """
    Remove a admin based on the chat_id
    :param chat_id : Chat id of the admin
    """
    connection = await connect_pg_database()
    try:
        # async with connection.transaction():
        await connection.execute(
            " DELETE FROM bot_managers WHERE chat_id =$1 AND admin=$2",int(chat_id),True)
        return True
    except Exception as e:
        print(f"error in removing admin from his duty {e} ")
        return False
    finally:
        await connection.close()

async def get_bot_managers_data():
    """
    This function is used to get all the data present in the bot managers table.
    :param chat_id : Chat id of the user 
    :return: Returns a tuple containg boolean access data values.
    :tuple boolean values: access_users,announcement,configure,show_reports,reply_reports,clear_reports,
    ban_username,unban username,manage_maintainers,logs
    """
    connection = await connect_pg_database()
    try:
        
        access_data = await connection.fetch(
                """
                SELECT * FROM bot_managers
                """)

        if access_data:
            return access_data
        else:
            return None           
    except Exception as e:
        print(f"Error getting bot managers data : {e}")
    finally:
        await connection.close()

async def get_all_reports():
    """Return all rows from ``pending_reports`` regardless of reply status."""
    connection = await connect_pg_database()
    try:
    
        all_messages = await connection.fetch("SELECT * FROM pending_reports")
        if all_messages:
            return all_messages
        else:
            return None
    
    except Exception as e:
        print(f"error while running the get_all_reports function {e} ")
        return False
    
    finally:
        await connection.close()

async def delete_report(unique_id):
    """
    This function is used to delete a specific report based on unique id.
    :param unique_id: Unique id is generated specifically for a report instead of chat_id
    """
    connection =  await connect_pg_database()
    try:
        await connection.execute(
                "DELETE FROM pending_reports WHERE unique_id = $1",
                (unique_id))
        return True
    
    except Exception as e:
        print(f"failed to complete the delete_report process {e}")
        return False
    finally:
        await connection.close()


async def clear_pending_reports():
    """Delete all rows from ``pending_reports`` (both pending and replied)."""
    connection =  await connect_pg_database()

    try:
        await connection.execute(
                "DELETE FROM pending_reports"
                )
        return True
    
    except Exception as e:
        print(f"failed to complete the delete_report process {e}")
        return False
    finally:
        await connection.close()


async def clear_credentials_and_settings_database():
    """This Function Clears the Postgres database."""
    # Connecting to the PSQL database
    connection = await connect_pg_database()
    try:
        async with connection.transaction():
            # Execute the SQL command to delete data
            await connection.execute("DELETE FROM user_credentials")

        print("Data erased successfully!")
        return True
    except Exception as e:
        print(f"Error clearing database: {e}")
        return False
    finally:
        # Close the database connection
        await connection.close()

async def clear_bot_manager_table():
    """Delete all rows from ``bot_managers``."""
    connection = await connect_pg_database()
    try:
        # Execute the SQL command to delete banned users data
        await connection.execute("DELETE FROM bot_managers")
        print("bot_manager values have been removed successfully! from the database")
        return True
        # handles the exceptional errors .
    except Exception as e:
        print(f"Error while clearing banned user values from the database: {e}")
        return False
    
    finally:
        # Close the database connection
        await connection.close()
async def clear_index_values_database():
    """Delete all rows from ``index_values`` (removes all index configs)."""
    connection = await connect_pg_database()
    try:
        # Execute the SQL command to delete index values data from database
        await connection.execute("DELETE FROM index_values")
        print("Index values removed successfully! from the database")
        return True
    
    except Exception as e:
        print(f"Error while clearing index values from the database: {e}")
        return False
    
    finally:
        # Close the database connection
        await connection.close()


async def create_scheduled_announcements_table():
    """Create ``scheduled_announcements`` table in PostgreSQL if missing."""
    connection = await connect_pg_database()
    try:
        await connection.execute("""
            CREATE TABLE IF NOT EXISTS scheduled_announcements (
                schedule_id TEXT PRIMARY KEY,
                announcement_text TEXT NOT NULL,
                target TEXT NOT NULL,
                recipient_chat_id BIGINT,
                username_pattern TEXT,
                scheduled_at TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending',
                created_by BIGINT,
                created_at TEXT,
                updated_at TEXT,
                sent_at TEXT,
                result_summary TEXT
            )
        """)
        return True
    except Exception as e:
        logger.error("Error creating scheduled_announcements table: %s", e)
        return False
    finally:
        await connection.close()


async def create_update_announcements_table():
    """Create ``update_announcements`` table in PostgreSQL if missing."""
    connection = await connect_pg_database()
    try:
        await connection.execute("""
            CREATE TABLE IF NOT EXISTS update_announcements (
                update_id TEXT PRIMARY KEY,
                announcement_text TEXT NOT NULL,
                is_active BOOLEAN NOT NULL DEFAULT TRUE,
                created_by BIGINT,
                created_at TEXT
            )
        """)
        return True
    except Exception as e:
        logger.error("Error creating update_announcements table: %s", e)
        return False
    finally:
        await connection.close()


async def create_update_announcement_seen_table():
    """Create ``update_announcement_seen`` table in PostgreSQL if missing."""
    connection = await connect_pg_database()
    try:
        await connection.execute("""
            CREATE TABLE IF NOT EXISTS update_announcement_seen (
                update_id TEXT NOT NULL,
                chat_id BIGINT NOT NULL,
                seen_at TEXT,
                PRIMARY KEY (update_id, chat_id)
            )
        """)
        return True
    except Exception as e:
        logger.error("Error creating update_announcement_seen table: %s", e)
        return False
    finally:
        await connection.close()


async def store_scheduled_announcement(
    schedule_id: str,
    announcement_text: str,
    target: str,
    scheduled_at: str,
    recipient_chat_id: Optional[int] = None,
    username_pattern: Optional[str] = None,
    status: str = "pending",
    created_by: Optional[int] = None,
    created_at: Optional[str] = None,
    updated_at: Optional[str] = None,
    sent_at: Optional[str] = None,
    result_summary: Optional[str] = None,
):
    """Upsert a scheduled announcement record in PostgreSQL."""
    connection = await connect_pg_database()
    try:
        await connection.execute("""
            INSERT INTO scheduled_announcements (
                schedule_id, announcement_text, target, recipient_chat_id,
                username_pattern, scheduled_at, status, created_by,
                created_at, updated_at, sent_at, result_summary
            ) VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12)
            ON CONFLICT (schedule_id) DO UPDATE SET
                announcement_text = EXCLUDED.announcement_text,
                target = EXCLUDED.target,
                recipient_chat_id = EXCLUDED.recipient_chat_id,
                username_pattern = EXCLUDED.username_pattern,
                scheduled_at = EXCLUDED.scheduled_at,
                status = EXCLUDED.status,
                updated_at = EXCLUDED.updated_at,
                sent_at = EXCLUDED.sent_at,
                result_summary = EXCLUDED.result_summary
        """,
            schedule_id,
            announcement_text,
            target,
            int(recipient_chat_id) if recipient_chat_id is not None else None,
            username_pattern,
            scheduled_at,
            status,
            int(created_by) if created_by is not None else None,
            created_at,
            updated_at,
            sent_at,
            result_summary,
        )
        return True
    except Exception as e:
        logger.warning("Error storing scheduled_announcement in Postgres: %s", e)
        return False
    finally:
        await connection.close()


async def get_all_scheduled_announcements():
    """Fetch all scheduled announcements from PostgreSQL for startup sync."""
    connection = await connect_pg_database()
    try:
        rows = await connection.fetch("""
            SELECT schedule_id, announcement_text, target, recipient_chat_id,
                   username_pattern, scheduled_at, status, created_by,
                   created_at, updated_at, sent_at, result_summary
            FROM scheduled_announcements
        """)
        return rows
    except Exception as e:
        logger.warning("Error fetching scheduled_announcements from Postgres: %s", e)
        return False
    finally:
        await connection.close()


async def set_update_announcement(
    update_id: str,
    announcement_text: str,
    created_by: Optional[int] = None,
    created_at: Optional[str] = None,
    active: bool = True,
):
    """Store a post-update announcement in PostgreSQL."""
    connection = await connect_pg_database()
    try:
        async with connection.transaction():
            if active:
                await connection.execute("UPDATE update_announcements SET is_active = FALSE WHERE is_active = TRUE")
            await connection.execute("""
                INSERT INTO update_announcements (
                    update_id, announcement_text, is_active, created_by, created_at
                ) VALUES ($1, $2, $3, $4, $5)
                ON CONFLICT (update_id) DO UPDATE SET
                    announcement_text = EXCLUDED.announcement_text,
                    is_active = EXCLUDED.is_active
            """,
                update_id,
                announcement_text,
                bool(active),
                int(created_by) if created_by is not None else None,
                created_at,
            )
        return True
    except Exception as e:
        logger.warning("Error storing update_announcement in Postgres: %s", e)
        return False
    finally:
        await connection.close()


async def deactivate_update_announcements():
    """Deactivate all post-update announcements in PostgreSQL."""
    connection = await connect_pg_database()
    try:
        await connection.execute("UPDATE update_announcements SET is_active = FALSE WHERE is_active = TRUE")
        return True
    except Exception as e:
        logger.warning("Error deactivating update_announcements in Postgres: %s", e)
        return False
    finally:
        await connection.close()


async def get_all_update_announcements():
    """Fetch all post-update announcements from PostgreSQL for startup sync."""
    connection = await connect_pg_database()
    try:
        return await connection.fetch("""
            SELECT update_id, announcement_text, is_active, created_by, created_at
            FROM update_announcements
        """)
    except Exception as e:
        logger.warning("Error fetching update_announcements from Postgres: %s", e)
        return False
    finally:
        await connection.close()


async def mark_update_announcement_seen(update_id: str, chat_id: int, seen_at: Optional[str] = None):
    """Record in PostgreSQL that ``chat_id`` saw ``update_id``."""
    connection = await connect_pg_database()
    try:
        await connection.execute("""
            INSERT INTO update_announcement_seen (update_id, chat_id, seen_at)
            VALUES ($1, $2, $3)
            ON CONFLICT (update_id, chat_id) DO NOTHING
        """, update_id, int(chat_id), seen_at)
        return True
    except Exception as e:
        logger.warning("Error marking update_announcement_seen in Postgres: %s", e)
        return False
    finally:
        await connection.close()


async def get_update_announcement_seen_rows():
    """Fetch all seen rows from PostgreSQL for startup sync."""
    connection = await connect_pg_database()
    try:
        return await connection.fetch("SELECT update_id, chat_id, seen_at FROM update_announcement_seen")
    except Exception as e:
        logger.warning("Error fetching update_announcement_seen from Postgres: %s", e)
        return False
    finally:
        await connection.close()


async def create_issue_tracker_tables():
    """Create ``issue_tracker`` and ``bot_metadata`` tables in PostgreSQL if missing."""
    connection = await connect_pg_database()
    try:
        await connection.execute("""
            CREATE TABLE IF NOT EXISTS issue_tracker (
                issue_id TEXT PRIMARY KEY,
                title TEXT NOT NULL,
                error_signature TEXT,
                severity TEXT NOT NULL DEFAULT 'medium',
                status TEXT NOT NULL DEFAULT 'open',
                proposed_fix TEXT,
                admin_suggestion TEXT,
                commit_hash TEXT,
                included_in_digest BOOLEAN NOT NULL DEFAULT FALSE,
                created_at TEXT,
                fixed_at TEXT,
                updated_at TEXT
            )
        """)
        await connection.execute("""
            CREATE TABLE IF NOT EXISTS bot_metadata (
                meta_key TEXT PRIMARY KEY,
                meta_value TEXT,
                updated_at TEXT
            )
        """)
        return True
    except Exception as e:
        logger.error("Error creating issue_tracker/bot_metadata tables: %s", e)
        return False
    finally:
        await connection.close()


async def upsert_tracked_issue(
    issue_id: str,
    title: str,
    error_signature: Optional[str] = None,
    severity: str = "medium",
    status: str = "open",
    proposed_fix: Optional[str] = None,
    admin_suggestion: Optional[str] = None,
    commit_hash: Optional[str] = None,
    now_ist: Optional[str] = None,
):
    """Insert or update an issue in PostgreSQL ``issue_tracker``."""
    connection = await connect_pg_database()
    ts = now_ist or _now_ist_str() if "_now_ist_str" in globals() else now_ist
    fixed_at = ts if status == "fixed" else None
    try:
        await connection.execute("""
            INSERT INTO issue_tracker (
                issue_id, title, error_signature, severity, status,
                proposed_fix, admin_suggestion, commit_hash,
                included_in_digest, created_at, fixed_at, updated_at
            )
            VALUES ($1, $2, $3, $4, $5, $6, $7, $8, FALSE, $9, $10, $9)
            ON CONFLICT (issue_id) DO UPDATE SET
                title = COALESCE(EXCLUDED.title, issue_tracker.title),
                error_signature = COALESCE(EXCLUDED.error_signature, issue_tracker.error_signature),
                severity = COALESCE(EXCLUDED.severity, issue_tracker.severity),
                status = EXCLUDED.status,
                proposed_fix = COALESCE(EXCLUDED.proposed_fix, issue_tracker.proposed_fix),
                admin_suggestion = COALESCE(EXCLUDED.admin_suggestion, issue_tracker.admin_suggestion),
                commit_hash = COALESCE(EXCLUDED.commit_hash, issue_tracker.commit_hash),
                fixed_at = COALESCE(EXCLUDED.fixed_at, issue_tracker.fixed_at),
                updated_at = EXCLUDED.updated_at
        """, issue_id, title, error_signature, severity, status, proposed_fix, admin_suggestion, commit_hash, ts, fixed_at)
        return True
    except Exception as e:
        logger.warning("Error upserting issue_tracker in Postgres: %s", e)
        return False
    finally:
        await connection.close()


async def fetch_tracked_issue(issue_id: str):
    """Fetch a single tracked issue from PostgreSQL."""
    connection = await connect_pg_database()
    try:
        row = await connection.fetchrow("SELECT * FROM issue_tracker WHERE issue_id = $1", issue_id)
        return dict(row) if row else None
    except Exception as e:
        logger.warning("Error fetching issue_tracker in Postgres: %s", e)
        return None
    finally:
        await connection.close()


async def list_tracked_issues(status: Optional[str] = None, limit: int = 50):
    """List tracked issues from PostgreSQL."""
    connection = await connect_pg_database()
    try:
        if status and status != "all":
            rows = await connection.fetch(
                "SELECT * FROM issue_tracker WHERE status = $1 ORDER BY updated_at DESC LIMIT $2",
                status,
                int(limit),
            )
        else:
            rows = await connection.fetch(
                "SELECT * FROM issue_tracker ORDER BY updated_at DESC LIMIT $1",
                int(limit),
            )
        return [dict(r) for r in rows]
    except Exception as e:
        logger.warning("Error listing issue_tracker in Postgres: %s", e)
        return []
    finally:
        await connection.close()


async def fetch_undigested_fixed_issues():
    """Return fixed issues in PostgreSQL not yet included in the 9 PM daily digest."""
    connection = await connect_pg_database()
    try:
        rows = await connection.fetch(
            "SELECT * FROM issue_tracker WHERE status = 'fixed' AND included_in_digest = FALSE ORDER BY fixed_at ASC"
        )
        return [dict(r) for r in rows]
    except Exception as e:
        logger.warning("Error fetching undigested fixed issues in Postgres: %s", e)
        return []
    finally:
        await connection.close()


async def mark_issues_digested(issue_ids):
    """Mark tracked issues as included_in_digest = TRUE in PostgreSQL."""
    if not issue_ids:
        return True
    connection = await connect_pg_database()
    try:
        await connection.execute(
            "UPDATE issue_tracker SET included_in_digest = TRUE WHERE issue_id = ANY($1::text[])",
            list(issue_ids),
        )
        return True
    except Exception as e:
        logger.warning("Error marking issues digested in Postgres: %s", e)
        return False
    finally:
        await connection.close()


async def get_bot_metadata(meta_key: str):
    """Read a persistent metadata value from PostgreSQL."""
    connection = await connect_pg_database()
    try:
        row = await connection.fetchrow("SELECT meta_value FROM bot_metadata WHERE meta_key = $1", meta_key)
        return row["meta_value"] if row else None
    except Exception as e:
        logger.warning("Error reading bot_metadata in Postgres: %s", e)
        return None
    finally:
        await connection.close()


async def set_bot_metadata(meta_key: str, meta_value: str, updated_at: Optional[str] = None):
    """Persist a metadata key-value pair in PostgreSQL."""
    connection = await connect_pg_database()
    try:
        await connection.execute("""
            INSERT INTO bot_metadata (meta_key, meta_value, updated_at)
            VALUES ($1, $2, $3)
            ON CONFLICT (meta_key) DO UPDATE SET
                meta_value = EXCLUDED.meta_value,
                updated_at = EXCLUDED.updated_at
        """, meta_key, str(meta_value), updated_at)
        return True
    except Exception as e:
        logger.warning("Error writing bot_metadata in Postgres: %s", e)
        return False
    finally:
        await connection.close()

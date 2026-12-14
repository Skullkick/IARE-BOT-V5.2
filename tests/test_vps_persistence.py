import os
import sqlite3
import pytest
import json
from datetime import datetime, timedelta
from pytz import timezone
from unittest.mock import AsyncMock, MagicMock

from DATABASE import tdatabase
from METHODS import operations, manager_operations

pytestmark = pytest.mark.asyncio


async def test_users_table_auto_migration(tmp_path, monkeypatch):
    """Verify legacy users table lacking last_seen/date is auto-migrated smoothly without data loss."""
    test_db = str(tmp_path / "test_legacy_total_users.db")
    monkeypatch.setattr(tdatabase, "TOTAL_USERS_DATABASE_FILE", test_db)

    # 1. Create a legacy table structure (only id and username)
    with sqlite3.connect(test_db) as conn:
        cursor = conn.cursor()
        cursor.execute("CREATE TABLE users (id INTEGER PRIMARY KEY, username TEXT UNIQUE)")
        cursor.execute("INSERT INTO users (username) VALUES ('legacy_user_1')")
        cursor.execute("INSERT INTO users (username) VALUES ('legacy_user_2')")
        conn.commit()

    # 2. Run create_total_users_table which must perform auto-migration
    await tdatabase.create_total_users_table()

    # 3. Verify columns now include last_seen and date
    with sqlite3.connect(test_db) as conn:
        cursor = conn.cursor()
        cursor.execute("PRAGMA table_info(users)")
        cols = [r[1] for r in cursor.fetchall()]
        assert "last_seen" in cols
        assert "date" in cols

    # 4. Verify existing data was preserved
    all_users = await tdatabase.fetch_usernames_total_users_db(only_active_24h=False)
    assert "legacy_user_1" in all_users
    assert "legacy_user_2" in all_users


async def test_store_username_dau_tracking(tmp_path, monkeypatch):
    """Verify store_username records IST timestamp and date, updating on subsequent activity."""
    test_db = str(tmp_path / "test_dau_tracking.db")
    monkeypatch.setattr(tdatabase, "TOTAL_USERS_DATABASE_FILE", test_db)
    await tdatabase.create_total_users_table()

    await tdatabase.store_username("21951A0501")

    # Verify record in DB
    now_ist_date = datetime.now(timezone("Asia/Kolkata")).strftime("%Y-%m-%d")
    with sqlite3.connect(test_db) as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT username, last_seen, date FROM users WHERE username = '21951A0501'")
        row = cursor.fetchone()
        assert row is not None
        assert row[0] == "21951A0501"
        assert row[2] == now_ist_date

    # Re-store user (activity update)
    await tdatabase.store_username("21951A0501")
    count = await tdatabase.fetch_number_of_total_users_db()
    assert count == 1


async def test_rolling_24h_window_filtering(tmp_path, monkeypatch):
    """Verify only users active within rolling 24-hour window are counted in DAU."""
    test_db = str(tmp_path / "test_rolling_dau.db")
    monkeypatch.setattr(tdatabase, "TOTAL_USERS_DATABASE_FILE", test_db)
    await tdatabase.create_total_users_table()

    now_ist = datetime.now(timezone("Asia/Kolkata"))
    stale_ts = (now_ist - timedelta(hours=48)).strftime("%Y-%m-%d %H:%M:%S")
    stale_date = (now_ist - timedelta(hours=48)).strftime("%Y-%m-%d")
    recent_ts = (now_ist - timedelta(hours=2)).strftime("%Y-%m-%d %H:%M:%S")
    recent_date = now_ist.strftime("%Y-%m-%d")

    with sqlite3.connect(test_db) as conn:
        cursor = conn.cursor()
        cursor.execute("INSERT INTO users (username, last_seen, date) VALUES (?, ?, ?)",
                       ("stale_user", stale_ts, stale_date))
        cursor.execute("INSERT INTO users (username, last_seen, date) VALUES (?, ?, ?)",
                       ("active_user", recent_ts, recent_date))
        conn.commit()

    # Active in past 24 hours (DAU)
    active_24h_users = await tdatabase.fetch_usernames_total_users_db(only_active_24h=True)
    assert active_24h_users == ["active_user"]

    count_24h = await tdatabase.fetch_number_of_total_users_db(only_active_24h=True)
    assert count_24h == 1

    # All-time users
    all_time_users = await tdatabase.fetch_usernames_total_users_db(only_active_24h=False)
    assert len(all_time_users) == 2
    assert "stale_user" in all_time_users
    assert "active_user" in all_time_users

    count_all = await tdatabase.fetch_number_of_total_users_db(only_active_24h=False)
    assert count_all == 2


async def test_clear_total_users_db(tmp_path, monkeypatch):
    """Verify clear_total_users_db resets the users table."""
    test_db = str(tmp_path / "test_clear_dau.db")
    monkeypatch.setattr(tdatabase, "TOTAL_USERS_DATABASE_FILE", test_db)
    await tdatabase.create_total_users_table()

    await tdatabase.store_username("user_to_clear")
    assert await tdatabase.fetch_number_of_total_users_db(only_active_24h=False) == 1

    await tdatabase.clear_total_users_db()
    assert await tdatabase.fetch_number_of_total_users_db(only_active_24h=False) == 0


async def test_cleanup_stale_lab_uploads(tmp_path, monkeypatch):
    """Verify cleanup_stale_lab_uploads purges drafts older than 24 hours while keeping fresh ones."""
    test_db = str(tmp_path / "test_lab_uploads_clean.db")
    monkeypatch.setattr(tdatabase, "LAB_UPLOAD_DATABASE_FILE", test_db)
    await tdatabase.create_lab_upload_table()

    now_ist = datetime.now(timezone("Asia/Kolkata"))
    stale_ts = (now_ist - timedelta(hours=30)).strftime("%Y-%m-%d %H:%M:%S")
    fresh_ts = (now_ist - timedelta(hours=1)).strftime("%Y-%m-%d %H:%M:%S")

    with sqlite3.connect(test_db) as conn:
        cursor = conn.cursor()
        cursor.execute("INSERT INTO lab_upload_info (chat_id, subject, week_index, updated_at) VALUES (?, ?, ?, ?)",
                       ("1001", "CS101", 1, stale_ts))
        cursor.execute("INSERT INTO lab_upload_info (chat_id, subject, week_index, updated_at) VALUES (?, ?, ?, ?)",
                       ("1002", "CS102", 2, fresh_ts))
        conn.commit()

    deleted = await tdatabase.cleanup_stale_lab_uploads(max_age_hours=24)
    assert deleted == 1

    # Stale row deleted, fresh row remains
    info_stale = await tdatabase.fetch_required_lab_info("1001")
    info_fresh = await tdatabase.fetch_required_lab_info("1002")
    assert info_stale is None
    assert info_fresh is not None
    assert info_fresh[1] == "CS102"


async def test_total_users_command_breakdown(mock_bot, mock_message, monkeypatch):
    """Verify total_users command sends formatted breakdown of 24h, today, and all-time stats."""
    from DATABASE import managers_handler
    chat_id = mock_message.chat.id
    monkeypatch.setattr(managers_handler, "fetch_admin_chat_ids", AsyncMock(return_value=[chat_id]))
    monkeypatch.setattr(managers_handler, "fetch_maintainer_chat_ids", AsyncMock(return_value=[]))
    monkeypatch.setattr(managers_handler, "get_access_data", AsyncMock(return_value=(1, 1, 1, 1, 1, 1, 1, 1, 1, 1)))
    monkeypatch.setattr(tdatabase, "fetch_number_of_total_users_db", AsyncMock(side_effect=[15, 120]))
    monkeypatch.setattr(tdatabase, "fetch_daily_active_users_today", AsyncMock(return_value=12))

    await operations.total_users(mock_bot, mock_message)

    mock_bot.send_message.assert_called_once()
    sent_text = mock_bot.send_message.call_args[0][1]
    assert "Active Users (Past 24 Hours)" in sent_text
    assert "15" in sent_text
    assert "Active Users Today (IST)" in sent_text
    assert "12" in sent_text
    assert "All-Time Recorded Users" in sent_text
    assert "120" in sent_text


async def test_list_users_command_empty_notice(mock_bot, monkeypatch):
    """Verify list_users sends friendly message when no users were active in the past 24 hours."""
    from DATABASE import managers_handler
    chat_id = 99999
    monkeypatch.setattr(managers_handler, "fetch_admin_chat_ids", AsyncMock(return_value=[chat_id]))
    monkeypatch.setattr(managers_handler, "fetch_maintainer_chat_ids", AsyncMock(return_value=[]))
    monkeypatch.setattr(managers_handler, "get_access_data", AsyncMock(return_value=(1, 1, 1, 1, 1, 1, 1, 1, 1, 1)))
    monkeypatch.setattr(tdatabase, "fetch_usernames_total_users_db", AsyncMock(return_value=[]))

    await operations.list_users(mock_bot, chat_id)

    mock_bot.send_message.assert_called_once_with(chat_id, "No active users recorded in the past 24 hours.")


async def test_sqlite_paths_respect_data_dir(tmp_path, monkeypatch):
    """Verify DATABASE modules honor DATA_DIR for persistent SQLite storage."""
    import importlib
    custom_dir = str(tmp_path / "persistent_data")
    monkeypatch.setenv("DATA_DIR", custom_dir)

    import DATABASE.tdatabase as td
    import DATABASE.user_settings as us
    import DATABASE.managers_handler as mh

    importlib.reload(td)
    importlib.reload(us)
    importlib.reload(mh)

    assert td.TOTAL_USERS_DATABASE_FILE == os.path.join(custom_dir, "total_users.db")
    assert td.DATABASE_FILE == os.path.join(custom_dir, "user_sessions.db")
    assert us.SETTINGS_DATABASE == os.path.join(custom_dir, "user_settings.db")
    assert mh.MANAGERS_DATABASE == os.path.join(custom_dir, "managers.db")

    monkeypatch.delenv("DATA_DIR", raising=False)
    importlib.reload(td)
    importlib.reload(us)
    importlib.reload(mh)

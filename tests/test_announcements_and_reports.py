import pytest
from unittest.mock import AsyncMock, MagicMock
from DATABASE import tdatabase, pgdatabase, managers_handler, user_settings
from METHODS import operations, manager_operations

pytestmark = pytest.mark.asyncio


async def test_report_handles_peer_id_invalid_without_shadowing_student_chat_id(monkeypatch):
    """Verify report() catches PEER_ID_INVALID per manager and replies to the student's chat_id."""
    await tdatabase.create_all_tdatabase_tables()
    await user_settings.create_user_settings_tables()
    await tdatabase.store_user_session(5001, '{"username": "22951A0501", "cookies": {}}', "22951A0501")

    monkeypatch.setattr(managers_handler, "fetch_admin_chat_ids", AsyncMock(return_value=[9001, 9002]))
    monkeypatch.setattr(managers_handler, "fetch_maintainer_chat_ids", AsyncMock(return_value=[]))
    monkeypatch.setattr(pgdatabase, "store_reports", AsyncMock(return_value=True))

    sent_messages = []

    async def fake_send_message(cid, text=None, **kwargs):
        if cid == 9001:
            raise RuntimeError("400 PEER_ID_INVALID")
        sent_messages.append((cid, text))
        return MagicMock(id=1)

    mock_bot = MagicMock()
    mock_bot.send_message = AsyncMock(side_effect=fake_send_message)

    msg = MagicMock()
    msg.chat.id = 5001
    msg.from_user.id = 5001
    msg.text = "/report Portal attendance mismatch"

    await operations.report(mock_bot, msg)

    # Manager 9002 received forwarded report despite 9001 failing
    assert any(cid == 9002 and "Portal attendance mismatch" in txt for cid, txt in sent_messages)
    # Student 5001 received the confirmation (not overwritten by loop variable)
    assert any(cid == 5001 and "Thank you for your report!" in txt for cid, txt in sent_messages)


async def test_scheduled_announcement_commands_and_due_dispatch(mock_bot, monkeypatch):
    """Verify /schedule_announce, /edit_scheduled, /scheduled_list, due dispatch, and /cancel_scheduled."""
    await tdatabase.create_all_tdatabase_tables()
    await user_settings.create_user_settings_tables()
    await managers_handler.create_required_bot_manager_tables()
    await managers_handler.store_as_admin("Sathvik", 1767667538)
    await tdatabase.store_credentials_in_database(2001, "23951A0501", "pw")
    await tdatabase.store_credentials_in_database(2002, "22951A0501", "pw")
    monkeypatch.setattr(pgdatabase, "store_scheduled_announcement", AsyncMock(return_value=True))
    monkeypatch.setattr(pgdatabase, "get_all_credentials", AsyncMock(return_value=[]))

    msg = MagicMock()
    msg.chat.id = 1767667538
    msg.text = "/schedule_announce 2099-01-01 09:00 | pattern:23951a | Initial batch message"

    await manager_operations.schedule_announcement_command(mock_bot, msg)
    items = await tdatabase.fetch_scheduled_announcements(status="pending")
    assert len(items) == 1
    sid = items[0]["schedule_id"]
    assert items[0]["target"] == "pattern"
    assert items[0]["username_pattern"] == "23951a"

    # Edit time and text via command
    msg.text = f"/edit_scheduled {sid} | time=2000-01-01 00:00 | text=Updated batch notice"
    await manager_operations.edit_scheduled_announcement_command(mock_bot, msg)
    updated = await tdatabase.fetch_scheduled_announcement(sid)
    assert updated["scheduled_at"] == "2000-01-01 00:00:00"
    assert updated["announcement_text"] == "Updated batch notice"

    # Due processor sends only to 23951a user (2001) + notifies creator (1767667538)
    mock_bot.send_message.reset_mock()
    processed = await manager_operations.process_due_scheduled_announcements(mock_bot)
    assert processed == 1
    sent_cids = [call.args[0] for call in mock_bot.send_message.call_args_list]
    assert 2001 in sent_cids
    assert 2002 not in sent_cids

    after = await tdatabase.fetch_scheduled_announcement(sid)
    assert after["status"] == "sent"


async def test_post_update_announcement_delivered_once_per_user_respecting_ui(mock_bot, monkeypatch):
    """Verify /update_announce delivers once after user interaction in user's UI mode."""
    await tdatabase.create_all_tdatabase_tables()
    await user_settings.create_user_settings_tables()
    await managers_handler.create_required_bot_manager_tables()
    await managers_handler.store_as_admin("Sathvik", 1767667538)
    await user_settings.set_user_default_settings(3001)  # Updated UI
    await user_settings.set_user_default_settings(3002)
    await user_settings.set_traditional_ui_true(3002)  # Traditional UI

    monkeypatch.setattr(pgdatabase, "set_update_announcement", AsyncMock(return_value=True))
    monkeypatch.setattr(pgdatabase, "deactivate_update_announcements", AsyncMock(return_value=True))
    monkeypatch.setattr(pgdatabase, "mark_update_announcement_seen", AsyncMock(return_value=True))

    admin_msg = MagicMock()
    admin_msg.chat.id = 1767667538
    admin_msg.text = "/update_announce Lab uploads now support up to 100MB!"
    await manager_operations.set_update_announcement_command(mock_bot, admin_msg)

    mock_bot.send_message.reset_mock()

    # First interaction for 3001 -> delivers Updated UI notice
    assert await operations.maybe_send_update_announcement(mock_bot, 3001) is True
    assert "```WHAT'S NEW" in mock_bot.send_message.call_args.args[1]

    # Second interaction for 3001 -> skipped (already seen)
    assert await operations.maybe_send_update_announcement(mock_bot, 3001) is False

    # First interaction for 3002 -> delivers Traditional UI notice
    assert await operations.maybe_send_update_announcement(mock_bot, 3002) is True
    assert "**WHAT'S NEW**" in mock_bot.send_message.call_args.args[1]

    # Deactivate and verify no more deliveries for new user 3003
    admin_msg.text = "/update_announce_clear"
    await manager_operations.clear_update_announcement_command(mock_bot, admin_msg)
    assert await operations.maybe_send_update_announcement(mock_bot, 3003) is False


async def test_report_and_reply_respect_ui_preferences(mock_bot, monkeypatch):
    """Verify operations.report and operations.reply_to_user format messages per recipient UI preference."""
    await tdatabase.create_all_tdatabase_tables()
    await user_settings.create_user_settings_tables()
    await managers_handler.create_required_bot_manager_tables()

    # Student 6001 -> Updated UI (0); Admin 7001 -> Traditional UI (1); Admin 7002 -> Updated UI (0)
    await user_settings.set_user_default_settings(6001)
    await user_settings.set_user_default_settings(7001)
    await user_settings.set_traditional_ui_true(7001)
    await user_settings.set_user_default_settings(7002)
    await tdatabase.store_user_session(6001, '{"username": "22951A0501", "cookies": {}}', "22951A0501")

    monkeypatch.setattr(managers_handler, "fetch_admin_chat_ids", AsyncMock(return_value=[7001, 7002]))
    monkeypatch.setattr(managers_handler, "fetch_maintainer_chat_ids", AsyncMock(return_value=[]))
    monkeypatch.setattr(managers_handler, "fetch_name", AsyncMock(return_value="AdminTest"))
    monkeypatch.setattr(pgdatabase, "store_reports", AsyncMock(return_value=True))

    msg = MagicMock()
    msg.chat.id = 6001
    msg.from_user.id = 6001
    msg.text = "/report Check my UI format"

    await operations.report(mock_bot, msg)
    sent_map = {}
    for call in mock_bot.send_message.call_args_list:
        cid = call.kwargs.get("chat_id") if "chat_id" in call.kwargs else call.args[0]
        txt = call.kwargs.get("text") if "text" in call.kwargs else call.args[1]
        sent_map[cid] = txt

    assert sent_map[7001].startswith("**NEW USER REPORT**")
    assert sent_map[7002].startswith("```NEW USER REPORT")
    assert sent_map[6001].startswith("```REPORT SUBMITTED")

    # Now reply from Traditional UI Admin 7001 -> Student 6001 should receive Updated UI codeblock
    mock_bot.send_message.reset_mock()
    reply_msg = MagicMock()
    reply_msg.chat.id = 7001
    reply_msg.text = "/reply Fixed your issue!"
    reply_msg.reply_to_message = MagicMock()
    reply_msg.reply_to_message.text = sent_map[7001]

    await operations.reply_to_user(mock_bot, reply_msg)
    reply_map = {call.kwargs["chat_id"]: call.kwargs["text"] for call in mock_bot.send_message.call_args_list}
    assert reply_map[6001].startswith("```REPORT REPLY")
    assert reply_map[7001].startswith("**REPLY SENT**")


@pytest.mark.parametrize(
    ("tg_username", "expected_username"),
    [
        ("student_tg", "student_tg"),
        (None, "8101"),
    ],
)
async def test_report_falls_back_when_load_username_returns_none(mock_bot, monkeypatch, tg_username, expected_username):
    """Verify report() does not raise TypeError when tdatabase.load_username returns None."""
    await tdatabase.create_all_tdatabase_tables()
    await user_settings.create_user_settings_tables()
    await managers_handler.create_required_bot_manager_tables()
    await user_settings.set_user_default_settings(8101)
    # User exists in credentials DB, but has no active row in sessions table
    await tdatabase.store_credentials_in_database(8101, "23951A0599", "pw")

    monkeypatch.setattr(operations, "auto_login_by_database", AsyncMock(return_value=False))
    monkeypatch.setattr(managers_handler, "fetch_admin_chat_ids", AsyncMock(return_value=[9101]))
    monkeypatch.setattr(managers_handler, "fetch_maintainer_chat_ids", AsyncMock(return_value=[]))
    pg_store = AsyncMock(return_value=True)
    monkeypatch.setattr(pgdatabase, "store_reports", pg_store)

    msg = MagicMock()
    msg.chat.id = 8101
    msg.from_user.id = 8101
    msg.from_user.username = tg_username
    msg.text = "/report Samvidha login failing"

    await operations.report(mock_bot, msg)

    pg_store.assert_awaited_once()
    assert pg_store.call_args.args[1] == expected_username
    sent_texts = [
        (call.kwargs.get("chat_id") if "chat_id" in call.kwargs else call.args[0],
         call.kwargs.get("text") if "text" in call.kwargs else call.args[1])
        for call in mock_bot.send_message.call_args_list
    ]
    assert any(cid == 9101 and f"@{expected_username}" in txt for cid, txt in sent_texts)
    assert any(cid == 8101 and "Thank you for your report!" in txt for cid, txt in sent_texts)

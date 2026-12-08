import inspect
import pytest
from unittest.mock import AsyncMock, MagicMock
from METHODS import labs_handler, operations, lab_operations

def test_labs_handler_remove_pdf_file_signature():
    """Verify labs_handler.remove_pdf_file requires (bot, chat_id).
    
    DEFECT PROBE: In main.py:125, delete_pdf calls:
        await labs_handler.remove_pdf_file(chat_id)
    with only 1 argument. This test verifies that remove_pdf_file requires 2 arguments.
    """
    sig = inspect.signature(labs_handler.remove_pdf_file)
    params = list(sig.parameters.keys())
    assert params == ["bot", "chat_id"]
    # Calling with only 1 argument raises TypeError
    with pytest.raises(TypeError):
        labs_handler.remove_pdf_file(12345)  # Missing 'bot' argument

def test_auto_login_by_database_signature():
    """Verify operations.auto_login_by_database signature.
    
    DEFECT PROBE: In lab_operations.py:32, it calls:
        await operations.auto_login_by_database(bot, "message", chat_id)
    passing the string literal "message" instead of the message object.
    """
    sig = inspect.signature(operations.auto_login_by_database)
    params = list(sig.parameters.keys())
    assert params == ["bot", "message", "chat_id"]

@pytest.mark.asyncio
async def test_delete_pdf_invokes_remove_pdf_file_with_bot():
    """Verify main.delete_pdf passes (bot, chat_id) to remove_pdf_file."""
    import main
    from unittest.mock import AsyncMock, MagicMock, patch

    mock_bot = AsyncMock()
    mock_msg = MagicMock()
    mock_msg.chat.id = 999888

    with patch("METHODS.labs_handler.remove_pdf_file", new_callable=AsyncMock) as mock_remove:
        mock_remove.return_value = True
        await main.delete_pdf(mock_bot, mock_msg)
        mock_remove.assert_awaited_once_with(mock_bot, 999888)

@pytest.mark.asyncio
async def test_add_maintainer_filter_is_command_only():
    """Verify add_maintainer handler does not trigger on arbitrary forwarded messages."""
    import main
    import inspect
    from pyrogram.handlers import MessageHandler

    # Find the handler for add_maintainer in bot.dispatcher
    found_handler = None
    for group in main.bot.dispatcher.groups.values():
        for handler in group:
            if isinstance(handler, MessageHandler) and handler.callback == main.add_maintainer:
                found_handler = handler
                break

    assert found_handler is not None
    # Verify the filter is strictly for command "add_maintainer" and doesn't match raw forwarded messages
    mock_forwarded_msg = MagicMock()
    mock_forwarded_msg.forward_date = 1234567890
    mock_forwarded_msg.text = "Just a forwarded meme text"
    mock_forwarded_msg.command = None

    # Filters in Pyrogram can be sync or async callables accepting (client, message)
    if callable(found_handler.filters):
        old_me = getattr(main.bot, "me", None)
        main.bot.me = MagicMock(username="test_bot")
        try:
            res = found_handler.filters(main.bot, mock_forwarded_msg)
            if inspect.isawaitable(res):
                res = await res
            assert bool(res) is False, "Filter should NOT match arbitrary forwarded messages"
        finally:
            main.bot.me = old_me


@pytest.mark.asyncio
async def test_forwarded_message_from_admin_invokes_verification(monkeypatch):
    """Verify forwarded_message_from_admin triggers verification_to_add_maintainer for admin."""
    import main
    from METHODS import manager_operations
    from DATABASE import managers_handler

    mock_bot = MagicMock()
    mock_msg = MagicMock()
    mock_msg.chat.id = 112233
    mock_msg.text = "Forwarded message"

    monkeypatch.setattr(managers_handler, "fetch_admin_chat_ids", AsyncMock(return_value=[112233]))
    monkeypatch.setattr(manager_operations, "verification_to_add_maintainer", AsyncMock())

    await main.forwarded_message_from_admin(mock_bot, mock_msg)
    manager_operations.verification_to_add_maintainer.assert_awaited_once_with(mock_bot, mock_msg)

    # When sender is not an admin, verification is not called
    manager_operations.verification_to_add_maintainer.reset_mock()
    monkeypatch.setattr(managers_handler, "fetch_admin_chat_ids", AsyncMock(return_value=[999999]))
    await main.forwarded_message_from_admin(mock_bot, mock_msg)
    manager_operations.verification_to_add_maintainer.assert_not_called()


@pytest.mark.asyncio
async def test_start_healthcheck_server():
    """Verify start_healthcheck_server starts an HTTP server responding 200 OK."""
    import main
    import httpx

    # Bind to random available high port
    server = await main.start_healthcheck_server(port=0)
    assert server is not None
    # Extract bound port
    bound_port = server.sockets[0].getsockname()[1]

    try:
        async with httpx.AsyncClient() as client:
            resp = await client.get(f"http://127.0.0.1:{bound_port}/health")
            assert resp.status_code == 200
            data = resp.json()
            assert data["status"] == "healthy"
            assert data["service"] == "IARE-BOT"
    finally:
        server.close()
        await server.wait_closed()


@pytest.mark.asyncio
async def test_main_starts_healthcheck_before_sync_databases(monkeypatch):
    """Verify main() starts the HTTP healthcheck server BEFORE running sync_databases()."""
    import main
    from DATABASE import tdatabase, user_settings, managers_handler, pgdatabase
    from METHODS import operations, labs_handler, manager_operations

    call_order = []

    async def fake_healthcheck(port=3000):
        call_order.append(("healthcheck", port))
        return MagicMock()

    async def fake_sync(bot):
        call_order.append(("sync_databases", None))

    monkeypatch.delenv("PORT", raising=False)
    monkeypatch.delenv("HEALTHCHECK_PORT", raising=False)
    monkeypatch.delenv("ENABLE_MCP_SERVER", raising=False)
    monkeypatch.setattr(main, "start_healthcheck_server", fake_healthcheck)
    monkeypatch.setattr(tdatabase, "create_all_tdatabase_tables", AsyncMock())
    monkeypatch.setattr(user_settings, "create_user_settings_tables", AsyncMock())
    monkeypatch.setattr(managers_handler, "create_required_bot_manager_tables", AsyncMock())
    monkeypatch.setattr(pgdatabase, "init_pg_pool", AsyncMock(return_value=MagicMock()))
    monkeypatch.setattr(pgdatabase, "create_all_pgdatabase_tables", AsyncMock())
    monkeypatch.setattr(operations, "sync_databases", fake_sync)
    monkeypatch.setattr(labs_handler, "cleanup_stale_pdfs", MagicMock(return_value=0))
    monkeypatch.setattr(labs_handler, "start_pdf_cleanup_loop", AsyncMock())
    monkeypatch.setattr(tdatabase, "cleanup_stale_lab_uploads", AsyncMock(return_value=0))
    monkeypatch.setattr(manager_operations, "start_daily_maintenance_loop", AsyncMock())
    monkeypatch.setattr(main.asyncio, "create_task", lambda coro: (coro.close() if hasattr(coro, "close") else None, MagicMock())[1])

    await main.main(MagicMock())

    assert ("healthcheck", 3000) in call_order
    assert ("sync_databases", None) in call_order
    assert call_order.index(("healthcheck", 3000)) < call_order.index(("sync_databases", None))


@pytest.mark.asyncio
async def test_callback_function_handles_none_data(monkeypatch):
    """Verify _callback_function does not crash when callback_query.data is None."""
    import main
    from Buttons import buttons

    mock_bot = AsyncMock()
    mock_query = MagicMock()
    mock_query.data = None
    monkeypatch.setattr(buttons, "callback_function", AsyncMock())

    await main._callback_function(mock_bot, mock_query)
    buttons.callback_function.assert_awaited_once_with(mock_bot, mock_query)


@pytest.mark.asyncio
async def test_safe_delete_message_handles_forbidden():
    """Verify safe_delete_message returns False instead of raising on 403 MESSAGE_DELETE_FORBIDDEN."""
    from METHODS import operations

    msg = MagicMock()
    msg.id = 42
    msg.delete = AsyncMock(side_effect=Exception("403 MESSAGE_DELETE_FORBIDDEN"))

    assert await operations.safe_delete_message(msg) is False
    assert await operations.safe_delete_message(None) is False


@pytest.mark.asyncio
async def test_callback_function_handles_message_id_invalid(monkeypatch, caplog):
    """Verify _callback_function catches MessageIdInvalid without logging ERROR and answers gracefully."""
    import logging
    import main
    from Buttons import buttons
    from pyrogram.errors import MessageIdInvalid

    mock_bot = AsyncMock()
    mock_query = MagicMock()
    mock_query.data = "some_action"
    mock_query.message.chat.id = 12345
    mock_query.answer = AsyncMock()
    monkeypatch.setattr(buttons, "callback_function", AsyncMock(side_effect=MessageIdInvalid()))

    with caplog.at_level(logging.ERROR):
        await main._callback_function(mock_bot, mock_query)

    assert not [r for r in caplog.records if r.levelno >= logging.ERROR]
    mock_query.answer.assert_awaited_once()


@pytest.mark.asyncio
async def test_callback_function_handles_query_id_invalid(monkeypatch, caplog):
    """Verify _callback_function catches QueryIdInvalid without logging ERROR or re-answering."""
    import logging
    import main
    from Buttons import buttons
    from pyrogram.errors import QueryIdInvalid

    mock_bot = AsyncMock()
    mock_query = MagicMock()
    mock_query.data = "attendance"
    mock_query.message.chat.id = 12345
    mock_query.answer = AsyncMock()
    monkeypatch.setattr(buttons, "callback_function", AsyncMock(side_effect=QueryIdInvalid()))

    with caplog.at_level(logging.ERROR):
        await main._callback_function(mock_bot, mock_query)

    assert not [r for r in caplog.records if r.levelno >= logging.ERROR]
    mock_query.answer.assert_not_awaited()



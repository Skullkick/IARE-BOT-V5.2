"""
Comprehensive multi-phase test suite for iare_mcp_server.py.

Covers:
- Phase 1: Diagnostic tools (check_portal_status, read_recent_errors, get_system_health)
- Phase 2: Report retrieval and profile context (get_pending_reports, get_user_profile_context)
- Phase 3: One-shot ticket resolution, concurrency protection, and Telegram API error handling
- Phase 4: End-to-end MCP protocol invocation via mcp.call_tool()
"""

import os
import json
import sqlite3
import pytest
import httpx
from unittest.mock import AsyncMock, MagicMock

import iare_mcp_server
from DATABASE import tdatabase, pgdatabase, managers_handler, user_settings


# ---------------------------------------------------------------------------
# Phase 1: Diagnostic Tools
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_check_portal_status_success(monkeypatch):
    """Verify check_portal_status reports online and latency when portal responds 200."""
    mock_resp = MagicMock()
    mock_resp.status_code = 200

    async def mock_get(*args, **kwargs):
        return mock_resp

    monkeypatch.setattr(httpx.AsyncClient, "get", mock_get)

    result = await iare_mcp_server.check_portal_status()
    assert result["online"] is True
    assert result["status_code"] == 200
    assert result["error"] is None
    assert isinstance(result["latency_ms"], int)


@pytest.mark.asyncio
async def test_check_portal_status_timeout(monkeypatch):
    """Verify check_portal_status catches TimeoutException and reports 504."""
    async def mock_get(*args, **kwargs):
        raise httpx.TimeoutException("Connection timed out")

    monkeypatch.setattr(httpx.AsyncClient, "get", mock_get)

    result = await iare_mcp_server.check_portal_status()
    assert result["online"] is False
    assert result["status_code"] == 504
    assert "timed out" in result["error"]


@pytest.mark.asyncio
async def test_check_portal_status_network_error(monkeypatch):
    """Verify check_portal_status catches generic network failure and reports 0."""
    async def mock_get(*args, **kwargs):
        raise Exception("DNS resolution failed")

    monkeypatch.setattr(httpx.AsyncClient, "get", mock_get)

    result = await iare_mcp_server.check_portal_status()
    assert result["online"] is False
    assert result["status_code"] == 0
    assert "DNS resolution failed" in result["error"]


@pytest.mark.asyncio
async def test_read_recent_errors(tmp_path):
    """Verify read_recent_errors safely tails and filters log files."""
    log_file = str(tmp_path / "test_bot_errors.log")

    # Non-existent file
    missing_result = await iare_mcp_server.read_recent_errors(log_file=str(tmp_path / "nonexistent.log"))
    assert "does not exist" in missing_result[0]

    # Create dummy log with various chat IDs
    sample_lines = [
        "2026-09-20 10:00:00 [ERROR] chat_id 11111: Failed to parse attendance table\n",
        "2026-09-20 10:01:00 [ERROR] chat_id 22222: Lab PDF exceeded 1MB\n",
        "2026-09-20 10:02:00 [ERROR] chat_id 11111: Network timeout connecting to portal\n",
    ]
    with open(log_file, "w", encoding="utf-8") as f:
        f.writelines(sample_lines)

    # Filtered by chat_id 11111
    filtered = await iare_mcp_server.read_recent_errors(lines=10, user_chat_id=11111, log_file=log_file)
    assert len(filtered) == 2
    assert all("11111" in line for line in filtered)

    # Filtered by chat_id 33333 (no matches)
    empty_filtered = await iare_mcp_server.read_recent_errors(lines=10, user_chat_id=33333, log_file=log_file)
    assert empty_filtered == ["No matching error entries found."]

    # Unfiltered tail
    unfiltered = await iare_mcp_server.read_recent_errors(lines=2, log_file=log_file)
    assert len(unfiltered) == 2


@pytest.mark.asyncio
async def test_get_system_health():
    """Verify get_system_health retrieves valid host resource stats."""
    health = await iare_mcp_server.get_system_health()
    assert "cpu_percent" in health
    assert "memory_used_mb" in health
    assert "memory_total_mb" in health
    assert "memory_percent" in health
    assert "disk_percent" in health
    assert health["memory_total_mb"] > 0


# ---------------------------------------------------------------------------
# Phase 2: Report Retrieval & Profile Context
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_get_pending_reports():
    """Verify get_pending_reports queries unresolved reports from SQLite."""
    await tdatabase.create_all_tdatabase_tables()

    # Store 1 pending report and 1 resolved report
    await tdatabase.store_reports("rep_001", "student1", "Cannot see CIE marks", 12345, None, None, 0)
    await tdatabase.store_reports("rep_002", "student2", "Attendance issue", 67890, "Fixed", "Admin", 1)

    reports = await iare_mcp_server.get_pending_reports(limit=10)
    assert len(reports) == 1
    assert reports[0]["report_id"] == "rep_001"
    assert reports[0]["username"] == "student1"
    assert reports[0]["chat_id"] == 12345
    assert reports[0]["reply_status"] == 0
    assert reports[0]["submitted_date"] is not None
    assert len(reports[0]["submitted_date"]) >= 10


@pytest.mark.asyncio
async def test_get_user_profile_context():
    """Verify get_user_profile_context inspects session, username, and ban status."""
    await tdatabase.create_all_tdatabase_tables()
    chat_id = 998877

    # 1. Unregistered user
    ctx_empty = await iare_mcp_server.get_user_profile_context(chat_id)
    assert ctx_empty["username"] == "Not Registered"
    assert ctx_empty["has_active_session"] is False
    assert ctx_empty["is_banned"] is False

    # 2. Registered with active session
    session_payload = {"username": "21951A0501", "cookies": {"PHPSESSID": "dummy"}}
    await tdatabase.store_user_session(chat_id, json.dumps(session_payload), "21951A0501")

    ctx_registered = await iare_mcp_server.get_user_profile_context(chat_id)
    assert ctx_registered["username"] == "21951A0501"
    assert ctx_registered["has_active_session"] is True
    assert ctx_registered["is_banned"] is False

    # 3. Banned user
    await tdatabase.store_banned_username("21951A0501")
    ctx_banned = await iare_mcp_server.get_user_profile_context(chat_id)
    assert ctx_banned["is_banned"] is True


# ---------------------------------------------------------------------------
# Phase 3: One-Shot Ticket Resolution & Concurrency Protection
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_send_reply_validation_errors():
    """Verify send_reply rejects empty input and non-existent reports."""
    await tdatabase.create_all_tdatabase_tables()

    # Empty resolution
    res_empty = await iare_mcp_server.send_reply("rep_xyz", "")
    assert res_empty["success"] is False
    assert res_empty["status"] == "invalid_input"

    # Not found
    res_not_found = await iare_mcp_server.send_reply("rep_nonexistent", "A valid resolution text")
    assert res_not_found["success"] is False
    assert res_not_found["status"] == "not_found"


@pytest.mark.asyncio
async def test_send_reply_success_with_telegram_mock(monkeypatch):
    """Verify send_reply dispatches Telegram HTTP call, updates DB, and alerts managers."""
    await tdatabase.create_all_tdatabase_tables()
    report_id = "rep_success_101"
    user_chat_id = 555666

    await tdatabase.store_reports(report_id, "student_tester", "Attendance not updating", user_chat_id, None, None, 0)

    # Mock environment and manager fetch
    monkeypatch.setenv("BOT_TOKEN", "123456:ABC-DEF1234ghIkl-zyx57W2v1u123ew11")
    monkeypatch.setattr(managers_handler, "fetch_admin_chat_ids", AsyncMock(return_value=[88888]))
    monkeypatch.setattr(managers_handler, "fetch_maintainer_chat_ids", AsyncMock(return_value=[99999]))

    dispatched_messages = []

    async def mock_post(self, url, json=None, **kwargs):
        dispatched_messages.append({"url": url, "payload": json})
        resp = MagicMock()
        resp.status_code = 200
        resp.text = '{"ok": true}'
        return resp

    monkeypatch.setattr(httpx.AsyncClient, "post", mock_post)

    resolution = "The college server was down. It is now restored. Please refresh."
    res = await iare_mcp_server.send_reply(report_id, resolution)

    assert res["success"] is True
    assert res["status"] == "resolved"
    assert res["sent_to_chat_id"] == user_chat_id

    # Verify report in SQLite is marked as replied by AI Assistant with IST replied_date
    db_report = await tdatabase.load_reports(report_id)
    assert db_report[6] == 1  # reply_status
    assert db_report[4] == resolution  # replied_message
    assert db_report[5] == "AI Assistant"  # replied_maintainer
    assert db_report[8] is not None  # replied_date
    assert len(db_report[8]) >= 10

    # Verify Telegram API calls: 1 to student, 1 to admin (88888), 1 to maintainer (99999)
    target_chats = [msg["payload"]["chat_id"] for msg in dispatched_messages]
    assert user_chat_id in target_chats
    assert 88888 in target_chats
    assert 99999 in target_chats


@pytest.mark.asyncio
async def test_send_reply_concurrency_guard(monkeypatch):
    """Verify send_reply aborts if an admin already marked the report as resolved."""
    await tdatabase.create_all_tdatabase_tables()
    report_id = "rep_already_done"
    user_chat_id = 777888

    # Pre-mark report as replied by an admin (reply_status = 1)
    await tdatabase.store_reports(report_id, "student_tester", "Attendance not updating", user_chat_id, "Admin reply", "Admin_Alice", 1)

    monkeypatch.setenv("BOT_TOKEN", "123456:ABC-DEF1234ghIkl-zyx57W2v1u123ew11")
    post_called = False

    async def mock_post(self, url, **kwargs):
        nonlocal post_called
        post_called = True
        return MagicMock(status_code=200)

    monkeypatch.setattr(httpx.AsyncClient, "post", mock_post)

    res = await iare_mcp_server.send_reply(report_id, "AI duplicate answer")
    assert res["success"] is False
    assert res["status"] == "already_resolved"
    assert post_called is False  # Ensure no Telegram message was sent


@pytest.mark.asyncio
async def test_send_reply_telegram_api_error(monkeypatch):
    """Verify send_reply handles Telegram API rejection without marking report resolved."""
    await tdatabase.create_all_tdatabase_tables()
    report_id = "rep_err_403"
    user_chat_id = 111222

    await tdatabase.store_reports(report_id, "student_tester", "Issue", user_chat_id, None, None, 0)
    monkeypatch.setenv("BOT_TOKEN", "123456:ABC-DEF1234ghIkl-zyx57W2v1u123ew11")

    # Simulate Telegram API error (e.g., bot blocked by user)
    async def mock_post(self, url, **kwargs):
        resp = MagicMock()
        resp.status_code = 403
        resp.text = '{"ok": false, "description": "Forbidden: bot was blocked by the user"}'
        return resp

    monkeypatch.setattr(httpx.AsyncClient, "post", mock_post)

    res = await iare_mcp_server.send_reply(report_id, "Resolution")
    assert res["success"] is False
    assert res["status"] == "telegram_error"

    # Verify report status in DB remains 0 (unresolved)
    db_report = await tdatabase.load_reports(report_id)
    assert db_report[6] == 0


# ---------------------------------------------------------------------------
# Phase 4: End-to-End MCP Protocol Invocation
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_mcp_server_call_tool_e2e(monkeypatch):
    """Verify tools can be invoked via the native MCPServer.call_tool() protocol interface."""
    # Mock check_portal_status
    mock_resp = MagicMock()
    mock_resp.status_code = 200
    monkeypatch.setattr(httpx.AsyncClient, "get", AsyncMock(return_value=mock_resp))

    # Invoke check_portal_status via MCP protocol
    mcp_result = await iare_mcp_server.mcp.call_tool("check_portal_status", {})
    assert not mcp_result.is_error
    assert len(mcp_result.content) > 0
    # Content text is JSON string representation of the tool output
    data = json.loads(mcp_result.content[0].text.replace("'", '"'))
    assert data["online"] is True
    assert data["status_code"] == 200

    # Invoke get_system_health via MCP protocol
    health_result = await iare_mcp_server.mcp.call_tool("get_system_health", {})
    assert not health_result.is_error
    health_data = json.loads(health_result.content[0].text.replace("'", '"'))
    assert "cpu_percent" in health_data


# ---------------------------------------------------------------------------
# Phase 5: Announcement Tools
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_draft_announcement_validation():
    """Verify draft_announcement rejects empty text."""
    res = await iare_mcp_server.draft_announcement("")
    assert res["success"] is False
    assert res["status"] == "invalid_input"


@pytest.mark.asyncio
async def test_draft_announcement_formatting_and_preview(monkeypatch):
    """Verify draft_announcement formats dual-UI templates and sends preview to admins."""
    monkeypatch.setattr(managers_handler, "fetch_admin_chat_ids", AsyncMock(return_value=[12345]))
    monkeypatch.setattr(managers_handler, "fetch_maintainer_chat_ids", AsyncMock(return_value=[67890]))
    monkeypatch.setenv("BOT_TOKEN", "mock_bot_token_abc")

    preview_calls = []

    async def mock_post(self, url, json=None, **kwargs):
        preview_calls.append(json)
        resp = MagicMock()
        resp.status_code = 200
        return resp

    monkeypatch.setattr(httpx.AsyncClient, "post", mock_post)

    raw_text = "Portal maintenance tonight from 10 PM to 12 AM."
    res = await iare_mcp_server.draft_announcement(raw_text, send_preview=True)

    assert res["success"] is True
    assert "```ANNOUNCEMENT\nPortal maintenance" in res["formatted_updated_ui"]
    assert "**ANNOUNCEMENT**\n\nPortal maintenance" in res["formatted_traditional_ui"]
    assert res["preview_sent_to_managers"] is True
    assert res["manager_recipients_count"] == 2

    # Verify preview sent to both managers
    dispatched_cids = [c["chat_id"] for c in preview_calls]
    assert 12345 in dispatched_cids
    assert 67890 in dispatched_cids
    assert all("[ANNOUNCEMENT PREVIEW" in c["text"] for c in preview_calls)


@pytest.mark.asyncio
async def test_broadcast_announcement_validation():
    """Verify broadcast_announcement rejects empty text and invalid targets."""
    res_empty = await iare_mcp_server.broadcast_announcement("")
    assert res_empty["status"] == "error"
    assert "cannot be empty" in res_empty["reason"]

    res_target = await iare_mcp_server.broadcast_announcement("Test", target="invalid_scope")
    assert res_target["status"] == "error"
    assert "Invalid target" in res_target["reason"]


@pytest.mark.asyncio
async def test_broadcast_announcement_admins_target(monkeypatch):
    """Verify broadcast_announcement targeting 'admins' only sends to managers."""
    monkeypatch.setattr(managers_handler, "fetch_admin_chat_ids", AsyncMock(return_value=[101]))
    monkeypatch.setattr(managers_handler, "fetch_maintainer_chat_ids", AsyncMock(return_value=[202]))
    monkeypatch.setenv("BOT_TOKEN", "mock_bot_token_abc")

    sent_targets = []

    async def mock_post(self, url, json=None, **kwargs):
        sent_targets.append(json["chat_id"])
        resp = MagicMock()
        resp.status_code = 200
        return resp

    monkeypatch.setattr(httpx.AsyncClient, "post", mock_post)

    res = await iare_mcp_server.broadcast_announcement("Emergency Server Reboot", target="admins", reason="reboot")

    assert res["status"] == "completed"
    assert res["target"] == "admins"
    assert res["total_recipients"] == 2
    assert res["successful"] == 2
    assert res["failed"] == 0
    assert 101 in sent_targets
    assert 202 in sent_targets


@pytest.mark.asyncio
async def test_broadcast_announcement_all_target_with_ui_mode(monkeypatch):
    """Verify broadcast_announcement to 'all' respects individual user UI preferences."""
    await tdatabase.create_all_tdatabase_tables()
    await user_settings.create_user_settings_tables()

    # User 303 in sessions table (traditional UI)
    session_data = json.dumps({"username": "21951A0501"})
    await tdatabase.store_user_session(303, session_data, "21951A0501")
    await user_settings.set_user_default_settings(303)
    await user_settings.set_traditional_ui_true(303)  # 1 = traditional UI

    # User 404 in Postgres (updated UI default)
    monkeypatch.setattr(pgdatabase, "get_all_chat_ids", AsyncMock(return_value=[404]))
    monkeypatch.setattr(managers_handler, "fetch_admin_chat_ids", AsyncMock(return_value=[101]))
    monkeypatch.setattr(managers_handler, "fetch_maintainer_chat_ids", AsyncMock(return_value=[]))
    monkeypatch.setenv("BOT_TOKEN", "mock_bot_token_abc")

    messages_by_chat = {}

    async def mock_post(self, url, json=None, **kwargs):
        cid = json["chat_id"]
        messages_by_chat[cid] = json["text"]
        resp = MagicMock()
        resp.status_code = 200
        return resp

    monkeypatch.setattr(httpx.AsyncClient, "post", mock_post)

    res = await iare_mcp_server.broadcast_announcement("Portal back online!", target="all")

    assert res["status"] == "completed"
    assert res["successful"] >= 3

    # User 303 selected traditional UI -> bold HTML <b>ANNOUNCEMENT</b>
    assert "<b>ANNOUNCEMENT</b>" in messages_by_chat[303]

    # User 404 default UI -> code block <pre><code class="language-ANNOUNCEMENT">
    assert '<pre><code class="language-ANNOUNCEMENT">' in messages_by_chat[404]


@pytest.mark.asyncio
async def test_broadcast_announcement_floodwait_retry(monkeypatch):
    """Verify broadcast_announcement catches HTTP 429, sleeps, and retries successfully."""
    monkeypatch.setattr(managers_handler, "fetch_admin_chat_ids", AsyncMock(return_value=[999]))
    monkeypatch.setattr(managers_handler, "fetch_maintainer_chat_ids", AsyncMock(return_value=[]))
    monkeypatch.setenv("BOT_TOKEN", "mock_bot_token_abc")

    call_count = 0

    async def mock_post(self, url, json=None, **kwargs):
        nonlocal call_count
        call_count += 1
        resp = MagicMock()
        if call_count == 1:
            # First attempt: FloodWait 429
            resp.status_code = 429
            resp.json = MagicMock(return_value={"parameters": {"retry_after": 0.01}})
            return resp
        # Second attempt: Success 200
        resp.status_code = 200
        return resp

    monkeypatch.setattr(httpx.AsyncClient, "post", mock_post)

    res = await iare_mcp_server.broadcast_announcement("Test Rate Limit", target="admins")

    assert res["status"] == "completed"
    assert res["successful"] == 1
    assert call_count >= 2  # Proves retry happened after 429


@pytest.mark.asyncio
async def test_start_mcp_server_toggle(monkeypatch):
    """Verify start_mcp_server_if_enabled in main.py respects ENABLE_MCP_SERVER."""
    import main

    # 1. Disabled by default
    monkeypatch.delenv("ENABLE_MCP_SERVER", raising=False)
    proc_disabled = main.start_mcp_server_if_enabled()
    assert proc_disabled is None

    # 2. Disabled explicitly
    monkeypatch.setenv("ENABLE_MCP_SERVER", "false")
    proc_false = main.start_mcp_server_if_enabled()
    assert proc_false is None

    # 3. Enabled (mocking subprocess.Popen)
    monkeypatch.setenv("ENABLE_MCP_SERVER", "true")
    mock_popen = MagicMock(pid=99999, poll=MagicMock(return_value=None))
    monkeypatch.setattr(main.subprocess, "Popen", MagicMock(return_value=mock_popen))

    proc_enabled = main.start_mcp_server_if_enabled()
    assert proc_enabled is not None
    assert proc_enabled.pid == 99999

    # Cleanup shutdown test
    main.stop_mcp_server()
    assert main._MCP_PROCESS is None


# ---------------------------------------------------------------------------
# Phase 6: Password Protection & Authentication Tests
# ---------------------------------------------------------------------------

def test_mcp_auth_middleware_rejected_when_password_required():
    """Verify requests to SSE app without or with wrong password return 401 Unauthorized."""
    from starlette.testclient import TestClient

    app = iare_mcp_server.get_sse_app_with_auth(password="vault_secret_999")
    client = TestClient(app)

    # 1. No credentials
    r1 = client.get("/sse")
    assert r1.status_code == 401
    assert "Unauthorized" in r1.text

    # 2. Wrong query parameter
    r2 = client.get("/sse?password=wrong_pass")
    assert r2.status_code == 401

    # 3. Wrong Bearer header
    r3 = client.get("/sse", headers={"Authorization": "Bearer wrong_token"})
    assert r3.status_code == 401

    # 4. Wrong X-MCP-Password header
    r4 = client.get("/sse", headers={"X-MCP-Password": "wrong_token"})
    assert r4.status_code == 401

    # 5. Unauthenticated health checks bypass auth
    for health_path in ("/", "/health", "/healthz", "/ping"):
        r_health = client.get(health_path)
        assert r_health.status_code == 200
        assert r_health.json()["status"] == "healthy"


def test_mcp_auth_middleware_accepted_when_password_valid():
    """Verify requests with valid password pass the authentication middleware."""
    from starlette.testclient import TestClient

    app = iare_mcp_server.get_sse_app_with_auth(password="vault_secret_999")
    client = TestClient(app)

    # 1. Valid via Bearer token (post to messages router)
    r1 = client.post("/messages?session_id=s1", headers={"Authorization": "Bearer vault_secret_999"}, json={"test": 1})
    assert r1.status_code != 401  # Passes auth middleware

    # 2. Valid via X-MCP-Password header
    r2 = client.post("/messages?session_id=s1", headers={"X-MCP-Password": "vault_secret_999"}, json={"test": 1})
    assert r2.status_code != 401

    # 3. Valid via query string ?password=
    r3 = client.post("/messages?session_id=s1&password=vault_secret_999", json={"test": 1})
    assert r3.status_code != 401


def test_mcp_auth_middleware_disabled_when_no_password():
    """Verify open access when MCP_PASSWORD is not set."""
    from starlette.testclient import TestClient

    app = iare_mcp_server.get_sse_app_with_auth(password=None)
    client = TestClient(app)

    # Without any password, request reaches the handler and does not return 401
    r = client.post("/messages?session_id=s1", json={"test": 1})
    assert r.status_code != 401

    # Healthcheck routes still return 200 OK even when MCP_PASSWORD is not set
    for health_path in ("/", "/health", "/healthz", "/ping"):
        r_health = client.get(health_path)
        assert r_health.status_code == 200
        assert r_health.json()["status"] == "healthy"


def test_dynamic_port_resolution(monkeypatch):
    """Verify that port resolution prioritizes MCP_PORT, falls back to PORT, and defaults to 8000."""
    from unittest.mock import patch

    captured_ports = []

    def fake_config(app, host, port, log_level):
        captured_ports.append(port)
        return MagicMock()

    # Case 1: Default when neither is set -> 8000
    monkeypatch.delenv("MCP_PORT", raising=False)
    monkeypatch.delenv("PORT", raising=False)
    monkeypatch.setenv("MCP_TRANSPORT", "sse")

    with patch("uvicorn.Config", side_effect=fake_config), \
         patch("uvicorn.Server", return_value=MagicMock()), \
         patch("anyio.run"):
        iare_mcp_server.main()
    assert captured_ports[-1] == 8000

    # Case 2: Standard hosting PORT set (e.g. Coolify / Heroku) -> 3000
    monkeypatch.setenv("PORT", "3000")
    with patch("uvicorn.Config", side_effect=fake_config), \
         patch("uvicorn.Server", return_value=MagicMock()), \
         patch("anyio.run"):
        iare_mcp_server.main()
    assert captured_ports[-1] == 3000

    # Case 3: Specific MCP_PORT takes precedence over PORT -> 9090
    monkeypatch.setenv("MCP_PORT", "9090")
    with patch("uvicorn.Config", side_effect=fake_config), \
         patch("uvicorn.Server", return_value=MagicMock()), \
         patch("anyio.run"):
        iare_mcp_server.main()
    assert captured_ports[-1] == 9090


@pytest.mark.asyncio
async def test_single_user_targeting_draft_and_broadcast(monkeypatch):
    """Verify draft_announcement and broadcast_announcement target only recipient_chat_id when set."""
    monkeypatch.setattr(managers_handler, "fetch_admin_chat_ids", AsyncMock(return_value=[111, 222]))
    monkeypatch.setattr(managers_handler, "fetch_maintainer_chat_ids", AsyncMock(return_value=[333]))
    monkeypatch.setenv("BOT_TOKEN", "mock_bot_token_abc")

    sent_to = []

    async def mock_post(self, url, json=None, **kwargs):
        sent_to.append(json["chat_id"])
        resp = MagicMock()
        resp.status_code = 200
        return resp

    monkeypatch.setattr(httpx.AsyncClient, "post", mock_post)

    # 1. draft_announcement with recipient_chat_id sends preview only to that ID
    draft_res = await iare_mcp_server.draft_announcement(
        "Single test preview", send_preview=True, recipient_chat_id=987654
    )
    assert draft_res["success"] is True
    assert draft_res["recipient_chat_id"] == 987654
    assert draft_res["manager_recipients_count"] == 1
    assert sent_to == [987654]

    # 2. broadcast_announcement with target='single' requires recipient_chat_id
    err_res = await iare_mcp_server.broadcast_announcement("Hello", target="single")
    assert err_res["status"] == "error"

    # 3. broadcast_announcement with recipient_chat_id sends only to that ID
    sent_to.clear()
    bcast_res = await iare_mcp_server.broadcast_announcement(
        "Single test message", target="single", recipient_chat_id=987654
    )
    assert bcast_res["status"] == "completed"
    assert bcast_res["target"] == "single"
    assert bcast_res["total_recipients"] == 1
    assert bcast_res["successful"] == 1
    assert sent_to == [987654]


@pytest.mark.asyncio
async def test_telegram_markdown_parse_fallback_across_tools(monkeypatch):
    """Verify send_reply, draft_announcement, and broadcast_announcement retry as plain text on Telegram 400 parse errors."""
    await tdatabase.create_all_tdatabase_tables()
    report_id = "rep_md_fallback"
    await tdatabase.store_reports(report_id, "22951A0501", "Issue", 123456, None, None, 0)
    monkeypatch.setenv("BOT_TOKEN", "mock_bot_token_abc")

    payloads = []

    async def mock_post(self, url, json=None, **kwargs):
        payloads.append(json)
        resp = MagicMock()
        if json and json.get("parse_mode") in ("Markdown", "HTML"):
            resp.status_code = 400
            resp.text = '{"ok":false,"error_code":400,"description":"Bad Request: can\'t parse entities"}'
            return resp
        resp.status_code = 200
        resp.text = '{"ok":true}'
        return resp

    monkeypatch.setattr(httpx.AsyncClient, "post", mock_post)

    # 1. send_reply with underscore succeeds via plain-text retry
    reply_res = await iare_mcp_server.send_reply(
        report_id, "Check bot_errors.log and send_reply status.", notify_managers=False
    )
    assert reply_res["success"] is True
    assert len(payloads) == 2
    assert payloads[0]["parse_mode"] == "HTML"
    assert "parse_mode" not in payloads[1]

    # 2. draft_announcement succeeds via plain-text retry and reports accurate counts
    payloads.clear()
    draft_res = await iare_mcp_server.draft_announcement(
        "Preview with send_reply and bot_errors.log", send_preview=True, recipient_chat_id=123456
    )
    assert draft_res["preview_sent_to_managers"] is True
    assert draft_res["preview_sent_count"] == 1
    assert draft_res["preview_failed_count"] == 0
    assert draft_res["preview_errors"] == []
    assert len(payloads) == 2
    assert payloads[0]["parse_mode"] == "HTML"
    assert "parse_mode" not in payloads[1]

    # 3. broadcast_announcement succeeds via plain-text retry
    payloads.clear()
    bcast_res = await iare_mcp_server.broadcast_announcement(
        "Update on lab_upload_info fix", target="single", recipient_chat_id=123456
    )
    assert bcast_res["successful"] == 1
    assert bcast_res["failed"] == 0
    assert len(payloads) == 2
    assert payloads[0]["parse_mode"] == "HTML"
    assert "parse_mode" not in payloads[1]


@pytest.mark.asyncio
async def test_draft_announcement_respects_user_ui_setting(monkeypatch):
    """Verify draft_announcement formats preview according to recipient's Updated vs Traditional UI setting."""
    await user_settings.create_user_settings_tables()
    await user_settings.set_user_default_settings(1001)  # Updated UI (0)
    await user_settings.set_user_default_settings(1002)
    await user_settings.set_traditional_ui_true(1002)  # Traditional UI (1)
    monkeypatch.setenv("BOT_TOKEN", "mock_bot_token_abc")

    sent_payloads = {}

    async def mock_post(self, url, json=None, **kwargs):
        sent_payloads[json["chat_id"]] = json
        resp = MagicMock()
        resp.status_code = 200
        return resp

    monkeypatch.setattr(httpx.AsyncClient, "post", mock_post)

    res_updated = await iare_mcp_server.draft_announcement("UI test", send_preview=True, recipient_chat_id=1001)
    assert res_updated["preview_sent_count"] == 1
    assert '<pre><code class="language-ANNOUNCEMENT">UI test</code></pre>' in sent_payloads[1001]["text"]
    assert sent_payloads[1001]["parse_mode"] == "HTML"

    res_trad = await iare_mcp_server.draft_announcement("UI test", send_preview=True, recipient_chat_id=1002)
    assert res_trad["preview_sent_count"] == 1
    assert "<b>ANNOUNCEMENT</b>\n\nUI test" in sent_payloads[1002]["text"]
    assert sent_payloads[1002]["parse_mode"] == "HTML"


@pytest.mark.asyncio
async def test_broadcast_announcement_username_pattern_filtering(monkeypatch):
    """Verify broadcast_announcement can filter recipients by roll-number prefix/pattern and supports dry_run."""
    await tdatabase.create_all_tdatabase_tables()
    await user_settings.create_user_settings_tables()
    await tdatabase.store_credentials_in_database(2001, "23951A0501", "pw1")
    await tdatabase.store_credentials_in_database(2002, "23955a0404", "pw2")
    await tdatabase.store_credentials_in_database(2003, "22951a66j9", "pw3")
    monkeypatch.setattr(pgdatabase, "connect_pg_database", AsyncMock(side_effect=Exception("PG offline")))
    monkeypatch.setenv("BOT_TOKEN", "mock_bot_token_abc")

    sent_to = []

    async def mock_post(self, url, json=None, **kwargs):
        sent_to.append(json["chat_id"])
        resp = MagicMock()
        resp.status_code = 200
        return resp

    monkeypatch.setattr(httpx.AsyncClient, "post", mock_post)

    # Dry run matches only 23951a and 23955a (not 22951a)
    dry = await iare_mcp_server.broadcast_announcement(
        "Batch notice", target="pattern", username_pattern="23951a, 23955a", dry_run=True
    )
    assert dry["status"] == "dry_run"
    assert dry["matched_recipients"] == 2
    assert sent_to == []

    # Actual send targets only 2001 and 2002
    res = await iare_mcp_server.broadcast_announcement(
        "Batch notice", target="pattern", username_pattern="23951a, 23955a"
    )
    assert res["status"] == "completed"
    assert res["target"] == "pattern"
    assert res["total_recipients"] == 2
    assert res["successful"] == 2
    assert sorted(sent_to) == [2001, 2002]


@pytest.mark.asyncio
async def test_mcp_scheduled_and_update_announcement_tools(monkeypatch):
    """Verify schedule, list, edit, cancel, and post-update announcement MCP tools."""
    await tdatabase.create_all_tdatabase_tables()
    monkeypatch.setattr(pgdatabase, "store_scheduled_announcement", AsyncMock(return_value=True))
    monkeypatch.setattr(pgdatabase, "set_update_announcement", AsyncMock(return_value=True))
    monkeypatch.setattr(pgdatabase, "deactivate_update_announcements", AsyncMock(return_value=True))

    # 1. Schedule announcement
    sched = await iare_mcp_server.schedule_announcement(
        announcement_text="Maintenance at 11 PM",
        scheduled_at="2099-05-01 23:00",
        target="pattern",
        username_pattern="23951a",
    )
    assert sched["success"] is True
    sid = sched["schedule_id"]
    assert sched["scheduled_at_ist"] == "2099-05-01 23:00:00"

    # 2. List pending
    listed = await iare_mcp_server.list_scheduled_announcements(status="pending")
    assert any(item["schedule_id"] == sid for item in listed)

    # 3. Edit time, target, and text
    edited = await iare_mcp_server.edit_scheduled_announcement(
        schedule_id=sid,
        announcement_text="Maintenance moved to 11:30 PM",
        scheduled_at="2099-05-01 23:30",
        target="admins",
    )
    assert edited["success"] is True
    assert edited["announcement"]["scheduled_at"] == "2099-05-01 23:30:00"
    assert edited["announcement"]["target"] == "admins"
    assert edited["announcement"]["username_pattern"] is None

    # 4. Cancel scheduled
    cancelled = await iare_mcp_server.cancel_scheduled_announcement(sid)
    assert cancelled["success"] is True
    assert cancelled["status"] == "cancelled"

    # 5. Post-update announcement set & status & clear
    upd = await iare_mcp_server.set_update_announcement("Added scheduled announcements!", active=True)
    assert upd["success"] is True
    assert upd["active"] is True
    await tdatabase.mark_update_announcement_seen(upd["update_id"], 12345)

    status = await iare_mcp_server.get_update_announcement_status()
    assert status["active"] is True
    assert status["seen_count"] == 1

    cleared = await iare_mcp_server.set_update_announcement(active=False)
    assert cleared["success"] is True
    assert cleared["active"] is False


@pytest.mark.asyncio
async def test_send_reply_respects_user_and_manager_ui_preferences(monkeypatch):
    """Verify MCP send_reply formats student reply and manager notices according to each recipient's UI setting."""
    await tdatabase.create_all_tdatabase_tables()
    await user_settings.create_user_settings_tables()

    # Student 4001 -> Updated UI (0); Manager 5001 -> Traditional UI (1); Manager 5002 -> Updated UI (0)
    await user_settings.set_user_default_settings(4001)
    await user_settings.set_user_default_settings(5001)
    await user_settings.set_traditional_ui_true(5001)
    await user_settings.set_user_default_settings(5002)

    report_id = "rep_ui_test"
    await tdatabase.store_reports(report_id, "22951A0501", "Help", 4001, None, None, 0)
    monkeypatch.setenv("BOT_TOKEN", "mock_bot_token_abc")
    monkeypatch.setattr(managers_handler, "fetch_admin_chat_ids", AsyncMock(return_value=[5001, 5002]))
    monkeypatch.setattr(managers_handler, "fetch_maintainer_chat_ids", AsyncMock(return_value=[]))

    sent = {}

    async def mock_post(self, url, json=None, **kwargs):
        sent[json["chat_id"]] = json
        resp = MagicMock()
        resp.status_code = 200
        return resp

    monkeypatch.setattr(httpx.AsyncClient, "post", mock_post)

    res = await iare_mcp_server.send_reply(report_id, "Portal is back online.")
    assert res["success"] is True

    # Student 4001 (Updated UI) gets <pre><code ...>
    assert '<pre><code class="language-REPORT_RESOLUTION">' in sent[4001]["text"]
    assert sent[4001]["parse_mode"] == "HTML"

    # Manager 5001 (Traditional UI) gets bold <b>AUTO RESOLVED REPORT</b>
    assert "<b>AUTO RESOLVED REPORT</b>" in sent[5001]["text"]
    # Manager 5002 (Updated UI) gets <pre><code ...>
    assert '<pre><code class="language-AUTO_RESOLVED_REPORT">' in sent[5002]["text"]


@pytest.mark.asyncio
async def test_draft_announcement_reports_failed_delivery_accurately(monkeypatch):
    """Verify draft_announcement sets preview_sent_to_managers=False when Telegram returns non-200."""
    monkeypatch.setenv("BOT_TOKEN", "mock_bot_token_abc")

    async def mock_post(self, url, json=None, **kwargs):
        resp = MagicMock()
        resp.status_code = 403
        resp.text = '{"ok":false,"error_code":403,"description":"Forbidden: bot was blocked"}'
        return resp

    monkeypatch.setattr(httpx.AsyncClient, "post", mock_post)

    res = await iare_mcp_server.draft_announcement(
        "Blocked test", send_preview=True, recipient_chat_id=999999
    )
    assert res["preview_sent_to_managers"] is False
    assert res["preview_sent_count"] == 0
    assert res["preview_failed_count"] == 1
    assert len(res["preview_errors"]) == 1


@pytest.mark.asyncio
async def test_autofix_trigger_and_poll_endpoints(monkeypatch):
    """Verify /autofix/trigger and /autofix/poll require auth and coordinate jobs cleanly."""
    iare_mcp_server._AUTOFIX_STATE["pending_job"] = None
    iare_mcp_server._AUTOFIX_STATE["last_poller_seen"] = 0.0
    iare_mcp_server._AUTOFIX_STATE["poller_running"] = False

    app = iare_mcp_server.get_sse_app_with_auth(password="secret123")
    transport = httpx.ASGITransport(app=app)
    headers = {"Authorization": "Bearer secret123"}

    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        assert (await client.post("/autofix/trigger", json={"reason": "test"})).status_code == 401
        assert (await client.get("/autofix/poll")).status_code == 401

        # Poller checks in first -> marks PC online
        r_poll1 = await client.get("/autofix/poll?running=0", headers=headers)
        assert r_poll1.status_code == 200
        assert r_poll1.json()["job"] is None

        # Trigger queues job and reports pc_online=True
        r_trig = await client.post(
            "/autofix/trigger",
            headers=headers,
            json={"reason": "Test error", "requested_by": "@admin"},
        )
        assert r_trig.status_code == 200
        assert r_trig.json() == {"status": "queued", "pc_online": True}

        # Duplicate trigger before poll returns already_running
        r_dup = await client.post("/autofix/trigger", headers=headers, json={})
        assert r_dup.json()["status"] == "already_running"

        # Poller picks up job
        r_poll2 = await client.get("/autofix/poll?running=0", headers=headers)
        assert r_poll2.status_code == 200
        job = r_poll2.json()["job"]
        assert job["reason"] == "Test error"
        assert job["requested_by"] == "@admin"


@pytest.mark.asyncio
async def test_issue_tracker_approval_and_daily_digest(monkeypatch):
    """Verify high-severity approval buttons and 9 PM IST daily digest delivery."""
    from datetime import datetime
    from pytz import timezone
    from METHODS import manager_operations

    await tdatabase.create_issue_tracker_tables()
    monkeypatch.setenv("BOT_TOKEN", "mock_bot_token_abc")
    monkeypatch.setattr(managers_handler, "fetch_admin_chat_ids", AsyncMock(return_value=[5001]))
    monkeypatch.setattr(managers_handler, "fetch_maintainer_chat_ids", AsyncMock(return_value=[5002]))
    monkeypatch.setattr(pgdatabase, "upsert_tracked_issue", AsyncMock(return_value=True))
    monkeypatch.setattr(pgdatabase, "fetch_undigested_fixed_issues", AsyncMock(return_value=[]))
    monkeypatch.setattr(pgdatabase, "mark_issues_digested", AsyncMock(return_value=True))
    monkeypatch.setattr(pgdatabase, "get_bot_metadata", AsyncMock(return_value=None))
    monkeypatch.setattr(pgdatabase, "set_bot_metadata", AsyncMock(return_value=True))

    sent_http = []

    async def mock_post(self, url, json=None, **kwargs):
        sent_http.append(json)
        resp = MagicMock()
        resp.status_code = 200
        return resp

    monkeypatch.setattr(httpx.AsyncClient, "post", mock_post)

    # 1. Request approval for high-severity issue
    res_app = await iare_mcp_server.request_admin_fix_approval(
        title="Critical auth bypass",
        root_cause="Missing check",
        proposed_fix="Add admin check",
        issue_id="iss_crit1",
    )
    assert res_app["success"] is True
    assert res_app["admins_notified"] == 1
    assert sent_http[0]["chat_id"] == 5001
    assert "reply_markup" in sent_http[0]

    # 2. Record a silent/medium fix and run 9 PM IST digest
    await iare_mcp_server.upsert_tracked_issue(
        title="Fixed get_sem_count recursion",
        severity="medium",
        status="fixed",
        issue_id="iss_med1",
        commit_hash="abc1234",
        proposed_fix="Added _retry=False guard",
    )

    mock_bot = MagicMock()
    mock_bot.send_message = AsyncMock()
    dt_9pm = timezone("Asia/Kolkata").localize(datetime(2026, 11, 30, 21, 5, 0))
    ran = await manager_operations.process_daily_fix_digest(mock_bot, now_dt=dt_9pm)
    assert ran is True
    assert mock_bot.send_message.call_count == 2  # admin 5001 + maintainer 5002
    assert any("[FOR ADMINS & MAINTAINERS ONLY]" in str(c.args[1]) for c in mock_bot.send_message.call_args_list)

    # 3. Running again on the same day should be a no-op
    ran_again = await manager_operations.process_daily_fix_digest(mock_bot, now_dt=dt_9pm)
    assert ran_again is False

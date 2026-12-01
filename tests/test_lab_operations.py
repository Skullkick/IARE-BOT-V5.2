import pytest
from unittest.mock import AsyncMock, MagicMock
from bs4 import BeautifulSoup
from METHODS import lab_operations
from DATABASE import user_settings, tdatabase

async def test_fetch_available_labs_missing_delimiter_handled(mock_bot, mock_message, monkeypatch):
    """Verify options missing ' - ' separator are parsed gracefully without IndexError."""
    chat_id = mock_message.chat.id
    await user_settings.create_user_settings_tables()
    await tdatabase.create_all_tdatabase_tables()
    await tdatabase.store_user_session(chat_id, '{"username": "test", "cookies": {}}', "test")

    # HTML with an option that lacks ' - '
    html_without_hyphen = """
    <html>
    <body>
    <select id="ddlsub_code">
        <option value="">Select Lab</option>
        <option value="1">InvalidFormatWithoutHyphen</option>
    </select>
    </body>
    </html>
    """
    async def mock_fetch(url, cookies):
        return html_without_hyphen
    monkeypatch.setattr(lab_operations, "async_fetch_page", mock_fetch)

    res = await lab_operations.fetch_available_labs(mock_bot, mock_message)
    assert isinstance(res, dict)
    assert res == {"InvalidFormatWithoutHyphen": "1"}

async def test_get_week_details_empty_tr_defect():
    """DEFECT PROBE: table row without <td> raises unhandled IndexError in get_week_details."""
    html_with_empty_tr = """
    <table>
    <tr><th>Week</th><th>Name</th></tr>
    <tr><!-- empty row with no td --></tr>
    </table>
    """
    submitted_records = ({}, [])
    with pytest.raises(IndexError):
        await lab_operations.get_week_details(
            html_with_empty_tr,
            submitted_records,
            all_weeks_numbers_bool=True,
            submitted_weeks_bool=False,
            not_submitted_weeks_bool=False,
            can_delete_weeks_bool=False
        )

async def test_get_week_details_duplicate_entries():
    """Verify get_week_details handles weeks with multiple submissions."""
    html = """
    <table>
    <tr><th>Week</th></tr>
    <tr><td>Week 1</td></tr>
    <tr><td>Week 2</td></tr>
    <tr><td>Week 3</td></tr>
    </table>
    """
    # Week 1 has 2 submissions
    submitted_records = (
        {
            "1": [{"mark": 10}, {"mark": 8}],
            "2": [{"mark": 9}]
        },
        []
    )
    submitted_weeks = await lab_operations.get_week_details(
        html,
        submitted_records,
        all_weeks_numbers_bool=False,
        submitted_weeks_bool=True,
        not_submitted_weeks_bool=False,
        can_delete_weeks_bool=False
    )
    # Line 107-109 appends for each entry, resulting in [1, 1, 2] instead of deduplicated [1, 2]
    assert submitted_weeks == [1, 1, 2]

async def test_get_marks_by_week_exempted():
    """Verify exempted weeks return None for marks."""
    submitted_records = (
        {"1": [{"mark": 10}], "2": [{"mark": 8}]},
        [2]  # Week 2 is exempted
    )
    mark_1 = await lab_operations.get_marks_by_week(submitted_records, 1)
    mark_2 = await lab_operations.get_marks_by_week(submitted_records, 2)
    assert mark_1 == 10
    assert mark_2 is None

async def test_upload_lab_record_high_compression_prompt(mock_bot, mock_message, monkeypatch, tmp_path):
    """Verify that upload_lab_record pauses and sends a 3-button prompt when high compression occurs."""
    from METHODS import labs_handler, pdf_compressor
    chat_id = mock_message.chat.id

    async def mock_check_above_1mb(cid):
        return True

    async def mock_check_recieved(bot, cid):
        return True, False

    async def mock_compress(bot, cid):
        # Set metrics indicating high compression
        pdf_compressor._COMPRESSION_METRICS[str(cid)] = {
            "chat_id": cid,
            "tier_index": 3,
            "quality": 35,
            "max_dimension": 800,
            "grayscale": True,
            "initial_size": 10 * 1024 * 1024,
            "final_size": 800 * 1024,
            "is_high_compression": True,
        }
        return True

    async def mock_check_after(cid):
        return False, 0.8

    monkeypatch.setattr(labs_handler, "check_pdf_size_above_1mb", mock_check_above_1mb)
    monkeypatch.setattr(labs_handler, "check_recieved_pdf_file", mock_check_recieved)
    monkeypatch.setattr(labs_handler, "check_pdf_size_after_compression", mock_check_after)
    monkeypatch.setattr(pdf_compressor, "compress_pdf", mock_compress)

    # Call upload_lab_record
    await lab_operations.upload_lab_record(
        mock_bot,
        mock_message,
        title="Test Title",
        subject_code="CS101",
        week_no=1,
        bypass_confirmation=False,
    )

    # Assert that prompt message was sent with inline keyboard containing the 3 buttons
    assert mock_bot.send_message.call_count >= 2
    last_call = mock_bot.send_message.call_args
    assert "High Compression Notice" in last_call[0][1]
    reply_markup = last_call[1]["reply_markup"]
    callbacks = [btn.callback_data for row in reply_markup.inline_keyboard for btn in row]
    assert "confirm_lab_upload" in callbacks
    assert "resend_lab_pdf" in callbacks
    assert "cancel_complete_lab_operation" in callbacks
    assert len(reply_markup.inline_keyboard) == 2
    assert [btn.text for btn in reply_markup.inline_keyboard[0]] == ["Confirm", "Resend"]
    assert [btn.text for btn in reply_markup.inline_keyboard[1]] == ["Cancel"]

async def test_lab_confirmation_callbacks(mock_bot, monkeypatch):
    """Verify confirm_lab_upload, resend_lab_pdf, and cancel_complete_lab_operation callbacks."""
    from Buttons import buttons
    from METHODS import labs_handler, pdf_compressor
    from unittest.mock import AsyncMock, MagicMock

    chat_id = 777
    await tdatabase.create_all_tdatabase_tables()
    await tdatabase.store_lab_info(chat_id, "Exp 1", "SUB101", 1, get_title=True)
    await tdatabase.store_pdf_status(chat_id, 0)
    pdf_compressor._COMPRESSION_METRICS[str(chat_id)] = {"is_high_compression": True}

    mock_cb = MagicMock()
    mock_cb.message = MagicMock()
    mock_cb.message.chat.id = chat_id
    mock_cb.message.delete = AsyncMock()
    mock_cb.answer = AsyncMock()
    mock_cb.edit_message_text = AsyncMock()

    # 1. Test resend_lab_pdf callback
    mock_cb.data = "resend_lab_pdf"
    await buttons.callback_function(mock_bot, mock_cb)
    status = await tdatabase.fetch_pdf_status(chat_id)
    assert int(status) == 1  # Re-armed for new PDF intake
    assert pdf_compressor.get_compression_metrics(chat_id) == {}  # Metrics cleared
    assert mock_cb.edit_message_text.called

    # 2. Test cancel_complete_lab_operation callback
    mock_cb.data = "cancel_complete_lab_operation"
    await buttons.callback_function(mock_bot, mock_cb)
    info = await tdatabase.fetch_required_lab_info(chat_id)
    assert info is None  # Entire row wiped
    status = await tdatabase.fetch_pdf_status(chat_id)
    assert status is None  # Status cleared
    assert mock_cb.edit_message_text.called


async def test_download_pdf_under_100mb_accepted(mock_bot, mock_message, monkeypatch):
    """Verify that a 50MB PDF is accepted under the new 100MB limit."""
    from METHODS import labs_handler
    chat_id = mock_message.chat.id
    await tdatabase.create_all_tdatabase_tables()
    await user_settings.create_user_settings_tables()
    await tdatabase.store_pdf_status(chat_id, 1)

    mock_doc = MagicMock()
    mock_doc.mime_type = "application/pdf"
    mock_message.document = mock_doc
    mock_message.download = AsyncMock()

    # 50 MB file check
    monkeypatch.setattr(labs_handler, "check_pdf_size", AsyncMock(return_value=(False, 50.0)))
    init_called = False

    async def mock_init(bot, msg):
        nonlocal init_called
        init_called = True

    monkeypatch.setattr(labs_handler, "initialize_lab_upload", mock_init)

    await labs_handler.download_pdf(mock_bot, mock_message, pdf_compress_scrape=False)
    assert init_called is True
    # Verify PDF status cleared
    status = await tdatabase.fetch_pdf_status(chat_id)
    assert status is None


async def test_download_pdf_above_100mb_rejected(mock_bot, mock_message, monkeypatch):
    """Verify that a 105MB PDF exceeds the 100MB limit and is rejected/deleted."""
    from METHODS import labs_handler
    chat_id = mock_message.chat.id
    await tdatabase.create_all_tdatabase_tables()
    await user_settings.create_user_settings_tables()
    await tdatabase.store_pdf_status(chat_id, 1)

    mock_doc = MagicMock()
    mock_doc.mime_type = "application/pdf"
    mock_message.document = mock_doc
    mock_message.download = AsyncMock()

    # 105 MB file check
    monkeypatch.setattr(labs_handler, "check_pdf_size", AsyncMock(return_value=(True, 105.0)))
    removed_called = False

    async def mock_remove(bot, cid):
        nonlocal removed_called
        removed_called = True
        return True

    monkeypatch.setattr(labs_handler, "remove_pdf_file", mock_remove)

    await labs_handler.download_pdf(mock_bot, mock_message, pdf_compress_scrape=False)
    assert removed_called is True
    # Last edit_message_text contains the rejection notice mentioning 100MB
    last_edit = mock_bot.edit_message_text.call_args[0][2]
    assert "100MB" in last_edit
    assert "105.0 MB" in last_edit


async def test_upload_lab_record_always_deletes_files_on_success(mock_bot, mock_message, monkeypatch):
    """Verify that when upload completes successfully, all user PDFs are purged immediately."""
    import os
    from METHODS import lab_operations, labs_handler
    chat_id = mock_message.chat.id

    await tdatabase.create_all_tdatabase_tables()
    import json
    await tdatabase.store_user_session(chat_id, json.dumps({"username": "22951A0501"}), user_id=12345)

    pdf_dir = os.path.abspath("pdfs")
    os.makedirs(pdf_dir, exist_ok=True)
    raw_file = os.path.join(pdf_dir, f"C-{chat_id}.pdf")
    with open(raw_file, "wb") as f:
        f.write(b"%PDF-1.4 dummy raw content")

    monkeypatch.setattr(lab_operations, "user_lab_data", AsyncMock(return_value={"user": "data"}))
    monkeypatch.setattr(lab_operations, "fetch_available_labs", AsyncMock(return_value={"Python Lab": "CS101"}))
    monkeypatch.setattr(lab_operations, "get_subject_name", AsyncMock(return_value="Python Lab"))
    monkeypatch.setattr(lab_operations, "get_upload_details", AsyncMock(return_value={}))
    monkeypatch.setattr(lab_operations, "upload_pdf", AsyncMock(return_value={"status": "success", "msg": "Uploaded successfully"}))
    monkeypatch.setattr(lab_operations.buttons, "start_user_buttons", AsyncMock())

    await lab_operations.upload_lab_record(
        mock_bot,
        mock_message,
        title="Test Experiment",
        subject_code="CS101",
        week_no="1",
        bypass_confirmation=True,
    )

    # Assert raw file, compressed file, and renamed file are all purged
    assert not os.path.exists(raw_file)
    assert not os.path.exists(os.path.join(pdf_dir, f"C-{chat_id}-comp.pdf"))
    assert not os.path.exists(os.path.join(pdf_dir, "22951A0501_week1.pdf"))


async def test_upload_lab_record_always_deletes_files_on_failure(mock_bot, mock_message, monkeypatch):
    """Verify that if upload raises an unexpected network exception, files are still deleted in finally block."""
    import os
    from METHODS import lab_operations, labs_handler
    chat_id = mock_message.chat.id

    await tdatabase.create_all_tdatabase_tables()
    await user_settings.create_user_settings_tables()
    import json
    await tdatabase.store_user_session(chat_id, json.dumps({"username": "22951A0501"}), user_id=12345)

    pdf_dir = os.path.abspath("pdfs")
    os.makedirs(pdf_dir, exist_ok=True)
    raw_file = os.path.join(pdf_dir, f"C-{chat_id}.pdf")
    with open(raw_file, "wb") as f:
        f.write(b"%PDF-1.4 dummy raw content")

    monkeypatch.setattr(lab_operations, "user_lab_data", AsyncMock(return_value={"user": "data"}))
    monkeypatch.setattr(lab_operations, "fetch_available_labs", AsyncMock(return_value={"Python Lab": "CS101"}))
    monkeypatch.setattr(lab_operations, "get_subject_name", AsyncMock(return_value="Python Lab"))
    monkeypatch.setattr(lab_operations, "get_upload_details", AsyncMock(return_value={}))
    # Simulate network crash during upload
    monkeypatch.setattr(lab_operations, "upload_pdf", AsyncMock(side_effect=RuntimeError("Portal network unreachable")))
    monkeypatch.setattr(lab_operations.buttons, "start_user_buttons", AsyncMock())

    await lab_operations.upload_lab_record(
        mock_bot,
        mock_message,
        title="Test Experiment",
        subject_code="CS101",
        week_no="1",
        bypass_confirmation=True,
    )

    # Must be deleted despite runtime crash
    assert not os.path.exists(raw_file)
    assert not os.path.exists(os.path.join(pdf_dir, f"C-{chat_id}-comp.pdf"))
    assert not os.path.exists(os.path.join(pdf_dir, "22951A0501_week1.pdf"))


def test_cleanup_stale_pdfs_older_than_30_minutes():
    """Verify cleanup_stale_pdfs purges files older than 30 mins (1800s) and keeps fresh files."""
    import os
    import time
    from METHODS import labs_handler

    pdf_dir = os.path.abspath("pdfs")
    os.makedirs(pdf_dir, exist_ok=True)
    stale_file = os.path.join(pdf_dir, "stale_test.pdf")
    fresh_file = os.path.join(pdf_dir, "fresh_test.pdf")

    with open(stale_file, "wb") as f:
        f.write(b"%PDF-stale")
    with open(fresh_file, "wb") as f:
        f.write(b"%PDF-fresh")

    now = time.time()
    # Stale: 35 minutes ago (2100 seconds)
    os.utime(stale_file, (now - 2100, now - 2100))
    # Fresh: 5 minutes ago (300 seconds)
    os.utime(fresh_file, (now - 300, now - 300))

    purged = labs_handler.cleanup_stale_pdfs(max_age_seconds=1800)

    assert purged >= 1
    assert not os.path.exists(stale_file)
    assert os.path.exists(fresh_file)

    # Cleanup fresh file
    if os.path.exists(fresh_file):
        os.remove(fresh_file)


async def test_cancel_command_deletes_all_user_pdfs(mock_bot, mock_message):
    """Verify /cancel command purges user files from pdfs directory."""
    import main
    import os
    chat_id = mock_message.chat.id
    pdf_dir = os.path.abspath("pdfs")
    os.makedirs(pdf_dir, exist_ok=True)

    dummy_pdf = os.path.join(pdf_dir, f"C-{chat_id}.pdf")
    with open(dummy_pdf, "wb") as f:
        f.write(b"%PDF-dummy")

    await main._cancel_command(mock_bot, mock_message)

    assert not os.path.exists(dummy_pdf)
    assert mock_bot.send_message.called


async def test_user_lab_data_returns_details_after_silent_relogin(mock_bot, monkeypatch):
    """Verify user_lab_data returns parsed dict after silent re-login instead of None."""
    import json
    chat_id = 551122
    await tdatabase.create_all_tdatabase_tables()
    await user_settings.create_user_settings_tables()
    await tdatabase.store_user_session(chat_id, json.dumps({"username": "22951A0501", "cookies": {"PHPSESSID": "old"}}), "22951A0501")
    await tdatabase.store_credentials_in_database(chat_id, "22951A0501", "secret")

    login_html = "<title>Samvidha - Campus Management Portal - IARE</title>"
    lab_html = """
    <input id="ay" value="2026-27" />
    <input id="rollno" value="22951A0501" />
    <input id="current_sem" value="5" />
    <input id="lab_batch_no" value="B1" />
    <input id="dept_id" value="05" />
    <input id="sec" value="A" />
    """
    calls = {"count": 0}

    async def fake_fetch(url, cookies):
        calls["count"] += 1
        return login_html if calls["count"] == 1 else lab_html

    monkeypatch.setattr(lab_operations, "async_fetch_page", fake_fetch)
    monkeypatch.setattr(lab_operations.operations, "silent_logout_user_if_logged_out", AsyncMock())

    details = await lab_operations.user_lab_data(mock_bot, chat_id)
    assert isinstance(details, dict)
    assert details["ay"] == "2026-27"
    assert details["roll_no"] == "22951A0501"


async def test_upload_pdf_handles_none_user_details(mock_bot, mock_message):
    """Verify upload_pdf returns structured error instead of TypeError when user_details is None."""
    res = await lab_operations.upload_pdf(mock_bot, mock_message, "CS101", None, {"week_no": 1})
    assert isinstance(res, dict)
    assert res["status"] == "error"


async def test_lab_record_subject_handles_none_labs(mock_bot, monkeypatch):
    """Verify lab_record_subject callback handles None from fetch_available_labs without AttributeError."""
    from Buttons import buttons
    await user_settings.create_user_settings_tables()

    mock_cb = MagicMock()
    mock_cb.data = "lab_record_subject"
    mock_cb.message = MagicMock()
    mock_cb.message.chat.id = 889900
    mock_cb.answer = AsyncMock()
    mock_cb.edit_message_text = AsyncMock()

    monkeypatch.setattr(lab_operations, "fetch_available_labs", AsyncMock(return_value=None))

    await buttons.callback_function(mock_bot, mock_cb)
    mock_cb.edit_message_text.assert_awaited_once()


async def test_fetch_available_labs_submission_date_over_notice(mock_bot, mock_message, monkeypatch, caplog):
    """Verify fetch_available_labs detects 'Last Submission Date Over' alert, logs INFO, and returns _notice."""
    await user_settings.create_user_settings_tables()
    await tdatabase.create_all_tdatabase_tables()
    await tdatabase.store_user_session(mock_message.chat.id, '{"username": "22951A0501", "cookies": {"JSESSIONID": "abc"}}', "22951A0501")

    html = (
        "<html><head><title>IARE - Lab Record - Student</title></head>"
        "<body><div class='content-wrapper'>Lab Record Home Lab Record Alert! "
        "Last Submission Date Over Contact Dean Academics/HOD</div></body></html>"
    )
    monkeypatch.setattr(lab_operations, "async_fetch_page", AsyncMock(return_value=html))

    with caplog.at_level("INFO", logger="METHODS.lab_operations"):
        res = await lab_operations.fetch_available_labs(mock_bot, mock_message)

    assert res == {"_notice": "Last Submission Date Over. Contact Dean Academics / HOD."}
    assert not any(r.levelname == "ERROR" for r in caplog.records)
    assert any("Lab submission deadline over" in r.message for r in caplog.records)


async def test_lab_record_subject_surfaces_notice(mock_bot, monkeypatch):
    """Verify lab_record_subject callback surfaces _notice instead of generic /login error."""
    from Buttons import buttons
    await user_settings.create_user_settings_tables()

    mock_cb = MagicMock()
    mock_cb.data = "lab_record_subject"
    mock_cb.message = MagicMock()
    mock_cb.message.chat.id = 889901
    mock_cb.answer = AsyncMock()
    mock_cb.edit_message_text = AsyncMock()

    notice_msg = "Last Submission Date Over. Contact Dean Academics / HOD."
    monkeypatch.setattr(lab_operations, "fetch_available_labs", AsyncMock(return_value={"_notice": notice_msg}))

    await buttons.callback_function(mock_bot, mock_cb)
    mock_cb.edit_message_text.assert_awaited_once()
    sent_text = mock_cb.edit_message_text.call_args[0][0]
    assert "Last Submission Date Over" in sent_text




async def test_password_change_required_handled_globally(mock_bot, mock_message, monkeypatch):
    """Verify forced password-change interstitial is detected across operations and lab_operations."""
    from METHODS import operations, portal_client
    await user_settings.create_user_settings_tables()
    monkeypatch.setattr(tdatabase, "load_user_session", AsyncMock(return_value={"cookies": {"JSESSIONID": "x"}}))

    pw_html = "<html><body>You are only one step a way from your new password, change your password now.</body></html>"
    assert portal_client.is_password_change_required(pw_html) is True

    monkeypatch.setattr(lab_operations, "async_fetch_page", AsyncMock(return_value=pw_html))
    res = await lab_operations.fetch_available_labs(mock_bot, mock_message)
    assert res is None
    mock_bot.send_message.assert_awaited()
    sent_text = mock_bot.send_message.call_args.args[1]
    assert "PASSWORD CHANGE REQUIRED" in sent_text


async def test_fetch_available_labs_fee_payment_interstitial_notice(mock_bot, mock_message, monkeypatch, caplog):
    """Verify fetch_available_labs detects pending Fee Payment page, logs INFO, and returns _notice."""
    await user_settings.create_user_settings_tables()
    await tdatabase.create_all_tdatabase_tables()
    await tdatabase.store_user_session(mock_message.chat.id, '{"username": "25951A66E4", "cookies": {"JSESSIONID": "abc"}}', "25951A66E4")

    fee_html = (
        "<html><head><title>IARE - Lab Record - Student</title></head>"
        "<body><div class='content-wrapper'># Fee Type Track Id Payment Date Amount Pay/Print "
        "1 Tution Fee (25951A66E4) - 2026-27 extra days: 0 101000 Pay Now</div></body></html>"
    )
    monkeypatch.setattr(lab_operations, "async_fetch_page", AsyncMock(return_value=fee_html))

    with caplog.at_level("INFO", logger="METHODS.lab_operations"):
        res = await lab_operations.fetch_available_labs(mock_bot, mock_message)

    assert res == {
        "_notice": (
            "Pending fee payment detected on your Samvidha account. "
            "Please clear your pending fees on the Samvidha portal to access Lab Records."
        )
    }
    assert not any(r.levelname == "ERROR" for r in caplog.records)
    assert any("pending Fee Payment page" in r.message for r in caplog.records)

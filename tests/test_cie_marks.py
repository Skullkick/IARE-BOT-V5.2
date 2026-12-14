"""Tests for METHODS.operations.cie_marks NoneType and recursion guards."""

import pytest
from unittest.mock import AsyncMock, MagicMock, patch

from METHODS import operations


def _make_message(chat_id: int = 123456) -> MagicMock:
    msg = MagicMock()
    msg.chat.id = chat_id
    return msg


@pytest.mark.asyncio
async def test_cie_marks_returns_none_when_html_is_none():
    bot = AsyncMock()
    msg = _make_message()

    with patch("METHODS.operations.tdatabase.load_user_session", new_callable=AsyncMock, return_value={"cookies": {"PHPSESSID": "abc"}}), \
         patch("METHODS.operations.user_settings.fetch_ui_bool", new_callable=AsyncMock, return_value=(0,)), \
         patch("METHODS.operations.async_fetch_page", new_callable=AsyncMock, return_value=None):
        result = await operations.cie_marks(bot, msg, 0)

    assert result is None
    bot.send_message.assert_not_awaited()


@pytest.mark.asyncio
async def test_cie_marks_stops_after_single_retry_on_logged_out_html():
    bot = AsyncMock()
    msg = _make_message()
    login_html = "<html><head><title>Samvidha - Campus Management Portal - IARE</title></head></html>"

    with patch("METHODS.operations.tdatabase.load_user_session", new_callable=AsyncMock, return_value={"cookies": {"PHPSESSID": "abc"}}), \
         patch("METHODS.operations.user_settings.fetch_ui_bool", new_callable=AsyncMock, return_value=(0,)), \
         patch("METHODS.operations.async_fetch_page", new_callable=AsyncMock, return_value=login_html) as mock_fetch, \
         patch("METHODS.operations.handle_password_change_if_required", new_callable=AsyncMock, return_value=False), \
         patch("METHODS.operations.tdatabase.check_chat_id_in_database", new_callable=AsyncMock, return_value=True), \
         patch("METHODS.operations.silent_logout_user_if_logged_out", new_callable=AsyncMock) as mock_silent_logout, \
         patch("METHODS.operations.logout_user_if_logged_out", new_callable=AsyncMock) as mock_logout:
        result = await operations.cie_marks(bot, msg, 0)

    assert result is None
    assert mock_fetch.await_count == 2
    mock_silent_logout.assert_awaited_once_with(bot, 123456)
    mock_logout.assert_awaited_once_with(bot, 123456)


@pytest.mark.asyncio
async def test_cie_marks_succeeds_when_retry_returns_marks():
    bot = AsyncMock()
    msg = _make_message()
    login_html = "<html><head><title>Samvidha - Campus Management Portal - IARE</title></head></html>"
    cie_html = """
    <html><body>
      <table>
        <tr><td>1</td><td>CS101</td><td>Algorithms</td><td>8.5</td><td>10</td><td>9.0</td></tr>
      </table>
    </body></html>
    """

    with patch("METHODS.operations.tdatabase.load_user_session", new_callable=AsyncMock, return_value={"cookies": {"PHPSESSID": "abc"}}), \
         patch("METHODS.operations.user_settings.fetch_ui_bool", new_callable=AsyncMock, return_value=(0,)), \
         patch("METHODS.operations.async_fetch_page", new_callable=AsyncMock, side_effect=[login_html, cie_html]), \
         patch("METHODS.operations.handle_password_change_if_required", new_callable=AsyncMock, return_value=False), \
         patch("METHODS.operations.tdatabase.check_chat_id_in_database", new_callable=AsyncMock, return_value=True), \
         patch("METHODS.operations.silent_logout_user_if_logged_out", new_callable=AsyncMock) as mock_silent_logout, \
         patch("METHODS.operations.logout_user_if_logged_out", new_callable=AsyncMock) as mock_logout, \
         patch("METHODS.operations.buttons.start_student_profile_buttons", new_callable=AsyncMock) as mock_buttons:
        await operations.cie_marks(bot, msg, 0)

    mock_silent_logout.assert_awaited_once_with(bot, 123456)
    mock_logout.assert_not_awaited()
    assert bot.send_message.await_count == 3
    sent_texts = [call.args[1] for call in bot.send_message.await_args_list]
    assert "Algorithms" in sent_texts[0]
    assert "8.5" in sent_texts[0]
    assert "9.0" in sent_texts[1]
    assert "17.5" in sent_texts[2]
    mock_buttons.assert_awaited_once_with(msg)

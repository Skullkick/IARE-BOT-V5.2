"""Tests for METHODS.operations.profile_details NoneType and recursion guards."""

import pytest
from unittest.mock import AsyncMock, MagicMock, patch

from METHODS import operations


def _make_message(chat_id: int = 123456) -> MagicMock:
    msg = MagicMock()
    msg.chat.id = chat_id
    return msg


@pytest.mark.asyncio
async def test_profile_details_returns_none_when_session_missing():
    bot = AsyncMock()
    msg = _make_message()

    with patch("METHODS.operations.user_settings.fetch_ui_bool", new_callable=AsyncMock, return_value=(0,)), \
         patch("METHODS.operations._ensure_session_data", new_callable=AsyncMock, return_value=None), \
         patch("METHODS.operations.async_fetch_page", new_callable=AsyncMock) as mock_fetch:
        result = await operations.profile_details(bot, msg)

    assert result is None
    mock_fetch.assert_not_awaited()


@pytest.mark.asyncio
async def test_profile_details_returns_none_when_html_is_none():
    bot = AsyncMock()
    msg = _make_message()

    with patch("METHODS.operations.user_settings.fetch_ui_bool", new_callable=AsyncMock, return_value=(0,)), \
         patch("METHODS.operations._ensure_session_data", new_callable=AsyncMock, return_value={"cookies": {"PHPSESSID": "abc"}}), \
         patch("METHODS.operations.async_fetch_page", new_callable=AsyncMock, return_value=None):
        result = await operations.profile_details(bot, msg)

    assert result is None


@pytest.mark.asyncio
async def test_profile_details_stops_after_single_retry_on_logged_out_html():
    bot = AsyncMock()
    msg = _make_message()
    login_html = "<html><head><title>Samvidha - Campus Management Portal - IARE</title></head></html>"

    with patch("METHODS.operations.user_settings.fetch_ui_bool", new_callable=AsyncMock, return_value=(0,)), \
         patch("METHODS.operations._ensure_session_data", new_callable=AsyncMock, return_value={"cookies": {"PHPSESSID": "abc"}}), \
         patch("METHODS.operations.async_fetch_page", new_callable=AsyncMock, return_value=login_html) as mock_fetch, \
         patch("METHODS.operations.handle_password_change_if_required", new_callable=AsyncMock, return_value=False), \
         patch("METHODS.operations.tdatabase.check_chat_id_in_database", new_callable=AsyncMock, return_value=True), \
         patch("METHODS.operations.silent_logout_user_if_logged_out", new_callable=AsyncMock) as mock_silent_logout, \
         patch("METHODS.operations.logout_user_if_logged_out", new_callable=AsyncMock) as mock_logout:
        result = await operations.profile_details(bot, msg)

    assert result is None
    assert mock_fetch.await_count == 2
    mock_silent_logout.assert_awaited_once_with(bot, 123456)
    mock_logout.assert_awaited_once_with(bot, 123456)


@pytest.mark.asyncio
async def test_profile_details_returns_text_when_retry_succeeds():
    bot = AsyncMock()
    msg = _make_message()
    login_html = "<html><head><title>Samvidha - Campus Management Portal - IARE</title></head></html>"
    profile_html = "<html><body><dt>Name</dt><dd>Test Student</dd><dt>Roll Number</dt><dd>24951A0501</dd></body></html>"

    with patch("METHODS.operations.user_settings.fetch_ui_bool", new_callable=AsyncMock, return_value=(0,)), \
         patch("METHODS.operations._ensure_session_data", new_callable=AsyncMock, return_value={"cookies": {"PHPSESSID": "abc"}}), \
         patch("METHODS.operations.async_fetch_page", new_callable=AsyncMock, side_effect=[login_html, profile_html]), \
         patch("METHODS.operations.handle_password_change_if_required", new_callable=AsyncMock, return_value=False), \
         patch("METHODS.operations.tdatabase.check_chat_id_in_database", new_callable=AsyncMock, return_value=True), \
         patch("METHODS.operations.silent_logout_user_if_logged_out", new_callable=AsyncMock) as mock_silent_logout, \
         patch("METHODS.operations.logout_user_if_logged_out", new_callable=AsyncMock) as mock_logout:
        result = await operations.profile_details(bot, msg)

    assert result is not None
    assert "Name: Test Student" in result
    assert "Roll Number: 24951A0501" in result
    mock_silent_logout.assert_awaited_once_with(bot, 123456)
    mock_logout.assert_not_awaited()

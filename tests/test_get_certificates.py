"""Tests for METHODS.operations.get_certificates NoneType and tuple guards."""

import pytest
from unittest.mock import AsyncMock, MagicMock, patch

from METHODS import operations


def _make_message(chat_id: int = 123456) -> MagicMock:
    msg = MagicMock()
    msg.chat.id = chat_id
    return msg


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "load_username_return",
    [
        None,
        (),
        (123456, "pw"),
        (123456, "pw", None),
        (123456, "pw", ""),
    ],
)
@pytest.mark.parametrize(
    "ui_mode,expected_attr",
    [
        ((0,), "login_message_updated_ui"),
        ((1,), "login_message_traditional_ui"),
    ],
)
async def test_get_certificates_guards_missing_username_and_prompts_login(
    load_username_return, ui_mode, expected_attr
):
    bot = AsyncMock()
    msg = _make_message()

    with patch("METHODS.operations.tdatabase.load_user_session", new_callable=AsyncMock, return_value={"cookies": {"PHPSESSID": "abc"}}), \
         patch("METHODS.operations.user_settings.fetch_ui_bool", new_callable=AsyncMock, return_value=ui_mode), \
         patch("METHODS.operations.tdatabase.load_username", new_callable=AsyncMock, return_value=load_username_return), \
         patch("METHODS.operations.get_http_client") as mock_http, \
         patch("METHODS.operations.buttons.start_certificates_buttons", new_callable=AsyncMock) as mock_btns:
        await operations.get_certificates(bot, msg, False, False, False, False, False, True)

    expected_text = getattr(operations, expected_attr)
    bot.send_message.assert_awaited_once_with(123456, text=expected_text)
    mock_http.assert_not_called()
    mock_btns.assert_not_awaited()

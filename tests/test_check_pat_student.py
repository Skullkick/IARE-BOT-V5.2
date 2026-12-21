"""Tests for METHODS.operations.check_pat_student None/empty HTML guard."""

import pytest
from unittest.mock import AsyncMock, MagicMock, patch

from METHODS import operations


def _make_message(chat_id: int = 123456) -> MagicMock:
    msg = MagicMock()
    msg.chat.id = chat_id
    return msg


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "pat_html,expected",
    [
        (None, False),
        ("", False),
        ("<html><body><table><tr><td>1</td><td>2</td></tr></table></body></html>", False),
        ("<html><body><table><tr><td>1</td><td>2</td><td>3</td></tr></table></body></html>", True),
    ],
)
async def test_check_pat_student_handles_none_empty_and_td_counts(pat_html, expected):
    bot = AsyncMock()
    msg = _make_message()

    with patch(
        "METHODS.operations.tdatabase.load_user_session",
        new_callable=AsyncMock,
        return_value={"cookies": {"PHPSESSID": "abc"}},
    ), patch(
        "METHODS.operations.async_fetch_page",
        new_callable=AsyncMock,
        return_value=pat_html,
    ):
        result = await operations.check_pat_student(bot, msg)

    assert result is expected

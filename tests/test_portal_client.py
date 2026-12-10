import pytest
from METHODS import portal_client

def test_portal_cache_ttl_and_invalidation():
    """Verify caching, retrieval, and targeted user invalidation."""
    chat_id_1 = 111111
    chat_id_2 = 222222
    
    # Pre-populate cache directly
    portal_client._PORTAL_CACHE[(chat_id_1, "attendance")] = "<html>Attendance 1</html>"
    portal_client._PORTAL_CACHE[(chat_id_1, "bunk")] = "<html>Bunk 1</html>"
    portal_client._PORTAL_CACHE[(chat_id_2, "attendance")] = "<html>Attendance 2</html>"
    
    assert (chat_id_1, "attendance") in portal_client._PORTAL_CACHE
    assert (chat_id_1, "bunk") in portal_client._PORTAL_CACHE
    assert (chat_id_2, "attendance") in portal_client._PORTAL_CACHE
    
    # Invalidate chat_id_1
    portal_client.invalidate_user_cache(chat_id_1)
    
    assert (chat_id_1, "attendance") not in portal_client._PORTAL_CACHE
    assert (chat_id_1, "bunk") not in portal_client._PORTAL_CACHE
    # chat_id_2 should still be cached
    assert (chat_id_2, "attendance") in portal_client._PORTAL_CACHE

def test_get_soup_parser():
    """Verify HTML parsing returns valid BeautifulSoup object."""
    html = "<div><p>Hello World</p></div>"
    soup = portal_client.get_soup(html)
    assert soup.find("p").text == "Hello World"

def test_get_soup_malformed_html():
    """Verify malformed HTML does not crash parser."""
    malformed = "<div><p>Unclosed paragraph"
    soup = portal_client.get_soup(malformed)
    assert soup.find("p").text == "Unclosed paragraph"

def test_http_client_lifecycle():
    """Verify shared HTTP client singleton initialization."""
    client1 = portal_client.get_http_client()
    client2 = portal_client.get_http_client()
    assert client1 is client2
    assert not client1.is_closed


@pytest.mark.asyncio
async def test_async_login_logs_exception_type_on_empty_message(monkeypatch, caplog):
    """Verify perform_async_login logs exception class name when str(e) is empty."""
    import httpx
    import logging

    class FakeClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

        async def get(self, *args, **kwargs):
            raise httpx.ReadTimeout("")

    monkeypatch.setattr(httpx, "AsyncClient", FakeClient)

    with caplog.at_level(logging.ERROR, logger="METHODS.portal_client"):
        result = await portal_client.perform_async_login("25951A05BE", "secret")

    assert result is None
    assert "Async login network error for user 25951A05BE: ReadTimeout" in caplog.text


@pytest.mark.asyncio
async def test_async_fetch_page_logs_exception_type_on_empty_message(monkeypatch, caplog):
    """Verify async_fetch_page logs exception class name when str(e) is empty."""
    import httpx
    import logging

    class FakeClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

        async def get(self, *args, **kwargs):
            raise httpx.ConnectTimeout("")

    monkeypatch.setattr(httpx, "AsyncClient", FakeClient)

    with caplog.at_level(logging.ERROR, logger="METHODS.portal_client"):
        result = await portal_client.async_fetch_page("https://samvidha.iare.ac.in/home", cookies={})

    assert result is None
    assert "Async fetch failed for url https://samvidha.iare.ac.in/home: ConnectTimeout" in caplog.text

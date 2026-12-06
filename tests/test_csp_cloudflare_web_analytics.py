"""CLOUDFLARE_WEB_ANALYTICS admits Cloudflare's injected beacon, and only that."""

from __future__ import annotations

import pytest
from httpx import ASGITransport, AsyncClient
from starlette.applications import Starlette
from starlette.responses import PlainTextResponse
from starlette.routing import Route

from app.config import Settings, settings
from app.middleware import SecurityMiddleware


async def _csp() -> str:
    app = SecurityMiddleware(Starlette(routes=[Route("/", lambda _: PlainTextResponse("ok"))]))
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        return (await client.get("/")).headers["content-security-policy"]


def test_it_is_off_by_default() -> None:
    assert Settings.model_fields["cloudflare_web_analytics"].default is False


@pytest.mark.asyncio
async def test_off_the_csp_names_no_third_party_host(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "cloudflare_web_analytics", False)
    csp = await _csp()
    assert "cloudflareinsights" not in csp
    assert "connect-src 'self';" in csp


@pytest.mark.asyncio
async def test_on_the_csp_adds_exactly_the_beacon_hosts(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "cloudflare_web_analytics", True)
    on = await _csp()
    monkeypatch.setattr(settings, "cloudflare_web_analytics", False)
    off = await _csp()
    nonce = on.split("'nonce-")[1].split("'")[0]
    assert f"script-src 'self' 'nonce-{nonce}' https://static.cloudflareinsights.com;" in on
    assert "connect-src 'self' https://cloudflareinsights.com;" in on
    strip = (" https://static.cloudflareinsights.com", " https://cloudflareinsights.com")
    for host in strip:
        on = on.replace(host, "")
    assert on.replace(nonce, "N") == off.replace(off.split("'nonce-")[1].split("'")[0], "N")

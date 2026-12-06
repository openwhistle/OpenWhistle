"""Security middleware: IP detection warning, security headers, no IP logging."""

import secrets
import shutil
import tempfile
from collections.abc import Awaitable, Callable

from starlette.datastructures import MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.onion import is_onion_request

# Headers that indicate an upstream proxy is forwarding IP information.
_IP_REVEAL_HEADERS = frozenset(
    [
        "x-forwarded-for",
        "x-real-ip",
        "forwarded",
        "x-client-ip",
        "x-cluster-client-ip",
        "true-client-ip",
        "cf-connecting-ip",  # Cloudflare
        "cf-connecting-ipv6",  # Cloudflare, IPv6 pseudo-IPv4 mode
        "x-original-forwarded-for",  # ingress-nginx (the Helm chart's usual ingress)
        "fastly-client-ip",
        "x-envoy-external-address",
        "x-azure-clientip",  # Azure Front Door
        "x-azure-socketip",
        "x-appengine-user-ip",
        "cf-pseudo-ipv4",  # Cloudflare
        "fly-client-ip",  # Fly.io
        "x-nf-client-connection-ip",  # Netlify
        "incap-client-ip",  # Imperva
        "x-vercel-forwarded-for",
        "x-proxyuser-ip",  # Google
        "x-originating-ip",
        "x-forwarded",
        "client-ip",
        # Where the address is: a CDN's geolocation of it. CloudFront hands over the
        # address and port itself, the city and coordinates, and the network (ASN) an
        # office connects from; none of them was dropped.
        "cloudfront-viewer-address",
        "cloudfront-viewer-asn",
        "cloudfront-viewer-city",
        "cloudfront-viewer-country",
        "cloudfront-viewer-country-name",
        "cloudfront-viewer-country-region",
        "cloudfront-viewer-country-region-name",
        "cloudfront-viewer-latitude",
        "cloudfront-viewer-longitude",
        "cloudfront-viewer-metro-code",
        "cloudfront-viewer-postal-code",
        "cloudfront-viewer-time-zone",
        "cf-ipcountry",
        "cf-ipcity",
        "cf-ipcontinent",
        "cf-iplatitude",
        "cf-iplongitude",
        "cf-postal-code",
        "cf-metro-code",
        "cf-region",
        "cf-region-code",
        "cf-timezone",
        "x-appengine-country",
        "x-appengine-region",
        "x-appengine-city",
        "x-appengine-citylatlong",
        "x-client-geo-location",
        "x-akamai-edgescape",
        "x-vercel-ip-city",
        "x-vercel-ip-country",
        "x-vercel-ip-country-region",
        "x-vercel-ip-latitude",
        "x-vercel-ip-longitude",
        "x-vercel-ip-postal-code",
        "x-vercel-ip-timezone",
        "x-nf-geo",
    ]
)

_REDIS_IP_WARNING_KEY = "openwhistle:ip_headers_detected"

# Static headers that never vary per request. The Content-Security-Policy is
# built per request in _build_csp() because it carries a per-response nonce.
# Strict-Transport-Security is added separately (see send_with_security) —
# RFC 6797 forbids sending it over a connection that was never TLS, which the
# plain-HTTP onion listener never is.
_STATIC_SECURITY_HEADERS: dict[str, str] = {
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "X-XSS-Protection": "0",
    "Referrer-Policy": "no-referrer",
    "Permissions-Policy": "camera=(), microphone=(), geolocation=(), payment=()",
}
_HSTS = "max-age=31536000; includeSubDomains; preload"


_CF_BEACON_SCRIPT = " https://static.cloudflareinsights.com"
_CF_BEACON_REPORT = " https://cloudflareinsights.com"


def _build_csp(nonce: str, cloudflare_web_analytics: bool = False) -> str:
    """Strict Content-Security-Policy with no 'unsafe-inline'.

    Inline <script>/<style> blocks are allowed only when they carry the
    matching per-response nonce; inline event-handler attributes and inline
    style="" attributes are forbidden by the policy (they carry no nonce), so
    all interactivity/styling must live in nonce'd blocks, external files, or
    be applied via the CSSOM.

    CLOUDFLARE_WEB_ANALYTICS adds the one third-party host pair Cloudflare's
    injected beacon needs, and nothing else.
    """
    script = _CF_BEACON_SCRIPT if cloudflare_web_analytics else ""
    report = _CF_BEACON_REPORT if cloudflare_web_analytics else ""
    return (
        "default-src 'self'; "
        f"script-src 'self' 'nonce-{nonce}'{script}; "
        f"style-src 'self' 'nonce-{nonce}'; "
        "font-src 'self'; "
        "img-src 'self' data:; "
        f"connect-src 'self'{report}; "
        "base-uri 'self'; "
        "form-action 'self'; "
        "object-src 'none'; "
        "frame-ancestors 'none';"
    )


class SecurityMiddleware:
    """Pure ASGI middleware: security headers + upstream IP-leakage detection.

    Implemented as a raw ASGI callable (not BaseHTTPMiddleware) to avoid anyio
    task-group issues when tests run with different event loops per test function.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "websocket":
            # No route takes a WebSocket, but uvicorn logs every refused handshake on
            # uvicorn.error with the address it reads from this scope: it used to be
            # passed through as it came, and the peer's address reached the log.
            scope["headers"] = [
                (name, value)
                for name, value in scope.get("headers", [])
                if name.decode("latin-1").lower() not in _IP_REVEAL_HEADERS
            ]
            scope["client"] = None
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        # Per-response CSP nonce, exposed to templates via request.state so that
        # inline <script>/<style> blocks can carry nonce="{{ request.state.csp_nonce }}".
        nonce = secrets.token_urlsafe(16)
        state = scope.get("state")
        if state is None:
            state = {}
            scope["state"] = state
        state["csp_nonce"] = nonce

        # scope["headers"] is list[tuple[bytes, bytes]] in the ASGI spec
        raw_headers: list[tuple[bytes, bytes]] = list(scope.get("headers", []))
        # nginx-asserted, never the client-supplied Host — see app/onion.py.
        # Every onion-aware decision below — Onion-Location, HSTS, and (via
        # app.onion.cookie_secure, reused from request.state) every Set-Cookie
        # — answers the same question from the same value instead of drifting.
        is_onion = is_onion_request(raw_headers)
        state["is_onion"] = is_onion
        ip_headers_present = any(
            name.decode("latin-1").lower() in _IP_REVEAL_HEADERS for name, _ in raw_headers
        )
        # The headers go below; that a proxy sent them stays known (the local-review barrier).
        state["ip_headers_seen"] = ip_headers_present

        if ip_headers_present:
            try:
                from app.redis_client import get_redis

                redis = await get_redis()
                await redis.set(_REDIS_IP_WARNING_KEY, "1")
            except Exception:  # noqa: BLE001, S110
                pass
            # Noted above; now gone, so no handler, error report or log line
            # further down can ever see a whistleblower's address.
            scope["headers"] = [
                (name, value)
                for name, value in raw_headers
                if name.decode("latin-1").lower() not in _IP_REVEAL_HEADERS
            ]
        # The peer address is the proxy's at best, the whistleblower's at worst.
        scope["client"] = None

        async def send_with_security(message: Message) -> None:
            if message["type"] == "http.response.start":
                mutable = MutableHeaders(scope=message)
                for name, value in _STATIC_SECURITY_HEADERS.items():
                    mutable[name] = value
                from app.config import settings  # noqa: PLC0415

                mutable["Content-Security-Policy"] = _build_csp(
                    nonce, settings.cloudflare_web_analytics
                )

                # RFC 6797 §8.1: an HSTS host MUST NOT send this header over a
                # connection that was not secure — the onion listener never is, and
                # SECURE_COOKIES=false says the instance runs on plain HTTP on purpose.
                if not is_onion and settings.secure_cookies:
                    mutable["Strict-Transport-Security"] = _HSTS

                # Onion-Location is a page-navigation hint (Tor Browser acts on
                # it only for a top-level document load): scope to HTML so a
                # JSON endpoint like /health never carries it — this also
                # covers every /static/ asset (css/js/images/fonts), none of
                # which are ever served as text/html, without a second check.
                content_type = mutable.get("content-type", "")
                if (
                    settings.onion_location
                    and not is_onion
                    and content_type.lower().startswith("text/html")
                ):
                    mutable["Onion-Location"] = settings.onion_location.rstrip("/") + str(
                        scope.get("path", "/")
                    )
                path = str(scope.get("path", ""))
                if path.startswith("/static/"):
                    # /static/ is otherwise unversioned (fonts.css's @font-face
                    # src: url(...) values are plain paths — static_url()'s
                    # ?v={app_version} only reaches <link>/<script> tags a
                    # template renders, not another CSS file's own url()s). A
                    # font's ETag/Last-Modified still let a conditional GET
                    # find out a file changed: no-cache forces that revalidation
                    # on every request instead of trusting a stale cached copy,
                    # while a 304 (unchanged file) costs nothing.
                    mutable["Cache-Control"] = "no-cache"
                elif not (
                    path.startswith("/branding/")
                    and message["status"] == 200
                    and "cache-control" in mutable
                ):
                    # A PIN, a report or an attachment must not be left in the browser
                    # cache of a shared office computer for the next user to find.
                    # Only the brand image's own 200 sets its Cache-Control: the hash
                    # changes with the image. Errors under /branding/ stay no-store.
                    mutable["Cache-Control"] = "no-store"
                # Remove server identification headers
                for h in ("server", "x-powered-by"):
                    if h in mutable:
                        del mutable[h]
            await send(message)

        started = False

        async def send_tracked(message: Message) -> None:
            nonlocal started
            started = started or message["type"] == "http.response.start"
            await send_with_security(message)

        try:
            await self.app(scope, receive, send_tracked)
        except Exception:
            # Starlette's ServerErrorMiddleware sits outside this one and answered an
            # unhandled error itself, without any of the headers above. Answer here;
            # it sees the response started and only logs the exception.
            if not started:
                await send_tracked(
                    {
                        "type": "http.response.start",
                        "status": 500,
                        "headers": [(b"content-type", b"text/plain; charset=utf-8")],
                    }
                )
                await send_tracked({"type": "http.response.body", "body": b"Internal Server Error"})
            raise


async def check_ip_warning() -> bool:
    """Returns True if IP-leaking headers have been detected since last reset."""
    try:
        from app.redis_client import get_redis

        redis = await get_redis()
        return bool(await redis.exists(_REDIS_IP_WARNING_KEY) == 1)
    except Exception:
        return False


async def clear_ip_warning() -> None:
    """Clears the IP warning flag (admin action after fixing proxy config)."""
    try:
        from app.redis_client import get_redis

        redis = await get_redis()
        await redis.delete(_REDIS_IP_WARNING_KEY)
    except Exception:  # noqa: BLE001, S110
        pass


# 5 attachments x 10 MB plus form overhead: what nginx's client_max_body_size admits.
_MAX_BODY = 55 * 1024 * 1024


def _spool_capacity() -> int:
    """What the multipart spool may hold: 90 % of the filesystem behind /tmp."""
    return shutil.disk_usage(tempfile.gettempdir()).total * 9 // 10


class UploadBudgetMiddleware:
    """Reserve a multipart request's size against /tmp before anything parses it.

    Starlette spools every file part over 1 MB to /tmp (a 128 MB tmpfs, in memory, so
    the original photo never reaches a disk). Uploads in flight beyond that failed
    mid-parse: measured with an 8 MB /tmp, three 6 MB uploads at once gave one 200 and
    two "400 There was an error parsing the body"; in production the third 55 MB
    submission at once. A request that does not fit is drained — never spooled — and
    answered by ``refuse`` (503 and Retry-After), so the browser shows a page that says
    to send it again instead of a reset connection.

    shortcut: one budget per process; the image runs one uvicorn worker. Several
    workers per container would each count the whole /tmp.
    """

    def __init__(self, app: ASGIApp, refuse: Callable[[Scope, Send], Awaitable[None]]) -> None:
        self.app = app
        self.refuse = refuse
        self.reserved = 0

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        headers = dict(scope.get("headers", [])) if scope["type"] == "http" else {}
        if not headers.get(b"content-type", b"").lower().startswith(b"multipart/form-data"):
            await self.app(scope, receive, send)
            return
        try:
            size = min(int(headers.get(b"content-length", b"")), _MAX_BODY)
        except ValueError:
            size = _MAX_BODY
        if self.reserved + size > _spool_capacity():
            while (await receive()).get("more_body"):
                pass
            await self.refuse(scope, send)
            return
        self.reserved += size
        try:
            await self.app(scope, receive, send)
        finally:
            self.reserved -= size

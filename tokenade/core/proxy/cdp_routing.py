"""
CDP Proxy — Request routing, forwarding via curl-cffi/aiohttp, and reverse proxy.
"""

import asyncio
import json
import logging
from typing import Optional, Dict, TYPE_CHECKING
from urllib.parse import urlparse

import aiohttp
from aiohttp import web

from tokenade.core.proxy.cdp_stealth import is_safe_url

if TYPE_CHECKING:
    from tokenade.core.proxy.cdp_proxy import CDPProxy

logger = logging.getLogger(__name__)

SKIP_HEADERS = {
    "content-security-policy",
    "x-frame-options",
    "strict-transport-security",
    "content-encoding",
    "transfer-encoding",
}


async def handle_route(proxy: "CDPProxy", route):
    """
    Intercept ALL requests from the browser and forward via curl-cffi.
    """
    request = route.request
    url = request.url
    method = request.method
    headers = dict(request.headers)

    if url.startswith("data:") or url.startswith("about:"):
        await route.continue_()
        return

    proxy.stats["requests"] += 1

    try:
        logger.debug(f"Route: {method} {url}")

        body = None
        try:
            body = request.post_data
        except (UnicodeDecodeError, ValueError):
            try:
                post_data_buffer = request.post_data_buffer
                if post_data_buffer:
                    import base64 as b64
                    body = b64.b64encode(post_data_buffer).decode("ascii")
            except Exception:
                pass

        response = await forward_via_curl_cffi(proxy, method=method, url=url, headers=headers, body=body)

        if response is None:
            await route.abort()
            return

        proxy.stats["bytes_received"] += len(response.body)

        raw_headers = response.headers

        set_cookie_headers = []
        if isinstance(raw_headers, dict):
            sc = raw_headers.get("set-cookie", raw_headers.get("Set-Cookie"))
            if sc:
                set_cookie_headers = [sc] if isinstance(sc, str) else sc
        elif isinstance(raw_headers, list):
            for item in raw_headers:
                if isinstance(item, (list, tuple)) and len(item) == 2:
                    if item[0].lower() == "set-cookie":
                        set_cookie_headers.append(item[1])
                elif isinstance(item, dict):
                    if item.get("name", "").lower() == "set-cookie":
                        set_cookie_headers.append(item.get("value", ""))

        if set_cookie_headers:
            parsed_url = urlparse(url)
            for sc in set_cookie_headers:
                try:
                    cookie_parts = sc.split(";")[0].strip()
                    if "=" in cookie_parts:
                        cname, cvalue = cookie_parts.split("=", 1)
                        new_cookie = {
                            "name": cname.strip(),
                            "value": cvalue.strip(),
                            "domain": parsed_url.hostname or "",
                            "path": "/",
                            "secure": parsed_url.scheme == "https",
                        }
                        proxy.cookie_jar.add_cookie(new_cookie)
                except Exception:
                    pass

        resp_headers = {}
        if isinstance(raw_headers, dict):
            header_items = raw_headers.items()
        elif isinstance(raw_headers, list):
            header_items = raw_headers
        else:
            header_items = []

        for item in header_items:
            if isinstance(item, (list, tuple)) and len(item) == 2:
                key, value = item
            elif isinstance(item, dict):
                key = item.get("name", "")
                value = item.get("value", "")
            else:
                continue

            if key.lower() in SKIP_HEADERS:
                continue
            resp_headers[str(key)] = str(value)

        await route.fulfill(
            status=response.status,
            headers=resp_headers,
            body=response.body
        )

    except Exception as e:
        from tokenade.core.errors import DependencyError, ProxyError
        if isinstance(e, DependencyError):
            raise
        logger.error("Route error for %s: %s", url[:120], e)
        proxy.stats["errors"] += 1
        try:
            await route.abort()
        except Exception as abort_err:
            logger.debug("route.abort failed: %s", abort_err)
            raise ProxyError(
                f"Request route failed and abort failed: {e}",
                operation="cdp_route",
                cause=abort_err,
            ) from e


async def forward_via_curl_cffi(
    proxy: "CDPProxy",
    method: str,
    url: str,
    headers: Dict[str, str],
    body: Optional[str] = None,
):
    """Forward request via curl-cffi with donor TLS fingerprint.

    Missing curl-cffi is a hard failure (DependencyError). Transient request
    errors still fall back to aiohttp so pages can load without TLS match.
    """
    try:
        from curl_cffi import requests as curl_requests
    except ImportError as e:
        from tokenade.core.errors import DependencyError
        raise DependencyError(
            "curl-cffi is required for TLS-matched proxy forwarding. "
            "Install with: pip install curl-cffi",
            operation="cdp_route",
            cause=e,
        ) from e

    try:
        from urllib.parse import urljoin

        current_url = url
        current_method = method
        current_body = body
        headers_dict: Dict[str, str] = {}
        response = None

        for _ in range(10):
            if not is_safe_url(current_url):
                logger.warning("Blocked unsafe CDP proxy URL: %s", current_url[:120])
                return None

            donor_headers = proxy.fingerprint.get_headers(current_url, None, current_method)
            for key, value in headers.items():
                key_lower = key.lower()
                if key_lower in ("host", "connection", "proxy-connection", "cookie"):
                    continue
                donor_headers[key] = value

            cookies = proxy.cookie_jar.get_for_request(current_url)
            if cookies:
                donor_headers["cookie"] = cookies
                if "chatgpt" in current_url:
                    logger.info(f"[COOKIE] {current_url[:80]} -> {len(cookies)} chars")
            else:
                if "chatgpt" in current_url:
                    logger.warning(f"[COOKIE] NO cookies for {current_url[:80]}")

            donor_headers.pop("accept-encoding", None)
            proxy.stats["bytes_sent"] += len(current_body) if current_body else 0

            response = await asyncio.to_thread(
                curl_requests.request,
                method=current_method,
                url=current_url,
                headers=donor_headers,
                data=current_body,
                impersonate=proxy.session.get("tls_profile", {}).get("impersonate", "chrome120"),
                timeout=proxy.config.timeout,
                allow_redirects=False,
            )

            raw_headers = response.headers
            if isinstance(raw_headers, dict):
                headers_dict = raw_headers
            elif isinstance(raw_headers, list):
                headers_dict = {}
                for item in raw_headers:
                    if isinstance(item, (list, tuple)) and len(item) == 2:
                        headers_dict[item[0]] = item[1]
            else:
                headers_dict = dict(raw_headers) if raw_headers else {}

            if response.status_code in (301, 302, 303, 307, 308):
                location = next((v for k, v in headers_dict.items() if k.lower() == "location"), "")
                if location:
                    next_url = urljoin(current_url, location)
                    if not is_safe_url(next_url):
                        logger.warning("Blocked unsafe redirect target: %s", next_url[:120])
                        return None
                    current_url = next_url
                    if response.status_code in (301, 302, 303):
                        current_method = "GET"
                        current_body = None
                    continue
            break

        return type('Response', (), {
            'status': response.status_code,
            'headers': headers_dict,
            'body': response.content,
        })()

    except Exception as e:
        from tokenade.core.errors import DependencyError
        if isinstance(e, DependencyError):
            raise
        logger.warning("curl-cffi request failed for %s: %s — falling back to aiohttp", url[:80], e)
        return await forward_via_aiohttp(proxy, method, url, headers, body)


async def forward_via_aiohttp(
    proxy: "CDPProxy",
    method: str,
    url: str,
    headers: Dict[str, str],
    body: Optional[str] = None,
):
    """Fallback: forward via aiohttp with SSRF-checked redirect handling."""
    from urllib.parse import urljoin

    try:
        if proxy._shared_http_session and not proxy._shared_http_session.closed:
            http_session = proxy._shared_http_session
        else:
            async with proxy._session_lock:
                if proxy._http_session is None or proxy._http_session.closed:
                    connector = aiohttp.TCPConnector(
                        ssl=None,
                        limit=100,
                        limit_per_host=30,
                    )
                    timeout = aiohttp.ClientTimeout(total=proxy.config.timeout, connect=10)
                    proxy._http_session = aiohttp.ClientSession(
                        connector=connector,
                        timeout=timeout,
                        auto_decompress=False
                    )
            http_session = proxy._http_session

        current_url = url
        current_method = method
        current_body = body

        for _ in range(10):
            if not is_safe_url(current_url):
                logger.warning("Blocked unsafe aiohttp fallback URL: %s", current_url[:120])
                return None

            donor_headers = proxy.fingerprint.get_headers(current_url, None, current_method)
            for key, value in headers.items():
                key_lower = key.lower()
                if key_lower in ("host", "connection", "proxy-connection", "cookie"):
                    continue
                donor_headers[key] = value

            cookies = proxy.cookie_jar.get_for_request(current_url)
            if cookies:
                donor_headers["cookie"] = cookies

            donor_headers.pop("accept-encoding", None)

            async with http_session.request(
                method=current_method,
                url=current_url,
                headers=donor_headers,
                data=current_body,
                allow_redirects=False,
                ssl=None
            ) as resp:
                resp_headers = dict(resp.headers)
                if resp.status in (301, 302, 303, 307, 308):
                    location = resp.headers.get("Location") or resp.headers.get("location") or ""
                    if location:
                        next_url = urljoin(current_url, location)
                        if not is_safe_url(next_url):
                            logger.warning("Blocked unsafe aiohttp redirect target: %s", next_url[:120])
                            return None
                        current_url = next_url
                        if resp.status in (301, 302, 303):
                            current_method = "GET"
                            current_body = None
                        continue
                resp_body = await resp.read()
                return type('Response', (), {
                    'status': resp.status,
                    'headers': resp_headers,
                    'body': resp_body,
                })()

        return None

    except Exception as e:
        logger.error(f"aiohttp fallback also failed for {url}: {e}")
        return None


async def handle_proxy(proxy: "CDPProxy", request: web.Request) -> web.Response:
    """Handle reverse proxy requests."""
    proxy.stats["requests"] += 1

    path = request.path
    if path.startswith("/api/"):
        return await handle_api(proxy, request)

    if path.startswith("/proxy"):
        raise web.HTTPFound("/")

    target_url = build_target_url(proxy, request)
    if not target_url:
        return web.Response(text="Could not determine target URL", status=400)

    if not is_safe_url(target_url):
        return web.Response(text="URL blocked: internal/private network target", status=403)

    try:
        body = await request.read() if request.method in ("POST", "PUT", "PATCH") else None

        response = await forward_via_curl_cffi(
            proxy,
            method=request.method,
            url=target_url,
            headers=dict(request.headers),
            body=body
        )

        if response is None:
            return web.Response(text="Proxy error", status=502)

        proxy.stats["bytes_received"] += len(response.body)

        resp_headers = {}
        for key, value in response.headers.items():
            if key.lower() in SKIP_HEADERS:
                continue
            resp_headers[key] = value

        return web.Response(
            status=response.status,
            headers=resp_headers,
            body=response.body
        )

    except Exception as e:
        logger.error(f"Proxy error: {e}")
        proxy.stats["errors"] += 1
        return web.Response(text=f"Proxy error: {e}", status=502)


def _is_allowed_api_origin(origin: str) -> bool:
    if not origin:
        return True
    lower = origin.lower()
    if lower.startswith(("chrome-extension://", "moz-extension://")):
        return True
    from urllib.parse import urlparse
    parsed = urlparse(origin)
    return parsed.scheme in ("http", "https") and (parsed.hostname or "").lower() in ("127.0.0.1", "localhost", "::1")


def _cors_headers(request: web.Request) -> dict:
    origin = request.headers.get("Origin", "")
    if origin and _is_allowed_api_origin(origin):
        return {
            "Access-Control-Allow-Origin": origin,
            "Vary": "Origin",
        }
    return {}


def _safe_session_file(sessions_dir, raw_name: str):
    clean_name = "".join(c for c in raw_name if c.isalnum() or c in (".", "-", "_")).strip()
    if not clean_name or clean_name in (".", "..") or all(c == "." for c in clean_name):
        return None, ""
    base = sessions_dir.resolve()
    candidate = (base / f"{clean_name}.tokenade").resolve()
    if not candidate.is_relative_to(base):
        return None, ""
    return candidate, clean_name


async def handle_api(proxy: "CDPProxy", request: web.Request) -> web.Response:
    """Handle API requests under /api/ with extension/localhost-restricted CORS."""
    path = request.path
    origin = request.headers.get("Origin", "")
    if origin and not _is_allowed_api_origin(origin):
        return web.json_response({"error": "Cross-origin API access denied"}, status=403)

    cors = _cors_headers(request)

    if request.method == "OPTIONS":
        return web.Response(
            status=204,
            headers={
                **cors,
                "Access-Control-Allow-Methods": "GET, POST, OPTIONS",
                "Access-Control-Allow-Headers": "Content-Type, Authorization",
            },
        )

    if path == "/api/status":
        resp = await proxy._handle_status(request)
        resp.headers.update(cors)
        return resp
    elif path == "/api/stats":
        resp = await proxy._handle_stats(request)
        resp.headers.update(cors)
        return resp
    elif path in ("/api/sessions", "/api/sessions/list"):
        if path == "/api/sessions" and getattr(request, "method", None) == "POST":
            return await handle_api_store(proxy, request)
        return await handle_api_sessions_list(proxy, request)
    elif path == "/api/session/package":
        return await handle_api_package(proxy, request)
    elif path == "/api/session/store":
        return await handle_api_store(proxy, request)
    elif path == "/api/session/inject":
        return await handle_api_inject(proxy, request)
    elif path.startswith("/api/page/") and path.endswith("/html"):
        return await handle_page_html(proxy, request)
    elif path.startswith("/api/page/") and path.endswith("/screenshot"):
        return await handle_page_screenshot(proxy, request)

    return web.Response(
        text="Not found", status=404, headers=cors
    )


async def handle_api_sessions_list(proxy: "CDPProxy", request: web.Request) -> web.Response:
    """List stored sessions from ~/.tokenade/sessions/ and active proxy session."""
    from tokenade.core.utils.paths import tokenade_home
    cors = _cors_headers(request)
    sessions_dir = tokenade_home() / ".tokenade" / "sessions"
    stored_list = []

    if sessions_dir.is_dir():
        for p in sorted(sessions_dir.glob("*.tokenade")):
            try:
                data = json.loads(p.read_text(encoding="utf-8"))
                stored_list.append({
                    "name": p.stem,
                    "filename": p.name,
                    "site_name": data.get("site_name", p.stem),
                    "created_at": data.get("created_at", ""),
                    "auth_status": data.get("auth_status", "unknown"),
                    "cookies_count": len(data.get("cookies", [])),
                    "is_encrypted": False,
                    "size_bytes": p.stat().st_size,
                })
            except Exception as e:
                is_enc = False
                try:
                    with p.open("rb") as f:
                        is_enc = f.read(18).startswith(b"TOKENADE_ENCRYPTED")
                except OSError:
                    pass
                if not is_enc:
                    logger.warning("Failed to parse session file %s: %s", p.name, e)
                stored_list.append({
                    "name": p.stem,
                    "filename": p.name,
                    "site_name": p.stem,
                    "is_encrypted": is_enc,
                    "corrupt": not is_enc,
                    "size_bytes": p.stat().st_size,
                })

    active_site = proxy.session.get("site_name", "active_session")
    active_cookies = len(proxy.session.get("cookies", []))

    return web.json_response({
        "active_session": {
            "site_name": active_site,
            "cookies_count": active_cookies,
            "auth_status": proxy.session.get("auth_status", "unknown"),
        },
        "stored_sessions": stored_list,
        "count": len(stored_list),
    }, headers=cors)


async def handle_api_package(proxy: "CDPProxy", request: web.Request) -> web.Response:
    """Package raw cookies and storage into canonical .tokenade format."""
    cors = _cors_headers(request)
    try:
        payload = await request.json()
    except Exception as e:
        return web.json_response({"error": f"Invalid JSON body: {e}"}, status=400, headers=cors)

    from tokenade.core.importer.session_packager import SessionPackager

    packager = SessionPackager()
    cookies = payload.get("cookies", [])
    browser = payload.get("browser", "chrome-extension")
    profile = payload.get("profile", "active-tab")
    storage = payload.get("storage")
    tokens = payload.get("tokens", [])
    metadata = payload.get("metadata", {})

    try:
        package = packager.package(
            cookies,
            browser=browser,
            profile=profile,
            storage=storage,
            tokens=tokens,
            metadata=metadata,
        )
        if payload.get("site_name"):
            package["site_name"] = payload["site_name"]

        return web.json_response(package, headers=cors)
    except Exception as e:
        logger.error(f"Failed to package session in API: {e}")
        return web.json_response({"error": str(e)}, status=500, headers=cors)


async def handle_api_store(proxy: "CDPProxy", request: web.Request) -> web.Response:
    """Store packaged session directly into ~/.tokenade/sessions/."""
    cors = _cors_headers(request)
    try:
        payload = await request.json()
    except Exception as e:
        return web.json_response({"error": f"Invalid JSON body: {e}"}, status=400, headers=cors)

    from tokenade.core.importer.session_packager import SessionPackager
    from tokenade.core.utils.paths import tokenade_home

    packager = SessionPackager()
    sessions_dir = tokenade_home() / ".tokenade" / "sessions"
    sessions_dir.mkdir(parents=True, exist_ok=True)

    # Check if payload is already a full package or raw cookies
    if "version" in payload and "cookies" in payload:
        package = payload
    else:
        package = packager.package(
            payload.get("cookies", []),
            browser="chrome-extension",
            storage=payload.get("storage"),
            tokens=payload.get("tokens", []),
            metadata=payload.get("metadata", {}),
        )

    site_name = payload.get("site_name") or package.get("site_name") or "session"
    output_file, clean_name = _safe_session_file(sessions_dir, site_name)
    if output_file is None:
        output_file, clean_name = _safe_session_file(sessions_dir, "session")

    try:
        saved_path = packager.save(package, str(output_file))
        logger.info(f"Stored extension session from API: {saved_path}")
        return web.json_response({
            "success": True,
            "path": saved_path,
            "site_name": package.get("site_name", clean_name),
            "cookies_count": len(package.get("cookies", [])),
        }, headers=cors)
    except Exception as e:
        logger.error(f"Failed to store session in API: {e}")
        return web.json_response({"error": str(e)}, status=500, headers=cors)


async def handle_api_inject(proxy: "CDPProxy", request: web.Request) -> web.Response:
    """Retrieve stored session data for injection."""
    cors = _cors_headers(request)
    try:
        payload = await request.json()
    except Exception as e:
        return web.json_response({"error": f"Invalid JSON body: {e}"}, status=400, headers=cors)

    from tokenade.core.importer.session_packager import SessionPackager
    from tokenade.core.utils.paths import tokenade_sessions_dir

    name = payload.get("name") or payload.get("site_name") or ""
    session_file, clean_name = _safe_session_file(tokenade_sessions_dir(), name)
    if session_file is None:
        return web.json_response({"error": "Invalid session name"}, status=400, headers=cors)

    if not session_file.is_file():
        return web.json_response({"error": f"Session file not found: {clean_name}"}, status=404, headers=cors)

    try:
        packager = SessionPackager()
        data = packager.load(str(session_file))
        return web.json_response(data, headers=cors)
    except Exception as e:
        logger.error(f"Failed to load session file for inject: {e}")
        return web.json_response({"error": str(e)}, status=500, headers=cors)


async def handle_page_html(proxy: "CDPProxy", request: web.Request) -> web.Response:
    """Return the rendered HTML of a page."""
    parts = request.path.split("/")
    if len(parts) >= 4:
        page_id = parts[3]
    else:
        return web.Response(text="Invalid page ID", status=400)

    page = proxy._pages.get(page_id)
    if not page:
        return web.Response(text="Page not found", status=404)

    try:
        page_html = await page.content()
        if page.url and not page.url.startswith("about:"):
            import html as _html

            parsed = urlparse(page.url)
            base_url = _html.escape(f"{parsed.scheme}://{parsed.netloc}", quote=True)
            if "<head>" in page_html:
                page_html = page_html.replace("<head>", f'<head><base href="{base_url}/">', 1)
            elif "<HEAD>" in page_html:
                page_html = page_html.replace("<HEAD>", f'<HEAD><base href="{base_url}/">', 1)
        return web.Response(text=page_html, content_type='text/html')
    except Exception as e:
        return web.Response(text=f"Error getting page content: {e}", status=500)


async def handle_page_screenshot(proxy: "CDPProxy", request: web.Request) -> web.Response:
    """Return a screenshot of a page as PNG."""
    parts = request.path.split("/")
    if len(parts) >= 4:
        page_id = parts[3]
    else:
        return web.Response(text="Invalid page ID", status=400)

    page = proxy._pages.get(page_id)
    if not page:
        return web.Response(text="Page not found", status=404)

    try:
        screenshot = await page.screenshot(type="png")
        return web.Response(body=screenshot, content_type='image/png')
    except Exception as e:
        return web.Response(text=f"Error taking screenshot: {e}", status=500)


def build_target_url(proxy: "CDPProxy", request: web.Request) -> Optional[str]:
    """Build target URL from request."""
    path = request.path

    if path.startswith(("http://", "https://")):
        return path

    host = request.headers.get("Host") or request.headers.get(":authority")

    if host and host not in (proxy.config.host, f"{proxy.config.host}:{proxy.config.port}"):
        scheme = "https" if ":443" in host or request.headers.get(":scheme") == "https" else "http"
        return f"{scheme}://{host}{path}"

    referer = request.headers.get("Referer", "")
    for page_id, page in proxy._pages.items():
        if f"/page/{page_id}" in referer and page.url:
            parsed = urlparse(page.url)
            return f"{parsed.scheme}://{parsed.netloc}{path}"

    return None

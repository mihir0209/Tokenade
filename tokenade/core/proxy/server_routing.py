"""
Tokenade Legacy Proxy — Request forwarding via curl-cffi/aiohttp.
"""

import logging
from typing import Optional, Dict, TYPE_CHECKING

import aiohttp

from tokenade.core.proxy.server_utils import ProxyResponse

if TYPE_CHECKING:
    from tokenade.core.proxy.server import TokenadeProxy

logger = logging.getLogger(__name__)


async def forward_request(
    proxy: "TokenadeProxy",
    method: str,
    url: str,
    headers: Dict,
    body: Optional[bytes],
    referer: Optional[str] = None,
    follow_redirects: bool = True,
    max_redirects: int = 10,
) -> ProxyResponse:
    """Forward request with donor fingerprint."""
    from urllib.parse import urljoin
    from tokenade.core.proxy.cdp_stealth import is_safe_url

    current_url = url
    current_method = method
    current_body = body
    current_referer = referer
    status = 502
    resp_headers = {}
    response_body = b""

    for redirect_count in range(max_redirects):
        if not is_safe_url(current_url):
            logger.warning("Blocked unsafe proxy target URL: %s", current_url[:120])
            return ProxyResponse(
                status=403,
                headers={"Content-Type": "text/plain"},
                body=b"URL blocked: internal/private network target",
                url=current_url,
            )

        donor_headers = proxy.fingerprint.get_headers(current_url, current_referer, current_method)

        cookies = proxy.cookie_jar.get_for_request(current_url)
        if cookies:
            donor_headers["cookie"] = cookies

        for h in ["host", "connection", "proxy-connection", "accept-encoding"]:
            donor_headers.pop(h, None)
        donor_headers["accept-encoding"] = "gzip, deflate"

        proxy.stats["bytes_sent"] += len(current_body) if current_body else 0

        response = None

        if proxy.tls_matcher and proxy.tls_matcher._session:
            try:
                response = proxy.tls_matcher.request(
                    method=current_method,
                    url=current_url,
                    headers=dict(donor_headers),
                    data=current_body,
                    timeout=30
                )
                content = response.content
                if hasattr(content, 'read'):
                    response_body = content.read()
                elif isinstance(content, bytes):
                    response_body = content
                else:
                    response_body = bytes(content)
                resp_headers = dict(response.headers) if hasattr(response, 'headers') else {}
                status = response.status_code
            except Exception as e:
                logger.debug(f"curl-cffi failed: {e}")
                response = None

        if response is None:
            if proxy._http_session is None or proxy._http_session.closed:
                connector = aiohttp.TCPConnector(
                    ssl=None,
                    limit=100,
                    limit_per_host=30,
                )
                timeout = aiohttp.ClientTimeout(total=30, connect=10)
                proxy._http_session = aiohttp.ClientSession(
                    connector=connector,
                    timeout=timeout,
                    auto_decompress=False
                )

            async with proxy._http_session.request(
                method=current_method,
                url=current_url,
                headers=dict(donor_headers),
                data=current_body,
                allow_redirects=False,
                ssl=None
            ) as aio_response:
                response_body = await aio_response.read()
                resp_headers = dict(aio_response.headers)
                status = aio_response.status

        if follow_redirects and status in (301, 302, 303, 307, 308):
            location = next((v for k, v in resp_headers.items() if k.lower() == "location"), "")
            if location:
                next_url = urljoin(current_url, location)
                if not is_safe_url(next_url):
                    logger.warning("Blocked unsafe redirect target: %s", next_url[:120])
                    return ProxyResponse(
                        status=403,
                        headers={"Content-Type": "text/plain"},
                        body=b"Redirect blocked: internal/private network target",
                        url=next_url,
                    )
                logger.debug(f"Following redirect {status}: {next_url}")
                current_referer = current_url
                current_url = next_url
                if status in (301, 302, 303):
                    current_method = "GET"
                    current_body = None
                continue

        return ProxyResponse(
            status=status,
            headers=resp_headers,
            body=response_body,
            url=current_url
        )

    return ProxyResponse(
        status=status,
        headers=resp_headers,
        body=response_body,
        url=current_url
    )

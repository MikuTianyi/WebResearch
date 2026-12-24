"""One HTTPS GET. The I/O seam never accepts proxy, cookie or redirect settings."""

from __future__ import annotations

import http.client
import ipaddress
import queue
import re
import socket
import ssl
import threading
import time
from dataclasses import dataclass, field
from urllib.parse import quote, urlsplit, urlunsplit

from ..models import ResearchError

MAX_BODY = 2 * 1024 * 1024
MAX_POLICY = 512 * 1024
_DNS_SLOTS = threading.BoundedSemaphore(4)
_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")


@dataclass(frozen=True)
class Response:
    status: int
    body: bytes = b""
    headers: dict[str, str] = field(default_factory=dict)

    def header(self, key):
        return next((v for k, v in self.headers.items() if k.lower() == key.lower()), "")


def _public(address):
    # Also exclude multicast and transition addresses on older Python versions.
    if (
        not address.is_global
        or address.is_multicast
        or address.is_reserved
        or address.is_link_local
        or address.is_loopback
        or address.is_unspecified
        or (
            address.version == 6
            and (
                address.ipv4_mapped or address.sixtofour or address.teredo or address.is_site_local
            )
        )
    ):
        raise ResearchError("non_public_address")


def validate_url(url: str) -> str:
    """Return the canonical public HTTPS URL, retaining query and view fragment."""
    if (
        not isinstance(url, str)
        or not url
        or len(url) > 8192
        or not url.isprintable()
        or re.search(r"(?i)[\s\\]|%(?![0-9a-f]{2})|%(?:[01][0-9a-f]|7f)", url)
    ):
        raise ResearchError("invalid_url")
    try:
        u = urlsplit(url)
        if (
            u.scheme != "https"
            or not u.hostname
            or u.username is not None
            or u.port not in (None, 443)
            or "%" in u.netloc
        ):
            raise ResearchError("invalid_url")
        name = u.hostname
        literal = f"[{name}]" if ":" in name else name
        if u.netloc.lower() not in (literal, literal + ":443"):
            raise ResearchError("invalid_url")
        try:
            address = ipaddress.ip_address(name)
        except ValueError:
            host = name.encode("idna").decode("ascii").lower()
            if (
                len(host) > 253
                or "." not in host
                or host.endswith((".localhost", ".local"))
                or not all(_LABEL.fullmatch(label) for label in host.split("."))
                or re.fullmatch(r"(?:0x[0-9a-f]+|[0-9]+)", host.rsplit(".", 1)[-1])
            ):
                raise ResearchError("invalid_url") from None
        else:
            _public(address)
            host = f"[{address}]" if address.version == 6 else str(address)
        safe = "/:@!$&'()*+,;=-._~%"
        path = quote(u.path or "/", safe=safe)
        if path.startswith("//") or re.search(r"(?i)(?:^|/)(?:\.|%2e){1,2}(?:/|$)", path):
            raise ResearchError("invalid_url")
        return urlunsplit(("https", host, path, quote(u.query, safe=safe + "?"), u.fragment))
    except ResearchError:
        raise
    except ValueError:
        raise ResearchError("invalid_url") from None


def _resolve(host: str, timeout: float):
    """Bound time spent waiting for the OS resolver, which lacks a portable timeout."""
    if not _DNS_SLOTS.acquire(blocking=False):
        raise ResearchError("dns_busy")
    results = queue.Queue(maxsize=1)

    def lookup():
        try:
            results.put(socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM))
        except OSError:
            results.put([])
        finally:
            _DNS_SLOTS.release()

    threading.Thread(target=lookup, daemon=True).start()
    try:
        answers = results.get(timeout=timeout)
    except queue.Empty:
        raise ResearchError("timeout") from None
    if not answers:
        raise ResearchError("dns_error")
    for family, _, _, _, endpoint in answers:
        if family not in (socket.AF_INET, socket.AF_INET6) or "%" in endpoint[0]:
            raise ResearchError("non_public_address")
        _public(ipaddress.ip_address(endpoint[0]))
    # No second name lookup between validation and connect.
    return answers[0][0], answers[0][4][0]


def _shutdown(sock):
    try:
        sock.shutdown(socket.SHUT_RDWR)
    except OSError:
        pass


def _request(url, headers, timeout, address, maximum, *, payload=None):
    limit = time.monotonic() + timeout

    def remaining():
        left = limit - time.monotonic()
        if left <= 0:
            raise TimeoutError()
        return left

    parts = urlsplit(url)
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    tls.load_default_certs()
    family, ip = address
    with socket.socket(family, socket.SOCK_STREAM) as sock:
        sock.settimeout(remaining())
        sock.connect((ip, 443))
        sock.settimeout(remaining())
        with tls.wrap_socket(sock, server_hostname=parts.hostname) as secure:
            # A socket timeout alone restarts on every read. Shut down trickle
            # responses at the same absolute deadline, including during headers.
            timer = threading.Timer(remaining(), _shutdown, args=(secure,))
            timer.daemon = True
            timer.start()
            conn = http.client.HTTPConnection(parts.hostname, 443)
            conn.auto_open = False
            conn.sock = secure
            try:
                target = parts.path + ("?" + parts.query if parts.query else "")
                conn.request(
                    "GET" if payload is None else "POST",
                    target,
                    body=payload,
                    headers={**headers, "Host": parts.netloc, "Connection": "close"},
                )
                with conn.getresponse() as res:
                    names = ("Content-Type", "Content-Encoding", "Retry-After", "Location")
                    info = {name: res.getheader(name, "") for name in names}
                    # An error body is never used as evidence or a search result.
                    body = res.read(maximum + 1) if res.status == 200 else b""
                    if res.length and res.status == 200 and len(body) <= maximum:
                        raise http.client.IncompleteRead(body, res.length)
                    remaining()
                    return Response(res.status, body, info)
            finally:
                timer.cancel()
                conn.close()


def exchange(
    transport,
    url,
    *,
    route,
    context,
    accept,
    token=None,
    classify,
    body_limit=MAX_BODY,
    payload=None,
):
    """Account only dispatched calls. Classification errors do not leak responses."""
    url = validate_url(url).partition("#")[0]
    headers = {"User-Agent": "WebResearch/1.0", "Accept": accept, "Accept-Encoding": "identity"}
    if payload is not None:
        if (
            route != "https"
            or url != "https://api.deepseek.com/v1/tools/fetch"
            or not token
            or not isinstance(payload, bytes)
        ):
            raise ResearchError("invalid_endpoint")
        headers.update({"Authorization": "Bearer " + token, "Content-Type": "application/json"})
    elif token is not None:
        if (
            route != "search"
            or url.partition("?")[0] != "https://api.search.brave.com/res/v1/web/search"
        ):
            raise ResearchError("invalid_endpoint")
        headers["X-Subscription-Token"] = token
    context.preflight(route)
    provider = route == "search" or payload is not None
    end = context.now() + min(
        10 if payload is not None else 8 if provider else 6, context.remaining()
    )
    if transport is None:
        timeout = end - context.now()
        if timeout <= 0:
            raise ResearchError("timeout")
        address = _resolve(urlsplit(url).hostname, timeout)
    context.check()
    timeout = end - context.now()
    if timeout <= 0:
        raise ResearchError("timeout")
    event = context.dispatch(route)
    response = None
    reason = "interrupted"
    try:
        if transport is None:
            maximum = MAX_POLICY if route == "robots" else min(body_limit, MAX_BODY)
            response = _request(url, headers, timeout, address, maximum, payload=payload)
        elif payload is not None:
            response = transport(url, headers=headers, timeout=timeout, payload=payload)
        else:
            response = transport(url, headers=headers, timeout=timeout)
        context.check()
        if context.now() > end:
            raise TimeoutError()
        reason = classify(response)
    except ssl.SSLError:
        reason = "tls_error"
    except TimeoutError:
        reason = "timeout"
    except (OSError, http.client.HTTPException):
        reason = "transient"
    except ResearchError as error:
        reason = error.reason
        raise
    finally:
        status = response.status if response is not None else None
        context.finish(
            event,
            reason=reason,
            size=len(response.body) if response else 0,
            origin_status=None if provider else status,
            provider_status=status if provider else None,
        )
    context.check()
    return response, reason

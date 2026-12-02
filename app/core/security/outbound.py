"""
app/core/security/outbound.py
SSRF guard for outbound webhook calls TaskMeet makes (Microsoft Teams webhooks):
  • https only, host must match the allowlist
  • every resolved address must be public (no loopback/private/link-local/reserved/multicast)
  • redirects refused; strict timeouts & response size cap
Extra domains can be configured under config.json → integrations.outbound_allowlist.
"""
from __future__ import annotations

import ipaddress
import json
import socket
import urllib.error
import urllib.request
from fnmatch import fnmatch
from typing import Optional
from urllib.parse import urlsplit

from app.config.settings import get_config

DEFAULT_ALLOWLIST = {
    "teams": [
        "*.webhook.office.com",
        "outlook.office.com",
        "outlook.office365.com",
        "*.logic.azure.com",
        "*.environment.api.powerplatform.com",
        "*.api.powerplatform.com",
    ],
}
MAX_RESPONSE_BYTES = 1_000_000
DEFAULT_TIMEOUT = 8.0


class OutboundBlocked(ValueError):
    """Raised when a URL fails the SSRF policy."""


def _allowlist(kind: str) -> list[str]:
    extra = (get_config().get("integrations", {}) or {}).get("outbound_allowlist", {}) or {}
    return list(DEFAULT_ALLOWLIST.get(kind, [])) + list(extra.get(kind, []))


def _host_allowed(host: str, kind: str) -> bool:
    host = host.lower().rstrip(".")
    for pat in _allowlist(kind):
        pat = pat.lower()
        if host == pat or fnmatch(host, pat):
            return True
    return False


def _ip_is_public(ip: str) -> bool:
    addr = ipaddress.ip_address(ip)
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped:
        addr = addr.ipv4_mapped
    return not (
        addr.is_private
        or addr.is_loopback
        or addr.is_link_local
        or addr.is_reserved
        or addr.is_multicast
        or addr.is_unspecified
        or addr in ipaddress.ip_network("100.64.0.0/10")
        or addr in ipaddress.ip_network("169.254.0.0/16")
    )


def validate_outbound_url(url: str, kind: str, resolve: bool = True) -> str:
    """Return the cleaned URL or raise OutboundBlocked."""
    cleaned = (url or "").strip()
    parts = urlsplit(cleaned)
    if parts.scheme != "https":
        raise OutboundBlocked("Only https:// URLs are allowed.")
    if parts.username or parts.password:
        raise OutboundBlocked("Credentials in the URL are not allowed.")
    host = parts.hostname or ""
    if not host:
        raise OutboundBlocked("URL has no host.")
    try:
        ipaddress.ip_address(host)
        raise OutboundBlocked("IP-literal hosts are not allowed; use the service's domain name.")
    except ValueError:
        pass
    if not _host_allowed(host, kind):
        raise OutboundBlocked(f"Host '{host}' is not in the {kind} allowlist.")
    if parts.port not in (None, 443):
        raise OutboundBlocked("Only the default HTTPS port is allowed.")
    if resolve:
        try:
            infos = socket.getaddrinfo(host, 443, proto=socket.IPPROTO_TCP)
        except socket.gaierror as e:
            raise OutboundBlocked(f"Cannot resolve host '{host}'.") from e
        for info in infos:
            if not _ip_is_public(info[4][0]):
                raise OutboundBlocked(f"Host '{host}' resolves to a non-public address.")
    return cleaned


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: D401
        raise urllib.error.HTTPError(req.full_url, code, "Redirects are not followed (SSRF guard)", headers, fp)


_OPENER = urllib.request.build_opener(_NoRedirect)


def safe_request(
    method: str,
    url: str,
    kind: str,
    headers: Optional[dict] = None,
    body: Optional[dict | bytes] = None,
    timeout: float = DEFAULT_TIMEOUT,
) -> tuple[int, bytes]:
    """Perform an allowlisted HTTPS request. Returns (status, body_bytes)."""
    clean = validate_outbound_url(url, kind)
    data = None
    if body is not None:
        data = body if isinstance(body, (bytes, bytearray)) else json.dumps(body).encode("utf-8")
    req = urllib.request.Request(clean, data=data, headers=headers or {}, method=method.upper())
    with _OPENER.open(req, timeout=timeout) as resp:  # nosec B310 - scheme/host validated above
        payload = resp.read(MAX_RESPONSE_BYTES + 1)
        if len(payload) > MAX_RESPONSE_BYTES:
            raise OutboundBlocked("Response too large.")
        return resp.status, payload

"""SSRF and network safety validation for outbound MCP server URLs.

Enforces:
* HTTPS-only by default (plain HTTP only when the host is explicitly listed in
  the administrator-managed ``llm_mcp.trusted_local_hosts`` config parameter).
* No embedded credentials in URLs (``user:pass@host``).
* DNS resolution and IP validation blocking loopback, private RFC 1918/ULA,
  link-local/cloud metadata (169.254.169.254), multicast, CGNAT, and reserved
  ranges unless explicitly administrator-allowlisted via ``llm_mcp.ssrf_allowlist``.
* Safe HTTP request helper with redirect blocking, strict timeouts, and
  bounded response sizes.
"""

import ipaddress
import socket
from urllib.parse import urlparse

import requests

from odoo import _
from odoo.exceptions import ValidationError

SSRF_ALLOWLIST_PARAM = "llm_mcp.ssrf_allowlist"
TRUSTED_LOCAL_HOSTS_PARAM = "llm_mcp.trusted_local_hosts"
MAX_MCP_PROBE_TIMEOUT = 10
MAX_MCP_PROBE_BYTES = 1024 * 1024  # 1 MiB

_CGNAT_NET = ipaddress.ip_network("100.64.0.0/10")
_METADATA_HOSTS = frozenset(
    {
        "metadata.google.internal",
        "metadata",
        "instance-data",
    }
)


def _csv_param_set(env, key):
    raw = env["ir.config_parameter"].sudo().get_param(key) or ""
    return {item.strip().lower() for item in raw.split(",") if item.strip()}


def _is_ip_allowlisted(ip_obj, allowlist):
    for entry in allowlist:
        try:
            if "/" in entry:
                if ip_obj in ipaddress.ip_network(entry, strict=False):
                    return True
            else:
                if ip_obj == ipaddress.ip_address(entry):
                    return True
        except ValueError:
            continue
    return False


def _is_unsafe_ip(ip_obj):
    if (
        ip_obj.is_private
        or ip_obj.is_loopback
        or ip_obj.is_link_local
        or ip_obj.is_multicast
        or ip_obj.is_reserved
        or ip_obj.is_unspecified
    ):
        return True
    if ip_obj.version == 4 and ip_obj in _CGNAT_NET:
        return True
    return False


def validate_mcp_server_url(env, url, *, resolve_dns=True):
    """Validate an MCP server URL against SSRF and transport safety rules.

    Returns the normalized URL string on success or raises ``ValidationError``.
    """
    raw = (url or "").strip()
    if not raw:
        raise ValidationError(_("Server URL is required."))
    if any(ch in raw for ch in ("\r", "\n", "\t", " ")):
        raise ValidationError(_("Server URL contains invalid whitespace characters."))

    parsed = urlparse(raw)
    scheme = (parsed.scheme or "").lower()
    if scheme not in ("https", "http"):
        raise ValidationError(
            _("Unsupported URL scheme '%s'. Only HTTPS MCP servers are permitted.")
            % (scheme or "(none)")
        )
    if parsed.username or parsed.password:
        raise ValidationError(
            _("Server URL must not contain embedded credentials.")
        )
    hostname = (parsed.hostname or "").strip().lower()
    if not hostname:
        raise ValidationError(_("Server URL must include a valid hostname."))

    allowlist = _csv_param_set(env, SSRF_ALLOWLIST_PARAM)
    trusted_local = _csv_param_set(env, TRUSTED_LOCAL_HOSTS_PARAM)
    host_allowlisted = hostname in allowlist or hostname in trusted_local

    if scheme == "http" and hostname not in trusted_local:
        raise ValidationError(
            _(
                "Plain HTTP is not allowed for MCP servers (use HTTPS). "
                "For local development, an administrator must allowlist the host in '%s'."
            )
            % TRUSTED_LOCAL_HOSTS_PARAM
        )

    if hostname in _METADATA_HOSTS and not host_allowlisted:
        raise ValidationError(
            _("Refused MCP server URL targeting cloud metadata host '%s'.") % hostname
        )

    # Check literal IP first.
    literal_ip = None
    try:
        literal_ip = ipaddress.ip_address(hostname)
    except ValueError:
        literal_ip = None

    resolved_ips = []
    if literal_ip is not None:
        resolved_ips.append(literal_ip)
    elif resolve_dns:
        port = parsed.port or (443 if scheme == "https" else 80)
        try:
            infos = socket.getaddrinfo(hostname, port, type=socket.SOCK_STREAM)
        except socket.gaierror as exc:
            raise ValidationError(
                _("Could not resolve MCP server hostname '%(host)s': %(err)s")
                % {"host": hostname, "err": str(exc)}
            ) from exc
        for info in infos:
            addr = info[4][0]
            try:
                resolved_ips.append(ipaddress.ip_address(addr))
            except ValueError:
                continue
        if not resolved_ips:
            raise ValidationError(
                _("DNS resolution for MCP server hostname '%s' returned no IP addresses.")
                % hostname
            )

    for ip_obj in resolved_ips:
        if _is_unsafe_ip(ip_obj) and not (
            host_allowlisted or _is_ip_allowlisted(ip_obj, allowlist)
        ):
            raise ValidationError(
                _(
                    "Refused MCP server URL '%(host)s': destination IP %(ip)s is in a "
                    "private, loopback, link-local, or reserved network range."
                )
                % {"host": hostname, "ip": str(ip_obj)}
            )

    return raw


def safe_mcp_probe_get(env, url, timeout=MAX_MCP_PROBE_TIMEOUT, max_bytes=MAX_MCP_PROBE_BYTES):
    """Bounded, redirect-blocking GET probe that re-validates SSRF rules."""
    validated = validate_mcp_server_url(env, url, resolve_dns=True)
    response = requests.get(
        validated,
        timeout=min(timeout, MAX_MCP_PROBE_TIMEOUT),
        allow_redirects=False,
        stream=True,
        headers={"Accept": "application/json"},
    )
    if 300 <= response.status_code < 400:
        response.close()
        raise ValidationError(
            _("MCP server endpoint returned a redirect, which is blocked for SSRF safety.")
        )
    chunks = []
    total = 0
    for chunk in response.iter_content(chunk_size=8192):
        total += len(chunk)
        if total > max_bytes:
            response.close()
            raise ValidationError(
                _("MCP server response exceeded the maximum allowed size (%d bytes).")
                % max_bytes
            )
        chunks.append(chunk)
    return response.status_code, b"".join(chunks)

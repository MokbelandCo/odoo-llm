"""Secret storage, actor proof and URL checks for the outbound MCP client.

Per-user OAuth and bearer tokens are encrypted with AES-GCM. The key is derived
from ``database.secret`` and the associated data binds every ciphertext to its
credential row (server id + user id), so a ciphertext copied onto another
user's row does not decrypt.

The *actor* is the tenant user who initiated a chat or run. Per-user MCP calls
authenticate as that user only. The actor is proven either by the HTTP request
that is still bound (session uid equals env uid) or by a signed, expiring token
that trusted server code puts in the context before handing work to a
streaming generator, worker or background job.
"""

import base64
import hashlib
import hmac
import ipaddress
import os
import time
from urllib.parse import urlparse

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from odoo import SUPERUSER_ID

ACTOR_CONTEXT_KEY = "llm_mcp_actor"
ACTOR_TOKEN_DEFAULT_TTL = 3600
CIPHER_PREFIX = "v1:"
LOOPBACK_HOSTS = {"localhost"}


def _database_secret(env):
    secret = env["ir.config_parameter"].sudo().get_param("database.secret")
    if not secret:
        raise RuntimeError("database.secret is not set")
    return secret.encode()


def _derive_key(env, purpose):
    return hmac.new(
        _database_secret(env), f"llm_mcp:{purpose}".encode(), hashlib.sha256
    ).digest()


def encrypt_secret(env, plaintext, associated_data):
    """Encrypt ``plaintext`` for storage. Empty values are stored as False."""
    if not plaintext:
        return False
    nonce = os.urandom(12)
    ciphertext = AESGCM(_derive_key(env, "token-vault")).encrypt(
        nonce, plaintext.encode(), associated_data.encode()
    )
    return CIPHER_PREFIX + base64.urlsafe_b64encode(nonce + ciphertext).decode()


def decrypt_secret(env, stored, associated_data):
    """Return the plaintext, or None when missing, tampered or bound elsewhere."""
    if not stored or not stored.startswith(CIPHER_PREFIX):
        return None
    try:
        raw = base64.urlsafe_b64decode(stored[len(CIPHER_PREFIX) :].encode())
        plaintext = AESGCM(_derive_key(env, "token-vault")).decrypt(
            raw[:12], raw[12:], associated_data.encode()
        )
    except (InvalidTag, ValueError):
        return None
    return plaintext.decode()


def hash_value(value):
    return hashlib.sha256((value or "").encode()).hexdigest()


def mask_secrets(text, *secrets_to_hide):
    """Remove known secret values from text that may reach the UI or logs."""
    text = text or ""
    for secret in secrets_to_hide:
        if secret and len(secret) >= 6:
            text = text.replace(secret, "***")
    return text


# ---------------------------------------------------------------------------
# Actor proof
# ---------------------------------------------------------------------------


def _actor_signature(env, uid, expires_at):
    payload = f"{env.cr.dbname}:{uid}:{expires_at}".encode()
    return hmac.new(_derive_key(env, "actor"), payload, hashlib.sha256).hexdigest()


def sign_actor(env, uid, ttl=None):
    if ttl is None:
        ttl = int(
            env["ir.config_parameter"]
            .sudo()
            .get_param("llm_mcp.actor_token_ttl", ACTOR_TOKEN_DEFAULT_TTL)
        )
    expires_at = int(time.time()) + ttl
    return f"{uid}:{expires_at}:{_actor_signature(env, uid, expires_at)}"


def verify_actor(env, token):
    """Return the uid a valid, unexpired actor token was signed for, else None."""
    if not isinstance(token, str):
        return None
    parts = token.split(":")
    if len(parts) != 3 or not parts[0].isdigit() or not parts[1].isdigit():
        return None
    uid, expires_at, signature = int(parts[0]), int(parts[1]), parts[2]
    if expires_at < time.time():
        return None
    expected = _actor_signature(env, uid, expires_at)
    if not hmac.compare_digest(expected, signature):
        return None
    return uid


def _bound_request_uid():
    """Session uid of the HTTP request bound to this thread, or None."""
    from odoo.http import request

    if not request:
        return None
    session = getattr(request, "session", None)
    return session.uid if session is not None else None


def resolve_actor_uid(env):
    """Uid of the tenant user who initiated this call, or None if unproven.

    * A signed actor token in the context wins. It must be valid, unexpired,
      match the bound request's session user (if any), and match ``env.uid``
      unless the code runs as the superuser (cron or worker handoff).
    * Without a token, a bound request proves the actor only when its session
      user is ``env.uid`` (``with_user()`` to someone else is rejected).
    * Anything else (cron without a token, shell, a swapped user) is unproven.
    """
    token = env.context.get(ACTOR_CONTEXT_KEY)
    request_uid = _bound_request_uid()
    if token:
        uid = verify_actor(env, token)
        if not uid:
            return None
        if request_uid is not None and request_uid != uid:
            return None
        if env.uid not in (uid, SUPERUSER_ID):
            return None
        return uid
    if request_uid and request_uid == env.uid and env.uid != SUPERUSER_ID:
        return env.uid
    return None


# ---------------------------------------------------------------------------
# URL checks
# ---------------------------------------------------------------------------


def is_loopback_host(host):
    host = (host or "").lower()
    if host.startswith("["):
        host = host[1 : host.find("]")]
    else:
        host = host.split(":")[0]
    if host in LOOPBACK_HOSTS:
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def is_secure_url(url):
    """HTTPS, or plain HTTP to a loopback host (local fixtures only)."""
    parsed = urlparse(url or "")
    if parsed.scheme == "https" and parsed.netloc:
        return True
    return parsed.scheme == "http" and is_loopback_host(parsed.netloc)


def canonical_resource(url):
    """RFC 8707 / RFC 9728 canonical resource URI (lower-case scheme and host)."""
    url = (url or "").strip().rstrip("/")
    parsed = urlparse(url)
    if not parsed.scheme:
        return url
    return f"{parsed.scheme.lower()}://{parsed.netloc.lower()}{parsed.path.rstrip('/')}"

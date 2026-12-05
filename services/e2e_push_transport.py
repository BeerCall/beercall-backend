"""Optional loopback push transport for the isolated E2E qualification.

This module is inert unless all of the following hold at process start:

* ``PUSH_SINK_SECRET`` is present exactly as configured (never trimmed) and
  valid ASCII printable;
* ``APP_ENV`` is exactly ``test``;
* ``FIREBASE_CREDENTIALS_PATH`` is absent or exactly empty;
* ``E2E_PUSH_SINK_URL`` is absent or exactly empty, or exactly the literal URL.

Values are never trimmed: a whitespace-only or space-padded value is invalid
configuration, not an absence. Any sink indication outside that frame raises
:class:`SinkConfigurationError` during import, before Firebase credentials could
be initialized. The transport always posts to the literal
``http://notification-sink:8766/deliver`` URL: an environment value can only
confirm it, never redirect the request. Redirects and environment proxies are
disabled, responses are size-bounded and the network timeout is finite.

The module never imports ``services.notifications`` to avoid a cycle and only
returns or raises closed categories. It never logs the secret, token, request
body or response body.
"""
from __future__ import annotations

import json
import os
import re
import urllib.error
import urllib.request
from dataclasses import dataclass

SINK_URL = "http://notification-sink:8766/deliver"
SINK_SECRET_ENV = "PUSH_SINK_SECRET"
SINK_URL_ENV = "E2E_PUSH_SINK_URL"
TIMEOUT_SECONDS = 5.0
MAX_RESPONSE_BYTES = 16 * 1024

TOKEN_RE = re.compile(r"^e2e-notification-[A-Za-z0-9][A-Za-z0-9._:-]{0,199}$")
REJECT_REASONS = frozenset({"unregistered", "invalid_request"})
PENDING_CATEGORIES = frozenset({"authorization", "firebase_error"})


class SinkConfigurationError(ValueError):
    """Fail-closed startup error for an invalid sink configuration."""


class SinkTransportError(RuntimeError):
    """Closed transient transport category, mapped by the caller."""

    def __init__(self, category: str):
        super().__init__("E2E push capture transport failed")
        self.category = category


@dataclass(frozen=True)
class SinkOutcome:
    status: str
    reason: str | None = None


class _RefuseRedirects(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        # No redirect is ever followed: the response stays transient instead.
        return None


# Empty ProxyHandler disables environment proxies so the bearer secret can
# never be routed to another host; the redirect handler refuses 3xx responses.
_OPENER = urllib.request.build_opener(
    urllib.request.ProxyHandler({}),
    _RefuseRedirects(),
)


def _read_secret() -> str | None:
    raw = os.environ.get(SINK_SECRET_ENV)
    if raw is None or raw == "":
        return None
    # Never trim: the sink hashes the exact raw value, including any space,
    # control character or non-ASCII byte, so those values are invalid here.
    if (
        len(raw) > 512
        or not raw.isascii()
        or any(ord(char) < 33 or ord(char) == 127 for char in raw)
    ):
        raise SinkConfigurationError("E2E push capture secret is malformed")
    return raw


def _validate_url() -> None:
    raw = os.environ.get(SINK_URL_ENV)
    if raw is None or raw == "":
        return
    if raw != SINK_URL:
        raise SinkConfigurationError(
            "E2E push capture URL must be the literal sink URL"
        )


def _load_configuration() -> tuple[bool, str | None]:
    raw_url = os.environ.get(SINK_URL_ENV)
    url_present = raw_url is not None and raw_url != ""
    secret = _read_secret()
    if secret is None:
        if url_present:
            raise SinkConfigurationError(
                "E2E push capture URL requires a sink secret"
            )
        return False, None
    _validate_url()
    if os.environ.get("APP_ENV") != "test":
        raise SinkConfigurationError("E2E push capture requires APP_ENV=test")
    credentials = os.environ.get("FIREBASE_CREDENTIALS_PATH")
    if credentials is not None and credentials != "":
        raise SinkConfigurationError(
            "E2E push capture requires an absent or empty FIREBASE_CREDENTIALS_PATH"
        )
    return True, secret


SINK_ENABLED, _SECRET = _load_configuration()


def _parse_response(raw: bytes) -> SinkOutcome:
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise SinkTransportError("invalid_json_response") from None
    if not isinstance(payload, dict):
        raise SinkTransportError("invalid_json_response") from None

    status = payload.get("status")
    if status == "accepted" and set(payload) == {"status"}:
        return SinkOutcome("accepted")
    if status == "rejected" and set(payload) == {"status", "reason"}:
        reason = payload.get("reason")
        if isinstance(reason, str) and reason in REJECT_REASONS:
            return SinkOutcome("rejected", reason)
        raise SinkTransportError("invalid_rejection") from None
    if status == "pending" and set(payload) == {"status", "category"}:
        category = payload.get("category")
        if isinstance(category, str) and category in PENDING_CATEGORIES:
            raise SinkTransportError(category) from None
        raise SinkTransportError("invalid_pending") from None
    raise SinkTransportError("unknown_status") from None


def send_push(
    token: str,
    event_id: str,
    title: str,
    body: str,
    data: dict,
    tag: str | None = None,
    renotify: bool = False,
) -> SinkOutcome:
    """POST one durable message to the isolated sink and map its response.

    The optional Web Push presentation is captured only when a tag is supplied;
    older kinds keep the exact historical five-field payload.
    """
    if not SINK_ENABLED:
        raise SinkTransportError("not_enabled")
    if not isinstance(token, str) or not TOKEN_RE.fullmatch(token):
        # Refused before any network call, without logging the refused value.
        raise SinkTransportError("e2e_token_refused")
    if not isinstance(data, dict):
        raise SinkTransportError("invalid_message")
    if tag is not None:
        if not isinstance(tag, str) or not (1 <= len(tag) <= 200):
            raise SinkTransportError("invalid_message")
        if not isinstance(renotify, bool):
            raise SinkTransportError("invalid_message")

    payload = {
        "token": token,
        "event_id": str(event_id),
        "title": str(title),
        "body": str(body),
        "data": {str(key): str(value) for key, value in (data or {}).items()},
    }
    if tag is not None:
        payload["tag"] = tag
        payload["renotify"] = renotify
    try:
        encoded = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    except (TypeError, ValueError):
        raise SinkTransportError("invalid_message") from None

    request = urllib.request.Request(
        SINK_URL,
        data=encoded,
        method="POST",
        headers={
            "Authorization": f"Bearer {_SECRET}",
            "Content-Type": "application/json; charset=utf-8",
            "Accept": "application/json",
        },
    )
    try:
        with _OPENER.open(request, timeout=TIMEOUT_SECONDS) as response:
            if response.getcode() != 200:
                raise SinkTransportError("http_status")
            raw_response = response.read(MAX_RESPONSE_BYTES + 1)
    except SinkTransportError:
        raise
    except urllib.error.HTTPError:
        raise SinkTransportError("http_status") from None
    except Exception:
        raise SinkTransportError("network") from None

    if len(raw_response) > MAX_RESPONSE_BYTES:
        raise SinkTransportError("response_too_large")
    return _parse_response(raw_response)

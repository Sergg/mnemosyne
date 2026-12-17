"""Google sign-in for installed apps, shared by Google Drive (gdrive.py) and Google Calendar
(google_calendar.py).

One Google client for the app: an OAuth client of type "Desktop app" that the person makes in
Google Cloud (settings `gdrive_client_id` / `gdrive_client_secret`; the APIs it is used for must
be turned on in that project). Each use signs in on its own (an `Account`): its own scope, so
someone who only wants the calendar never grants the whole Drive, and its own refresh token in
`<data_dir>/<file>` (owner read/write only), never in the settings. PKCE, and the browser is
sent back to this backend's own loopback address (a callback route in auth.py LOCAL_PATHS).
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
import secrets
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlencode

import httpx

from ..fsutil import replace_retry

logger = logging.getLogger(__name__)

AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"
REVOKE_URL = "https://oauth2.googleapis.com/revoke"
PENDING_SECONDS = 600  # a sign-in started and not finished is forgotten after this


class GoogleError(Exception):
    """A failure with a message the person can act on (shown as is)."""

    plain = True  # calendar_service shows the message without the exception's name

    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


@dataclass(frozen=True)
class Account:
    """One use of the Google client: what it asks for and where its token is kept."""

    name: str  # "Google Drive", for log lines
    scope: str  # the API scope; "openid email" is added for the account's address
    file: str  # the state file under the data dir
    not_connected: str  # the message when there is no sign-in
    expired: str  # the message when Google no longer takes the refresh token
    error: type[GoogleError] = GoogleError


ClientFactory = Callable[[], httpx.Client]

_lock = threading.Lock()
# state -> (account file, verifier, redirect uri, when)
_pending: dict[str, tuple[str, str, str, float]] = {}
_token: dict[tuple[str, str], tuple[str, float]] = {}  # (file, data dir) -> (token, expires at)


def http() -> httpx.Client:
    """The HTTP client for Google (tests replace it with a mock transport)."""
    return httpx.Client(timeout=httpx.Timeout(60.0, connect=15.0))


def configured(settings) -> bool:
    return bool(settings.gdrive_client_id.strip() and settings.gdrive_client_secret.strip())


def _state_file(acct: Account, settings) -> Path:
    return settings.data_dir / acct.file


def load(acct: Account, settings) -> dict:
    try:
        return json.loads(_state_file(acct, settings).read_text())
    except (OSError, ValueError):
        return {}


def _save(acct: Account, settings, data: dict) -> None:
    path = _state_file(acct, settings)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(data, f)
    replace_retry(tmp, path)


def status(acct: Account, settings) -> dict:
    data = load(acct, settings)
    ok = configured(settings)
    return {
        "configured": ok,
        "connected": bool(data.get("refresh_token")) and ok,
        "email": data.get("email", ""),
    }


def start(acct: Account, settings, redirect_uri: str) -> str:
    """The Google sign-in address to open in a browser."""
    if not configured(settings):
        raise acct.error("Set the Google OAuth client ID and secret first", 409)
    verifier = secrets.token_urlsafe(64)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
    state = secrets.token_urlsafe(24)
    now = time.monotonic()
    with _lock:
        for k in [k for k, v in _pending.items() if now - v[3] > PENDING_SECONDS]:
            del _pending[k]
        _pending[state] = (acct.file, verifier, redirect_uri, now)
    query = {
        "client_id": settings.gdrive_client_id.strip(),
        "redirect_uri": redirect_uri,
        "response_type": "code",
        "scope": f"{acct.scope} openid email",
        "access_type": "offline",
        "prompt": "consent",  # a refresh token every time, also when signing in again
        "code_challenge": challenge.decode().rstrip("="),
        "code_challenge_method": "S256",
        "state": state,
    }
    return f"{AUTH_URL}?{urlencode(query)}"


def finish(
    acct: Account, settings, code: str, state: str, client: ClientFactory | None = None
) -> str:
    """Trade the code from Google's redirect for tokens; returns the account's e-mail."""
    with _lock:
        pending = _pending.get(state)
        if pending is not None and pending[0] == acct.file:
            del _pending[state]
        else:
            pending = None  # unknown, or another use's sign-in (left for its own callback)
    if pending is None:
        raise acct.error("This sign-in expired or was not started here; try again")
    _, verifier, redirect_uri, _ = pending
    with (client or http)() as c:
        r = c.post(
            TOKEN_URL,
            data={
                "code": code,
                "client_id": settings.gdrive_client_id.strip(),
                "client_secret": settings.gdrive_client_secret.strip(),
                "redirect_uri": redirect_uri,
                "grant_type": "authorization_code",
                "code_verifier": verifier,
            },
        )
    if r.status_code != 200:
        raise acct.error(f"Google refused the sign-in: {why(r)}")
    tokens = r.json()
    if not tokens.get("refresh_token"):
        raise acct.error("Google gave no refresh token; sign in again")
    granted = str(tokens.get("scope") or "")
    if granted and acct.scope not in granted.split():
        # The consent screen lets the person untick a scope: the token would be useless.
        raise acct.error(f"The sign-in did not allow {acct.name}; sign in again and allow it")
    email = email_of(tokens.get("id_token", ""))
    _save(acct, settings, {"refresh_token": tokens["refresh_token"], "email": email})
    with _lock:
        _token[(acct.file, str(settings.data_dir))] = (
            tokens["access_token"],
            time.time() + tokens.get("expires_in", 3600),
        )
    return email


def disconnect(acct: Account, settings, client: ClientFactory | None = None) -> None:
    data = load(acct, settings)
    if data.get("refresh_token"):
        try:
            with (client or http)() as c:
                c.post(REVOKE_URL, data={"token": data["refresh_token"]})
        except httpx.HTTPError:
            logger.info("%s token not revoked (offline); forgotten here anyway", acct.name)
    _state_file(acct, settings).unlink(missing_ok=True)
    forget_token(acct, settings)


def forget_token(acct: Account, settings) -> None:
    """Drop the cached access token (Google answered 401 to it)."""
    with _lock:
        _token.pop((acct.file, str(settings.data_dir)), None)


def email_of(id_token: str) -> str:
    """The e-mail in the id token Google just sent over TLS (no signature check needed)."""
    try:
        body = id_token.split(".")[1]
        claims = json.loads(base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)))
        return str(claims.get("email", ""))
    except (IndexError, ValueError):
        return ""


def access_token(acct: Account, settings, client: ClientFactory | None = None) -> str:
    key = (acct.file, str(settings.data_dir))
    with _lock:
        cached = _token.get(key)
    if cached and cached[1] - 60 > time.time():
        return cached[0]
    data = load(acct, settings)
    if not data.get("refresh_token") or not configured(settings):
        raise acct.error(acct.not_connected, 409)
    with (client or http)() as c:
        r = c.post(
            TOKEN_URL,
            data={
                "refresh_token": data["refresh_token"],
                "client_id": settings.gdrive_client_id.strip(),
                "client_secret": settings.gdrive_client_secret.strip(),
                "grant_type": "refresh_token",
            },
        )
    if r.status_code != 200:
        if r.status_code in (400, 401):
            raise acct.error(acct.expired, 409)
        raise acct.error(f"Google did not answer: {why(r)}", 502)
    tok = r.json()
    with _lock:
        _token[key] = (tok["access_token"], time.time() + tok.get("expires_in", 3600))
    return tok["access_token"]


def why(r: httpx.Response) -> str:
    try:
        body = r.json()
        err = body.get("error")
        if isinstance(err, dict):
            return str(err.get("message") or err)
        return str(body.get("error_description") or err or r.text[:200])
    except ValueError:
        return f"HTTP {r.status_code}"

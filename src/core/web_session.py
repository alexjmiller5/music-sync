"""A Spotify web-player session from browser cookies, the way spogo does it.

Ported from https://github.com/openclaw/spogo (MIT, (c) 2026 Peter Steinberger):
cookie -> access token (with the web player's one-time code) -> client token, and the
persisted-query hashes published in the web player's own bundle.
"""

import base64
import hashlib
import hmac
import json
import re
import struct
import time

import httpx

OPEN = "https://open.spotify.com/"
SPCLIENT = "https://spclient.wg.spotify.com"
PATHFINDER = "https://api-partner.spotify.com/pathfinder/v1/query"
CLIENT_TOKEN = "https://clienttoken.spotify.com/v1/clienttoken"
# The web player's current one-time-code secret, as published for spogo and others.
SECRETS = (
    "https://github.com/xyloflake/spot-secrets-go/blob/main/secrets/secretDict.json?raw=true",
    "https://github.com/Thereallo1026/spotify-secrets/blob/main/secrets/secretDict.json?raw=true",
)
FALLBACK = (
    61,
    [
        44,
        55,
        47,
        42,
        70,
        40,
        34,
        114,
        76,
        74,
        50,
        111,
        120,
        97,
        75,
        76,
        94,
        102,
        43,
        69,
        49,
        120,
        118,
        80,
        64,
        78,
    ],
)
AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)


class NotSent(RuntimeError):
    """Refused before the request that matters, so Spotify changed nothing."""


class SessionError(NotSent):
    """No usable web-player session. `ended`: the cookies need replacing."""

    def __init__(self, message: str, ended: bool = False):
        super().__init__(message)
        self.ended = ended


def one_time_code(secret: list[int], now: float) -> str:
    key = "".join(str(value ^ (i % 33 + 9)) for i, value in enumerate(secret)).encode()
    digest = hmac.new(key, struct.pack(">Q", int(now) // 30), hashlib.sha1).digest()
    start = digest[-1] & 15
    return f"{(struct.unpack('>I', digest[start : start + 4])[0] & 0x7FFFFFFF) % 1000000:06d}"


class WebSession:
    """`load` and `save` keep the opened session (a secret) between processes: opening one
    takes five requests, a token lasts an hour and the live lane starts every minute."""

    def __init__(self, sp_dc: str, sp_t: str, http=None, load=dict, save=lambda state: None):
        self._cookies = f"sp_dc={sp_dc}; sp_t={sp_t}"
        self._device = sp_t
        self._http = http or httpx.Client(timeout=30, follow_redirects=True)
        self._save = save
        self._state = load()

    def _fetch(self, method: str, url: str, **kwargs) -> httpx.Response:
        headers = {"User-Agent": AGENT, **kwargs.pop("headers", {})}
        response = self._http.request(method, url, headers=headers, **kwargs)
        response.raise_for_status()
        return response

    def _secret(self) -> tuple[int, list[int]]:
        for url in SECRETS:
            try:
                found = {int(k): v for k, v in self._fetch("GET", url).json().items()}
                return max(found.items())
            except (httpx.HTTPError, ValueError, AttributeError):
                continue
        return FALLBACK

    def _open(self) -> None:
        version, secret = self._secret()
        code = one_time_code(secret, time.time())
        token = self._fetch(
            "GET",
            f"{OPEN}api/token",
            params={
                "reason": "init",
                "productType": "web-player",
                "totp": code,
                "totpServer": code,
                "totpVer": version,
            },
            headers={"Cookie": self._cookies, "Referer": OPEN, "Accept": "application/json"},
        ).json()
        if token.get("isAnonymous") or not token.get("accessToken"):
            raise SessionError("the Spotify browser session has ended", ended=True)
        page = self._fetch("GET", OPEN, headers={"Cookie": self._cookies}).text
        config = re.search(r'<script id="appServerConfig" type="text/plain">([^<]+)<', page)
        bundle = re.search(r'<script[^>]+src="([^"]+/(?:mobile-)?web-player/[^"]+\.js)"', page)
        if not config or not bundle:
            raise SessionError("the Spotify web player page changed")
        version = json.loads(base64.b64decode(config[1]))["clientVersion"].split(".g")[0]
        granted = self._fetch(
            "POST",
            CLIENT_TOKEN,
            headers={"Accept": "application/json"},
            json={
                "client_data": {
                    "client_version": version,
                    "client_id": token["clientId"],
                    "js_sdk_data": {
                        "device_brand": "unknown",
                        "device_model": "unknown",
                        "os": "linux",
                        "os_version": "unknown",
                        "device_id": self._device,
                        "device_type": "computer",
                    },
                }
            },
        ).json()["granted_token"]
        kept = self._state.get("bundle") == bundle[1]
        self._state = {
            "bundle": bundle[1],
            "hashes": self._state["hashes"] if kept else {},
            "expires": min(
                token["accessTokenExpirationTimestampMs"] / 1000,
                time.time() + granted.get("expires_in", 1800),
            ),
            "headers": {
                "Authorization": f"Bearer {token['accessToken']}",
                "Client-Token": granted["token"],
                "Spotify-App-Version": version,
                "app-platform": "WebPlayer",
                "Accept": "application/json",
            },
        }
        self._save(self._state)

    def ready(self) -> dict:
        if time.time() > self._state.get("expires", 0) - 60:
            try:
                self._open()
            except httpx.HTTPStatusError as exc:
                refused = exc.request.url.path == "/api/token" and exc.response.status_code in (
                    400,
                    401,
                    403,
                )
                raise SessionError(
                    f"web session refused: {exc.response.status_code}", ended=refused
                ) from exc
            except (httpx.HTTPError, ValueError, KeyError, TypeError) as exc:
                raise SessionError(f"cannot open a web session: {type(exc).__name__}") from exc
        return self._state["headers"]

    def _send(self, method: str, url: str, **kwargs) -> dict:
        try:
            response = self._fetch(method, url, headers=self.ready(), **kwargs)
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code != 401:
                raise
            self._state["expires"] = 0  # a stale token: refused before anything happened
            response = self._fetch(method, url, headers=self.ready(), **kwargs)
        return response.json() if response.content else {}

    def request(self, method: str, path: str, **kwargs) -> dict:
        """One spclient request; HTTP errors are the caller's to interpret."""
        return self._send(method, SPCLIENT + path, **kwargs)

    def query(self, operation: str, variables: dict) -> dict:
        self.ready()
        extensions = {"persistedQuery": {"version": 1, "sha256Hash": self._hash(operation)}}
        body = self._send(
            "POST",
            PATHFINDER,
            params={
                "operationName": operation,
                "variables": json.dumps(variables),
                "extensions": json.dumps(extensions),
            },
        )
        if body.get("errors") or not body.get("data"):
            raise ValueError(f"Spotify web player refused {operation}")
        return body["data"]

    def _hash(self, operation: str) -> str:
        hashes = self._state["hashes"]
        if operation not in hashes:
            try:
                text = self._fetch("GET", self._state["bundle"]).text
            except httpx.HTTPError as exc:
                raise NotSent("cannot read the web player bundle") from exc
            hashes.update(re.findall(r'"(\w+)","(?:query|mutation)","([a-f0-9]{64})"', text))
            if operation not in hashes:
                raise NotSent(f"the web player no longer publishes {operation}")
            self._save(self._state)
        return hashes[operation]

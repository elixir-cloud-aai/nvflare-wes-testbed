"""Access tokens for the TES of the sites, read or renewed when they are needed.

A site of the sites file names at most one source for its token:

- `token`: one token, as it is, for as long as the hub runs;
- `token_file`: a file that holds the token, read before each request, so that
  whoever renews it (a mounted Secret, a script) needs no restart of the hub;
- `oauth`: tokens from the token endpoint of an OAuth 2.0 provider, with the
  refresh token or the client credentials grant, cached and renewed before
  they expire.

The gateway (proTES) may instead get the access token of the user who
submitted a run (`from_request`, #67): `RequestToken` keeps it in memory for
that run, until it expires, and `FromRequest` stands for the source, with the
gateway's own token, if any, to fall back to.

Secrets come in only at run time: the `oauth` source names the environment
variables that hold the client secret and the refresh token, and takes the
token endpoint from the provider's OpenID Connect discovery. No message of this
module holds a token or a secret. Only the standard library, so that the tests
need nothing else.
"""

import base64
import http.client
import json
import math
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Mapping
from typing import Any, Protocol

# A token goes into a header as it is, so only visible ASCII
TOKEN_PATTERN = re.compile(r"[\x21-\x7e]+")
# Renewed this many seconds before it expires, or at half its lifetime if that's shorter
RENEW_BEFORE = 60.0
# Lifetime assumed for a token whose response doesn't say (`expires_in`), and the longest believed
DEFAULT_LIFETIME = 300.0
MAX_LIFETIME = 86400.0
# Seconds before the provider is asked again after a failed renewal
RETRY_AFTER = 10.0
# A refused token is renewed only if it is at least this many seconds old
MIN_RENEW_INTERVAL = 30.0
TIMEOUT = 10.0
MAX_RESPONSE_SIZE = 1 << 20
GRANT_TYPES = ("refresh_token", "client_credentials")
OAUTH_KEYS = {"issuer", "token_endpoint", "grant_type", "client_id", "client_secret_env", "refresh_token_env", "scope"}
LOOPBACK = {"127.0.0.1", "::1", "localhost"}
# What of an error response may go into a message: the error code of RFC 6749
ERROR_CODE = re.compile(r"[a-z_]{1,64}")
# A submitter's token counts as expired this many seconds before its `exp`, for clock skew and the
# time a request takes
EXPIRY_MARGIN = 30.0
# Once its run is ending, the token still cancels the run's tasks until this many seconds before its `exp`
CLEANUP_MARGIN = 5.0
REFUSED = "The gateway refused the access token of the run's submitter (401): the run can't reach its tasks"


class TokenError(Exception):
    """A token couldn't be had. The message holds no token or secret."""


class TokenExpired(TokenError):
    """The access token of a run's submitter expired, or the gateway refused it: the run can't go on."""


class Http(Protocol):
    """What the `oauth` source needs of HTTP, so that a test can fake it."""

    def get_json(self, url: str) -> tuple[int, Any]:
        """Get a JSON document.

        Args:
            url: Its URL.

        Returns:
            The status code, and the parsed body, or `None` if it isn't JSON.
        """
        ...

    def post_form(self, url: str, form: Mapping[str, str], headers: Mapping[str, str]) -> tuple[int, Any]:
        """Post a form, and get JSON back.

        Args:
            url: The URL.
            form: The fields, sent as `application/x-www-form-urlencoded`.
            headers: More headers, e.g. `Authorization`.

        Returns:
            The status code, and the parsed body, or `None` if it isn't JSON.
        """
        ...


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Follows no redirect: one could take credentials to another host."""

    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        """Refuse to redirect: with no new request, the redirect comes back as the response.

        Args:
            *args: Unused.
            **kwargs: Unused.
        """


class UrllibHttp:
    """`Http` over `urllib`, without redirects, with a timeout and a size limit."""

    def __init__(self, timeout: float = TIMEOUT) -> None:
        """Build the client.

        Args:
            timeout: Seconds to wait for a response.
        """
        self._opener = urllib.request.build_opener(_NoRedirect)
        self._timeout = timeout

    def _send(self, request: urllib.request.Request) -> tuple[int, Any]:
        """Send a request, and parse the response as JSON.

        Args:
            request: The request.

        Returns:
            The status code, and the parsed body, or `None` if it isn't JSON.

        Raises:
            TokenError: There's no response, e.g., the host is out of reach.
        """
        # The message names no URL, which could hold credentials in its user info or query
        try:
            try:
                with self._opener.open(request, timeout=self._timeout) as response:
                    status, body = response.status, response.read(MAX_RESPONSE_SIZE)
            except urllib.error.HTTPError as error:
                status, body = error.code, error.read(MAX_RESPONSE_SIZE)
        except (urllib.error.URLError, http.client.HTTPException, OSError, ValueError) as error:
            raise TokenError(f"No response from the provider: {type(error).__name__}") from None
        try:
            return status, json.loads(body)
        except (ValueError, RecursionError):
            return status, None

    def get_json(self, url: str) -> tuple[int, Any]:
        """Get a JSON document.

        Args:
            url: Its URL.

        Returns:
            The status code, and the parsed body, or `None` if it isn't JSON.
        """
        return self._send(urllib.request.Request(url, headers={"Accept": "application/json"}))

    def post_form(self, url: str, form: Mapping[str, str], headers: Mapping[str, str]) -> tuple[int, Any]:
        """Post a form, and get JSON back.

        Args:
            url: The URL.
            form: The fields, sent as `application/x-www-form-urlencoded`.
            headers: More headers, e.g. `Authorization`.

        Returns:
            The status code, and the parsed body, or `None` if it isn't JSON.
        """
        data = urllib.parse.urlencode(form).encode()
        all_headers = {"Accept": "application/json", "Content-Type": "application/x-www-form-urlencoded", **headers}
        return self._send(urllib.request.Request(url, data=data, headers=all_headers, method="POST"))


def check_url(url: str, what: str) -> None:
    """Check that a URL may carry credentials: `https`, or `http` to this host only.

    Args:
        url: The URL.
        what: What it is, for the message.

    Raises:
        ValueError: It's neither.
    """
    parts = urllib.parse.urlsplit(url)
    try:
        parts.port  # noqa: B018 - raises for a port that isn't a number in range
    except ValueError:
        raise ValueError(f"{what} has an invalid port") from None
    if parts.scheme == "https" and parts.hostname:
        return
    if parts.scheme == "http" and parts.hostname in LOOPBACK:
        return
    raise ValueError(f"{what} must be an https URL")


def check_token(token: str, what: str) -> str:
    """Check that a token can go into a header.

    Args:
        token: The token.
        what: What it is, for the message, which doesn't hold the token.

    Returns:
        The token.

    Raises:
        TokenError: It can't.
    """
    if not TOKEN_PATTERN.fullmatch(token):
        raise TokenError(f"{what} has characters that can't go into a header, or is empty")
    return token


class TokenSource(Protocol):
    """Where the token of a site comes from."""

    #: Whether `invalidate` can lead to another token, so that a `401` is worth a retry
    renewable: bool
    #: Names of the environment variables with its secrets, which the caller may drop from the environment
    env_names: tuple[str, ...]

    def token(self) -> str:
        """Get a token that is valid now.

        Returns:
            The token.
        """
        ...

    def invalidate(self, refused: str) -> None:
        """Forget the cached token if it's the one the TES refused.

        Args:
            refused: The token the TES refused. If another request renewed it
                meanwhile, the new one stays.
        """
        ...


class StaticToken:
    """One token, as it is, from the sites file."""

    renewable = False
    env_names: tuple[str, ...] = ()

    def __init__(self, site: str, token: str) -> None:
        """Check the token.

        Args:
            site: Name of the site.
            token: The token.

        Raises:
            ValueError: It can't go into a header. The message doesn't hold it.
        """
        try:
            self._token = check_token(token, f"The token of site {site}")
        except TokenError as error:
            raise ValueError(str(error)) from None

    def token(self) -> str:
        """Get the token.

        Returns:
            The token.
        """
        return self._token

    def invalidate(self, refused: str) -> None:
        """Do nothing: there's no other token.

        Args:
            refused: Unused.
        """


class FileToken:
    """A token in a file, read before each request."""

    renewable = True
    env_names: tuple[str, ...] = ()

    def __init__(self, site: str, path: str) -> None:
        """Check that the file can be read.

        Args:
            site: Name of the site.
            path: Absolute path of the file.

        Raises:
            ValueError: The path isn't absolute, or the file holds no token
                that can go into a header.
        """
        if not os.path.isabs(path):
            raise ValueError(f"The token file of site {site} must be an absolute path")
        self._site = site
        self._path = path
        try:
            self.token()
        except TokenError as error:
            raise ValueError(str(error)) from None

    def token(self) -> str:
        """Read the token, without surrounding white space.

        Returns:
            The token.

        Raises:
            TokenError: The file can't be read, or holds no token that can go
                into a header.
        """
        try:
            with open(self._path, encoding="utf-8") as file:
                token = file.read(MAX_RESPONSE_SIZE).strip()
        except (OSError, UnicodeDecodeError) as error:
            raise TokenError(f"Can't read the token file of site {self._site}: {type(error).__name__}") from None
        return check_token(token, f"The token file of site {self._site}")

    def invalidate(self, refused: str) -> None:
        """Do nothing: the file is read anew anyway.

        Args:
            refused: Unused.
        """


class OAuthToken:
    """Tokens from an OAuth 2.0 token endpoint, cached and renewed before they expire."""

    renewable = True

    def __init__(
        self,
        site: str,
        config: Mapping[str, Any],
        environ: Mapping[str, str],
        http: Http | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        """Check the configuration, and take the secrets from the environment.

        Args:
            site: Name of the site.
            config: The site's `oauth`: `issuer` (for OpenID Connect discovery)
                or `token_endpoint`, `grant_type` (`refresh_token` or
                `client_credentials`), `client_id`, and the names of the
                environment variables with the secrets, `client_secret_env`
                (required for `client_credentials`) and `refresh_token_env`
                (required for `refresh_token`); optionally `scope`.
            environ: The environment to take the secrets from.
            http: How to reach the provider.
            clock: Seconds, monotonic.

        Raises:
            ValueError: The configuration is incomplete or unknown, a URL is
                not `https`, or a variable it names isn't set. The message
                names variables, never their values.
        """
        what = f"The oauth of site {site}"
        if not isinstance(config, Mapping):
            raise ValueError(f"{what} must be an object")  # noqa: TRY004 - all errors of the sites file are ValueError
        if unknown := sorted(set(config) - OAUTH_KEYS):
            raise ValueError(f"{what} has unknown keys: {unknown}")
        if not all(isinstance(value, str) for value in config.values()):
            raise ValueError(f"{what} must have strings as values")
        if ("issuer" in config) == ("token_endpoint" in config):
            raise ValueError(f"{what} needs either issuer or token_endpoint")
        for key in ("issuer", "token_endpoint"):
            if key in config:
                check_url(config[key], f"{key} of site {site}")
        grant = config.get("grant_type", "")
        if grant not in GRANT_TYPES:
            raise ValueError(f"{what} needs grant_type, one of {list(GRANT_TYPES)}")
        if not config.get("client_id"):
            raise ValueError(f"{what} needs client_id")
        needed = ["client_secret_env"] if grant == "client_credentials" else ["refresh_token_env"]
        for key in needed:
            if key not in config:
                raise ValueError(f"{what} needs {key} for grant_type {grant}")
        secrets: dict[str, str] = {}
        for key in ("client_secret_env", "refresh_token_env"):
            if key in config:
                name = config[key]
                if not environ.get(name):
                    raise ValueError(f"{what} names the variable {name} in {key}, which isn't set")
                secrets[key] = environ[name]
        self._site = site
        self._issuer = config.get("issuer", "")
        self._endpoint = config.get("token_endpoint", "")
        self._grant = grant
        self._client_id = config["client_id"]
        self._scope = config.get("scope", "")
        self._client_secret = secrets.get("client_secret_env", "")
        self._refresh_token = secrets.get("refresh_token_env", "")
        #: Names of the variables with the secrets, which the caller may drop from the environment
        self.env_names = tuple(config[key] for key in ("client_secret_env", "refresh_token_env") if key in config)
        self._http = http or UrllibHttp()
        self._clock = clock
        self._lock = threading.Lock()
        self._token = ""
        self._fetched_at = 0.0
        self._expires_at = 0.0
        self._renew_at = 0.0
        self._retry_at = 0.0

    def _call(self, method: Callable[..., tuple[int, Any]], *args: Any) -> tuple[int, Any]:
        """Call the provider, and name the site if there's no response.

        Args:
            method: A method of `Http`.
            *args: Its arguments.

        Returns:
            What it returns.

        Raises:
            TokenError: There was no response.
        """
        try:
            return method(*args)
        except TokenError as error:
            raise TokenError(f"Site {self._site}: {error}") from None

    def _token_endpoint(self) -> str:
        """Find the token endpoint, by OpenID Connect discovery unless it's configured.

        Returns:
            Its URL.

        Raises:
            TokenError: Discovery failed, or names another issuer, or a token
                endpoint that isn't `https`.
        """
        if self._endpoint:
            return self._endpoint
        url = f"{self._issuer.rstrip('/')}/.well-known/openid-configuration"
        status, body = self._call(self._http.get_json, url)
        if status != 200 or not isinstance(body, dict):
            raise TokenError(f"Discovery for site {self._site} failed with status {status}")
        # OpenID Connect Discovery 1.0, section 4.3
        if body.get("issuer") != self._issuer:
            raise TokenError(f"Discovery for site {self._site} names another issuer")
        endpoint = body.get("token_endpoint")
        if not isinstance(endpoint, str):
            raise TokenError(f"Discovery for site {self._site} names no token endpoint")
        try:
            check_url(endpoint, f"The token endpoint of site {self._site}")
        except ValueError as error:
            raise TokenError(str(error)) from None
        self._endpoint = endpoint
        return endpoint

    def _request(self) -> None:
        """Get a new token from the token endpoint, and keep a new refresh token.

        Raises:
            TokenError: The endpoint refused, or answered with no bearer token.
                The message holds the error code of the response at most.
        """
        form = {"grant_type": self._grant}
        if self._grant == "refresh_token":
            form["refresh_token"] = self._refresh_token
        if self._scope:
            form["scope"] = self._scope
        headers = {}
        if self._client_secret:
            # `client_secret_basic` (RFC 6749, section 2.3.1), with both parts form-encoded
            pair = f"{urllib.parse.quote(self._client_id, safe='')}:{urllib.parse.quote(self._client_secret, safe='')}"
            headers["Authorization"] = f"Basic {base64.b64encode(pair.encode()).decode()}"
        else:
            form["client_id"] = self._client_id
        # Discovery first, so that its time doesn't count against the token's lifetime
        endpoint = self._token_endpoint()
        started = self._clock()
        status, body = self._call(self._http.post_form, endpoint, form, headers)
        if status != 200 or not isinstance(body, dict):
            code = body.get("error") if isinstance(body, dict) else None
            detail = f" ({code})" if isinstance(code, str) and ERROR_CODE.fullmatch(code) else ""
            raise TokenError(f"The token endpoint of site {self._site} answered with status {status}{detail}")
        # Providers that rotate refresh tokens send a new one, and may revoke the old one: keep it
        # even if the rest of the response is unusable
        if self._grant == "refresh_token" and isinstance(body.get("refresh_token"), str) and body["refresh_token"]:
            self._refresh_token = body["refresh_token"]
        if str(body.get("token_type", "")).lower() != "bearer":
            raise TokenError(f"The token endpoint of site {self._site} sent no bearer token")
        access_token = body.get("access_token")
        if not isinstance(access_token, str):
            raise TokenError(f"The token endpoint of site {self._site} sent no access token")
        token = check_token(access_token, f"The access token of site {self._site}")
        lifetime = body.get("expires_in", DEFAULT_LIFETIME)
        if not isinstance(lifetime, int | float) or isinstance(lifetime, bool) or not 0 < lifetime < math.inf:
            lifetime = DEFAULT_LIFETIME
        # Comparisons, not a conversion: an integer too large for a float would overflow
        lifetime = float(min(lifetime, MAX_LIFETIME))
        self._token = token
        self._fetched_at = started
        self._expires_at = started + lifetime
        self._renew_at = started + lifetime - min(RENEW_BEFORE, lifetime / 2)

    def token(self) -> str:
        """Get a token valid for a while yet, from the cache or the token endpoint.

        After a failed renewal, the provider is asked again only after
        `RETRY_AFTER` seconds; meanwhile, and on failure, the cached token is
        used for as long as it is valid.

        Returns:
            The token.

        Raises:
            TokenError: A new one was due, and couldn't be had, and there's no
                valid one left.
        """
        with self._lock:
            now = self._clock()
            usable = bool(self._token) and now < self._expires_at
            if usable and now < self._renew_at:
                return self._token
            if now < self._retry_at:
                if usable:
                    return self._token
                raise TokenError(f"Site {self._site}: the last renewal failed, next try within {RETRY_AFTER:.0f} s")
            try:
                self._request()
            except TokenError:
                # From when it failed: a provider that times out takes about as long
                failed = self._clock()
                self._retry_at = failed + RETRY_AFTER
                # Still valid after a renewal that may have taken a while to fail
                if usable and failed < self._expires_at:
                    return self._token
                raise
            self._retry_at = 0.0
            return self._token

    def invalidate(self, refused: str) -> None:
        """Forget the cached token if it's the refused one, so that the next call gets a new one.

        Args:
            refused: The token the TES refused. If another request renewed it
                meanwhile, the new one stays, so that a refusal costs one
                renewal, not one per request. A token got less than
                `MIN_RENEW_INTERVAL` seconds ago stays too, so that a TES
                that refuses every token doesn't make each poll a renewal.
        """
        with self._lock:
            if self._token == refused and self._clock() - self._fetched_at >= MIN_RENEW_INTERVAL:
                self._token = ""


class RequestToken:
    """The access token of the user who submitted a run, for the gateway, until it expires.

    Kept in memory for the run alone, never written anywhere: neither its
    representation nor any message holds it.
    """

    renewable = False
    env_names: tuple[str, ...] = ()

    def __init__(self, token: str, expires_at: float, clock: Callable[[], float] = time.time) -> None:
        """Check the token.

        Args:
            token: The submitter's access token, already validated.
            expires_at: When it expires (its `exp`), in seconds since the epoch.
            clock: Seconds since the epoch.

        Raises:
            TokenError: It can't go into a header. The message doesn't hold it.
        """
        self._token = check_token(token, "The access token of the run's submitter")
        self._expires_at = expires_at
        self._clock = clock
        self._refused = False
        self._margin = EXPIRY_MARGIN

    def __repr__(self) -> str:
        """Name the source, without the token.

        Returns:
            The representation.
        """
        return f"RequestToken(expires_at={self._expires_text()}, refused={self._refused})"

    def _expires_text(self) -> str:
        """Tell when the token expires.

        Returns:
            The time, in UTC, as ISO 8601.
        """
        return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(self._expires_at))

    __str__ = __repr__

    def ending(self) -> None:
        """Note that the run is ending: its tasks may still be polled and canceled until `CLEANUP_MARGIN`.

        A run fails `EXPIRY_MARGIN` seconds before the token expires, so that
        the token can still cancel the run's tasks at the gateway, which
        shows them to its owner alone.
        """
        self._margin = CLEANUP_MARGIN

    def expired(self) -> bool:
        """Tell whether the token has expired.

        Returns:
            Whether it expires within `EXPIRY_MARGIN` seconds, or has; once the
            run is `ending`, within `CLEANUP_MARGIN` seconds.
        """
        return self._clock() >= self._expires_at - self._margin

    def usable(self) -> bool:
        """Tell whether the token may still be sent.

        Returns:
            Whether the gateway hasn't refused it, and it hasn't expired.
        """
        return not self._refused and not self.expired()

    def token(self) -> str:
        """Get the token, while it's usable.

        Returns:
            The token.

        Raises:
            TokenExpired: It expired, or the gateway refused it.
        """
        if self._refused:
            raise TokenExpired(REFUSED)
        if self.expired():
            raise TokenExpired(
                f"The access token of the run's submitter expired ({self._expires_text()}) before the run ended:"
                " the tasks created with it can't be followed any more. A run that outlasts its submitter's token"
                " needs the gateway's own token alone (token_file or oauth, without from_request)"
            )
        return self._token

    def invalidate(self, refused: str) -> None:
        """Note that the gateway refused the token, which then isn't sent again.

        Args:
            refused: The token the gateway refused.
        """
        if refused == self._token:
            self._refused = True


class FromRequest:
    """The gateway's source `from_request`: each run's submitter's token, then the gateway's own, if any.

    Holds no token itself: the hub keeps a `RequestToken` per run.
    """

    renewable = False

    def __init__(self, fallback: TokenSource | None) -> None:
        """Keep the gateway's own source.

        Args:
            fallback: The source for the tasks of a run created once the
                submitter's token is no longer usable, or `None`.
        """
        self.fallback = fallback
        #: The fallback's secrets, which the caller may drop from the environment
        self.env_names = fallback.env_names if fallback is not None else ()

    def token(self) -> str:
        """Refuse: the token is the run's.

        Raises:
            TokenError: Always.
        """
        raise TokenError("The gateway takes the token of each run's submitter")

    def invalidate(self, refused: str) -> None:
        """Do nothing: the token is the run's.

        Args:
            refused: Unused.
        """


def from_site(
    site: str, config: Mapping[str, Any], environ: Mapping[str, str] | None = None, http: Http | None = None
) -> TokenSource | None:
    """Build the token source of a site from its entry in the sites file.

    Args:
        site: Name of the site.
        config: Its entry in the sites file.
        environ: The environment to take secrets from, by default the process's.
        http: How to reach an OAuth provider.

    Returns:
        The source, or `None` if the site has no token.

    Raises:
        ValueError: More than one source, or a source that can't work.
    """
    given = [key for key in ("token", "token_file", "oauth") if key in config]
    if not given:
        return None
    if len(given) > 1:
        raise ValueError(f"Site {site} has more than one token source: {given}")
    if given[0] != "oauth" and not isinstance(config[given[0]], str):
        raise ValueError(f"The {given[0]} of site {site} must be a string")
    if given[0] == "token":
        return StaticToken(site, config["token"])
    if given[0] == "token_file":
        return FileToken(site, config["token_file"])
    return OAuthToken(site, config["oauth"], os.environ if environ is None else environ, http)

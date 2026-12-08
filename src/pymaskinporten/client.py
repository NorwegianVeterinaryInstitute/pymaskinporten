import threading
from time import monotonic

from pymaskinporten.config import MaskinportenSecrets, load_config
from pymaskinporten.request_token import (
    ApiEnv,
    _resolve_endpoints,
    _resolve_scope,
    request_maskinporten_token,
)


class MaskinportenClient:
    """
    Requests Maskinporten access tokens and reuses each one until shortly before it
    expires. Tokens are cached per scope, so one client can serve several scopes.

    The client is thread-safe: when a cached token has expired, one thread fetches a
    new token and the others asking for the same scope wait for it instead of
    sending their own requests. Calls for other scopes do not wait.

    Args:
        config: The credentials to use. If None, they are read once with
            `load_config()` when the client is created.
        api_env: The Maskinporten environment, "test" or "prod".
        scope: The default scope for `get_token()`. Defaults to `config.SCOPE`.
        refresh_margin: Seconds before the token expires at which to fetch a new one.
        token_url: The token endpoint to call. Defaults to the `api_env` endpoint.
        audience: The JWT audience. Defaults to the `api_env` issuer.

    Raises:
        ValueError: If `api_env` is not "test" or "prod", `scope` is blank, or
            `refresh_margin` is negative.

    Examples:
        client = MaskinportenClient(api_env="prod")
        headers = {"Authorization": f"Bearer {client.get_token()}"}

        # One client, a token per scope; SCOPE need not be set
        client = MaskinportenClient(load_config(read_scope=False), api_env="prod")
        client.get_token("org:api.read")
        client.get_token("org:api.write")
    """

    def __init__(
        self,
        config: MaskinportenSecrets | None = None,
        api_env: ApiEnv = "test",
        *,
        scope: str | None = None,
        refresh_margin: float = 10,
        token_url: str | None = None,
        audience: str | None = None,
    ) -> None:
        if refresh_margin < 0:
            raise ValueError(f"refresh_margin must be >= 0, got {refresh_margin!r}")
        self._token_url, self._audience = _resolve_endpoints(
            api_env, token_url, audience
        )
        self._config = config if config is not None else load_config()
        # Check a given default scope now; a missing one only fails in get_token(),
        # since every call may name its own scope
        self._scope = _resolve_scope(self._config, scope) if scope is not None else None
        self._api_env: ApiEnv = api_env
        self._refresh_margin = refresh_margin
        # Guards _scope_locks, _generation and writes to _tokens; each scope's lock
        # guards its fetch, so a slow fetch for one scope never blocks a cache hit
        # for another
        self._lock = threading.Lock()
        self._scope_locks: dict[str, threading.Lock] = {}
        # Bumped by clear_cache(), so a fetch that started before it isn't cached
        self._generation = 0
        # scope -> (token, monotonic time at which to fetch a new one)
        self._tokens: dict[str, tuple[str, float]] = {}

    def get_token(self, scope: str | None = None) -> str:
        """
        Returns a valid access token for `scope`, fetching a new one if the cached
        one is missing or about to expire.

        Args:
            scope: The space-delimited scopes to request. Defaults to the client's
                `scope`, then to `config.SCOPE`.

        Raises:
            ValueError: If no scope is given or configured, or `scope` is blank.
            MaskinportenTokenError: If a new token is needed and the request fails.
        """
        scope = _resolve_scope(
            self._config, scope if scope is not None else self._scope
        )
        with self._scope_lock(scope):
            cached = self._tokens.get(scope)
            if cached is not None and monotonic() < cached[1]:
                return cached[0]
            # Count the lifetime from before the request, so network time can
            # only make the cached token expire early, never late
            requested_at = monotonic()
            generation = self._generation
            token, expires_in = request_maskinporten_token(
                self._api_env,
                config=self._config,
                token_url=self._token_url,
                audience=self._audience,
                scope=scope,
            )
            with self._lock:
                if self._generation == generation:
                    self._tokens[scope] = (
                        token,
                        requested_at + max(0, expires_in - self._refresh_margin),
                    )
            return token

    def _scope_lock(self, scope: str) -> threading.Lock:
        with self._lock:
            return self._scope_locks.setdefault(scope, threading.Lock())

    def clear_cache(self) -> None:
        """Drops the cached tokens, so the next `get_token()` fetches new ones."""
        with self._lock:
            self._generation += 1
            self._tokens.clear()

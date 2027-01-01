import os
from abc import ABC, abstractmethod
from urllib.parse import urlencode

import requests
import structlog

from game_scanner.db import load_state, save_state
from game_scanner.errors import (
    NoSearchMatchesError,
    SearchQuotaExceededError,
    SearchAPIError,
)

logger = structlog.get_logger()


class SearchProvider(ABC):
    """Base class for web search providers."""

    @abstractmethod
    def search(self, query: str, site: str | None = None) -> dict:
        """
        Execute a web search.

        Args:
            query: The search query string.
            site: Optional domain to restrict results to.

        Returns:
            dict with key "items", a list of dicts each having "title" and "link".

        Raises:
            NoSearchMatchesError: No results found.
            SearchQuotaExceededError: Rate/quota limit hit.
            SearchAPIError: Other API error.
        """
        ...


class BraveSearchProvider(SearchProvider):
    """Brave Web Search API provider."""

    BASE_URL = "https://api.search.brave.com/res/v1/web/search"

    def __init__(self):
        self.api_key = os.environ["BRAVE_API_KEY"]

    def search(self, query: str, site: str | None = None) -> dict:
        q = f"{query} site:{site}" if site else query

        headers = {
            "Accept": "application/json",
            "Accept-Encoding": "gzip",
            "X-Subscription-Token": self.api_key,
        }
        res = requests.get(self.BASE_URL, params={"q": q}, headers=headers)

        if res.status_code == 429:
            raise SearchQuotaExceededError("Brave API rate limit exceeded")
        if res.status_code != 200:
            raise SearchAPIError(res.status_code, res.text)

        data = res.json()
        results = data.get("web", {}).get("results", [])

        if not results:
            raise NoSearchMatchesError(query)

        items = [{"title": r["title"], "link": r["url"]} for r in results]
        return {"items": items}


class _JSONSearchProvider(SearchProvider):
    """Shared behaviour of APIs that take a JSON POST and return a result list."""

    URL: str
    KEY_ENV: str
    QUOTA_STATUSES: set[int]
    RESULTS_FIELD = "results"
    LINK_FIELD = "url"
    TIMEOUT = 10

    def __init__(self):
        self.api_key = os.environ[self.KEY_ENV]

    @abstractmethod
    def _payload(self, query: str, site: str | None) -> dict: ...

    @staticmethod
    def _has_words(title: str | None) -> bool:
        """Rule out missing titles and bare prices or ratings, e.g. "23.50"."""
        return any(c.isalpha() for c in title or "")

    def _is_quota_error(self, res: requests.Response) -> bool:
        return res.status_code in self.QUOTA_STATUSES

    def _raise_for_error(self, res: requests.Response) -> None:
        if res.status_code != 200:
            raise SearchAPIError(res.status_code, res.text)

    def search(self, query: str, site: str | None = None) -> dict:
        res = requests.post(
            self.URL,
            json=self._payload(query, site),
            headers={"Authorization": f"Bearer {self.api_key}"},
            timeout=self.TIMEOUT,
        )
        if self._is_quota_error(res):
            raise SearchQuotaExceededError(f"{self.URL}: {res.status_code} {res.text}")
        self._raise_for_error(res)
        try:
            results = res.json().get(self.RESULTS_FIELD, [])
        except ValueError:
            raise SearchAPIError(res.status_code, f"not JSON: {res.text[:200]}") from None

        # Callers read the BGG id from the URL path, so enforce the path here too.
        items = [
            {"title": r["title"], "link": r[self.LINK_FIELD]}
            for r in results
            if self._has_words(r.get("title")) and (not site or f"{site}/" in r[self.LINK_FIELD])
        ]
        if not items:
            raise NoSearchMatchesError(query)
        return {"items": items}


class ExaSearchProvider(_JSONSearchProvider):
    """Exa search API provider."""

    URL = "https://api.exa.ai/search"
    KEY_ENV = "EXA_API_KEY"
    QUOTA_STATUSES = {402, 429}

    def _payload(self, query, site):
        payload = {"query": query, "type": "lite", "numResults": 10}
        if site:
            payload["includeDomains"] = [site]
        return payload


class TavilySearchProvider(_JSONSearchProvider):
    """Tavily search API provider."""

    URL = "https://api.tavily.com/search"
    KEY_ENV = "TAVILY_API_KEY"
    QUOTA_STATUSES = {429, 432, 433}

    def _payload(self, query, site):
        payload = {"query": query, "search_depth": "basic", "max_results": 10}
        if site:
            payload["include_domains"] = [site.split("/")[0]]
        return payload


class BrightDataSearchProvider(_JSONSearchProvider):
    """Google results through the Bright Data SERP API.

    Free credits have no automatic stop: an unfunded account goes negative and
    is suspended. Set a usage limit on the zone to prevent that.
    """

    URL = "https://api.brightdata.com/request"
    KEY_ENV = "BRIGHTDATA_API_KEY"
    QUOTA_STATUSES = {429}
    QUOTA_CODES = {
        "client_10020",  # account suspended
        "client_10100",  # zone usage limit
        "client_10110",  # account rate limit
        "bucket_rate_limit",
        "sr_rate_limit",
    }
    RESULTS_FIELD = "organic"
    LINK_FIELD = "link"
    TIMEOUT = 15  # fetches a live results page

    def __init__(self):
        super().__init__()
        self.zone = os.environ["BRIGHTDATA_ZONE"]

    def _payload(self, query, site):
        q = f"{query} site:{site}" if site else query
        return {
            "zone": self.zone,
            "url": f"https://www.google.com/search?{urlencode({'q': q})}",
            "format": "raw",
            "data_format": "parsed_light",
        }

    def _is_quota_error(self, res):
        return (
            super()._is_quota_error(res)
            or self._error_code(res) in self.QUOTA_CODES
        )

    def _raise_for_error(self, res):
        # Errors can arrive with HTTP 200, described only in the headers
        code = self._error_code(res)
        if code:
            headers = res.headers
            message = headers.get("x-brd-error") or headers.get("x-brd-err-msg")
            raise SearchAPIError(code, message or res.text)
        super()._raise_for_error(res)

    @staticmethod
    def _error_code(res):
        return res.headers.get("x-brd-error-code") or res.headers.get("x-brd-err-code")


STATE_KEY = "search_provider"


class RotatingSearchProvider(SearchProvider):
    """Uses one provider until its quota is hit, then moves on to the next.

    The active provider is persisted so that restarts and new serverless
    instances continue with it. The last resort only answers when all others
    are out of quota, and never becomes the active provider.
    """

    def __init__(self, providers: dict[str, SearchProvider], last_resort: str | None = None):
        self.providers = providers
        self.last_resort = last_resort
        self.rotation = [name for name in providers if name != last_resort]
        self.active = self.rotation[0]
        try:
            saved = load_state(STATE_KEY).get("active")
        except Exception as e:
            logger.error("failed to load active search provider", error=str(e))
        else:
            if saved in self.rotation:
                self.active = saved

    def search(self, query: str, site: str | None = None) -> dict:
        start = self.rotation.index(self.active)
        names = self.rotation[start:] + self.rotation[:start]
        if self.last_resort in self.providers:
            names.append(self.last_resort)
        quota_error = None
        for name in names:
            try:
                result = self.providers[name].search(query, site=site)
            except SearchQuotaExceededError as e:
                logger.warning("search quota hit, rotating", provider=name)
                quota_error = e
            except NoSearchMatchesError:
                self._activate(name)
                raise
            except (SearchAPIError, requests.RequestException) as e:
                if quota_error is None:
                    raise
                logger.warning("fallback search failed", provider=name, error=repr(e))
            else:
                self._activate(name)
                return {**result, "provider": name}
        raise quota_error

    def _activate(self, name: str) -> None:
        if name in (self.active, self.last_resort):
            return
        self.active = name
        logger.info("switched search provider", provider=name)
        try:
            save_state(STATE_KEY, {"active": name})
        except Exception as e:
            logger.error("failed to save active search provider", error=str(e))


# Rotation order, with the env vars each provider needs.
# Tavily is left out: it returns unrelated pages for barcodes, giving wrong games.
_PROVIDERS = {
    "brave": (BraveSearchProvider, ["BRAVE_API_KEY"]),
    "exa": (ExaSearchProvider, ["EXA_API_KEY"]),
}
# Misses some games, so only used when the whole rotation is out of quota
_LAST_RESORT = "brightdata"
_LAST_RESORT_ENV = ["BRIGHTDATA_API_KEY", "BRIGHTDATA_ZONE"]

_provider_instance: RotatingSearchProvider | None = None


def get_search_provider() -> RotatingSearchProvider:
    """Return the search provider singleton, rotating over all configured APIs.

    SEARCH_PROVIDER (default: "brave") is the one to start with. Providers
    without credentials are left out.
    """
    global _provider_instance
    if _provider_instance is None:
        first = (os.environ.get("SEARCH_PROVIDER") or "brave").lower()
        names = list(_PROVIDERS)
        if first not in names:
            raise ValueError(f"Unknown search provider '{first}'. Available: {names}")
        start = names.index(first)
        providers = {}
        for name in names[start:] + names[:start]:
            provider_cls, env_vars = _PROVIDERS[name]
            if all(os.environ.get(var) for var in env_vars):
                providers[name] = provider_cls()
        if not providers:
            raise ValueError("No search provider credentials configured")
        if all(os.environ.get(var) for var in _LAST_RESORT_ENV):
            providers[_LAST_RESORT] = BrightDataSearchProvider()
        _provider_instance = RotatingSearchProvider(providers, last_resort=_LAST_RESORT)
        logger.info("initialized search providers", providers=list(providers))
    return _provider_instance

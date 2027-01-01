from unittest.mock import MagicMock, patch

import pytest
import requests

from game_scanner import search_provider as sp
from game_scanner.errors import (NoSearchMatchesError, SearchAPIError,
                                 SearchQuotaExceededError)

BGG_SITE = "boardgamegeek.com/boardgame"
BGG_URL = "https://boardgamegeek.com/boardgame/167355/nemesis"
KEYS = ["BRAVE_API_KEY", "EXA_API_KEY", "TAVILY_API_KEY", "BRIGHTDATA_API_KEY", "BRIGHTDATA_ZONE"]


class FakeProvider:
    def __init__(self, error=None):
        self.error = error
        self.calls = 0

    def search(self, query, site=None):
        self.calls += 1
        if self.error:
            raise self.error
        return {"items": [{"title": query, "link": BGG_URL}]}


@pytest.fixture(autouse=True)
def state():
    """Replace Firestore with an in-memory store."""
    store = {}
    with patch.object(sp, "load_state", side_effect=lambda key: store.get(key, {})), \
         patch.object(sp, "save_state", side_effect=store.__setitem__):
        yield store


def _quota():
    return SearchQuotaExceededError("limit")


def _rotation(**errors):
    providers = {name: FakeProvider(error) for name, error in errors.items()}
    return sp.RotatingSearchProvider(providers), providers


def test_stays_on_first_provider_while_it_works(state):
    rotation, providers = _rotation(a=None, b=None)
    assert rotation.search("q")["provider"] == "a"
    assert providers["b"].calls == 0
    assert state == {}


def test_quota_retries_on_next_and_remembers_it():
    rotation, providers = _rotation(a=_quota(), b=None)
    assert rotation.search("q")["provider"] == "b"
    rotation.search("q2")
    assert providers["a"].calls == 1
    assert providers["b"].calls == 2


def test_active_provider_survives_restart():
    _rotation(a=_quota(), b=None)[0].search("q")
    restarted, providers = _rotation(a=None, b=None)
    assert restarted.search("q")["provider"] == "b"
    assert providers["a"].calls == 0


def test_rotation_wraps_around():
    rotation, providers = _rotation(a=_quota(), b=None)
    rotation.search("q")
    providers["a"].error, providers["b"].error = None, _quota()
    assert rotation.search("q")["provider"] == "a"


def test_all_exhausted_raises_quota_after_one_try_each(state):
    rotation, providers = _rotation(a=_quota(), b=_quota())
    with pytest.raises(SearchQuotaExceededError):
        rotation.search("q")
    assert [p.calls for p in providers.values()] == [1, 1]
    assert state == {}


@pytest.mark.parametrize("error", [SearchAPIError(401, "bad key"), requests.Timeout()])
def test_broken_fallback_is_skipped(error):
    rotation, _ = _rotation(a=_quota(), b=error, c=None)
    assert rotation.search("q")["provider"] == "c"


def test_api_error_on_active_provider_does_not_rotate():
    rotation, providers = _rotation(a=SearchAPIError(500, "down"), b=None)
    with pytest.raises(SearchAPIError):
        rotation.search("q")
    assert providers["b"].calls == 0


def test_no_matches_on_fallback_still_remembers_it():
    rotation, providers = _rotation(a=_quota(), b=NoSearchMatchesError("q"))
    for _ in range(2):
        with pytest.raises(NoSearchMatchesError):
            rotation.search("q")
    assert providers["a"].calls == 1


def test_state_store_failure_does_not_break_search():
    with patch.object(sp, "load_state", side_effect=RuntimeError), \
         patch.object(sp, "save_state", side_effect=RuntimeError):
        rotation, providers = _rotation(a=_quota(), b=None)
        rotation.search("q")
        rotation.search("q")
    assert providers["a"].calls == 1


def test_unknown_saved_provider_is_ignored(state):
    state[sp.STATE_KEY] = {"active": "removed"}
    rotation, _ = _rotation(a=None)
    assert rotation.search("q")["provider"] == "a"


def _configured(monkeypatch, **env):
    for key in [*KEYS, "SEARCH_PROVIDER"]:
        monkeypatch.delenv(key, raising=False)
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr(sp, "_provider_instance", None)
    return list(sp.get_search_provider().providers)


def test_only_providers_with_keys_are_used(monkeypatch):
    names = _configured(monkeypatch, BRAVE_API_KEY="x", EXA_API_KEY="", TAVILY_API_KEY="x",
                        SEARCH_PROVIDER="")
    assert names == ["brave"]


def test_search_provider_env_picks_the_start(monkeypatch):
    names = _configured(monkeypatch, **dict.fromkeys(KEYS, "x"), SEARCH_PROVIDER="exa")
    assert names == ["exa", "brave", "brightdata"]


@pytest.mark.parametrize("env", [{}, {"BRAVE_API_KEY": "x", "SEARCH_PROVIDER": "nope"}])
def test_bad_configuration_raises(monkeypatch, env):
    with pytest.raises(ValueError):
        _configured(monkeypatch, **env)


@pytest.fixture(params=[("EXA_API_KEY", "ExaSearchProvider"),
                        ("TAVILY_API_KEY", "TavilySearchProvider")])
def provider(request, monkeypatch):
    key, cls = request.param
    monkeypatch.setenv(key, "fake")
    return getattr(sp, cls)()


def _post(status=200, results=()):
    response = MagicMock(status_code=status, text="error")
    response.json.return_value = {"results": list(results)}
    return patch("game_scanner.search_provider.requests.post", return_value=response)


def test_site_search_keeps_only_matching_pages(provider):
    results = [
        {"title": "Publisher", "url": "https://boardgamegeek.com/boardgamepublisher/1/x"},
        {"title": None, "url": "https://boardgamegeek.com/boardgame/1/untitled"},
        {"title": "Nemesis", "url": BGG_URL},
    ]
    with _post(results=results):
        result = provider.search("nemesis", site=BGG_SITE)
    assert result == {"items": [{"title": "Nemesis", "link": BGG_URL}]}


def test_no_results_raises(provider):
    with _post(), pytest.raises(NoSearchMatchesError):
        provider.search("nothing")


def test_server_error_raises_api_error(provider):
    with _post(status=500), pytest.raises(SearchAPIError):
        provider.search("q")


@pytest.mark.parametrize("cls,status", [
    ("ExaSearchProvider", 402), ("ExaSearchProvider", 429),
    ("TavilySearchProvider", 429), ("TavilySearchProvider", 432),
    ("TavilySearchProvider", 433),
])
def test_quota_statuses(monkeypatch, cls, status):
    monkeypatch.setenv("EXA_API_KEY", "x")
    monkeypatch.setenv("TAVILY_API_KEY", "x")
    with _post(status=status), pytest.raises(SearchQuotaExceededError):
        getattr(sp, cls)().search("q")


@pytest.fixture
def brightdata(monkeypatch):
    monkeypatch.setenv("BRIGHTDATA_API_KEY", "fake")
    monkeypatch.setenv("BRIGHTDATA_ZONE", "zone1")
    return sp.BrightDataSearchProvider()


def _brightdata_response(status=200, headers=None, **body):
    response = MagicMock(status_code=status, text="error", headers=headers or {})
    response.json.return_value = body
    return patch("game_scanner.search_provider.requests.post", return_value=response)


def test_brightdata_searches_google_within_site(brightdata):
    organic = [{"title": "Nemesis", "link": BGG_URL},
               {"title": "Publisher", "link": "https://boardgamegeek.com/boardgamepublisher/1/x"}]
    with _brightdata_response(organic=organic) as post:
        result = brightdata.search("nemesis & co", site=BGG_SITE)
    assert result == {"items": [{"title": "Nemesis", "link": BGG_URL}]}
    payload = post.call_args.kwargs["json"]
    assert payload["zone"] == "zone1"
    assert payload["url"] == ("https://www.google.com/search?"
                              "q=nemesis+%26+co+site%3Aboardgamegeek.com%2Fboardgame")


def test_brightdata_no_results(brightdata):
    with _brightdata_response(organic=[]), pytest.raises(NoSearchMatchesError):
        brightdata.search("nothing")


@pytest.mark.parametrize("status,code", [
    (429, None),
    (502, "client_10100"),  # zone usage limit
    (407, "client_10020"),  # account suspended
])
def test_brightdata_quota_errors(brightdata, status, code):
    headers = {"x-brd-err-code": code} if code else {}
    with _brightdata_response(status, headers), pytest.raises(SearchQuotaExceededError):
        brightdata.search("q")


@pytest.mark.parametrize("status", [401, 407, 502])
def test_brightdata_other_errors_are_not_quota(brightdata, status):
    with _brightdata_response(status), pytest.raises(SearchAPIError):
        brightdata.search("q")


def test_brightdata_drops_titles_without_words(brightdata):
    organic = [{"title": "23.50", "link": "/goto?url=x"},
               {"title": "Nova Luna", "link": "/goto?url=y"}]
    with _brightdata_response(organic=organic):
        result = brightdata.search("4250231725357")
    assert result == {"items": [{"title": "Nova Luna", "link": "/goto?url=y"}]}


@pytest.mark.parametrize("status", [200, 429, 502])
@pytest.mark.parametrize("header,code", [
    ("x-brd-error-code", "sr_rate_limit"),
    ("x-brd-error-code", "bucket_rate_limit"),
    ("x-brd-err-code", "client_10110"),
    ("x-brd-err-code", "client_10100"),
])
def test_brightdata_limit_codes_count_as_quota_whatever_the_status(brightdata, status, header, code):
    with _brightdata_response(status, {header: code}), pytest.raises(SearchQuotaExceededError):
        brightdata.search("q")


def test_brightdata_error_sent_as_success_is_an_api_error(brightdata):
    headers = {"x-brd-error-code": "unexpected_q", "x-brd-error": "Search query mismatch"}
    with _brightdata_response(200, headers), pytest.raises(SearchAPIError) as e:
        brightdata.search("q")
    assert e.value.error_code == "unexpected_q"
    assert e.value.error_message == "Search query mismatch"


def test_unreadable_reply_is_an_api_error(brightdata, provider):
    for p in (brightdata, provider):
        response = MagicMock(status_code=200, text="", headers={})
        response.json.side_effect = requests.exceptions.JSONDecodeError("bad", "", 0)
        with patch("game_scanner.search_provider.requests.post", return_value=response), \
             pytest.raises(SearchAPIError):
            p.search("q")


def _with_last_resort(**errors):
    providers = {name: FakeProvider(error) for name, error in errors.items()}
    return sp.RotatingSearchProvider(providers, last_resort="z"), providers


def test_last_resort_is_tried_after_every_other_provider(state):
    state[sp.STATE_KEY] = {"active": "b"}
    rotation, providers = _with_last_resort(a=None, b=_quota(), z=None)
    assert rotation.search("q")["provider"] == "a"
    assert providers["z"].calls == 0


def test_last_resort_never_becomes_the_active_provider(state):
    rotation, providers = _with_last_resort(a=_quota(), b=_quota(), z=None)
    assert rotation.search("q")["provider"] == "z"
    assert state == {}
    providers["a"].error = None
    assert rotation.search("q")["provider"] == "a"


def test_saved_last_resort_is_ignored(state):
    state[sp.STATE_KEY] = {"active": "z"}
    rotation, _ = _with_last_resort(a=None, z=None)
    assert rotation.search("q")["provider"] == "a"


def test_broken_last_resort_reports_the_quota_error():
    rotation, _ = _with_last_resort(a=_quota(), z=SearchAPIError("unexpected_q", "x"))
    with pytest.raises(SearchQuotaExceededError):
        rotation.search("q")


def test_last_resort_cannot_be_the_starting_provider(monkeypatch):
    with pytest.raises(ValueError):
        _configured(monkeypatch, **dict.fromkeys(KEYS, "x"), SEARCH_PROVIDER="brightdata")

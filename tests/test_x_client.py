import asyncio
from types import SimpleNamespace

import pytest

from x_client import OfficialXAPIClient, SocialDataClient, XAPIClient, _make_title


def test_make_title_truncates_long_text():
    title = _make_title("x" * 120)
    assert len(title) == 96
    assert title.endswith("...")


def _tweet(tweet_id, **fields):
    return {"id_str": tweet_id, "full_text": f"tweet {tweet_id}", **fields}


def _social_client(responses, **cfg):
    """SocialData client with a stubbed HTTP layer; `responses` are returned in order."""
    client = SocialDataClient({"socialdata_api_key": "k", "retry_backoff_base_seconds": 0, **cfg})
    client._session = object()
    client._user_cache["id:123"] = {"id": "123", "username": "example", "name": "Ex"}
    calls = []

    async def fake_request_json(path, params):
        calls.append((path, params))
        r = responses.pop(0)
        if isinstance(r, Exception):
            raise r
        return r

    client._request_json = fake_request_json
    return client, calls


def test_normalize_post_maps_socialdata_fields():
    client, _ = _social_client(
        [
            {
                "tweets": [
                    {
                        "id_str": "999",
                        "text": None,
                        "full_text": "Long $NVDA because AI demand is strong",
                        "tweet_created_at": "2026-01-01T00:00:00.000000Z",
                        "favorite_count": 10,
                        "views_count": 500,
                        "in_reply_to_status_id_str": None,
                        "is_quote_status": True,
                        "quoted_status_id_str": "555",
                        "retweeted_status": None,
                    }
                ],
                "next_cursor": "c",
            }
        ]
    )

    [post] = asyncio.run(client.fetch_recent_posts("123"))

    assert post["post_id"] == "999"
    assert post["post_url"] == "https://x.com/example/status/999"
    assert post["title"] == post["text"] == "Long $NVDA because AI demand is strong"
    assert post["published_at"] == "2026-01-01T00:00:00.000000Z"
    assert post["metrics"]["like_count"] == 10
    assert post["metrics"]["impression_count"] == 500
    assert post["referenced_tweets"] == [{"type": "quoted", "id": "555"}]


def test_fetch_filters_retweets_and_replies():
    client, _ = _social_client(
        [
            {
                "tweets": [
                    _tweet("3"),
                    _tweet("2", retweeted_status={"id_str": "9"}),
                    _tweet("1", in_reply_to_status_id_str="8"),
                ]
            }
        ]
    )
    assert [p["post_id"] for p in asyncio.run(client.fetch_recent_posts("123"))] == ["3"]


def test_first_poll_takes_latest_then_searches_since_previous_poll():
    client, calls = _social_client(
        [{"tweets": [_tweet("3"), _tweet("2"), _tweet("1")], "next_cursor": "c"}, {"tweets": []}],
        max_results=2,
        search_overlap_seconds=2700,
    )

    assert [p["post_id"] for p in asyncio.run(client.fetch_recent_posts("123"))] == ["3", "2"]
    first_started = client._last_poll_started["123"]
    assert asyncio.run(client.fetch_recent_posts("123")) == []

    assert calls == [
        ("/twitter/search", {"query": "from:example -filter:replies", "type": "Latest"}),
        (
            "/twitter/search",
            {"query": f"from:example since_time:{int(first_started) - 2700} -filter:replies", "type": "Latest"},
        ),
    ]


def test_search_follows_pages_until_empty_and_keeps_replies_when_wanted():
    client, calls = _social_client(
        [
            {"tweets": [_tweet("3")], "next_cursor": "c1"},
            {"tweets": [_tweet("2", in_reply_to_status_id_str="8")], "next_cursor": "c2"},
            {"tweets": [], "next_cursor": "c3"},
        ],
        exclude_replies=False,
        search_max_pages=5,
    )
    client._last_poll_started["123"] = 1_000_000

    posts = asyncio.run(client.fetch_recent_posts("123"))

    assert [p["post_id"] for p in posts] == ["3", "2"]
    assert [params.get("cursor") for _, params in calls] == [None, "c1", "c2"]
    assert "-filter:replies" not in calls[0][1]["query"]


def test_failed_search_keeps_previous_poll_time():
    client, _ = _social_client([_http_error(402)])
    client._last_poll_started["123"] = 1_000_000

    with pytest.raises(Exception):
        asyncio.run(client.fetch_recent_posts("123"))
    assert client._last_poll_started["123"] == 1_000_000


def test_resolve_user_by_username_and_unknown():
    client, calls = _social_client(
        [{"id_str": "77", "screen_name": "Someone", "name": "S"}, _http_error(404), _http_error(410)]
    )
    expected = {"id": "77", "username": "Someone", "name": "S"}

    assert asyncio.run(client.resolve_user({"username": "@someone"})) == expected
    assert asyncio.run(client.resolve_user({"user_id": "77"})) == expected  # cached
    assert asyncio.run(client.resolve_user({"username": "nobody"})) is None
    with pytest.raises(Exception):
        asyncio.run(client.resolve_user({"username": "other"}))
    assert calls[0][0] == "/twitter/user/someone"


def test_official_client_normalizes_v2_post():
    client = OfficialXAPIClient({"bearer_token": "test"})
    client._user_cache["id:123"] = {"id": "123", "username": "example", "name": "Example"}

    post = client._normalize_post({"id": "999", "text": "hi", "created_at": "2026-01-01T00:00:00.000Z"}, "123")

    assert post["post_url"] == "https://x.com/example/status/999"
    assert post["published_at"] == "2026-01-01T00:00:00.000Z"


def test_xapiclient_requires_a_credential():
    with pytest.raises(ValueError):
        XAPIClient({})


def test_xapiclient_uses_only_configured_clients():
    assert [type(c) for c in XAPIClient({"socialdata_api_key": "k"}).clients] == [SocialDataClient]
    assert [type(c) for c in XAPIClient({"bearer_token": "t"}).clients] == [OfficialXAPIClient]
    assert [type(c) for c in XAPIClient({"socialdata_api_key": "k", "bearer_token": "t"}).clients] == [
        SocialDataClient,
        OfficialXAPIClient,
    ]


def test_xapiclient_falls_back_to_official_on_primary_failure():
    client = XAPIClient({"socialdata_api_key": "k", "bearer_token": "t"})
    primary, fallback = client.clients

    async def primary_fetch(user_id):
        raise RuntimeError("SocialData down")

    async def fallback_fetch(user_id):
        return [{"post_id": "1"}]

    primary.fetch_recent_posts = primary_fetch
    fallback.fetch_recent_posts = fallback_fetch

    assert asyncio.run(client.fetch_recent_posts("123")) == [{"post_id": "1"}]


def test_fallback_resolves_and_fetches_through_the_official_client(caplog):
    client = XAPIClient({"socialdata_api_key": "k", "bearer_token": "t"})
    primary, fallback = client.clients
    primary._session = fallback._session = object()
    paths = []

    async def primary_request(path, params):
        raise _http_error(410)

    async def fallback_request(base_url, path, params):
        paths.append(path)
        if path.endswith("/tweets"):
            return {"data": [{"id": "1", "text": "hi"}]}
        return {"data": {"id": "123", "username": "example", "name": "Ex"}}

    primary._request_json = primary_request
    fallback._request_json = fallback_request

    user = asyncio.run(client.resolve_user({"username": "example"}))
    posts = asyncio.run(client.fetch_recent_posts(user["id"]))
    asyncio.run(fallback.resolve_user({"user_id": "456"}))

    assert [p["post_id"] for p in posts] == ["1"]
    assert paths == ["/users/by/username/example", "/users/123/tweets", "/users/456"]
    assert "falling back" in caplog.text and "SECRET" not in caplog.text


def test_xapiclient_skips_fallback_when_primary_succeeds():
    client = XAPIClient({"socialdata_api_key": "k", "bearer_token": "t"})
    primary, fallback = client.clients

    async def primary_fetch(user_id):
        return [{"post_id": "p"}]

    async def fallback_fetch(user_id):
        raise AssertionError("fallback should not be called")

    primary.fetch_recent_posts = primary_fetch
    fallback.fetch_recent_posts = fallback_fetch

    assert asyncio.run(client.fetch_recent_posts("123")) == [{"post_id": "p"}]


def test_xapiclient_raises_when_all_clients_fail():
    client = XAPIClient({"socialdata_api_key": "k", "bearer_token": "t"})

    async def boom(user_id):
        raise RuntimeError("down")

    for c in client.clients:
        c.fetch_recent_posts = boom

    with pytest.raises(RuntimeError):
        asyncio.run(client.fetch_recent_posts("123"))


def test_xapiclient_shares_user_cache_across_clients():
    client = XAPIClient({"socialdata_api_key": "k", "bearer_token": "t"})
    primary, fallback = client.clients
    assert primary._user_cache is fallback._user_cache is client._user_cache


def _http_error(status):
    import aiohttp

    return aiohttp.ClientResponseError(request_info=SimpleNamespace(real_url="https://api.test", headers={"Authorization": "Bearer SECRET"}), history=(), status=status, message="x")


def test_xapiclient_flags_402_and_clears_on_success():
    client = XAPIClient({"socialdata_api_key": "k", "bearer_token": "t"})
    primary, fallback = client.clients
    responses = [_http_error(402), _http_error(500), [{"post_id": "p"}]]

    async def primary_fetch(user_id):
        r = responses.pop(0)
        if isinstance(r, Exception):
            raise r
        return r

    async def fallback_fetch(user_id):
        return []

    primary.fetch_recent_posts = primary_fetch
    fallback.fetch_recent_posts = fallback_fetch

    asyncio.run(client.fetch_recent_posts("1"))
    assert client.socialdata_out_of_balance is True
    asyncio.run(client.fetch_recent_posts("1"))  # a non-402 failure keeps the flag
    assert client.socialdata_out_of_balance is True
    asyncio.run(client.fetch_recent_posts("1"))
    assert client.socialdata_out_of_balance is False


def test_xapiclient_flags_402_without_fallback():
    client = XAPIClient({"socialdata_api_key": "k"})

    async def primary_fetch(user_id):
        raise _http_error(402)

    client.clients[0].fetch_recent_posts = primary_fetch
    with pytest.raises(Exception):
        asyncio.run(client.fetch_recent_posts("1"))
    assert client.socialdata_out_of_balance is True


def test_get_balance_reads_balance_usd():
    client, calls = _social_client([{"balance_usd": "12.34"}])
    assert asyncio.run(client.get_balance_usd()) == 12.34
    assert calls == [("/user/balance", {})]
    assert asyncio.run(XAPIClient({"bearer_token": "t"}).get_socialdata_balance()) is None

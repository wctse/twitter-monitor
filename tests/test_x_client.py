import asyncio

import pytest

from x_client import OfficialXAPIClient, TwitterAPIIOClient, XAPIClient, _make_title, _parse_created_at


def test_make_title_truncates_long_text():
    title = _make_title("x" * 120)
    assert len(title) == 96
    assert title.endswith("...")


def test_parse_created_at_converts_to_iso_utc():
    assert _parse_created_at("Tue Dec 10 07:00:30 +0000 2024") == "2024-12-10T07:00:30.000Z"
    assert _parse_created_at(None) is None


def test_normalize_post_maps_twitterapi_io_fields():
    client = TwitterAPIIOClient({"api_key": "test"})

    post = client._normalize_post(
        {
            "id": "999",
            "url": "https://x.com/example/status/999",
            "text": "Long $NVDA because AI demand is strong",
            "createdAt": "Thu Jan 01 00:00:00 +0000 2026",
            "likeCount": 10,
            "viewCount": 500,
            "isQuote": True,
            "quoted_tweet": {"id": "555"},
        },
        "123",
    )

    assert post["post_id"] == "999"
    assert post["post_url"] == "https://x.com/example/status/999"
    assert post["title"] == "Long $NVDA because AI demand is strong"
    assert post["published_at"] == "2026-01-01T00:00:00.000Z"
    assert post["metrics"]["like_count"] == 10
    assert post["metrics"]["impression_count"] == 500
    assert post["referenced_tweets"] == [{"type": "quoted", "id": "555"}]


def test_normalize_post_falls_back_to_cached_username_for_url():
    client = TwitterAPIIOClient({"api_key": "test"})
    client._user_cache["id:123"] = {"id": "123", "username": "example", "name": "Example"}

    post = client._normalize_post({"id": "999", "text": "hi"}, "123")

    assert post["post_url"] == "https://x.com/example/status/999"
    assert post["referenced_tweets"] == []


def test_fetch_recent_posts_filters_retweets_and_replies():
    client = TwitterAPIIOClient({"api_key": "test", "max_results": 10})
    calls = []

    async def fake_get_json(path, params=None, allow_error_status=False):
        calls.append((path, params))
        return {
            "status": "success",
            "data": {
                "tweets": [
                    {"id": "3", "text": "post"},
                    {"id": "2", "text": "rt", "isRetweet": True},
                    {"id": "1", "text": "reply", "isReply": True},
                ]
            },
        }

    client._get_json = fake_get_json
    posts = asyncio.run(client.fetch_recent_posts("123"))

    assert [p["post_id"] for p in posts] == ["3"]
    assert calls == [("/twitter/user/last_tweets", {"userId": "123", "includeReplies": "false"})]


def test_resolve_user_by_username_and_unknown():
    client = TwitterAPIIOClient({"api_key": "test"})

    async def fake_get_json(path, params=None, allow_error_status=False):
        if params["userName"] == "example":
            return {"status": "success", "data": {"id": "123", "userName": "Example", "name": "Ex"}}
        return {"status": "error", "msg": "user not found"}

    client._get_json = fake_get_json

    assert asyncio.run(client.resolve_user({"username": "@example"})) == {
        "id": "123",
        "username": "Example",
        "name": "Ex",
    }
    assert asyncio.run(client.resolve_user({"username": "nobody"})) is None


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
    assert [type(c) for c in XAPIClient({"api_key": "k"}).clients] == [TwitterAPIIOClient]
    assert [type(c) for c in XAPIClient({"bearer_token": "t"}).clients] == [OfficialXAPIClient]
    assert [type(c) for c in XAPIClient({"api_key": "k", "bearer_token": "t"}).clients] == [
        TwitterAPIIOClient,
        OfficialXAPIClient,
    ]


def test_xapiclient_falls_back_to_official_on_primary_failure():
    client = XAPIClient({"api_key": "k", "bearer_token": "t"})
    primary, fallback = client.clients

    async def primary_fetch(user_id):
        raise RuntimeError("twitterapi.io down")

    async def fallback_fetch(user_id):
        return [{"post_id": "1"}]

    primary.fetch_recent_posts = primary_fetch
    fallback.fetch_recent_posts = fallback_fetch

    assert asyncio.run(client.fetch_recent_posts("123")) == [{"post_id": "1"}]


def test_xapiclient_skips_fallback_when_primary_succeeds():
    client = XAPIClient({"api_key": "k", "bearer_token": "t"})
    primary, fallback = client.clients

    async def primary_fetch(user_id):
        return [{"post_id": "p"}]

    async def fallback_fetch(user_id):
        raise AssertionError("fallback should not be called")

    primary.fetch_recent_posts = primary_fetch
    fallback.fetch_recent_posts = fallback_fetch

    assert asyncio.run(client.fetch_recent_posts("123")) == [{"post_id": "p"}]


def test_xapiclient_raises_when_all_clients_fail():
    client = XAPIClient({"api_key": "k", "bearer_token": "t"})

    async def boom(user_id):
        raise RuntimeError("down")

    for c in client.clients:
        c.fetch_recent_posts = boom

    with pytest.raises(RuntimeError):
        asyncio.run(client.fetch_recent_posts("123"))


def test_xapiclient_shares_user_cache_across_clients():
    client = XAPIClient({"api_key": "k", "bearer_token": "t"})
    primary, fallback = client.clients
    assert primary._user_cache is fallback._user_cache is client._user_cache


def _http_error(status):
    import aiohttp

    return aiohttp.ClientResponseError(request_info=None, history=(), status=status, message="x")


def test_xapiclient_flags_402_and_clears_on_success():
    client = XAPIClient({"api_key": "k", "bearer_token": "t"})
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
    assert client.twitterapi_out_of_credits is True
    asyncio.run(client.fetch_recent_posts("1"))  # a non-402 failure keeps the flag
    assert client.twitterapi_out_of_credits is True
    asyncio.run(client.fetch_recent_posts("1"))
    assert client.twitterapi_out_of_credits is False


def test_xapiclient_flags_402_without_fallback():
    client = XAPIClient({"api_key": "k"})

    async def primary_fetch(user_id):
        raise _http_error(402)

    client.clients[0].fetch_recent_posts = primary_fetch
    with pytest.raises(Exception):
        asyncio.run(client.fetch_recent_posts("1"))
    assert client.twitterapi_out_of_credits is True


def test_get_credit_balance_reads_recharge_credits():
    client = TwitterAPIIOClient({"api_key": "k"})

    async def fake_get_json(path, params=None, allow_error_status=False):
        assert path == "/oapi/my/info"
        return {"recharge_credits": 123456}

    client._get_json = fake_get_json
    assert asyncio.run(client.get_credit_balance()) == 123456
    assert asyncio.run(XAPIClient({"bearer_token": "t"}).get_twitterapi_credits()) is None


def _search_client(responses, **cfg):
    client = TwitterAPIIOClient({"api_key": "k", **cfg})
    client._user_cache["id:123"] = {"id": "123", "username": "example", "name": "Ex"}
    calls = []

    async def fake_get_json(path, params=None, allow_error_status=False):
        calls.append((path, dict(params or {})))
        r = responses[path].pop(0) if isinstance(responses[path], list) else responses[path]
        if isinstance(r, Exception):
            raise r
        return r

    client._get_json = fake_get_json
    return client, calls


TIMELINE = {"status": "success", "data": {"tweets": [{"id": "1", "text": "old"}]}}


def test_first_poll_uses_timeline_then_searches_since_previous_poll():
    client, calls = _search_client(
        {
            "/twitter/user/last_tweets": TIMELINE,
            "/twitter/tweet/advanced_search": {"tweets": [{"id": "2", "text": "new"}], "has_next_page": False},
        },
        search_overlap_seconds=600,
    )

    assert [p["post_id"] for p in asyncio.run(client.fetch_recent_posts("123"))] == ["1"]
    first_started = client._last_poll_started["123"]
    assert [p["post_id"] for p in asyncio.run(client.fetch_recent_posts("123"))] == ["2"]

    path, params = calls[1]
    assert path == "/twitter/tweet/advanced_search"
    assert params["queryType"] == "Latest"
    assert params["query"] == f"from:example since_time:{int(first_started) - 600} -filter:replies"


def test_search_follows_pages_and_omits_reply_filter_when_replies_wanted():
    client, calls = _search_client(
        {
            "/twitter/user/last_tweets": TIMELINE,
            "/twitter/tweet/advanced_search": [
                {"tweets": [{"id": "3"}], "has_next_page": True, "next_cursor": "c1"},
                {"tweets": [{"id": "2"}], "has_next_page": False, "next_cursor": ""},
            ],
        },
        exclude_replies=False,
    )
    client._last_poll_started["123"] = 1_000_000

    posts = asyncio.run(client.fetch_recent_posts("123"))

    assert [p["post_id"] for p in posts] == ["3", "2"]
    assert [c[1]["cursor"] for c in calls] == ["", "c1"]
    assert "-filter:replies" not in calls[0][1]["query"]


def test_search_failure_falls_back_to_timeline():
    client, calls = _search_client(
        {
            "/twitter/user/last_tweets": TIMELINE,
            "/twitter/tweet/advanced_search": [RuntimeError("search down")],
        }
    )
    client._last_poll_started["123"] = 1_000_000

    assert [p["post_id"] for p in asyncio.run(client.fetch_recent_posts("123"))] == ["1"]
    assert [c[0] for c in calls] == ["/twitter/tweet/advanced_search", "/twitter/user/last_tweets"]


def test_search_402_is_raised_not_retried_on_timeline():
    client, calls = _search_client(
        {
            "/twitter/user/last_tweets": TIMELINE,
            "/twitter/tweet/advanced_search": [_http_error(402)],
        }
    )
    client._last_poll_started["123"] = 1_000_000

    with pytest.raises(Exception):
        asyncio.run(client.fetch_recent_posts("123"))
    assert [c[0] for c in calls] == ["/twitter/tweet/advanced_search"]
    assert client._last_poll_started["123"] == 1_000_000


def test_unknown_username_keeps_using_timeline():
    client, calls = _search_client({"/twitter/user/last_tweets": TIMELINE})
    client._user_cache.clear()
    client._last_poll_started["123"] = 1_000_000

    asyncio.run(client.fetch_recent_posts("123"))
    assert [c[0] for c in calls] == ["/twitter/user/last_tweets"]


def test_official_lookup_and_timeline_after_primary_shutdown():
    client = XAPIClient({"api_key": "primary", "bearer_token": "official"})
    primary, official = client.clients
    calls = []

    async def gone(path, params=None, allow_error_status=False):
        calls.append(path)
        raise _http_error(410)

    async def official_get(path, params=None):
        calls.append(path)
        if path == "/users/by/username/example":
            return {"data": {"id": "123", "username": "example"}}
        return {"data": [{"id": "456", "text": "post"}]}

    primary._get_json = gone
    official._get_json = official_get
    user = asyncio.run(client.resolve_user({"username": "@example"}))
    posts = asyncio.run(client.fetch_recent_posts(user["id"]))

    assert [post["post_id"] for post in posts] == ["456"]
    assert calls == [
        "/twitter/user/info", "/users/by/username/example",
        "/twitter/user/last_tweets", "/users/123/tweets",
    ]
    assert not client.twitterapi_out_of_credits


def test_official_only_lookup_by_id():
    client = OfficialXAPIClient({"bearer_token": "official"})

    async def official_get(path, params=None):
        assert path == "/users/123"
        return {"data": {"id": "123", "username": "example"}}

    client._get_json = official_get
    assert asyncio.run(client.resolve_user({"user_id": "123"}))["username"] == "example"

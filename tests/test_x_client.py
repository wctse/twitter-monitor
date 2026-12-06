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

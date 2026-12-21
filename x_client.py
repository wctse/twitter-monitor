import asyncio
import logging
import time
from datetime import datetime, timezone
from urllib.parse import quote

import aiohttp


logger = logging.getLogger(__name__)


TWITTERAPI_IO_BASE_URL = "https://api.twitterapi.io"
X_API_BASE_URL = "https://api.x.com/2"
FALLBACK_API_BASE_URL = "https://api.twitter.com/2"


class TwitterAPIIOClient:
    """Primary client: twitterapi.io."""

    def __init__(self, cfg: dict):
        self.api_key = str(cfg.get("api_key") or "").strip()
        self.base_url = str(cfg.get("base_url") or TWITTERAPI_IO_BASE_URL).rstrip("/")
        self.max_results = int(cfg.get("max_results", 10))
        self.exclude_retweets = bool(cfg.get("exclude_retweets", True))
        self.exclude_replies = bool(cfg.get("exclude_replies", True))
        self.retry_max_attempts = max(1, int(cfg.get("retry_max_attempts", 3)))
        self.retry_backoff_base_seconds = float(cfg.get("retry_backoff_base_seconds", 1.0))
        self.retry_backoff_max_seconds = float(cfg.get("retry_backoff_max_seconds", 8.0))
        # Re-search this far before the previous poll, so tweets that reach X search late are still caught.
        self.search_overlap_seconds = int(cfg.get("search_overlap_seconds", 600))
        self.search_max_pages = max(1, int(cfg.get("search_max_pages", 3)))
        self._session: aiohttp.ClientSession | None = None
        self._user_cache: dict[str, dict] = {}
        self._last_poll_started: dict[str, float] = {}

    async def open(self, connector: aiohttp.BaseConnector | None = None):
        timeout = aiohttp.ClientTimeout(connect=10, sock_read=30)
        self._session = aiohttp.ClientSession(timeout=timeout, connector=connector)

    async def close(self):
        if self._session and not self._session.closed:
            await self._session.close()
            self._session = None

    async def resolve_user(self, source_cfg: dict) -> dict | None:
        user_id = str(source_cfg.get("user_id") or "").strip()
        username = str(source_cfg.get("username") or "").strip().lstrip("@")

        if user_id:
            # twitterapi.io has no lookup by id; the timeline endpoint takes the id directly.
            cache_key = f"id:{user_id}"
            if cache_key not in self._user_cache:
                self._user_cache[cache_key] = {
                    "id": user_id,
                    "username": username,
                    "name": str(source_cfg.get("name") or username or user_id),
                }
            return self._user_cache[cache_key]

        if not username:
            return None

        cache_key = f"username:{username.lower()}"
        if cache_key in self._user_cache:
            return self._user_cache[cache_key]

        payload = await self._get_json("/twitter/user/info", params={"userName": username}, allow_error_status=True)
        data = payload.get("data") if payload.get("status") == "success" else None
        if not isinstance(data, dict) or not data.get("id") or data.get("unavailable"):
            return None

        normalized = {
            "id": str(data.get("id")),
            "username": str(data.get("userName") or username),
            "name": str(data.get("name") or source_cfg.get("name") or username),
        }
        self._user_cache[f"id:{normalized['id']}"] = normalized
        self._user_cache[f"username:{normalized['username'].lower()}"] = normalized
        return normalized

    async def fetch_recent_posts(self, user_id: str) -> list[dict]:
        """Newest-first posts. After the first poll, only searches for tweets since the previous poll:
        last_tweets bills a full 20-tweet page every call, while an empty search costs the 15-credit minimum."""
        started = time.time()
        previous = self._last_poll_started.get(user_id)
        username = self._username_for(user_id)

        tweets = None
        if previous is not None and username:
            since_time = int(previous) - self.search_overlap_seconds
            try:
                tweets = await self._search_since(username, since_time)
            except Exception as e:
                if isinstance(e, aiohttp.ClientResponseError) and e.status == 402:
                    raise
                logger.warning("twitterapi.io search failed for @%s (%r); using last_tweets instead", username, e)

        if tweets is None:
            tweets = (await self._last_tweets(user_id))[: max(1, self.max_results)]

        self._last_poll_started[user_id] = started
        return [self._normalize_post(item, user_id) for item in tweets]

    async def _last_tweets(self, user_id: str) -> list[dict]:
        params = {
            "userId": user_id,
            "includeReplies": "false" if self.exclude_replies else "true",
        }
        payload = await self._get_json("/twitter/user/last_tweets", params=params)
        data = payload.get("data")
        tweets = data.get("tweets") if isinstance(data, dict) else None
        return self._keep_wanted(tweets)

    async def _search_since(self, username: str, since_time: int) -> list[dict]:
        query = f"from:{username} since_time:{since_time}"
        if self.exclude_replies:
            query += " -filter:replies"
        tweets: list[dict] = []
        cursor = ""
        for _ in range(self.search_max_pages):
            payload = await self._get_json(
                "/twitter/tweet/advanced_search",
                params={"query": query, "queryType": "Latest", "cursor": cursor},
            )
            tweets.extend(self._keep_wanted(payload.get("tweets")))
            cursor = str(payload.get("next_cursor") or "")
            if not payload.get("has_next_page") or not cursor:
                break
        return tweets

    def _keep_wanted(self, tweets) -> list[dict]:
        if not isinstance(tweets, list):
            return []
        kept = []
        for item in tweets:
            if not isinstance(item, dict) or not item.get("id"):
                continue
            if self.exclude_retweets and item.get("isRetweet"):
                continue
            if self.exclude_replies and item.get("isReply"):
                continue
            kept.append(item)
        return kept

    def _username_for(self, user_id: str) -> str:
        for user in self._user_cache.values():
            if user.get("id") == user_id and user.get("username"):
                return str(user["username"])
        return ""

    def _normalize_post(self, item: dict, user_id: str) -> dict:
        post_id = str(item.get("id") or "")
        text = str(item.get("text") or "").strip()
        post_url = str(item.get("url") or "")
        if not post_url:
            username = str((item.get("author") or {}).get("userName") or "")
            if not username:
                for user in self._user_cache.values():
                    if user.get("id") == user_id:
                        username = str(user.get("username") or "")
                        break
            post_url = f"https://x.com/{username}/status/{post_id}" if username else f"https://x.com/i/web/status/{post_id}"
        return {
            "post_id": post_id,
            "post_url": post_url,
            "title": _make_title(text),
            "text": text,
            "published_at": _parse_created_at(item.get("createdAt")),
            "metrics": {
                "like_count": item.get("likeCount"),
                "retweet_count": item.get("retweetCount"),
                "reply_count": item.get("replyCount"),
                "quote_count": item.get("quoteCount"),
                "impression_count": item.get("viewCount"),
                "bookmark_count": item.get("bookmarkCount"),
            },
            "referenced_tweets": _referenced_tweets(item),
        }

    async def get_credit_balance(self) -> int | None:
        payload = await self._get_json("/oapi/my/info")
        credits = payload.get("recharge_credits")
        return int(credits) if isinstance(credits, (int, float)) else None

    async def _get_json(self, path: str, params: dict | None = None, allow_error_status: bool = False) -> dict:
        if not self.api_key:
            raise ValueError("twitterapi.io API key is missing. Set x.api_key in config.yaml")
        if not self._session:
            raise RuntimeError("TwitterAPIIOClient.open() must be called before use")

        last_error = None
        for attempt in range(1, self.retry_max_attempts + 1):
            try:
                payload = await self._request_json(path, params or {})
                if payload.get("status") == "error" and not allow_error_status:
                    raise RuntimeError(f"twitterapi.io error on {path}: {payload.get('msg') or payload.get('message')}")
                return payload
            except aiohttp.ClientResponseError as e:
                last_error = e
                if e.status not in {408, 409, 425, 429, 500, 502, 503, 504, 529}:
                    raise
            except (aiohttp.ClientError, asyncio.TimeoutError) as e:
                last_error = e

            if attempt >= self.retry_max_attempts:
                raise last_error

            await asyncio.sleep(self._retry_delay_seconds(attempt))

        raise RuntimeError("twitterapi.io request failed")

    async def _request_json(self, path: str, params: dict) -> dict:
        headers = {"X-API-Key": self.api_key}
        async with self._session.get(f"{self.base_url}{path}", headers=headers, params=params) as resp:
            if resp.status != 200:
                text = await resp.text()
                raise aiohttp.ClientResponseError(
                    request_info=resp.request_info,
                    history=resp.history,
                    status=resp.status,
                    message=text[:500],
                    headers=resp.headers,
                )
            payload = await resp.json()
            return payload if isinstance(payload, dict) else {}

    def _retry_delay_seconds(self, attempt: int) -> float:
        delay = self.retry_backoff_base_seconds * (2 ** (attempt - 1))
        return min(delay, self.retry_backoff_max_seconds)


class OfficialXAPIClient:
    """Fallback client: the official X API v2."""

    def __init__(self, cfg: dict):
        self.bearer_token = str(cfg.get("bearer_token") or "").strip()
        self.base_url = str(cfg.get("official_base_url") or X_API_BASE_URL).rstrip("/")
        self.fallback_base_url = str(cfg.get("official_fallback_base_url") or FALLBACK_API_BASE_URL).rstrip("/")
        self.max_results = int(cfg.get("max_results", 10))
        self.exclude_retweets = bool(cfg.get("exclude_retweets", True))
        self.exclude_replies = bool(cfg.get("exclude_replies", True))
        self.retry_max_attempts = max(1, int(cfg.get("retry_max_attempts", 3)))
        self.retry_backoff_base_seconds = float(cfg.get("retry_backoff_base_seconds", 1.0))
        self.retry_backoff_max_seconds = float(cfg.get("retry_backoff_max_seconds", 8.0))
        self._session: aiohttp.ClientSession | None = None
        self._user_cache: dict[str, dict] = {}

    async def open(self, connector: aiohttp.BaseConnector | None = None):
        timeout = aiohttp.ClientTimeout(connect=10, sock_read=30)
        self._session = aiohttp.ClientSession(timeout=timeout, connector=connector)

    async def close(self):
        if self._session and not self._session.closed:
            await self._session.close()
            self._session = None

    async def resolve_user(self, source_cfg: dict) -> dict | None:
        user_id = str(source_cfg.get("user_id") or "").strip()
        username = str(source_cfg.get("username") or "").strip().lstrip("@")

        if user_id:
            cache_key = f"id:{user_id}"
            if cache_key in self._user_cache:
                return self._user_cache[cache_key]
            user = await self._get_json(f"/users/{quote(user_id)}", params={"user.fields": "username,name"})
        elif username:
            cache_key = f"username:{username.lower()}"
            if cache_key in self._user_cache:
                return self._user_cache[cache_key]
            user = await self._get_json(
                f"/users/by/username/{quote(username)}",
                params={"user.fields": "username,name"},
            )
        else:
            return None

        data = user.get("data") if user else None
        if not isinstance(data, dict) or not data.get("id"):
            return None

        normalized = {
            "id": str(data.get("id")),
            "username": str(data.get("username") or username),
            "name": str(data.get("name") or source_cfg.get("name") or username or user_id),
        }
        self._user_cache[f"id:{normalized['id']}"] = normalized
        if normalized["username"]:
            self._user_cache[f"username:{normalized['username'].lower()}"] = normalized
        return normalized

    async def fetch_recent_posts(self, user_id: str, since_id: str | None = None) -> list[dict]:
        params = {
            "max_results": str(max(5, min(100, self.max_results))),
            "tweet.fields": "created_at,entities,referenced_tweets,lang,public_metrics",
        }
        excludes = []
        if self.exclude_retweets:
            excludes.append("retweets")
        if self.exclude_replies:
            excludes.append("replies")
        if excludes:
            params["exclude"] = ",".join(excludes)
        if since_id:
            params["since_id"] = since_id

        payload = await self._get_json(f"/users/{quote(user_id)}/tweets", params=params)
        data = payload.get("data") if payload else None
        if not isinstance(data, list):
            return []
        return [self._normalize_post(item, user_id) for item in data if isinstance(item, dict)]

    def _normalize_post(self, item: dict, user_id: str) -> dict:
        post_id = str(item.get("id") or "")
        text = str(item.get("text") or "").strip()
        username = ""
        for user in self._user_cache.values():
            if user.get("id") == user_id:
                username = str(user.get("username") or "")
                break
        post_url = f"https://x.com/{username}/status/{post_id}" if username else f"https://x.com/i/web/status/{post_id}"
        referenced_tweets = item.get("referenced_tweets") or []
        return {
            "post_id": post_id,
            "post_url": post_url,
            "title": _make_title(text),
            "text": text,
            "published_at": item.get("created_at"),
            "metrics": item.get("public_metrics") or {},
            "referenced_tweets": referenced_tweets if isinstance(referenced_tweets, list) else [],
        }

    async def _get_json(self, path: str, params: dict | None = None) -> dict:
        if not self.bearer_token:
            raise ValueError("X API bearer token is missing. Set x.bearer_token in config.yaml")
        if not self._session:
            raise RuntimeError("OfficialXAPIClient.open() must be called before use")

        last_error = None
        for attempt in range(1, self.retry_max_attempts + 1):
            try:
                return await self._request_json(self.base_url, path, params or {})
            except aiohttp.ClientResponseError as e:
                last_error = e
                if e.status == 404 and self.base_url != self.fallback_base_url:
                    return await self._request_json(self.fallback_base_url, path, params or {})
                if e.status not in {408, 409, 425, 429, 500, 502, 503, 504, 529}:
                    raise
            except (aiohttp.ClientError, asyncio.TimeoutError) as e:
                last_error = e

            if attempt >= self.retry_max_attempts:
                raise last_error

            await asyncio.sleep(self._retry_delay_seconds(attempt))

        raise RuntimeError("X API request failed")

    async def _request_json(self, base_url: str, path: str, params: dict) -> dict:
        headers = {"Authorization": f"Bearer {self.bearer_token}"}
        async with self._session.get(f"{base_url}{path}", headers=headers, params=params) as resp:
            if resp.status != 200:
                text = await resp.text()
                raise aiohttp.ClientResponseError(
                    request_info=resp.request_info,
                    history=resp.history,
                    status=resp.status,
                    message=text[:500],
                    headers=resp.headers,
                )
            payload = await resp.json()
            return payload if isinstance(payload, dict) else {}

    def _retry_delay_seconds(self, attempt: int) -> float:
        delay = self.retry_backoff_base_seconds * (2 ** (attempt - 1))
        return min(delay, self.retry_backoff_max_seconds)


class XAPIClient:
    """Uses twitterapi.io when x.api_key is set, falling back to the official X API when x.bearer_token is set."""

    def __init__(self, cfg: dict):
        self.clients = []
        if str(cfg.get("api_key") or "").strip():
            self.clients.append(TwitterAPIIOClient(cfg))
        if str(cfg.get("bearer_token") or "").strip():
            self.clients.append(OfficialXAPIClient(cfg))
        if not self.clients:
            raise ValueError("Set x.api_key (twitterapi.io) and/or x.bearer_token (official X API) in config.yaml")
        # X user IDs are the same on both APIs, so one shared cache serves both clients.
        self._user_cache: dict[str, dict] = {}
        for client in self.clients:
            client._user_cache = self._user_cache
        # True once twitterapi.io answers HTTP 402 (out of credits); cleared on its next successful call.
        self.twitterapi_out_of_credits = False

    async def open(self, connector: aiohttp.BaseConnector | None = None):
        for client in self.clients:
            await client.open(connector)

    async def close(self):
        for client in self.clients:
            await client.close()

    async def resolve_user(self, source_cfg: dict) -> dict | None:
        return await self._with_fallback("resolve_user", source_cfg)

    async def fetch_recent_posts(self, user_id: str) -> list[dict]:
        return await self._with_fallback("fetch_recent_posts", user_id)

    async def get_twitterapi_credits(self) -> int | None:
        """Remaining twitterapi.io credits, or None when twitterapi.io is not configured."""
        for client in self.clients:
            if isinstance(client, TwitterAPIIOClient):
                return await client.get_credit_balance()
        return None

    async def _with_fallback(self, method: str, *args):
        for i, client in enumerate(self.clients):
            try:
                result = await getattr(client, method)(*args)
                if isinstance(client, TwitterAPIIOClient):
                    self.twitterapi_out_of_credits = False
                return result
            except Exception as e:
                if isinstance(client, TwitterAPIIOClient) and isinstance(e, aiohttp.ClientResponseError) and e.status == 402:
                    self.twitterapi_out_of_credits = True
                if i == len(self.clients) - 1:
                    raise
                logger.warning("%s.%s failed (%r); falling back to %s", type(client).__name__, method, e, type(self.clients[i + 1]).__name__)


def _referenced_tweets(item: dict) -> list[dict]:
    refs = []
    if item.get("isRetweet"):
        refs.append({"type": "retweeted", "id": str((item.get("retweeted_tweet") or {}).get("id") or "")})
    if item.get("isReply"):
        refs.append({"type": "replied_to", "id": str(item.get("inReplyToId") or "")})
    if item.get("isQuote"):
        refs.append({"type": "quoted", "id": str((item.get("quoted_tweet") or {}).get("id") or "")})
    return refs


def _parse_created_at(value) -> str | None:
    """Convert X's classic 'Tue Dec 10 07:00:30 +0000 2024' into the ISO form SQLite datetime() understands."""
    if not value:
        return None
    try:
        dt = datetime.strptime(str(value), "%a %b %d %H:%M:%S %z %Y")
    except ValueError:
        return str(value)
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def _make_title(text: str) -> str:
    cleaned = " ".join(text.split())
    if not cleaned:
        return "Untitled X post"
    if len(cleaned) <= 96:
        return cleaned
    return f"{cleaned[:93]}..."

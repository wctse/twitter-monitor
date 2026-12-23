import asyncio
import logging
import time
from urllib.parse import quote

import aiohttp


logger = logging.getLogger(__name__)


SOCIALDATA_BASE_URL = "https://api.socialdata.tools"
X_API_BASE_URL = "https://api.x.com/2"
FALLBACK_API_BASE_URL = "https://api.twitter.com/2"


class SocialDataClient:
    """Primary client: socialdata.tools."""

    def __init__(self, cfg: dict):
        self.api_key = str(cfg.get("socialdata_api_key") or "").strip()
        self.base_url = str(cfg.get("socialdata_base_url") or SOCIALDATA_BASE_URL).rstrip("/")
        self.max_results = int(cfg.get("max_results", 10))
        self.exclude_retweets = bool(cfg.get("exclude_retweets", True))
        self.exclude_replies = bool(cfg.get("exclude_replies", True))
        self.retry_max_attempts = max(1, int(cfg.get("retry_max_attempts", 3)))
        self.retry_backoff_base_seconds = float(cfg.get("retry_backoff_base_seconds", 1.0))
        self.retry_backoff_max_seconds = float(cfg.get("retry_backoff_max_seconds", 8.0))
        # Re-search this far before the previous poll, so late-indexed tweets are caught and posts whose
        # LLM analysis failed are fetched again for their retries (3 attempts at a 900s poll need 1800s+).
        self.search_overlap_seconds = int(cfg.get("search_overlap_seconds", 2700))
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
        if not user_id and not username:
            return None

        cache_key = f"id:{user_id}" if user_id else f"username:{username.lower()}"
        if cache_key in self._user_cache:
            return self._user_cache[cache_key]

        try:
            data = await self._get_json(f"/twitter/user/{quote(user_id or username)}")
        except aiohttp.ClientResponseError as e:
            if e.status == 404:
                return None
            raise
        if not data.get("id_str"):
            return None

        normalized = {
            "id": str(data["id_str"]),
            "username": str(data.get("screen_name") or username),
            "name": str(data.get("name") or source_cfg.get("name") or username or user_id),
        }
        self._user_cache[f"id:{normalized['id']}"] = normalized
        self._user_cache[f"username:{normalized['username'].lower()}"] = normalized
        return normalized

    async def fetch_recent_posts(self, user_id: str) -> list[dict]:
        """Newest-first posts. The first poll returns the latest max_results; later polls search only since
        the previous successful poll, because every returned tweet is billed."""
        started = time.time()
        previous = self._last_poll_started.get(user_id)
        username = self._user_cache[f"id:{user_id}"]["username"]

        if previous is None:
            tweets = (await self._search(username, None, max_pages=1))[: max(1, self.max_results)]
        else:
            since_time = int(previous) - self.search_overlap_seconds
            tweets = await self._search(username, since_time, max_pages=self.search_max_pages)

        self._last_poll_started[user_id] = started
        return [self._normalize_post(item, username) for item in tweets]

    async def _search(self, username: str, since_time: int | None, max_pages: int) -> list[dict]:
        query = f"from:{username}"
        if since_time is not None:
            query += f" since_time:{since_time}"
        if self.exclude_replies:
            query += " -filter:replies"
        if not self.exclude_retweets:
            query += " include:nativeretweets"
        params = {"query": query, "type": "Latest"}
        tweets: list[dict] = []
        for _ in range(max_pages):
            payload = await self._get_json("/twitter/search", params=params)
            page = payload.get("tweets") or []
            tweets.extend(self._keep_wanted(page))
            cursor = payload.get("next_cursor")
            if not page or not cursor:
                break
            params = {**params, "cursor": cursor}
        return tweets

    def _keep_wanted(self, tweets: list[dict]) -> list[dict]:
        kept = []
        for item in tweets:
            if not item.get("id_str"):
                continue
            if self.exclude_retweets and item.get("retweeted_status"):
                continue
            if self.exclude_replies and item.get("in_reply_to_status_id_str"):
                continue
            kept.append(item)
        return kept

    def _normalize_post(self, item: dict, username: str) -> dict:
        post_id = str(item["id_str"])
        text = str(item.get("full_text") or "").strip()
        return {
            "post_id": post_id,
            "post_url": f"https://x.com/{username}/status/{post_id}",
            "title": _make_title(text),
            "text": text,
            "published_at": item.get("tweet_created_at"),
            "metrics": {
                "like_count": item.get("favorite_count"),
                "retweet_count": item.get("retweet_count"),
                "reply_count": item.get("reply_count"),
                "quote_count": item.get("quote_count"),
                "impression_count": item.get("views_count"),
                "bookmark_count": item.get("bookmark_count"),
            },
            "referenced_tweets": _referenced_tweets(item),
        }

    async def get_balance_usd(self) -> float | None:
        balance = (await self._get_json("/user/balance")).get("balance_usd")
        return float(balance) if balance is not None else None

    async def _get_json(self, path: str, params: dict | None = None) -> dict:
        if not self._session:
            raise RuntimeError("SocialDataClient.open() must be called before use")

        last_error = None
        for attempt in range(1, self.retry_max_attempts + 1):
            try:
                return await self._request_json(path, params or {})
            except aiohttp.ClientResponseError as e:
                last_error = e
                if e.status not in {408, 409, 425, 429, 500, 502, 503, 504, 529}:
                    raise
            except (aiohttp.ClientError, asyncio.TimeoutError) as e:
                last_error = e

            if attempt >= self.retry_max_attempts:
                raise last_error

            await asyncio.sleep(self._retry_delay_seconds(attempt))

        raise RuntimeError("SocialData request failed")

    async def _request_json(self, path: str, params: dict) -> dict:
        headers = {"Authorization": f"Bearer {self.api_key}", "Accept": "application/json"}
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
    """Uses SocialData when x.socialdata_api_key is set, falling back to the official X API when x.bearer_token is set."""

    def __init__(self, cfg: dict):
        self.clients = []
        if str(cfg.get("socialdata_api_key") or "").strip():
            self.clients.append(SocialDataClient(cfg))
        if str(cfg.get("bearer_token") or "").strip():
            self.clients.append(OfficialXAPIClient(cfg))
        if not self.clients:
            raise ValueError("Set x.socialdata_api_key (SocialData) and/or x.bearer_token (official X API) in config.yaml")
        # X user IDs are the same on both APIs, so one shared cache serves both clients.
        self._user_cache: dict[str, dict] = {}
        for client in self.clients:
            client._user_cache = self._user_cache
        # True once SocialData answers HTTP 402 (out of balance); cleared on its next successful call.
        self.socialdata_out_of_balance = False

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

    async def get_socialdata_balance(self) -> float | None:
        """Remaining SocialData balance in USD, or None when SocialData is not configured."""
        for client in self.clients:
            if isinstance(client, SocialDataClient):
                return await client.get_balance_usd()
        return None

    async def _with_fallback(self, method: str, *args):
        for i, client in enumerate(self.clients):
            try:
                result = await getattr(client, method)(*args)
                if isinstance(client, SocialDataClient):
                    self.socialdata_out_of_balance = False
                return result
            except Exception as e:
                if isinstance(client, SocialDataClient) and isinstance(e, aiohttp.ClientResponseError) and e.status == 402:
                    self.socialdata_out_of_balance = True
                if i == len(self.clients) - 1:
                    raise
                # Not %r: aiohttp's repr includes the request headers, and with them the API key.
                logger.warning("%s.%s failed (%s: %s); falling back to %s", type(client).__name__, method, type(e).__name__, e, type(self.clients[i + 1]).__name__)


def _referenced_tweets(item: dict) -> list[dict]:
    refs = []
    if item.get("retweeted_status"):
        refs.append({"type": "retweeted", "id": str(item["retweeted_status"].get("id_str") or "")})
    if item.get("in_reply_to_status_id_str"):
        refs.append({"type": "replied_to", "id": str(item["in_reply_to_status_id_str"])})
    if item.get("is_quote_status"):
        refs.append({"type": "quoted", "id": str(item.get("quoted_status_id_str") or "")})
    return refs


def _make_title(text: str) -> str:
    cleaned = " ".join(text.split())
    if not cleaned:
        return "Untitled X post"
    if len(cleaned) <= 96:
        return cleaned
    return f"{cleaned[:93]}..."

import asyncio
import logging
import os
import ssl
import sys

import yaml

from analyzer import LLMAnalyzer
from db import (
    bump_attempts,
    get_recent_ticker_mentions,
    has_recent_author_ticker_direction,
    has_any_posts,
    init_db,
    is_processed,
    mark_processed,
    record_signal_ledger,
    record_signal_tickers,
)
from error_tracker import ScanErrorTracker
from notifier import (
    send_error_alert,
    send_seed_report,
    send_signal,
)
from x_client import XAPIClient


logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
logger = logging.getLogger(__name__)


LLM_MAX_POST_ATTEMPTS = 3
DEFAULT_PROMPT_FILE = "prompt.yaml"
DEFAULT_TICKER_COOLDOWN_HOURS = 48


def _load_config(path: str = "config.yaml") -> dict:
    with open(path) as f:
        return yaml.safe_load(f)


def _load_prompt_text(path: str) -> str:
    with open(path) as f:
        raw = f.read()
    if path.endswith((".yaml", ".yml")):
        data = yaml.safe_load(raw) or {}
        prompt = data.get("prompt")
        if prompt is None:
            raise ValueError(f"Prompt file {path} must contain a 'prompt' field")
        return str(prompt).strip()
    return raw.strip()


def _build_llm_config(cfg: dict, config_path: str = "config.yaml") -> dict:
    llm_cfg = dict(cfg["llm"])
    prompt = llm_cfg.get("prompt")
    if prompt and str(prompt).strip():
        return llm_cfg

    prompt_file = llm_cfg.get("prompt_file") or DEFAULT_PROMPT_FILE
    prompt_path = prompt_file
    if not os.path.isabs(prompt_path):
        prompt_path = os.path.join(os.path.dirname(os.path.abspath(config_path)), prompt_path)
    llm_cfg["prompt"] = _load_prompt_text(prompt_path)
    return llm_cfg


def _resolve_target_channel_id(cfg: dict) -> int | None:
    tg = cfg.get("telegram", {})
    target_channel_id = tg.get("target_channel_id")
    if target_channel_id is None:
        logger.warning("telegram.target_channel_id is missing — Telegram delivery disabled")
        return None
    try:
        return int(target_channel_id)
    except (TypeError, ValueError):
        logger.warning("telegram.target_channel_id is invalid — Telegram delivery disabled")
        return None


def _make_ssl_context() -> ssl.SSLContext:
    try:
        import certifi

        return ssl.create_default_context(cafile=certifi.where())
    except ImportError:
        return ssl.create_default_context()


async def _seed_posts(
    source_id: str,
    source_name: str,
    posts: list[dict],
    db_path: str,
    bot,
    admin_chat_id: int | None,
):
    urls = [p["post_url"] for p in posts]
    logger.info("First scan for %s: seeding %d post(s) without analyzing", source_name, len(posts))
    for p in posts:
        mark_processed(
            source_id=source_id,
            post_id=p["post_id"],
            post_url=p["post_url"],
            post_title=p["title"],
            published_at=p.get("published_at"),
            content_chars=0,
            db_path=db_path,
        )

    if admin_chat_id:
        await send_seed_report(bot, admin_chat_id, source_name, urls)


async def _maybe_alert(
    bot,
    admin_chat_id: int | None,
    error_alerts_enabled: bool,
    message: str,
):
    if admin_chat_id and error_alerts_enabled:
        try:
            await send_error_alert(bot, admin_chat_id, message)
        except Exception as e:
            logger.error("Failed to send admin alert: %r", e)


CREDITS_PER_USD = 100_000
TWITTERAPI_DASHBOARD_URL = "https://twitterapi.io/dashboard"


def _credit_alerts(state: dict, out_of_credits: bool, balance: int | None, threshold: int) -> list[str]:
    """Return alerts for twitterapi.io credit state changes; `state` remembers what was already reported."""
    messages = []
    if out_of_credits and not state.get("out"):
        messages.append(
            "twitterapi.io is OUT OF CREDITS (HTTP 402) and was not auto-recharged. "
            f"Falling back to the official X API if a bearer token is configured. Top up: {TWITTERAPI_DASHBOARD_URL}"
        )
    elif not out_of_credits and state.get("out"):
        messages.append("twitterapi.io credits restored; requests are succeeding again.")
    state["out"] = out_of_credits

    if balance is not None:
        low = balance < threshold
        if low and not state.get("low") and not out_of_credits:
            messages.append(
                f"twitterapi.io credits low: {balance:,} left (~${balance / CREDITS_PER_USD:.2f}), "
                f"below the {threshold:,} alert threshold. Auto-recharge may have failed. Check {TWITTERAPI_DASHBOARD_URL}"
            )
        elif not low and state.get("low"):
            messages.append(f"twitterapi.io credits topped up: {balance:,} (~${balance / CREDITS_PER_USD:.2f}).")
        state["low"] = low
    return messages


async def _check_twitterapi_credits(x_client: XAPIClient, state: dict, threshold: int) -> list[str]:
    balance = None
    try:
        balance = await x_client.get_twitterapi_credits()
    except Exception as e:
        logger.warning("Could not read twitterapi.io credit balance: %r", e)
    if balance is not None:
        logger.info("twitterapi.io credits remaining: %d", balance)
    return _credit_alerts(state, x_client.twitterapi_out_of_credits, balance, threshold)


async def _scan_source(
    x_client: XAPIClient,
    source_cfg: dict,
    twitter_cfg: dict,
    db_path: str,
    analyzer: LLMAnalyzer,
    bot,
    target_channel_id: int | None,
    admin_chat_id: int | None,
    error_alerts_enabled: bool,
):
    resolved_user = await x_client.resolve_user(source_cfg)
    if not resolved_user:
        logger.warning("Skipping source that could not be resolved: %s", source_cfg)
        await _maybe_alert(
            bot,
            admin_chat_id,
            error_alerts_enabled,
            f"Could not resolve X source: {source_cfg}",
        )
        return

    username = str(resolved_user.get("username") or "").lstrip("@")
    source_id = str(source_cfg.get("source_id") or resolved_user["id"]).strip().lower()
    source_name = source_cfg.get("name") or (f"@{username}" if username else resolved_user["name"])
    threshold = float(source_cfg.get("confidence_threshold", twitter_cfg.get("confidence_threshold", 0.7)))
    max_chars = int(source_cfg.get("max_post_chars", twitter_cfg.get("max_post_chars", 12000)))

    posts = await x_client.fetch_recent_posts(resolved_user["id"])
    if not posts:
        logger.info("No posts found for %s", source_name)
        return

    deduped_posts = []
    seen_ids = set()
    for p in posts:
        post_id = p.get("post_id")
        if not post_id or post_id in seen_ids:
            continue
        seen_ids.add(post_id)
        deduped_posts.append(p)

    if not has_any_posts(source_id, db_path):
        await _seed_posts(source_id, source_name, deduped_posts, db_path, bot, admin_chat_id)
        return

    new_posts = [p for p in deduped_posts if not is_processed(source_id, p["post_id"], db_path)]
    if not new_posts:
        logger.info("No new posts for %s", source_name)
        return

    logger.info("Found %d new post(s) for %s", len(new_posts), source_name)
    try:
        await _process_posts(
            source_id=source_id,
            source_name=source_name,
            posts=list(reversed(new_posts)),
            max_chars=max_chars,
            threshold=threshold,
            db_path=db_path,
            analyzer=analyzer,
            bot=bot,
            target_channel_id=target_channel_id,
            admin_chat_id=admin_chat_id,
            error_alerts_enabled=error_alerts_enabled,
        )
    except Exception as e:
        urls = ", ".join(str(post.get("post_url")) for post in new_posts[:5])
        logger.error("Batch post processing failed for %s: %s", urls, e, exc_info=True)


def _post_kind(post: dict) -> str:
    referenced = post.get("referenced_tweets") or []
    types = {str(item.get("type", "")).lower() for item in referenced if isinstance(item, dict)}
    if "retweeted" in types:
        return "retweet"
    if "replied_to" in types:
        return "reply"
    if "quoted" in types:
        return "quote"
    return "post"


def _metrics_line(metrics: dict) -> str:
    parts = [f"{k}={v}" for k, v in sorted((metrics or {}).items()) if isinstance(v, int)]
    return ", ".join(parts)


def _build_batch_analysis(posts: list[dict], max_chars: int) -> tuple[str, str, list[str]]:
    post_urls = [str(post.get("post_url") or "") for post in posts if str(post.get("post_url") or "").strip()]
    title = posts[0].get("title", "Untitled X post") if len(posts) == 1 else f"{len(posts)} X posts from one poll"
    blocks = []
    for index, post in enumerate(posts, start=1):
        text = str(post.get("text") or "").strip()
        metrics = _metrics_line(post.get("metrics") or {})
        lines = [
            f"Item {index} of {len(posts)}",
            f"Type: {_post_kind(post)}",
            f"URL: {post.get('post_url')}",
        ]
        if post.get("published_at"):
            lines.append(f"Published at: {post.get('published_at')}")
        lines.append("Text:")
        lines.append(text)
        if metrics:
            lines.append(f"Public metrics: {metrics}")
        blocks.append("\n".join(lines))
    prefix = (
        f"Analyze these {len(posts)} X item(s) from the same tracked user and same polling run as one combined post. "
        "Determine which items are valuable and investment-relevant; ignore low-value replies/retweets unless they add useful context.\n\n"
    )
    return (prefix + "\n\n---\n\n".join(blocks))[:max_chars], str(title), post_urls


def _contributing_item_numbers(result: dict, tickers: list[dict], item_count: int) -> list[int]:
    numbers = []
    for value in result.get("contributing_item_numbers", []) or []:
        try:
            number = int(value)
        except (TypeError, ValueError):
            continue
        if 1 <= number <= item_count and number not in numbers:
            numbers.append(number)
    for ticker in tickers:
        for value in ticker.get("contributing_item_numbers", []) or []:
            try:
                number = int(value)
            except (TypeError, ValueError):
                continue
            if 1 <= number <= item_count and number not in numbers:
                numbers.append(number)
    return numbers or [1]


def _filter_cooldown_tickers(source_id: str, tickers: list[dict], cooldown_hours: int, db_path: str) -> list[dict]:
    filtered = []
    skipped = []
    for ticker in tickers:
        symbol = str(ticker.get("symbol", "") or "").strip().upper()
        bias = str(ticker.get("bias", "") or "").strip().lower()
        if has_recent_author_ticker_direction(source_id, symbol, bias, hours=cooldown_hours, db_path=db_path):
            skipped.append(f"{symbol} {bias}")
            continue
        filtered.append(ticker)
    if skipped:
        logger.info("Skipped %d ticker view(s) due to cooldown: %s", len(skipped), ", ".join(skipped))
    return filtered


def _mark_posts_processed(source_id: str, posts: list[dict], content_chars: int, db_path: str, skip_reason: str | None = None):
    for post in posts:
        mark_processed(
            source_id=source_id,
            post_id=post["post_id"],
            post_url=post["post_url"],
            post_title=post.get("title", "Untitled X post"),
            published_at=post.get("published_at"),
            content_chars=content_chars,
            skip_reason=skip_reason,
            db_path=db_path,
        )


async def _process_post(
    source_id: str,
    source_name: str,
    post: dict,
    max_chars: int,
    threshold: float,
    db_path: str,
    analyzer: LLMAnalyzer,
    bot,
    target_channel_id: int | None,
    admin_chat_id: int | None,
    error_alerts_enabled: bool,
):
    await _process_posts(
        source_id=source_id,
        source_name=source_name,
        posts=[post],
        max_chars=max_chars,
        threshold=threshold,
        db_path=db_path,
        analyzer=analyzer,
        bot=bot,
        target_channel_id=target_channel_id,
        admin_chat_id=admin_chat_id,
        error_alerts_enabled=error_alerts_enabled,
    )


async def _process_posts(
    source_id: str,
    source_name: str,
    posts: list[dict],
    max_chars: int,
    threshold: float,
    db_path: str,
    analyzer: LLMAnalyzer,
    bot,
    target_channel_id: int | None,
    admin_chat_id: int | None,
    error_alerts_enabled: bool,
):
    posts = [post for post in posts if post.get("post_id")]
    if not posts:
        return

    non_empty_posts = [post for post in posts if str(post.get("text") or "").strip()]
    if not non_empty_posts:
        logger.warning("No text found for %d post(s) from %s", len(posts), source_name)
        _mark_posts_processed(source_id, posts, 0, db_path, skip_reason="empty_body")
        return

    analysis_text, post_title, post_urls = _build_batch_analysis(non_empty_posts, max_chars)

    logger.info("Analyzing %d post(s) for %s (%d chars)...", len(non_empty_posts), source_name, len(analysis_text))
    result = await analyzer.analyze(analysis_text, post_title=post_title)
    if not result:
        attempts = [bump_attempts(source_id, post["post_id"], last_error="llm_failed", db_path=db_path) for post in non_empty_posts]
        max_attempts = max(attempts) if attempts else 0
        if max_attempts >= LLM_MAX_POST_ATTEMPTS:
            logger.error("Giving up on %d post(s) from %s after %d failed attempt(s)", len(non_empty_posts), source_name, max_attempts)
            _mark_posts_processed(
                source_id,
                non_empty_posts,
                len(analysis_text),
                db_path,
                skip_reason=f"llm_failed_after_{max_attempts}_attempts",
            )
            await _maybe_alert(
                bot,
                admin_chat_id,
                error_alerts_enabled,
                f"LLM analysis permanently failed after {max_attempts} attempt(s): {source_name} — {', '.join(post_urls[:5])}",
            )
        else:
            logger.warning(
                "Analysis failed for %d post(s) from %s (attempts=%d/%d, consecutive=%d) — will retry next scan",
                len(non_empty_posts),
                source_name,
                max_attempts,
                LLM_MAX_POST_ATTEMPTS,
                analyzer.consecutive_failures,
            )
            if analyzer.consecutive_failures >= 3 and analyzer.consecutive_failures % 3 == 0:
                await _maybe_alert(
                    bot,
                    admin_chat_id,
                    error_alerts_enabled,
                    f"LLM analysis failed {analyzer.consecutive_failures} consecutive time(s); latest batch: {source_name} — {', '.join(post_urls[:5])}",
                )
        return

    _mark_posts_processed(source_id, non_empty_posts, len(analysis_text), db_path)

    tickers = result.get("tickers") or []
    is_signal = bool(result.get("is_signal"))
    confidence = float(result.get("confidence", 0.0))
    has_tickers = len(tickers) >= 1

    if is_signal and confidence >= threshold and has_tickers:
        tickers = _filter_cooldown_tickers(source_id, tickers, DEFAULT_TICKER_COOLDOWN_HOURS, db_path)
        result["tickers"] = tickers
        if not tickers:
            logger.info("Signal fully skipped after ticker cooldown filtering (%.0f%%, %d post(s)): %s", confidence * 100, len(non_empty_posts), source_name)
            return
        logger.info("Signal (%.0f%%, %d ticker(s), %d post(s)): %s", confidence * 100, len(tickers), len(non_empty_posts), source_name)
        contributing_numbers = _contributing_item_numbers(result, tickers, len(non_empty_posts))
        contributing_posts = [non_empty_posts[number - 1] for number in contributing_numbers]
        contributing_urls = [post["post_url"] for post in contributing_posts]
        for ticker in tickers:
            recent_mentions = get_recent_ticker_mentions(
                ticker.get("symbol", ""),
                hours=48,
                exclude_source_id=source_id,
                db_path=db_path,
            )
            if recent_mentions:
                ticker["recent_mentions"] = recent_mentions
        telegram_urls_by_symbol = await send_signal(
            bot=bot,
            target_channel_id=target_channel_id,
            source_name=source_name,
            post_title=post_title,
            post_url=contributing_urls,
            analysis=result,
        )
        for post in contributing_posts:
            record_signal_tickers(
                source_id=source_id,
                source_name=source_name,
                post_id=post["post_id"],
                post_url=post["post_url"],
                post_title=post.get("title", "Untitled X post"),
                published_at=post.get("published_at"),
                tickers=tickers,
                telegram_message_urls_by_symbol=telegram_urls_by_symbol,
                db_path=db_path,
            )
            record_signal_ledger(
                source_system="twitter",
                source_id=source_id,
                source_name=source_name,
                source_item_id=post["post_id"],
                source_item_url=post["post_url"],
                source_item_title=post.get("title", "Untitled X post"),
                published_at=post.get("published_at"),
                tickers=tickers,
                analysis=result,
                telegram_message_urls_by_symbol=telegram_urls_by_symbol,
                telegram_chat_id=str(target_channel_id) if target_channel_id is not None else None,
                db_path=db_path,
            )
    else:
        logger.info(
            "No signal (is_signal=%s, %.0f%%, %d ticker(s), %d post(s)): %s",
            is_signal,
            confidence * 100,
            len(tickers),
            len(non_empty_posts),
            source_name,
        )


async def main():
    config_path = "config.yaml"
    cfg = _load_config(config_path)

    llm_cfg = _build_llm_config(cfg, config_path)

    x_cfg = dict(cfg.get("x", {}))
    x_cfg["api_key"] = x_cfg.get("api_key") or os.getenv("TWITTERAPI_IO_KEY") or ""
    x_cfg["bearer_token"] = x_cfg.get("bearer_token") or os.getenv("X_BEARER_TOKEN") or os.getenv("TWITTER_BEARER_TOKEN") or ""
    if not x_cfg["api_key"] and not x_cfg["bearer_token"]:
        logger.error("No X data source configured. Set x.api_key / TWITTERAPI_IO_KEY (twitterapi.io) and/or x.bearer_token / X_BEARER_TOKEN (official fallback).")
        return

    db_path = os.path.expanduser(cfg.get("data", {}).get("db_path", "data/posts.db"))
    init_db(db_path)

    analyzer = LLMAnalyzer(llm_cfg)
    x_client = XAPIClient(x_cfg)

    from telegram import Bot

    bot = Bot(token=cfg["telegram"]["bot_token"])
    target_channel_id = _resolve_target_channel_id(cfg)
    admin_chat_id = cfg.get("admin", {}).get("chat_id")
    if admin_chat_id:
        admin_chat_id = int(admin_chat_id)

    twitter_cfg = cfg.get("twitter", {})
    sources = [s for s in twitter_cfg.get("sources", []) if s.get("enabled", True)]
    poll_interval = int(twitter_cfg.get("poll_interval_seconds", 900))

    if not sources:
        logger.error("No X/Twitter sources configured. Check config.yaml.")
        return

    logger.info("Twitter monitor starting: %d source(s), poll every %ds", len(sources), poll_interval)

    error_alerts_cfg = cfg.get("error_alerts", {})
    scan_failure_cfg = error_alerts_cfg.get("scan_failure", {})
    scan_error_tracker = ScanErrorTracker(
        summary_window_hours=float(scan_failure_cfg.get("daily_summary_hours", 24)),
        outage_threshold_hours=float(scan_failure_cfg.get("outage_threshold_hours", 8)),
    )
    aggregate_scan_failures = bool(scan_failure_cfg.get("aggregate_enabled", True))
    credit_alert_threshold = int(x_cfg.get("low_credit_alert_threshold", 2 * CREDITS_PER_USD))
    credit_alert_state: dict = {}

    await analyzer.open()
    await x_client.open()
    try:
        while True:
            error_alerts_enabled = bool(error_alerts_cfg.get("enabled", True))
            for source in sources:
                try:
                    await _scan_source(
                        x_client=x_client,
                        source_cfg=source,
                        twitter_cfg=twitter_cfg,
                        db_path=db_path,
                        analyzer=analyzer,
                        bot=bot,
                        target_channel_id=target_channel_id,
                        admin_chat_id=admin_chat_id,
                        error_alerts_enabled=error_alerts_enabled,
                    )
                except Exception as e:
                    source_name = source.get("name") or source.get("username") or source.get("user_id") or "unknown"
                    logger.error("Scan failed for %s: %r", source_name, e, exc_info=True)
                    if admin_chat_id and error_alerts_enabled:
                        if aggregate_scan_failures:
                            alerts = scan_error_tracker.record_scan_failure(source_name, e)
                            for message in alerts:
                                await send_error_alert(bot, admin_chat_id, message)
                        else:
                            await send_error_alert(bot, admin_chat_id, f"Scan failed for {source_name}: {e}")
            for message in await _check_twitterapi_credits(x_client, credit_alert_state, credit_alert_threshold):
                logger.warning(message)
                await _maybe_alert(bot, admin_chat_id, error_alerts_enabled, message)
            logger.info("Scan complete. Sleeping %ds...", poll_interval)
            await asyncio.sleep(poll_interval)
    except Exception as e:
        if admin_chat_id and bool(error_alerts_cfg.get("enabled", True)):
            await send_error_alert(bot, admin_chat_id, f"Fatal monitor error: {e}")
        raise
    finally:
        await analyzer.close()
        await x_client.close()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        logger.info("Stopped.")
        sys.exit(0)

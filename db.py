import json
import os
import sqlite3


_DB_PATH = os.path.join(os.path.dirname(__file__), "data", "posts.db")


def _connect(db_path: str = _DB_PATH) -> sqlite3.Connection:
    os.makedirs(os.path.dirname(db_path), exist_ok=True)
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    return conn


def init_db(db_path: str = _DB_PATH):
    conn = _connect(db_path)
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS posts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            source_id TEXT NOT NULL,
            post_id TEXT NOT NULL,
            post_url TEXT NOT NULL,
            post_title TEXT,
            published_at TEXT,
            content_chars INTEGER DEFAULT 0,
            skip_reason TEXT,
            processed_at DATETIME DEFAULT CURRENT_TIMESTAMP,
            UNIQUE(source_id, post_id)
        );
        CREATE TABLE IF NOT EXISTS post_attempts (
            source_id TEXT NOT NULL,
            post_id TEXT NOT NULL,
            attempts INTEGER NOT NULL DEFAULT 0,
            last_error TEXT,
            updated_at DATETIME DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY (source_id, post_id)
        );
        CREATE TABLE IF NOT EXISTS signal_tickers (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            source_id TEXT NOT NULL,
            source_name TEXT NOT NULL,
            post_id TEXT NOT NULL,
            post_url TEXT NOT NULL,
            post_title TEXT,
            published_at TEXT,
            ticker_symbol TEXT NOT NULL,
            bias TEXT,
            telegram_message_url TEXT,
            created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
            UNIQUE(source_id, post_id, ticker_symbol)
        );
        CREATE TABLE IF NOT EXISTS signal_ledger (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            source_system TEXT NOT NULL,
            source_id TEXT,
            source_name TEXT,
            source_item_id TEXT NOT NULL,
            source_item_url TEXT,
            source_item_title TEXT,
            published_at TEXT,
            alert_sent_at DATETIME DEFAULT CURRENT_TIMESTAMP,
            telegram_message_url TEXT,
            telegram_chat_id TEXT,
            telegram_message_id TEXT,
            asset_symbol TEXT NOT NULL,
            bias TEXT,
            confidence REAL,
            thesis TEXT,
            summary TEXT,
            timeframe TEXT,
            price_target TEXT,
            category TEXT,
            raw_signal TEXT,
            created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
            updated_at DATETIME DEFAULT CURRENT_TIMESTAMP,
            UNIQUE(source_system, source_item_id, asset_symbol, bias)
        );
        CREATE INDEX IF NOT EXISTS idx_posts_source ON posts(source_id);
        CREATE INDEX IF NOT EXISTS idx_posts_published ON posts(published_at);
        CREATE INDEX IF NOT EXISTS idx_signal_tickers_symbol ON signal_tickers(ticker_symbol);
        CREATE INDEX IF NOT EXISTS idx_signal_tickers_published ON signal_tickers(published_at);
        CREATE INDEX IF NOT EXISTS idx_signal_ledger_symbol ON signal_ledger(asset_symbol);
        CREATE INDEX IF NOT EXISTS idx_signal_ledger_sent_at ON signal_ledger(alert_sent_at);
        """
    )
    conn.commit()
    conn.close()


def get_attempts(source_id: str, post_id: str, db_path: str = _DB_PATH) -> int:
    conn = _connect(db_path)
    try:
        row = conn.execute(
            "SELECT attempts FROM post_attempts WHERE source_id = ? AND post_id = ?",
            (source_id, post_id),
        ).fetchone()
        return int(row[0]) if row else 0
    finally:
        conn.close()


def bump_attempts(
    source_id: str,
    post_id: str,
    last_error: str | None = None,
    db_path: str = _DB_PATH,
) -> int:
    conn = _connect(db_path)
    try:
        conn.execute(
            """
            INSERT INTO post_attempts (source_id, post_id, attempts, last_error)
            VALUES (?, ?, 1, ?)
            ON CONFLICT(source_id, post_id) DO UPDATE SET
                attempts = attempts + 1,
                last_error = excluded.last_error,
                updated_at = CURRENT_TIMESTAMP
            """,
            (source_id, post_id, last_error),
        )
        conn.commit()
        row = conn.execute(
            "SELECT attempts FROM post_attempts WHERE source_id = ? AND post_id = ?",
            (source_id, post_id),
        ).fetchone()
        return int(row[0]) if row else 0
    finally:
        conn.close()


def has_any_posts(source_id: str, db_path: str = _DB_PATH) -> bool:
    conn = _connect(db_path)
    try:
        row = conn.execute(
            "SELECT 1 FROM posts WHERE source_id = ? LIMIT 1", (source_id,)
        ).fetchone()
        return row is not None
    finally:
        conn.close()


def is_processed(source_id: str, post_id: str, db_path: str = _DB_PATH) -> bool:
    conn = _connect(db_path)
    try:
        row = conn.execute(
            "SELECT 1 FROM posts WHERE source_id = ? AND post_id = ? LIMIT 1",
            (source_id, post_id),
        ).fetchone()
        return row is not None
    finally:
        conn.close()


def mark_processed(
    source_id: str,
    post_id: str,
    post_url: str,
    post_title: str,
    published_at: str | None,
    content_chars: int,
    skip_reason: str | None = None,
    db_path: str = _DB_PATH,
):
    conn = _connect(db_path)
    try:
        conn.execute(
            """
            INSERT INTO posts (source_id, post_id, post_url, post_title, published_at, content_chars, skip_reason)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(source_id, post_id) DO UPDATE SET
                post_url = excluded.post_url,
                post_title = excluded.post_title,
                published_at = excluded.published_at,
                content_chars = excluded.content_chars,
                skip_reason = excluded.skip_reason,
                processed_at = CURRENT_TIMESTAMP
            """,
            (source_id, post_id, post_url, post_title, published_at, content_chars, skip_reason),
        )
        conn.commit()
    finally:
        conn.close()


def get_recent_ticker_mentions(
    ticker_symbol: str,
    hours: int = 48,
    exclude_source_id: str | None = None,
    db_path: str = _DB_PATH,
) -> list[dict]:
    symbol = str(ticker_symbol or "").strip().upper()
    if not symbol:
        return []
    conn = _connect(db_path)
    try:
        rows = conn.execute(
            """
            SELECT source_id, source_name, post_url, telegram_message_url, published_at, created_at
            FROM signal_tickers
            WHERE UPPER(ticker_symbol) = ?
              AND COALESCE(datetime(published_at), created_at) >= datetime(CURRENT_TIMESTAMP, ?)
            ORDER BY COALESCE(datetime(published_at), created_at) DESC, id DESC
            """,
            (symbol, f"-{int(hours)} hours"),
        ).fetchall()
        mentions = []
        seen_sources = set()
        for row in rows:
            source_id = str(row["source_id"])
            if exclude_source_id and source_id == exclude_source_id:
                continue
            if source_id in seen_sources:
                continue
            seen_sources.add(source_id)
            mentions.append(
                {
                    "source_name": row["source_name"],
                    "url": row["telegram_message_url"] or row["post_url"],
                }
            )
        return mentions
    finally:
        conn.close()


def has_recent_author_ticker_direction(
    source_id: str,
    ticker_symbol: str,
    bias: str,
    hours: int = 48,
    db_path: str = _DB_PATH,
) -> bool:
    source = str(source_id or "").strip().lower()
    symbol = str(ticker_symbol or "").strip().upper()
    direction = str(bias or "").strip().lower()
    if not source or not symbol or direction not in ("bullish", "bearish"):
        return False
    conn = _connect(db_path)
    try:
        row = conn.execute(
            """
            SELECT 1
            FROM signal_tickers
            WHERE LOWER(source_id) = ?
              AND UPPER(ticker_symbol) = ?
              AND LOWER(COALESCE(bias, '')) = ?
              AND COALESCE(datetime(published_at), created_at) >= datetime(CURRENT_TIMESTAMP, ?)
            LIMIT 1
            """,
            (source, symbol, direction, f"-{int(hours)} hours"),
        ).fetchone()
        return row is not None
    finally:
        conn.close()


def record_signal_ledger(
    source_system: str,
    source_id: str,
    source_name: str,
    source_item_id: str,
    source_item_url: str,
    source_item_title: str,
    published_at: str | None,
    tickers: list[dict],
    analysis: dict,
    telegram_message_urls_by_symbol: dict[str, str | None] | None = None,
    telegram_chat_id: str | None = None,
    telegram_message_id: str | None = None,
    category: str | None = None,
    db_path: str = _DB_PATH,
):
    url_map = telegram_message_urls_by_symbol or {}
    rows = []
    raw_signal = json.dumps(analysis, ensure_ascii=False, sort_keys=True)
    confidence = float(analysis.get("confidence", 0.0))
    summary = str(analysis.get("summary", "") or "")
    for ticker in tickers:
        symbol = str(ticker.get("symbol", "") or "").strip().upper()
        if not symbol:
            continue
        rows.append(
            (
                source_system,
                source_id,
                source_name,
                source_item_id,
                source_item_url,
                source_item_title,
                published_at,
                url_map.get(symbol),
                telegram_chat_id,
                telegram_message_id,
                symbol,
                str(ticker.get("bias", "") or "").strip().lower(),
                confidence,
                str(ticker.get("thesis") or analysis.get("thesis") or ""),
                summary,
                str(ticker.get("timeframe") or analysis.get("timeframe") or ""),
                str(ticker.get("price_target") or ""),
                category or str(analysis.get("category", "") or ""),
                raw_signal,
            )
        )
    if not rows:
        return
    conn = _connect(db_path)
    try:
        conn.executemany(
            """
            INSERT INTO signal_ledger (
                source_system, source_id, source_name, source_item_id, source_item_url,
                source_item_title, published_at, telegram_message_url, telegram_chat_id,
                telegram_message_id, asset_symbol, bias, confidence, thesis, summary,
                timeframe, price_target, category, raw_signal
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(source_system, source_item_id, asset_symbol, bias) DO UPDATE SET
                source_id = excluded.source_id,
                source_name = excluded.source_name,
                source_item_url = excluded.source_item_url,
                source_item_title = excluded.source_item_title,
                published_at = excluded.published_at,
                alert_sent_at = CURRENT_TIMESTAMP,
                telegram_message_url = excluded.telegram_message_url,
                telegram_chat_id = excluded.telegram_chat_id,
                telegram_message_id = excluded.telegram_message_id,
                confidence = excluded.confidence,
                thesis = excluded.thesis,
                summary = excluded.summary,
                timeframe = excluded.timeframe,
                price_target = excluded.price_target,
                category = excluded.category,
                raw_signal = excluded.raw_signal,
                updated_at = CURRENT_TIMESTAMP
            """,
            rows,
        )
        conn.commit()
    finally:
        conn.close()



def record_signal_tickers(
    source_id: str,
    source_name: str,
    post_id: str,
    post_url: str,
    post_title: str,
    published_at: str | None,
    tickers: list[dict],
    telegram_message_urls_by_symbol: dict[str, str | None] | None = None,
    db_path: str = _DB_PATH,
):
    url_map = telegram_message_urls_by_symbol or {}
    rows = []
    for ticker in tickers:
        symbol = str(ticker.get("symbol", "") or "").strip().upper()
        if not symbol:
            continue
        rows.append(
            (
                source_id,
                source_name,
                post_id,
                post_url,
                post_title,
                published_at,
                symbol,
                str(ticker.get("bias", "") or "").strip().lower(),
                url_map.get(symbol),
            )
        )
    if not rows:
        return
    conn = _connect(db_path)
    try:
        conn.executemany(
            """
            INSERT INTO signal_tickers (
                source_id, source_name, post_id, post_url, post_title, published_at,
                ticker_symbol, bias, telegram_message_url
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(source_id, post_id, ticker_symbol) DO UPDATE SET
                source_name = excluded.source_name,
                post_url = excluded.post_url,
                post_title = excluded.post_title,
                published_at = excluded.published_at,
                bias = excluded.bias,
                telegram_message_url = excluded.telegram_message_url,
                created_at = CURRENT_TIMESTAMP
            """,
            rows,
        )
        conn.commit()
    finally:
        conn.close()


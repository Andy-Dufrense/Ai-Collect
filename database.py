"""
SQLite 数据持久化模块。

数据库只负责存储和查询，不依赖 Flask，也不负责联网抓取。
因此 cron 可以直接调用抓取逻辑，而网页应用可以同时读取数据库。
"""

from __future__ import annotations

import json
import hashlib
import re
import sqlite3
from collections.abc import Iterable, Iterator, Mapping
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from config import (
    AI_KEYWORDS,
    DISPLAY_TIME_ZONE,
    GITHUB_COMMIT_MIN_STARS,
    GITHUB_NEW_REPOSITORY_MIN_STARS,
    GITHUB_RELEASE_REPOSITORIES,
    NEWS_RETENTION_DAYS,
    RSS_SOURCES,
    get_database_path,
)
from content_classifier import (
    CONTENT_CLASSIFICATION_VERSION,
    classify_content_flags,
)
from github_quality import (
    is_pirated_software_repository,
    is_significant_commit_message,
    stars_from_summary,
)
from news_filter import (
    find_matched_keywords,
    is_github_spam_text,
    is_promotional_title,
    is_relevant_news,
)
from sogou_wechat import (
    build_stable_sogou_fallback_link,
    canonicalize_wechat_article_link,
    is_temporary_article_link,
)
from source_utils import is_safe_http_url
from text_utils import (
    is_likely_mojibake,
    normalized_title_key,
    recover_publish_time_from_summary,
    recover_title_from_summary,
    repair_mojibake,
    strip_title_category_prefix,
)


# link 使用 UNIQUE 唯一索引，从数据库层面保证同一篇资讯不会重复入库。
# app_meta 保存“上次抓取时间”等运行信息，不修改需求规定的 news 字段。
SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS news (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    title TEXT NOT NULL,
    link TEXT NOT NULL,
    source TEXT NOT NULL,
    publish_time TEXT,
    summary TEXT NOT NULL DEFAULT '',
    category TEXT NOT NULL DEFAULT 'RSS',
    dedupe_key TEXT,
    title_zh TEXT,
    title_key TEXT,
    is_hardware INTEGER NOT NULL DEFAULT 0,
    is_software INTEGER NOT NULL DEFAULT 0
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_news_link_unique
    ON news(link);

CREATE INDEX IF NOT EXISTS idx_news_publish_time
    ON news(publish_time DESC);

CREATE INDEX IF NOT EXISTS idx_news_title_key_time
    ON news(title_key, publish_time DESC);

CREATE TABLE IF NOT EXISTS app_meta (
    meta_key TEXT PRIMARY KEY,
    meta_value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS fetch_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    fetched_at TEXT NOT NULL,
    source_count INTEGER NOT NULL,
    successful_sources INTEGER NOT NULL,
    total_entries INTEGER NOT NULL,
    matched_entries INTEGER NOT NULL,
    new_count INTEGER NOT NULL,
    errors_json TEXT NOT NULL DEFAULT '[]'
);

CREATE INDEX IF NOT EXISTS idx_fetch_runs_fetched_at
    ON fetch_runs(fetched_at DESC);
"""


@contextmanager
def get_connection() -> Iterator[sqlite3.Connection]:
    """
    创建一个会自动关闭的数据库连接。

    每次操作都使用独立连接，比长期共享一个连接更适合 cron 与 Flask
    同时访问数据库的场景。timeout 可以让短暂写入冲突自动等待。
    """

    database_path = get_database_path()
    database_path.parent.mkdir(parents=True, exist_ok=True)

    connection = sqlite3.connect(database_path, timeout=15)
    connection.row_factory = sqlite3.Row
    try:
        # WAL 模式可以让网页读取与后台写入更好地并行。
        connection.execute("PRAGMA journal_mode = WAL")
        connection.execute("PRAGMA busy_timeout = 15000")
        yield connection
    finally:
        connection.close()


def initialize_database() -> None:
    """创建数据库、表、索引和运行信息表；重复调用不会清空已有数据。"""

    with get_connection() as connection:
        connection.executescript(SCHEMA_SQL)
        # 兼容已经创建过的旧数据库：category 是后加入的字段，需要就地迁移。
        columns = {
            str(row["name"])
            for row in connection.execute("PRAGMA table_info(news)").fetchall()
        }
        if "category" not in columns:
            connection.execute(
                "ALTER TABLE news ADD COLUMN category TEXT NOT NULL DEFAULT 'RSS'"
            )
        if "dedupe_key" not in columns:
            connection.execute("ALTER TABLE news ADD COLUMN dedupe_key TEXT")
        if "title_zh" not in columns:
            connection.execute("ALTER TABLE news ADD COLUMN title_zh TEXT")
        if "title_key" not in columns:
            connection.execute("ALTER TABLE news ADD COLUMN title_key TEXT")
        if "is_hardware" not in columns:
            connection.execute(
                "ALTER TABLE news "
                "ADD COLUMN is_hardware INTEGER NOT NULL DEFAULT 0"
            )
        if "is_software" not in columns:
            connection.execute(
                "ALTER TABLE news "
                "ADD COLUMN is_software INTEGER NOT NULL DEFAULT 0"
            )
        connection.execute(
            "UPDATE news SET dedupe_key = link "
            "WHERE dedupe_key IS NULL OR dedupe_key = ''"
        )
        connection.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_news_dedupe_unique "
            "ON news(dedupe_key)"
        )
        connection.execute(
            "CREATE INDEX IF NOT EXISTS idx_news_content_flags "
            "ON news(is_hardware, is_software, publish_time DESC)"
        )
        connection.execute(
            "CREATE INDEX IF NOT EXISTS idx_news_title_key_time "
            "ON news(title_key, publish_time DESC)"
        )
        rows = connection.execute("SELECT id, title FROM news").fetchall()
        connection.executemany(
            "UPDATE news SET title_key = ? WHERE id = ?",
            [
                (normalized_title_key(str(row["title"] or "")), int(row["id"]))
                for row in rows
            ],
        )
        _repair_existing_mojibake_news(connection)
        _purge_unrepairable_mojibake_news(connection)
        _repair_temporary_news_links(connection)
        _purge_unstable_forum_redirect_news(connection)
        _purge_invalid_direct_site_pages(connection)
        _purge_existing_github_spam(connection)
        _purge_low_value_github_discovery_news(connection)
        _purge_existing_promotional_news(connection)
        _purge_future_news(connection)
        _purge_low_value_sogou_news(connection)
        _dedupe_existing_baidu_news(connection)
        _purge_retired_baidu_sources(connection)
        _purge_existing_out_of_scope_news(connection)
        _backfill_content_classifications(connection)
        connection.commit()


def _repair_existing_mojibake_news(
    connection: sqlite3.Connection,
) -> None:
    """
    修复旧数据库中已经保存的 UTF-8 乱码。

    某些浏览器、终端或导入脚本会把 UTF-8 误当成 MacRoman/Windows 编码，
    形成“‰∏ÄÈ¶ñ”一类字符串。这里在启动时逐条检查并原地修复，正常中文
    不会发生变化。
    """

    rows = connection.execute(
        """
        SELECT id, title, title_zh, summary, source, category
        FROM news
        """
    ).fetchall()
    updates: list[tuple[str, str, str, str, str, int]] = []
    for row in rows:
        original = (
            str(row["title"] or ""),
            str(row["title_zh"] or ""),
            str(row["summary"] or ""),
            str(row["source"] or ""),
            str(row["category"] or ""),
        )
        repaired = tuple(repair_mojibake(value) for value in original)
        if repaired != original:
            updates.append((*repaired, int(row["id"])))
    if updates:
        connection.executemany(
            """
            UPDATE news
            SET title = ?,
                title_zh = ?,
                summary = ?,
                source = ?,
                category = ?
            WHERE id = ?
            """,
            updates,
        )


def _purge_unrepairable_mojibake_news(
    connection: sqlite3.Connection,
) -> None:
    """删除仍无法可靠还原的已知中文来源乱码记录。"""

    rows = connection.execute(
        """
        SELECT id, title, summary
        FROM news
        WHERE source = '中国电子琴信息网'
        """
    ).fetchall()
    bad_ids = [
        int(row["id"])
        for row in rows
        if is_likely_mojibake(
            f"{row['title'] or ''} {row['summary'] or ''}"
        )
    ]
    if not bad_ids:
        return
    placeholders = ",".join("?" for _ in bad_ids)
    connection.execute(
        f"DELETE FROM news WHERE id IN ({placeholders})",
        bad_ids,
    )


def _repair_temporary_news_links(connection: sqlite3.Connection) -> None:
    """
    把旧数据库中的临时搜狗/微信链接替换为稳定入口。

    有 __biz、mid、idx、sn 的微信链接会转换为永久文章地址；没有这些
    参数时，使用完整标题生成可按标题重新定位的搜狗搜索链接。
    """

    rows = connection.execute(
        "SELECT id, title, link FROM news"
    ).fetchall()
    updates: list[tuple[str, int]] = []
    for row in rows:
        link = str(row["link"] or "")
        if not is_temporary_article_link(link):
            continue
        canonical_link = canonicalize_wechat_article_link(link)
        stable_link = canonical_link or build_stable_sogou_fallback_link(
            str(row["title"] or ""),
            anchor=f"news-{int(row['id'])}",
        )
        updates.append((stable_link, int(row["id"])))
    if updates:
        connection.executemany(
            "UPDATE news SET link = ? WHERE id = ?",
            updates,
        )


def _purge_unstable_forum_redirect_news(
    connection: sqlite3.Connection,
) -> None:
    """删除无法证明真实发布日期的旧论坛跳转记录。"""

    connection.execute(
        """
        DELETE FROM news
        WHERE source = '键盘中国'
          AND link LIKE '%forum.php?mod=redirect%'
          AND link LIKE '%goto=lastpost%'
        """
    )


def _purge_invalid_direct_site_pages(
    connection: sqlite3.Connection,
) -> None:
    """删除论坛用户主页、版块目录等不是资讯文章的页面。"""

    connection.execute(
        """
        DELETE FROM news
        WHERE link LIKE '%space-username-%'
           OR link LIKE '%space-uid-%'
           OR link LIKE '%/forum-%'
        """
    )


def _purge_existing_github_spam(connection: sqlite3.Connection) -> None:
    """删除旧版本抓取时已经写入数据库的 GitHub 批量引流内容。"""

    rows = connection.execute(
        """
        SELECT id, title, summary
        FROM news
        WHERE source LIKE 'GitHub%'
        """
    ).fetchall()
    spam_ids = [
        int(row["id"])
        for row in rows
        if is_github_spam_text(
            f"{row['title'] or ''} {row['summary'] or ''}"
        )
    ]
    if spam_ids:
        placeholders = ",".join("?" for _ in spam_ids)
        connection.execute(
            f"DELETE FROM news WHERE id IN ({placeholders})",
            spam_ids,
        )


def _github_update_payload(title: str) -> str:
    """从统一的 GitHub 标题格式中提取 commit 或 Release 正文。"""

    value = str(title or "").strip()
    for prefix in (
        "GitHub · AI+音乐新项目：",
        "GitHub · AI+音乐新功能：",
        "GitHub · AI+音乐新发布：",
        "GitHub - 新发布：",
        "GitHub - 新更新：",
    ):
        if value.startswith(prefix):
            value = value[len(prefix):].strip()
            break
    return re.sub(r"\s*（[^（）]+）\s*$", "", value).strip()


def _purge_low_value_github_discovery_news(
    connection: sqlite3.Connection,
) -> None:
    """
    清理旧版本已经入库的低热度 GitHub 项目和普通小提交。

    固定跟踪项目的正式 Release 不受普通提交阈值影响；其余仓库必须达到
    当前 Stars 门槛，提交消息也必须属于重大功能、模型或架构变化。
    """

    release_sources = {
        f"GitHub · {repository}"
        for repository in GITHUB_RELEASE_REPOSITORIES
    }
    rows = connection.execute(
        """
        SELECT id, title, summary, source
        FROM news
        WHERE source = 'GitHub 项目发现'
           OR source LIKE 'GitHub · %'
        """
    ).fetchall()
    rejected_ids: list[int] = []
    for row in rows:
        source = str(row["source"] or "").strip()
        title = str(row["title"] or "").strip()
        summary = str(row["summary"] or "").strip()
        stars = stars_from_summary(summary)

        if source == "GitHub 项目发现":
            if (
                stars < GITHUB_NEW_REPOSITORY_MIN_STARS
                or not find_matched_keywords(
                    f"{title} {summary}",
                    AI_KEYWORDS,
                )
                or is_pirated_software_repository(title, summary)
            ):
                rejected_ids.append(int(row["id"]))
            continue

        # 固定跟踪项目的 Release 是有意维护的核心数据，不按普通 commit
        # 规则删除。
        if source in release_sources:
            continue
        message = _github_update_payload(title)
        if (
            stars < GITHUB_COMMIT_MIN_STARS
            or not is_significant_commit_message(message)
            or is_pirated_software_repository(title, summary)
        ):
            rejected_ids.append(int(row["id"]))

    if rejected_ids:
        placeholders = ",".join("?" for _ in rejected_ids)
        connection.execute(
            f"DELETE FROM news WHERE id IN ({placeholders})",
            rejected_ids,
        )


def _purge_existing_promotional_news(
    connection: sqlite3.Connection,
) -> None:
    """清理旧版本已经写入数据库的价格、折扣和限时促销文章。"""

    rows = connection.execute(
        """
        SELECT id, title, title_zh
        FROM news
        """
    ).fetchall()
    promotional_ids = [
        int(row["id"])
        for row in rows
        if is_promotional_title(
            str(row["title"] or ""),
            str(row["title_zh"] or ""),
        )
    ]
    if promotional_ids:
        placeholders = ",".join("?" for _ in promotional_ids)
        connection.execute(
            f"DELETE FROM news WHERE id IN ({placeholders})",
            promotional_ids,
        )


def _purge_future_news(connection: sqlite3.Connection) -> None:
    """
    清理明显不可信的未来发布时间。

    不可信 GitHub 仓库会伪造 2035、2070 等 commit 时间；如果不拦截，
    它们会因为“发布时间倒序”长期占据首页。
    """

    maximum_future = (
        datetime.now(timezone.utc) + timedelta(days=1)
    ).isoformat(timespec="seconds")
    connection.execute(
        """
        DELETE FROM news
        WHERE publish_time IS NOT NULL
          AND publish_time != ''
          AND publish_time > ?
        """,
        (maximum_future,),
    )


def _purge_low_value_sogou_news(connection: sqlite3.Connection) -> None:
    """清理旧规则带入的泛 AI、活动招募和纯音乐资讯。"""

    rows = connection.execute(
        """
        SELECT id, title, summary, category, source
        FROM news
        WHERE category = '搜狗微信'
        """
    ).fetchall()
    rejected_ids = [
        int(row["id"])
        for row in rows
        if not is_relevant_news(
            str(row["title"] or ""),
            str(row["summary"] or ""),
            category=str(row["category"] or ""),
            source=str(row["source"] or ""),
        )
    ]
    if rejected_ids:
        placeholders = ",".join("?" for _ in rejected_ids)
        connection.execute(
            f"DELETE FROM news WHERE id IN ({placeholders})",
            rejected_ids,
        )


def _dedupe_existing_baidu_news(connection: sqlite3.Connection) -> None:
    """
    按规范化标题合并百度重复结果。

    百度搜索会为同一篇文章生成多个带不同 token 的跳转链接。仅按 URL
    去重会保留多份相同标题，因此百度来源额外使用稳定标题哈希作为键。
    """

    rows = connection.execute(
        """
        SELECT id, title, publish_time, source
        FROM news
        WHERE source LIKE '百度新闻：%'
        ORDER BY publish_time DESC, id DESC
        """
    ).fetchall()
    seen_keys: set[str] = set()
    updates: list[tuple[str, int]] = []
    duplicate_ids: list[int] = []
    kept_titles_by_source: dict[str, list[set[str]]] = {}

    def title_grams(title: str) -> set[str]:
        normalized = re.sub(r"[^0-9a-z\u3400-\u9fff]", "", title.casefold())
        if len(normalized) < 4:
            return {normalized} if normalized else set()
        return {
            normalized[index:index + 2]
            for index in range(len(normalized) - 1)
        }

    def is_near_duplicate(left: set[str], right: set[str]) -> bool:
        if not left or not right:
            return False
        overlap = len(left & right)
        return overlap / len(left | right) >= 0.35

    for row in rows:
        title = str(row["title"] or "").strip()
        source = str(row["source"] or "").strip()
        normalized = re.sub(r"\s+", "", title).casefold()
        dedupe_key = (
            "baidu:"
            + hashlib.sha256(normalized.encode("utf-8")).hexdigest()
        )
        if dedupe_key in seen_keys:
            duplicate_ids.append(int(row["id"]))
            continue
        signature = title_grams(title)
        source_signatures = kept_titles_by_source.setdefault(source, [])
        if any(
            is_near_duplicate(signature, existing)
            for existing in source_signatures
        ):
            duplicate_ids.append(int(row["id"]))
            continue
        seen_keys.add(dedupe_key)
        source_signatures.append(signature)
        updates.append((dedupe_key, int(row["id"])))

    if duplicate_ids:
        placeholders = ",".join("?" for _ in duplicate_ids)
        connection.execute(
            f"DELETE FROM news WHERE id IN ({placeholders})",
            duplicate_ids,
        )
    if updates:
        connection.executemany(
            "UPDATE news SET dedupe_key = ? WHERE id = ?",
            updates,
        )


def _purge_existing_out_of_scope_news(
    connection: sqlite3.Connection,
) -> None:
    """用当前统一规则清理所有来源中已经不符合范围的旧资讯。"""

    rows = connection.execute(
        """
        SELECT id, title, summary, category, source
        FROM news
        """
    ).fetchall()
    rejected_ids = [
        int(row["id"])
        for row in rows
        if not is_relevant_news(
            str(row["title"] or ""),
            str(row["summary"] or ""),
            category=str(row["category"] or ""),
            source=str(row["source"] or ""),
        )
    ]
    if rejected_ids:
        placeholders = ",".join("?" for _ in rejected_ids)
        connection.execute(
            f"DELETE FROM news WHERE id IN ({placeholders})",
            rejected_ids,
        )


def _purge_retired_baidu_sources(connection: sqlite3.Connection) -> None:
    """清理已经不在当前配置中的旧百度查询，避免更换关键词后残留。"""

    active_sources = {
        str(source.get("source", "")).strip()
        for source in RSS_SOURCES
        if str(source.get("source", "")).startswith("百度新闻：")
    }
    if not active_sources:
        connection.execute("DELETE FROM news WHERE source LIKE '百度新闻：%'")
        return
    placeholders = ",".join("?" for _ in active_sources)
    connection.execute(
        "DELETE FROM news "
        "WHERE source LIKE '百度新闻：%' "
        f"AND source NOT IN ({placeholders})",
        tuple(sorted(active_sources)),
    )


def _backfill_content_classifications(
    connection: sqlite3.Connection,
) -> None:
    """
    给旧数据库和旧 JSON 导入的资讯补齐硬件/软件分类。

    版本号保存在 app_meta 中，因此正常启动只检查一次，不会每次打开网页
    都重新计算全部文章。以后修改分类规则时提升版本号即可自动重算。
    """

    version_row = connection.execute(
        """
        SELECT meta_value
        FROM app_meta
        WHERE meta_key = 'content_classification_version'
        """
    ).fetchone()
    if (
        version_row
        and str(version_row["meta_value"]) == CONTENT_CLASSIFICATION_VERSION
    ):
        return

    rows = connection.execute(
        """
        SELECT id, title, summary, category, source
        FROM news
        """
    ).fetchall()
    updates = []
    for row in rows:
        is_hardware, is_software = classify_content_flags(
            str(row["title"] or ""),
            str(row["summary"] or ""),
            category=str(row["category"] or ""),
            source=str(row["source"] or ""),
        )
        updates.append(
            (int(is_hardware), int(is_software), int(row["id"]))
        )
    if updates:
        connection.executemany(
            """
            UPDATE news
            SET is_hardware = ?, is_software = ?
            WHERE id = ?
            """,
            updates,
        )

    connection.execute(
        """
        INSERT INTO app_meta (meta_key, meta_value)
        VALUES ('content_classification_version', ?)
        ON CONFLICT(meta_key) DO UPDATE SET meta_value = excluded.meta_value
        """,
        (CONTENT_CLASSIFICATION_VERSION,),
    )


def _normalize_utc_datetime(value: datetime) -> datetime:
    """把 datetime 转成带 UTC 时区的值，统一数据库中的时间格式。"""

    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def save_news_items(
    items: Iterable[Mapping[str, Any]],
    fetched_at: datetime,
) -> int:
    """
    批量保存资讯，并返回本次真正新增的条数。

    使用 INSERT OR IGNORE 依赖 link 唯一索引去重：数据库已有相同链接时，
    这条数据会被安静跳过，不会覆盖已有标题或简介，也不会产生重复卡片。
    """

    fetched_at_utc = _normalize_utc_datetime(fetched_at)
    inserted_count = 0

    with get_connection() as connection:
        for item in items:
            title = strip_title_category_prefix(
                repair_mojibake(str(item.get("title", ""))).strip()
            )
            link = str(item.get("link", "")).strip()
            source = repair_mojibake(
                str(item.get("source", ""))
            ).strip()
            summary = repair_mojibake(
                str(item.get("summary", ""))
            ).strip()
            title = recover_title_from_summary(
                source,
                title,
                summary,
            )
            title = strip_title_category_prefix(title)
            raw_publish_time = item.get("publish_time")
            publish_time = (
                str(raw_publish_time).strip()
                if raw_publish_time is not None
                else None
            )
            if not publish_time or publish_time.casefold() == "none":
                publish_time = None
            publish_time = recover_publish_time_from_summary(
                source,
                summary,
                fetched_at_utc,
                publish_time,
            )
            parsed_publish_time: datetime | None = None
            if publish_time:
                try:
                    parsed_publish_time = datetime.fromisoformat(
                        publish_time.replace("Z", "+00:00")
                    )
                    if parsed_publish_time.tzinfo is None:
                        parsed_publish_time = parsed_publish_time.replace(
                            tzinfo=timezone.utc
                        )
                    if parsed_publish_time.astimezone(
                        timezone.utc
                    ) > fetched_at_utc + timedelta(days=1):
                        continue
                except ValueError:
                    continue
            category = (
                repair_mojibake(str(item.get("category", ""))).strip()
                or "RSS"
            )
            source_focus = str(item.get("source_focus", "")).strip().casefold()
            dedupe_key = str(item.get("dedupe_key", "")).strip() or link
            title_key = normalized_title_key(title)
            raw_title_zh = item.get("title_zh")
            title_zh = (
                str(raw_title_zh).strip() if raw_title_zh is not None else None
            )
            if not title_zh or title_zh.casefold() == "none":
                title_zh = None
            else:
                title_zh = strip_title_category_prefix(
                    repair_mojibake(title_zh)
                )
                if is_likely_mojibake(title_zh):
                    title_zh = None
            if title_zh and len(re.findall(r"[\u3400-\u9fff]", title)) >= 2:
                # 原始标题已经是中文时，不使用旧机器翻译字段，避免错误翻译
                # 覆盖已经修复的原始标题。
                title_zh = None
            is_hardware, is_software = classify_content_flags(
                title,
                summary,
                category=category,
                source=source,
                focus=source_focus,
            )

            # 标题、链接和来源是有效资讯的最低要求，缺失时直接跳过。
            if (
                not title
                or not link
                or not source
                or not is_safe_http_url(link)
            ):
                continue
            if source.startswith("GitHub") and is_github_spam_text(
                f"{title} {summary}"
            ):
                continue
            if is_promotional_title(title, title_zh or ""):
                continue

            existing_dedupe = connection.execute(
                "SELECT 1 FROM news WHERE dedupe_key = ? LIMIT 1",
                (dedupe_key,),
            ).fetchone()
            if (
                existing_dedupe is None
                and title_key
                and parsed_publish_time is not None
            ):
                published_utc = parsed_publish_time.astimezone(timezone.utc)
                duplicate_title = connection.execute(
                    """
                    SELECT 1
                    FROM news
                    WHERE title_key = ?
                      AND publish_time BETWEEN ? AND ?
                    LIMIT 1
                    """,
                    (
                        title_key,
                        (
                            published_utc - timedelta(days=7)
                        ).isoformat(timespec="seconds"),
                        (
                            published_utc + timedelta(days=7)
                        ).isoformat(timespec="seconds"),
                    ),
                ).fetchone()
                if duplicate_title is not None:
                    continue

            cursor = connection.execute(
                """
                INSERT OR IGNORE INTO news
                    (
                        title,
                        link,
                        source,
                        publish_time,
                        summary,
                        category,
                        dedupe_key,
                        title_zh,
                        title_key,
                        is_hardware,
                        is_software
                    )
                VALUES
                    (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    title,
                    link,
                    source,
                    publish_time,
                    summary,
                    category,
                    dedupe_key,
                    title_zh,
                    title_key,
                    int(is_hardware),
                    int(is_software),
                ),
            )
            inserted_count += cursor.rowcount
            if cursor.rowcount == 0:
                # 搜狗跳转链接的 token 会变化，但 dedupe_key 保持稳定。
                # 更新为最新链接，保证旧文章不会因为链接变化重复入库。
                connection.execute(
                    """
                    UPDATE news
                    SET title = ?,
                        link = ?,
                        source = ?,
                        publish_time = COALESCE(?, publish_time),
                        summary = ?,
                        category = ?,
                        title_zh = COALESCE(?, title_zh),
                        title_key = ?,
                        is_hardware = ?,
                        is_software = ?
                    WHERE dedupe_key = ?
                    """,
                    (
                        title,
                        link,
                        source,
                        publish_time,
                        summary,
                        category,
                        title_zh,
                        title_key,
                        int(is_hardware),
                        int(is_software),
                        dedupe_key,
                    ),
                )

        # 即使本轮没有新资讯，也记录抓取时间，页面可以显示任务确实运行过。
        connection.execute(
            """
            INSERT INTO app_meta (meta_key, meta_value)
            VALUES ('last_fetch_at', ?)
            ON CONFLICT(meta_key) DO UPDATE SET meta_value = excluded.meta_value
            """,
            (fetched_at_utc.isoformat(timespec="seconds"),),
        )
        connection.commit()

    return inserted_count


def get_all_news() -> list[dict[str, Any]]:
    """
    按发布时间倒序返回全部资讯。

    publish_time 保存为 UTC ISO 8601 字符串，因此可以直接按字符串排序。
    没有发布时间的资讯排在最后，避免未知时间干扰最新内容。
    """

    with get_connection() as connection:
        rows = connection.execute(
            """
            SELECT
                id,
                title,
                link,
                source,
                publish_time,
                summary,
                category,
                dedupe_key,
                title_zh,
                is_hardware,
                is_software
            FROM news
            ORDER BY
                CASE WHEN publish_time IS NULL OR publish_time = '' THEN 1 ELSE 0 END,
                publish_time DESC,
                id DESC
            """
        ).fetchall()
    news_items: list[dict[str, Any]] = []
    for row in rows:
        item = dict(row)
        item["is_hardware"] = bool(item["is_hardware"])
        item["is_software"] = bool(item["is_software"])
        news_items.append(item)
    return news_items


def get_news_count() -> int:
    """返回当前数据库收录的资讯总数。"""

    with get_connection() as connection:
        row = connection.execute("SELECT COUNT(*) AS total FROM news").fetchone()
    return int(row["total"]) if row else 0


def get_last_fetch_time() -> str | None:
    """读取上一次抓取任务的完成时间；从未抓取时返回 None。"""

    with get_connection() as connection:
        row = connection.execute(
            "SELECT meta_value FROM app_meta WHERE meta_key = 'last_fetch_at'"
        ).fetchone()
    return str(row["meta_value"]) if row else None


def delete_news_by_ids(news_ids: Iterable[int]) -> int:
    """按 ID 删除人工明确判定为无关的新闻，返回删除数量。"""

    ids = [int(news_id) for news_id in news_ids]
    if not ids:
        return 0
    placeholders = ",".join("?" for _ in ids)
    with get_connection() as connection:
        cursor = connection.execute(
            f"DELETE FROM news WHERE id IN ({placeholders})",
            ids,
        )
        connection.commit()
    return cursor.rowcount


def purge_news_outside_retention(
    retention_days: int = NEWS_RETENTION_DAYS,
) -> int:
    """
    删除超出自然日保留窗口以及发布时间未知的新闻。

    60 天窗口按北京时间计算，例如 11 月 18 日保留 9 月 20 日至 11 月 18 日。
    """

    try:
        zone = ZoneInfo(DISPLAY_TIME_ZONE)
    except ZoneInfoNotFoundError:
        zone = ZoneInfo("Asia/Shanghai")
    today_local = datetime.now(timezone.utc).astimezone(zone).date()
    first_local_date = today_local - timedelta(days=max(1, retention_days) - 1)
    cutoff_utc = datetime(
        first_local_date.year,
        first_local_date.month,
        first_local_date.day,
        tzinfo=zone,
    ).astimezone(timezone.utc)

    with get_connection() as connection:
        cursor = connection.execute(
            """
            DELETE FROM news
            WHERE publish_time IS NULL OR publish_time < ?
            """,
            (cutoff_utc.isoformat(timespec="seconds"),),
        )
        connection.commit()
    return cursor.rowcount


def record_fetch_run(
    *,
    fetched_at: datetime,
    source_count: int,
    successful_sources: int,
    total_entries: int,
    matched_entries: int,
    new_count: int,
    errors: Iterable[str],
) -> None:
    """
    保存一条抓取运行记录。

    news 表只保存最终资讯，而 fetch_runs 表保存每次任务是否成功、
    抓到了多少内容以及出错来源。两部分职责分开，统计信息不会污染新闻数据。
    """

    fetched_at_utc = _normalize_utc_datetime(fetched_at)
    errors_json = json.dumps(list(errors), ensure_ascii=False)

    with get_connection() as connection:
        connection.execute(
            """
            INSERT INTO fetch_runs (
                fetched_at,
                source_count,
                successful_sources,
                total_entries,
                matched_entries,
                new_count,
                errors_json
            )
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                fetched_at_utc.isoformat(timespec="seconds"),
                source_count,
                successful_sources,
                total_entries,
                matched_entries,
                new_count,
                errors_json,
            ),
        )
        connection.commit()


def get_latest_fetch_run() -> dict[str, Any] | None:
    """
    返回最近一次抓取任务的状态。

    错误详情会转换成 Python 列表，供命令行排障使用；网页只展示失败数量，
    避免将代理、内部地址等异常文本直接暴露在浏览器中。
    """

    with get_connection() as connection:
        row = connection.execute(
            """
            SELECT
                id,
                fetched_at,
                source_count,
                successful_sources,
                total_entries,
                matched_entries,
                new_count,
                errors_json
            FROM fetch_runs
            ORDER BY id DESC
            LIMIT 1
            """
        ).fetchone()

    if not row:
        return None

    result = dict(row)
    try:
        result["errors"] = json.loads(result.pop("errors_json"))
    except (json.JSONDecodeError, TypeError):
        result["errors"] = []
    result["failed_sources"] = (
        int(result["source_count"]) - int(result["successful_sources"])
    )
    return result


def set_worker_heartbeat(heartbeat_at: datetime) -> None:
    """
    更新后台抓取进程的心跳时间。

    工作进程启动和每轮抓取结束后都会调用此函数。网页通过心跳是否足够新
    来判断自动同步是否真正在线，而不是只根据 PID 文件猜测。
    """

    heartbeat_utc = _normalize_utc_datetime(heartbeat_at)
    with get_connection() as connection:
        connection.execute(
            """
            INSERT INTO app_meta (meta_key, meta_value)
            VALUES ('worker_heartbeat_at', ?)
            ON CONFLICT(meta_key) DO UPDATE SET meta_value = excluded.meta_value
            """,
            (heartbeat_utc.isoformat(timespec="seconds"),),
        )
        connection.commit()


def get_worker_heartbeat() -> str | None:
    """返回后台工作进程最近一次心跳时间。"""

    with get_connection() as connection:
        row = connection.execute(
            """
            SELECT meta_value
            FROM app_meta
            WHERE meta_key = 'worker_heartbeat_at'
            """
        ).fetchone()
    return str(row["meta_value"]) if row else None


def clear_worker_heartbeat() -> None:
    """工作进程正常退出时清理心跳，网页会立即显示自动同步离线。"""

    with get_connection() as connection:
        connection.execute(
            "DELETE FROM app_meta WHERE meta_key = 'worker_heartbeat_at'"
        )
        connection.commit()


def get_meta_value(key: str) -> str | None:
    """读取 app_meta 中的通用运行状态。"""

    with get_connection() as connection:
        row = connection.execute(
            "SELECT meta_value FROM app_meta WHERE meta_key = ?",
            (key,),
        ).fetchone()
    return str(row["meta_value"]) if row else None


def set_meta_value(key: str, value: str) -> None:
    """写入 app_meta 中的通用运行状态。"""

    with get_connection() as connection:
        connection.execute(
            """
            INSERT INTO app_meta (meta_key, meta_value)
            VALUES (?, ?)
            ON CONFLICT(meta_key) DO UPDATE SET meta_value = excluded.meta_value
            """,
            (key, value),
        )
        connection.commit()


def clear_meta_value(key: str) -> None:
    """删除一条运行状态，例如工作进程退出时清除下次刷新时间。"""

    with get_connection() as connection:
        connection.execute("DELETE FROM app_meta WHERE meta_key = ?", (key,))
        connection.commit()

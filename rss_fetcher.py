"""
RSS 抓取、解析与入库模块。

该模块不依赖 Flask，既可以被 app.py 手动触发，也可以由 cron 通过
fetch_news.py 独立运行。网络请求使用 requests，RSS 内容交给 feedparser。
"""

from __future__ import annotations

import calendar
import fcntl
import hashlib
import html
import ipaddress
import logging
import os
import re
import socket
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlparse, urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import feedparser
import requests
from bs4 import BeautifulSoup
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from config import (
    BAIDU_BLOCK_COOLDOWN_SECONDS,
    BAIDU_QUERY_DELAY_SECONDS,
    DATA_DIR,
    DISPLAY_TIME_ZONE,
    FETCH_TIME_BUDGET_SECONDS,
    GITHUB_DISCOVERY_ENABLED,
    GITHUB_RELEASE_REPOSITORIES,
    NEWS_RETENTION_DAYS,
    PROXY_AUTO_DISCOVERY,
    PROXY_DISCOVERY_PORTS,
    PROXY_PROBE_TIMEOUT_SECONDS,
    NEWS_DIRECT_FALLBACK,
    NEWS_PROXY,
    REQUEST_BACKOFF_SECONDS,
    REQUEST_RETRY_COUNT,
    REQUEST_TIMEOUT_SECONDS,
    RSS_SOURCES,
    SOGOU_MIN_INTERVAL_SECONDS,
    SOGOU_MAX_QUERIES_PER_RUN,
    SOGOU_FILTER_VERSION,
    SOGOU_EXPLICIT_SITES,
    SOGOU_QUERY_DELAY_SECONDS,
    SOGOU_RECENT_TIME_RANGE,
    SOGOU_WECHAT_QUERIES,
    WATCHED_ARTICLE_URLS,
    get_fetch_lock_path,
)
from database import (
    get_meta_value,
    initialize_database,
    purge_news_outside_retention,
    record_fetch_run,
    save_news_items,
    set_meta_value,
)
from news_filter import is_relevant_news
from github_discovery import fetch_github_discovery
from github_releases import fetch_github_releases
from direct_site import fetch_direct_site
from sogou_wechat import fetch_sogou_query
from source_utils import redact_url
from wechat_article import fetch_wechat_article


LOGGER = logging.getLogger(__name__)
MAX_SUMMARY_LENGTH = 500

SOURCE_ALLOWED_DOMAINS: dict[str, tuple[str, ...]] = {
    "百度新闻：小旭音乐": ("xiaoxumusic.com",),
    "百度新闻：Soomal": ("soomal.com",),
    "百度新闻：音频应用": ("audiobar.cn", "audiobar.net"),
}


def _is_allowed_source_result(source: str, link: str) -> bool:
    """限制具名站点的搜索结果只能来自该站点官方域名。"""

    allowed_domains = SOURCE_ALLOWED_DOMAINS.get(source)
    if not allowed_domains:
        return True
    hostname = (urlsplit(link).hostname or "").casefold()
    if not hostname:
        return False
    return any(
        hostname == domain or hostname.endswith(f".{domain}")
        for domain in allowed_domains
    )


class FetchAlreadyRunningError(RuntimeError):
    """已有抓取任务正在运行时抛出，避免两个任务同时下载和写库。"""


@dataclass
class FetchRoute:
    """一条可能可用的网络通道及其 requests 会话。"""

    label: str
    session: requests.Session


@dataclass
class FetchResult:
    """一次完整抓取任务的统计结果，供命令行和网页共同使用。"""

    fetched_at: datetime
    source_count: int
    successful_sources: int
    total_entries: int
    matched_entries: int
    new_count: int
    errors: list[str] = field(default_factory=list)

    @property
    def failed_sources(self) -> int:
        """网络或解析失败的数据源数量。"""

        return self.source_count - self.successful_sources


@dataclass(frozen=True)
class ParsedFeedEntry:
    """feedparser 和容错解析器共用的最小条目结构。"""

    title: str
    link: str
    summary: str
    publish_time: str | None


def _baidu_dedupe_key(title: str) -> str:
    """百度搜索会为同一文章返回不同跳转链接，因此用规范化标题去重。"""

    normalized = re.sub(r"\s+", "", title).casefold()
    digest = hashlib.sha256(normalized.encode("utf-8")).hexdigest()
    return f"baidu:{digest}"


def _build_http_session(
    use_environment_proxy: bool = True,
    proxy_url: str | None = None,
    retry_count: int | None = None,
) -> requests.Session:
    """
    创建带自动重试的网络会话。

    requests 默认会读取 HTTP_PROXY/HTTPS_PROXY；如果设置了 NEWS_PROXY，
    则优先使用该代理地址。直连会话会关闭 trust_env，确保请求不会再次
    意外读取失效的环境代理。
    """

    session = requests.Session()
    session.trust_env = use_environment_proxy
    session.headers.update(
        {
            "User-Agent": (
                "Mozilla/5.0 (X11; Linux x86_64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/126.0 Safari/537.36 AI-Music-News/1.0"
            ),
            "Accept": "application/rss+xml, application/xml, text/xml, */*",
        }
    )

    if proxy_url:
        # 自动发现的代理必须显式传入，并关闭环境变量代理，防止被旧值覆盖。
        session.trust_env = False
        session.proxies.update({"http": proxy_url, "https": proxy_url})
    elif use_environment_proxy and NEWS_PROXY:
        session.proxies.update({"http": NEWS_PROXY, "https": NEWS_PROXY})

    effective_retry_count = (
        REQUEST_RETRY_COUNT if retry_count is None else retry_count
    )
    retry_strategy = Retry(
        total=effective_retry_count,
        connect=effective_retry_count,
        read=effective_retry_count,
        status=effective_retry_count,
        backoff_factor=REQUEST_BACKOFF_SECONDS,
        status_forcelist=(429, 500, 502, 503, 504),
        allowed_methods=frozenset({"GET"}),
        raise_on_status=False,
    )
    adapter = HTTPAdapter(max_retries=retry_strategy)
    session.mount("http://", adapter)
    session.mount("https://", adapter)
    return session


def _proxy_endpoint(proxy_url: str) -> tuple[str, int] | None:
    """从 HTTP(S) 代理 URL 中提取主机和端口，忽略账号密码等认证信息。"""

    normalized = proxy_url if "://" in proxy_url else f"http://{proxy_url}"
    try:
        from urllib.parse import urlsplit

        parsed = urlsplit(normalized)
        if not parsed.hostname:
            return None
        default_port = 443 if parsed.scheme == "https" else 80
        return parsed.hostname, parsed.port or default_port
    except ValueError:
        return None


def _tcp_reachable(host: str, port: int, timeout: float | None = None) -> bool:
    """快速检查 TCP 端口是否可连接，不发送 HTTP 请求。"""

    probe_timeout = timeout or PROXY_PROBE_TIMEOUT_SECONDS
    try:
        with socket.create_connection((host, port), timeout=probe_timeout):
            return True
    except OSError:
        return False


def _default_gateway() -> str | None:
    """从 Linux 路由表读取默认网关，找不到时返回 None。"""

    try:
        with open("/proc/net/route", encoding="utf-8") as route_file:
            for line in route_file:
                fields = line.split()
                if len(fields) < 3 or fields[1] != "00000000":
                    continue
                # /proc 中的 IPv4 地址使用小端十六进制表示。
                raw = bytes.fromhex(fields[2])
                return str(ipaddress.IPv4Address(raw[::-1]))
    except (OSError, ValueError):
        pass
    return None


def _arp_hosts() -> list[str]:
    """读取 ARP 表中的局域网主机，尤其是提供网页访问的 Windows 主机。"""

    hosts: list[str] = []
    try:
        with open("/proc/net/arp", encoding="utf-8") as arp_file:
            next(arp_file, None)
            for line in arp_file:
                fields = line.split()
                if len(fields) >= 4 and fields[3] != "00:00:00:00:00:00":
                    hosts.append(fields[0])
    except OSError:
        pass
    return hosts


def _proxy_candidates() -> list[str]:
    """
    汇总环境变量和自动发现的代理 URL。

    VMware NAT 中 Windows 主机通常是虚拟机的同网段地址，例如虚拟机为
    192.168.25.128、网关为 192.168.25.2 时，主机常见地址是 192.168.25.1。
    """

    candidates: list[str] = []
    for name in (
        "NEWS_PROXY",
        "HTTPS_PROXY",
        "https_proxy",
        "HTTP_PROXY",
        "http_proxy",
    ):
        value = os.getenv(name, "").strip()
        if value and not value.casefold().startswith("socks"):
            candidates.append(value)

    if PROXY_AUTO_DISCOVERY:
        hosts: list[str] = []
        gateway = _default_gateway()
        if gateway:
            try:
                network = ipaddress.ip_network(f"{gateway}/24", strict=False)
                # Windows 主机在 VMware 网段中经常使用 .1 地址。
                hosts.append(str(network.network_address + 1))
            except ValueError:
                pass
            hosts.append(gateway)
        hosts.extend(_arp_hosts())

        unique_hosts = list(dict.fromkeys(hosts))
        for host in unique_hosts:
            for port in PROXY_DISCOVERY_PORTS:
                candidates.append(f"http://{host}:{port}")

    # 去重但保留顺序：显式环境代理优先，自动发现其次。
    return list(dict.fromkeys(candidates))


def _discover_fetch_routes() -> list[FetchRoute]:
    """
    选择当前真实可连接的代理或直连通道。

    仅通过已打开的 TCP 端口进入候选列表，避免不断请求一个没有启动的代理。
    如果所有探测都失败，保留环境代理和直连两条诊断通道，让错误日志能够说明
    究竟是代理未启动还是外网根本不可达。
    """

    routes: list[FetchRoute] = []
    for proxy_url in _proxy_candidates():
        endpoint = _proxy_endpoint(proxy_url)
        if endpoint is None or not _tcp_reachable(*endpoint):
            continue

        # “端口开放”不代表它是 HTTP 代理。先用一个很小的公开页面验证协议，
        # 避免把 Windows 上无关的 8080 Web 服务误当成抓取代理。
        probe_session = _build_http_session(
            use_environment_proxy=False,
            proxy_url=proxy_url,
            retry_count=0,
        )
        try:
            probe_response = probe_session.get(
                "https://www.baidu.com",
                timeout=(2.0, 4.0),
            )
            proxy_is_valid = probe_response.status_code < 500
        except requests.RequestException:
            proxy_is_valid = False
        finally:
            probe_session.close()
        if not proxy_is_valid:
            continue

        routes.append(
            FetchRoute(
                label=f"代理 {endpoint[0]}:{endpoint[1]}",
                session=_build_http_session(
                    use_environment_proxy=False,
                    proxy_url=proxy_url,
                    retry_count=0,
                ),
            )
        )

    # 223.5.5.5 避免 DNS 故障干扰，只检查公网 TCP 出口是否可用。
    if NEWS_DIRECT_FALLBACK and _tcp_reachable(
        "223.5.5.5",
        443,
        timeout=1.0,
    ):
        routes.append(
            FetchRoute(
                label="直接连接",
                session=_build_http_session(use_environment_proxy=False),
            )
        )

    if not routes:
        routes.append(
            FetchRoute(
                label="环境代理（诊断）",
                session=_build_http_session(use_environment_proxy=True),
            )
        )
        if NEWS_DIRECT_FALLBACK:
            routes.append(
                FetchRoute(
                    label="直接连接（诊断）",
                    session=_build_http_session(use_environment_proxy=False),
                )
            )
    return routes


def _sogou_queries_due(now: datetime) -> bool:
    """根据上次尝试时间判断搜狗微信来源是否到达刷新时间。"""

    current_signature = "|".join(SOGOU_WECHAT_QUERIES)
    stored_filter_version = get_meta_value("sogou_filter_version")
    if stored_filter_version != SOGOU_FILTER_VERSION:
        set_meta_value("sogou_batch_cursor", "0")
        set_meta_value("sogou_filter_version", SOGOU_FILTER_VERSION)
        return True
    if get_meta_value("sogou_query_signature") != current_signature:
        # 关键词列表发生变化时立即执行，并从第一批重新开始，确保新增的
        # 国内来源不会因为旧游标而排到后续批次。
        set_meta_value("sogou_batch_cursor", "0")
        return True

    last_attempt = get_meta_value("sogou_last_attempt_at")
    if not last_attempt:
        return True
    try:
        last_time = datetime.fromisoformat(last_attempt)
        if last_time.tzinfo is None:
            last_time = last_time.replace(tzinfo=timezone.utc)
        elapsed = (now - last_time.astimezone(timezone.utc)).total_seconds()
        return elapsed >= SOGOU_MIN_INTERVAL_SECONDS
    except (TypeError, ValueError):
        return True


def _next_sogou_query_batch() -> tuple[str, ...]:
    """
    分轮次执行搜狗关键词，避免一次请求过多触发验证。

    查询列表按顺序循环切片，12 小时后的下一轮会自动从上次结束处继续。
    两到三轮即可覆盖全部关键词，同时每轮请求量保持可控。
    """

    queries = SOGOU_WECHAT_QUERIES
    if len(queries) <= SOGOU_MAX_QUERIES_PER_RUN:
        return queries
    try:
        cursor = int(get_meta_value("sogou_batch_cursor") or "0")
    except ValueError:
        cursor = 0
    cursor %= len(queries)
    selected = tuple(
        queries[(cursor + offset) % len(queries)]
        for offset in range(SOGOU_MAX_QUERIES_PER_RUN)
    )
    return selected


def _advance_sogou_batch_cursor(
    batch_start: int,
    processed_queries: int,
) -> None:
    """
    只推进实际处理过的搜索词。

    以前批次开始前就一次前进 32 个位置；如果第 7 个关键词触发验证码，
    后面 25 个关键词会被直接跳过。现在只在请求结束后按实际尝试数推进，
    下一次从触发限制的位置继续。
    """

    if not SOGOU_WECHAT_QUERIES or processed_queries <= 0:
        return
    next_cursor = (
        max(0, batch_start) + processed_queries
    ) % len(SOGOU_WECHAT_QUERIES)
    set_meta_value("sogou_batch_cursor", str(next_cursor))


def _sogou_query_date_bounds(
    query: str,
    now: datetime,
) -> tuple[str, str]:
    """
    明确站点查询只看保留期内的文章。

    搜狗按站点名搜索时默认按相关度排序，容易优先返回多年前的经典文章。
    如果不加时间窗，即使解析成功，文章也会在入库后立即被保留期清理。
    """

    try:
        display_zone = ZoneInfo(DISPLAY_TIME_ZONE)
    except ZoneInfoNotFoundError:
        display_zone = ZoneInfo("Asia/Shanghai")
    today = now.astimezone(display_zone).date()
    start_date = today - timedelta(days=max(1, NEWS_RETENTION_DAYS) - 1)
    return start_date.isoformat(), today.isoformat()


def _incremental_source_since(
    source_name: str,
    fetched_at: datetime,
) -> str:
    """
    计算一个直接站点的增量抓取起点。

    优先使用该来源上次成功抓取时间；来源从未成功时使用最近一次全局
    成功时间；再没有记录时回退到数据库保留期。向前多留一天用于处理
    重复和延迟索引，重复文章会在数据库去重。
    """

    source_meta_key = f"source_last_success::{source_name}"
    raw_since = (
        get_meta_value(source_meta_key)
        or get_meta_value("last_fetch_at")
    )
    if raw_since:
        try:
            since = datetime.fromisoformat(raw_since.replace("Z", "+00:00"))
            if since.tzinfo is None:
                since = since.replace(tzinfo=timezone.utc)
            since = since.astimezone(timezone.utc) - timedelta(days=1)
            return since.isoformat(timespec="seconds")
        except ValueError:
            pass
    return (
        fetched_at - timedelta(days=NEWS_RETENTION_DAYS)
    ).isoformat(timespec="seconds")


def _direct_source_urls(source_config: dict[str, str]) -> tuple[str, ...]:
    """返回直接站点的主入口和备用入口。"""

    urls = [str(source_config.get("url", "")).strip()]
    urls.extend(
        item.strip()
        for item in str(
            source_config.get("fallback_urls", "")
        ).split(",")
        if item.strip()
    )
    return tuple(dict.fromkeys(url for url in urls if url))


def _clean_html(raw_html: str) -> str:
    """
    去掉 RSS 简介中的 HTML 标签，并还原转义字符，生成适合展示的纯文本。
    """

    if not raw_html:
        return ""

    soup = BeautifulSoup(raw_html, "html.parser")
    text = soup.get_text(separator=" ")
    # 将换行、制表符和连续空格压缩为一个空格。
    text = re.sub(r"\s+", " ", text).strip()
    if len(text) > MAX_SUMMARY_LENGTH:
        text = text[:MAX_SUMMARY_LENGTH].rstrip() + "…"
    return text


def _parse_publish_time(entry: Any) -> str | None:
    """
    从 RSS 条目提取发布时间并统一保存成 UTC ISO 格式。

    不同 RSS 源使用 published_parsed、updated_parsed 等不同字段，
    因此按常见优先级逐个尝试。没有可用时间时返回 None。
    """

    for field_name in ("published_parsed", "updated_parsed", "created_parsed"):
        parsed_time = getattr(entry, field_name, None)
        if not parsed_time:
            continue

        try:
            timestamp = calendar.timegm(parsed_time)
            publish_time = datetime.fromtimestamp(timestamp, tz=timezone.utc)
            return publish_time.isoformat(timespec="seconds")
        except (OverflowError, TypeError, ValueError):
            continue
    for field_name in ("published", "updated", "created", "pubDate"):
        raw_value = str(getattr(entry, field_name, "") or "").strip()
        if raw_value:
            parsed_text = _parse_date_text(raw_value)
            if parsed_text:
                return parsed_text
    return None


def _extract_summary(entry: Any) -> str:
    """依次从 summary、description、content 中提取简介。"""

    summary = getattr(entry, "summary", "")
    if not summary:
        summary = getattr(entry, "description", "")
    if not summary:
        contents = getattr(entry, "content", None) or []
        if contents and isinstance(contents, list):
            summary = contents[0].get("value", "")
    return _clean_html(str(summary))


def _parse_date_text(value: str) -> str | None:
    """解析 RSS 常见日期文本，并统一转换为 UTC ISO 时间。"""

    text = html.unescape(str(value or "")).strip()
    if not text:
        return None
    try:
        parsed = parsedate_to_datetime(text)
    except (TypeError, ValueError, OverflowError):
        try:
            parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc).isoformat(timespec="seconds")


def _feedparser_entries(parsed_feed: Any) -> list[ParsedFeedEntry]:
    """把 feedparser 条目转换成统一结构，方便容错解析共用后续逻辑。"""

    return [
        ParsedFeedEntry(
            title=str(getattr(entry, "title", "")),
            link=str(getattr(entry, "link", "")).strip(),
            summary=_extract_summary(entry),
            publish_time=_parse_publish_time(entry),
        )
        for entry in parsed_feed.entries
    ]


def _repair_xml_text(raw_content: bytes) -> str:
    """
    修复新闻 RSS 中常见的 XML 小错误。

    百度等搜索 RSS 会把 URL 中未转义的 &、HTML 命名实体或控制字符直接
    写进 XML。标准解析器遇到这些内容会放弃整份文档；先做保守修复，
    通常就能恢复绝大多数条目。
    """

    text = raw_content.decode("utf-8", errors="replace").lstrip("\ufeff")
    text = "".join(
        char
        for char in text
        if char in "\t\r\n" or ord(char) >= 32
    )

    predefined = {"amp", "lt", "gt", "quot", "apos"}

    def replace_named_entity(match: re.Match[str]) -> str:
        entity = match.group(1)
        if entity.casefold() in predefined:
            return match.group(0)
        return html.unescape(match.group(0))

    text = re.sub(
        r"&([A-Za-z][A-Za-z0-9]+);",
        replace_named_entity,
        text,
    )
    return re.sub(
        r"&(?!#\d+;|#x[0-9A-Fa-f]+;|amp;|lt;|gt;|quot;|apos;)",
        "&amp;",
        text,
    )


def _extract_xml_tag(block: str, *tag_names: str) -> str:
    """从不严格 XML 的 item/entry 文本中读取第一个可用标签内容。"""

    for tag_name in tag_names:
        match = re.search(
            rf"<{re.escape(tag_name)}\b[^>]*>(.*?)"
            rf"</{re.escape(tag_name)}\s*>",
            block,
            re.IGNORECASE | re.DOTALL,
        )
        if not match:
            continue
        value = match.group(1).strip()
        cdata_match = re.fullmatch(
            r"<!\[CDATA\[(.*?)\]\]>",
            value,
            re.DOTALL,
        )
        if cdata_match:
            value = cdata_match.group(1)
        return html.unescape(value).strip()
    return ""


def _fallback_xml_entries(raw_content: bytes) -> list[ParsedFeedEntry]:
    """
    在不严格 XML 解析器也无法读取时，用正则提取 RSS/Atom 条目。

    这里只处理普通新闻 Feed，不执行脚本，也不绕过验证码；当接口确实
    返回 HTML 登录页时仍会返回空列表并正常记录失败。
    """

    text = _repair_xml_text(raw_content)
    entry_blocks = re.findall(
        r"<(item|entry)\b[^>]*>(.*?)</\1\s*>",
        text,
        re.IGNORECASE | re.DOTALL,
    )
    entries: list[ParsedFeedEntry] = []
    for _tag_name, block in entry_blocks:
        title = _extract_xml_tag(block, "title")
        summary_html = _extract_xml_tag(
            block,
            "description",
            "summary",
            "content:encoded",
            "content",
        )
        link = _extract_xml_tag(block, "link", "guid")
        if not link:
            atom_link = re.search(
                r"<link\b[^>]*\bhref=[\"']([^\"']+)[\"']",
                block,
                re.IGNORECASE,
            )
            link = html.unescape(atom_link.group(1)) if atom_link else ""
        date_text = _extract_xml_tag(
            block,
            "pubDate",
            "published",
            "updated",
            "dc:date",
        )
        entries.append(
            ParsedFeedEntry(
                title=_clean_html(title),
                link=link.strip(),
                summary=_clean_html(summary_html),
                publish_time=_parse_date_text(date_text),
            )
        )
    return entries


def _parse_search_page_time(text: str) -> str | None:
    """从中文新闻搜索页文字中提取绝对或相对发布时间。"""

    now = datetime.now(ZoneInfo("Asia/Shanghai"))
    absolute_patterns = (
        re.compile(
            r"(20\d{2})[-年/](\d{1,2})[-月/](\d{1,2})日?"
            r"(?:\s*(\d{1,2}):(\d{2}))?"
        ),
        re.compile(
            r"(\d{1,2})月(\d{1,2})日"
            r"(?:\s*(\d{1,2}):(\d{2}))?"
        ),
    )
    for index, pattern in enumerate(absolute_patterns):
        match = pattern.search(text)
        if not match:
            continue
        try:
            if index == 0:
                year = int(match.group(1))
                month = int(match.group(2))
                day = int(match.group(3))
                hour = int(match.group(4) or 0)
                minute = int(match.group(5) or 0)
            else:
                year = now.year
                month = int(match.group(1))
                day = int(match.group(2))
                hour = int(match.group(3) or 0)
                minute = int(match.group(4) or 0)
            parsed = datetime(
                year,
                month,
                day,
                hour,
                minute,
                tzinfo=now.tzinfo,
            )
            if parsed > now + timedelta(hours=1):
                parsed = parsed.replace(year=year - 1)
            return parsed.astimezone(timezone.utc).isoformat(
                timespec="seconds"
            )
        except ValueError:
            continue

    relative_match = re.search(
        r"(\d+)\s*(分钟|小时|天)前",
        text,
    )
    if relative_match:
        amount = int(relative_match.group(1))
        unit = relative_match.group(2)
        seconds = amount * {
            "分钟": 60,
            "小时": 3600,
            "天": 86400,
        }[unit]
        return datetime.fromtimestamp(
            now.timestamp() - seconds,
            tz=timezone.utc,
        ).isoformat(timespec="seconds")
    if "昨天" in text:
        return datetime.fromtimestamp(
            now.timestamp() - 86400,
            tz=timezone.utc,
        ).isoformat(timespec="seconds")
    return None


def _fallback_baidu_search_entries(
    raw_content: bytes,
) -> list[ParsedFeedEntry]:
    """
    从百度新闻搜索 HTML 中提取结果。

    百度旧 RSS 入口目前经常返回损坏的 XML 或 HTML。这里只读取搜索结果
    中的普通标题链接和页面显示时间，不绕过验证码、登录或访问限制。
    """

    text = raw_content.decode("utf-8", errors="replace")
    soup = BeautifulSoup(text, "html.parser")
    entries: list[ParsedFeedEntry] = []
    seen_links: set[str] = set()
    navigation_titles = {
        "首页",
        "新闻",
        "网页",
        "贴吧",
        "知道",
        "图片",
        "视频",
        "地图",
        "更多",
    }
    for anchor in soup.find_all("a", href=True):
        title = " ".join(anchor.get_text(" ", strip=True).split())
        if (
            len(title) < 8
            or title in navigation_titles
            or title.startswith(("登录", "注册", "帮助", "意见反馈"))
        ):
            continue
        href = str(anchor.get("href") or "").strip()
        if not href or href.startswith(("#", "javascript:")):
            continue
        link = urljoin("https://news.baidu.com", href)
        parsed_link = urlparse(link)
        if parsed_link.scheme not in {"http", "https"}:
            continue
        if (
            parsed_link.netloc.endswith("baidu.com")
            and parsed_link.path in {"", "/", "/ns"}
        ):
            continue
        if link in seen_links:
            continue

        container = anchor
        context = title
        for _depth in range(4):
            parent = container.parent
            if parent is None:
                break
            container = parent
            candidate_text = " ".join(
                container.get_text(" ", strip=True).split()
            )
            if len(candidate_text) >= len(title) + 4:
                context = candidate_text
            if _parse_search_page_time(context):
                break
        publish_time = _parse_search_page_time(context)
        if not publish_time:
            continue

        summary = context.replace(title, "", 1).strip()
        seen_links.add(link)
        entries.append(
            ParsedFeedEntry(
                title=_clean_html(title),
                link=link,
                summary=_clean_html(summary),
                publish_time=publish_time,
            )
        )
    return entries


def _save_failed_feed_debug(
    source: str,
    raw_content: bytes,
) -> None:
    """保存无法解析的原始响应，便于以后针对真实格式增加适配器。"""

    try:
        debug_dir = DATA_DIR / "feed_debug"
        debug_dir.mkdir(parents=True, exist_ok=True)
        safe_name = re.sub(r"[^0-9A-Za-z\u3400-\u9fff_-]+", "_", source)
        Path(debug_dir / f"{safe_name}.txt").write_bytes(raw_content[:2_000_000])
    except OSError as exc:
        LOGGER.warning("保存失败 RSS 调试内容时出错：%s", exc)


def _parse_feed_content(
    raw_content: bytes,
    *,
    source: str = "",
) -> tuple[list[ParsedFeedEntry], str]:
    """依次用标准解析、修复后解析和容错提取读取 RSS。"""

    decoded_preview = raw_content[:20_000].decode("utf-8", errors="replace")
    if "百度安全验证" in decoded_preview:
        return [], "百度安全验证"

    parsed_feed = feedparser.parse(raw_content)
    entries = _feedparser_entries(parsed_feed)
    if entries:
        return entries, ""

    first_error = str(
        getattr(parsed_feed, "bozo_exception", "没有找到可解析的条目")
    )
    repaired_content = _repair_xml_text(raw_content).encode("utf-8")
    repaired_feed = feedparser.parse(repaired_content)
    entries = _feedparser_entries(repaired_feed)
    if entries:
        LOGGER.info("RSS 格式存在小错误，已自动修复后解析")
        return entries, ""

    fallback_entries = _fallback_xml_entries(raw_content)
    if fallback_entries:
        LOGGER.info("标准 RSS 解析失败，已使用容错提取恢复 %d 条", len(fallback_entries))
        return fallback_entries, ""
    if source.startswith("百度新闻："):
        search_entries = _fallback_baidu_search_entries(raw_content)
        if search_entries:
            LOGGER.info(
                "百度 RSS 已失效，已从搜索结果网页恢复 %d 条",
                len(search_entries),
            )
            return search_entries, ""
    return [], first_error


def fetch_one_source(
    session: requests.Session,
    source: str,
    url: str,
    category: str = "RSS",
    *,
    source_focus: str = "",
    private_source: bool = False,
) -> tuple[list[dict[str, str | None]], int, int]:
    """
    抓取并解析一个 RSS 源。

    返回值依次为：通过过滤的资讯列表、RSS 总条目数、通过过滤的条目数。
    网络或解析错误会抛出异常，由上层按数据源分别捕获，避免一个源失败
    导致其他源也不能抓取。
    """

    LOGGER.info(
        "开始抓取：%s (%s)",
        source,
        redact_url(url) if private_source else url,
    )
    response = session.get(url, timeout=REQUEST_TIMEOUT_SECONDS)
    response.raise_for_status()

    entries, parse_error = _parse_feed_content(
        response.content,
        source=source,
    )
    if not entries:
        _save_failed_feed_debug(source, response.content)
        raise ValueError(f"RSS 中没有可用条目：{parse_error}")

    matched_items: list[dict[str, str | None]] = []
    for entry in entries:
        title = _clean_html(entry.title)
        link = entry.link.strip()
        if link.startswith("//"):
            link = f"https:{link}"
        summary = entry.summary

        # 标题、简介中任一位置同时覆盖两类关键词即可保留。
        if (
            not title
            or not link
            or not _is_allowed_source_result(source, link)
            or not is_relevant_news(
                title,
                summary,
                category=category,
                source=source,
            )
        ):
            continue

        item: dict[str, str | None] = {
            "title": title,
            "link": link,
            "source": source,
            "publish_time": entry.publish_time,
            "summary": summary,
            "category": category,
            "source_focus": source_focus,
        }
        if source.startswith("百度新闻："):
            item["dedupe_key"] = _baidu_dedupe_key(title)
        matched_items.append(item)

    LOGGER.info(
        "抓取完成：%s，共 %d 条，命中 %d 条",
        source,
        len(entries),
        len(matched_items),
    )
    return matched_items, len(entries), len(matched_items)


@contextmanager
def _exclusive_fetch_lock() -> Iterator[None]:
    """
    使用 Linux 文件锁保证整个系统中同一时刻只有一个抓取任务。

    后台自动进程和 Flask 手动按钮运行在不同的 Python 进程中，
    普通线程锁无法跨进程生效，因此这里使用 fcntl.flock。
    LOCK_NB 表示不排队等待：发现已有任务时立即返回，网页可以提示稍后再试。
    """

    lock_path = get_fetch_lock_path()
    lock_path.parent.mkdir(parents=True, exist_ok=True)

    with lock_path.open("a+", encoding="utf-8") as lock_file:
        try:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise FetchAlreadyRunningError("已有抓取任务正在运行") from exc

        try:
            yield
        finally:
            # 无论抓取成功还是抛出异常，都要释放锁，避免后台永久卡死。
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)


def fetch_and_save_news() -> FetchResult:
    """
    获取跨进程锁后执行一次完整抓取。

    该函数是自动工作进程和网页手动同步共同调用的入口。
    """

    with _exclusive_fetch_lock():
        return _fetch_and_save_news_unlocked()


def _fetch_and_save_news_unlocked() -> FetchResult:
    """
    抓取全部 RSS 源、过滤并写入数据库。

    调用方已经持有抓取锁，因此内部函数不再处理并发。
    网页、自动工作进程和命令行使用完全相同的过滤与去重逻辑。
    """

    initialize_database()
    fetched_at = datetime.now(timezone.utc)
    all_matched_items: list[dict[str, str | None]] = []
    errors: list[str] = []
    successful_sources = 0
    total_entries = 0
    sogou_queries: tuple[str, ...] = ()
    sogou_attempted = 0
    sogou_batch_start = 0
    github_attempted = 0
    github_discovery_attempted = 0
    watched_attempted = 0
    rss_attempted = 0
    baidu_blocked_for_batch = False
    fetch_deadline = time.monotonic() + max(0.0, FETCH_TIME_BUDGET_SECONDS)
    fetch_budget_reported = False

    def fetch_budget_allows_work() -> bool:
        """达到总预算后停止启动新来源，但保留已经取得的数据。"""

        nonlocal fetch_budget_reported
        if time.monotonic() < fetch_deadline:
            return True
        if not fetch_budget_reported:
            message = (
                f"抓取总时间达到 {FETCH_TIME_BUDGET_SECONDS:.0f} 秒预算，"
                "未开始的来源本轮跳过"
            )
            LOGGER.warning(message)
            errors.append(message)
            fetch_budget_reported = True
        return False

    routes = _discover_fetch_routes()
    baidu_source_seen = False
    LOGGER.info(
        "可用网络通道：%s",
        "、".join(route.label for route in routes),
    )
    try:
        for source_config in RSS_SOURCES:
            if not fetch_budget_allows_work():
                break
            source_name = source_config["source"]
            source_url = source_config["url"]
            source_category = source_config.get("category", "RSS")
            source_provider = source_config.get("provider", "rss")
            if source_name.startswith("百度新闻："):
                blocked_until = get_meta_value("baidu_blocked_until")
                if blocked_until:
                    try:
                        blocked_time = datetime.fromisoformat(blocked_until)
                        if blocked_time.tzinfo is None:
                            blocked_time = blocked_time.replace(
                                tzinfo=timezone.utc
                            )
                        if blocked_time > fetched_at:
                            LOGGER.info(
                                "%s 处于百度安全验证冷却期，本轮跳过",
                                source_name,
                            )
                            continue
                    except ValueError:
                        pass
                if baidu_blocked_for_batch:
                    continue
                if baidu_source_seen:
                    time.sleep(BAIDU_QUERY_DELAY_SECONDS)
                baidu_source_seen = True
            rss_attempted += 1
            source_errors: list[str] = []
            source_loaded = False

            for route in routes:
                LOGGER.info("%s 尝试通过%s抓取", source_name, route.label)
                try:
                    if source_provider == "html":
                        try:
                            max_pages = max(
                                1,
                                int(source_config.get("max_pages", "1")),
                            )
                        except ValueError:
                            max_pages = 1
                        try:
                            max_articles = max(
                                1,
                                int(source_config.get("max_articles", "12")),
                            )
                        except ValueError:
                            max_articles = 12
                        last_direct_error: Exception | None = None
                        for direct_url in _direct_source_urls(source_config):
                            try:
                                (
                                    items,
                                    source_total,
                                    source_matched,
                                ) = fetch_direct_site(
                                    route.session,
                                    source_name,
                                    direct_url,
                                    source_category,
                                    max_pages=max_pages,
                                    max_articles=max_articles,
                                    browser_fallback=source_config.get(
                                        "browser_fallback",
                                        "",
                                    )
                                    in {"1", "true", "yes", "on"},
                                    since=_incremental_source_since(
                                        source_name,
                                        fetched_at,
                                    ),
                                )
                                break
                            except (
                                requests.RequestException,
                                ValueError,
                                TypeError,
                                AttributeError,
                            ) as exc:
                                last_direct_error = exc
                                LOGGER.warning(
                                    "%s 入口 %s 失败：%s",
                                    source_name,
                                    direct_url,
                                    exc,
                                )
                        else:
                            if last_direct_error is not None:
                                raise last_direct_error
                            raise ValueError("没有可用的站点入口")
                    else:
                        items, source_total, _source_matched = fetch_one_source(
                            route.session,
                            source_name,
                            source_url,
                            source_category,
                            source_focus=source_config.get("focus", ""),
                            private_source=source_config.get("private") == "1",
                        )
                except requests.RequestException as exc:
                    error_text = str(exc)
                    if source_config.get("private") == "1":
                        error_text = error_text.replace(
                            source_url,
                            redact_url(source_url),
                        )
                    route_error = f"{route.label} 失败：{error_text}"
                    LOGGER.warning("%s：%s", source_name, route_error)
                    source_errors.append(route_error)
                    continue
                except (ValueError, TypeError, AttributeError) as exc:
                    message = f"{source_name} 解析失败：{exc}"
                    LOGGER.error(message)
                    errors.append(message)
                    if (
                        source_name.startswith("百度新闻：")
                        and "百度安全验证" in str(exc)
                    ):
                        blocked_until = fetched_at + timedelta(
                            seconds=BAIDU_BLOCK_COOLDOWN_SECONDS
                        )
                        set_meta_value(
                            "baidu_blocked_until",
                            blocked_until.isoformat(timespec="seconds"),
                        )
                        baidu_blocked_for_batch = True
                    break
                else:
                    source_loaded = True
                    if source_provider == "html":
                        LOGGER.info(
                            "%s 通过%s抓取成功，候选 %d 条，有效 %d 条",
                            source_name,
                            route.label,
                            source_total,
                            source_matched,
                        )
                    else:
                        LOGGER.info("%s 通过%s抓取成功", source_name, route.label)
                    break

            if not source_loaded:
                if source_errors:
                    message = (
                        f"{source_name} 所有网络通道均失败："
                        + "；".join(source_errors)
                    )
                    errors.append(message)
                continue

            successful_sources += 1
            if source_provider != "html" or source_total > 0:
                # 页面完全没有候选通常意味着站点结构变化、风控或渲染失败，
                # 此时不能推进增量时间，否则下一轮会跳过这段空档。
                set_meta_value(
                    f"source_last_success::{source_name}",
                    fetched_at.isoformat(timespec="seconds"),
                )
            total_entries += source_total
            all_matched_items.extend(items)

        # 已确认的重要微信公众号文章直接读取。微信公众号没有公开账号 Feed，
        # 此来源用于补足搜狗尚未索引的官方文章。
        for watched in WATCHED_ARTICLE_URLS:
            if not fetch_budget_allows_work():
                break
            watched_attempted += 1
            source_name = watched["source"]
            source_url = watched["url"]
            source_errors = []
            source_loaded = False
            for route in routes:
                LOGGER.info("%s 尝试通过%s抓取", source_name, route.label)
                try:
                    items, source_total, _source_matched = (
                        fetch_wechat_article(
                            route.session,
                            source_url,
                            source=source_name,
                        )
                    )
                except requests.RequestException as exc:
                    route_error = f"{route.label} 失败：{exc}"
                    LOGGER.warning("%s：%s", source_name, route_error)
                    source_errors.append(route_error)
                    continue
                except (ValueError, TypeError, AttributeError) as exc:
                    message = f"{source_name} 解析失败：{exc}"
                    LOGGER.error(message)
                    errors.append(message)
                    break
                else:
                    source_loaded = True
                    break
            if not source_loaded:
                if source_errors:
                    errors.append(
                        f"{source_name} 所有网络通道均失败："
                        + "；".join(source_errors)
                    )
                continue
            successful_sources += 1
            total_entries += source_total
            all_matched_items.extend(items)

        # GitHub Releases 反映开源 AI 音频项目的版本、功能和实现更新。
        for repository in GITHUB_RELEASE_REPOSITORIES:
            if not fetch_budget_allows_work():
                break
            github_attempted += 1
            source_name = f"GitHub · {repository}"
            source_errors = []
            source_loaded = False
            for route in routes:
                LOGGER.info("%s 尝试通过%s抓取", source_name, route.label)
                try:
                    items, source_total, _source_matched = fetch_github_releases(
                        route.session,
                        repository,
                    )
                except requests.RequestException as exc:
                    route_error = f"{route.label} 失败：{exc}"
                    LOGGER.warning("%s：%s", source_name, route_error)
                    source_errors.append(route_error)
                    continue
                except (ValueError, TypeError, AttributeError) as exc:
                    message = f"{source_name} 解析失败：{exc}"
                    LOGGER.error(message)
                    errors.append(message)
                    break
                else:
                    source_loaded = True
                    break
            if not source_loaded:
                if source_errors:
                    errors.append(
                        f"{source_name} 所有网络通道均失败："
                        + "；".join(source_errors)
                    )
                continue
            successful_sources += 1
            total_entries += source_total
            all_matched_items.extend(items)

        # 自动发现近期新建的 AI 音乐项目和相关 commit。固定项目 Releases
        # 只能看到“正式发版”，这一步补足尚未发版的新仓库和开发动态。
        if GITHUB_DISCOVERY_ENABLED and fetch_budget_allows_work():
            github_discovery_attempted = 1
            source_name = "GitHub 新项目与提交发现"
            source_errors = []
            source_loaded = False
            for route in routes:
                LOGGER.info("%s 尝试通过%s抓取", source_name, route.label)
                try:
                    items, source_total, _source_matched = (
                        fetch_github_discovery(
                            route.session,
                            now=fetched_at,
                        )
                    )
                except requests.RequestException as exc:
                    route_error = f"{route.label} 失败：{exc}"
                    LOGGER.warning("%s：%s", source_name, route_error)
                    source_errors.append(route_error)
                    continue
                except (ValueError, TypeError, AttributeError) as exc:
                    message = f"{source_name} 解析失败：{exc}"
                    LOGGER.error(message)
                    errors.append(message)
                    break
                else:
                    source_loaded = True
                    LOGGER.info(
                        "%s 通过%s抓取成功，命中 %d 条",
                        source_name,
                        route.label,
                        len(items),
                    )
                    break
            if not source_loaded:
                if source_errors:
                    errors.append(
                        f"{source_name} 所有网络通道均失败："
                        + "；".join(source_errors)
                    )
            else:
                successful_sources += 1
                total_entries += source_total
                all_matched_items.extend(items)

        # 搜狗微信单独限频：每 30 分钟最多刷新一次，查询之间等待 2 秒。
        if fetch_budget_allows_work() and _sogou_queries_due(fetched_at):
            try:
                sogou_batch_start = int(
                    get_meta_value("sogou_batch_cursor") or "0"
                )
            except ValueError:
                sogou_batch_start = 0
            sogou_queries = _next_sogou_query_batch()
            LOGGER.info(
                "本轮搜狗关键词批次：%d/%d",
                len(sogou_queries),
                len(SOGOU_WECHAT_QUERIES),
            )
            set_meta_value(
                "sogou_last_attempt_at",
                fetched_at.isoformat(timespec="seconds"),
            )
            set_meta_value(
                "sogou_query_signature",
                "|".join(SOGOU_WECHAT_QUERIES),
            )
        else:
            LOGGER.info("搜狗微信尚未到达刷新时间，本轮跳过")

        for query_index, query in enumerate(sogou_queries):
            if not fetch_budget_allows_work():
                break
            sogou_attempted += 1
            source_name = f"搜狗搜索 · {query}"
            source_errors = []
            source_loaded = False
            stop_sogou_batch = False

            for route in routes:
                LOGGER.info("%s 尝试通过%s抓取", source_name, route.label)
                try:
                    start_date, _end_date = _sogou_query_date_bounds(
                        query,
                        fetched_at,
                    )
                    search_query = query
                    if query in SOGOU_EXPLICIT_SITES:
                        try:
                            display_zone = ZoneInfo(DISPLAY_TIME_ZONE)
                        except ZoneInfoNotFoundError:
                            display_zone = ZoneInfo("Asia/Shanghai")
                        search_query = (
                            f"{query} "
                            f"{fetched_at.astimezone(display_zone).year}"
                        )
                    items, source_total, source_matched = fetch_sogou_query(
                        route.session,
                        search_query,
                        source_query=query,
                        time_range=SOGOU_RECENT_TIME_RANGE,
                        minimum_publish_date=start_date,
                    )
                except requests.RequestException as exc:
                    route_error = f"{route.label} 失败：{exc}"
                    LOGGER.warning("%s：%s", source_name, route_error)
                    source_errors.append(route_error)
                    continue
                except (ValueError, TypeError, AttributeError) as exc:
                    message = f"{source_name} 解析失败：{exc}"
                    LOGGER.error(message)
                    errors.append(message)
                    # 单个关键词没有结果很常见，应继续搜索后续关键词；
                    # 只有验证码或频率限制才值得停止整批请求。
                    stop_sogou_batch = any(
                        marker in str(exc)
                        for marker in (
                            "验证码",
                            "访问过于频繁",
                            "反爬",
                            "antispider",
                        )
                    )
                    break
                else:
                    source_loaded = True
                    LOGGER.info(
                        "%s 通过%s抓取成功，页面候选 %d 条，方向相关 %d 条",
                        source_name,
                        route.label,
                        source_total,
                        source_matched,
                    )
                    if source_total and not source_matched:
                        LOGGER.warning(
                            "%s 页面有候选，但没有条目通过当前方向过滤",
                            source_name,
                        )
                    if source_matched:
                        item_dates = sorted(
                            str(item.get("publish_time") or "")[:10]
                            for item in items
                            if item.get("publish_time")
                        )
                        if item_dates:
                            LOGGER.info(
                                "%s 相关资讯时间范围：%s 至 %s",
                                source_name,
                                item_dates[0],
                                item_dates[-1],
                            )
                    break

            if not source_loaded:
                if source_errors:
                    errors.append(
                        f"{source_name} 所有网络通道均失败："
                        + "；".join(source_errors)
                    )
                    # 网络通道全部失败时停止本批，避免持续无效请求。
                    stop_sogou_batch = True
                if stop_sogou_batch:
                    break
                # 该关键词只是没有结果，继续搜索后续关键词。
                continue

            successful_sources += 1
            total_entries += source_total
            all_matched_items.extend(items)
            if query_index < len(sogou_queries) - 1:
                time.sleep(SOGOU_QUERY_DELAY_SECONDS)
        if sogou_queries:
            _advance_sogou_batch_cursor(
                sogou_batch_start,
                sogou_attempted,
            )
    finally:
        for route in routes:
            route.session.close()

    # 所有命中条目最后一次性入库。即使多个源含有相同链接，
    # 数据库的 UNIQUE 索引也会自动完成第二轮去重。
    new_count = save_news_items(all_matched_items, fetched_at)

    # 翻译接口限速时会逐条等待，不能放在抓取主流程中，否则抓取已经成功
    # 却迟迟无法记录完成状态。常驻工作进程会在抓取结束后启动独立翻译任务。
    LOGGER.info("本轮抓取已入库；英文标题将由独立翻译任务后台处理")

    purged_count = purge_news_outside_retention()
    if purged_count:
        LOGGER.info("已清理超出保留期的资讯：%d 条", purged_count)

    result = FetchResult(
        fetched_at=fetched_at,
        source_count=(
            rss_attempted
            + github_attempted
            + github_discovery_attempted
            + watched_attempted
            + sogou_attempted
        ),
        successful_sources=successful_sources,
        total_entries=total_entries,
        matched_entries=len(all_matched_items),
        new_count=new_count,
        errors=errors,
    )

    # 运行统计与新闻分开保存，网页据此提示最近一次任务是否有数据源失败。
    record_fetch_run(
        fetched_at=result.fetched_at,
        source_count=result.source_count,
        successful_sources=result.successful_sources,
        total_entries=result.total_entries,
        matched_entries=result.matched_entries,
        new_count=result.new_count,
        errors=result.errors,
    )

    LOGGER.info(
        "抓取任务结束：成功源 %d/%d，命中 %d 条，新增 %d 条",
        result.successful_sources,
        result.source_count,
        result.matched_entries,
        result.new_count,
    )
    return result

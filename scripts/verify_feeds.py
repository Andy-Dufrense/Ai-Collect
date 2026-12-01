#!/usr/bin/env python3
"""验证 RSS/Atom 源可用性：HTTP 状态、条目数、最新文章时间、是否停更。

用法（在交付包根目录执行）:
    python3 scripts/verify_feeds.py data/custom_sources_merged.json
    python3 scripts/verify_feeds.py data/wechat_feeds.json --stale-days 30 --json data/verify_result.json

说明:
    * 只做 HTTP 抓取与解析，不登录、不绕过验证码。
    * 兼容 GBK/GB18030 声明、RFC822 与 `YYYY-MM-DD` 两种日期格式。
    * 域名无法解析、超时、非 XML 响应都会记录在该源的结果里，不中断其他源。
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path

USER_AGENT = "Mozilla/5.0 (compatible; feed-verifier/1.0)"
ATOM = "{http://www.w3.org/2005/Atom}"
XML_ENC_RE = re.compile(rb'<\?xml[^>]*encoding=["\']([A-Za-z0-9._-]+)["\']')


def fetch(url: str, timeout: float) -> tuple[int, bytes]:
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return response.status, response.read()


def parse_date(text: str | None) -> datetime | None:
    """依次尝试 RFC822、ISO 8601、YYYY-MM-DD。"""
    if not text:
        return None
    text = text.strip()
    if not text:
        return None
    try:
        parsed = parsedate_to_datetime(text)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed
    except (TypeError, ValueError):
        pass
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed
    except ValueError:
        pass
    try:
        return datetime.strptime(text[:10], "%Y-%m-%d").replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def _decode_xml_bytes(data: bytes) -> str:
    match = XML_ENC_RE.match(data[:200])
    encoding = match.group(1).decode("ascii") if match else "utf-8"
    try:
        return data.decode(encoding, "replace")
    except LookupError:
        return data.decode("utf-8", "replace")


def analyze_feed(data: bytes) -> tuple[int, datetime | None]:
    """返回 (条目数, 最新发布时间)。XML 解析失败时回退为正则解析。"""
    text = _decode_xml_bytes(data)
    try:
        root = ET.fromstring(text)
        items = root.findall(".//item") or root.findall(f".//{ATOM}entry")
        dates: list[datetime] = []
        for item in items:
            raw = (
                item.findtext("pubDate")
                or item.findtext(f"{ATOM}updated")
                or item.findtext(f"{ATOM}published")
            )
            parsed = parse_date(raw)
            if parsed:
                dates.append(parsed)
        return len(items), (max(dates) if dates else None)
    except ET.ParseError:
        items = re.findall(r"<item>(.*?)</item>", text, re.S)
        dates = []
        for item in items:
            match = re.search(r"<pubDate>(.*?)</pubDate>", item, re.S)
            parsed = parse_date(match.group(1) if match else None)
            if parsed:
                dates.append(parsed)
        return len(items), (max(dates) if dates else None)


def check_source(url: str, timeout: float, now: datetime) -> dict[str, object]:
    result: dict[str, object] = {
        "url": url,
        "status": None,
        "items": 0,
        "latest": None,
        "age_days": None,
        "ok": False,
        "error": None,
    }
    try:
        status, data = fetch(url, timeout)
        result["status"] = status
        count, latest = analyze_feed(data)
        result["items"] = count
        if latest:
            result["latest"] = latest.isoformat()
            result["age_days"] = (now - latest).days
        result["ok"] = count > 0
    except urllib.error.HTTPError as exc:
        result["status"] = exc.code
        result["error"] = f"HTTPError {exc.code}"
    except Exception as exc:  # noqa: BLE001 - 逐源容错，单源失败不影响整体
        result["error"] = f"{type(exc).__name__}: {exc}"
    return result


def load_sources(path: Path) -> list[dict[str, str]]:
    payload = json.loads(path.read_text(encoding="utf-8"))
    entries = payload.get("sources", []) if isinstance(payload, dict) else payload
    return [entry for entry in entries if isinstance(entry, dict) and entry.get("url")]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="验证 RSS/Atom 源可用性")
    parser.add_argument("sources_file", type=Path, help="包含 sources 数组的 JSON 文件")
    parser.add_argument("--timeout", type=float, default=25.0, help="单源超时秒数")
    parser.add_argument("--stale-days", type=int, default=30, help="超过该天数视为停更")
    parser.add_argument("--json", type=Path, help="把逐源结果写入 JSON")
    args = parser.parse_args(argv)

    sources = load_sources(args.sources_file)
    now = datetime.now(timezone.utc)
    results: list[dict[str, object]] = []

    for entry in sources:
        name = str(entry.get("source", entry.get("url", ""))).strip()
        result = check_source(str(entry["url"]), args.timeout, now)
        result["source"] = name
        results.append(result)

        age = result["age_days"]
        stale = isinstance(age, int) and age > args.stale_days
        flag = "OK " if result["ok"] and not stale else ("OLD" if result["ok"] else "BAD")
        latest = str(result["latest"] or "?")[:10]
        age_text = "-" if age is None else str(age)
        status_text = "-" if result["status"] is None else str(result["status"])
        extra = result["error"] or ""
        print(
            f"{flag} {name:<30} items={result['items']:<3} latest={latest} "
            f"age={age_text}d status={status_text} {extra}"
        )

    ok_count = sum(1 for item in results if item["ok"])
    fresh_count = sum(
        1
        for item in results
        if item["ok"]
        and isinstance(item["age_days"], int)
        and item["age_days"] <= args.stale_days
    )
    print(f"\n合计: {len(results)} 源，可用 {ok_count}，其中近 {args.stale_days} 天有更新 {fresh_count}")

    if args.json:
        args.json.parent.mkdir(parents=True, exist_ok=True)
        args.json.write_text(
            json.dumps(results, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        print(f"结果已写入: {args.json}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

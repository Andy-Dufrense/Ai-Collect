#!/usr/bin/env python3
"""Wechat2RSS 公开账号目录自动发现。

一次性拉取 wechat2rss.xlab.app 的「完整公众号列表」，按目标名单做规范化匹配，
输出可写入 CUSTOM_SOURCES_JSON 的配置和未收录名单。

用法（在交付包根目录执行）:
    python3 scripts/discover_wechat2rss.py --dry-run
    python3 scripts/discover_wechat2rss.py
    python3 scripts/discover_wechat2rss.py --fixture tests/fixtures/list_all_chunk.lean.js --dry-run

安全约束:
    * 只读取公开页面，不登录、不绕过验证码、不提交任何微信凭据。
    * 公共实例的 Feed 地址不含 Token，可以安全地打印和写入文件。
"""
from __future__ import annotations

import argparse
import html
import json
import re
import sys
import unicodedata
import urllib.request
from pathlib import Path

DEFAULT_INSTANCE = "https://wechat2rss.xlab.app"
DEFAULT_TARGETS = Path("scripts/wechat_targets.txt")
DEFAULT_OUT_DIR = Path("data")
DEFAULT_CATEGORY = "国内科技"
USER_AGENT = "Mozilla/5.0 (compatible; wechat2rss-discovery/1.0)"

# VitePress 首页内联脚本里的资源哈希表，用来定位「完整列表」页面的数据文件。
HASH_MAP_RE = re.compile(r'__VP_HASH_MAP__=JSON\.parse\("((?:[^"\\]|\\.)*)"\)')


def _http_get(url: str, timeout: float = 30) -> bytes:
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return response.read()


def fetch_directory_text(instance: str, fixture: Path | None = None) -> str:
    """返回包含账号目录链接的页面文本；fixture 存在时完全离线。"""
    if fixture is not None:
        return fixture.read_text(encoding="utf-8")

    base = instance.rstrip("/")
    home = _http_get(base + "/").decode("utf-8", "replace")
    match = HASH_MAP_RE.search(home)
    if not match:
        raise RuntimeError("首页未找到 __VP_HASH_MAP__，站点结构可能已改版")
    # 先还原外层 JS 字符串，再解析内部 JSON。
    chunk_hashes = json.loads(json.loads('"' + match.group(1) + '"'))
    chunk_name = chunk_hashes.get("list_all.md")
    if not chunk_name:
        raise RuntimeError("资源哈希表里没有 list_all.md，站点结构可能已改版")
    chunk_url = f"{base}/assets/list_all.md.{chunk_name}.lean.js"
    return _http_get(chunk_url).decode("utf-8", "replace")


def parse_directory(text: str, instance: str = DEFAULT_INSTANCE) -> list[tuple[str, str]]:
    """从目录页面文本中提取 (公众号名称, feed 地址) 列表。"""
    base = re.escape(instance.rstrip("/"))
    pattern = re.compile(r'<a href="(' + base + r'/feed/[^"]+)"[^>]*>([^<]+)</a>')
    feeds: dict[str, str] = {}
    seen_urls: set[str] = set()
    for url, raw_name in pattern.findall(text):
        name = html.unescape(raw_name).strip()
        if name and url not in seen_urls:
            feeds.setdefault(name, url)
            seen_urls.add(url)
    return list(feeds.items())


def normalize_name(name: str) -> str:
    """全角/半角、空格、大小写、间隔点统一化，用于稳定匹配。"""
    text = unicodedata.normalize("NFKC", name).casefold()
    text = re.sub(r"\s+", "", text)
    for char in ("·", "・", "•", "‧"):
        text = text.replace(char, "")
    return text


def load_targets(path: Path) -> list[tuple[str, str]]:
    """读取目标名单。每行支持 `名称 | 分类`，也支持制表符或逗号分隔。"""
    targets: list[tuple[str, str]] = []
    seen: set[str] = set()
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        parts = re.split(r"\t|\||,", line, maxsplit=1)
        name = parts[0].strip()
        category = parts[1].strip() if len(parts) > 1 and parts[1].strip() else DEFAULT_CATEGORY
        key = normalize_name(name)
        if key and key not in seen:
            seen.add(key)
            targets.append((name, category))
    return targets


def match_targets(
    targets: list[tuple[str, str]],
    feeds: list[tuple[str, str]],
    fuzzy: bool = False,
) -> tuple[list[dict[str, str]], list[str]]:
    """精确规范化匹配；fuzzy=True 时允许名称包含关系（可能误配）。"""
    by_norm: dict[str, tuple[str, str]] = {}
    for display, url in feeds:
        by_norm.setdefault(normalize_name(display), (display, url))

    matched: list[dict[str, str]] = []
    missing: list[str] = []
    for name, category in targets:
        key = normalize_name(name)
        hit = by_norm.get(key)
        if hit is None and fuzzy:
            candidates = [
                (display, url)
                for display, url in feeds
                if key in normalize_name(display) or normalize_name(display) in key
            ]
            hit = candidates[0] if candidates else None
        if hit:
            matched.append(
                {
                    "target": name,
                    "directory_name": hit[0],
                    "url": hit[1],
                    "category": category,
                }
            )
        else:
            missing.append(name)
    return matched, missing


def build_sources_payload(matched: list[dict[str, str]]) -> dict[str, list[dict[str, str]]]:
    return {
        "sources": [
            {
                "source": "微信公众号 · " + item["directory_name"],
                "url": item["url"],
                "category": item["category"],
            }
            for item in matched
        ]
    }


def build_missing_text(missing: list[str]) -> str:
    header = [
        "# 未在 Wechat2RSS 公开目录中找到的公众号（自动生成）",
        "# 处理方式：私有 Wechat2RSS / WeWe RSS 部署，或按项目规则申请收录",
        "# 不要尝试绕过验证码、登录或平台访问限制",
        "",
    ]
    return "\n".join(header + missing) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Wechat2RSS 公开目录自动发现")
    parser.add_argument("--instance", default=DEFAULT_INSTANCE, help="公开实例地址")
    parser.add_argument("--targets", type=Path, default=DEFAULT_TARGETS, help="目标名单文件")
    parser.add_argument("--out-dir", type=Path, default=DEFAULT_OUT_DIR, help="输出目录")
    parser.add_argument("--fixture", type=Path, help="本地目录数据文件，跳过网络（离线测试用）")
    parser.add_argument("--fuzzy", action="store_true", help="启用包含式模糊匹配（默认关闭）")
    parser.add_argument("--dry-run", action="store_true", help="只打印结果，不写文件")
    args = parser.parse_args(argv)

    text = fetch_directory_text(args.instance, args.fixture)
    feeds = parse_directory(text, args.instance)
    targets = load_targets(args.targets)
    matched, missing = match_targets(targets, feeds, fuzzy=args.fuzzy)

    print(f"目录公众号: {len(feeds)}  目标: {len(targets)}  命中: {len(matched)}  缺失: {len(missing)}")
    for item in matched:
        print(f"  OK  {item['target']} -> {item['directory_name']}  {item['url']}")
    for name in missing:
        print(f"  --  {name}")

    if args.dry_run:
        print("dry-run: 未写入任何文件")
        return 0

    args.out_dir.mkdir(parents=True, exist_ok=True)
    feeds_path = args.out_dir / "wechat_feeds.json"
    missing_path = args.out_dir / "wechat_missing.txt"
    feeds_path.write_text(
        json.dumps(build_sources_payload(matched), ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    missing_path.write_text(build_missing_text(missing), encoding="utf-8")
    print(f"已写入: {feeds_path}")
    print(f"已写入: {missing_path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

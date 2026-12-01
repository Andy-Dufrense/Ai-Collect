# 交付包：微信公众号 / 音乐站点 RSS 拉取结果

- 生成时间：2026-12-01
- 生成主机：Windows 10（`C:\Users\Administrator`）
- 目标使用者：运行在 Linux 虚拟机上的 Codex（`/home/andy/Desktop/Ai-Collect-Push`）
- 数据来源：`https://wechat2rss.xlab.app` 公开实例 + 各音乐站点官网，全部经实时 HTTP 请求验证
- 合规前提：只访问公开页面与公开 Feed，不登录、不绕过验证码、未使用任何微信凭据

> 本包与桌面上的《AI + 音乐情报系统：主机操作与需求交接.md》配套使用，该文档已随包放入 `docs/handoff-context.md`。

---

## 一、执行摘要（Claude 在本机做了什么）

1. **摸清 Wechat2RSS 目录结构**：公开实例为 `https://wechat2rss.xlab.app`（经查证，这是唯一的官方公共实例，没有其它镜像）。其「完整公众号列表」是 VitePress 打包页面，通过首页内联的 `__VP_HASH_MAP__` 定位数据 chunk `list_all.md.<hash>.lean.js`，解析出 **395 个公众号**。
2. **按目标名单匹配**（交接文档第 7 节的 39 个目标）：做全角/半角、空格、大小写、间隔点的规范化后，**33 个精确命中**。
3. **逐条实测 33 个 Feed**：全部 HTTP 200、可解析、每源 20 条文章。其中 **28 个近 30 天内有更新**，5 个长期停更，6 个音乐类账号未被收录。
4. **排查 6 个未收录音乐账号的官网**：
   - Midifan：官方 RSS 三路（新闻/硬件/软件）可用，100 条/路，当天仍在更新；
   - 中国电子琴信息网：Discuz 论坛 RSS 可用（GBK 编码），当天仍在更新；
   - 键盘中国：Discuz 已关闭 RSS（`RSS Disabled`），无公开 Feed；
   - 我爱音频网：`/feed`、`/sitemap.xml` 均 404，非 WordPress 类站点，无 Feed；
   - 叉烧网：整站 SPA 前端渲染，无 Feed；
   - 小旭音乐：无任何 Feed，且 HTTPS 不通。
5. **把发现 + 验证逻辑固化为 Python 脚本**（`scripts/`），附带离线 fixture 测试（`tests/`），供 Codex 在虚拟机里复跑与扩展。

---

## 二、数据文件（`data/`）

| 文件 | 内容 | 推荐用法 |
|---|---|---|
| `custom_sources_merged.json` | **32 个源**（28 个微信 + 4 个音乐站点） | **首选**：整份写入 `CUSTOM_SOURCES_JSON` Secret |
| `wechat_feeds.json` | 28 个近 30 天有更新的微信源 | 只要微信源时的精简版 |
| `wechat_feeds_all.json` | 33 个（含 5 个停更源） | 存档 / 需要时挑选 |
| `music_site_feeds.json` | Midifan ×3 + 中国电子琴信息网论坛 ×1 | 合并进自定义源 |
| `wechat_feeds_verified.json` | 33 个源的逐条实测细节（条目数、最新时间、前两条标题） | 审计 / 排障对照 |
| `wechat_feeds_report.md` | 人类可读验证报告 | 直接阅读 |
| `wechat2rss_directory_full.json` | 公开目录全部 395 个公众号（名称 → Feed） | 后续自行扩展名单时查表 |
| `wechat_missing.txt` | 6 个未收录音乐账号 | 私有部署/申请收录的待办 |

JSON 统一结构（与项目 `custom_sources.json` 及 `CUSTOM_SOURCES_JSON` 兼容）：

```json
{
  "sources": [
    { "source": "微信公众号 · 机器之心", "url": "https://wechat2rss.xlab.app/feed/....xml", "category": "国内科技" }
  ]
}
```

> 所有 URL 均为公开实例地址，**不含 Token 或私密凭据**，可直接入库或写入 Secret。

---

## 三、代码（`scripts/` 与 `tests/`）

### 3.1 `scripts/discover_wechat2rss.py`

一次性拉取公开目录 → 规范化匹配 → 输出 `wechat_feeds.json` / `wechat_missing.txt`。对应交接文档第 6.2 节对 `scripts/discover_wechat2rss.py` 的全部要求：

| 要求 | 实现 |
|---|---|
| 读取 `wechat_targets.txt` | `--targets scripts/wechat_targets.txt` |
| 目录只拉一次 | 首页取哈希 → 只请求 1 个 chunk，不逐账号请求 |
| 名称规范化 | NFKC（全/半角）+ casefold + 去空格/间隔点 |
| 输出两个文件 | `data/wechat_feeds.json`、`data/wechat_missing.txt` |
| 不提交 Token | 只处理公开 URL |
| `--dry-run` | 支持，不写文件 |
| 无网络测试 | `--fixture` 参数 + `tests/fixtures/list_all_chunk.lean.js` |

用法（在交付包根目录）：

```bash
python3 scripts/discover_wechat2rss.py --dry-run          # 只看结果
python3 scripts/discover_wechat2rss.py                    # 写 data/
python3 scripts/discover_wechat2rss.py --fuzzy --dry-run  # 可选：包含式模糊匹配（可能误配）
```

### 3.2 `scripts/verify_feeds.py`

逐源验证：HTTP 状态、条目数、最新时间、距今天数、是否停更；兼容 GBK/GB18030 声明、RFC822 与 `YYYY-MM-DD` 短日期；单源失败不影响其它源。

```bash
python3 scripts/verify_feeds.py data/custom_sources_merged.json
python3 scripts/verify_feeds.py data/custom_sources_merged.json --json data/verify_result.json
```

### 3.3 `scripts/wechat_targets.txt`

交接文档第 7 节的 39 个目标（含分类），格式 `名称 | 分类`，注释行会被忽略。

### 3.4 测试

`tests/test_discover_wechat2rss.py`（5 项）+ `tests/test_verify_feeds.py`（4 项），全部离线，使用 fixtures：

- `tests/fixtures/list_all_chunk.lean.js`：2026-12-01 抓取的真实目录 chunk（395 个账号）；
- `tests/fixtures/midifan_news_sample.xml`：短日期 + 协议相对链接样本；
- `tests/fixtures/cndzq_forum_sample.xml`：GBK 编码的真实论坛 RSS 样本。

```bash
python3 -m unittest discover -s tests -v   # 预期 9 项全部通过
```

> **如实说明**：本机（Windows）没有安装 Python，上述脚本与测试**未在本机执行过**；包内数据全部来自本机实时 HTTP 实测（Node 脚本，见 `reference/`）。若测试报错，以运行输出为准修复，不影响 `data/` 中已验证的数据。

### 3.5 `reference/`

我在本机实际执行过的 Node.js 脚本（路径硬编码为 Windows 临时目录），仅供参考与对照，不作为交付代码。逻辑与 Python 版一致：

- `w2r_match.js`：解析目录并匹配（产出 33 个命中）；
- `w2r_verify.js`：逐源 HTTP 验证（产出 33/33 可用）；
- `w2r_output.js`：生成推荐集/全量集/报告（产出桌面 JSON）。

---

## 四、给 Codex 的任务清单（在 Linux 虚拟机执行，按顺序）

### 第 0 步：核实仓库状态（重要）

```bash
cd ~/Desktop/Ai-Collect-Push
git status -sb
git log --oneline -8
git grep -n "CUSTOM_SOURCES_JSON" origin/main -- . | head
```

本机在 2026-12-01 执行 `git fetch` 后看到的事实，**请在虚拟机上复核**：

- `origin/main` 最新提交是 `9707e6d chore: update AI music news [skip ci]`；
- 交接文档说的本地提交 `dcd678d`（支持 `CUSTOM_SOURCES_JSON` Secret）**在本机和远端都查不到**；
- `git grep CUSTOM_SOURCES_JSON origin/main` **无任何结果**。

如果虚拟机上也确认缺失，需要先补这段功能（参考 `config.py` 里现有的 `_load_custom_rss_sources()`，扩展为优先读环境变量）：

```python
def _load_custom_rss_sources():
    raw_env = os.getenv("CUSTOM_SOURCES_JSON", "").strip()
    if raw_env:
        try:
            raw_data = json.loads(raw_env)
        except json.JSONDecodeError:
            return ()          # JSON 错误时跳过本轮自定义源，不影响内置源
    else:
        custom_path = BASE_DIR / "custom_sources.json"
        if not custom_path.exists():
            return ()
        try:
            raw_data = json.loads(custom_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return ()
    entries = raw_data.get("sources", []) if isinstance(raw_data, dict) else raw_data
    # 后续校验逻辑保持原样（source/url 必须存在，url 需 http(s) 开头）
```

并确认 `.github/workflows/update-pages.yml` 的抓取步骤包含：

```yaml
env:
  CUSTOM_SOURCES_JSON: ${{ secrets.CUSTOM_SOURCES_JSON }}
```

### 第 1 步：运行交付包测试

```bash
cd <交付包目录>
python3 -m unittest discover -s tests -v
```

预期 9 项通过；任何失败先修脚本（数据本身已验证，可直接使用）。

### 第 2 步：安装数据（二选一，不要两处重复）

- **方式 A（推荐，符合交接文档）**：GitHub → Settings → Secrets and variables → Actions → New repository secret，名称 `CUSTOM_SOURCES_JSON`，内容为 `data/custom_sources_merged.json` 全文。
- **方式 B（本地兜底）**：把 `data/custom_sources_merged.json` 复制为仓库根目录 `custom_sources.json`（公开 URL，无 Token，可入仓）。注意：Secret 存在时以 Secret 为准。

### 第 3 步：解析器兼容性改造（重点，否则 Midifan 可能丢数据）

1. **Midifan 的 `pubDate` 是 `YYYY-MM-DD`**（如 `2026-12-01`），不是 RFC822。日期解析需要增加 fallback：

```python
from email.utils import parsedate_to_datetime
from datetime import datetime, timezone

def parse_pub_date(text):
    try:
        dt = parsedate_to_datetime(text)
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        pass
    try:
        return datetime.strptime(text[:10], "%Y-%m-%d").replace(tzinfo=timezone.utc)
    except ValueError:
        return None
```

2. **Midifan 的 `<link>` 是协议相对地址** `//www.midifan.com/...`，入库前规范化：

```python
link = link.strip()
if link.startswith("//"):
    link = "https:" + link
```

3. **中国电子琴信息网论坛**：XML 声明 `encoding="gbk"`，确保 GBK/GB18030 解码路径命中（项目第 12.6 节已有该能力，确认 RSS 也走同一路径）。
4. **去重**：按规范化后的 link（必要时叠加标题）去重，避免同一文章从 Midifan 三路 Feed 重复入库。

### 第 4 步：在虚拟机网络下复测

```bash
python3 scripts/verify_feeds.py data/custom_sources_merged.json --json data/verify_result.json
```

虚拟机网络与 GitHub Actions 出口不同，此步只作参考；把失败源记入回报。

### 第 5 步：推送并手动运行工作流

```bash
git push origin main
```

GitHub → Actions → **Update news and deploy Pages** → Run workflow（main）。

日志检查点：

- 应出现类似 `开始抓取：微信公众号 · 机器之心 (https://wechat2rss.xlab.app/...)`；
- 不得出现任何 Token URL（本包 URL 无 Token，符合要求）；
- 搜狗验证码只会跳过搜狗类来源，不应中断 RSS 与其他来源；
- 36氪等直抓源按既有逻辑记录成功/失败原因。

### 第 6 步：验证数据与页面

```bash
python3 - <<'PY'
import json
p = json.load(open("public/data/news.json"))
rows = [
    x for x in p["items"]
    if "微信" in str(x.get("display_source"))
    or "微信公众号" in str(x.get("source"))
]
print("generated_at:", p.get("generated_at"))
print("总条数:", len(p["items"]))
print("微信记录:", len(rows))
for row in rows[:20]:
    print(row["publish_time"], row["source"], row["title"])
PY
```

页面验收：

- 搜索 `机器之心公众号`、`Midifan`、`落日间` 能定位文章；
- 默认时间倒序下，微信文章按发布时间混排出现；
- 分页每页 20、页码连续、无单来源配额限制。

---

## 五、实测结果速览

### 5.1 微信源（28 个可用，完整表格见 `data/wechat_feeds_report.md`）

| 公众号 | 最新文章 | 状态 |
|---|---|---|
| 机器之心、集智俱乐部、极客公园、小众软件 | 2026-12-01 | 可用 |
| 量子位、新智元、腾讯技术工程、阿里技术、阿里云开发者、阿里巴巴中间件、小米技术、Datawhale、腾讯玄武实验室、奇安信XLab、安全学术圈、DataCon | 2026-11-30 | 可用 |
| 字节跳动技术团队、我爱计算机视觉、PaperWeekly、绿盟科技研究通讯 | 2026-11-27 | 可用 |
| 美团技术团队、得物技术、夕小瑶科技说 | 2026-11-26 | 可用 |
| 360威胁情报中心 | 2026-11-25 | 可用 |
| 微步在线研究响应中心 | 2026-11-24 | 可用 |
| 娜璋AI安全之家 | 2026-11-20 | 可用 |
| 奇安信技术研究院 | 2026-11-19 | 可用 |
| 腾讯科恩实验室 | 2026-11-13 | 可用 |

**已匹配但停更（未写入推荐集）**：哔哩哔哩技术（2026-10-20）、机器学习初学者（2025-08-16）、古明地觉的编程教室（2026-03-07）、落日间（2026-01-13）、FuzzWiki（2025-07-14）。

### 5.2 音乐站点

| 站点 | Feed | 结果 |
|---|---|---|
| Midifan | `https://www.midifan.com/rss-news.htm`（另有 `rss-hardware.htm`、`rss-software.htm`） | 可用，100 条/路，最新 2026-12-01 |
| 中国电子琴信息网 | `https://bbs.cndzq.com/forum.php?mod=rss` | 可用，20 条，最新 2026-12-01（GBK） |
| 键盘中国 / 我爱音频网 / 叉烧网 / 小旭音乐 | — | 无公开 Feed |

### 5.3 未收录的 6 个音乐公众号

Midifan、键盘中国、小旭音乐、叉烧网、中国电子琴信息网、我爱音频网——均不在 Wechat2RSS 公开目录。其中电子琴信息网与 Midifan 已用官网/论坛 RSS 替代；其余 4 个依赖项目现有的 `direct_site.py` 直抓，或私有部署 WeWe RSS / Wechat2RSS 并保证 Actions 可达（例如 Tailscale 组网）。

---

## 六、已知限制与注意事项

1. **Wechat2RSS 只有一个公共实例**，收录名单由运营者维护，不能自行添加账号；若长期 403/429，考虑私有部署。
2. **停止维护的源**不要长期保留，否则每轮多消耗请求且没有产出；从 JSON 删除即可。
3. **第三方「公众号转 RSS」服务**不宜使用：抽查 `wechatrss.com` 已沦为垃圾站，且这类服务通常要求扫码/登录微信；不要提供任何微信凭据。
4. **域名更正**：中国电子琴信息网真实域名是 **cndzq.com**（`www.cndzq.com` / `bbs.cndzq.com`）；交接文档若写有 `dzq.com.cn` 需核对更正。另：`audiobar.cn` 在文档中记为 DNS 无法解析，本次未复查。
5. **行动日志安全**：本包 Feed URL 均无 Token，打印主机名或完整 URL 均不泄密；若未来接入私有部署（带 Token），日志只允许打印主机名。
6. **数据时效**：全部结论基于 2026-12-01 的实测；公开实例内容会变化，重新运行 `verify_feeds.py` 即可复核。

---

## 七、回报模板（按交接文档第 14 节填写）

```text
1. 当前 Git commit：
2. GitHub Actions 最新运行链接：
3. 新闻更新任务是否成功：
4. generated_at：
5. 总文章数：
6. 微信公众号文章数：
7. 36氪/机器之心/虎嗅/品玩/智东西 实际抓取数：
8. 搜狗本轮是否仍验证码：
9. 成功匹配到 RSS 的公众号（预期 28）：
10. 未在公开目录中的公众号（预期 6：Midifan、键盘中国、小旭音乐、叉烧网、中国电子琴信息网、我爱音频网）：
11. 193 tests 是否通过（另附本交付包 9 tests 结果）：
12. 页面截图或最终搜索结果：
```

---

## 八、包内目录结构

```text
wechat-rss-delivery-2026-12-01/
├── DELIVERY.md                  ← 本文件（Codex 先读这个）
├── README.md                    ← 30 秒速览
├── data/                        ← 全部已验证数据
│   ├── custom_sources_merged.json
│   ├── wechat_feeds.json
│   ├── wechat_feeds_all.json
│   ├── music_site_feeds.json
│   ├── wechat_feeds_verified.json
│   ├── wechat_feeds_report.md
│   ├── wechat2rss_directory_full.json
│   └── wechat_missing.txt
├── scripts/
│   ├── discover_wechat2rss.py
│   ├── verify_feeds.py
│   └── wechat_targets.txt
├── tests/
│   ├── test_discover_wechat2rss.py
│   ├── test_verify_feeds.py
│   └── fixtures/
│       ├── list_all_chunk.lean.js
│       ├── midifan_news_sample.xml
│       └── cndzq_forum_sample.xml
├── reference/                   ← 本机实际执行过的 Node 脚本（参考）
│   ├── w2r_match.js
│   ├── w2r_verify.js
│   └── w2r_output.js
└── docs/
    └── handoff-context.md       ← 桌面交接文档副本
```

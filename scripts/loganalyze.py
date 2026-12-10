"""AI 爬虫访问日志归因：从服务器日志里看出「谁真的来抓过」。

为什么需要它：站点体检只能证明「大门开着」，证明不了「有人进来过」。GEO 的闭环
终点是 AI 引擎真的抓取并引用了你的页面，而这件事只有访问日志能回答——
哪些 AI 爬虫来了、抓了哪些页、被 WAF 拦了多少、第一次出现是什么时候。

三种典型结论：
- 某引擎抓得很勤但你没被引用 → 问题在内容可引性，不在可访问性；
- 某引擎一次没来，且 403 占比高 → 访问层就被拦了，先查 CDN/WAF 规则；
- 大批 404 → sitemap/内链指向了不存在的页，抓取预算被浪费。

口径边界（如实写在这里，别让数字看起来比实际更确定）：
- 只解析日志里出现的 UA，不做 IP 反查、不推断「这条一定是某引擎的联网回答」；
- Google 的 AI Overviews 用 Googlebot 抓取，与普通收录无法区分，单列为「不可分离」；
- 国内部分厂商未公开爬虫 UA（DeepSeek 的 Fetch 文档只说明受站点策略影响，
  未公布 UA），表里标 unverified 的条目只作线索，不能当结论。
"""

from __future__ import annotations

import json
import re
from collections import Counter, defaultdict
from pathlib import Path

import geolib as G

# UA 子串 → (归属产品, 市场, 证据强度, 备注)
# evidence: documented 官方文档/官方声明；vendor 厂商公开博客/帮助页；
#           unverified 社区观察，可能有误，只作线索
UA_TABLE: dict[str, tuple[str, str, str, str]] = {
    # ---------------- 海外 ----------------
    "GPTBot": ("OpenAI GPTBot", "global", "documented", "OpenAI 训练与检索抓取"),
    "OAI-SearchBot": ("OpenAI SearchBot", "global", "documented", "ChatGPT 搜索索引"),
    "ChatGPT-User": ("ChatGPT 用户触发的抓取", "global", "documented", "用户当场提问触发，最接近「被引用」"),
    "ClaudeBot": ("Anthropic ClaudeBot", "global", "documented", "Claude 抓取"),
    "Claude-User": ("Claude 用户触发的抓取", "global", "documented", "用户当场提问触发"),
    "Claude-SearchBot": ("Claude SearchBot", "global", "documented", "Claude 搜索索引"),
    "anthropic-ai": ("Anthropic（旧 UA）", "global", "documented", "旧版 UA"),
    "PerplexityBot": ("PerplexityBot", "global", "documented", "Perplexity 索引"),
    "Perplexity-User": ("Perplexity 用户触发", "global", "documented", "用户当场提问触发"),
    "Google-Extended": ("Google-Extended", "global", "documented", "Gemini 训练/ grounding 开关"),
    "Googlebot": ("Googlebot（含 AI Overviews）", "global", "documented",
                  "AI Overviews 与普通收录共用，无法分离"),
    "Applebot-Extended": ("Apple Intelligence", "global", "documented", "Apple 生成式能力"),
    "Applebot": ("Applebot", "global", "documented", "Siri/Spotlight 抓取"),
    "meta-externalagent": ("Meta AI", "global", "documented", "Meta 外部抓取"),
    "Amazonbot": ("Amazon Alexa", "global", "vendor", "Alexa 抓取"),
    "CCBot": ("Common Crawl", "global", "documented", "公共语料，多为训练用"),
    "Bingbot": ("Bingbot（含 Copilot）", "global", "vendor", "Copilot 抓取与收录共用"),
    "YouBot": ("You.com", "global", "vendor", "You.com 索引"),
    "cohere-ai": ("Cohere", "global", "vendor", "Cohere 抓取"),
    "Diffbot": ("Diffbot", "global", "vendor", "结构化抽取"),
    "Timpibot": ("Timpi", "global", "vendor", ""),
    "Omgilibot": ("Webz.io", "global", "vendor", ""),
    # ---------------- 国内 ----------------
    "Bytespider": ("字节（豆包/头条）", "cn", "documented", "字节系爬虫，豆包检索主力"),
    "Baiduspider": ("百度（含 AI 搜索）", "cn", "documented", "百度搜索与文心/百度AI 共用"),
    "360Spider": ("360 搜索", "cn", "documented", ""),
    "Sogou web spider": ("搜狗", "cn", "documented", ""),
    "YisouSpider": ("夸克/神马", "cn", "vendor", "阿里系移动搜索"),
    "ShenmaSpider": ("神马搜索", "cn", "vendor", ""),
    # 未公开 UA 的国内引擎：只能靠 --ua-map 自己补，不在这里编
    "DeepSeekBot": ("DeepSeek（社区推测 UA）", "cn", "unverified",
                    "官方未公布 UA，命中只作线索"),
}

# 未命中上表但 UA 里带这些词的，单列「未识别爬虫」——新 UA 往往先出现在这里
BOT_HINT = re.compile(r"bot|crawler|spider|slurp|fetcher|ai-agent|gpt|claude|perplexity",
                      re.IGNORECASE)

# nginx/apache combined（也兼容不带 referer/ua 的精简格式）
LINE = re.compile(
    r'(?P<ip>\S+)\s+\S+\s+\S+\s+\[(?P<ts>[^\]]+)\]\s+'
    r'"(?P<method>[A-Z]+)\s+(?P<path>\S+)[^"]*"\s+'
    r'(?P<status>\d{3})\s+(?P<size>\S+)'
    r'(?:\s+"[^"]*"\s+"(?P<ua>[^"]*)")?'
)


def _load_ua_map(path: str) -> dict:
    """外部 UA 表覆盖：{"UA子串": ["产品名","市场","证据","备注"]} 或简写成 "产品名"。"""
    if not path:
        return {}
    p = Path(path).expanduser()
    if not p.exists():
        G.info(f"UA 表不存在，忽略：{p}")
        return {}
    try:
        raw = json.loads(p.read_text("utf-8"))
    except json.JSONDecodeError as e:
        G.info(f"UA 表不是合法 JSON，忽略：{e}")
        return {}
    out = {}
    for k, v in (raw or {}).items():
        if isinstance(v, str):
            out[k] = (v, "cn", "unverified", "自定义")
        elif isinstance(v, list) and v:
            out[k] = (v[0], v[1] if len(v) > 1 else "cn",
                      v[2] if len(v) > 2 else "unverified",
                      v[3] if len(v) > 3 else "")
    return out


def _match(ua: str, table: dict) -> str:
    """最长匹配优先：'Claude-SearchBot' 不能被 'ClaudeBot' 之外的短键误吃。"""
    if not ua:
        return ""
    hits = [k for k in table if k.lower() in ua.lower()]
    return max(hits, key=len) if hits else ""


def _parse_ts(ts: str) -> str:
    """'12/Nov/2026:13:00:00 +0800' → '2026-11-12T13:00:00+08:00'，只为可读。"""
    m = re.match(r"(\d{2})/(\w{3})/(\d{4}):(\d{2}:\d{2}:\d{2})\s*([+-]\d{4})?", ts)
    if not m:
        return ts
    months = {mm: i for i, mm in enumerate(
        ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"], 1)}
    d, mon, y, hms, tz = m.groups()
    tz = tz or "+0000"
    return f"{y}-{months.get(mon, 1):02d}-{d}T{hms}{tz[:3]}:{tz[3:]}"


def run(slug: str, files: list[str], ua_map: str = "") -> dict:
    cfg = G.load_config(slug)
    paths = [Path(f).expanduser() for f in files]
    missing = [str(p) for p in paths if not p.is_file()]
    if missing:
        return {"ok": False, "error": f"日志文件不存在：{'、'.join(missing)}"}
    table = dict(UA_TABLE)
    table.update(_load_ua_map(ua_map))

    total, parsed = 0, 0
    per_bot: dict[str, dict] = {}
    status_by_bot: dict[str, Counter] = defaultdict(Counter)
    paths_by_bot: dict[str, Counter] = defaultdict(Counter)
    unknown: Counter = Counter()
    day_hits: dict[str, Counter] = defaultdict(Counter)
    all_status: Counter = Counter()
    # 全量路径聚合：覆盖比对要用「每个页面被抓过几次」，top_paths 只留前 8 个不够。
    path_agg: dict[str, dict] = {}

    for p in paths:
        with p.open("r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                total += 1
                m = LINE.match(line)
                if not m:
                    continue
                parsed += 1
                ua = m.group("ua") or ""
                status = m.group("status")
                all_status[status] += 1
                key = _match(ua, table)
                if not key:
                    if BOT_HINT.search(ua):
                        unknown[ua[:120]] += 1
                    continue
                name, market, evidence, note = table[key]
                b = per_bot.setdefault(key, {
                    "key": key, "name": name, "market": market,
                    "evidence": evidence, "note": note,
                    "hits": 0, "first_seen": "", "last_seen": "",
                    "unique_paths": 0, "blocked": 0,
                })
                b["hits"] += 1
                ts = _parse_ts(m.group("ts"))
                if not b["first_seen"] or ts < b["first_seen"]:
                    b["first_seen"] = ts
                if ts > b["last_seen"]:
                    b["last_seen"] = ts
                if status in ("403", "406", "429"):
                    b["blocked"] += 1
                status_by_bot[key][status] += 1
                paths_by_bot[key][m.group("path")] += 1
                day_hits[ts[:10]][key] += 1
                pa = path_agg.setdefault(m.group("path"), {
                    "path": m.group("path"), "hits": 0, "bots": set(),
                    "last_seen": "", "status": Counter()})
                pa["hits"] += 1
                pa["bots"].add(key)
                pa["status"][status] += 1
                if ts > pa["last_seen"]:
                    pa["last_seen"] = ts

    for key, b in per_bot.items():
        b["unique_paths"] = len(paths_by_bot[key])
        b["block_rate"] = round(b["blocked"] / b["hits"], 3) if b["hits"] else 0
        b["top_paths"] = [{"path": k, "hits": v} for k, v in paths_by_bot[key].most_common(8)]
        b["status"] = dict(status_by_bot[key].most_common())

    out = {
        "slug": slug,
        "brand": cfg.get("brand", {}).get("name", ""),
        "site": cfg.get("brand", {}).get("site", ""),
        "generated_at": G.now_iso(),
        "files": [str(p) for p in paths],
        "total_lines": total, "parsed_lines": parsed,
        "ai_hits": sum(b["hits"] for b in per_bot.values()),
        "bots": sorted(per_bot.values(), key=lambda x: -x["hits"]),
        "unrecognized": [{"ua": k, "hits": v} for k, v in unknown.most_common(15)],
        "status_all": dict(all_status.most_common()),
        "daily": [{"date": d, "hits": sum(c.values()),
                   "by_bot": dict(c.most_common())}
                  for d, c in sorted(day_hits.items())],
        "paths": [{"path": v["path"], "hits": v["hits"], "bots": sorted(v["bots"]),
                   "last_seen": v["last_seen"],
                   "status": dict(v["status"].most_common())}
                  for v in sorted(path_agg.values(), key=lambda x: -x["hits"])[:2000]],
        "note": "UA 判读只作线索：Google 系 AI Overviews 与普通收录共用 Googlebot，"
                "国内部分引擎未公开 UA；unverified 条目需人工复核。",
    }

    d = G.project_dir(slug) / "logs"
    d.mkdir(parents=True, exist_ok=True)
    G.write_json(d / f"ai-crawl-{G.today()}.json", out)
    md = _markdown(out)
    (d / f"ai-crawl-{G.today()}.md").write_text(md, "utf-8")

    if not per_bot:
        G.info(f"读了 {parsed} 行日志，没有匹配到已知 AI 爬虫。"
               f"{'另有 ' + str(len(unknown)) + ' 个未识别爬虫 UA 值得看。' if unknown else ''}")
    else:
        G.info(f"读了 {parsed} 行日志，识别 {len(per_bot)} 个 AI 爬虫、{out['ai_hits']} 次抓取")
        for b in out["bots"][:8]:
            flag = f" 拦截率 {b['block_rate']:.0%}" if b["block_rate"] else ""
            G.info(f"  {b['name']:28s} {b['hits']:6d} 次 · {b['unique_paths']:3d} 个页面{flag}")
    G.info(f"结果 → {d}/ai-crawl-{G.today()}.json")
    return {"ok": True, **out, "markdown": md}


def _markdown(o: dict) -> str:
    lines = [
        f"# {o['brand']} · AI 爬虫抓取归因 · {o['generated_at'][:10]}",
        "",
        f"- 站点：{o['site'] or '（无自有站点）'}",
        f"- 日志：{', '.join(o['files'])}（{o['parsed_lines']}/{o['total_lines']} 行可解析）",
        f"- AI 爬虫抓取总次数：**{o['ai_hits']}**",
        "",
        "## 各引擎抓取情况",
        "",
        "| 爬虫 | 归属 | 市场 | 次数 | 覆盖页面 | 拦截率 | 首见 | 证据 |",
        "|---|---|---|---|---|---|---|---|",
    ]
    for b in o["bots"]:
        lines.append(
            f"| {b['name']} | {b['note'] or '—'} | {b['market']} | {b['hits']} | "
            f"{b['unique_paths']} | {b['block_rate']:.0%} | {b['first_seen'][:10]} | {b['evidence']} |")
    if o["unrecognized"]:
        lines += ["", "## 未识别爬虫 UA（可能是新引擎，值得人工看一眼）", ""]
        for u in o["unrecognized"]:
            lines.append(f"- {u['hits']} 次 · `{u['ua']}`")
    if o["daily"]:
        names = {b["key"]: b["name"] for b in o["bots"]}
        lines += ["", "## 逐日抓取量", "", "| 日期 | 抓取次数 | 主要爬虫 |", "|---|---|---|"]
        for d in o["daily"][-14:]:
            top = "、".join(f"{names.get(k, k)}×{v}" for k, v in list(d["by_bot"].items())[:3])
            lines.append(f"| {d['date']} | {d['hits']} | {top} |")
    lines += ["", "---", "", f"> {o['note']}", ""]
    return "\n".join(lines)


# ---------------------------------------------------------------- 覆盖比对

STATIC_EXT = (".js", ".css", ".png", ".jpg", ".jpeg", ".gif", ".svg", ".ico", ".woff",
              ".woff2", ".ttf", ".map", ".webp", ".avif", ".mp4", ".pdf")


def _path_of(url: str) -> str:
    from urllib.parse import urlparse
    p = urlparse(url)
    return (p.path or "/") + (("?" + p.query) if p.query else "")


def coverage(slug: str) -> dict:
    """应抓清单 × 实抓记录 的差集：哪些页面 AI 爬虫一次都没来过。

    这是最能解释「为什么这页没被引用」的一张表：内容写得再好，没人来抓就是不存在。
    数据源：audit.json 的页面清单 + 最近一次 ai-crawl 的 paths。
    """
    pdir = G.project_dir(slug)
    audit = G.read_json(pdir / "audit.json", {}) or {}
    pages = audit.get("pages") or []
    logs = sorted((pdir / "logs").glob("ai-crawl-*.json"), reverse=True) \
        if (pdir / "logs").exists() else []
    if not pages:
        return {"ok": False, "error": "缺 audit.json：先跑体检"}
    if not logs:
        return {"ok": False, "error": "还没有日志分析结果：先跑 loganalyze"}
    data = G.read_json(logs[0], {}) or {}
    crawled = {x["path"]: x for x in (data.get("paths") or [])}
    if not crawled:
        return {"ok": False,
                "error": "这份日志分析没有路径明细（旧版本生成的），重跑 loganalyze 即可"}

    seen, never, blocked = [], [], []
    BLOCK = ("403", "406", "429", "401")
    for p in pages:
        url = p.get("url") or ""
        path = _path_of(url)
        rec = crawled.get(path)
        row = {"url": url, "path": path, "title": p.get("title", ""),
               "score": p.get("score"), "grade": p.get("grade")}
        if not rec:
            never.append(row)
            continue
        st = rec.get("status") or {}
        blocked_hits = sum(v for k, v in st.items() if str(k) in BLOCK)
        # 老日志没有 status 字段时按「抓到了」处理，不能凭缺失就判成被拦
        ok_hits = (rec["hits"] - blocked_hits) if st else rec["hits"]
        if ok_hits > 0:
            seen.append({**row, "hits": ok_hits, "bots": rec.get("bots") or [],
                         "last_seen": rec.get("last_seen", "")})
        else:
            # 来了但一次都没进得去：这是最该修的——访问层直接断了
            blocked.append({**row, "hits": rec["hits"], "bots": rec.get("bots") or [],
                            "status": st})

    site_paths = {_path_of(p.get("url") or "") for p in pages}
    orphan = [{"path": k, "hits": v["hits"], "bots": v.get("bots") or []}
              for k, v in crawled.items()
              if k not in site_paths and not k.lower().endswith(STATIC_EXT)
              and not k.startswith("/admin")]

    return {
        "ok": True, "slug": slug, "log_file": logs[0].name,
        "total_pages": len(pages), "crawled_pages": len(seen),
        "never_pages": len(never), "blocked_pages": len(blocked),
        # 覆盖只算「真的进去了」的页；被打回的不算覆盖，单列一桶
        "crawl_coverage": round(len(seen) / len(pages), 3) if pages else None,
        # 未抓 / 被拦都按页面分数降序：先看「本该最重要却没人来」的那几页
        "never": sorted(never, key=lambda x: -(x.get("score") or 0)),
        "blocked": sorted(blocked, key=lambda x: -(x.get("score") or 0)),
        "seen": sorted(seen, key=lambda x: -x["hits"]),
        "orphan": sorted(orphan, key=lambda x: -x["hits"])[:30],
    }

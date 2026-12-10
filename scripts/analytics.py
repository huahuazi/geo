"""派生指标层：把原始采样数据算成设计稿里的那套统一口径。

统一命名（全站唯一叫法，UI 与报告都用这套）：
  问题       真实用户会向 AI 提的一句问题，是所有采样的单位
  阵地       一个能被 AI 引用的站点
  提及率     不含品牌名的问题中，AI 主动提到品牌的样本比例
  引用份额   AI 列出的来源域名里属于品牌自有域名的比例
  GEO 健康分 五项加权：提及率30 引用份额25 阵地覆盖20 内容承接15 事实一致性10
  任务       一条可分派、可验收的动作（原「工单」）
  内容       为某个问题写的可被抽取的答案段落（原「资产/成稿」）

诚实纪律：算不出来的指标显示「未测」并把权重重新归一，绝不编数。
事实一致性需要人工比对样本后记录在 factcheck.json，没有记录就是未测。
"""

from __future__ import annotations

import re
from pathlib import Path
from urllib.parse import urlparse

import geolib as G
import utility as _U
import citeclass as _C

WEIGHTS = {"mention": 30, "cite": 25, "channel": 20, "content": 15, "fact": 10}


def _own_host(cfg) -> str:
    return urlparse(cfg["brand"]["site"]).netloc.lower().removeprefix("www.")


def _is_own(domain: str, own: str) -> bool:
    d = (domain or "").lower().removeprefix("www.")
    return d == own or d.endswith("." + own)


def _sample_files(pdir: Path):
    d = pdir / "samples"
    return sorted(d.glob("2*.jsonl")) if d.exists() else []


def _rows(path: Path):
    return [r for r in G.read_jsonl(path) if r.get("ok")]


def _unprompted(rows):
    return [r for r in rows if not r.get("brand_in_question")]


def _cite_share(rows, own) -> tuple[float | None, int, int]:
    """own 域名条数 / 全部引用域名条数。没有任何引用时返回 None。"""
    total = mine = 0
    for r in rows:
        for d in (r.get("analysis") or {}).get("cited_domains") or []:
            total += 1
            if _is_own(d, own):
                mine += 1
    return (mine / total if total else None), mine, total


def _mention(rows) -> float | None:
    if not rows:
        return None
    return sum(1 for r in rows if r["analysis"]["brand_mentioned"]) / len(rows)


def _median(vals):
    vals = sorted(vals)
    return vals[len(vals) // 2] if vals else None


# ---------------------------------------------------------------- 健康分

def health(slug: str, bp: dict | None, factcheck: list, rows_latest) -> dict:
    cfg = G.load_config(slug)
    own = _own_host(cfg)
    up = _unprompted(rows_latest)
    # 无自有网站时「引用官网率」无从谈起——记 None（不适用），
    # 由权重重整摊到其余维度，绝不退化成 0 假装"一次都没被引用"
    subs: dict[str, float | None] = {
        "mention": _mention(up),
        "cite": _cite_share(up, own)[0] if G.has_site(cfg) else None,
        "channel": None, "content": None, "fact": None,
    }
    if bp:
        cov = bp["coverage"]
        subs["channel"] = cov["channel_covered"] / cov["channel_total"] if cov["channel_total"] else None
        subs["content"] = cov["content_done"] / cov["content_total"] if cov["content_total"] else None
    # 事实一致性：只有人工比对记录了才可测
    checked = [f for f in factcheck if f.get("state") in ("一致", "被说错", "缺失")]
    if checked:
        subs["fact"] = sum(1 for f in checked if f["state"] == "一致") / len(checked)

    wsum = sum(WEIGHTS[k] for k, v in subs.items() if v is not None)
    score = (sum(WEIGHTS[k] * v for k, v in subs.items() if v is not None) / wsum * 100) if wsum else None
    return {"score": round(score, 1) if score is not None else None,
            "subs": {k: (round(v, 3) if v is not None else None) for k, v in subs.items()},
            "weights": WEIGHTS,
            "measured": [k for k, v in subs.items() if v is not None]}


# ---------------------------------------------------------------- 各引擎

def _verdict(m, own_cited, peers) -> str:
    """peers：本期同市场其他平台的提及率。「最好」只在可比较且严格领先时说。"""
    if m is None:
        return "本期无样本"
    if m == 0:
        return "完全不可见——先看该引擎偏好的阵地缺什么"
    vals = [m] + [p for p in peers if p is not None]
    if len(vals) < 2 or len(set(vals)) < 2:
        rel = "样本不足，不下结论"
    elif m >= max(vals):
        rel = "表现最好的引擎，值得优先加固"
    else:
        rel = "有存在感但不稳定" if m >= 0.05 else "偶发提及，尚未进入候选集"
    parts = [rel]
    if not own_cited:
        parts.append("从未引用你的域名")
    return "；".join(parts)


def _brand_dist(rows) -> list[dict]:
    """回答里出现的实体（你 + 已配置竞品，别名并入）的提及分布。

    分母 = 样本数，分子 = 出现该实体的样本数——同一样本提多次只算一次。
    口径：candidates 只含配置过的实体，未配置的品牌不计入；竞品清单越全，分布越真实。"""
    n = len(rows)
    if not n:
        return []
    cnt: dict[str, int] = {}
    for r in rows:
        for name in r["analysis"].get("candidates") or []:
            cnt[name] = cnt.get(name, 0) + 1
    return [{"name": k, "hits": v, "rate": round(v / n, 3)}
            for k, v in sorted(cnt.items(), key=lambda x: -x[1])]


def engines(slug: str, rows_latest, metrics: dict | None) -> list[dict]:
    cfg = G.load_config(slug)
    own = _own_host(cfg)
    by: dict[str, list] = {}
    for r in rows_latest:
        by.setdefault(r["platform"], []).append(r)
    mkt = {p: rs[0].get("market", "cn") for p, rs in by.items()}
    ment = {p: _mention(_unprompted(rs)) for p, rs in by.items()}
    out = []
    for plat, rs in by.items():
        up = _unprompted(rs)
        m = ment[plat]
        ranks = [r["analysis"]["brand_rank"] for r in up
                 if r["analysis"]["brand_mentioned"] and r["analysis"]["brand_rank"]]
        share, mine, total = _cite_share(up, own)
        meta = (metrics or {}).get("platforms", {}).get(plat, {})
        # 样本回放：优先取「无提示且被提及」的一条真实样本
        ex = next((r for r in up if r["analysis"]["brand_mentioned"]), up[0] if up else (rs[0] if rs else None))
        example = None
        if ex:
            ans = ex.get("answer", "")
            # 提及判定是大小写不敏感 + 含别名的，摘录定位也得是，否则
            # 答案里写 "geolook" 时摘录会错切到开头、brand_pos 变 -1
            names = [cfg["brand"]["name"]] + list(cfg["brand"].get("aliases", []) or [])
            hits = [ans.lower().find(n.lower()) for n in names if n]
            i = min((h for h in hits if h >= 0), default=-1)
            lo = max(0, (i if i >= 0 else 0) - 120)
            example = {"question": ex.get("question", ""), "date": ex.get("date", ""),
                       "excerpt": ans[lo:lo + 320], "brand_pos": (i - lo) if i >= 0 else -1,
                       "mentioned": ex["analysis"]["brand_mentioned"],
                       "rank": ex["analysis"]["brand_rank"],
                       "n_cites": len(ex["analysis"].get("cited_domains") or []),
                       "own_cited": ex["analysis"].get("own_domain_cited", False),
                       "negative_cues": ex["analysis"].get("negative_cues") or []}
        lat = sorted(r["elapsed_ms"] for r in rs if r.get("elapsed_ms"))
        out.append({
            "platform": plat, "label": meta.get("label", plat),
            "market": rs[0].get("market", "cn"),
            "searched": any(r.get("search_enabled") for r in rs),
            "samples": len(up), "mention": round(m, 3) if m is not None else None,
            "pos_median": _median(ranks),
            "cite_share": round(share, 3) if share is not None else None,
            "cite_counts": [mine, total],
            "top_sources": list((meta.get("top_cited_domains") or {}).keys())[:4],
            "avg_ms": lat[len(lat) // 2] if lat else None,  # 中位耗时，抗超时长尾
            "neg_n": sum(1 for r in up if r["analysis"].get("negative_cues")),
            # GEU：答案对读者还有没有用。只考核提及率会诱导「堆品牌名骗引用」，
            # 这一列是护栏——可见性涨、有用性跌，说明内容在变垃圾。
            "utility": _U.aggregate(rs),
            # 引用来源按平台类型分开：份额 12% 不说明下一步做什么，分类才说明
            "cite_classes": _C.share(
                [d for r in up for d in ((r.get("analysis") or {}).get("cited_domains") or [])],
                own, [c.get("site") for c in (cfg.get("competitors") or []) if c.get("site")]),
            "sentiment": _sentiment_mix(rs, cfg),
            "brand_dist": _brand_dist(up)[:8],
            "verdict": _verdict(m,
                                any(r["analysis"].get("own_domain_cited") for r in rs),
                                [ment[p] for p in by if p != plat and mkt[p] == mkt[plat]]),
            "example": example,
        })
    out.sort(key=lambda x: -(x["mention"] or 0))
    return out


# ---------------------------------------------------------------- 竞品

def competitors(slug: str, rows_latest) -> dict:
    cfg = G.load_config(slug)
    comps = cfg.get("competitors", [])
    up = _unprompted(rows_latest)
    bym = {"cn": [r for r in up if r.get("market", "cn") == "cn"],
           "global": [r for r in up if r.get("market") == "global"]}

    def comp_markets(c) -> list[str]:
        m = c.get("market")
        return [m] if m in ("cn", "global") else ["cn", "global"]

    own_site = (cfg.get("brand", {}).get("site") or "").lower()
    own_host = own_site.split("//")[-1].split("/")[0].removeprefix("www.")

    # 国内/海外各一张表：竞品只在自己市场（market 缺失时两边都算）的样本上算，分母各用各的
    tables: dict[str, list] = {}
    source_gap: dict[str, list] = {}
    for market, rows in bym.items():
        n = len(rows)
        byp: dict[str, list] = {}
        for r in rows:
            byp.setdefault(r["platform"], []).append(r)
        # 你被提及的样本引用过哪些域名——竞品信源与它做差集，剩下的就是「它有你没有」
        mine_doms = {d for r in rows if r["analysis"].get("brand_mentioned")
                     for d in (r["analysis"].get("cited_domains") or [])}
        gap_count: dict[str, int] = {}
        t = []
        for c in comps:
            if market not in comp_markets(c):
                continue
            crows = [r for r in rows if c["name"] in (r["analysis"].get("competitors_mentioned") or [])]
            hit = len(crows)
            # 该竞品在各引擎的出现率——它最强的引擎就是最该去研究信源的地方
            tops = []
            for plat, rs in byp.items():
                h = sum(1 for r in rs if c["name"] in (r["analysis"].get("competitors_mentioned") or []))
                if h:
                    tops.append({"platform": plat,
                                 "label": rs[0].get("platform_name", plat),
                                 "rate": round(h / len(rs), 2)})
            tops.sort(key=lambda x: -x["rate"])
            # 信源构成：提到该竞品的答案都引用了谁（含你也被引用的，单独标出差集）
            doms: dict[str, int] = {}
            for r in crows:
                for d in (r["analysis"].get("cited_domains") or []):
                    if d and d != own_host:
                        doms[d] = doms.get(d, 0) + 1
            srcs = sorted(doms.items(), key=lambda x: -x[1])[:6]
            for d, cnt in doms.items():
                if d not in mine_doms:
                    gap_count[d] = gap_count.get(d, 0) + cnt
            t.append({"name": c["name"], "market": c.get("market", "both"),
                      "presence": round(hit / n, 3) if n else None, "hits": hit,
                      "top_engines": tops[:3],
                      "top_sources": [{"domain": d, "hits": h, "covered": d in mine_doms}
                                      for d, h in srcs]})
        t.sort(key=lambda x: -(x["presence"] or 0))
        tables[market] = t
        # 阵地差集：竞品语境里被引用 ≥2 次、且从未在你的语境里出现的域名
        source_gap[market] = [{"domain": d, "hits": h}
                              for d, h in sorted(gap_count.items(), key=lambda x: -x[1])
                              if h >= 2][:10]
    # 兼容旧前端：合并平铺（同名取最高 presence）
    flat: dict[str, dict] = {}
    for x in sorted((x for t in tables.values() for x in t),
                    key=lambda x: -(x["presence"] or 0)):
        flat.setdefault(x["name"], x)
    table = list(flat.values())

    # 按问题聚合：失守（你 0、竞品在）与独占（你在、竞品不在）
    byq: dict[str, list] = {}
    for r in up:
        byq.setdefault(r.get("question_id") or r.get("question", ""), []).append(r)
    lost, won = [], []
    for qid, rs in byq.items():
        me = _mention(rs) or 0
        rivals: dict[str, int] = {}
        for r in rs:
            for cname in r["analysis"].get("competitors_mentioned") or []:
                rivals[cname] = rivals.get(cname, 0) + 1
        top_rival = max(rivals.items(), key=lambda x: x[1]) if rivals else None
        row = {"qid": qid, "question": rs[0].get("question", ""),
               "market": rs[0].get("market", "cn"), "samples": len(rs),
               "mine": round(me, 2),
               "rival": top_rival[0] if top_rival else None,
               "rival_rate": round(top_rival[1] / len(rs), 2) if top_rival else 0}
        if me == 0 and top_rival:
            lost.append(row)
        elif me > 0 and not rivals:
            won.append(row)
    lost.sort(key=lambda x: -x["rival_rate"])
    won.sort(key=lambda x: -x["mine"])
    return {"tables": tables, "table": table, "lost": lost[:8], "won": won[:8],
            "source_gap": source_gap,
            "sample_n": len(up), "sample_ns": {m: len(rs) for m, rs in bym.items()}}


# ---------------------------------------------------------------- 问题层

def _diagnose(m, rank_med, rival, rival_rate, neg_n):
    """问题级诊断分型（参考 GEO 诊断引擎的四类问题，规则固定可复现）。

    优先级：疑似负面 > 竞品主导 > 完全缺席 > 排名靠后 > 表现正常。
    「疑似负面」只是线索词命中，定性要人工复核——见样本回放。
    """
    if m is None:
        return None
    if neg_n:
        return {"type": "疑似负面", "sev": "P0",
                "detail": f"{neg_n} 条样本在品牌附近出现负面语境，到样本回放人工复核"}
    if m == 0 and rival and rival_rate >= 0.5:
        return {"type": "竞品主导", "sev": "P0",
                "detail": f"你 0%，{rival} 出现率 {round(rival_rate * 100)}%——看它被谁引用"}
    if m == 0:
        return {"type": "完全缺席", "sev": "P1", "detail": "无提示样本中从未被提及"}
    if rank_med and rank_med > 3:
        return {"type": "排名靠后", "sev": "P2",
                "detail": f"被提及但位次中位 {rank_med}——内容要争首推理由"}
    return {"type": "表现正常", "sev": "ok", "detail": ""}


# 意图分组的展示顺序与释义。价格/推荐/比较/替代 = 买家意图（离成交最近），
# 场景/风险 = 需求教育，品牌验证是点名探测题（单独口径，不进可见性）。
GROUP_META = [
    ("推荐", "买家", "「有什么推荐」——最直接的选型入口"),
    ("比较", "买家", "「A 和 B 哪个好」——竞品同框，输赢最明显"),
    ("替代", "买家", "「有没有 X 的替代」——对手用户在换供应商"),
    ("价格", "买家", "「多少钱/怎么收费」——离付款最近"),
    ("场景", "教育", "具体场景怎么用——承接长尾需求"),
    ("风险", "教育", "顾虑与边界——不答就被别人替你答"),
    ("品牌验证", "探测", "点名问你是谁——考的是认知准确度，不计入提及率"),
]


def question_groups(qs: list[dict]) -> list[dict]:
    """按意图分组聚合：哪一类问题上最没存在感，就该先补哪一类内容。
    点名探测题（brand_probe）不参与提及率——它必然复述品牌名，混进来就是假阳性。"""
    out = []
    known = {g for g, _, _ in GROUP_META}
    names = [g for g, _, _ in GROUP_META] + sorted({q.get("group") for q in qs
                                                    if q.get("group") and q.get("group") not in known})
    for name in names:
        rows = [q for q in qs if q.get("group") == name]
        if not rows:
            continue
        probe = [q for q in rows if q.get("brand_probe")]
        real = [q for q in rows if not q.get("brand_probe")]
        sampled = [q for q in real if q.get("mention") is not None]
        hit = [q for q in sampled if (q.get("mention") or 0) > 0]
        meta = next((m for m in GROUP_META if m[0] == name), (name, "其他", ""))
        out.append({
            "group": name, "kind": meta[1], "note": meta[2],
            "total": len(rows), "probe": len(probe),
            "sampled": len(sampled),
            # 未采样时是 None（未测），不要退化成 0——那会读成「全军覆没」
            "mention_rate": round(len(hit) / len(sampled), 3) if sampled else None,
            "no_content": sum(1 for q in real if q.get("content") != "已成稿"),
            "lost": sum(1 for q in real if q.get("diagnosis") and
                        q["diagnosis"].get("type") in ("竞品主导", "完全缺席")),
        })
    return out


def questions(slug: str, rows_latest, bp: dict | None) -> list[dict]:
    cfg = G.load_config(slug)
    status = {c["id"]: c["status"] for c in (bp or {}).get("contents", [])}
    byq: dict[str, list] = {}
    for r in rows_latest:
        byq.setdefault(r.get("question_id"), []).append(r)
    brand = cfg.get("brand", {})
    names = [brand.get("name", "")] + list(brand.get("aliases") or [])

    def is_probe(q, rs) -> bool:
        if any(r.get("brand_in_question") for r in rs):
            return True
        text = (q.get("text") or "").lower()
        return any(n and n.lower() in text for n in names)

    out = []
    for q in cfg.get("questions", []):
        rs = byq.get(q.get("id"), [])
        m = _mention(rs)
        probe = is_probe(q, rs)
        ranks = [r["analysis"]["brand_rank"] for r in rs
                 if r["analysis"]["brand_mentioned"] and r["analysis"].get("brand_rank")]
        rivals: dict[str, int] = {}
        for r in rs:
            for c in r["analysis"].get("competitors_mentioned") or []:
                rivals[c] = rivals.get(c, 0) + 1
        top = max(rivals.items(), key=lambda x: x[1]) if rivals else None
        neg_n = sum(1 for r in rs if r["analysis"].get("negative_cues"))
        out.append({"id": q.get("id"), "text": q.get("text", ""), "group": q.get("group", ""),
                    "market": q.get("market", "cn"),
                    "brand_probe": probe,
                    "mention": round(m, 2) if m is not None else None,
                    "samples": len(rs),
                    "diagnosis": None if probe else _diagnose(
                        m, _median(ranks),
                        top[0] if top else None,
                        (top[1] / len(rs)) if top and rs else 0, neg_n),
                    "content": status.get(q.get("id"), "缺口")})
    # 未提及 + 无内容的排最前——这就是选题池；probe 题单独归「品牌认知」，不参与缺口排序
    out.sort(key=lambda x: (x["brand_probe"], (x["mention"] or 0), x["content"] == "已成稿"))
    return out


# ---------------------------------------------------------------- 趋势

def trend(slug: str) -> list[dict]:
    cfg = G.load_config(slug)
    own = _own_host(cfg)
    pdir = G.project_dir(slug)
    bp = G.read_json(pdir / "blueprint.json", None)
    fc = G.read_json(pdir / "factcheck.json", []) or []
    pts = []
    for f in _sample_files(pdir):
        rows = _rows(f)
        if not rows:
            continue
        h = health(slug, bp, fc, rows)   # 阵地/内容用当前值近似——历史蓝图未存档
        up = _unprompted(rows)
        mention = _mention(up)
        share = _cite_share(up, own)[0]
        pts.append({"date": f.stem, "health": h["score"],
                    "mention": round(mention, 3) if mention is not None else None,
                    "cite": round(share, 3) if share is not None else None,
                    "samples": len(rows)})
    return pts


def question_delta(slug: str) -> list[dict]:
    """最近两期采样里，每个问题的提及率变化——效果验收的依据。"""
    files = _sample_files(G.project_dir(slug))
    if len(files) < 2:
        return []
    def per_q(path):
        out = {}
        for r in _unprompted(_rows(path)):
            out.setdefault(r.get("question_id"), []).append(r)
        return {k: _mention(v) for k, v in out.items() if k}
    before, after = per_q(files[-2]), per_q(files[-1])
    cfg = G.load_config(slug)
    qtext = {q["id"]: q["text"] for q in cfg.get("questions", [])}
    qmkt = {q["id"]: q.get("market", cfg.get("market", "cn")) for q in cfg.get("questions", [])}
    rows = []
    for qid in sorted(set(before) | set(after)):
        b, a = before.get(qid), after.get(qid)
        rows.append({"qid": qid, "question": qtext.get(qid, qid),
                     "market": qmkt.get(qid, "cn"),
                     "before": round(b, 2) if b is not None else None,
                     "after": round(a, 2) if a is not None else None,
                     "note": "本期未测" if a is None else "",
                     "dates": [files[-2].stem, files[-1].stem]})
    # 本期未测（after=None）不参与升降序，列在最后
    rows.sort(key=lambda x: (x["after"] is None, -(((x["after"] or 0) - (x["before"] or 0)))))
    return rows


# ---------------------------------------------------------------- 汇总入口

def build(slug: str) -> dict:
    pdir = G.project_dir(slug)
    bp = G.read_json(pdir / "blueprint.json", None)
    fc = G.read_json(pdir / "factcheck.json", []) or []
    files = _sample_files(pdir)
    rows_latest = _rows(files[-1]) if files else []
    mfiles = sorted((pdir / "metrics").glob("*.json")) if (pdir / "metrics").exists() else []
    metrics = G.read_json(mfiles[-1], None) if mfiles else None
    audit = G.read_json(pdir / "audit.json", None)
    cfg = G.load_config(slug)

    qs = questions(slug, rows_latest, bp)
    return {
        "latest_date": files[-1].stem if files else None,
        "health": health(slug, bp, fc, rows_latest),
        "engines": engines(slug, rows_latest, metrics),
        "question_groups": question_groups(qs),
        "brand_dist": {m: _brand_dist([r for r in _unprompted(rows_latest)
                                       if r.get("market", "cn") == m])
                       for m in ("cn", "global")},
        "competitors": competitors(slug, rows_latest),
        "questions": qs,
        "trend": trend(slug),
        "factcheck": fc,
        "q_delta": question_delta(slug),
        "question_board": question_board(slug, rows_latest),
        "question_series": question_series(slug),
        "evidence": evidence(slug, rows_latest, metrics, audit),
        "keywords": keywords_assoc(rows_latest, cfg),
    }



# ---------------------------------------------------------------- 逐题战绩

def question_board(slug: str, rows_latest) -> list[dict]:
    """每题一张战绩表：我方提没提、排第几；竞品在这题里排第几。

    为什么单独做：引擎维度回答「哪个 AI 认识你」，竞品维度回答「谁在抢你」，
    但「哪一道题丢了、丢给谁、丢在第几名」只有逐题视角能回答。
    candidates 是按首次出现顺序排的实体列表，所以任意品牌的位次=它在列表里的下标+1。
    """
    cfg = G.load_config(slug)
    brand = (cfg.get("brand") or {}).get("name", "")
    names = [brand] + [c.get("name", "") for c in (cfg.get("competitors") or []) if c.get("name")]
    label_of = {c.get("name"): c.get("name") for c in (cfg.get("competitors") or [])}
    byq: dict[str, list] = {}
    for r in rows_latest:
        byq.setdefault(r.get("question_id"), []).append(r)

    def rank_in(rec, name):
        cands = rec.get("analysis", {}).get("candidates") or []
        return cands.index(name) + 1 if name in cands else 0

    out = []
    for q in cfg.get("questions", []):
        qid = q.get("id")
        rs = byq.get(qid, [])
        text = q.get("text", "")
        probe = any(r.get("brand_in_question") for r in rs) or \
            any(n and n.lower() in text.lower() for n in names)
        # 逐平台拆解：这一题在哪几个引擎里被提到
        plats = {}
        for r in rs:
            plats.setdefault(r.get("platform"), []).append(r)
        platforms = []
        for code, prs in plats.items():
            hit = [r for r in prs if (r.get("analysis") or {}).get("brand_mentioned")]
            ranks = [rank_in(r, brand) for r in hit if rank_in(r, brand)]
            platforms.append({
                "platform": code,
                "label": (prs[0].get("platform_name") or code),
                "n": len(prs), "mentioned": len(hit),
                "rank_median": _median(ranks),
            })
        platforms.sort(key=lambda x: (-(x["mentioned"] / max(x["n"], 1)), x["label"]))

        # 该题的品牌榜：我方 + 全部竞品，按提及率与平均位次排
        board = []
        for name in names:
            hits = [r for r in rs if name in ((r.get("analysis") or {}).get("candidates") or [])]
            ranks = [rank_in(r, name) for r in hits if rank_in(r, name)]
            board.append({
                "name": name, "is_brand": name == brand,
                "mentioned": len(hits), "rate": round(len(hits) / len(rs), 2) if rs else None,
                "rank_avg": round(sum(ranks) / len(ranks), 1) if ranks else None,
                "rank_median": _median(ranks),
            })
        board.sort(key=lambda x: (-(x["rate"] or 0), x["rank_avg"] if x["rank_avg"] is not None else 99))
        me = next((b for b in board if b["is_brand"]), None)
        rivals = [b for b in board if not b["is_brand"] and (b["rate"] or 0) > 0]
        # 失守题：我方 0 提及，但至少一个竞品被提到——这才是真正的「丢给谁」
        lost = bool(rs) and not probe and (me or {}).get("rate", 0) == 0 and bool(rivals)
        out.append({
            "id": qid, "text": text, "group": q.get("group", ""),
            "market": q.get("market", cfg.get("market", "cn")),
            "probe": probe, "samples": len(rs),
            "brand": me, "board": board[:6], "rivals": rivals[:3],
            "platforms": platforms, "lost": lost,
            "lost_to": rivals[0]["name"] if lost and rivals else "",
            # 四种状态：失守（竞品在、我们不在）/ 空位（谁都没被提）/ 已有（我们被提）/ 探测
            # 「空位」不是坏消息——没人被推荐时，谁先占住谁就赢，这是机会题
            "state": ("probe" if probe else "lost" if lost
                      else "owned" if (me or {}).get("rate") else
                      "blank" if rs else "none"),
        })
    # 失守 → 空位 → 已有，各自内部按我方提及率升序
    order = {"lost": 0, "blank": 1, "owned": 2, "probe": 3, "none": 4}
    out.sort(key=lambda x: (order.get(x["state"], 9), (x["brand"] or {}).get("rate") or 0))
    return out


# ---------------------------------------------------------------- 逐题时间序列

def question_series(slug: str) -> dict:
    """每一题跨期的位次与提及率序列——「从第几名爬到第几名」只有这里能回答。

    口径：一个日期 = 一次采样文件；同一题在该日期的所有引擎样本合并计算
    （采样本身就是「多引擎问同一题」，合并才是用户视角：我在这道题上整体表现如何）。
    位次只在「被提到」的样本里算；没提到的那一期留空，不补 0——补 0 会把缺席画成第一名。
    """
    cfg = G.load_config(slug)
    brand = (cfg.get("brand") or {}).get("name", "")
    texts = {q.get("id"): q.get("text", "") for q in (cfg.get("questions") or [])}
    out: dict[str, dict] = {}
    for f in _sample_files(G.project_dir(slug)):
        rows = _rows(f)
        byq: dict[str, list] = {}
        for r in rows:
            byq.setdefault(r.get("question_id"), []).append(r)
        for qid, rs in byq.items():
            ranks = []
            for r in rs:
                cands = (r.get("analysis") or {}).get("candidates") or []
                if (r.get("analysis") or {}).get("brand_mentioned") and brand in cands:
                    ranks.append(cands.index(brand) + 1)
            hit = sum(1 for r in rs if (r.get("analysis") or {}).get("brand_mentioned"))
            item = out.setdefault(qid, {"id": qid, "text": texts.get(qid, qid), "points": []})
            item["points"].append({
                "date": f.stem, "n": len(rs), "mentioned": hit,
                "rate": round(hit / len(rs), 3) if rs else None,
                "rank_median": _median(ranks),
                "rank_best": min(ranks) if ranks else None,
            })
    for item in out.values():
        item["points"].sort(key=lambda x: x["date"])
        filled = [p for p in item["points"] if p["rank_median"] is not None]
        item["first_date"] = item["points"][0]["date"] if item["points"] else None
        item["last_date"] = item["points"][-1]["date"] if item["points"] else None
        item["rank_first"] = filled[0]["rank_median"] if filled else None
        item["rank_last"] = filled[-1]["rank_median"] if filled else None
        item["delta"] = (round(item["rank_first"] - item["rank_last"], 1)
                         if item["rank_first"] and item["rank_last"] else None)
    return out


# ---------------------------------------------------------------- 情感 / 证据 / 关联词

def _sentiment_mix(rows, cfg=None) -> dict:
    """按样本统计情感分布，并留一条最负的原句作为证据。

    老样本（情感字段上线前采的）在这里补算——只读不写回，避免为了加一列重跑整期。
    """
    import sample as _S
    names = []
    if cfg:
        b = cfg.get("brand") or {}
        names = [b.get("name", "")] + list(b.get("aliases") or [])
    mix = {"正": 0, "中": 0, "负": 0, "无": 0}
    worst = None
    for r in rows:
        s = (r.get("analysis") or {}).get("sentiment")
        if not s:
            s = _S.sentiment_of(r.get("answer") or "", names) if names else {}
        label = s.get("label") or "无"
        mix[label] = mix.get(label, 0) + 1
        if label == "负" and (worst is None or (s.get("neg", 0) > worst.get("neg", 0))):
            worst = {"sentence": s.get("sentence", ""), "platform": r.get("platform", ""),
                     "question": r.get("question", "")}
    n = sum(mix.values()) or 1
    return {"mix": mix, "neg_share": round(mix.get("负", 0) / n, 3),
            "pos_share": round(mix.get("正", 0) / n, 3), "worst": worst}


def evidence(slug: str, rows_latest, metrics, audit) -> dict:
    """证据充分性：先声明「这些结论能信到什么程度」，再给结论。

    照搬 GEOInflow 的思路——把数据缺口显式列出来，而不是拿 6 条样本硬报一个百分比。
    """
    cfg = G.load_config(slug)
    pdir = G.project_dir(slug)
    checks = []

    per: dict[str, int] = {}
    for r in rows_latest:
        per[r.get("platform")] = per.get(r.get("platform"), 0) + 1
    min_n = min(per.values()) if per else 0
    checks.append({"key": "samples", "label": "每引擎样本量",
                   "status": "ok" if min_n >= 10 else "warn" if min_n >= 3 else "fail",
                   "detail": f"最少 {min_n} 条/引擎" if per else "尚无样本"})

    target = [p for p in (cfg.get("platforms") or []) if p]
    covered = [p for p in per if per[p]]
    checks.append({"key": "coverage", "label": "引擎覆盖",
                   "status": "ok" if len(covered) >= max(3, len(target)) else
                             "warn" if covered else "fail",
                   "detail": f"已采 {len(covered)}/{max(len(target), len(covered))} 个引擎"})

    files = _sample_files(pdir)
    checks.append({"key": "periods", "label": "采样期数",
                   "status": "ok" if len(files) >= 3 else "warn" if len(files) >= 2 else "fail",
                   "detail": f"{len(files)} 期" + ("（趋势需 ≥2 期）" if len(files) < 2 else "")})

    avg = (audit or {}).get("avg_score")
    checks.append({"key": "audit", "label": "站点体检",
                   "status": "ok" if avg is not None else "fail",
                   "detail": f"均分 {avg}" if avg is not None else "未跑体检"})

    logs = sorted((pdir / "logs").glob("ai-crawl-*.json")) if (pdir / "logs").exists() else []
    checks.append({"key": "crawl_logs", "label": "抓取日志",
                   "status": "ok" if logs else "warn",
                   "detail": logs[-1].stem.replace("ai-crawl-", "") if logs else "未导入访问日志"})

    facts = pdir / "content" / "facts.md"
    ftxt = facts.read_text("utf-8", "replace") if facts.exists() else ""
    checks.append({"key": "facts", "label": "品牌事实库",
                   "status": "ok" if len(ftxt) > 400 else "warn" if ftxt else "fail",
                   "detail": "已填写" if len(ftxt) > 400 else ("偏薄" if ftxt else "未填写")})

    ok = sum(1 for c in checks if c["status"] == "ok")
    warn = sum(1 for c in checks if c["status"] == "warn")
    ratio = (ok + warn * 0.5) / len(checks) if checks else 0
    level = "强" if ratio >= 0.8 else "中" if ratio >= 0.5 else "弱"
    return {"level": level, "ratio": round(ratio, 2), "checks": checks,
            "note": "证据等级由样本量、引擎覆盖、期数、体检、日志、事实库六项共同决定；"
                    "弱不代表结论错，只代表还不能拿去做决策依据。"}


def keywords_assoc(rows, cfg, top: int = 12) -> list[dict]:
    """品牌被关联到什么词：固定词表 × 共现率对比（lift）。

    为什么不用 n-gram：中文没有分词，滑窗切出来全是「甲乙塑业 / 乙塑业有」这类碎片，
    看着像词、读起来没用。改走词表法——词来自「用户自己的问题语言 + 品牌产品 + 通用属性词」，
    算的是「提到我方的答案里，这个词出现得多多少」，结论能直接读成人话。
    """
    brand = (cfg.get("brand") or {}).get("name", "")
    names = {brand} | set(((cfg.get("brand") or {}).get("aliases") or []))
    names |= {c.get("name", "") for c in (cfg.get("competitors") or [])}

    vocab: set[str] = set()
    for q in (cfg.get("questions") or []):
        t = q.get("text") or ""
        for seg in re.findall(r"[\u4e00-\u9fff]{2,6}", t):
            if seg not in QUESTION_STOP and not any(n and n in seg for n in names):
                vocab.add(seg)
    for k in ("products", "industry", "target_users"):
        v = (cfg.get("brand") or {}).get(k)
        for x in ([v] if isinstance(v, str) else (v or [])):
            if x and len(str(x)) >= 2:
                vocab.add(str(x))
    vocab |= set(ATTR_LEXICON)
    # 词表清洗：去掉「是/的/有」这类黏在词首尾的虚字，否则会出现「是贴牌」这种半截词
    def _clean(v: str) -> str:
        return re.sub(r"^[是的有了和与或在把被就还都]", "", re.sub(r"[是的了和与或]$", "", v))

    vocab = {_clean(v) for v in vocab}
    vocab = {v for v in vocab if 2 <= len(v) <= 8}

    brand_rows = [r for r in rows if (r.get("analysis") or {}).get("brand_mentioned")]
    other_rows = [r for r in rows if not (r.get("analysis") or {}).get("brand_mentioned")]
    if not brand_rows:
        return []

    def share(term, rs):
        n = sum(1 for r in rs if term in (r.get("answer") or ""))
        return n / len(rs) if rs else 0.0

    out = []
    for term in vocab:
        nb = sum(1 for r in brand_rows if term in (r.get("answer") or ""))
        if nb < 2:
            continue
        sb = nb / len(brand_rows)
        so = share(term, other_rows)
        lift = sb / max(so, 1 / max(len(other_rows), 1))
        out.append({"term": term, "brand_n": nb, "brand_share": round(sb, 3),
                    "other_share": round(so, 3), "lift": round(lift, 2)})
    out.sort(key=lambda x: (-x["lift"], -x["brand_n"]))
    return out[:top]


# 问题里的疑问/虚词，不该当成「被关联的词」
QUESTION_STOP = {"哪些", "哪个", "怎么", "如何", "什么", "为什", "多少", "是不", "有哪",
                 "推荐", "比较", "区别", "哪个好", "怎么选", "哪些品牌", "值得", "值不值",
                 "选择", "挑选", "求推荐", "多少钱", "好不好", "有没有", "可以", "需要"}


# 跨行业通用属性词：不猜行业，只放「任何品类都有人问」的那批
ATTR_LEXICON = (
    "价格", "报价", "多少钱", "性价比", "质量", "耐用", "售后", "保修", "服务",
    "交付", "工期", "安装", "定制", "尺寸", "环保", "认证", "标准", "专利",
    "工厂", "代工", "品牌", "口碑", "推荐", "对比", "区别", "优点", "缺点", "风险",
)

STOP2 = {"的是", "了很", "可以", "这个", "那个", "什么", "怎么", "比较", "建议", "如果",
         "但是", "而且", "因为", "所以", "不过", "还有", "一个", "没有", "就是", "需要",
         "进行", "通过", "以及", "或者", "不会", "不是", "这种", "那些", "这些", "的话"}

# ---------------------------------------------------------------- 内容预检

BLOCK_LIFT = {"定义": "+57.3%", "数字事实": "+61.6%", "对比": "+55.3%", "操作步骤": "+41.2%", "FAQ": "利于召回"}


def precheck(text: str) -> dict:
    """内容工作台的可被引用度预检——与 audit.py 同一套判据。"""
    import audit as A

    body = re.sub(r"<!--.*?-->", "", text, flags=re.S)
    wc = G.word_count(body)
    h2 = len(re.findall(r"^##\s|^<h2", body, re.M))
    blocks = {
        "定义": bool(A.RE_DEFINITION.search(body)),
        "数字事实": len(A.RE_NUMBER.findall(body)) >= 3,
        "对比": bool(A.RE_COMPARE.search(body)) or bool(re.search(r"^\|.*\|$", body, re.M)),
        "操作步骤": bool(A.RE_HOWTO.search(body)),
        "FAQ": bool(A.RE_FAQ.search(body)),
    }
    hits = sum(blocks.values())
    grade = ("A" if wc >= 1000 and h2 >= 6 and hits >= 5 else
             "B" if wc >= 800 and hits >= 4 else
             "C" if wc >= 400 and hits >= 2 else "D")
    checks = [{"t": f"「{k}」块", "ok": v, "lift": BLOCK_LIFT[k]} for k, v in blocks.items()]
    checks.insert(0, {"t": f"正文 {wc} 词（门槛 1000）", "ok": wc >= 1000, "lift": ""})
    checks.insert(1, {"t": f"H2 小节 {h2} 个（目标 ≥6）", "ok": h2 >= 6, "lift": ""})
    return {"grade": grade, "wc": wc, "h2": h2, "blocks": blocks, "checks": checks}

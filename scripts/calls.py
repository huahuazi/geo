"""调用概览：这一次到底调了谁、成了没成、花了多久。

为什么单独做：采样记录在 samples/*.jsonl、发布记录在 publish.json、任务在 .jobs/，
三份数据分散，界面上只能逐条翻样本库。要回答「哪些渠道真的被调用了」得跨三份聚合。

口径边界：
- 引擎调用只统计 samples 里的记录（含失败），不做成本估算（各家计价差异太大）；
- 发布渠道统计 publish.json 的记录数，state 按发布状态机（exported/draft/published/failed）；
- 任务统计读 .jobs/*.json，只作时间线参考，不代表调用次数。
"""

from __future__ import annotations

import glob
import json
from collections import Counter, defaultdict

import geolib as G
import sample as S


def _samples(slug: str, date: str = "") -> tuple[list[dict], list[str]]:
    d = G.project_dir(slug) / "samples"
    files = sorted(d.glob(f"{date or '2*'}.jsonl"))
    rows: list[dict] = []
    for f in files:
        rows.extend(G.read_jsonl(f))
    return rows, [f.name for f in files]


def _publish(slug: str) -> list[dict]:
    return G.read_json(slug and G.project_dir(slug) / "publish.json", []) or []


def _jobs(slug: str, limit: int = 6) -> list[dict]:
    out = []
    for f in glob.glob(str(G.ROOT / ".jobs" / "*.json")):
        try:
            d = json.loads(open(f, encoding="utf-8").read())
        except Exception:  # noqa: BLE001
            continue
        if d.get("slug") == slug:
            out.append(d)
    out.sort(key=lambda x: x.get("started_at") or "", reverse=True)
    return out[:limit]


def run(slug: str, date: str = "", quiet: bool = False) -> dict:
    # 先看有没有样本，再读配置：项目不存在时给一句人话，而不是 load_config 的 SystemExit
    rows, files = _samples(slug, date)
    if not rows and not files:
        return {"ok": False, "error": f"还没有采样记录（{slug}）"}
    cfg = G.load_config(slug)

    eng: dict[str, dict] = defaultdict(
        lambda: {"calls": 0, "ok": 0, "fail": 0, "search": 0, "ms": [], "errors": Counter()})
    for r in rows:
        a = eng[r.get("platform") or "?"]
        a["calls"] += 1
        if r.get("ok"):
            a["ok"] += 1
        else:
            a["fail"] += 1
            a["errors"][(r.get("error") or "未知错误")[:90]] += 1
        if r.get("search_enabled"):
            a["search"] += 1
        if r.get("elapsed_ms"):
            a["ms"].append(r["elapsed_ms"])

    engines = []
    for code, a in sorted(eng.items(), key=lambda kv: -kv[1]["calls"]):
        avg = round(sum(a["ms"]) / len(a["ms"]) / 1000, 1) if a["ms"] else None
        engines.append({
            "code": code, "calls": a["calls"], "ok": a["ok"], "fail": a["fail"],
            "search": a["search"], "avg_sec": avg,
            "label": S.PROVIDERS.get(code, {}).get("name", code),
            "reasoning": bool(S.reasoning_params(code)),
            "top_errors": [{"error": e, "n": n} for e, n in a["errors"].most_common(2)],
        })

    pub = _publish(slug)
    ch: dict[str, Counter] = defaultdict(Counter)
    for r in pub:
        ch[r.get("platform") or "?"][r.get("status") or ("published" if r.get("ok") else "failed")] += 1
    channels = [{"code": c, "calls": sum(st.values()), "states": dict(st)}
                for c, st in sorted(ch.items(), key=lambda kv: -sum(kv[1].values()))]

    total = len(rows)
    ok = sum(1 for r in rows if r.get("ok"))
    out = {
        "ok": True, "slug": slug, "brand": cfg.get("brand", {}).get("name", ""),
        "sample_files": files,
        "sample_calls": total, "sample_ok": ok, "sample_fail": total - ok,
        "pass_rate": round(ok / total, 3) if total else None,
        "reasoning_level": S.reasoning_level(),
        "reasoning_levels": list(S.REASONING_LEVELS),
        "engines": engines, "channels": channels, "jobs": _jobs(slug),
    }

    if quiet:
        return out

    G.info(f"\n{out['brand']} · 调用概览（{', '.join(files)}）")
    G.info(f"引擎调用 {total} 次，成功 {ok}，失败 {total - ok}，通过率 {out['pass_rate']}"
           f" · 推理档位 {out['reasoning_level']}")
    print(f"\n{'引擎':<18}{'调用':>5}{'成功':>5}{'失败':>5}{'联网':>5}{'平均':>8}")
    for e in engines:
        print(f"{e['code']:<18}{e['calls']:>5}{e['ok']:>5}{e['fail']:>5}{e['search']:>5}"
              f"{(str(e['avg_sec']) + 's') if e['avg_sec'] else '—':>8}")
        for x in e["top_errors"]:
            print(f"     └ {x['n']}× {x['error']}")

    if channels:
        print(f"\n发布渠道调用 {len(channels)} 个")
        for c in channels:
            states = "、".join(f"{k}×{v}" for k, v in c["states"].items())
            print(f"  {c['code']:<16}{c['calls']:>4} 次  {states}")
    else:
        print("\n发布渠道：还没有任何发布/导出记录")

    if out["jobs"]:
        print("\n最近任务")
        for j in out["jobs"]:
            print(f"  {(j.get('started_at') or '')[:16]}  {j.get('action'):<10}"
                  f"{j.get('status')}")
    print()
    return out

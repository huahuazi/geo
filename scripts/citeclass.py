"""引用来源分类：把 AI 引用的域名分成「自有 / 竞品 / 榜单 / 内容平台 / 社交 / 新闻 / 搜索 / 机构」。

为什么分类比总量有用：引用份额 12% 这个数字不告诉你该干什么；但「12% 里 9% 来自榜单站、
自有只占 1%」直接告诉你下一步该去上榜，而不是继续改官网。

分类依据是域名规则 + 项目配置（自有域名、竞品域名），顺序敏感：先判自有/竞品，再判平台类型。
"""

from __future__ import annotations

from urllib.parse import urlparse

# (类别, 域名后缀或子串) —— 顺序即优先级
RULES: list[tuple[str, tuple[str, ...]]] = [
    ("榜单站", ("maigoo.com", "chinapp.com", "cnpp.cn", "cnpp100.com", "phb123.com",
                "10pin.cn", "paihangbang", "brandrank", "topbiz")),
    ("社交内容", ("zhihu.com", "weibo.com", "xiaohongshu.com", "douban.com",
                 "bilibili.com", "juejin.cn", "csdn.net", "jianshu.com", "v2ex.com",
                 "tieba.baidu.com", "mp.weixin.qq.com", "xiaohongshu")),
    ("内容平台", ("qq.com", "toutiao.com", "iesdouyin.com", "baijiahao.baidu.com",
                 "sohu.com", "163.com", "sina.com.cn", "sina.cn", "ifeng.com",
                 "thepaper.cn", "36kr.com", "huxiu.com", "jiemian.com")),
    ("搜索", ("google.", "bing.com", "baidu.com", "sogou.com", "so.com",
             "sm.cn", "yandex.", "duckduckgo.com")),
    ("机构", (".gov.cn", ".edu.cn", ".org.cn", ".gov", ".edu", ".org",
             "who.int", "iso.org", "cnca.gov.cn")),
]


def host_of(url_or_host: str) -> str:
    s = (url_or_host or "").strip()
    if "://" in s:
        s = urlparse(s).netloc
    return s.lower().removeprefix("www.")


def classify(domain: str, own: str = "", competitors: list[str] | None = None) -> str:
    d = host_of(domain)
    if not d:
        return "其他"
    if own and (d == own or d.endswith("." + own)):
        return "自有"
    for c in competitors or []:
        c = host_of(c)
        if c and (d == c or d.endswith("." + c)):
            return "竞品"
    for label, pats in RULES:
        if any(p in d for p in pats):
            return label
    return "其他"


def share(domains: list[str], own: str = "", competitors: list[str] | None = None) -> dict:
    """返回 {类别: {n, share}}，share 按域名出现次数（不是去重域名数）。"""
    total = len([d for d in domains if d])
    out: dict[str, dict] = {}
    for d in domains:
        if not d:
            continue
        c = classify(d, own, competitors)
        out.setdefault(c, {"n": 0, "share": 0.0})["n"] += 1
    for c in out:
        out[c]["share"] = round(out[c]["n"] / total, 3) if total else 0.0
    return dict(sorted(out.items(), key=lambda kv: -kv[1]["n"]))

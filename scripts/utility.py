"""GEU（生成引擎效用）打分：答案对用户还有没有用。

为什么需要它：只考核「提及率」会退化成写垃圾话骗引用——堆品牌名、喊口号、不给任何
可执行信息，AI 照样会摘。AutoGEO（ICLR'26）把评价拆成 GEO 分（可见性）与 GEU 分
（效用）两个轴，这里实现的是 GEU 这一半。

设计取舍：
- **规则打分，不调模型**。可复现、零成本、可解释；换模型打分会让同一批样本每次不同，
  历史趋势就没法比了。
- 五个维度都对应「人类觉得有用」的具体特征，不是玄学：具体数据、可执行、边界、
  溯源、与问题的相关性。
- 明确标注这是启发式：它不是「真理分数」，只是把「纯罗列品牌」和「给了方法和数字」
  区分开的最低成本手段。
"""

from __future__ import annotations

import re

# 数字 + 单位（价格/规格/时长/比例），中英文混排都认
_NUM_UNIT = re.compile(
    r"\d+(?:\.\d+)?\s*(?:元|块|万|亿|%|％|天|年|个月|月|平(?:方)?米|平米|米|厘米|cm|mm|kg|克|g|L|升|℃|度|小时|分钟|次|人|家|款|项|倍)")
_NUM_ANY = re.compile(r"\d")
_STEP = re.compile(r"(?:^|\n)\s*(?:\d+[.、)]|第[一二三四五]步|步骤\s*\d|[-*•]\s)")
_ACTION = re.compile(r"先|然后|接着|最后|建议|可以|需要|检查|确认|对比|测量|核对|联系|询问|索要|签|留|拍|记录")
_BOUNDARY = re.compile(r"适合|不适合|取决于|注意|但是|不过|局限|风险|缺点|不建议|视.{0,6}而定")
_SOURCE = re.compile(r"https?://|来源[:：]|参考|据.{0,8}(?:统计|报告|数据)|根据.{0,8}(?:报告|数据|研究)")
_MARKETING = re.compile(r"最好|第一|领先|顶级|绝对|唯一|首屈一指|行业标杆|完美|极致|无敌")
_URL = re.compile(r"https?://\S+")

STOP = set("的了和与或是在有对为你我他这那什么怎哪些哪个如何多少")


def _cjk_bigrams(text: str) -> set[str]:
    """中文没有空格分词，用 2-gram 近似「词重叠」，不引入分词依赖。"""
    s = re.sub(r"[^\u4e00-\u9fffA-Za-z0-9]", "", text or "")
    return {s[i:i + 2] for i in range(len(s) - 1)} if len(s) > 1 else set()


def score(answer: str, question: str = "") -> dict:
    """返回 {score: 0-100, band, dims, flags}。分数越高=对读者越有用。"""
    a = (answer or "").strip()
    if not a:
        return {"score": 0, "band": "低", "dims": {}, "flags": ["空答案"]}

    dims: dict[str, int] = {}
    flags: list[str] = []

    # 1. 具体性 25：带单位的数字比裸数字有价值（"2000 元/平米" vs "很多钱"）
    units = len(_NUM_UNIT.findall(a))
    nums = len(_NUM_ANY.findall(a))
    dims["具体数据"] = min(25, units * 6 + min(nums, 6))

    # 2. 可执行 25：步骤结构 + 动作动词
    steps = len(_STEP.findall(a))
    acts = len(set(_ACTION.findall(a)))
    dims["可执行"] = min(25, steps * 7 + acts * 3)

    # 3. 边界 15：说清「不适合谁」的内容可信度显著更高（见 content-patterns.md）
    dims["边界"] = 15 if _BOUNDARY.search(a) else 0

    # 4. 溯源 15：有链接或明确的来源指称
    dims["溯源"] = 15 if (_URL.search(a) or _SOURCE.search(a)) else 6 if "说" in a else 0

    # 5. 相关性 20：答案与问题的字面重合（近似「有没有答到点上」）
    if question:
        qa, aa = _cjk_bigrams(question), _cjk_bigrams(a)
        overlap = len(qa & aa) / len(qa) if qa else 0
        dims["相关"] = min(20, round(overlap * 20))
    else:
        dims["相关"] = 10

    total = sum(dims.values())

    # 惩罚 1：只罗列品牌，不给任何数字或方法 —— AI 引用它对你没商业价值
    brands_like = len(re.findall(r"[A-Za-z\u4e00-\u9fff]{1,10}(?:品牌|家居|公司|科技|集团)", a))
    if brands_like >= 3 and units == 0 and steps == 0:
        total -= 15
        flags.append("只是罗列品牌")

    # 惩罚 2：营销形容词堆砌
    if len(_MARKETING.findall(a)) >= 3:
        total -= 10
        flags.append("营销词堆砌")

    # 惩罚 3：过短的答案信息量天然不足，封顶 40
    if len(a) < 80:
        total = min(total, 40)
        flags.append("答案过短")

    total = max(0, min(100, total))
    band = "高" if total >= 65 else "中" if total >= 40 else "低"
    return {"score": total, "band": band, "dims": dims, "flags": flags}


def aggregate(rows: list[dict]) -> dict:
    """对一批样本求平均 GEU，并统计低分占比。rows 需含 answer/question。"""
    vals, low = [], 0
    for r in rows:
        s = score(r.get("answer") or "", r.get("question") or "")["score"]
        vals.append(s)
        if s < 40:
            low += 1
    if not vals:
        return {"avg": None, "n": 0, "low_share": None}
    return {"avg": round(sum(vals) / len(vals), 1), "n": len(vals),
            "low_share": round(low / len(vals), 3)}

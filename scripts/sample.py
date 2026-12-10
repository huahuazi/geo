"""AI 答案采样：把问题库打到各个引擎上，量化「品牌在 AI 答案里的可见性」。

三种采样模式，证据等级从高到低：
  api      有 API 的引擎直接跑（DeepSeek / 千问 / Kimi / 任意 OpenAI 兼容端点）
  browser  网页端/App 端由 Claude 用浏览器工具逐条采，结果 import 回来
  manual   导出问题清单，人工粘贴答案后 import

重要口径：API 结果 ≠ 网页端结果。同一产品 Web 与 App 的信源集合都有系统性差异
（CN-GEO 论文结论），所以每个平台+终端单独记录，绝不混算。

产物：work/<slug>/samples/<日期>.jsonl + work/<slug>/metrics/<日期>.json
"""

from __future__ import annotations

import json
import os
import re
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from urllib.parse import urlparse

import requests

import geolib as G

# 平台注册表：code -> 配置。market 决定这个平台该问哪一套问题库。
# 观测集合（2026-07 定）：国内 = 智谱GLM/豆包/DeepSeek/Kimi/MiniMax/纳米AI/百度AI；
# 海外 = Gemini/ChatGPT/Claude/Grok/Perplexity。纳米AI、百度AI 无公开 API，走人工采样。
PROVIDERS = {
    # ---------------- 国内 ----------------
    "glm": {
        "name": "智谱GLM", "market": "cn",
        "base": "https://open.bigmodel.cn/api/paas/v4",
        # 采样默认用各家的轻量档：测的是「模型认不认识这个品牌」，不是推理质量，口径一致优先。
        "model": "glm-4-flash",
        "model_env": "GLM_MODEL",
        "key_env": "ZHIPUAI_API_KEY",
        "search": False,
        "note": "OpenAI 兼容端点，不联网；智谱清言网页版联网行为需人工采",
    },
    "doubao": {
        # 火山方舟。联网要在控制台开通「内容插件」（console.volcengine.com/common-buy/CC_content_plugin）。
        # 没开通时自动降级成不联网采样，不会中断整期。
        # 模型 ID 会随版本下线：doubao-seed-1-6-250615 在 2026-12 已 404，
        # 现行对话档是 doubao-seed-2-1-lite-260915（另需在控制台「开通管理」里开通该模型）。
        "name": "豆包(方舟API)", "market": "cn",
        "protocol": "ark",
        "base": "https://ark.cn-beijing.volces.com/api/v3",
        "model": "doubao-seed-2-1-lite-260915",
        "model_env": "ARK_MODEL",
        "key_env": "ARK_API_KEY",
        "search": True,
        "note": "开通内容插件后走 responses+web_search 并返回引用；否则退回参数化知识采样",
    },
    "deepseek": {
        # 2026-09 起 deepseek-v4-flash 只是兼容路由，官方推荐名是 deepseek-flash；
        # 两者指向同一模型（V4.1 Flash），改默认名不影响历史口径。
        "name": "DeepSeek", "market": "cn",
        "base": "https://api.deepseek.com/v1",
        "model": "deepseek-flash",
        "model_env": "DEEPSEEK_MODEL",
        "key_env": "DEEPSEEK_API_KEY",
        "search": False,
        "note": "官方 API 不联网，测的是模型参数化知识里的品牌认知",
    },
    "deepseek_search": {
        # 2026-10-17 DeepSeek 开放 Search/Fetch API。chat/completions 的 tools 只支持
        # function 类型、没有服务端 web_search，所以联网问答要自己走两段：
        #   /v1/tools/search 检索 → 结果拼进上下文 → /v1/chat/completions 生成。
        # 这是「可复现的检索问答管道」，与 DeepSeek 网页版联网不完全等价，
        # 所以单列一个平台代码，绝不和 deepseek 的参数化知识样本混算。
        "name": "DeepSeek(联网检索)", "market": "cn",
        "protocol": "deepseek_search",
        "base": "https://api.deepseek.com/v1",
        "model": "deepseek-flash",
        "model_env": "DEEPSEEK_MODEL",
        "key_env": "DEEPSEEK_API_KEY",
        "shares_key_with": "deepseek",
        "search": True,
        "note": "Search API 检索 + chat 生成，引用取自检索结果；检索失败自动降级为不联网并标记",
    },
    "kimi": {
        "name": "Kimi", "market": "cn",
        "base": "https://api.moonshot.cn/v1",
        "model": "kimi-k2-0905-preview",
        "model_env": "MOONSHOT_MODEL",
        "key_env": "MOONSHOT_API_KEY",
        "search": False,
        # 推理档模型（如 kimi-k3.1-pro）只接受 temperature=1，
        # 传 0.7 会被 400 拒掉：invalid temperature: only 1 is allowed。
        # 统一钉成 1，避免换模型后整批样本全废（2026-12 实测踩过：21/21 失败）。
        "extra": {"temperature": 1},
        "note": "默认不联网；温度固定 1（该系列只接受 1）",
    },
    "minimax": {
        "name": "MiniMax", "market": "cn",
        "base": "https://api.minimaxi.com/v1",
        "model": "MiniMax-M2",
        "model_env": "MINIMAX_MODEL",
        "key_env": "MINIMAX_API_KEY",
        "search": False,
        "note": "OpenAI 兼容端点，不联网；海螺 AI 网页版需人工采",
    },
    # ---------------- 海外 ----------------
    "gemini": {
        "name": "Gemini", "market": "global",
        "base": "https://generativelanguage.googleapis.com/v1beta/openai",
        "model": "gemini-2.5-flash",
        "model_env": "GEMINI_MODEL",
        "key_env": "GEMINI_API_KEY",
        "search": False,
        "note": "OpenAI 兼容端点不带 grounding；Google AI Overview 要在网页端采",
    },
    "openai": {
        "name": "OpenAI(ChatGPT)", "market": "global",
        "base": os.environ.get("OPENAI_BASE_URL", "https://api.openai.com/v1"),
        "model": "gpt-4o-mini",
        "model_env": "OPENAI_MODEL",
        "key_env": "OPENAI_API_KEY",
        "search": False,
        "note": "Chat Completions 默认不联网；ChatGPT 网页版的搜索行为要另外采",
    },
    "claude": {
        # Anthropic 原生 Messages API：响应是 content 块列表，不是 OpenAI 的 choices，走专用协议。
        "name": "Claude", "market": "global",
        "protocol": "anthropic",
        "base": "https://api.anthropic.com/v1",
        "model": "claude-sonnet-5",
        "model_env": "ANTHROPIC_MODEL",
        "key_env": "ANTHROPIC_API_KEY",
        "search": False,
        "note": "API 不联网；Claude 网页版（开 Web Search）需人工采",
    },
    "openrouter": {
        "name": "OpenRouter", "market": "global",
        "base": "https://openrouter.ai/api/v1",
        "model": "openai/gpt-4o-mini",
        "model_env": "OPENROUTER_MODEL",
        "key_env": "OPENROUTER_API_KEY",
        "search": False,
        "note": "一个 Key 调多家模型；模型 ID 用 provider/model 形式",
    },
    "grok": {
        "name": "Grok", "market": "global",
        "base": "https://api.x.ai/v1",
        "model": "grok-3-mini",
        "model_env": "GROK_MODEL",
        "key_env": "XAI_API_KEY",
        "search": False,
        "note": "xAI API，不联网；X 内嵌的 Grok 联网行为需在网页端采",
    },
    "perplexity": {
        "name": "Perplexity", "market": "global",
        "base": "https://api.perplexity.ai",
        "model": "sonar",
        "model_env": "PERPLEXITY_MODEL",
        "key_env": "PERPLEXITY_API_KEY",
        "search": True,
        "note": "原生联网并返回 citations，海外采样里证据质量最好的一个",
    },
}

# 没有公开联网问答 API 的平台，只能浏览器/人工采
MANUAL_ONLY = {
    "nano_ai": ("纳米AI搜索（360）", "cn"),
    "baidu": ("百度 AI 搜索", "cn"),
    "doubao_app": ("豆包 App / 网页版（与方舟 API 结果不同，需分开采）", "cn"),
    "chatgpt": ("ChatGPT 网页版（开 Search）", "global"),
    "claude_web": ("Claude 网页版（开 Web Search）", "global"),
    "google_aio": ("Google AI Overviews（搜索页顶部 AI 摘要，无则记「未触发」）", "global"),
    "metaso": ("秘塔AI搜索（引用为角标非链接，答案可采、引用常为 0 条）", "cn"),
}

# 买家意图分组：手动周检只查这几组就够了——商业价值最高、也最能反映「AI 推荐了谁」
BUYER_GROUPS = {"价格", "推荐", "比较", "替代"}


def market_of(platform: str) -> str:
    if platform in PROVIDERS:
        return PROVIDERS[platform]["market"]
    if platform in MANUAL_ONLY:
        return MANUAL_ONLY[platform][1]
    # 未识别的平台代码（多半是笔误）：绝不默认并入国内，标记 unknown 不进任何市场统计
    G.info(f"未识别的平台代码 {platform!r}，市场标记为 unknown（不进国内/海外统计）")
    return "unknown"


def label_of(platform: str) -> str:
    if platform in PROVIDERS:
        return PROVIDERS[platform]["name"]
    if platform in MANUAL_ONLY:
        return MANUAL_ONLY[platform][0]
    return platform


def questions_for(cfg: dict, platform: str) -> list[dict]:
    """问题按市场路由：中文问题不打海外平台，英文问题不打国内平台。

    问题没写 market 的，按项目 market 处理；项目是 both 时视为通用问题，两边都问。
    """
    m = market_of(platform)
    out = []
    for q in cfg.get("questions", []):
        qm = q.get("market") or cfg.get("market", "cn")
        if qm in ("both", m):
            out.append(q)
    return out


def _base(p: dict) -> str:
    """允许用 <平台>_BASE_URL 覆盖接入点，接自建代理或 OpenAI 兼容网关。
    例：ARK_BASE_URL=https://my-gateway/v1（对应 ARK_API_KEY）。"""
    env = (p.get("key_env") or "").replace("_API_KEY", "") + "_BASE_URL"
    return (os.environ.get(env) or p["base"]).rstrip("/")


def _p_model(p: dict) -> str:
    """调用时解析模型：环境变量覆盖优先，否则用注册表默认。

    必须在调用时而不是 import 时解析——界面改完模型要立即生效，
    清掉覆盖也要能回落到出厂默认。"""
    menv = p.get("model_env")
    return (os.environ.get(menv) if menv else None) or p["model"]


def model_for(platform: str) -> str:
    return _p_model(PROVIDERS[platform])


def available(platform: str) -> bool:
    """配了 Key 就算「已配置」——界面用它显示状态，不代表能跑通。"""
    p = PROVIDERS.get(platform)
    return bool(p and os.environ.get(p["key_env"]))


# 进程内记住「调用时被平台明确拒绝」的引擎（401/402/余额不足）。
# 只配了 Key 不代表能干活：余额为 0 时如果还按配置盲目派活，整期会全刷 402，
# 而用户看到的只是一堆失败样本。记住它，让 pick_llm 和采样自动绕开。
_UNUSABLE: dict[str, str] = {}


def usable(platform: str) -> bool:
    """真的能干活：配了 Key，且本轮还没被平台以鉴权/余额理由拒绝过。"""
    p = PROVIDERS.get(platform)
    return bool(p and os.environ.get(p["key_env"]) and platform not in _UNUSABLE)


def _note_failure(platform: str, error: str | None):
    e = (error or "").lower()
    # 只有「这个引擎这一轮注定跑不通」的原因才拉黑：鉴权、余额、欠费、模型没开通。
    # 5xx / 超时 / 429 限流属于临时故障，不该被记成永久不可用。
    fatal = ("401" in e or "402" in e
             or "insufficient balance" in e or "insufficient_balance" in e
             or "suspended" in e or "modelnotopen" in e or "not activated" in e
             or "invalidendpointormodel" in e
             or "余额不足" in e or "令牌已过期" in e)
    if fatal and platform in PROVIDERS:
        _UNUSABLE[platform] = (error or "")[:160]
        G.info(f"{platform} 不可用（{(error or '')[:70]}），本轮自动跳过")


def reset_unusable():
    """新一轮开始时清空——用户可能刚充完值，别让上一次的结论卡死这一次。"""
    _UNUSABLE.clear()


# 所有「挑一个可用 LLM 干活」的模块（bootstrap/expand/generate）共用这一条候选链，
# 避免各写一份后悄悄漂移。顺序：便宜的国内引擎优先。
LLM_PREFS = ("deepseek", "glm", "doubao", "openai", "gemini")

# ---------------------------------------------------------------- 推理档位
# 采样测的是「模型认不认识这个品牌」，不是推理质量。思考模式默认关：
# 同一题从 14s 降到 3s，答案也不会变长。要开就在设置里改，四个档位全局生效。
REASONING_LEVELS = ("off", "low", "high", "max")
# 只对「官方文档写明支持推理档位」的引擎下参数；没写的不猜——
# 猜错就是整批 400（kimi 的 temperature 已经教过一次）。
REASONING_FAMILY = {
    "deepseek": "deepseek",
    "deepseek_search": "deepseek",
}


def reasoning_level() -> str:
    v = (os.environ.get("GEOLOOK_REASONING") or "off").strip().lower()
    return v if v in REASONING_LEVELS else "off"


def reasoning_params(platform: str) -> dict:
    """把全局档位翻译成该引擎的参数。不支持的引擎返回空 dict（保持出厂行为）。"""
    fam = REASONING_FAMILY.get(platform)
    lvl = reasoning_level()
    if fam == "deepseek":
        if lvl == "off":
            return {"thinking": {"type": "disabled"}}
        return {"thinking": {"type": "enabled"}, "reasoning_effort": lvl}
    return {}


def pick_llm(prefer: str | None = None):
    """挑一个「真能干活」的平台。顺序：便宜的国内引擎优先。

    先找 usable 的；全都不可用（余额/鉴权被拒）但确实配了 Key 时，退回配了 Key 的，
    让调用方拿到平台的真实报错，而不是一个含糊的 None。
    """
    cands = [prefer] if prefer else list(LLM_PREFS)
    for c in cands:
        if c and usable(c):
            return c
    return next((c for c in cands if c and available(c)), None)


def ask_ark(p: dict, key: str, question: str, timeout: int) -> dict:
    """火山方舟。优先用 Responses API + web_search；账号没开通内容插件就降级成普通对话。"""
    H = {"Authorization": f"Bearer {key}", "Content-Type": "application/json"}
    try:
        r = requests.post(f"{_base(p)}/responses", headers=H,
                          json={"model": _p_model(p), "input": question,
                                "tools": [{"type": "web_search"}]}, timeout=timeout)
        if r.status_code == 200:
            d = r.json()
            answer, refs = "", []
            for item in d.get("output") or []:
                for c in item.get("content") or []:
                    if c.get("type") in ("output_text", "text"):
                        answer += c.get("text", "")
                    for ann in c.get("annotations") or []:
                        if ann.get("url"):
                            refs.append({"url": ann["url"], "title": ann.get("title", "")})
                for res in item.get("results") or []:
                    if isinstance(res, dict) and res.get("url"):
                        refs.append({"url": res["url"], "title": res.get("title", "")})
            if answer:
                seen = set()
                refs = [c for c in refs if not (c["url"] in seen or seen.add(c["url"]))]
                return {"ok": True, "answer": answer, "citations": refs,
                        "raw_model": _p_model(p), "searched": True}
        elif "ToolNotOpen" not in r.text:
            return {"ok": False, "answer": "", "error": f"HTTP {r.status_code}: {r.text[:300]}"}
    except Exception:  # noqa: BLE001
        pass  # 降级重试

    try:  # 降级：不联网的普通对话
        r = requests.post(f"{_base(p)}/chat/completions", headers=H,
                          json={"model": _p_model(p),
                                "messages": [{"role": "user", "content": question}]}, timeout=timeout)
        if r.status_code != 200:
            return {"ok": False, "answer": "", "error": f"HTTP {r.status_code}: {r.text[:300]}"}
        d = r.json()
        return {"ok": True, "answer": d["choices"][0]["message"].get("content") or "",
                "citations": [], "raw_model": _p_model(p), "searched": False}
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "answer": "", "error": f"{type(e).__name__}: {e}"}


def ask_anthropic(p: dict, key: str, question: str, timeout: int) -> dict:
    """Anthropic 原生 Messages API：响应是 content 块列表；安全分类器拒答走 stop_reason。"""
    delays = (1, 3)
    for attempt in range(len(delays) + 1):
        try:
            r = requests.post(
                f"{_base(p)}/messages",
                headers={"x-api-key": key, "anthropic-version": "2023-06-01",
                         "content-type": "application/json"},
                # max_tokens 4096：品牌认知问答的自然长度以内，同时护住 120s 请求超时
                json={"model": _p_model(p), "max_tokens": 4096,
                      "messages": [{"role": "user", "content": question}]},
                timeout=timeout,
            )
            if r.status_code != 200:
                if (r.status_code == 429 or r.status_code >= 500) and attempt < len(delays):
                    time.sleep(delays[attempt])
                    continue
                return {"ok": False, "answer": "", "error": f"HTTP {r.status_code}: {r.text[:300]}"}
            d = r.json()
            if d.get("stop_reason") == "refusal":
                return {"ok": False, "answer": "", "error": "安全分类器拒答（stop_reason=refusal）"}
            answer = "".join(b.get("text", "") for b in d.get("content", [])
                             if b.get("type") == "text")
            return {"ok": True, "answer": answer, "citations": [],
                    "raw_model": d.get("model", _p_model(p))}
        except requests.exceptions.Timeout as e:
            if attempt < len(delays):
                time.sleep(delays[attempt])
                continue
            return {"ok": False, "answer": "", "error": f"{type(e).__name__}: {e}"}
        except Exception as e:  # noqa: BLE001
            return {"ok": False, "answer": "", "error": f"{type(e).__name__}: {e}"}


def ask_plain(p: dict, key: str, question: str, timeout: int,
              temperature: float = 0.7, reasoning: dict | None = None) -> dict:
    """OpenAI 兼容的 /chat/completions 单答（不联网）。检索失败时也用它降级。"""
    body = {
        "model": _p_model(p),
        "messages": [{"role": "user", "content": question}],
        "temperature": temperature,
    }
    body.update(p.get("extra", {}))
    body.update(reasoning or {})
    delays = (1, 3)  # 超时/429/5xx 指数退避重试 2 次；其他错误（4xx 等）不重试
    for attempt in range(len(delays) + 1):
        try:
            r = requests.post(
                f"{_base(p)}/chat/completions",
                headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
                json=body,
                timeout=timeout,
            )
            if r.status_code != 200:
                err = {"ok": False, "answer": "", "error": f"HTTP {r.status_code}: {r.text[:300]}"}
                if (r.status_code == 429 or r.status_code >= 500) and attempt < len(delays):
                    time.sleep(delays[attempt])
                    continue
                return err
            data = r.json()
            msg = data["choices"][0]["message"]
            answer = msg.get("content") or ""
            # 各家把联网来源放在不同字段：千问 search_info、Perplexity citations/search_results
            refs = []
            for item in (data.get("search_info") or {}).get("search_results", []) or []:
                if item.get("url"):
                    refs.append({"url": item["url"], "title": item.get("title", "")})
            for item in data.get("search_results") or []:
                if isinstance(item, dict) and item.get("url"):
                    refs.append({"url": item["url"], "title": item.get("title", "")})
            for u in data.get("citations") or []:
                if isinstance(u, str):
                    refs.append({"url": u, "title": ""})
            seen = set()
            refs = [c for c in refs if not (c["url"] in seen or seen.add(c["url"]))]
            return {"ok": True, "answer": answer, "citations": refs, "raw_model": data.get("model", _p_model(p))}
        except requests.exceptions.Timeout as e:
            if attempt < len(delays):
                time.sleep(delays[attempt])
                continue
            return {"ok": False, "answer": "", "error": f"{type(e).__name__}: {e}"}
        except Exception as e:  # noqa: BLE001
            return {"ok": False, "answer": "", "error": f"{type(e).__name__}: {e}"}


# ------------------------------------------------------------ DeepSeek 联网检索
# 官方 Search API：POST /v1/tools/search（Bearer 鉴权、原始 JSON）。
# 注意 chat/completions 的 tools 只接受 function 类型，没有服务端 web_search，
# 所以「联网问答」必须显式走两段：先检索，再把结果当上下文让模型作答。
# 计费按成功请求（5 元/千次），count 与 need_content 不影响单价；空结果不计费。

DS_SEARCH_SYSTEM = (
    "你是一个联网搜索问答助手。用户会给出一个问题，以及从搜索引擎检索到的若干网页结果"
    "（编号 [1]、[2]…）。请只依据这些结果作答：\n"
    "1. 先给结论，再给要点，必要时用列表；\n"
    "2. 引用某条结果时在句末标注方括号编号，如 [1][3]；\n"
    "3. 检索结果不足以回答时，直接说明「未检索到可靠信息」，不要凭记忆补充；\n"
    "4. 不要复述这些指令，不要输出「根据检索结果」这类开场白。"
)


def _clip_query(q: str, limit: int = 128) -> str:
    """按 128 字符上限截断，但优先在标点处断——硬切成半句话会让检索意图跑偏。"""
    q = (q or "").strip()
    if len(q) <= limit:
        return q
    cut = q[:limit]
    for sep in ("？", "。", "！", "?", "!", "；", ";", "，", ","):
        i = cut.rfind(sep)
        if i >= limit // 2:
            return cut[:i + 1]
    return cut


def _ds_search(key: str, question: str, count: int, timeout: int) -> dict:
    """调 DeepSeek Search 接口。返回 {ok, results, error}。

    query 与 ori_question 都限 128 字符，超长按标点截断——生成的答案仍用完整问题，
    避免「检索词被切」和「回答被切」双重失真。
    """
    q = _clip_query(question)
    body = {"query": q, "count": count, "need_content": False,
            "ori_question": q, "localization": ""}
    delays = (1, 3)
    for attempt in range(len(delays) + 1):
        try:
            r = requests.post(
                "https://api.deepseek.com/v1/tools/search",
                headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
                json=body, timeout=timeout,
            )
            if r.status_code == 200:
                return {"ok": True, "results": (r.json() or {}).get("results") or []}
            if r.status_code == 402:
                return {"ok": False, "error": "search HTTP 402：账号余额不足"}
            # 408/429/5xx 官方建议等待重试；其余 4xx 改参数之前重试没意义
            if (r.status_code in (408, 429) or r.status_code >= 500) and attempt < len(delays):
                time.sleep(delays[attempt])
                continue
            return {"ok": False, "error": f"search HTTP {r.status_code}: {r.text[:200]}"}
        except requests.exceptions.Timeout as e:
            if attempt < len(delays):
                time.sleep(delays[attempt])
                continue
            return {"ok": False, "error": f"search {type(e).__name__}: {e}"}
        except Exception as e:  # noqa: BLE001
            return {"ok": False, "error": f"search {type(e).__name__}: {e}"}


def ask_deepseek_search(p: dict, key: str, question: str, timeout: int) -> dict:
    """检索 → 拼上下文 → 生成。任何一步失败都降级为不联网单答，并如实标记。

    降级不是「悄悄换个口径」：searched=False + search_degraded=True 会写进样本，
    「引擎表现」页按 search_enabled 分开统计，降级样本一眼可见。
    """
    try:
        count = max(1, min(50, int(os.environ.get("DEEPSEEK_SEARCH_COUNT") or 8)))
    except ValueError:
        count = 8

    sr = _ds_search(key, question, count, timeout)
    results = sr.get("results") or []
    if not sr["ok"] or not results:
        res = ask_plain(p, key, question, timeout,
                        reasoning=reasoning_params("deepseek_search"))
        res["searched"] = False
        res["search_degraded"] = True
        res["search_error"] = sr.get("error") or "检索结果为空"
        return res

    blocks = []
    for i, it in enumerate(results, 1):
        summary = (it.get("summary") or it.get("snippet") or "").strip()
        blocks.append(f"[{i}] {it.get('title', '').strip()}\nURL: {it.get('url', '')}\n{summary}")
    messages = [
        {"role": "system", "content": DS_SEARCH_SYSTEM},
        {"role": "user", "content": f"问题：{question}\n\n检索结果：\n" + "\n\n".join(blocks)},
    ]
    # 采样要的是「普通用户看到的回答」，不是推理轨迹：档位由设置里的推理档位决定，
    # 默认 off（省略 thinking 时官方默认开思考，单题可能拖到 90s 且输出被思维链占满）。
    body = {"model": _p_model(p), "messages": messages, "temperature": 0.7}
    body.update(reasoning_params("deepseek_search"))
    delays = (1, 3)
    for attempt in range(len(delays) + 1):
        try:
            r = requests.post(
                f"{_base(p)}/chat/completions",
                headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
                json=body, timeout=timeout,
            )
            if r.status_code != 200:
                if (r.status_code == 429 or r.status_code >= 500) and attempt < len(delays):
                    time.sleep(delays[attempt])
                    continue
                return {"ok": False, "answer": "",
                        "error": f"HTTP {r.status_code}: {r.text[:300]}",
                        "citations": [{"url": it.get("url", ""), "title": it.get("title", "")}
                                      for it in results if it.get("url")],
                        "searched": True}
            data = r.json()
            answer = (data["choices"][0]["message"].get("content") or "")
            refs, seen = [], set()
            for it in results:
                u = it.get("url", "")
                if u and u not in seen:
                    seen.add(u)
                    refs.append({"url": u, "title": it.get("title", "")})
            scores = [it.get("rerank_score") or 0 for it in results]
            return {
                "ok": True, "answer": answer, "citations": refs,
                "raw_model": data.get("model", _p_model(p)), "searched": True,
                "search_meta": {
                    "count": len(results),
                    "top_score": max(scores) if scores else 0,
                    "avg_score": round(sum(scores) / len(scores), 2) if scores else 0,
                    "authority3plus": sum(1 for it in results if (it.get("authority") or 0) >= 3),
                },
            }
        except requests.exceptions.Timeout as e:
            if attempt < len(delays):
                time.sleep(delays[attempt])
                continue
            return {"ok": False, "answer": "", "error": f"{type(e).__name__}: {e}",
                    "searched": True}
        except Exception as e:  # noqa: BLE001
            return {"ok": False, "answer": "", "error": f"{type(e).__name__}: {e}",
                    "searched": True}


def ask(platform: str, question: str, timeout: int = 120) -> dict:
    p = PROVIDERS[platform]
    key = os.environ.get(p["key_env"])
    if not key:
        return {"ok": False, "answer": "", "error": f"缺少环境变量 {p['key_env']}"}
    proto = p.get("protocol")
    if proto == "ark":
        res = ask_ark(p, key, question, timeout)
    elif proto == "anthropic":
        res = ask_anthropic(p, key, question, timeout)
    elif proto == "deepseek_search":
        res = ask_deepseek_search(p, key, question, timeout)
    else:
        res = ask_plain(p, key, question, timeout, reasoning=reasoning_params(platform))
    if not res.get("ok"):
        _note_failure(platform, res.get("error"))
    return res


# ------------------------------------------------------------ 答案解析

URL_RE = re.compile(r"https?://[^\s\)\]\"'，。；]+")


def entities_of(cfg: dict) -> tuple[list[str], dict[str, list[str]]]:
    """返回 (全部候选实体名, {规范名: 别名列表})"""
    alias = {}
    b = cfg["brand"]
    alias[b["name"]] = [b["name"]] + list(b.get("aliases", []) or [])
    for c in cfg.get("competitors", []) or []:
        alias[c["name"]] = [c["name"]] + list(c.get("aliases", []) or [])
    return list(alias.keys()), alias


_LATIN = re.compile(r"[A-Za-z0-9]")
_NEG_RE = re.compile(r"不是|并非|不属于|不同于|not |isn't|aren't", re.IGNORECASE)
_SENT_END = "。！？!?\n"

# 负面语境线索：只在品牌名附近窗口内找，命中≠负面定性，只标「疑似负面」进人工复核。
# 词表故意保守——误报会浪费复核时间，漏报还有样本回放兜底。
NEG_CUES = re.compile(
    r"不推荐|避雷|缺点|劣势|投诉|差评|跑路|骗局|割韭菜|不靠谱|慎用|翻车|已倒闭|停止运营|维权|退款难"
    r"|not recommended|avoid|scam|complaints?|lawsuit|shut ?down|worse than|downsides?",
    re.IGNORECASE)


def _alias_spans(text: str, alias: str) -> list[tuple[int, int]]:
    """别名命中区间。

    边界策略（权衡）：跨文种相邻（CJK↔拉丁）是天然分词边界，不算词延续；
    只有「拉丁接拉丁」才是真延续。所以：
    - 别名的拉丁侧边缘加 lookaround 排除 [A-Za-z0-9]，防 "AIGC" 命中 "AIGCLINK"；
      CJK 侧边缘不查——「推荐AIGC」「AIGCLINK定制家很好用」都是正常命中。
    - 纯 CJK 别名保持子串匹配：中文没有空格分词，右侧是 CJK 不代表另一个词。
      残留风险：「定制家居」里的「定制家」仍会命中——靠否定语境检查挡住
      「不是定制家居」这类，其余靠 needs_review 人工兜底。
    """
    left = r"(?<![A-Za-z0-9])" if _LATIN.match(alias[0]) else ""
    right = r"(?![A-Za-z0-9])" if _LATIN.match(alias[-1]) else ""
    if left or right:
        return [m.span() for m in re.finditer(left + re.escape(alias) + right, text, re.IGNORECASE)]
    return [m.span() for m in re.finditer(re.escape(alias), text)]


def _sentence_at(text: str, pos: int) -> str:
    start = max([text.rfind(c, 0, pos) for c in _SENT_END] + [-1]) + 1
    ends = [text.find(c, pos) + 1 for c in _SENT_END if text.find(c, pos) != -1]
    return text[start:min(ends) if ends else len(text)]


def _entity_hit(text: str, aliases: list[str]) -> tuple[int, bool]:
    """返回 (首个有效命中位置, 是否有命中因否定语境被丢弃待人工确认)。"""
    hits = sorted((s, e) for a in aliases if a for s, e in _alias_spans(text, a))
    valid, negated = [], False
    for s, e in hits:
        if _NEG_RE.search(_sentence_at(text, s)):
            negated = True  # 「不是 X」里的命中不算提及，但要人工确认
        else:
            valid.append(s)
    return (min(valid) if valid else -1), negated


def first_pos(text: str, names: list[str]) -> int:
    return _entity_hit(text, names)[0]


def brand_in_question(question: str, cfg: dict) -> bool:
    """问题本身是否点名了品牌。

    点名了的话，答案必然复述品牌名，「提及率」会变成 100% 的假阳性。
    这类问题要单独归到品牌认知，不能混进可见性指标。
    """
    b = cfg["brand"]
    names = [b["name"]] + list(b.get("aliases", []) or [])
    host = urlparse(b.get("site", "")).netloc.lower().removeprefix("www.")
    if host and host in question.lower():
        return True
    return any(n and n.lower() in question.lower() for n in names)


def analyze_answer(answer: str, cfg: dict, citations: list | None = None) -> dict:
    brand = cfg["brand"]["name"]
    names, alias = entities_of(cfg)
    positions, needs_review = {}, False
    for n in names:
        pos, negated = _entity_hit(answer, alias[n])
        positions[n] = pos
        needs_review = needs_review or negated
    present = {n: p >= 0 for n, p in positions.items()}
    ordered = [n for n, p in sorted(positions.items(), key=lambda x: x[1]) if p >= 0]

    # 引用来源（引擎明确给的）与答案内顺嘴提到的 URL 必须分开：
    # 前者是「引擎信任了这个页面」，后者可能只是模型随口写出来的，商业价值差一个量级。
    inline_urls = [u for u in URL_RE.findall(answer)]
    provider_urls = [c["url"] for c in (citations or []) if c.get("url")]

    def _hosts(urls):
        out = []
        for u in urls:
            try:
                h = urlparse(u).netloc.lower().removeprefix("www.")
                if h:
                    out.append(h)
            except Exception:  # noqa: BLE001
                pass
        return out

    domains_provider = _hosts(provider_urls)
    domains_inline = _hosts(inline_urls)
    domains = domains_provider + domains_inline

    # 无自有网站：官网引用率不适用（None），不能算成 0
    own = urlparse(cfg["brand"]["site"]).netloc.lower().removeprefix("www.") if G.has_site(cfg) else ""

    # 疑似负面：品牌每个命中点前 80 / 后 160 字符窗口内的负面线索词
    neg = set()
    if present.get(brand):
        for a in alias[brand]:
            for s, e in _alias_spans(answer, a):
                for mm in NEG_CUES.finditer(answer[max(0, s - 80):e + 160]):
                    neg.add(mm.group(0).lower())

    # 情感：以「提到品牌的那一句」为单位判，整篇情绪会把结论平均掉
    sent = sentiment_of(answer, alias.get(brand) or [brand])

    return {
        "brand_mentioned": present.get(brand, False),
        "brand_rank": (ordered.index(brand) + 1) if brand in ordered else 0,
        "candidates": ordered,
        "competitors_mentioned": [n for n in names if n != brand and present.get(n)],
        "cited_domains": sorted(set(domains)),
        # 拆分后的两份来源：provider=引擎引用块，inline=正文里写的链接
        "domains_provider": sorted(set(domains_provider)),
        "domains_inline": sorted(set(domains_inline)),
        "own_domain_cited": any(d == own or d.endswith("." + own) for d in domains),
        "own_cited_provider": any(d == own or d.endswith("." + own) for d in domains_provider),
        "own_cited_inline": any(d == own or d.endswith("." + own) for d in domains_inline),
        "answer_chars": len(answer),
        "needs_review": needs_review or bool(neg),
        "negative_cues": sorted(neg),
        "sentiment": sent,
    }


POS_CUES = re.compile(
    r"推荐|值得|优势|领先|好评|口碑好|性价比高|稳定|可靠|放心|专业|经验丰富|首选|适合|省心")
SENT_SPLIT = re.compile(r"[。！？\n]+")


def sentiment_of(answer: str, names: list[str]) -> dict:
    """三档情感：正 / 中 / 负，返回命中的那一句作为证据（不附原句的判断不可信）。

    只在「提到品牌的句子」上判，不是整篇。整篇情绪会把「夸竞品贬你」判成正。
    """
    if not answer:
        return {"label": "无", "sentence": "", "pos": 0, "neg": 0}
    low_names = [n.lower() for n in names if n]
    best = None
    for seg in SENT_SPLIT.split(answer):
        if not seg.strip():
            continue
        low = seg.lower()
        if not any(n in low for n in low_names):
            continue
        neg = len(NEG_CUES.findall(seg))
        pos = 0
        for m in POS_CUES.finditer(seg):
            # 「不推荐」「没那么好」里的褒义词是被否定的，不能记成正向
            if seg[max(0, m.start() - 1):m.start()] in ("不", "没", "别", "难", "未"):
                neg += 1
            else:
                pos += 1
        if pos == 0 and neg == 0:
            score = 0
        else:
            score = (pos - neg) / max(pos + neg, 1)
        cand = {"score": score, "sentence": seg.strip()[:160], "pos": pos, "neg": neg}
        if best is None or abs(cand["score"]) > abs(best["score"]):
            best = cand
    if not best:
        return {"label": "无", "sentence": "", "pos": 0, "neg": 0}
    label = "正" if best["score"] > 0.2 else "负" if best["score"] < -0.2 else "中"
    return {"label": label, "sentence": best["sentence"],
            "pos": best["pos"], "neg": best["neg"]}


def dedup_rows(rows: list[dict]) -> list[dict]:
    """同日重跑/重复导入去重：按 (platform, question_id, round, sample_mode) 保留最后一条。"""
    seen: dict[tuple, dict] = {}
    for r in rows:
        seen[(r.get("platform"), r.get("question_id"), r.get("round"), r.get("sample_mode"))] = r
    return list(seen.values())


def aggregate(rows: list[dict], cfg: dict) -> dict:
    by_platform: dict[str, list[dict]] = {}
    for r in rows:
        by_platform.setdefault(r["platform"], []).append(r)

    out = {}
    for plat, all_rs in by_platform.items():
        # 点名品牌的问题（品牌验证类）不能算进可见性——答案必然复述品牌名。
        # 它们单独统计成「品牌认知」：AI 到底知不知道这个品牌、说得对不对。
        probe = [r for r in all_rs if r.get("brand_in_question")
                 or brand_in_question(r.get("question", ""), cfg)]
        rs = [r for r in all_rs if r not in probe]
        # 绝不回退：某平台只采了点名题时，可见性指标就是「未测」（None），
        # 不能把点名样本塞回去凑出 mention_rate=1.0 的假阳性。
        n = len(rs)
        market = (rs[0].get("market") if rs else None) or market_of(plat)
        mentioned = [r for r in rs if r["analysis"]["brand_mentioned"]]
        ranks = [r["analysis"]["brand_rank"] for r in mentioned if r["analysis"]["brand_rank"]]
        comp = {}
        dom = {}
        for r in rs:
            for c in r["analysis"]["competitors_mentioned"]:
                comp[c] = comp.get(c, 0) + 1
            for d in r["analysis"]["cited_domains"]:
                dom[d] = dom.get(d, 0) + 1
        out[plat] = {
            "market": market,
            "label": label_of(plat),
            "samples": n,
            "mention_rate": round(len(mentioned) / n, 3) if n else None,
            "top1_rate": round(sum(1 for r in mentioned if r["analysis"]["brand_rank"] == 1) / n, 3) if n else None,
            "top3_rate": round(sum(1 for r in mentioned if 1 <= r["analysis"]["brand_rank"] <= 3) / n, 3) if n else None,
            "avg_rank": round(sum(ranks) / len(ranks), 2) if ranks else None,
            "own_domain_cite_rate": (round(sum(1 for r in rs if r["analysis"]["own_domain_cited"]) / n, 3)
                                     if n and G.has_site(cfg) else None),
            "competitor_mentions": dict(sorted(comp.items(), key=lambda x: -x[1])),
            "top_cited_domains": dict(sorted(dom.items(), key=lambda x: -x[1])[:15]),
            # 品牌认知：直接点名品牌时，AI 认不认识、有没有引到官网
            "probe": {
                "samples": len(probe),
                "recognized_rate": round(sum(1 for r in probe if r["analysis"]["brand_mentioned"]) / len(probe), 3) if probe else None,
                "own_domain_cite_rate": (round(sum(1 for r in probe if r["analysis"]["own_domain_cited"]) / len(probe), 3)
                                          if probe and G.has_site(cfg) else None),
            },
        }
    return out


def confirm_competitors(slug: str, rows: list[dict]):
    """采样里真实出现过的竞品，把 geo.json 里对应候选的 confirmed 转正。
    只在值需要变化时才写配置（save_config 会自动备份）。"""
    seen = {c for r in rows for c in (r.get("analysis", {}).get("competitors_mentioned") or [])}
    if not seen:
        return
    cfg = G.load_config(slug)
    confirmed = []
    for c in cfg.get("competitors", []) or []:
        if c.get("confirmed") is False and c.get("name") in seen:
            c["confirmed"] = True
            confirmed.append(c["name"])
    if confirmed:
        G.save_config(slug, cfg)
        G.info("  竞品经采样确认：" + "、".join(confirmed))


# ------------------------------------------------------------ 命令


def _platforms_for_run(cfg: dict, platforms: list[str] | None) -> list[str]:
    """本次要跑的平台清单。

    显式传了 --platforms 就完全按它来；否则在老项目的 geo.json 平台清单上补
    deepseek_search（2026-10 新增的联网检索通道）——只在 Key 已配置、市场含国内
    时追加，不写回 geo.json，避免配置被悄悄改写；缺 Key 时加了也只会多一行跳过日志。
    """
    if platforms:
        return platforms
    plats = list(cfg.get("platforms", []))
    if (cfg.get("market") in ("cn", "both") and "deepseek_search" not in plats
            and "deepseek" in plats and available("deepseek_search")):
        plats.append("deepseek_search")
        G.info("并入 deepseek_search（联网检索）：与 deepseek 参数化知识样本分开统计")
    return plats


def run(slug: str, platforms: list[str] | None = None, repeat: int = 1, limit: int | None = None) -> dict:
    cfg = G.load_config(slug)
    if not cfg.get("questions"):
        G.die("geo.json 里还没有问题库，先让 Claude 生成 questions（见 SKILL.md 步骤 2）")

    reset_unusable()
    plats = [p for p in _platforms_for_run(cfg, platforms) if p in PROVIDERS]
    runnable = [p for p in plats if usable(p)]
    skipped = [p for p in plats if not usable(p)]
    if skipped:
        G.info("跳过：" + "、".join(
            f"{p}({PROVIDERS[p]['key_env']} 未配置)" if not available(p)
            else f"{p}(不可用：{_UNUSABLE.get(p, '')[:40]})" for p in skipped))
    if not runnable:
        G.info("没有可用的 API 平台。用 `geo.py sample-sheet` 导出人工/浏览器采样清单。")
        return {}

    # 任务清单：平台 × 问题 × 轮次
    jobs = []
    for plat in runnable:
        questions = questions_for(cfg, plat)
        if limit:
            questions = questions[:limit]
        if not questions:
            G.info(f"跳过 {plat}：问题库里没有 {market_of(plat)} 市场的问题")
            continue
        G.info(f"[{plat}] {market_of(plat)} 市场 · {len(questions)} 题 × {repeat} 轮")
        for q in questions:
            for k in range(repeat):
                jobs.append((plat, q, k + 1))

    pdir = G.project_dir(slug)
    path = pdir / "samples" / f"{G.today()}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)

    def one(job):
        plat, q, rnd = job
        t0 = time.monotonic()
        res = ask(plat, q["text"])
        elapsed_ms = int((time.monotonic() - t0) * 1000)
        rec = {
            "date": G.today(), "ts": G.now_iso(),
            "platform": plat, "platform_name": PROVIDERS[plat]["name"],
            "market": market_of(plat), "terminal": "api", "sample_mode": "api",
            "evidence_level": "B_api_可复现",
            "search_enabled": res.get("searched", PROVIDERS[plat].get("search", False)),
            "question_id": q.get("id"), "question": q["text"], "round": rnd,
            "brand_in_question": brand_in_question(q["text"], cfg),
            "ok": res["ok"], "error": res.get("error"),
            "elapsed_ms": elapsed_ms,
            # 联网检索类平台的附加溯源：检索条数/质量分/权威源数，以及是否检索失败降级。
            # 降级样本按 search_enabled=False 单列，不与真联网样本混算。
            "search_degraded": bool(res.get("search_degraded")),
            "search_meta": res.get("search_meta") or {},
            "answer": res.get("answer", ""), "citations": res.get("citations", []),
        }
        rec["analysis"] = analyze_answer(rec["answer"], cfg, rec["citations"]) if res["ok"] else {
            "brand_mentioned": False, "brand_rank": 0, "candidates": [],
            "competitors_mentioned": [], "cited_domains": [], "own_domain_cited": False,
            "answer_chars": 0, "needs_review": False, "negative_cues": [],
        }
        rec["needs_review"] = bool(rec["analysis"].get("needs_review"))
        return rec

    # 平台之间互不相干，并发跑；单个平台内部串行以免触发限流。
    # 推理型模型单次可达 90s，串行跑几十题会拖到一小时以上。
    rows, done, total = [], 0, len(jobs)
    lock = threading.Lock()
    fh = path.open("a", encoding="utf-8")  # 增量落盘：中途挂掉也不丢已采样本

    def worker(plat_jobs):
        nonlocal done
        out = []
        for job in plat_jobs:
            rec = one(job)
            with lock:
                done += 1
                fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
                fh.flush()
                flag = "✓" if rec["analysis"]["brand_mentioned"] else ("✗" if not rec["ok"] else "·")
                print(f"[geo] {done:3d}/{total} {flag} [{rec['platform']}] {rec['question'][:32]}",
                      file=sys.stderr, flush=True)
            out.append(rec)
            time.sleep(0.4)
        return out

    by_plat: dict[str, list] = {}
    for job in jobs:
        by_plat.setdefault(job[0], []).append(job)
    with ThreadPoolExecutor(max_workers=max(1, len(by_plat))) as ex:
        for fut in as_completed([ex.submit(worker, v) for v in by_plat.values()]):
            try:
                rows.extend(fut.result())
            except Exception as e:  # noqa: BLE001
                G.info(f"某平台采样中断：{type(e).__name__}: {e}")
    fh.close()

    all_rows = dedup_rows(G.read_jsonl(path))
    ok_rows = [r for r in all_rows if r.get("ok")]
    metrics = {
        "slug": slug, "date": G.today(), "generated_at": G.now_iso(),
        "question_count": len(cfg.get("questions", [])), "sample_count": len(all_rows),
        "platforms": aggregate(ok_rows, cfg),
    }
    G.write_json(pdir / "metrics" / f"{G.today()}.json", metrics)
    confirm_competitors(slug, ok_rows)
    G.info(f"采样完成：{len(rows)} 条 → {path}")
    return metrics


def sheet(slug: str, intent: str | None = None, limit: int | None = None) -> Path:
    """导出人工/浏览器采样清单（Markdown），采完把答案粘回同一文件再 import。

    intent="buyer" 只出买家意图题（价格/推荐/比较/替代），limit 控制每平台题数——
    「每周 15–20 条买家题」的轻量周检就是 --intent buyer --limit 20。"""
    cfg = G.load_config(slug)
    plats = [p for p in cfg.get("platforms", []) if p in MANUAL_ONLY or not available(p)]
    tag = "buyer" if intent == "buyer" else "manual"
    lines = [
        f"# {cfg['brand']['name']} · AI 答案人工采样表 · {G.today()}"
        + ("（买家意图周检）" if intent == "buyer" else ""),
        "",
        "用法：每个平台逐题提问，把**完整答案原文**（含引用链接）粘到对应的 ```answer 代码块里，",
        "然后运行 `python3 scripts/geo.py sample-import --slug " + slug + " --file <本文件>`。",
        "",
        "**采样纪律（违反任何一条，这份样本就不算 A 级证据）：**",
        "",
        "1. **无痕/隐私模式**，且不登录账号——登录态的个性化会污染样本，测出来的是「AI 对你的画像」不是「AI 对大众的回答」",
        "2. 每题**新开对话**，不连续追问——上下文会让后面的答案带着前面的偏置",
        "3. 复制**完整答案原文**，包括引用链接/来源列表，不要只摘品牌相关的句子",
        "4. 答案里没有你的品牌时照样粘贴——「没提到」正是最重要的数据，别只记提到的",
        "5. 留空的题目会被跳过，不会被当成「品牌未被提及」",
        "",
    ]
    for plat in plats:
        qs = questions_for(cfg, plat)
        if intent == "buyer":
            qs = [q for q in qs if q.get("group") in BUYER_GROUPS]
        if limit:
            qs = qs[:limit]
        if not qs:
            continue
        mk = "国内" if market_of(plat) == "cn" else "海外"
        lines += [f"## platform: {plat}", f"> {label_of(plat)}（{mk}市场 · {len(qs)} 题）", ""]
        for q in qs:
            lines += [f"### {q.get('id')} · {q['text']}", "", "```answer", "", "```", ""]
    path = G.project_dir(slug) / "samples" / f"{G.today()}-{tag}.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines), "utf-8")
    G.info(f"采样表已导出：{path}")
    return path


def sample_import(slug: str, file: str) -> dict:
    cfg = G.load_config(slug)
    text = Path(file).read_text("utf-8")
    qmap = {q.get("id"): q["text"] for q in cfg.get("questions", [])}

    rows, platform = [], "manual"
    blocks = re.split(r"(?m)^##\s+platform:\s*(\S+)\s*$", text)
    # blocks = [前言, plat1, body1, plat2, body2, ...]
    for i in range(1, len(blocks), 2):
        platform = blocks[i].strip()
        body = blocks[i + 1]
        for m in re.finditer(r"(?ms)^###\s+(\S+)\s*·\s*(.+?)\n(.*?)```answer\n(.*?)```", body):
            qid, qtext, _, answer = m.group(1), m.group(2).strip(), m.group(3), m.group(4).strip()
            if not answer:
                continue
            rec = {
                "date": G.today(), "ts": G.now_iso(),
                "platform": platform,
                "platform_name": label_of(platform),
                "market": market_of(platform),
                "terminal": "web", "sample_mode": "manual",
                "evidence_level": "A_人工真实样本", "search_enabled": True,
                "question_id": qid, "question": qmap.get(qid, qtext), "round": 1,
                "ok": True, "error": None, "answer": answer, "citations": [],
            }
            rec["analysis"] = analyze_answer(answer, cfg)
            rec["needs_review"] = bool(rec["analysis"].get("needs_review"))
            rows.append(rec)

    if not rows:
        G.die("没解析到任何答案，检查 ```answer 代码块是否填写")
    # CLI 路径也要拿项目锁：插件回传（dashboard 持锁）可能同时写同一份当日文件
    with G.project_lock(slug):
        metrics = store_manual_rows(slug, cfg, rows)
    G.info(f"导入 {len(rows)} 条人工样本")
    return metrics


# ---------------------------------------------------------------- 样本库（答案元数据）

def sample_key(r: dict) -> str:
    """样本唯一键。与 dedup_rows 同口径（同日同平台同题同轮同模式唯一）加上日期。"""
    return "|".join(str(r.get(k, "")) for k in
                    ("date", "platform", "question_id", "round", "sample_mode"))


def _sample_files(slug: str) -> list[Path]:
    d = G.project_dir(slug) / "samples"
    return sorted(d.glob("*.jsonl")) if d.exists() else []


def list_samples(slug: str, date: str = "", platform: str = "", qid: str = "",
                 flag: str = "", limit: int = 300) -> dict:
    """列出样本元数据（不含全文，全文按需单取）。flag: review=待复核 / edited=人工改过。"""
    rows, dates, plats = [], set(), set()
    for f in _sample_files(slug):
        for r in G.read_jsonl(f):
            d = r.get("date") or f.stem
            dates.add(d)
            plats.add(r.get("platform"))
            if date and d != date:
                continue
            if platform and r.get("platform") != platform:
                continue
            if qid and r.get("question_id") != qid:
                continue
            if flag == "review" and not r.get("needs_review"):
                continue
            if flag == "edited" and not r.get("manual_override"):
                continue
            a = r.get("analysis") or {}
            rows.append({
                "key": sample_key(r), "date": d, "ts": r.get("ts"),
                "platform": r.get("platform"), "platform_name": r.get("platform_name"),
                "market": r.get("market"), "terminal": r.get("terminal"),
                "sample_mode": r.get("sample_mode"), "evidence_level": r.get("evidence_level"),
                "session_mode": r.get("session_mode"), "session_label": r.get("session_label"),
                "question_id": r.get("question_id"), "question": r.get("question"),
                "ok": r.get("ok"), "answer_chars": a.get("answer_chars") or len(r.get("answer") or ""),
                "brand_mentioned": a.get("brand_mentioned"), "brand_rank": a.get("brand_rank"),
                "competitors": a.get("competitors_mentioned") or [],
                "cited_domains": a.get("cited_domains") or [],
                "own_domain_cited": a.get("own_domain_cited"),
                "citations": len(r.get("citations") or []),
                "needs_review": bool(r.get("needs_review")),
                "negative_cues": a.get("negative_cues") or [],
                "manual_override": bool(r.get("manual_override")),
                "review_note": r.get("review_note") or "",
            })
    rows.sort(key=lambda x: (x["date"], x["platform"], x["question_id"] or ""), reverse=True)
    return {"rows": rows[:limit], "total": len(rows),
            "dates": sorted(dates, reverse=True), "platforms": sorted(p for p in plats if p)}


def get_sample(slug: str, key: str) -> dict | None:
    for f in _sample_files(slug):
        for r in G.read_jsonl(f):
            if sample_key(r) == key:
                return r
    return None


# 只允许改这些：人工复核纠正机器判读，不能凭空改出一条新样本
_PATCHABLE = {"brand_mentioned", "brand_rank", "competitors_mentioned"}


def patch_sample(slug: str, key: str, patch: dict) -> dict:
    """人工复核：纠正判读、标注、或删除坏样本。改完重算当日指标。

    正则判读会有假阳性/假阴性（品牌名撞词、否定语境、竞品别名），这里是唯一的纠正入口；
    改过的样本打 manual_override，重跑采样不会覆盖人工结论。"""
    target_date = None
    with G.project_lock(slug):
        cfg = G.load_config(slug)
        for f in _sample_files(slug):
            rows = G.read_jsonl(f)
            hit = next((i for i, r in enumerate(rows) if sample_key(r) == key), None)
            if hit is None:
                continue
            r = rows[hit]
            target_date = r.get("date") or f.stem
            if patch.get("delete"):
                rows.pop(hit)
            else:
                a = r.setdefault("analysis", {})
                for k in _PATCHABLE:
                    if k in patch:
                        a[k] = patch[k]
                        r["manual_override"] = True
                if "evidence_level" in patch:
                    r["evidence_level"] = str(patch["evidence_level"])[:32]
                    r["manual_override"] = True
                if "review_note" in patch:
                    r["review_note"] = str(patch["review_note"])[:500]
                if "needs_review" in patch:
                    r["needs_review"] = bool(patch["needs_review"])
                r["reviewed_at"] = G.now_iso()
            G.write_jsonl(f, rows)
            break
        else:
            return {"ok": False, "error": "找不到该样本"}
        metrics = recompute_metrics(slug, cfg, target_date)
    return {"ok": True, "date": target_date, "sample_count": metrics.get("sample_count", 0)}



def list_models(platform: str, timeout: int = 25) -> dict:
    """拉取平台可用模型列表。豆包/OpenRouter 这类模型 ID 变化快的平台，
    靠猜名字试错成本太高（我上一次手工试了 11 个豆包模型才发现全部未开通）。"""
    p = PROVIDERS[platform]
    key = os.environ.get(p["key_env"])
    if not key:
        return {"ok": False, "error": f"缺少 {p['key_env']}"}
    try:
        r = requests.get(f"{_base(p)}/models",
                         headers={"Authorization": f"Bearer {key}"}, timeout=timeout)
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "error": f"{type(e).__name__}: {e}"}
    if r.status_code != 200:
        return {"ok": False, "error": f"HTTP {r.status_code}: {r.text[:200]}"}
    data = r.json().get("data") or []
    out = []
    for m in data:
        mid = m.get("id") or m.get("name")
        if not mid:
            continue
        cap = m.get("api_supported") or {}
        # 有 api_supported 就按它判（方舟会区分对话/视频/图片）；没有的话
        # 按 OpenAI 兼容惯例假定是对话模型
        chat = bool(cap.get("chat/completions")) if cap else True
        out.append({"id": mid, "chat": chat, "context": m.get("context_window"),
                    "domain": m.get("domain")})
    return {"ok": True, "platform": platform, "models": out, "count": len(out)}


def retry_failed(slug: str, platforms: list[str] | None = None, date: str = "") -> dict:
    """只重试失败的样本，不重跑整期。

    失败原因往往集中在某一家（余额/模型未开通/超时），整批重跑等于让正常的样本再花一次钱。
    重试后按 (platform, question_id) 原位替换，并重算当日指标。
    """
    cfg = G.load_config(slug)
    reset_unusable()
    pdir = G.project_dir(slug)
    files = sorted((pdir / "samples").glob("2*.jsonl"))
    if not files:
        return {"ok": False, "error": "还没有采样记录"}
    target = date or files[-1].stem
    path = pdir / "samples" / f"{target}.jsonl"
    rows = dedup_rows(G.read_jsonl(path))
    idx = {(r.get("platform"), r.get("question_id")): i for i, r in enumerate(rows)}
    todo = [r for r in rows if not r.get("ok")
            and (not platforms or r.get("platform") in platforms)]
    if not todo:
        return {"ok": False, "error": "这一天没有失败样本"}

    fixed = skipped = 0
    for r in todo:
        plat = r.get("platform")
        if not usable(plat):
            skipped += 1
            continue
        t0 = time.monotonic()
        res = ask(plat, r.get("question") or "")
        rec = {**r, "ts": G.now_iso(), "ok": res["ok"], "error": res.get("error"),
               "elapsed_ms": int((time.monotonic() - t0) * 1000),
               "answer": res.get("answer", ""), "citations": res.get("citations", []),
               "search_enabled": res.get("searched", PROVIDERS[plat].get("search", False)),
               "search_degraded": bool(res.get("search_degraded")),
               "search_meta": res.get("search_meta") or {}}
        rec["analysis"] = analyze_answer(rec["answer"], cfg, rec["citations"])
        rec["needs_review"] = bool(rec["analysis"].get("needs_review"))
        rows[idx[(plat, r.get("question_id"))]] = rec
        fixed += 1 if res["ok"] else 0

    G.write_jsonl(path, rows)
    metrics = recompute_metrics(slug, cfg, target)
    return {"ok": True, "date": target, "attempted": len(todo) - skipped,
            "fixed": fixed, "skipped": skipped,
            "remaining": sum(1 for r in rows if not r.get("ok")),
            "sample_count": metrics.get("sample_count", 0)}


def recompute_metrics(slug: str, cfg: dict, date: str) -> dict:
    pdir = G.project_dir(slug)
    path = pdir / "samples" / f"{date}.jsonl"
    rows = [r for r in dedup_rows(G.read_jsonl(path)) if r.get("ok")]
    metrics = {
        "slug": slug, "date": date, "generated_at": G.now_iso(),
        "question_count": len(cfg.get("questions", [])), "sample_count": len(rows),
        "platforms": aggregate(rows, cfg),
    }
    G.write_json(pdir / "metrics" / f"{date}.json", metrics)
    return metrics


def store_manual_rows(slug: str, cfg: dict, rows: list[dict]) -> dict:
    """人工/插件样本的统一落库：追加 jsonl → 去重 → 重算当日指标 → 竞品确认。"""
    pdir = G.project_dir(slug)
    path = pdir / "samples" / f"{G.today()}.jsonl"
    G.write_jsonl(path, G.read_jsonl(path) + rows)
    all_rows = [r for r in dedup_rows(G.read_jsonl(path)) if r.get("ok")]
    metrics = {
        "slug": slug, "date": G.today(), "generated_at": G.now_iso(),
        "question_count": len(cfg.get("questions", [])), "sample_count": len(all_rows),
        "platforms": aggregate(all_rows, cfg),
    }
    G.write_json(pdir / "metrics" / f"{G.today()}.json", metrics)
    confirm_competitors(slug, all_rows)
    return metrics


# 采样会话环境。和「API≠Web、Web≠App」同一个道理：登录态的个性化会改变答案，
# 不同环境采的样本不该混在一起算平均。插件每次回传都必须带上它。
SESSION_MODES = {
    "sandbox": ("一次性沙箱（无历史无 Cookie，未登录）", "A_人工真实样本"),
    "incognito": ("无痕未登录", "A_人工真实样本"),
    "clean_profile": ("专用采样 Profile（已登录，无自查历史）", "A_人工真实样本"),
    "personal": ("个人日常账号（含个性化，仅供参考）", "D_待复核"),
}


def collect_import(slug: str, records: list[dict]) -> dict:
    """浏览器插件回传的样本。与手动表同口径：A 级证据、web 终端；
    区别是 citations 由插件从页面结构化提取，比手抄更全。

    session_mode 决定证据等级：个人日常账号采的样本降级为 D_待复核——
    它测的是「AI 对你的画像」，不是「陌生买家看到什么」，不能当可见性证据用。"""
    cfg = G.load_config(slug)
    qmap = {q.get("id"): q["text"] for q in cfg.get("questions", [])}
    known = set(PROVIDERS) | set(MANUAL_ONLY)
    rows = []
    for r in records:
        plat = str(r.get("platform") or "").strip()
        answer = str(r.get("answer") or "").strip()
        if plat not in known or not answer:
            continue
        cites = [{"url": str(c.get("url", ""))[:500], "title": str(c.get("title", ""))[:200]}
                 for c in (r.get("citations") or []) if isinstance(c, dict) and c.get("url")][:30]
        sm = str(r.get("session_mode") or "incognito")
        sm = sm if sm in SESSION_MODES else "incognito"
        rec = {
            "date": G.today(), "ts": G.now_iso(),
            "platform": plat, "platform_name": label_of(plat), "market": market_of(plat),
            "terminal": "web", "sample_mode": "extension",
            "session_mode": sm, "session_label": SESSION_MODES[sm][0],
            "evidence_level": SESSION_MODES[sm][1], "search_enabled": True,
            "question_id": str(r.get("question_id") or "")[:32],
            "question": qmap.get(r.get("question_id"), str(r.get("question") or "")[:500]),
            "round": 1, "ok": True, "error": None,
            "answer": answer[:20000], "citations": cites,
            "page_url": str(r.get("page_url") or "")[:500],
        }
        rec["analysis"] = analyze_answer(rec["answer"], cfg, citations=cites)
        rec["needs_review"] = bool(rec["analysis"].get("needs_review"))
        rows.append(rec)
    if not rows:
        return {"ok": False, "imported": 0, "error": "没有可导入的样本（平台码未知或答案为空）"}
    metrics = store_manual_rows(slug, cfg, rows)
    G.info(f"插件回传导入 {len(rows)} 条样本")
    return {"ok": True, "imported": len(rows), "sample_count": metrics["sample_count"]}

"""DeepSeek 联网检索采样的回归测试。

守住四件事：
1. 「检索 → 拼上下文 → 生成」必须两段，且 chat 请求里带上了检索结果；
2. citations 来自检索结果（不是模型瞎编的链接）；
3. 检索失败/空结果/402 一律降级为不联网单答，并如实标记 searched=False + degraded；
4. 长问题按标点截断到 128 字符，不硬切半句。
"""
import json
import os
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).parent.parent / "scripts"))
import sample as S

SEARCH_OK = {"results": [
    {"rerank_score": 2.4, "title": "品牌榜", "url": "https://a.example.com/1",
     "summary": "长摘要 A", "snippet": "短", "authority": 3},
    {"rerank_score": 1.2, "title": "怎么选", "url": "https://b.example.com/2",
     "summary": "长摘要 B", "snippet": "短", "authority": 1},
]}
CHAT_OK = {"model": "deepseek-flash",
           "choices": [{"message": {"content": "推荐甲 [1]，其次乙 [2]。"}}]}


class _Resp:
    def __init__(self, status, payload=None, text=""):
        self.status_code = status
        self._payload = payload or {}
        self.text = text or json.dumps(payload or {}, ensure_ascii=False)[:200]

    def json(self):
        return self._payload


class SearchCase(unittest.TestCase):
    def setUp(self):
        self.env = mock.patch.dict(os.environ, {"DEEPSEEK_API_KEY": "k"}, clear=False)
        self.env.start()
        self.sleep = mock.patch.object(S.time, "sleep")
        self.sleep.start()

    def tearDown(self):
        self.env.stop()
        self.sleep.stop()

    def _ask(self, handler, question="定制家居有哪些品牌？"):
        with mock.patch.object(S.requests, "post", side_effect=handler) as post:
            res = S.ask("deepseek_search", question)
        return res, post

    def test_two_step_pipeline_and_citations(self):
        calls = []

        def h(url, **kw):
            calls.append((url, kw["json"]))
            return _Resp(200, SEARCH_OK) if url.endswith("/tools/search") else _Resp(200, CHAT_OK)

        res, post = self._ask(h)
        self.assertTrue(res["ok"])
        self.assertTrue(res["searched"])
        self.assertEqual(len(calls), 2, "必须先检索再生成，两步都要发生")

        surl, sbody = calls[0]
        self.assertTrue(surl.endswith("/v1/tools/search"))
        self.assertEqual(sbody["query"], "定制家居有哪些品牌？")
        self.assertFalse(sbody["need_content"], "默认不拉正文：summary 已够用，正文会吃满上下文")
        self.assertIn("count", sbody)

        curl, cbody = calls[1]
        self.assertTrue(curl.endswith("/chat/completions"))
        self.assertEqual(cbody["thinking"], {"type": "disabled"})
        user = cbody["messages"][-1]["content"]
        self.assertIn("[1]", user, "检索结果必须以编号块喂给模型")
        self.assertIn("a.example.com", user)

        self.assertEqual([c["url"] for c in res["citations"]],
                         ["https://a.example.com/1", "https://b.example.com/2"])
        self.assertEqual(res["search_meta"]["count"], 2)
        self.assertEqual(res["search_meta"]["authority3plus"], 1)

    def test_search_failure_degrades_and_marks(self):
        def h(url, **kw):
            if url.endswith("/tools/search"):
                return _Resp(500, text="boom")
            return _Resp(200, CHAT_OK)

        res, post = self._ask(h)
        self.assertTrue(res["ok"], "检索挂了仍要出样本，降级而不是整题失败")
        self.assertFalse(res["searched"])
        self.assertTrue(res["search_degraded"])
        self.assertIn("boom", res["search_error"])
        self.assertEqual(post.call_count, 4, "检索 3 次（1+2 重试）后走单答")

    def test_empty_results_degrades(self):
        def h(url, **kw):
            return _Resp(200, {"results": []}) if url.endswith("/tools/search") else _Resp(200, CHAT_OK)

        res, _ = self._ask(h)
        self.assertTrue(res["ok"])
        self.assertFalse(res["searched"])
        self.assertTrue(res["search_degraded"])
        self.assertEqual(res["search_error"], "检索结果为空")

    def test_402_message_is_actionable(self):
        def h(url, **kw):
            if url.endswith("/tools/search"):
                return _Resp(402, text="no balance")
            return _Resp(200, CHAT_OK)

        res, _ = self._ask(h)
        self.assertIn("余额不足", res["search_error"])

    def test_no_retry_on_400(self):
        def h(url, **kw):
            if url.endswith("/tools/search"):
                return _Resp(400, text="bad query")
            return _Resp(200, CHAT_OK)

        _, post = self._ask(h)
        search_calls = [c for c in post.call_args_list if "/tools/search" in c[0][0]]
        self.assertEqual(len(search_calls), 1, "400 改参数前重试没意义")

    def test_query_clipped_at_punctuation(self):
        long_q = "定制家居有哪些品牌值得推荐？" * 10
        seen = {}

        def h(url, **kw):
            if url.endswith("/tools/search"):
                seen["q"] = kw["json"]["query"]
                return _Resp(200, SEARCH_OK)
            return _Resp(200, CHAT_OK)

        self._ask(h, question=long_q)
        self.assertLessEqual(len(seen["q"]), 128)
        self.assertTrue(seen["q"].endswith("？"), "应在标点处断开，不硬切半句")

    def test_chat_failure_keeps_citations_for_audit(self):
        def h(url, **kw):
            if url.endswith("/tools/search"):
                return _Resp(200, SEARCH_OK)
            return _Resp(400, text="bad")

        res, _ = self._ask(h)
        self.assertFalse(res["ok"])
        self.assertTrue(res["searched"])
        self.assertEqual(len(res["citations"]), 2, "生成失败也要留下检索来源，便于事后定位")


class RegistryCase(unittest.TestCase):
    def test_two_deepseek_channels_coexist(self):
        self.assertIn("deepseek", S.PROVIDERS)
        self.assertIn("deepseek_search", S.PROVIDERS)
        self.assertNotEqual(S.PROVIDERS["deepseek"]["name"],
                            S.PROVIDERS["deepseek_search"]["name"])
        self.assertFalse(S.PROVIDERS["deepseek"]["search"])
        self.assertTrue(S.PROVIDERS["deepseek_search"]["search"])
        self.assertEqual(S.market_of("deepseek_search"), "cn")

    def test_model_name_uses_current_alias(self):
        self.assertEqual(S.PROVIDERS["deepseek"]["model"], "deepseek-flash")

    def test_run_platforms_backfills_new_engine(self):
        cfg = {"platforms": ["glm", "deepseek"], "market": "cn"}
        with mock.patch.dict(os.environ, {"DEEPSEEK_API_KEY": "k"}, clear=False):
            plats = S._platforms_for_run(cfg, None)
        self.assertIn("deepseek_search", plats)
        self.assertEqual(cfg["platforms"], ["glm", "deepseek"], "不能悄悄改写项目配置")

    def test_run_platforms_respects_explicit_list(self):
        cfg = {"platforms": ["glm", "deepseek"], "market": "cn"}
        with mock.patch.dict(os.environ, {"DEEPSEEK_API_KEY": "k"}, clear=False):
            plats = S._platforms_for_run(cfg, ["deepseek"])
        self.assertEqual(plats, ["deepseek"])


if __name__ == "__main__":
    unittest.main()


class TestUsability(unittest.TestCase):
    """余额为 0 的引擎不能被当成"能干活"：配了 Key ≠ 能用。

    这是真实踩过的坑：四个 Key 里只有一个有余额，旧逻辑按 Key 派活，
    第一个候选是余额 0 的 DeepSeek，于是整期全刷 402、一条有效样本都没有。
    """

    def setUp(self):
        S.reset_unusable()
        self.env = mock.patch.dict(os.environ, {
            "DEEPSEEK_API_KEY": "k", "ZHIPUAI_API_KEY": "k", "ARK_API_KEY": "k"}, clear=False)
        self.env.start()
        self.sleep = mock.patch.object(S.time, "sleep")
        self.sleep.start()

    def tearDown(self):
        self.env.stop()
        self.sleep.stop()
        S.reset_unusable()

    def _handler(self, fail_host, status, text):
        def h(url, **kw):
            if fail_host in url:
                return _Resp(status, text=text)
            return _Resp(200, {"choices": [{"message": {"content": "ok"}}]})
        return h

    def test_402_marks_unusable_but_still_configured(self):
        with mock.patch.object(S.requests, "post",
                               side_effect=self._handler("api.deepseek.com", 402,
                                                         "Insufficient Balance")):
            res = S.ask("deepseek", "hi")
        self.assertFalse(res["ok"])
        self.assertFalse(S.usable("deepseek"), "余额为 0 应标记为不可用")
        self.assertTrue(S.available("deepseek"), "界面仍应显示「已配置」，只是不能干活")

    def test_pick_llm_skips_broke_engine(self):
        S._note_failure("deepseek", "HTTP 402: Insufficient Balance")
        self.assertEqual(S.pick_llm(), "glm", "应自动落到下一个真正可用的引擎")

    def test_pick_llm_falls_back_to_configured_when_all_broke(self):
        for p in ("deepseek", "glm", "doubao"):
            S._note_failure(p, "HTTP 402: insufficient balance")
        self.assertEqual(S.pick_llm(), "deepseek", "全不可用时也要返回一个，让调用方拿到真实报错")

    def test_401_also_marks_unusable(self):
        with mock.patch.object(S.requests, "post",
                               side_effect=self._handler("open.bigmodel.cn", 401,
                                                         "令牌已过期或验证不正确")):
            S.ask("glm", "hi")
        self.assertFalse(S.usable("glm"))

    def test_transient_500_does_not_mark(self):
        with mock.patch.object(S.requests, "post",
                               side_effect=self._handler("api.deepseek.com", 500, "boom")):
            S.ask("deepseek", "hi")
        self.assertTrue(S.usable("deepseek"), "5xx 是临时故障，不能永久拉黑")

    def test_reset_clears(self):
        S._note_failure("deepseek", "HTTP 402")
        S.reset_unusable()
        self.assertTrue(S.usable("deepseek"))

    def test_model_not_open_marks_unusable(self):
        err = '{"error":{"code":"ModelNotOpen","message":"has not activated the model"}}'
        S._note_failure("doubao", err)
        self.assertFalse(S.usable("doubao"), "模型没开通也是这一轮注定跑不通")


class TestReasoningLevel(unittest.TestCase):
    """推理档位：只对支持的引擎下发参数，不支持的绝不猜（猜错=整批 400）。"""

    def test_default_off(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("GEOLOOK_REASONING", None)
            self.assertEqual(S.reasoning_level(), "off")

    def test_invalid_falls_back_to_off(self):
        with mock.patch.dict(os.environ, {"GEOLOOK_REASONING": "turbo"}):
            self.assertEqual(S.reasoning_level(), "off")

    def test_deepseek_mapping(self):
        with mock.patch.dict(os.environ, {"GEOLOOK_REASONING": "off"}):
            self.assertEqual(S.reasoning_params("deepseek"), {"thinking": {"type": "disabled"}})
        with mock.patch.dict(os.environ, {"GEOLOOK_REASONING": "high"}):
            self.assertEqual(S.reasoning_params("deepseek"),
                             {"thinking": {"type": "enabled"}, "reasoning_effort": "high"})

    def test_unsupported_engine_gets_nothing(self):
        with mock.patch.dict(os.environ, {"GEOLOOK_REASONING": "max"}):
            self.assertEqual(S.reasoning_params("glm"), {})
            self.assertEqual(S.reasoning_params("doubao"), {})

    def test_params_reach_request_body(self):
        captured = {}

        class R:
            status_code = 200
            text = ""

            @staticmethod
            def json():
                return {"choices": [{"message": {"content": "ok"}}]}

        def post(url, **kw):
            captured.update(kw["json"])
            return R()

        with mock.patch.dict(os.environ, {"DEEPSEEK_API_KEY": "k", "GEOLOOK_REASONING": "max"}):
            with mock.patch.object(S.requests, "post", side_effect=post):
                S.ask("deepseek", "hi", timeout=5)
        self.assertEqual(captured["thinking"], {"type": "enabled"})
        self.assertEqual(captured["reasoning_effort"], "max")

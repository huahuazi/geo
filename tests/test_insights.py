"""引用拆分 / 情感 / 引用分类 / 证据强度 / 关联词 / 失败重试 / 模型目录。"""
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).parent.parent / "scripts"))
import analytics
import citeclass
import geolib as G
import sample as S

CFG = {"brand": {"name": "示例品牌", "aliases": ["DemoBrand"], "site": "https://example.com"},
       "competitors": [{"name": "竞品甲"}], "questions": [], "market": "cn"}


class CiteSplitCase(unittest.TestCase):
    def test_provider_and_inline_separated(self):
        ans = "推荐示例品牌，详见 https://example.com/p/1"
        r = S.analyze_answer(ans, CFG, [{"url": "https://zhuanlan.zhihu.com/p/9"}])
        self.assertEqual(r["domains_provider"], ["zhuanlan.zhihu.com"])
        self.assertEqual(r["domains_inline"], ["example.com"])
        self.assertTrue(r["own_cited_inline"])
        self.assertFalse(r["own_cited_provider"])
        self.assertIn("zhuanlan.zhihu.com", r["cited_domains"])
        self.assertIn("example.com", r["cited_domains"])


class SentimentCase(unittest.TestCase):
    def test_positive_with_evidence(self):
        r = S.sentiment_of("示例品牌用料扎实，性价比高。竞品甲偏贵。", ["示例品牌"])
        self.assertEqual(r["label"], "正")
        self.assertIn("示例品牌", r["sentence"])

    def test_negative(self):
        r = S.sentiment_of("示例品牌售后很差，不推荐。", ["示例品牌"])
        self.assertEqual(r["label"], "负")

    def test_no_mention(self):
        self.assertEqual(S.sentiment_of("竞品甲不错。", ["示例品牌"])["label"], "无")

    def test_analyze_includes_sentiment(self):
        r = S.analyze_answer("示例品牌不错，值得推荐。", CFG)
        self.assertIn("sentiment", r)
        self.assertEqual(r["sentiment"]["label"], "正")


class CiteClassCase(unittest.TestCase):
    def test_categories(self):
        self.assertEqual(citeclass.classify("www.example.com", "example.com"), "自有")
        self.assertEqual(citeclass.classify("maigoo.com"), "榜单站")
        self.assertEqual(citeclass.classify("zhuanlan.zhihu.com"), "社交内容")
        self.assertEqual(citeclass.classify("toutiao.com"), "内容平台")
        self.assertEqual(citeclass.classify("www.baidu.com"), "搜索")
        self.assertEqual(citeclass.classify("stats.gov.cn"), "机构")
        self.assertEqual(citeclass.classify("unknown-site.xyz"), "其他")
        self.assertEqual(citeclass.classify("m.miaojie.com", "example.com", ["miaojie.com"]), "竞品")

    def test_share(self):
        s = citeclass.share(["maigoo.com", "maigoo.com", "zhihu.com"])
        self.assertEqual(s["榜单站"]["n"], 2)
        self.assertAlmostEqual(s["榜单站"]["share"], 0.667)


class EvidenceCase(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self._work = G.WORK
        G.WORK = Path(self._td.name)
        self.slug = "t1"
        pdir = G.WORK / self.slug
        (pdir / "samples").mkdir(parents=True)
        (pdir / "content").mkdir()
        G.write_json(pdir / "geo.json", {"slug": self.slug, "brand": {"name": "甲"},
                                         "platforms": ["glm"], "market": "cn"})

    def tearDown(self):
        G.WORK = self._work
        self._td.cleanup()

    def test_weak_when_empty(self):
        e = analytics.evidence(self.slug, [], None, None)
        self.assertEqual(e["level"], "弱")
        keys = {c["key"] for c in e["checks"]}
        self.assertEqual(keys, {"samples", "coverage", "periods", "audit", "crawl_logs", "facts"})

    def test_strong_when_everything_present(self):
        pdir = G.WORK / self.slug
        rows = [{"platform": "glm"} for _ in range(12)]
        for d in ("2026-12-01", "2026-12-08", "2026-12-15"):
            G.write_jsonl(pdir / "samples" / f"{d}.jsonl", rows)
        (pdir / "content" / "facts.md").write_text("x" * 500, "utf-8")
        (pdir / "logs").mkdir()
        G.write_json(pdir / "logs" / "ai-crawl-2026-12-15.json", {})
        e = analytics.evidence(self.slug, rows, {}, {"avg_score": 70})
        self.assertEqual(e["level"], "强")


class KeywordCase(unittest.TestCase):
    def test_lift_and_noise(self):
        rows = [
            {"analysis": {"brand_mentioned": True}, "answer": "示例品牌的板材环保，交付准时，性价比高"},
            {"analysis": {"brand_mentioned": True}, "answer": "示例品牌板材是ENF级，交付45天，性价比高"},
            {"analysis": {"brand_mentioned": False}, "answer": "竞品甲价格便宜"},
            {"analysis": {"brand_mentioned": False}, "answer": "竞品甲走量大"},
        ]
        cfg = dict(CFG)
        cfg["questions"] = [{"id": "q1", "text": "拖把品牌怎么选"}]
        k = analytics.keywords_assoc(rows, cfg)
        terms = [x["term"] for x in k]
        self.assertIn("性价比", terms)
        self.assertNotIn("示例品牌", terms, "品牌名本身不该被当成关联词")


class RetryCase(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self._work = G.WORK
        G.WORK = Path(self._td.name)
        self.slug = "t1"
        pdir = G.WORK / self.slug
        (pdir / "samples").mkdir(parents=True)
        G.write_json(pdir / "geo.json", {
            "slug": self.slug, "brand": {"name": "甲", "aliases": []},
            "questions": [{"id": "q1", "text": "怎么选"}], "platforms": ["glm"], "market": "cn"})
        G.write_jsonl(pdir / "samples" / "2026-12-10.jsonl", [
            {"platform": "glm", "question_id": "q1", "question": "怎么选", "ok": False,
             "error": "HTTP 500", "round": 1, "answer": ""},
            {"platform": "glm", "question_id": "q2", "question": "多少钱", "ok": True,
             "round": 1, "answer": "甲很好", "market": "cn", "brand_in_question": False,
             "analysis": {"brand_mentioned": True, "brand_rank": 1, "candidates": ["甲"],
                          "competitors_mentioned": [], "cited_domains": [],
                          "own_domain_cited": False, "answer_chars": 4, "negative_cues": []}}
        ])

    def tearDown(self):
        G.WORK = self._work
        self._td.cleanup()

    def test_only_failed_retried(self):
        calls = []

        def fake_ask(plat, q, timeout=120):
            calls.append((plat, q))
            return {"ok": True, "answer": "甲也可以", "searched": False, "citations": []}

        with mock.patch.dict(os.environ, {"ZHIPUAI_API_KEY": "k"}, clear=False):
            with mock.patch.object(S, "ask", side_effect=fake_ask):
                r = S.retry_failed(self.slug, platforms=["glm"])
        self.assertTrue(r["ok"])
        self.assertEqual(calls, [("glm", "怎么选")], "只该重试失败的那一条")
        self.assertEqual(r["fixed"], 1)
        self.assertEqual(r["remaining"], 0)

    def test_no_failures(self):
        pdir = G.WORK / self.slug
        G.write_jsonl(pdir / "samples" / "2026-12-10.jsonl", [
            {"platform": "glm", "question_id": "q1", "ok": True, "round": 1}])
        r = S.retry_failed(self.slug)
        self.assertFalse(r["ok"])
        self.assertIn("没有失败样本", r["error"])


class ModelsCase(unittest.TestCase):
    def test_missing_key(self):
        with mock.patch.dict(os.environ, {"ZHIPUAI_API_KEY": ""}, clear=False):
            r = S.list_models("glm")
        self.assertFalse(r["ok"])
        self.assertIn("ZHIPUAI_API_KEY", r["error"])

    def test_base_override(self):
        p = S.PROVIDERS["glm"]
        with mock.patch.dict(os.environ, {"ZHIPUAI_BASE_URL": "https://proxy.example/v1/"}):
            self.assertEqual(S._base(p), "https://proxy.example/v1")
        self.assertEqual(S._base(p), p["base"])

    def test_list_models_parses(self):
        class R:
            status_code = 200

            @staticmethod
            def json():
                return {"data": [{"id": "m1", "api_supported": {"chat/completions": True}},
                                 {"id": "v1", "api_supported": {"video": True}}]}

        with mock.patch.dict(os.environ, {"ZHIPUAI_API_KEY": "k"}):
            with mock.patch.object(S.requests, "get", return_value=R()):
                r = S.list_models("glm")
        self.assertTrue(r["ok"])
        self.assertEqual([m["id"] for m in r["models"] if m["chat"]], ["m1"])


if __name__ == "__main__":
    unittest.main()

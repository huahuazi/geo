"""覆盖比对与 GEU 打分的回归测试。"""
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent / "scripts"))
import geolib as G
import loganalyze as L
import utility as U


class UtilityCase(unittest.TestCase):
    def test_empty(self):
        self.assertEqual(U.score("")["score"], 0)

    def test_short_answer_capped(self):
        r = U.score("推荐买平板拖把。", "拖把怎么选")
        self.assertLessEqual(r["score"], 40)
        self.assertIn("答案过短", r["flags"])

    def test_brand_list_penalised(self):
        ans = "全屋定制可以看甲家居、乙家居、丙家居、丁家居，都是不错的公司。"
        r = U.score(ans, "全屋定制哪个品牌好")
        self.assertIn("只是罗列品牌", r["flags"])

    def test_concrete_answer_scores_high(self):
        ans = ("先量房确认尺寸，再对比板材等级。2026 年中端报价 1200 元/平米，"
               "包含基础五金；不适合预算低于 800 元/平米的客户，因为封边工艺会缩水。"
               "注意核对检测报告，参考 https://example.com/report 的数据。")
        r = U.score(ans, "全屋定制多少钱一平米")
        self.assertGreaterEqual(r["score"], 65)
        self.assertEqual(r["band"], "高")

    def test_marketing_words_penalised(self):
        ans = ("我们是行业第一，绝对领先，顶级团队，唯一选择，完美体验。"
               "先量房，再选板材，然后签合同，最后安装。报价 1200 元/平米，参考 https://a.com。")
        r = U.score(ans, "怎么选")
        self.assertIn("营销词堆砌", r["flags"])

    def test_aggregate(self):
        rows = [{"answer": "短", "question": "q"}, {"answer": "x" * 200, "question": "q"}]
        a = U.aggregate(rows)
        self.assertEqual(a["n"], 2)
        self.assertIsNotNone(a["avg"])


class CoverageCase(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self._work = G.WORK
        G.WORK = Path(self._td.name)
        self.slug = "t1"
        pdir = G.WORK / self.slug
        (pdir / "logs").mkdir(parents=True)
        G.write_json(pdir / "geo.json", {"slug": self.slug, "brand": {"name": "甲"}})
        G.write_json(pdir / "audit.json", {"pages": [
            {"url": "https://x.com/", "title": "首页", "score": 88, "grade": "A"},
            {"url": "https://x.com/product", "title": "产品", "score": 70, "grade": "B"},
            {"url": "https://x.com/about", "title": "关于", "score": 40, "grade": "D"},
            {"url": "https://x.com/product-detail?id=7", "title": "详情", "score": 60, "grade": "C"},
        ]})
        G.write_json(pdir / "logs" / "ai-crawl-2026-12-10.json", {"paths": [
            {"path": "/", "hits": 9, "bots": ["GPTBot"], "last_seen": "2026-12-10T10:00:00+08:00"},
            {"path": "/product", "hits": 3, "bots": ["Bytespider"], "last_seen": "2026-12-10T11:00:00+08:00"},
            {"path": "/old-page", "hits": 5, "bots": ["GPTBot"], "last_seen": "2026-12-09T10:00:00+08:00"},
            {"path": "/static/app.js", "hits": 12, "bots": ["GPTBot"], "last_seen": "2026-12-10T10:00:00+08:00"},
        ]})

    def tearDown(self):
        G.WORK = self._work
        self._td.cleanup()

    def test_diff(self):
        c = L.coverage(self.slug)
        self.assertTrue(c["ok"])
        self.assertEqual(c["total_pages"], 4)
        self.assertEqual(c["crawled_pages"], 2)
        self.assertEqual(c["never_pages"], 2)
        self.assertAlmostEqual(c["crawl_coverage"], 0.5)
        # 未抓的按分数降序：60 分的详情页排在 40 分的关于页前面
        self.assertEqual(c["never"][0]["path"], "/product-detail?id=7")
        # 带 query 的页面能正确匹配（这里没抓过，所以进 never）

    def test_orphan_excludes_static(self):
        c = L.coverage(self.slug)
        paths = [x["path"] for x in c["orphan"]]
        self.assertIn("/old-page", paths)
        self.assertNotIn("/static/app.js", paths)

    def test_missing_inputs(self):
        (G.WORK / self.slug / "audit.json").unlink()
        self.assertFalse(L.coverage(self.slug)["ok"])

    def test_old_log_without_paths(self):
        p = G.WORK / self.slug / "logs" / "ai-crawl-2026-12-10.json"
        G.write_json(p, {"bots": []})
        r = L.coverage(self.slug)
        self.assertFalse(r["ok"])
        self.assertIn("路径明细", r["error"])


if __name__ == "__main__":
    unittest.main()


class CoverageBlockedCase(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self._work = G.WORK
        G.WORK = Path(self._td.name)
        self.slug = "t2"
        pdir = G.WORK / self.slug
        (pdir / "logs").mkdir(parents=True)
        G.write_json(pdir / "geo.json", {"slug": self.slug, "brand": {"name": "乙"}})
        G.write_json(pdir / "audit.json", {"pages": [
            {"url": "https://x.com/a", "score": 80, "grade": "A", "title": "A"},
            {"url": "https://x.com/b", "score": 70, "grade": "B", "title": "B"},
        ]})
        G.write_json(pdir / "logs" / "ai-crawl-2026-12-10.json", {"paths": [
            {"path": "/a", "hits": 4, "bots": ["GPTBot"], "last_seen": "", "status": {"403": 4}},
        ]})

    def tearDown(self):
        G.WORK = self._work
        self._td.cleanup()

    def test_all_blocked_is_not_counted_as_crawled(self):
        c = L.coverage(self.slug)
        self.assertEqual(c["crawled_pages"], 0)
        self.assertEqual(c["blocked_pages"], 1)
        self.assertEqual(c["never_pages"], 1)
        self.assertEqual(c["blocked"][0]["path"], "/a")
        self.assertIn("403", c["blocked"][0]["status"])
        self.assertEqual(c["crawl_coverage"], 0.0)

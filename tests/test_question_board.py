"""逐题战绩的回归测试：每题的榜单、位次与失守判定。"""
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent / "scripts"))
import analytics
import geolib as G


def row(qid, plat, answer_brands, question="", probe=False):
    return {
        "question_id": qid, "platform": plat, "platform_name": plat.upper(),
        "question": question, "brand_in_question": probe,
        "analysis": {
            "brand_mentioned": "我方" in answer_brands,
            "brand_rank": (answer_brands.index("我方") + 1) if "我方" in answer_brands else 0,
            "candidates": list(answer_brands),
            "competitors_mentioned": [b for b in answer_brands if b != "我方"],
            "cited_domains": [], "own_domain_cited": False, "negative_cues": [],
        },
    }


class BoardCase(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self._work = G.WORK
        G.WORK = Path(self._td.name)
        self.slug = "t1"
        pdir = G.WORK / self.slug
        pdir.mkdir(parents=True)
        G.write_json(pdir / "geo.json", {
            "slug": self.slug, "market": "cn",
            "brand": {"name": "我方", "aliases": []},
            "competitors": [{"name": "竞甲"}, {"name": "竞乙"}],
            "questions": [
                {"id": "q1", "text": "拖把怎么选", "group": "推荐"},
                {"id": "q2", "text": "我方和竞甲哪个好", "group": "比较"},
                {"id": "q3", "text": "拖把多少钱", "group": "价格"},
            ],
        })

    def tearDown(self):
        G.WORK = self._work
        self._td.cleanup()

    def test_lost_question_ranked_first(self):
        rows = [
            row("q1", "glm", ["竞甲", "竞乙"]),
            row("q1", "doubao", ["竞甲"]),
            row("q2", "glm", ["我方", "竞甲"], question="我方和竞甲哪个好", probe=True),
            row("q3", "glm", ["我方", "竞乙"]),
        ]
        b = {x["id"]: x for x in analytics.question_board(self.slug, rows)}
        self.assertTrue(b["q1"]["lost"], "我方 0 提及、竞品被提 → 失守")
        self.assertEqual(b["q1"]["lost_to"], "竞甲")
        self.assertFalse(b["q2"]["lost"], "探测题不计失守")
        self.assertFalse(b["q3"]["lost"])

    def test_brand_rank_and_board_order(self):
        rows = [row("q3", "glm", ["竞甲", "我方", "竞乙"]),
                row("q3", "doubao", ["竞甲", "我方"])]
        q = next(x for x in analytics.question_board(self.slug, rows) if x["id"] == "q3")
        self.assertEqual(q["brand"]["mentioned"], 2)
        self.assertEqual(q["brand"]["rank_median"], 2)
        self.assertEqual(q["board"][0]["name"], "竞甲", "提及率相同按平均位次排，竞甲更靠前")
        self.assertEqual(q["board"][0]["rank_avg"], 1.0)

    def test_platform_breakdown(self):
        rows = [row("q3", "glm", ["我方"]), row("q3", "doubao", ["竞甲"])]
        q = next(x for x in analytics.question_board(self.slug, rows) if x["id"] == "q3")
        plats = {p["platform"]: p for p in q["platforms"]}
        self.assertEqual(plats["glm"]["mentioned"], 1)
        self.assertEqual(plats["doubao"]["mentioned"], 0)
        self.assertEqual(q["platforms"][0]["platform"], "glm", "命中的引擎排前面")

    def test_no_samples(self):
        q = next(x for x in analytics.question_board(self.slug, []) if x["id"] == "q1")
        self.assertEqual(q["samples"], 0)
        self.assertFalse(q["lost"], "没采样不能判失守")


if __name__ == "__main__":
    unittest.main()


class StateCase(BoardCase):
    def test_states(self):
        rows = [
            row("q1", "glm", ["竞甲"]),          # 失守
            row("q3", "glm", []),                 # 空位
            row("q2", "glm", ["我方"], question="我方和竞甲哪个好", probe=True),
        ]
        b = {x["id"]: x for x in analytics.question_board(self.slug, rows)}
        self.assertEqual(b["q1"]["state"], "lost")
        self.assertEqual(b["q3"]["state"], "blank")
        self.assertEqual(b["q2"]["state"], "probe")

    def test_owned_state(self):
        b = {x["id"]: x for x in analytics.question_board(
            self.slug, [row("q3", "glm", ["我方"])])}
        self.assertEqual(b["q3"]["state"], "owned")

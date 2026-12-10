"""AI 爬虫日志归因的回归测试。

守住四件事：
1. nginx/apache combined 日志能解析，坏行只跳过不中断；
2. UA 最长匹配优先（Claude-SearchBot 不被别的键误吃）、403/429 计入拦截；
3. 未识别爬虫单独列出，普通浏览器 UA 不进任何爬虫桶；
4. 外部 UA 表可覆盖内置表（国内新引擎靠自己补）。
"""
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent / "scripts"))
import geolib as G
import loganalyze as L

GPT = "Mozilla/5.0 (compatible; GPTBot/1.2; +https://openai.com/gptbot)"
BYTE = "Mozilla/5.0 (compatible; Bytespider; spider-feedback@bytedance.com)"
CLAUDE_SEARCH = "Mozilla/5.0 (compatible; Claude-SearchBot/1.0)"
UNKNOWN = "Mozilla/5.0 (compatible; NewAI-Crawler/0.9)"
BROWSER = "Mozilla/5.0 (Macintosh) AppleWebKit/537.36 Chrome/124.0 Safari/537.36"

LINES = [
    f'1.1.1.1 - - [12/Nov/2026:10:00:01 +0800] "GET /blog/a HTTP/1.1" 200 1 "-" "{GPT}"',
    f'1.1.1.1 - - [12/Nov/2026:10:00:02 +0800] "GET /blog/b HTTP/1.1" 200 1 "-" "{GPT}"',
    f'1.1.1.1 - - [12/Nov/2026:10:00:03 +0800] "GET /blog/c HTTP/1.1" 403 1 "-" "{GPT}"',
    f'2.2.2.2 - - [12/Nov/2026:11:00:00 +0800] "GET / HTTP/1.1" 200 1 "-" "{BYTE}"',
    f'2.2.2.2 - - [13/Nov/2026:09:00:00 +0800] "GET /blog/a HTTP/1.1" 200 1 "-" "{BYTE}"',
    f'3.3.3.3 - - [13/Nov/2026:09:30:00 +0800] "GET /blog/a HTTP/1.1" 429 1 "-" "{CLAUDE_SEARCH}"',
    f'4.4.4.4 - - [13/Nov/2026:09:40:00 +0800] "GET /blog/a HTTP/1.1" 200 1 "-" "{UNKNOWN}"',
    f'5.5.5.5 - - [13/Nov/2026:09:50:00 +0800] "GET /blog/a HTTP/1.1" 200 1 "-" "{BROWSER}"',
    "这是一行坏日志，没有匹配的格式",
]


class LogCase(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self._work = G.WORK
        G.WORK = Path(self._td.name)
        self.slug = "t1"
        pdir = G.WORK / self.slug
        pdir.mkdir(parents=True)
        G.write_json(pdir / "geo.json", {
            "slug": self.slug, "market": "cn",
            "brand": {"name": "测试品牌", "site": "https://example.com"},
        })
        self.log = pdir / "access.log"
        self.log.write_text("\n".join(LINES) + "\n", "utf-8")

    def tearDown(self):
        G.WORK = self._work
        self._td.cleanup()

    def test_parse_skips_bad_lines(self):
        r = L.run(self.slug, [str(self.log)])
        self.assertTrue(r["ok"])
        self.assertEqual(r["total_lines"], 9)
        self.assertEqual(r["parsed_lines"], 8, "坏行只跳过，不中断")

    def test_bot_counts_and_block_rate(self):
        r = L.run(self.slug, [str(self.log)])
        bots = {b["key"]: b for b in r["bots"]}
        self.assertEqual(bots["GPTBot"]["hits"], 3)
        self.assertEqual(bots["GPTBot"]["unique_paths"], 3)
        self.assertAlmostEqual(bots["GPTBot"]["block_rate"], round(1 / 3, 3))
        self.assertEqual(bots["Claude-SearchBot"]["block_rate"], 1.0)
        self.assertEqual(r["ai_hits"], 6)

    def test_longest_ua_match_wins(self):
        r = L.run(self.slug, [str(self.log)])
        keys = {b["key"] for b in r["bots"]}
        self.assertIn("Claude-SearchBot", keys)
        self.assertNotIn("ClaudeBot", keys, "不能把 SearchBot 记到 ClaudeBot 名下")

    def test_browser_not_counted_and_unknown_listed(self):
        r = L.run(self.slug, [str(self.log)])
        self.assertEqual(len(r["unrecognized"]), 1)
        self.assertIn("NewAI-Crawler", r["unrecognized"][0]["ua"])
        self.assertNotIn("Chrome/124", json.dumps(r, ensure_ascii=False))

    def test_daily_series(self):
        r = L.run(self.slug, [str(self.log)])
        days = {d["date"]: d for d in r["daily"]}
        self.assertEqual(days["2026-11-12"]["hits"], 4)
        self.assertEqual(days["2026-11-13"]["hits"], 2)

    def test_outputs_written(self):
        L.run(self.slug, [str(self.log)])
        d = G.WORK / self.slug / "logs"
        self.assertTrue(any(d.glob("ai-crawl-*.json")))
        md = next(d.glob("ai-crawl-*.md")).read_text("utf-8")
        self.assertIn("AI 爬虫抓取归因", md)
        self.assertIn("GPTBot", md)

    def test_custom_ua_map_overrides(self):
        m = G.WORK / self.slug / "ua.json"
        m.write_text(json.dumps({"NewAI-Crawler": ["新引擎", "cn", "unverified", "自测"]}),
                     "utf-8")
        r = L.run(self.slug, [str(self.log)], ua_map=str(m))
        names = {b["name"] for b in r["bots"]}
        self.assertIn("新引擎", names)

    def test_missing_file(self):
        r = L.run(self.slug, [str(G.WORK / self.slug / "nope.log")])
        self.assertFalse(r["ok"])
        self.assertIn("不存在", r["error"])


if __name__ == "__main__":
    unittest.main()

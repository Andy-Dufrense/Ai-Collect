"""verify_feeds.py 的离线测试（不访问网络）。"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

TESTS_DIR = Path(__file__).resolve().parent
ROOT = TESTS_DIR.parent
sys.path.insert(0, str(ROOT / "scripts"))

import verify_feeds as vf  # noqa: E402

FIXTURES = TESTS_DIR / "fixtures"


class VerifyTests(unittest.TestCase):
    def test_short_date_format(self) -> None:
        parsed = vf.parse_date("2026-12-01")
        self.assertIsNotNone(parsed)
        self.assertEqual(parsed.date().isoformat(), "2026-12-01")

    def test_rfc822_date(self) -> None:
        parsed = vf.parse_date("Tue, 01 Dec 2026 05:22:13 +0000")
        self.assertIsNotNone(parsed)
        self.assertEqual(parsed.year, 2026)
        self.assertEqual(parsed.day, 1)

    def test_midifan_sample_with_short_dates(self) -> None:
        data = (FIXTURES / "midifan_news_sample.xml").read_bytes()
        count, latest = vf.analyze_feed(data)
        self.assertEqual(count, 3)
        self.assertIsNotNone(latest)
        self.assertEqual(latest.date().isoformat(), "2026-12-01")

    def test_gbk_forum_sample(self) -> None:
        data = (FIXTURES / "cndzq_forum_sample.xml").read_bytes()
        count, latest = vf.analyze_feed(data)
        self.assertGreater(count, 0)
        self.assertIsNotNone(latest)


if __name__ == "__main__":
    unittest.main()

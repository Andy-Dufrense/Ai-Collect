"""discover_wechat2rss.py 的离线测试（不访问网络）。"""
from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

TESTS_DIR = Path(__file__).resolve().parent
ROOT = TESTS_DIR.parent
sys.path.insert(0, str(ROOT / "scripts"))

import discover_wechat2rss as dw  # noqa: E402

FIXTURE = TESTS_DIR / "fixtures" / "list_all_chunk.lean.js"


class DiscoverTests(unittest.TestCase):
    def test_parse_fixture_directory(self) -> None:
        text = FIXTURE.read_text(encoding="utf-8")
        feeds = dw.parse_directory(text, dw.DEFAULT_INSTANCE)
        self.assertEqual(len(feeds), 395)
        names = {name for name, _ in feeds}
        self.assertIn("机器之心", names)
        self.assertNotIn("Midifan", names)
        url = dict(feeds)["机器之心"]
        self.assertTrue(url.startswith("https://wechat2rss.xlab.app/feed/"))

    def test_normalize_handles_width_space_and_case(self) -> None:
        self.assertEqual(dw.normalize_name("Ｍｉｄｉｆａｎ"), dw.normalize_name("midifan"))
        self.assertEqual(dw.normalize_name(" 机器 之心 "), dw.normalize_name("机器之心"))
        self.assertEqual(dw.normalize_name("DataWhale"), dw.normalize_name("datawhale"))

    def test_match_targets_exact_only(self) -> None:
        feeds = [
            ("机器之心", "https://example.invalid/feed/a.xml"),
            ("量子位", "https://example.invalid/feed/b.xml"),
        ]
        matched, missing = dw.match_targets(
            [("机器之心", "国内科技"), ("Midifan", "音乐科技")],
            feeds,
        )
        self.assertEqual(len(matched), 1)
        self.assertEqual(matched[0]["url"], "https://example.invalid/feed/a.xml")
        self.assertEqual(matched[0]["category"], "国内科技")
        self.assertEqual(missing, ["Midifan"])

    def test_load_targets_parses_categories(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "targets.txt"
            path.write_text(
                "# 注释行\n机器之心 | 国内科技\nMidifan\t音乐科技\nDatawhale\n",
                encoding="utf-8",
            )
            targets = dw.load_targets(path)
        self.assertEqual(
            targets,
            [
                ("机器之心", "国内科技"),
                ("Midifan", "音乐科技"),
                ("Datawhale", "国内科技"),
            ],
        )

    def test_dry_run_writes_nothing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            targets = Path(tmp) / "targets.txt"
            targets.write_text("机器之心|国内科技\nMidifan|音乐科技\n", encoding="utf-8")
            out_dir = Path(tmp) / "out"
            code = dw.main(
                [
                    "--fixture",
                    str(FIXTURE),
                    "--targets",
                    str(targets),
                    "--out-dir",
                    str(out_dir),
                    "--dry-run",
                ]
            )
            self.assertEqual(code, 0)
            self.assertFalse(out_dir.exists())


if __name__ == "__main__":
    unittest.main()

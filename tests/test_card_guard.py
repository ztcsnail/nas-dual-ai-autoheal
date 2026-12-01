import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
import card_guard


class TestCardGuard(unittest.TestCase):
    def test_feishu_ok_passes(self):
        res = card_guard.assert_feishu_ok({"code": 0, "msg": "success"}, "demo")
        self.assertEqual(res["code"], 0)

    def test_feishu_error_raises(self):
        with self.assertRaises(RuntimeError):
            card_guard.assert_feishu_ok({"code": 11246, "msg": "parse card json err"}, "demo")

    def test_raw_json_leak_raises(self):
        with self.assertRaises(RuntimeError):
            card_guard.validate_card_text("demo", '{"a": 1, "b": "raw json leak text"}', min_len=10)

    def test_traceback_leak_raises(self):
        with self.assertRaises(RuntimeError):
            card_guard.validate_card_text("demo", "Traceback (most recent call last):\n  File x.py", min_len=10)

    def test_fitness_contradiction_raises(self):
        with self.assertRaises(RuntimeError):
            card_guard.validate_fitness_card(
                {"sleep_hours": None},
                {"plan": "轻松慢跑 5 公里，保持有氧区间。", "status": "昨晚睡眠 6.8 小时略低于基线，建议稳健起步。"},
            )

    def test_fitness_missing_sleep_returns_nonfatal_hint(self):
        hint = card_guard.validate_fitness_card(
            {"sleep_hours": None},
            {"plan": "轻松慢跑 5 公里，保持有氧区间。", "status": "今早睡眠与心率数据尚未同步，近7日基线平稳。"},
        )
        self.assertIn("提醒", hint)


if __name__ == "__main__":
    unittest.main()

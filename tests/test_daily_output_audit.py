import json
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
import daily_output_audit as doa

TZ_CN = timezone(timedelta(hours=8))


class TestDailyOutputAudit(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.root = Path(self.td.name)
        self.orig_dirs = (doa.HEALTH_DIR, doa.BRIEFING_DIR, doa.STOCK_CACHE, doa.LOG_DIR, doa.PENDING_DIR, doa.DONE_DIR)
        doa.HEALTH_DIR = self.root / "health"
        doa.BRIEFING_DIR = self.root / "briefing"
        doa.STOCK_CACHE = self.root / "cache.json"
        doa.LOG_DIR = self.root / "logs"
        doa.PENDING_DIR = self.root / "heal/pending"
        doa.DONE_DIR = self.root / "heal/done"
        for d in (doa.HEALTH_DIR, doa.BRIEFING_DIR, doa.LOG_DIR, doa.PENDING_DIR, doa.DONE_DIR):
            d.mkdir(parents=True, exist_ok=True)

    def tearDown(self):
        (doa.HEALTH_DIR, doa.BRIEFING_DIR, doa.STOCK_CACHE, doa.LOG_DIR, doa.PENDING_DIR, doa.DONE_DIR) = self.orig_dirs
        self.td.cleanup()

    def test_missing_outputs_reported_as_incomplete(self):
        now = datetime(2026, 12, 1, 8, 45, tzinfo=TZ_CN)
        defects, notices = doa.audit_today(now)
        self.assertEqual(len(defects), 0)
        self.assertTrue(any("巡检不完整" in n for n in notices))

    def test_rate_limit_is_notice_while_schema_err_is_code_defect(self):
        now = datetime(2026, 12, 1, 8, 45, tzinfo=TZ_CN)
        (doa.HEALTH_DIR / "2026-12-01-运动睡眠日报.md").write_text("睡眠：7.5h\n正常", encoding="utf-8")
        (doa.BRIEFING_DIR / "2026-12-01-晨间简报.md").write_text("# 晨报\n## 三、商机\n暂无", encoding="utf-8")
        (doa.LOG_DIR / "writing_daily-2026-12-01.log").write_text("FEISHU_WRITING: code=11232 msg=rate limit\n", encoding="utf-8")
        (doa.LOG_DIR / "fitness_daily-2026-12-01.log").write_text("FEISHU_FITNESS_V3: code=11246 msg=ErrCode: 200621 parse card json err\n", encoding="utf-8")

        defects, notices = doa.audit_today(now)
        self.assertIn(("fitness_daily", "fitness_daily_nas.py"), defects)
        self.assertNotIn(("writing_daily", "writing_daily_nas.py"), defects)
        self.assertTrue(any("writing_daily" in n for n in notices))

    def test_idempotent_ticket_submission(self):
        now = datetime(2026, 12, 1, 8, 45, tzinfo=TZ_CN)
        t1 = doa.submit_heal_ticket_idempotent("fitness_daily", "fitness_daily_nas.py", ["err1", "err2"], now)
        t2 = doa.submit_heal_ticket_idempotent("fitness_daily", "fitness_daily_nas.py", ["err1"], now)
        self.assertNotEqual(t1, "already_ticketed")
        self.assertEqual(t2, "already_ticketed")
        files = list(doa.PENDING_DIR.glob("*.json"))
        self.assertEqual(len(files), 1)
        data = json.loads(files[0].read_text(encoding="utf-8"))
        self.assertIn("err2", data["error_tail"])


if __name__ == "__main__":
    unittest.main()

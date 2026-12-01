import sys
import unittest
import urllib.error
import urllib.request
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
import bid_verifier as bv


class TestBidVerifier(unittest.TestCase):
    def test_rejects_stale_2024_and_same_year_expired(self):
        today = date(2026, 12, 1)
        recs = [
            {"title": "2024历史废标", "publish_date": "2026-11-28", "url": "https://www.ccgp.gov.cn/cggg/202410/t20241010_12345.htm"},
            {"title": "2026年初过期公告", "publish_date": "2026-01-15", "url": "https://www.ccgp-hebei.gov.cn/2026/01/15/abc.html"},
            {"title": "近期有效公告", "publish_date": "2026-11-28", "url": "https://www.ccgp.gov.cn/cggg/202611/t20261128_99999.htm"},
            {"title": "无日期重定向线索", "publish_date": "", "url": "https://vertexaisearch.cloud.google.com/grounding-api-redirect/abc"},
        ]
        res = bv.verify_bid_records(recs, today, window_days=30, enable_http=False)
        self.assertEqual(len(res["rejected"]), 2)
        self.assertEqual([r["title"] for r in res["verified"]], ["近期有效公告"])
        self.assertEqual([r["title"] for r in res["unverified"]], ["无日期重定向线索"])

        md = bv.render_track_a_section(res, "2026-11-01", "2026-12-01")
        self.assertNotIn("2024历史废标", md)
        self.assertNotIn("2026年初过期公告", md)
        self.assertIn("近期有效公告", md)
        self.assertIn("[待核验] [无日期重定向线索]", md)

    def test_html_copyright_2024_not_false_positive(self):
        html = "<html><body><div>发布时间：2026-11-29</div><footer>Copyright 2024 政府采购网</footer></body></html>"
        d, raw = bv.extract_html_pub_date(html)
        self.assertEqual(d, date(2026, 11, 29))
        self.assertIn("2026-11-29", raw)

    def test_ssrf_blocks_private_ips_and_unsafe_redirects(self):
        self.assertFalse(bv.is_safe_public_url("http://127.0.0.1:8080/admin"))
        self.assertFalse(bv.is_safe_public_url("http://192.168.1.1/status"))
        self.assertFalse(bv.is_safe_public_url("file:///etc/passwd"))

        handler = bv._SafeRedirectHandler()
        req = urllib.request.Request("https://example.com/")
        with self.assertRaises(urllib.error.URLError):
            handler.redirect_request(req, None, 302, "Found", {}, "http://127.0.0.1/secret")


if __name__ == "__main__":
    unittest.main()

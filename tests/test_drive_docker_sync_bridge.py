import os
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
import drive_docker_sync_bridge as bridge


class TestDriveDockerSyncBridge(unittest.TestCase):
    def test_scan_triggers_once_preserves_mtime_and_skips_temp(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "workspace"
            root.mkdir()
            state_path = Path(td) / "state.json"
            log_path = Path(td) / "bridge.log"

            # Valid file written 10 seconds ago
            target = root / "report.xlsx"
            target.write_bytes(b"hello-excel")
            old_t = int(time.time()) - 10
            os.utime(target, (old_t, old_t))
            before_st = os.stat(target)

            # Temp and hidden files should be ignored
            (root / "~$lock.xlsx").write_bytes(b"tmp")
            (root / ".hidden").write_bytes(b"hid")
            (root / "partial.tmp").write_bytes(b"part")

            # First scan triggers exactly once
            n1 = bridge.scan_once(
                watch_root=root,
                state_path=state_path,
                log_path=log_path,
                window_sec=900,
                quiet_sec=2,
            )
            self.assertEqual(n1, 1)

            # Preserves original mtime (seconds precision) and inode
            after_st = os.stat(target)
            self.assertEqual(int(after_st.st_mtime), int(before_st.st_mtime))
            self.assertEqual(after_st.st_ino, before_st.st_ino)

            # Second scan is idempotent (0 triggers)
            n2 = bridge.scan_once(
                watch_root=root,
                state_path=state_path,
                log_path=log_path,
                window_sec=900,
                quiet_sec=2,
            )
            self.assertEqual(n2, 0)

            # Modifying file content + mtime triggers again
            target.write_bytes(b"hello-excel-v2")
            new_t = int(time.time()) - 5
            os.utime(target, (new_t, new_t))
            n3 = bridge.scan_once(
                watch_root=root,
                state_path=state_path,
                log_path=log_path,
                window_sec=900,
                quiet_sec=2,
            )
            self.assertEqual(n3, 1)


if __name__ == "__main__":
    unittest.main()

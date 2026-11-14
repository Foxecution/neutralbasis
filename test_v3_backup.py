"""V3 backup tool: MOCK sources only (a temp git repo and a temp WAL-mode SQLite on C:).
The real pilot DB is never touched here; the source-DB guard stays active."""
import os
import sqlite3
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tools import v3_backup as bk

NT = os.name == "nt"


def sh(cwd, *args):
    subprocess.run(list(args), cwd=cwd, check=True, capture_output=True)


class Sources:
    """A MOCK repo with two branches and a WAL-mode DB with un-checkpointed frames,
    its writer connection kept open (idle) like a stopped-but-not-closed process."""

    def __init__(self, tc):
        d = tempfile.TemporaryDirectory()
        tc.addCleanup(d.cleanup)
        self.base = Path(d.name)
        self.repo = self.base / "repo"
        self.repo.mkdir()
        sh(self.repo, "git", "init", "-q", "-b", "main")
        sh(self.repo, "git", "config", "user.email", "mock@example.invalid")
        sh(self.repo, "git", "config", "user.name", "mock")
        (self.repo / "a.txt").write_text("a")
        sh(self.repo, "git", "add", "a.txt")
        sh(self.repo, "git", "commit", "-q", "-m", "one")
        sh(self.repo, "git", "checkout", "-q", "-b", "v3/x")
        (self.repo / "b.txt").write_text("b")
        sh(self.repo, "git", "add", "b.txt")
        sh(self.repo, "git", "commit", "-q", "-m", "two")
        self.dbdir = self.base / "pilot" / "data"
        self.dbdir.mkdir(parents=True)
        self.db = self.dbdir / "paper.sqlite3"
        self.con = sqlite3.connect(str(self.db))
        tc.addCleanup(self.con.close)
        self.con.execute("PRAGMA journal_mode=WAL")
        self.con.execute("PRAGMA wal_autocheckpoint=0")
        self.con.execute("create table t(x)")
        self.con.executemany("insert into t values (?)", [(i,) for i in range(500)])
        self.con.commit()
        self.target = self.base / "external"


@unittest.skipUnless(NT, "Windows drive rules")
class TargetRuleTests(unittest.TestCase):
    def test_failing_disk_same_disk_and_unc_targets_are_refused(self):
        with mock.patch("v2.l2_recorder._no_reparse",
                           side_effect=AssertionError("filesystem touched")):
            for t in (r"D:\b", r"E:\b", "e:/b", r"C:\b", r"\\server\s\b", r"\\?\F:\b",
                      r"relative\b", r"F:\b:stream"):
                with self.assertRaises(bk.BackupError, msg=t):
                    bk.check_target(t)

    def test_an_external_drive_letter_passes_the_string_rules(self):
        with mock.patch("v2.l2_recorder._no_reparse") as nr:
            self.assertEqual(bk.check_target("F:/nb-backup"), r"F:\nb-backup")
            nr.assert_called_once()                            # only for the target


class PlanTests(unittest.TestCase):
    def test_plan_reads_only_and_hashes_nothing(self):
        s = Sources(self)
        with mock.patch.object(bk, "sha256_file", side_effect=AssertionError("hashed")), \
                mock.patch.object(bk.shutil, "copyfile", side_effect=AssertionError("copy")):
            p = bk.plan(repo=s.repo, db=s.db)
        self.assertEqual(set(p["heads"]), {"refs/heads/main", "refs/heads/v3/x"})
        self.assertEqual(p["commits_on_no_remote"], 2)
        self.assertGreater(p["files"]["wal"]["bytes"], 0)
        self.assertTrue(p["not_copied"][0].startswith(str(s.db) + "-shm"))
        self.assertFalse(s.target.exists())


class RunTests(unittest.TestCase):
    def run_backup(self, s, **kw):
        kw.setdefault("owner_approved", True)
        kw.setdefault("environ", {bk.APPROVAL_ENV: "1"})
        kw.setdefault("allow_same_disk", True)                 # tests only: temp on C:
        kw.setdefault("writer_check", lambda: False)
        return bk.run(str(s.target), repo=s.repo, db=s.db, stamp="T", **kw)

    def test_approval_is_required_twice(self):
        s = Sources(self)
        for kw in (dict(owner_approved=False), dict(environ={})):
            with self.assertRaises(bk.BackupError):
                self.run_backup(s, **kw)
        self.assertFalse(s.target.exists())

    def test_a_possibly_running_writer_stops_the_backup(self):
        s = Sources(self)
        for state in (True, None):
            with self.assertRaises(bk.BackupError):
                self.run_backup(s, writer_check=lambda st=state: st)

    def test_backup_verify_and_restore_round_trip(self):
        s = Sources(self)
        r = self.run_backup(s)
        b = Path(r["backup"])
        files = r["manifest"]["files"]
        self.assertEqual(set(files), {"repo-all.bundle", "paper.sqlite3",
                                      "paper.sqlite3-wal"})
        for name in ("paper.sqlite3", "paper.sqlite3-wal"):
            f = files[name]
            self.assertEqual(f["sha256"], f["source_sha_before"])
            self.assertEqual(f["sha256"], f["source_sha_after"])
        self.assertFalse((b / "paper.sqlite3-shm").exists())
        self.assertEqual(bk.verify(b)["status"], "OK")
        rt = bk.restore_test(b, s.base / "restore")
        self.assertEqual(rt["status"], "OK", rt)
        self.assertEqual(rt["quick_check"], {"paper.sqlite3": "ok"})
        con = sqlite3.connect(str(s.base / "restore" / "db" / "paper.sqlite3"))
        self.addCleanup(con.close)
        self.assertEqual(con.execute("select count(*) from t").fetchone()[0], 500)

    def test_tampering_is_detected(self):
        s = Sources(self)
        b = Path(self.run_backup(s)["backup"])
        with open(b / "paper.sqlite3-wal", "r+b") as f:
            f.seek(100)
            f.write(b"\x00\x01")
        v = bk.verify(b)
        self.assertEqual(v["status"], "FAILED")
        self.assertIn("SHA_MISMATCH paper.sqlite3-wal", v["problems"])
        self.assertEqual(bk.restore_test(b, s.base / "r2")["status"], "FAILED")

    def test_a_change_during_the_copy_fails_the_backup(self):
        s = Sources(self)

        def copy_then_write(src, dst):
            import shutil
            shutil.copyfile(src, dst)
            s.con.execute("insert into t values (999)")
            s.con.commit()                                     # source changed after copy
        with self.assertRaises(bk.BackupError) as cm:
            self.run_backup(s, copy=copy_then_write)
        self.assertIn("CONCURRENT_CHANGE", str(cm.exception))


if __name__ == "__main__":
    unittest.main()

"""Guard for the WHOLE test run: no test may open a SOURCE database - the pilot SQLite
(C:\\Users\\W10\\nb-pilot-loose) or anything on D:/E: - unless the owner opts in with
NB_V2_SOURCE_DB_TESTS=1.

Why: even sqlite "mode=ro" on a WAL database updates its -shm file. On 2026-11-14 the
pilot DB's -shm mtime changed during a full suite run, because three V2 test classes read
it. The hook below is installed when this module is imported; unittest discovery imports
every test module before running any test, so it covers the whole run. sqlite3.connect
raises its audit event BEFORE the file is opened, so a refused open touches nothing.
The tests here call the hook directly or use a C: temp sentinel: they never open the
real source DB or name D:/E: to the filesystem.
"""
import os
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

from v2 import paths

PROTECTED = set()


def _norm(db):
    s = os.fsdecode(db) if isinstance(db, (bytes, os.PathLike)) else str(db)
    if s.startswith("file:"):
        s = s[5:].split("?", 1)[0]
        if s.startswith("///"):
            s = s[3:]
        elif s.startswith("/") and len(s) > 2 and s[2] == ":":
            s = s[1:]
    if s in ("", ":memory:"):
        return None
    return os.path.normcase(os.path.normpath(s.replace("/", os.sep)))


def _hook(event, args):
    if event != "sqlite3.connect" or not args or paths.source_db_tests_allowed():
        return
    p = _norm(args[0])
    if p is None:
        return
    pl = p.lower().replace("/", "\\")
    if p in PROTECTED or pl.startswith(("d:", "e:", "\\\\?\\d:", "\\\\?\\e:")) or \
            "\\nb-pilot-loose\\" in pl:
        raise PermissionError("SOURCE_DB_GUARD: a test tried to open the source database "
                              "%r (opt in with %s=1)" % (args[0], paths.SOURCE_DB_TESTS_ENV))


PROTECTED.add(_norm(str(paths.pilot_db())))
if not getattr(sys, "_nb_source_db_guard", False):
    sys.addaudithook(_hook)
    sys._nb_source_db_guard = True


class SourceDbGuardTests(unittest.TestCase):
    def test_source_db_tests_are_opt_in(self):
        self.assertFalse(paths.source_db_tests_allowed(environ={}))
        self.assertTrue(paths.source_db_tests_allowed(environ={"NB_V2_SOURCE_DB_TESTS": "1"}))

    @unittest.skipIf(paths.source_db_tests_allowed(), "owner opted in")
    def test_the_hook_refuses_source_paths_without_opening_them(self):
        for db in (str(paths.pilot_db()),
                   "file:%s?mode=ro" % Path(paths.pilot_db()).as_posix(),
                   r"E:\NeutralBasis\data\paper.sqlite3", "file:E:/x.sqlite3?mode=ro",
                   r"D:\x.sqlite3"):
            with self.assertRaises(PermissionError, msg=db):
                _hook("sqlite3.connect", (db,))
        _hook("sqlite3.connect", (":memory:",))              # allowed
        _hook("sqlite3.connect", (r"C:\Users\W10\nb-benchmark\x\dataset.sqlite3",))

    @unittest.skipIf(paths.source_db_tests_allowed(), "owner opted in")
    def test_the_installed_hook_blocks_a_real_connect_before_the_file_exists(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        sentinel = os.path.join(d.name, "protected.sqlite3")  # C: temp, never a source
        PROTECTED.add(_norm(sentinel))
        self.addCleanup(PROTECTED.discard, _norm(sentinel))
        with self.assertRaises(PermissionError):
            sqlite3.connect(sentinel)
        self.assertFalse(os.path.exists(sentinel))            # refused before opening

    def test_source_db_test_classes_are_gated(self):
        """Every test module that names the pilot DB gates on the opt-in."""
        here = Path(__file__).resolve().parent
        for f in sorted(here.glob("test_*.py")):
            if f.name == Path(__file__).name:
                continue
            text = f.read_text(encoding="utf-8")
            if any(k in text for k in ("pilot_db()", "PILOT_DB", "closes_db()",
                                        "closes_available()")):
                self.assertTrue("source_db_tests_allowed()" in text, f.name)


if __name__ == "__main__":
    unittest.main()

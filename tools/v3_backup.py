r"""Verified physical backup of the local git commits and the C: pilot database (V3).
PREPARED, NOT RUN in V3: only `plan` was executed (read-only).

  python -m tools.v3_backup plan [--out report.json]
  python -m tools.v3_backup run --target F:\nb-backup --owner-approved     (+ NB_V3_BACKUP_APPROVED=1)
  python -m tools.v3_backup verify --backup F:\nb-backup\nb-<stamp>
  python -m tools.v3_backup restore-test --backup F:\nb-backup\nb-<stamp> --scratch C:\nb-restore-test

plan          read-only: local refs, commits on no remote, source file sizes (stat only),
              target requirements, preconditions. Hashes nothing, copies nothing.
run           needs --owner-approved AND NB_V3_BACKUP_APPROVED=1. Refuses a target on D:/E:
              (failing disk), on C: (the same disk: not a backup), UNC / device paths,
              and reparse points. Refuses while the pilot writer may be running. Then:
                1 git bundle create --all, git bundle verify, list-heads == local refs
                2 sha256(source DB, WAL) -> copy both -> sha256(copies) -> sha256(sources)
                  again; all equal or FAILED (a concurrent change). The -shm file is not
                  copied (a cache SQLite rebuilds). The source DB is never opened by
                  SQLite: it is read as bytes only.
                3 manifest.json (every file, size, sha256, source hashes before/after,
                  git heads) + manifest.json.sha256
verify        recompute every sha256 in the manifest (and the manifest's own)
restore-test  clone the bundle into an empty C: scratch folder and compare its heads;
              copy the DB + WAL there, compare sha256, and run PRAGMA quick_check on the
              COPY (never on the source)
"""
import argparse
import datetime
import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from v2 import paths  # noqa: E402

APPROVAL_ENV = "NB_V3_BACKUP_APPROVED"
FAILING_DRIVES = ("D", "E")
CHUNK = 8 * 1024 * 1024


class BackupError(RuntimeError):
    pass


# ------------------------------------------------------------------ checks
def check_target(target, allow_same_disk=False):
    """String rules first (no filesystem call), then an lstat-only reparse check."""
    s = str(target).replace("/", "\\")
    if "\x00" in s or s.startswith("\\\\"):
        raise BackupError("TARGET_REFUSED: UNC / device / long-form path %r" % target)
    if len(s) < 3 or s[1:3] != ":\\":
        raise BackupError("TARGET_NOT_ABSOLUTE: %r" % target)
    drive = s[0].upper()
    if drive in FAILING_DRIVES:
        raise BackupError("TARGET_REFUSED: %s: is the failing disk (never used)" % drive)
    if drive == "C" and not allow_same_disk:
        raise BackupError("TARGET_REFUSED: C: is the source disk; a copy there is not a "
                          "backup (choose an external disk or another medium)")
    if ":" in s[3:]:
        raise BackupError("TARGET_REFUSED: ':' after the drive in %r" % target)
    from v2.l2_recorder import _no_reparse
    try:
        _no_reparse(s)
    except ValueError as ex:
        raise BackupError("TARGET_REFUSED: %s" % ex)
    return s


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for b in iter(lambda: f.read(CHUNK), b""):
            h.update(b)
    return h.hexdigest()


def git(repo, *args):
    p = subprocess.run(["git", "-C", str(repo)] + list(args), capture_output=True,
                       text=True, timeout=600)
    if p.returncode != 0:
        raise BackupError("git %s failed: %s" % (" ".join(args), p.stderr.strip()[:300]))
    return p.stdout


def local_heads(repo):
    out = git(repo, "for-each-ref", "--format=%(objectname) %(refname)", "refs/heads",
              "refs/tags")
    return dict(reversed(line.split(" ", 1)) for line in out.splitlines() if line.strip())


def bundle_heads(repo, bundle):
    out = git(repo, "bundle", "list-heads", str(bundle))
    heads = {}
    for line in out.splitlines():
        sha, ref = line.split(" ", 1)
        if ref.startswith(("refs/heads/", "refs/tags/")):
            heads[ref] = sha
    return heads


def writer_running(pid_file, run=subprocess.run):
    """True / False / None (unknown). Read-only: tasklist query, never a signal."""
    try:
        pid = int(Path(pid_file).read_text().strip())
    except (OSError, ValueError):
        return None
    try:
        p = run(["tasklist", "/FI", "PID eq %d" % pid, "/NH"], capture_output=True,
                text=True, timeout=10)
    except Exception:                                       # noqa: BLE001
        return None
    return str(pid) in (p.stdout or "")


def sources(repo=ROOT, db=None):
    db = Path(db or paths.pilot_db())
    return dict(repo=Path(repo), db=db, wal=Path(str(db) + "-wal"),
                shm=Path(str(db) + "-shm"), pid=db.parent / "pilot.pid")


# ------------------------------------------------------------------ plan (read-only)
def plan(repo=ROOT, db=None):
    s = sources(repo, db)
    files = {}
    for k in ("db", "wal", "shm"):
        try:
            st = os.stat(s[k])
            files[k] = dict(path=str(s[k]), bytes=st.st_size, mtime=datetime.datetime.fromtimestamp(
                st.st_mtime).isoformat(timespec="seconds"))
        except OSError:
            files[k] = dict(path=str(s[k]), bytes=None, note="ABSENT")
    unpushed = git(repo, "log", "--branches", "--not", "--remotes", "--oneline").splitlines()
    return dict(
        label="backup PLAN (read-only; nothing hashed, copied or pushed)",
        heads=local_heads(repo), commits_on_no_remote=len(unpushed),
        commits_on_no_remote_list=unpushed[:50], remotes=git(repo, "remote", "-v").split("\n"),
        files=files,
        copy_set=["git bundle --all", str(s["db"]), str(s["wal"])],
        not_copied=[str(s["shm"]) + " (SQLite shared-memory cache; rebuilt on open)"],
        total_bytes=sum(f["bytes"] or 0 for k, f in files.items() if k != "shm"),
        target_rules=["an external disk or another medium named by the owner",
                      "never D:/E: (failing disk); never C: (same disk)",
                      "no UNC / device path; no junction / symlink in the target path"],
        preconditions=["owner approval: --owner-approved and %s=1" % APPROVAL_ENV,
                       "pilot writer not running (pilot.pid not a live process)",
                       "free space on the target >= 2 x total_bytes"],
        verification=["sha256 source before == copy == source after (DB and WAL)",
                      "git bundle verify; bundle heads == local heads",
                      "manifest.json + manifest.json.sha256",
                      "restore-test into an empty C: folder before relying on it"])


# ------------------------------------------------------------------ run
def run(target, repo=ROOT, db=None, owner_approved=False, environ=None,
        allow_same_disk=False, writer_check=None, stamp=None, copy=shutil.copyfile):
    env = os.environ if environ is None else environ
    if not (owner_approved and env.get(APPROVAL_ENV) == "1"):
        raise BackupError("BACKUP_NOT_APPROVED: needs --owner-approved and %s=1"
                          % APPROVAL_ENV)
    tgt = Path(check_target(target, allow_same_disk))
    s = sources(repo, db)
    alive = (writer_check or (lambda: writer_running(s["pid"])))()
    if alive is not False:
        raise BackupError("WRITER_MAY_BE_RUNNING: pilot writer state %r (must be False)"
                          % alive)
    out = tgt / ("nb-" + (stamp or datetime.datetime.now(datetime.timezone.utc)
                          .strftime("%Y%m%dT%H%M%SZ")))
    out.mkdir(parents=True, exist_ok=False)
    man = dict(created=datetime.datetime.now(datetime.timezone.utc).isoformat(
        timespec="seconds"), tool="tools/v3_backup.py", files={}, label="PAPER project "
        "backup; source files read as bytes only")
    # 1 code
    bundle = out / "repo-all.bundle"
    git(repo, "bundle", "create", str(bundle), "--all")
    git(repo, "bundle", "verify", str(bundle))
    heads, bheads = local_heads(repo), bundle_heads(repo, bundle)
    if heads != bheads:
        raise BackupError("BUNDLE_HEADS_DIFFER: %s" % sorted(set(heads.items()) ^
                                                             set(bheads.items())))
    man["git_heads"] = heads
    man["files"]["repo-all.bundle"] = dict(bytes=bundle.stat().st_size,
                                           sha256=sha256_file(bundle), source=str(repo))
    # 2 database + WAL, together
    for key in ("db", "wal"):
        src = s[key]
        if not src.exists():
            if key == "wal":
                man["files"]["wal"] = dict(note="ABSENT at backup time")
                continue
            raise BackupError("SOURCE_MISSING %s" % src)
        before = sha256_file(src)
        dst = out / src.name
        copy(str(src), str(dst))
        with open(dst, "rb+") as f:
            os.fsync(f.fileno())
        got, after = sha256_file(dst), sha256_file(src)
        if not (before == got == after):
            raise BackupError("CONCURRENT_CHANGE_OR_COPY_ERROR %s: before %s copy %s "
                              "after %s" % (src.name, before[:12], got[:12], after[:12]))
        man["files"][src.name] = dict(bytes=dst.stat().st_size, sha256=got, source=str(src),
                                      source_sha_before=before, source_sha_after=after)
    # 3 manifest
    mpath = out / "manifest.json"
    mpath.write_text(json.dumps(man, indent=1), encoding="utf-8")
    (out / "manifest.json.sha256").write_text(sha256_file(mpath) + "\n", encoding="utf-8")
    return dict(status="OK", backup=str(out), manifest=man)


# ------------------------------------------------------------------ verify / restore
def verify(backup):
    b = Path(backup)
    mpath = b / "manifest.json"
    problems = []
    want = (b / "manifest.json.sha256").read_text(encoding="utf-8").strip()
    if sha256_file(mpath) != want:
        problems.append("MANIFEST_SHA_MISMATCH")
    man = json.loads(mpath.read_text(encoding="utf-8"))
    for name, f in man["files"].items():
        if "sha256" not in f:
            continue
        p = b / name
        if not p.exists():
            problems.append("MISSING %s" % name)
        elif sha256_file(p) != f["sha256"]:
            problems.append("SHA_MISMATCH %s" % name)
    return dict(status="OK" if not problems else "FAILED", problems=problems)


def restore_test(backup, scratch, repo_for_git=ROOT):
    b, sc = Path(backup), Path(scratch)
    v = verify(b)
    if v["status"] != "OK":
        return dict(v, status="FAILED", step="verify")
    s = str(sc).replace("/", "\\")
    if os.name == "nt" and not s.lower().startswith("c:\\"):
        raise BackupError("SCRATCH_NOT_ON_C: %r" % scratch)
    if sc.exists() and any(sc.iterdir()):
        raise BackupError("SCRATCH_NOT_EMPTY: %s" % sc)
    sc.mkdir(parents=True, exist_ok=True)
    man = json.loads((b / "manifest.json").read_text(encoding="utf-8"))
    clone = sc / "repo"
    p = subprocess.run(["git", "clone", "--quiet", "--mirror", str(b / "repo-all.bundle"),
                        str(clone)], capture_output=True, text=True, timeout=600)
    if p.returncode != 0:
        return dict(status="FAILED", step="clone", error=p.stderr[:300])
    heads = local_heads(clone)
    if heads != man["git_heads"]:
        return dict(status="FAILED", step="heads", diff=sorted(set(heads.items()) ^
                                                                set(man["git_heads"].items())))
    dbs = [n for n, f in man["files"].items() if n.endswith((".sqlite3", ".db"))]
    checks = {}
    for name in dbs:
        dbdir = sc / "db"
        dbdir.mkdir(exist_ok=True)
        for n in (name, name + "-wal"):
            if (b / n).exists():
                shutil.copyfile(b / n, dbdir / n)
                if sha256_file(dbdir / n) != man["files"][n]["sha256"]:
                    return dict(status="FAILED", step="db_copy", file=n)
        con = sqlite3.connect(str(dbdir / name))           # the restored COPY only
        try:
            checks[name] = con.execute("PRAGMA quick_check").fetchone()[0]
        finally:
            con.close()
        if checks[name] != "ok":
            return dict(status="FAILED", step="quick_check", result=checks)
    return dict(status="OK", heads=len(heads), quick_check=checks)


def main(argv=None):
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd")
    p = sub.add_parser("plan")
    p.add_argument("--out")
    r = sub.add_parser("run")
    r.add_argument("--target", required=True)
    r.add_argument("--owner-approved", action="store_true")
    v = sub.add_parser("verify")
    v.add_argument("--backup", required=True)
    t = sub.add_parser("restore-test")
    t.add_argument("--backup", required=True)
    t.add_argument("--scratch", required=True)
    a = ap.parse_args(argv)
    if a.cmd in (None, "plan"):
        rep = plan()
        if getattr(a, "out", None):
            Path(a.out).parent.mkdir(parents=True, exist_ok=True)
            Path(a.out).write_text(json.dumps(rep, indent=1), encoding="utf-8")
    elif a.cmd == "run":
        rep = run(a.target, owner_approved=a.owner_approved)
    elif a.cmd == "verify":
        rep = verify(a.backup)
    else:
        rep = restore_test(a.backup, a.scratch)
    print(json.dumps(rep, indent=1, default=str))
    return 0 if rep.get("status", "OK") == "OK" or a.cmd in (None, "plan") else 1


if __name__ == "__main__":
    sys.exit(main())

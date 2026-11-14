r"""Phase C preflight: can this machine record synchronized L2 for 7 days? READ-ONLY.

  python -m tools.v3_preflight --out reports\pricegap_v3\preflight_phase_c.json

What it does (local queries only; no network, no service change, no recorder start):
  clock     `w32tm /query /status` and `sc query w32time` (both read-only). The clock
            OFFSET needs an NTP query (network) and is reported UNKNOWN.
  disk      shutil.disk_usage on C:\ only, and the sizes of the known C: data folders.
            D: and E: are one failing disk: never named to the filesystem, not even for
            metadata.
  ram/cpu   GlobalMemoryStatusEx / os.cpu_count (v2.control.doctor.memory)
  capacity  7-day estimates (v2.l2_recorder.estimate_capacity) against the C: free space
            minus the recorder's free-space floor
  behaviour what the recorder does when the disk fills (from the code and its tests)
  backup    what exists, what has no copy, and the restore check
Nothing is written except the --out report.
"""
import argparse
import datetime
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from v2 import l2_recorder  # noqa: E402
from v2.control.doctor import decode_console, memory  # noqa: E402

C_DRIVE = "C:\\"
DATA_DIRS = (r"C:\Users\W10\nb-benchmark", r"C:\Users\W10\nb-verify",
             r"C:\Users\W10\nb-pilot-loose")
MIN_FREE_GB = 5.0              # L2Store default free-space floor
QUOTA_GB = 8.0                 # L2Store default quota
SCENARIOS = {                  # ASSUMED rates: no venue rate was measured on this machine
    "low (2 pairs, snapshots 1/s, 20 levels)": dict(markets=4, msgs_per_s=1,
                                                    bytes_per_frame=1500, gzip_ratio=8),
    "mid (2 pairs, deltas 5/s)": dict(markets=4, msgs_per_s=5, bytes_per_frame=1880,
                                      gzip_ratio=6),
    "high (5 pairs, deltas 20/s)": dict(markets=10, msgs_per_s=20, bytes_per_frame=2880,
                                        gzip_ratio=5),
}


def clock(run=subprocess.run):
    out = dict(offset_s=None, offset_note="UNKNOWN: measuring the offset needs an NTP "
               "query (network), not done in this phase")
    try:
        st = run(["w32tm", "/query", "/status"], capture_output=True, timeout=5)
        text = decode_console(st.stdout) + decode_console(st.stderr)
        out["w32tm_exit"] = st.returncode
        out["w32tm"] = " ".join(text.split())[:300]
        last = next((ln.split(":", 1)[1].strip() for ln in text.splitlines()
                     if ln.startswith("Last Successful Sync Time")), None)
        src = next((ln.split(":", 1)[1].strip() for ln in text.splitlines()
                    if ln.startswith("Source")), None)
        out.update(last_sync=last, source=src)
    except Exception as ex:                       # noqa: BLE001
        out.update(w32tm_exit=None, w32tm="failed: %s" % ex, last_sync=None, source=None)
    try:
        sc = run(["sc", "query", "w32time"], capture_output=True, timeout=5)
        text = decode_console(sc.stdout)
        state = next((ln.split(":", 1)[1].split() for ln in text.splitlines()
                      if ln.strip().startswith("STATE")), None)
        # the numeric code is language independent: 1 STOPPED, 4 RUNNING
        out["service"] = {"1": "STOPPED", "4": "RUNNING"}.get(state[0], state[-1]) \
            if state else "UNKNOWN"
    except Exception as ex:                       # noqa: BLE001
        out["service"] = "UNKNOWN (%s)" % ex
    synced = out.get("w32tm_exit") == 0 and bool(out.get("last_sync")) and \
        "unspecified" not in str(out.get("last_sync")).lower()
    out["synced"] = synced
    out["verdict"] = "OK_OFFSET_UNKNOWN" if synced else "BLOCKER"
    out["recorder_effect"] = ("a session header with synced=False makes every replay "
                              "RECORDED_DEGRADED (CLOCK_UNVERIFIED): no evidence")
    return out


def folder_bytes(path):
    total = files = 0
    for dirpath, _, names in os.walk(path):
        for n in names:
            try:
                total += os.stat(os.path.join(dirpath, n)).st_size
                files += 1
            except OSError:
                pass
    return total, files


def disk(usage=shutil.disk_usage, sizes=folder_bytes):
    du = usage(C_DRIVE)
    data = {}
    for d in DATA_DIRS:
        if os.path.isdir(d):
            b, n = sizes(d)
            data[d] = dict(gb=round(b / 1e9, 2), files=n)
        else:
            data[d] = "ABSENT"
    return dict(drive=C_DRIVE, total_gb=round(du.total / 1e9, 1),
                free_gb=round(du.free / 1e9, 1), used_pct=round(100 * du.used / du.total, 1),
                data_dirs=data, note="D:/E: not queried (failing disk; owner rule)")


def capacity(free_gb):
    usable = max(0.0, free_gb - MIN_FREE_GB)
    out = {}
    for name, kw in SCENARIOS.items():
        e = l2_recorder.estimate_capacity(days=7, **kw)
        gb = e["stored_bytes"] / 1e9
        out[name] = dict(assumptions=kw, gb_per_day=round(gb / 7, 2), gb_7d=round(gb, 2),
                         fits_free_space=gb <= usable, fits_default_quota=gb <= QUOTA_GB,
                         label=e["label"])
    return dict(usable_gb=round(usable, 1), min_free_floor_gb=MIN_FREE_GB,
                default_quota_gb=QUOTA_GB, scenarios=out)


def compute():
    tot, avail = memory()
    return dict(cpu_logical=os.cpu_count(), ram_total_gb=None if tot is None else round(tot, 1),
                ram_free_gb=None if avail is None else round(avail, 1),
                need="recorder: books of a few markets + one open gzip segment (tens of MB);"
                     " replay keeps <= 7 d of 60 s snapshots per pair (~10k)",
                verdict="OK" if avail is None or avail >= 0.5 else "LOW")


DISK_FULL = [
    "quota (default 8 GB of segments): writing stops, a DISK_QUOTA gap is recorded, the "
    "open segment is sealed, NOTHING is deleted (test_l2_recorder: "
    "test_quota_stops_writing_and_deletes_nothing)",
    "free-space floor (default 5 GB on C:): v2.recorder refuses writes and records a "
    "'disk guard' gap; it resumes when space returns (test_low_free_space_guard_...)",
    "write error (ENOSPC or any OSError): the store stops for good (fail-closed), records "
    "a WRITE_ERROR gap if it still can; a restart seals and verifies (test_a_write_error_...)",
    "crash / power loss: the open .part segment is sealed as 'recovered' on restart, a "
    "torn tail is read as far as it decodes; verify_store reports DEGRADED and every "
    "replay of it is RECORDED_DEGRADED (test_restart_after_a_crash_...)",
    "retention: only by explicit apply_retention(), by the manifest's record times (not "
    "file mtimes, which a copy or restore changes), only manifest-listed sealed segments",
]

BACKUP = dict(
    exists=[
        "code: git; branch v3/pricegap is LOCAL ONLY (not pushed: owner rule) -> its "
        "commits exist only on this C: disk",
        "pilot extract dataset.sqlite3 (read-only copy on C:, SHA-256 recorded)",
    ],
    no_copy=[
        "C:\\Users\\W10\\nb-benchmark (reports, E0/E1 results): no second copy known",
        "E: engine DB (29.6 GB, failing disk): NO backup (not re-checked: E: access "
        "forbidden in this phase)",
        "a future L2 store: none yet",
    ],
    plan=[
        "before recording: copy the repo bundle (git bundle --all) and nb-benchmark to a "
        "second medium the owner chooses (external disk or cloud) - owner decision",
        "during recording: copy each SEALED segment plus manifest.jsonl daily; the "
        "manifest's sha256 lets the copy be verified without trusting it",
        "restore test: restore to an empty C: folder, run verify_store (must be OK) and "
        "StoreReplay twice (identical stream digest) before any use",
        "never back up into or out of D:/E:",
    ])


def run(out=None):
    d = disk()
    rep = dict(label="Phase C preflight (read-only local checks; no network)",
               at=datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds"),
               clock=clock(), disk=d, capacity=capacity(d["free_gb"]), compute=compute(),
               disk_full_behaviour=DISK_FULL, backup=BACKUP)
    blockers = []
    if rep["clock"]["verdict"] != "OK_OFFSET_UNKNOWN":
        blockers.append("CLOCK: Windows Time not synchronized (service %s)"
                        % rep["clock"].get("service"))
    blockers.append("CLOCK_OFFSET: UNKNOWN until an approved NTP measurement")
    if not any(s["fits_free_space"] for s in rep["capacity"]["scenarios"].values()):
        blockers.append("DISK: no scenario fits C: free space")
    rep["blockers"] = blockers
    if out:
        Path(out).parent.mkdir(parents=True, exist_ok=True)
        Path(out).write_text(json.dumps(rep, indent=1, ensure_ascii=False), encoding="utf-8")
    return rep


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--out")
    a = ap.parse_args(argv)
    rep = run(a.out)
    print(json.dumps(dict(clock={k: rep["clock"].get(k) for k in ("service", "synced",
                                                                    "last_sync", "verdict")},
                          disk={k: rep["disk"][k] for k in ("free_gb", "total_gb", "used_pct")},
                          compute=rep["compute"], capacity={k: (v["gb_7d"], v["fits_free_space"])
                                                            for k, v in rep["capacity"]
                                                            ["scenarios"].items()},
                          blockers=rep["blockers"]), indent=1, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())

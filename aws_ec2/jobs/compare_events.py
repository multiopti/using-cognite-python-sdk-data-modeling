"""
Phase-3 gate: compare the Production Report events the EC2 jobs wrote (origin='ec2') with CDF's, shift by shift.
Only shifts both reconcilers have closed are compared (shift end + 25 min); hours computed on the hour differ by
design until then (CDF's 5-min transformation lag).

    python aws_ec2/jobs/compare_events.py --from 2026-12-17 [--to 2026-12-19] [--db local copy] [--show 20]

Without --db it takes a consistent snapshot of ming.db from the EC2 (SQLite online backup inside the jobs
container), copies it to the scratch file given by --snapshot (default data_exports/ming/snapshot.db) and uses that.
Compared: start/end time, description, asset ids and every metadata field, as strings (exactly what Grafana/S3 see).
"""
import argparse
import json
import os
import sqlite3
import subprocess
import sys
from collections import defaultdict
from datetime import datetime, timedelta, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.abspath(os.path.join(HERE, "..", ".."))
LOCAL = timezone(timedelta(hours=-4))
KEY = os.path.expanduser("~/.ssh/Stack_MING.pem")
HOST = "ubuntu@3.134.200.110"


def snapshot(dest):
    py = ("import sqlite3; d=sqlite3.connect('/data/snapshot.db'); "
          "sqlite3.connect('/data/ming.db').backup(d); d.close()")
    remote = (f'docker exec jobs python -c "{py}" && docker cp jobs:/data/snapshot.db /tmp/snapshot.db '
              f'&& docker exec jobs rm -f /data/snapshot.db')
    subprocess.run(["ssh", "-i", KEY, HOST, remote], check=True)
    os.makedirs(os.path.dirname(dest), exist_ok=True)
    subprocess.run(["scp", "-q", "-i", KEY, f"{HOST}:/tmp/snapshot.db", dest], check=True)
    subprocess.run(["ssh", "-i", KEY, HOST, "rm -f /tmp/snapshot.db"], check=True)


def comparable(ext_id, start, end, desc, asset_ids, meta):
    return {"start_time": start, "end_time": end, "description": desc,
            "asset_ids": list(asset_ids or []), **{f"metadata.{k}": str(v) for k, v in (meta or {}).items()}}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--from", dest="d0", required=True, help="first shift date, YYYY-MM-DD")
    ap.add_argument("--to", dest="d1", help="last shift date (default: same as --from)")
    ap.add_argument("--db", help="use this ming.db copy instead of taking a snapshot from the EC2")
    ap.add_argument("--snapshot", default=os.path.join(REPO, "data_exports", "ming", "snapshot.db"))
    ap.add_argument("--show", type=int, default=20, help="how many differing events to print")
    a = ap.parse_args()

    db = a.db
    if not db:
        snapshot(a.snapshot)
        db = a.snapshot
    con = sqlite3.connect(db)
    con.row_factory = sqlite3.Row

    d0 = datetime.strptime(a.d0, "%Y-%m-%d").replace(hour=6, tzinfo=LOCAL)
    d1 = datetime.strptime(a.d1 or a.d0, "%Y-%m-%d").replace(hour=6, tzinfo=LOCAL) + timedelta(days=1)
    closed_before = datetime.now(LOCAL) - timedelta(minutes=25)    # shift end must be before this
    rows = con.execute("SELECT * FROM events WHERE type = 'Production Report' AND origin = 'ec2' "
                       "AND start_time >= ? AND start_time < ?",
                       (int(d0.timestamp() * 1000), int(d1.timestamp() * 1000))).fetchall()

    def shift_of(ext_id):
        parts = ext_id.split("_")          # report_<code>_<yyyymmdd>_<day|night>_entry_<nn>
        return parts[-4], parts[-3]

    ec2 = {}
    skipped_open = 0
    for r in rows:
        date_str, shift = shift_of(r["external_id"])
        sd = datetime.strptime(date_str, "%Y%m%d").replace(tzinfo=LOCAL)
        end = sd.replace(hour=18) if shift == "day" else sd.replace(hour=6) + timedelta(days=1)
        if end > closed_before:
            skipped_open += 1
            continue
        ec2[r["external_id"]] = comparable(r["external_id"], r["start_time"], r["end_time"], r["description"],
                                           json.loads(r["asset_ids"] or "[]"), json.loads(r["metadata"] or "{}"))

    sys.path.insert(0, os.path.join(REPO, "streamlit"))
    from cdf_auth import get_client
    client = get_client()
    cdf = {}
    ids = sorted(ec2)
    for i in range(0, len(ids), 1000):
        for e in client.events.retrieve_multiple(external_ids=ids[i:i + 1000], ignore_unknown_ids=True):
            cdf[e.external_id] = comparable(e.external_id, e.start_time, e.end_time, e.description, e.asset_ids,
                                            e.metadata)

    per_shift = defaultdict(lambda: [0, 0, 0])      # identical, different, missing in CDF
    diffs = []
    for xid in ids:
        k = shift_of(xid)
        if xid not in cdf:
            per_shift[k][2] += 1
            continue
        a_, b_ = cdf[xid], ec2[xid]
        fields = sorted(f for f in set(a_) | set(b_) if a_.get(f) != b_.get(f))
        if fields:
            per_shift[k][1] += 1
            diffs.append((xid, {f: (a_.get(f), b_.get(f)) for f in fields}))
        else:
            per_shift[k][0] += 1

    print(f"EC2 events compared: {len(ids)} (skipped {skipped_open} in shifts not yet reconciled)")
    print(f"{'shift':<16}{'identical':>10}{'different':>10}{'not in CDF':>11}")
    for (d, s), (same, diff, miss) in sorted(per_shift.items()):
        print(f"{d} {s:<7}{same:>10}{diff:>10}{miss:>11}")
    for xid, f in diffs[:a.show]:
        print("DIFF", xid, "(cdf, ec2):", f)
    tot = [sum(v[i] for v in per_shift.values()) for i in range(3)]
    print(f"TOTAL identical {tot[0]}, different {tot[1]}, not in CDF {tot[2]}")
    return 0 if tot[1] == tot[2] == 0 else 1


if __name__ == "__main__":
    sys.exit(main())

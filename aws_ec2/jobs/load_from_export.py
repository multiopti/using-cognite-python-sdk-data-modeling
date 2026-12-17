"""
Build the jobs' SQLite file (events, assets, time-series metadata) from the CDF export, plus the events CDF wrote or
updated after the export. Runs on the PC (needs the CDF .env for the delta); the file is then copied to the EC2.

    python aws_ec2/jobs/load_from_export.py <export dir> <out .db> [--no-delta]

Ids, created and last-updated times are kept as CDF had them. Events are tagged origin='cdf_export' or 'cdf'.
Re-running on an existing file only adds or updates (by external_id), never deletes.
"""
import argparse
import json
import os
import sys
from datetime import datetime, timedelta, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

from cognite.client.data_classes import Asset, Event, TimeSeries  # noqa: E402

from ming_client import connect, insert_timeseries, upsert_events  # noqa: E402


def jsonl(path):
    with open(path, encoding="utf-8") as f:
        for line in f:
            if line.strip():
                yield json.loads(line)


def load_assets(con, path):
    rows = []
    for d in jsonl(path):
        a = Asset._load(d)
        rows.append((a.id, a.external_id, a.name, a.parent_id, a.root_id, a.description, a.data_set_id,
                     json.dumps(a.metadata or {}, ensure_ascii=False, sort_keys=True), a.source, a.created_time,
                     a.last_updated_time))
    con.execute("BEGIN")
    con.executemany("INSERT OR REPLACE INTO assets (id, external_id, name, parent_id, root_id, description, "
                    "data_set_id, metadata, source, created_time, last_updated_time) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                    rows)
    con.execute("COMMIT")
    return len(rows)


def load_export(con, export_dir):
    n_assets = load_assets(con, os.path.join(export_dir, "assets.jsonl"))
    ts = [TimeSeries._load(d) for d in jsonl(os.path.join(export_dir, "timeseries.jsonl"))]
    n_ts = len(insert_timeseries(con, ts, keep_times=True))
    evs = [Event._load(d) for d in jsonl(os.path.join(export_dir, "events.jsonl"))]
    upsert_events(con, evs, origin="cdf_export", keep_times=True)
    print(f"export: {n_assets} assets, {n_ts} new time series, {len(evs)} events")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("export_dir")
    ap.add_argument("out_db")
    ap.add_argument("--no-delta", action="store_true", help="skip reading events changed in CDF after the export")
    ap.add_argument("--delta-only", action="store_true",
                    help="only the events changed in CDF after the export (the export is already in out_db); "
                         "re-loading all 100k events into an existing file is slow")
    a = ap.parse_args()

    con = connect(a.out_db)
    if not a.delta_only:
        load_export(con, a.export_dir)

    if not a.no_delta:
        client = cdf_client()
        manifest = json.load(open(os.path.join(a.export_dir, "manifest.json"), encoding="utf-8"))
        # "started" is the PC's local time (UTC-4); go back 2 h more to be safe (re-loading an event is harmless)
        started = datetime.fromisoformat(manifest["started"]).replace(tzinfo=timezone(timedelta(hours=-4)))
        since = int((started - timedelta(hours=2)).timestamp() * 1000)
        delta = list(client.events.list(last_updated_time={"min": since}, limit=None))
        upsert_events(con, delta, origin="cdf", keep_times=True)
        print(f"delta from CDF (updated since {datetime.fromtimestamp(since / 1000, timezone.utc):%Y-%m-%d %H:%M} "
              f"UTC): {len(delta)} events")

    for t in ("assets", "timeseries", "events"):
        print(f"  {t}: {con.execute(f'SELECT COUNT(*) FROM {t}').fetchone()[0]} rows")
    con.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    con.close()


def cdf_client():
    """Same auth as utils/export_cdf.py: streamlit/cdf_auth.py (.env client credentials)."""
    sys.path.insert(0, os.path.join(HERE, "..", "..", "streamlit"))
    from cdf_auth import get_client
    return get_client()


if __name__ == "__main__":
    main()

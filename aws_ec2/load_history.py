"""
Loads the CDF export's datapoints (one Parquet per series) into the EC2's InfluxDB (measurement `ts`, tag `xid`,
field `value`, ms precision), the same shape the Node-RED ingestion flow writes. Optionally fills the gap between the
export and the live ingestion straight from CDF (--gap-from/--gap-to, ISO UTC).

Idempotent: InfluxDB overwrites a point with the same measurement, tag and time, so a re-run or an overlap is harmless.
Needs an SSH tunnel to the EC2's InfluxDB, which this script opens itself.

Run (from cognite-sdk/):
    ..\\myenv\\Scripts\\python aws_ec2\\load_history.py data_exports\\cdf_export_20261216_2009
    ..\\myenv\\Scripts\\python aws_ec2\\load_history.py data_exports\\cdf_export_20261216_2009 --gap-from 2026-12-17T00:00:00 --gap-to 2026-12-17T01:30:00
"""
import argparse
import gzip
import json
import re
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import pyarrow.parquet as pq
import requests

HERE = Path(__file__).parent
ENV = dict(l.strip().split("=", 1) for l in open(HERE / ".env", encoding="utf-8") if "=" in l)
PORT = 18086
URL = f"http://127.0.0.1:{PORT}/api/v2/write?org=ingedaca&bucket=superenvases&precision=ms"
HDR = {"Authorization": f"Token {ENV['INFLUX_ADMIN_TOKEN']}", "Content-Encoding": "gzip",
       "Content-Type": "text/plain; charset=utf-8"}
BATCH = 100_000


def esc(tag):
    return tag.replace(" ", r"\ ").replace(",", r"\,").replace("=", r"\=")


def write(lines):
    body = gzip.compress("\n".join(lines).encode("utf-8"))
    for attempt in range(1, 6):
        try:
            r = requests.post(URL, data=body, headers=HDR, timeout=120)
            if r.status_code == 204:
                return
            raise RuntimeError(f"HTTP {r.status_code}: {r.text[:300]}")
        except Exception as e:  # noqa: BLE001
            print(f"  retry {attempt}: {e}", flush=True)
            if attempt == 5:
                raise
            time.sleep(5 * attempt)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("export_dir")
    ap.add_argument("--gap-from")
    ap.add_argument("--gap-to")
    ap.add_argument("--skip-parquet", action="store_true")
    a = ap.parse_args()
    export = Path(a.export_dir)
    meta = [json.loads(l) for l in open(export / "timeseries.jsonl", encoding="utf-8")]
    numeric = {m["externalId"] for m in meta if m.get("externalId") and not m.get("isString")}

    tunnel = subprocess.Popen(["ssh", "-i", str(Path.home() / ".ssh" / "Stack_MING.pem"), "-N", "-o", "ExitOnForwardFailure=yes",
                               "-L", f"{PORT}:127.0.0.1:8086", "ubuntu@3.134.200.110"])
    time.sleep(4)
    t0 = time.time()
    total = 0
    try:
        if not a.skip_parquet:
            buf = []
            files = sorted((export / "datapoints").glob("*.parquet"))
            by_file = {re.sub(r'[<>:"/\\|?*\s]+', "_", x)[:150]: x for x in numeric}  # same name as export_cdf.safe()
            for i, f in enumerate(files, 1):
                xid = by_file.get(f.name[:-len(".parquet")])
                if xid is None:
                    continue
                tb = pq.read_table(f)
                ts, vs = tb.column("timestamp_ms").to_pylist(), tb.column("value").to_pylist()
                tag = esc(xid)
                buf.extend(f"ts,xid={tag} value={float(v)!r} {t}" for t, v in zip(ts, vs) if v is not None)
                while len(buf) >= BATCH:
                    write(buf[:BATCH]); total += BATCH; buf = buf[BATCH:]
                if i % 50 == 0:
                    print(f"[{time.time() - t0:5.0f}s] {i}/{len(files)} series, {total:,} points written", flush=True)
            if buf:
                write(buf); total += len(buf)
            print(f"[{time.time() - t0:5.0f}s] parquet done: {total:,} points", flush=True)
        if a.gap_from:
            sys.path.insert(0, str(HERE.parent / "streamlit"))
            from cdf_auth import get_client
            c = get_client()
            xs = sorted(numeric)
            n = 0
            for k in range(0, len(xs), 100):
                for d in c.time_series.data.retrieve(external_id=xs[k:k + 100], start=datetime.fromisoformat(a.gap_from).replace(tzinfo=timezone.utc), end=datetime.fromisoformat(a.gap_to).replace(tzinfo=timezone.utc),
                                                     ignore_unknown_ids=True, limit=None):
                    ts = [int(x.timestamp() * 1000) if hasattr(x, "timestamp") else int(x) for x in d.timestamp]
                    lines = [f"ts,xid={esc(d.external_id)} value={float(v)!r} {t}" for t, v in zip(ts, d.value) if v is not None]
                    for j in range(0, len(lines), BATCH):
                        write(lines[j:j + BATCH])
                    n += len(lines)
            total += n
            print(f"[{time.time() - t0:5.0f}s] gap {a.gap_from}..{a.gap_to} from CDF: {n:,} points", flush=True)
    finally:
        tunnel.terminate()
    print(f"DONE: {total:,} points in {time.time() - t0:.0f}s")


if __name__ == "__main__":
    main()

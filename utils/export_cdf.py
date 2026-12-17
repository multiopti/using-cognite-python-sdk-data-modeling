"""
Full export of the CDF project before the trial closes (phase 1 of the CDF -> EC2/MING migration, see TODO.md).

Writes everything to data_exports/cdf_export_<YYYYMMDD_HHMM>/ (git-ignored), then the caller uploads it to S3:

    manifest.json                 counts per resource, CDF vs export, and the time range of the datapoints
    timeseries.jsonl              metadata of every time series
    datapoints/<external_id>.parquet   all raw datapoints of each series (timestamp UTC ms, value)
    events.jsonl                  every event, all fields
    assets.jsonl, datasets.jsonl
    raw/<db>.<table>.jsonl.gz     every RAW table
    files/<id>_<name> + files.jsonl   every file's bytes and metadata
    transformations.json          query, destination and schedule of every transformation
    functions.json                functions + schedules, if this account may read them

Read-only against CDF. Resumable: a datapoints file that already exists is skipped.

Run:
    E:\\source\\repos\\streamlit\\myenv\\Scripts\\python utils\\export_cdf.py [out_dir]
"""
import gzip
import json
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import pyarrow as pa
import pyarrow.parquet as pq

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "streamlit"))
from cdf_auth import get_client  # noqa: E402

OUT = Path(sys.argv[1]) if len(sys.argv) > 1 else REPO / "data_exports" / f"cdf_export_{datetime.now():%Y%m%d_%H%M}"
OUT.mkdir(parents=True, exist_ok=True)
c = get_client()
manifest = {"started": datetime.now().isoformat(), "project": c.config.project}
t0 = time.time()


def log(msg):
    print(f"[{time.time() - t0:6.0f}s] {msg}", flush=True)


def dump(obj):
    d = obj.dump(camel_case=True) if hasattr(obj, "dump") else obj
    return json.dumps(d, ensure_ascii=False, default=str)


def safe(name):
    return re.sub(r'[<>:"/\\|?*\s]+', "_", str(name))[:150]


def retry(fn, *a, **kw):
    for attempt in range(1, 6):
        try:
            return fn(*a, **kw)
        except Exception as e:  # noqa: BLE001
            log(f"  retry {attempt}: {type(e).__name__}: {str(e)[:150]}")
            if attempt == 5:
                raise
            time.sleep(10 * attempt)


# --- metadata -------------------------------------------------------------------------------------------
for name, lister in [("datasets", lambda: c.data_sets.list(limit=None)),
                     ("assets", lambda: c.assets.list(limit=None)),
                     ("events", lambda: c.events.list(limit=None))]:
    items = retry(lister)
    with open(OUT / f"{name}.jsonl", "w", encoding="utf-8") as f:
        for it in items:
            f.write(dump(it) + "\n")
    manifest[name] = {"exported": len(items)}
    log(f"{name}: {len(items):,}")
manifest["events"]["cdf_count"] = c.events.aggregate_count()
manifest["assets"]["cdf_count"] = c.assets.aggregate_count()

ts_list = retry(c.time_series.list, limit=None)
with open(OUT / "timeseries.jsonl", "w", encoding="utf-8") as f:
    for t in ts_list:
        f.write(dump(t) + "\n")
log(f"timeseries: {len(ts_list):,}")

# --- datapoints -----------------------------------------------------------------------------------------
dp_dir = OUT / "datapoints"
dp_dir.mkdir(exist_ok=True)
total = 0
cdf_total = 0
tmin = tmax = None
per_series = {}
for i, t in enumerate(ts_list, 1):
    key = t.external_id or f"id_{t.id}"
    path = dp_dir / f"{safe(key)}.parquet"
    cnt = retry(c.time_series.data.retrieve, id=t.id, start=0, end="now", aggregates="count", granularity="3650d")
    expected = int(sum(cnt.count or [])) if cnt is not None and len(cnt) else 0
    cdf_total += expected
    if path.exists():
        n = pq.read_metadata(path).num_rows
    else:
        arr = retry(c.time_series.data.retrieve_arrays, id=t.id, start=0, end="now", limit=None)
        ts_ms = arr.timestamp.astype("datetime64[ms]").astype("int64") if len(arr) else []
        values = list(arr.value) if len(arr) else []
        table = pa.table({"timestamp_ms": pa.array(ts_ms, pa.int64()),
                          "value": pa.array(values, pa.string() if t.is_string else pa.float64())})
        pq.write_table(table, path, compression="zstd")
        n = table.num_rows
        if n:
            lo, hi = int(ts_ms[0]), int(ts_ms[-1])
            tmin = lo if tmin is None else min(tmin, lo)
            tmax = hi if tmax is None else max(tmax, hi)
    total += n
    per_series[key] = {"exported": n, "cdf_count": expected}
    if n != expected:
        log(f"  MISMATCH {key}: exported {n:,} vs CDF count {expected:,}")
    if i % 50 == 0 or i == len(ts_list):
        log(f"datapoints: {i}/{len(ts_list)} series, {total:,} points")
manifest["timeseries"] = {"exported": len(ts_list), "cdf_count": c.time_series.aggregate_count()}
manifest["datapoints"] = {"exported": total, "cdf_count": cdf_total,
                          "mismatched_series": [k for k, v in per_series.items() if v["exported"] != v["cdf_count"]],
                          "first": datetime.fromtimestamp(tmin / 1000, timezone.utc).replace(tzinfo=None).isoformat() if tmin else None,
                          "last": datetime.fromtimestamp(tmax / 1000, timezone.utc).replace(tzinfo=None).isoformat() if tmax else None}
(OUT / "datapoints_per_series.json").write_text(json.dumps(per_series, indent=1), encoding="utf-8")

# --- RAW ------------------------------------------------------------------------------------------------
raw_dir = OUT / "raw"
raw_dir.mkdir(exist_ok=True)
manifest["raw"] = {}
for db in c.raw.databases.list(limit=None):
    for tb in c.raw.tables.list(db.name, limit=None):
        rows = retry(c.raw.rows.list, db.name, tb.name, limit=None)
        with gzip.open(raw_dir / f"{db.name}.{tb.name}.jsonl.gz", "wt", encoding="utf-8") as f:
            for r in rows:
                f.write(json.dumps({"key": r.key, "last_updated_time": r.last_updated_time, "columns": r.columns},
                                   ensure_ascii=False, default=str) + "\n")
        manifest["raw"][f"{db.name}.{tb.name}"] = len(rows)
        log(f"raw {db.name}.{tb.name}: {len(rows):,}")

# --- files ----------------------------------------------------------------------------------------------
files_dir = OUT / "files"
files_dir.mkdir(exist_ok=True)
files = retry(c.files.list, limit=None)
size = 0
skipped = []
with open(OUT / "files.jsonl", "w", encoding="utf-8") as f:
    for fl in files:
        f.write(dump(fl) + "\n")
        if not fl.uploaded:
            skipped.append(fl.name)
            continue
        data = retry(c.files.download_bytes, id=fl.id)
        (files_dir / f"{fl.id}_{safe(fl.name)}").write_bytes(data)
        size += len(data)
manifest["files"] = {"exported": len(files) - len(skipped), "listed": len(files), "not_uploaded": skipped,
                     "bytes": size}
log(f"files: {len(files) - len(skipped)}/{len(files)} ({size / 1e6:.1f} MB)")

# --- transformations and functions ----------------------------------------------------------------------
trs = []
for tr in c.transformations.list(limit=None):
    d = tr.dump(camel_case=True)
    try:
        d["schedule"] = c.transformations.schedules.retrieve(id=tr.id).dump(camel_case=True)
    except Exception:  # noqa: BLE001
        d["schedule"] = None
    trs.append(d)
(OUT / "transformations.json").write_text(json.dumps(trs, indent=1, ensure_ascii=False, default=str), encoding="utf-8")
manifest["transformations"] = len(trs)
try:
    fns = [f.dump(camel_case=True) for f in c.functions.list(limit=None)]
    sch = [s.dump(camel_case=True) for s in c.functions.schedules.list(limit=None)]
    (OUT / "functions.json").write_text(json.dumps({"functions": fns, "schedules": sch}, indent=1, default=str),
                                        encoding="utf-8")
    manifest["functions"] = {"functions": len(fns), "schedules": len(sch)}
except Exception as e:  # noqa: BLE001
    manifest["functions"] = f"not readable with this account: {type(e).__name__}"
log(f"transformations: {len(trs)}, functions: {manifest['functions']}")

manifest["finished"] = datetime.now().isoformat()
(OUT / "manifest.json").write_text(json.dumps(manifest, indent=1, ensure_ascii=False), encoding="utf-8")
log(f"DONE -> {OUT}")
print(json.dumps({k: v for k, v in manifest.items() if k != "datapoints"} | {"datapoints": {k: v for k, v in manifest["datapoints"].items() if k != "mismatched_series"} | {"mismatched_series": len(manifest["datapoints"]["mismatched_series"])}}, indent=1, ensure_ascii=False))

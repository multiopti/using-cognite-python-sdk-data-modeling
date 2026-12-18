"""
ming_client -- a stand-in for the CogniteClient subset the Superenvases functions use, backed by the MING stack:

    time series datapoints  -> InfluxDB 2 (measurement `ts`, tag `xid`, field `value`, ms precision)
    events, assets, time-series metadata -> SQLite (one file, WAL mode)

It returns the real cognite-sdk data classes (Event, EventList, Asset, TimeSeries, Datapoints), so the functions'
`handle(client, data)` runs unchanged. Only the calls the migrated code makes are implemented; anything else raises
AttributeError, on purpose, so a missing piece fails loudly instead of returning wrong data.

Implemented (same semantics as CDF unless noted):
    client.assets.retrieve_multiple(external_ids=, ids=, ignore_unknown_ids=)
    client.assets.search(query=, limit=)                  name/external_id substring match
    client.events.upsert(item_or_list)                    patch mode: non-null fields replace, others kept
    client.events.retrieve_multiple(external_ids=, ids=, ignore_unknown_ids=)
    client.events.retrieve(external_id=, id=)
    client.events.list(type=, subtype=, start_time=, end_time=, last_updated_time=, created_time=,
                       external_id_prefix=, asset_ids=, metadata=, limit=25)
    client.time_series.retrieve_multiple(external_ids=, ids=, ignore_unknown_ids=)
    client.time_series.create(item_or_list)
    client.time_series.data.retrieve(external_id=, start=, end=, limit=, ignore_unknown_ids=)   [start, end) in ms
    client.time_series.data.insert(datapoints, external_id=)
    client.time_series.data.insert_multiple([{"external_id": .., "datapoints": [(ms, value), ..]}])

Settings come from the environment: MING_DB (SQLite path), INFLUX_URL, INFLUX_TOKEN, INFLUX_ORG, INFLUX_BUCKET.
"""
from __future__ import annotations

import csv
import io
import json
import os
import sqlite3
import time
from datetime import datetime, timezone

import requests
from cognite.client.data_classes import (
    Asset,
    AssetList,
    Datapoints,
    Event,
    EventList,
    TimeSeries,
    TimeSeriesList,
)
from cognite.client.data_classes.datapoints import LatestDatapoint, LatestDatapointList
from cognite.client.exceptions import CogniteNotFoundError
from cognite.client.utils import ms_to_datetime

SCHEMA = """
CREATE TABLE IF NOT EXISTS assets (
    id INTEGER PRIMARY KEY, external_id TEXT UNIQUE, name TEXT NOT NULL, parent_id INTEGER, root_id INTEGER,
    description TEXT, data_set_id INTEGER, metadata TEXT, source TEXT,
    created_time INTEGER NOT NULL, last_updated_time INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS timeseries (
    id INTEGER PRIMARY KEY, external_id TEXT UNIQUE, name TEXT, is_step INTEGER NOT NULL DEFAULT 0,
    is_string INTEGER NOT NULL DEFAULT 0, asset_id INTEGER, description TEXT, unit TEXT, data_set_id INTEGER,
    metadata TEXT, created_time INTEGER NOT NULL, last_updated_time INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY, external_id TEXT UNIQUE, type TEXT, subtype TEXT, description TEXT,
    start_time INTEGER, end_time INTEGER, metadata TEXT, asset_ids TEXT, data_set_id INTEGER, source TEXT,
    created_time INTEGER NOT NULL, last_updated_time INTEGER NOT NULL,
    origin TEXT                    -- who wrote it last: 'cdf_export', 'cdf' (delta load) or 'ec2'
);
CREATE INDEX IF NOT EXISTS events_type_start ON events(type, start_time);
CREATE INDEX IF NOT EXISTS events_last_updated ON events(last_updated_time);
"""

EVENT_COLS = ["external_id", "type", "subtype", "description", "start_time", "end_time", "metadata", "asset_ids",
              "data_set_id", "source"]


def now_ms() -> int:
    return int(time.time() * 1000)


def connect(path: str | None = None) -> sqlite3.Connection:
    path = path or os.environ.get("MING_DB", "/data/ming.db")
    # autocommit (explicit BEGIN where needed); shareable across threads because Streamlit caches one client for all
    # sessions (st.cache_resource) -- callers serialize use (run_app.py's lock; the jobs are single-threaded)
    con = sqlite3.connect(path, timeout=60, isolation_level=None, check_same_thread=False)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("PRAGMA busy_timeout=60000")
    con.executescript(SCHEMA)
    return con


def _j(v):
    return None if v is None else json.dumps(v, ensure_ascii=False, sort_keys=True)


def _uj(v):
    return None if v is None else json.loads(v)


def _next_id(con, table: str) -> int:
    return (con.execute(f"SELECT COALESCE(MAX(id), 0) FROM {table}").fetchone()[0] or 0) + 1


def _as_list(item):
    return (list(item), False) if isinstance(item, (list, tuple)) or hasattr(item, "data") else ([item], True)


def _not_found(missing, key):
    raise CogniteNotFoundError(not_found=[{key: m} for m in missing])


def _range_sql(col: str, rng, where: list, args: list):
    """CDF-style {"min": a, "max": b} (both inclusive) filter on an integer ms column."""
    if not rng:
        return
    if isinstance(rng, dict):
        if rng.get("min") is not None:
            where.append(f"{col} >= ?")
            args.append(int(rng["min"]))
        if rng.get("max") is not None:
            where.append(f"{col} <= ?")
            args.append(int(rng["max"]))
    else:  # TimestampRange
        lo, hi = getattr(rng, "min", None), getattr(rng, "max", None)
        _range_sql(col, {"min": lo, "max": hi}, where, args)


# --------------------------------------------------------------------------------------------------- assets
def _asset(r) -> Asset:
    return Asset(id=r["id"], external_id=r["external_id"], name=r["name"], parent_id=r["parent_id"],
                 root_id=r["root_id"] or r["id"], description=r["description"], data_set_id=r["data_set_id"],
                 metadata=_uj(r["metadata"]) or {}, source=r["source"], created_time=r["created_time"],
                 last_updated_time=r["last_updated_time"])


class AssetsAPI:
    def __init__(self, con):
        self._con = con

    def retrieve_multiple(self, ids=None, external_ids=None, ignore_unknown_ids=False) -> AssetList:
        return AssetList(_retrieve(self._con, "assets", _asset, ids, external_ids, ignore_unknown_ids))

    def retrieve(self, id=None, external_id=None):
        got = self.retrieve_multiple(ids=[id] if id is not None else None,
                                     external_ids=[external_id] if external_id is not None else None,
                                     ignore_unknown_ids=True)
        return got[0] if len(got) else None

    def search(self, name=None, description=None, query=None, filter=None, limit=25) -> AssetList:
        q = f"%{query or name or ''}%"
        rows = self._con.execute("SELECT * FROM assets WHERE name LIKE ? OR external_id LIKE ? ORDER BY id LIMIT ?",
                                 (q, q, int(limit))).fetchall()
        return AssetList([_asset(r) for r in rows])


def _retrieve(con, table, conv, ids, external_ids, ignore_unknown_ids):
    out = []
    for key, col, values in (("id", "id", ids), ("externalId", "external_id", external_ids)):
        if not values:
            continue
        values = list(values)
        found = {}
        for i in range(0, len(values), 500):
            chunk = values[i:i + 500]
            q = f"SELECT * FROM {table} WHERE {col} IN ({','.join('?' * len(chunk))})"
            for r in con.execute(q, chunk):
                found[r[col]] = r
        missing = [v for v in values if v not in found]
        if missing and not ignore_unknown_ids:
            _not_found(missing, key)
        out += [conv(found[v]) for v in values if v in found]
    return out


# --------------------------------------------------------------------------------------------------- events
def _event(r) -> Event:
    return Event(id=r["id"], external_id=r["external_id"], type=r["type"], subtype=r["subtype"],
                 description=r["description"], start_time=r["start_time"], end_time=r["end_time"],
                 metadata=_uj(r["metadata"]) or {}, asset_ids=_uj(r["asset_ids"]), data_set_id=r["data_set_id"],
                 source=r["source"], created_time=r["created_time"], last_updated_time=r["last_updated_time"])


def _event_values(ev) -> dict:
    return {
        "external_id": ev.external_id, "type": ev.type, "subtype": ev.subtype, "description": ev.description,
        "start_time": ev.start_time, "end_time": ev.end_time,
        "metadata": _j(dict(ev.metadata)) if ev.metadata is not None else None,
        "asset_ids": _j(list(ev.asset_ids)) if ev.asset_ids is not None else None,
        "data_set_id": ev.data_set_id, "source": ev.source,
    }


def upsert_events(con, items, origin: str, keep_times: bool = False) -> list[Event]:
    """Insert or patch events by external_id. keep_times=True keeps the items' own created/last_updated times
    and ids (used when loading from CDF); otherwise now() is used, as CDF does."""
    out = []
    ts = now_ms()
    con.execute("BEGIN IMMEDIATE")
    try:
        for ev in items:
            if not ev.external_id:
                raise ValueError("ming_client: events need an external_id")
            vals = _event_values(ev)
            row = con.execute("SELECT id FROM events WHERE external_id = ?", (ev.external_id,)).fetchone()
            lut = getattr(ev, "last_updated_time", None) if keep_times else None
            if row:
                sets = {k: v for k, v in vals.items() if v is not None and k != "external_id"}
                sets["last_updated_time"] = lut or ts
                sets["origin"] = origin
                con.execute(f"UPDATE events SET {', '.join(f'{k} = ?' for k in sets)} WHERE id = ?",
                            [*sets.values(), row["id"]])
                eid = row["id"]
            else:
                eid = (getattr(ev, "id", None) if keep_times else None) or _next_id(con, "events")
                vals.update(id=eid, created_time=(getattr(ev, "created_time", None) if keep_times else None) or ts,
                            last_updated_time=lut or ts, origin=origin)
                con.execute(f"INSERT INTO events ({', '.join(vals)}) VALUES ({', '.join('?' * len(vals))})",
                            list(vals.values()))
            out.append(eid)
        con.execute("COMMIT")
    except BaseException:
        con.execute("ROLLBACK")
        raise
    return out


class EventsAPI:
    def __init__(self, con, origin):
        self._con = con
        self._origin = origin

    def upsert(self, item, mode: str = "patch"):
        if mode != "patch":
            raise NotImplementedError("ming_client: only mode='patch' is implemented")
        items, single = _as_list(item)
        ids = upsert_events(self._con, items, self._origin)
        got = self.retrieve_multiple(ids=ids)
        return got[0] if single else got

    def retrieve_multiple(self, ids=None, external_ids=None, ignore_unknown_ids=False) -> EventList:
        return EventList(_retrieve(self._con, "events", _event, ids, external_ids, ignore_unknown_ids))

    def retrieve(self, id=None, external_id=None):
        got = self.retrieve_multiple(ids=[id] if id is not None else None,
                                     external_ids=[external_id] if external_id is not None else None,
                                     ignore_unknown_ids=True)
        return got[0] if len(got) else None

    def list(self, type=None, subtype=None, start_time=None, end_time=None, last_updated_time=None,
             created_time=None, external_id_prefix=None, asset_ids=None, metadata=None, data_set_ids=None,
             limit=25, sort=None, **unsupported) -> EventList:
        if unsupported:
            raise NotImplementedError(f"ming_client: events.list does not support {sorted(unsupported)}")
        where, args = [], []
        if type is not None:
            where.append("type = ?")
            args.append(type)
        if subtype is not None:
            where.append("subtype = ?")
            args.append(subtype)
        if external_id_prefix:
            where.append("external_id >= ? AND external_id < ?")
            args += [external_id_prefix, external_id_prefix + "\U0010ffff"]
        if data_set_ids:
            ds = list(data_set_ids) if isinstance(data_set_ids, (list, tuple)) else [data_set_ids]
            where.append(f"data_set_id IN ({','.join('?' * len(ds))})")
            args += ds
        _range_sql("start_time", start_time, where, args)
        _range_sql("end_time", end_time, where, args)
        _range_sql("last_updated_time", last_updated_time, where, args)
        _range_sql("created_time", created_time, where, args)
        q = "SELECT * FROM events" + (f" WHERE {' AND '.join(where)}" if where else "") + " ORDER BY id"
        rows = self._con.execute(q, args)
        n = None if limit in (None, -1, float("inf")) else int(limit)
        out = []
        want_assets = set(asset_ids) if asset_ids else None
        for r in rows:
            if metadata:
                meta = _uj(r["metadata"]) or {}
                if any(meta.get(k) != v for k, v in metadata.items()):
                    continue
            if want_assets and not want_assets.intersection(_uj(r["asset_ids"]) or []):
                continue
            out.append(_event(r))
            if n is not None and len(out) >= n:
                break
        return EventList(out)

    def __call__(self, *a, **kw):
        raise NotImplementedError("ming_client: iterating events is not implemented, use events.list(limit=None)")


# ----------------------------------------------------------------------------------------------- time series
def _ts(r) -> TimeSeries:
    return TimeSeries(id=r["id"], external_id=r["external_id"], name=r["name"], is_step=bool(r["is_step"]),
                      is_string=bool(r["is_string"]), asset_id=r["asset_id"], description=r["description"],
                      unit=r["unit"], data_set_id=r["data_set_id"], metadata=_uj(r["metadata"]) or {},
                      created_time=r["created_time"], last_updated_time=r["last_updated_time"])


def insert_timeseries(con, items, keep_times: bool = False) -> list[int]:
    ts, ids = now_ms(), []
    con.execute("BEGIN IMMEDIATE")
    try:
        for t in items:
            if con.execute("SELECT 1 FROM timeseries WHERE external_id = ?", (t.external_id,)).fetchone():
                if keep_times:
                    continue
                raise ValueError(f"ming_client: time series '{t.external_id}' already exists")
            tid = (getattr(t, "id", None) if keep_times else None) or _next_id(con, "timeseries")
            con.execute(
                "INSERT INTO timeseries (id, external_id, name, is_step, is_string, asset_id, description, unit, "
                "data_set_id, metadata, created_time, last_updated_time) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (tid, t.external_id, t.name, int(bool(t.is_step)), int(bool(t.is_string)), t.asset_id,
                 t.description, t.unit, t.data_set_id, _j(dict(t.metadata or {})),
                 (getattr(t, "created_time", None) if keep_times else None) or ts,
                 (getattr(t, "last_updated_time", None) if keep_times else None) or ts))
            ids.append(tid)
        con.execute("COMMIT")
    except BaseException:
        con.execute("ROLLBACK")
        raise
    return ids


class InfluxDB:
    """Minimal InfluxDB 2 HTTP client: Flux query to CSV, line-protocol write."""

    def __init__(self):
        self.url = os.environ.get("INFLUX_URL", "http://influxdb:8086").rstrip("/")
        self.org = os.environ.get("INFLUX_ORG", "ingedaca")
        self.bucket = os.environ.get("INFLUX_BUCKET", "superenvases")
        token = os.environ.get("INFLUX_TOKEN", "").strip()
        if not token:
            raise RuntimeError("ming_client: INFLUX_TOKEN is not set")
        self.s = requests.Session()
        self.s.headers["Authorization"] = f"Token {token}"

    @staticmethod
    def _rfc3339(ms: int) -> str:
        return datetime.fromtimestamp(ms / 1000, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.") + f"{ms % 1000:03d}Z"

    def series(self, xid: str, start_ms: int, end_ms: int) -> tuple[list[int], list[float]]:
        """All points of one series in [start, end), sorted by time."""
        flux = (f'from(bucket: {json.dumps(self.bucket)})'
                f' |> range(start: {self._rfc3339(start_ms)}, stop: {self._rfc3339(end_ms)})'
                f' |> filter(fn: (r) => r._measurement == "ts" and r.xid == {json.dumps(xid)} and r._field == "value")'
                f' |> keep(columns: ["_time", "_value"]) |> sort(columns: ["_time"])')
        r = self.s.post(f"{self.url}/api/v2/query", params={"org": self.org}, timeout=120,
                        json={"query": flux, "dialect": {"header": True, "annotations": [], "delimiter": ","}})
        r.raise_for_status()
        t, v = [], []
        for row in csv.DictReader(io.StringIO(r.text)):
            if not row.get("_time"):
                continue
            dt = datetime.fromisoformat(row["_time"].replace("Z", "+00:00"))
            t.append(int(round(dt.timestamp() * 1000)))
            v.append(float(row["_value"]))
        return t, v

    def latest(self, xids: list[str], lookback: str = "-400d") -> dict[str, tuple[int, float]]:
        """{xid: (ms, value)} of the last point of each series (series with no point in the lookback are left out)."""
        out = {}
        for i in range(0, len(xids), 50):
            chunk = xids[i:i + 50]
            cond = " or ".join(f"r.xid == {json.dumps(x)}" for x in chunk)
            flux = (f'from(bucket: {json.dumps(self.bucket)}) |> range(start: {lookback})'
                    f' |> filter(fn: (r) => r._measurement == "ts" and r._field == "value" and ({cond}))'
                    f' |> last() |> keep(columns: ["xid", "_time", "_value"])')
            r = self.s.post(f"{self.url}/api/v2/query", params={"org": self.org}, timeout=120,
                            json={"query": flux, "dialect": {"header": True, "annotations": [], "delimiter": ","}})
            r.raise_for_status()
            for row in csv.DictReader(io.StringIO(r.text)):
                if row.get("_time"):
                    dt = datetime.fromisoformat(row["_time"].replace("Z", "+00:00"))
                    out[row["xid"]] = (int(round(dt.timestamp() * 1000)), float(row["_value"]))
        return out

    def write(self, lines: list[str]):
        for i in range(0, len(lines), 5000):
            r = self.s.post(f"{self.url}/api/v2/write", params={"org": self.org, "bucket": self.bucket,
                                                                "precision": "ms"},
                            data="\n".join(lines[i:i + 5000]).encode("utf-8"), timeout=120)
            if r.status_code != 204:
                raise RuntimeError(f"InfluxDB write failed: HTTP {r.status_code} {r.text[:300]}")


def _tag(s: str) -> str:
    return s.replace("\\", "\\\\").replace(",", "\\,").replace("=", "\\=").replace(" ", "\\ ")


def _points(dps):
    for p in dps:
        if isinstance(p, dict):
            yield int(p["timestamp"]), p["value"]
        elif isinstance(p, (list, tuple)):
            ts, val = p[0], p[1]
            yield (int(ts.timestamp() * 1000) if isinstance(ts, datetime) else int(ts)), val
        else:
            raise TypeError(f"ming_client: unsupported datapoint {p!r}")


class DatapointsAPI:
    def __init__(self, con, influx_factory):
        self._con = con
        self._influx_factory = influx_factory
        self._influx = None

    @property
    def influx(self) -> InfluxDB:
        if self._influx is None:
            self._influx = self._influx_factory()
        return self._influx

    def _meta(self, xid):
        return self._con.execute("SELECT * FROM timeseries WHERE external_id = ?", (xid,)).fetchone()

    def retrieve(self, id=None, external_id=None, start=None, end=None, limit=None, ignore_unknown_ids=False,
                 **unsupported):
        aggs = {k for k, v in unsupported.items() if v not in (None, False)}
        if aggs or id is not None:
            raise NotImplementedError(f"ming_client: datapoints.retrieve supports external_id/start/end/limit only "
                                      f"(got {sorted(aggs) or 'id'})")
        if isinstance(external_id, (list, tuple)):
            return [d for d in (self.retrieve(external_id=x, start=start, end=end, limit=limit,
                                              ignore_unknown_ids=ignore_unknown_ids) for x in external_id) if d]
        meta = self._meta(external_id)
        if meta is None and not ignore_unknown_ids:
            _not_found([external_id], "externalId")
        start_ms = 0 if start is None else int(start.timestamp() * 1000) if isinstance(start, datetime) else int(start)
        end_ms = now_ms() + 1 if end is None else int(end.timestamp() * 1000) if isinstance(end, datetime) else int(end)
        t, v = self.influx.series(external_id, start_ms, end_ms)
        if meta is None and not t:
            return None                                     # CDF: unknown id + ignore_unknown_ids -> nothing
        if limit not in (None, -1):
            t, v = t[:int(limit)], v[:int(limit)]
        return Datapoints(id=meta["id"] if meta else 0, external_id=external_id,
                          is_string=bool(meta["is_string"]) if meta else False,
                          is_step=bool(meta["is_step"]) if meta else False, type="numeric", timestamp=t, value=v)

    def retrieve_latest(self, id=None, external_id=None, before=None, ignore_unknown_ids=False, **unsupported):
        """Last datapoint, in the shapes SDK 8 returns: one series -> LatestDatapoint (None if unknown), a list ->
        LatestDatapointList (unknown ones left out). An empty series gives a LatestDatapoint whose timestamp/value are
        None. `before` is not implemented."""
        if id is not None or before is not None or {k for k, v in unsupported.items() if v not in (None, False)}:
            raise NotImplementedError("ming_client: retrieve_latest supports external_id/ignore_unknown_ids only")
        single = isinstance(external_id, str)
        xids = [external_id] if single else list(external_id or [])
        metas = {x: self._meta(x) for x in xids}
        missing = [x for x, m in metas.items() if m is None]
        if missing and not ignore_unknown_ids:
            _not_found(missing, "externalId")
        last = self.influx.latest([x for x in xids if metas[x] is not None])
        items = []
        for x in xids:
            m = metas[x]
            if m is None:
                continue
            t, v = (ms_to_datetime(last[x][0]), last[x][1]) if x in last else (None, None)
            items.append(LatestDatapoint(id=m["id"], external_id=x, is_string=bool(m["is_string"]),
                                         is_step=bool(m["is_step"]), type="numeric", before=None,
                                         timestamp=t, value=v))
        if single:
            return items[0] if items else None
        return LatestDatapointList(items)

    def insert_multiple(self, datapoints: list):
        lines = []
        for item in datapoints:
            xid = item.get("external_id") or item.get("externalId")
            if not xid:
                raise NotImplementedError("ming_client: insert_multiple needs external_id")
            for ts, val in _points(item["datapoints"]):
                if val is None:
                    continue
                lines.append(f"ts,xid={_tag(xid)} value={float(val)!r} {ts}")
        if lines:
            self.influx.write(lines)

    def insert(self, datapoints, id=None, external_id=None):
        if id is not None:
            raise NotImplementedError("ming_client: insert by id is not implemented")
        self.insert_multiple([{"external_id": external_id, "datapoints": datapoints}])


class TimeSeriesAPI:
    def __init__(self, con, influx_factory):
        self._con = con
        self.data = DatapointsAPI(con, influx_factory)

    def retrieve_multiple(self, ids=None, external_ids=None, ignore_unknown_ids=False) -> TimeSeriesList:
        return TimeSeriesList(_retrieve(self._con, "timeseries", _ts, ids, external_ids, ignore_unknown_ids))

    def retrieve(self, id=None, external_id=None):
        got = self.retrieve_multiple(ids=[id] if id is not None else None,
                                     external_ids=[external_id] if external_id is not None else None,
                                     ignore_unknown_ids=True)
        return got[0] if len(got) else None

    def create(self, item):
        items, single = _as_list(item)
        ids = insert_timeseries(self._con, items)
        got = self.retrieve_multiple(ids=ids)
        return got[0] if single else got


class MingClient:
    """Drop-in for the CogniteClient calls used by hourly_production_report, shift_reconciler and
    production_reports_to_s3. `origin` tags the events this client writes (see the events table)."""

    def __init__(self, db_path: str | None = None, origin: str = "ec2", influx_factory=InfluxDB):
        self.con = connect(db_path)
        self.assets = AssetsAPI(self.con)
        self.events = EventsAPI(self.con, origin)
        self.time_series = TimeSeriesAPI(self.con, influx_factory)

    def close(self):
        self.con.close()


class _AsyncProxy:
    """Wraps an API object so every method becomes `async`; sub-APIs (time_series.data) are wrapped the same way.
    The sync call runs inline in the coroutine: SQLite and the local InfluxDB answer in milliseconds, and the
    Streamlit apps already serialize their reruns."""

    def __init__(self, target):
        self._target = target

    def __getattr__(self, name):
        attr = getattr(self._target, name)
        if isinstance(attr, (AssetsAPI, EventsAPI, TimeSeriesAPI, DatapointsAPI)):
            return _AsyncProxy(attr)
        if callable(attr):
            async def call(*args, **kwargs):
                return attr(*args, **kwargs)
            return call
        return attr


class AsyncMingClient:
    """Drop-in for the AsyncCogniteClient calls the Streamlit apps make (read-only use)."""

    def __init__(self, db_path: str | None = None, origin: str = "app", influx_factory=InfluxDB):
        self._sync = MingClient(db_path, origin=origin, influx_factory=influx_factory)
        self.assets = _AsyncProxy(self._sync.assets)
        self.events = _AsyncProxy(self._sync.events)
        self.time_series = _AsyncProxy(self._sync.time_series)

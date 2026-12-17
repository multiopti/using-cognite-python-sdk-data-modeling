"""
Run one of the former Cognite Functions on the EC2, unchanged, with MingClient as `client`.

    python run_job.py <function> ['{"json": "data"}']

<function> is a folder under FUNCTIONS_DIR (default /app/functions) holding the function's handler.py and config.py,
copied from cognite-sdk/functions/. Each run is its own process, so the functions' same-named modules (handler,
config) never clash.

Environment:
    FUNCTIONS_DIR   where the function folders are (default /app/functions)
    S3_PREFIX       overrides production_reports_to_s3's PREFIX (test prefix during the comparison period)
    MING_DB, INFLUX_*  see ming_client
AWS credentials for production_reports_to_s3 come from the instance role (boto3's default chain): no secrets.
"""
import importlib
import inspect
import json
import os
import sys
import time
import traceback
from datetime import datetime, timezone

JOBS = {"hourly_production_report", "shift_reconciler", "production_reports_to_s3"}


def main(argv):
    if len(argv) < 2 or argv[1] not in JOBS:
        print(f"usage: run_job.py <{'|'.join(sorted(JOBS))}> ['<json data>']", file=sys.stderr)
        return 2
    name = argv[1]
    data = json.loads(argv[2]) if len(argv) > 2 else {}
    here = os.path.dirname(os.path.abspath(__file__))
    func_dir = os.path.join(os.environ.get("FUNCTIONS_DIR", os.path.join(here, "functions")), name)
    sys.path.insert(0, here)               # ming_client
    sys.path.insert(0, func_dir)           # the function's own handler/config/hourly_core

    from ming_client import MingClient
    handler = importlib.import_module("handler")
    if name == "production_reports_to_s3" and os.environ.get("S3_PREFIX"):
        handler.PREFIX = os.environ["S3_PREFIX"].strip("/")

    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
    print(f"[{stamp}] {name} start data={json.dumps(data)}", flush=True)
    t0 = time.monotonic()
    client = MingClient()
    try:
        kwargs = {"client": client, "data": data}
        if "secrets" in inspect.signature(handler.handle).parameters:
            kwargs["secrets"] = None       # boto3 default chain = the instance role
        result = handler.handle(**kwargs)
    except Exception:
        traceback.print_exc()
        print(f"[{name}] FAILED after {time.monotonic() - t0:.1f}s", flush=True)
        return 1
    finally:
        client.close()
    summary = result
    if isinstance(result, dict):
        summary = {k: v for k, v in result.items() if k in ("summary", "totals", "hours_reconciled", "window",
                                                            "files", "rows", "uploaded", "unchanged", "errors",
                                                            "dry_run")}
    print(f"[{name}] done in {time.monotonic() - t0:.1f}s: {json.dumps(summary, default=str)}", flush=True)
    errors = (result or {}).get("errors") if isinstance(result, dict) else None
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))

"""
Scheduler for the `jobs` container: replaces the Cognite Function schedules. Times are UTC, as CDF's were
(the plant is UTC-4 all year, no DST):

    hourly_production_report   minute 2 of every hour   (CDF: minute 0; the 2 min let the last points of the hour
                                                         arrive, InfluxDB has no 5-min transformation lag)
    shift_reconciler           10:15 and 22:15 UTC      (= 06:15 / 18:15 plant time, same as CDF)
    production_reports_to_s3   every 15 min             (same as CDF)

A job still running when it is due again is skipped (logged), never run twice at once. Output goes to stdout
(`docker logs jobs`). JOBS_DISABLED="a,b" turns jobs off without rebuilding.
"""
import os
import subprocess
import sys
import time
from datetime import datetime, timezone

HERE = os.path.dirname(os.path.abspath(__file__))

SCHEDULE = {
    "hourly_production_report": lambda t: t.minute == 2,
    "shift_reconciler": lambda t: t.minute == 15 and t.hour in (10, 22),
    "production_reports_to_s3": lambda t: t.minute % 15 == 0,
}


def log(msg):
    print(f"[{datetime.now(timezone.utc):%Y-%m-%d %H:%M:%S} UTC] scheduler: {msg}", flush=True)


def main():
    disabled = {j.strip() for j in os.environ.get("JOBS_DISABLED", "").split(",") if j.strip()}
    running = {}
    log(f"started; jobs: {', '.join(j for j in SCHEDULE if j not in disabled)}; disabled: {sorted(disabled)}")
    last_minute = None
    while True:
        now = datetime.now(timezone.utc)
        minute = now.replace(second=0, microsecond=0)
        if minute != last_minute:
            last_minute = minute
            for name, due in SCHEDULE.items():
                if name in disabled or not due(minute):
                    continue
                proc = running.get(name)
                if proc is not None and proc.poll() is None:
                    log(f"{name} still running (pid {proc.pid}), this run skipped")
                    continue
                running[name] = subprocess.Popen([sys.executable, os.path.join(HERE, "run_job.py"), name])
        for name, proc in list(running.items()):
            rc = proc.poll()
            if rc is not None:
                if rc != 0:
                    log(f"{name} exited with code {rc}")
                del running[name]
        time.sleep(max(1.0, 60 - datetime.now(timezone.utc).second - 0.5) if not running else 5)


if __name__ == "__main__":
    main()

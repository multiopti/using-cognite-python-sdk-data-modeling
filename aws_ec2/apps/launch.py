"""Starts one Streamlit server per app (planta_local/run_app.py in MING mode) and restarts any that dies.

Ports are inside the container; docker-compose publishes them on 127.0.0.1 only (SSH tunnel / reverse proxy).
"""
import os
import signal
import subprocess
import sys
import time
from datetime import datetime

APPS = [
    # (app folder, port)
    ("linea1_plant_view", 8501),
    ("linea3_plant_view", 8502),
    ("streamlit", 8503),            # Reporte de Producción (read-only: PLANT_READ_ONLY=1)
    ("overview_dashboard", 8504),
]
REFRESH_S = os.environ.get("PLANT_REFRESH_S", "60")


def log(msg):
    print(f"{datetime.utcnow():%Y-%m-%d %H:%M:%S}Z launch: {msg}", flush=True)


def start(folder, port):
    cmd = [sys.executable, "-m", "streamlit", "run", "/app/planta_local/run_app.py",
           "--server.port", str(port), "--server.address", "0.0.0.0", "--server.headless", "true",
           "--client.toolbarMode", "viewer", "--browser.gatherUsageStats", "false",
           "--theme.base", "light", "--", folder]
    log(f"starting {folder} on :{port}")
    return subprocess.Popen(cmd, cwd="/app", env=dict(os.environ, PLANT_REFRESH_S=REFRESH_S))


procs = {a: start(*a) for a in APPS}
stopping = False


def stop(*_):
    global stopping
    stopping = True
    for p in procs.values():
        p.terminate()


signal.signal(signal.SIGTERM, stop)
signal.signal(signal.SIGINT, stop)
while not stopping:
    time.sleep(5)
    for a, p in list(procs.items()):
        if p.poll() is not None and not stopping:
            log(f"{a[0]} exited with {p.returncode}; restarting")
            procs[a] = start(*a)
for p in procs.values():
    try:
        p.wait(timeout=10)
    except subprocess.TimeoutExpired:
        p.kill()

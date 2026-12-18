"""cdf_auth stand-in for PLANT_DATA_SOURCE=ming (the apps on the MING EC2 that replaces CDF).

run_app.py puts this folder ahead of the app's own folder on sys.path, so the app's unchanged cdf_service.py gets
`get_async_client()` from here: a client that reads events from the jobs' SQLite file and datapoints from InfluxDB
(aws_ec2/jobs/ming_client). Settings from the environment: MING_DB, INFLUX_URL, INFLUX_TOKEN, INFLUX_ORG,
INFLUX_BUCKET.
"""
from ming_client import AsyncMingClient, MingClient


def get_client() -> MingClient:
    return MingClient(origin="app")


def get_async_client() -> AsyncMingClient:
    return AsyncMingClient(origin="app")

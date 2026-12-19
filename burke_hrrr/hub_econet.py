"""Hourly, QC-checked MORG context for the Hub. Leaves morning products alone."""

import datetime as dt
import json
from pathlib import Path

from . import econet
from .vegetation_context import MIN_RAIN_COVERAGE_PCT

HOURLY = "morg-econet-hourly.json"
MAX_AGE = dt.timedelta(minutes=econet.MAX_CURRENT_AGE_MINUTES)


def timestamp(value):
    if not isinstance(value, str):
        return None
    try:
        stamp = dt.datetime.fromisoformat(value)
        return stamp.astimezone(dt.UTC) if stamp.tzinfo else None
    except (ValueError, OverflowError):
        return None


def valid_hourly(data, now):
    """Check the extractor's derived summary before replacing a good copy."""
    try:
        generated = timestamp(data["generated_at"])
        rainfall = data["rainfall"]
        soil = data["soil_moisture"]
        times = [timestamp(data["freshness"]["latest_accepted_observation_time"])]
        for hours in ("24h", "72h", "168h"):
            row = rainfall[hours]
            times.append(timestamp(row["through_observation_time"]))
            if not (MIN_RAIN_COVERAGE_PCT <= row["coverage_percent"] <= 100
                    and 0 <= row["total_inches"] <= 100):
                return False
        for depth in ("10cm", "20cm"):
            row = soil[depth]
            times.append(timestamp(row["observation_time"]))
            if (row["status"] != "current" or type(row["qc_score"]) is not int
                    or row["qc_score"] not in (0, 1)
                    or row["current_value_published"] is not False
                    or "value" in row or "current_value_m3m3" in row):
                return False
        return (data["station"]["id"] == "MORG" and data["schema_version"] == 1
                and data["status"] == "current" and generated <= now
                and data["quality_control"]["flag_metadata_verified"] is True
                and data["freshness"]["within_limit"] is True
                and all(dt.timedelta(0) <= generated - t <= MAX_AGE for t in times))
    except (KeyError, TypeError, ValueError):
        return False


def refresh(root, now):
    now = now.astimezone(dt.UTC)
    path = root / "current" / HOURLY
    try:
        previous = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        previous = None
    if valid_hourly(previous, now):
        last = timestamp(previous["generated_at"])
        if last >= now.replace(minute=0, second=0, microsecond=0):
            return "already refreshed this UTC hour"
    try:
        args = econet.parser().parse_args(["--strict"])
        args.now = now
        value = econet.run(args)
        if not valid_hourly(value, now):
            return "rejected incomplete or stale observations"
        if valid_hourly(previous, now):
            def rain_time(item):
                return timestamp(item["rainfall"]["72h"]["through_observation_time"])
            if rain_time(value) < rain_time(previous):
                return "rejected older observations"
        temporary = path.with_suffix(".tmp")
        temporary.write_text(json.dumps(value, allow_nan=False, indent=2, sort_keys=True)
                             + "\n", encoding="utf-8")
        temporary.replace(path)
    except Exception as exc:
        # Never log an API URL, key, request or raw station data.
        return f"retrieval failed ({type(exc).__name__})"
    return "refreshed"


if __name__ == "__main__":
    result = refresh(Path("."), dt.datetime.now(dt.UTC))
    if result not in ("refreshed", "already refreshed this UTC hour"):
        print(f"::warning::Hourly MORG {result}. Checking last accepted source by observation age.")
    else:
        print(f"Hourly MORG {result}.")

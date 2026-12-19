"""Bounded acquisition and fail-closed publication for the Hub Actions worker."""
import datetime as dt
import email.utils
import http.client
import json
import math
import os
from pathlib import Path
import tempfile
import time
import urllib.error
import xml.etree.ElementTree as ET

from . import readiness_hub as hub
from .hub_econet import timestamp

OUTPUT = Path("current/operational-readiness-hub.json")
DELAYS = (30, 60)


class Rejected(Exception):
    """Only fixed internal messages may be written to the job summary."""


def require(condition, reason):
    if not condition:
        raise Rejected(reason)


def report(message, severity=""):
    # No arbitrary responses, request URLs, or exception text in annotations.
    print((f"::{severity}::" if severity else "") + message, flush=True)
    if os.getenv("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as stream:
            print("- " + message, file=stream)


def retry_delay(exc, attempt, now):
    if attempt > len(DELAYS):
        return None
    delay = DELAYS[attempt - 1]
    if isinstance(exc, urllib.error.HTTPError):
        if exc.code not in (408, 425, 429, 500, 502, 503, 504):
            return None
        value = (exc.headers or {}).get("Retry-After")
        if value:
            try:
                seconds = (int(value) if value.isdigit() else math.ceil(
                    (email.utils.parsedate_to_datetime(value) - now).total_seconds()))
                delay = max(delay, seconds)
            except (TypeError, ValueError, OverflowError):
                return None
    elif not isinstance(exc, (TimeoutError, ConnectionError, urllib.error.URLError,
                              http.client.IncompleteRead, ValueError, ET.ParseError)):
        return None
    # Respect longer server deferrals by stopping rather than polling early.
    return delay if delay <= 120 else None


def acquire(label, fetch, clock, sleep):
    for attempt in range(1, 4):
        started = clock().astimezone(hub.EASTERN)
        try:
            result = fetch(started)
            report(f"{label} succeeded on attempt {attempt}/3 at {started.isoformat()}.")
            return result, started
        except Exception as exc:
            stage = getattr(exc, "hub_stage", label)
            reason = (f"HTTP {exc.code}" if isinstance(exc, urllib.error.HTTPError)
                      else type(exc).__name__)
            delay = retry_delay(exc, attempt, clock())
            action = f"retry in {delay}s" if delay else "no more retries"
            report(f"{stage} attempt {attempt}/3 failed ({reason}), {action}.", "warning")
            if delay is None:
                raise Rejected(f"{stage} unavailable after {attempt} attempt(s) ({reason}).") from None
            sleep(delay)


def number(value, minimum=0, maximum=math.inf):
    return (type(value) in (float, int) and math.isfinite(value)
            and minimum <= value <= maximum)


def forecast(now):
    weather = hub.fetch_nws_weather(now)
    for key in ("wind_gust_mph", "qpf_24_in", "snowfall_in", "ice_accretion_in"):
        if not number(weather.get(key)):
            exc = ValueError()
            exc.hub_stage = f"NWS grid {key}"
            raise exc
    return weather


def validate(data):
    """Production gates use explicit errors, including under optimized Python."""
    for key in ("meta", "sources", "severe", "winter"):
        require(isinstance(data.get(key), dict), f"Missing {key} object.")
    meta, severe, winter, sources = (data[k] for k in ("meta", "severe", "winter", "sources"))
    require(meta.get("mode") == "REVIEWED" and meta.get("forecast_window") == "72 hours",
            "Expected REVIEWED mode and a 72-hour forecast.")
    require(timestamp(meta.get("generated_at")), "Missing or invalid generation time.")
    require(sources.get("nws_nbm", {}).get("status") == "Available", "NWS forecast unavailable.")
    for key, section in (("wind_gust_mph", severe), ("qpf_24_in", severe),
                         ("ice_accretion_in", winter), ("snowfall_in", winter)):
        require(number(section.get(key)), f"Required forecast field invalid or missing: {key}.")
    if "load_stress_level" in winter:
        level = winter["load_stress_level"]
        require(type(level) is int and 1 <= level <= 5, "Manual Load Stress outside levels 1–5.")
    if "downburst_index" in severe:
        require(number(severe["downburst_index"], 0, 100), "Invalid Downburst Index.")
    alerts = sources.get("nws_alerts", {}).get("status")
    require(alerts in ("Available", "Unavailable"), "NWS alert health missing.")
    if alerts == "Unavailable":
        require("nws_alert" not in severe and "nws_alert_type" not in severe and
                "Degraded" in meta["confidence"], "Unknown alert status requires degraded data.")
    else:
        require(bool(severe.get("nws_alert")), "NWS alert result missing.")
    v = severe.get("vegetation_vulnerability")
    if v is not None:
        require(v["status"] == "Provisional" and v["classification"] in ("Normal", "Elevated", "High")
                and v["confidence"] in ("Low", "Moderate")
                and v["valid_date"] == meta["generated_at"][:10]
                and sources["vegetation_vulnerability"]["status"] in ("Available", "Stale")
                and v["affects_calculated_posture"] is False
                and v["affects_meteorological_downburst_index"] is False,
                "Invalid vegetation assessment, date or posture isolation.")
        if v.get("source_run") == "Automated MORG ECONet screen":
            require(v["screening_only"] is True and v["methodology_version"] == "pilot-moisture-screen-v1"
                    and v["soil_percentile_reference"] == "rolling_previous_7_days_not_climatology",
                    "Invalid automated MORG screening metadata.")
    require("current_value_m3m3" not in json.dumps(data, allow_nan=False),
            "Restricted soil data found in candidate.")
    rows, days = data.get("timeline"), data.get("daily")
    require(isinstance(rows, list) and len(rows) == 16, "Expected exactly 16 timeline intervals.")
    require(isinstance(days, list) and len(days) == 7, "Expected exactly seven planning days.")
    fresh = sources["econet"]["status"] == "Available"
    if not fresh:
        require(severe.get("rainfall_72_in") is None, "Stale rainfall in live calculation.")
    else:
        observed = timestamp(sources["econet"].get("observation_time"))
        require(observed and dt.timedelta() <= timestamp(meta["generated_at"]) - observed
                <= dt.timedelta(hours=3) and number(severe.get("rainfall_72_in")),
                "Unverified or expired rainfall marked current.")
    start = timestamp(rows[0].get("valid_time"))
    require(start is not None, "Missing timeline anchor.")
    for i, row in enumerate(rows + days):
        hourly = i < 16
        index = i if hourly else i - 16
        name = f"timeline[{index}]" if hourly else f"daily[{index}]"
        duration = (3 if i < 8 else 6) if hourly else 24
        offset = (i * 3 if i < 8 else 24 + (i - 8) * 6) if hourly else index * 24
        expected = start + dt.timedelta(hours=offset)
        require(timestamp(row.get("valid_time" if hourly else "window_start")) == expected
                and timestamp(row.get("interval_end" if hourly else "window_end"))
                == expected + dt.timedelta(hours=duration), f"{name} gap, overlap or invalid duration.")
        partial = row.get("data_status") == "Partial"
        require(partial or row.get("data_status") == "Complete", f"{name} invalid coverage status.")
        require(row.get("downburst_status") in ("Available", "Not Assessed")
                and (partial or row["downburst_status"] == "Available"), f"{name} downburst coverage.")
        require(fresh or partial, f"{name} incorrectly complete without rainfall.")
        if hourly:
            require(row.get("forecast_hour") == offset and row.get("interval_hours") == duration,
                    f"{name} invalid forecast offset.")
            require(row["rainfall_72_in"] == severe.get("rainfall_72_in"),
                    f"{name} rainfall inconsistent with snapshot.")
            qpf = row["interval_qpf_in"]
            require(number(qpf) or (qpf is None and partial), f"{name} invalid interval precipitation.")
            if not partial:
                require(all(row.get(k) is not None for k in (
                    "wind_gust_mph", "qpf_24_in", "min_temp_f", "snowfall_in", "ice_accretion_in",
                    "downburst_index", "spc_category", "load_stress_level")),
                    f"{name} marked complete with missing inputs.")
        else:
            require(type(row["overall_level"]) is int and 0 <= row["overall_level"] <= 4,
                    f"{name} invalid planning level.")
            require(partial or row.get("downburst_coverage") == "Full", f"{name} lacks full coverage.")
    require(meta["forecast_valid_through"] == rows[-1]["interval_end"]
            and meta["planning_valid_through"] == days[-1]["window_end"], "Forecast expiration mismatch.")


def refresh(root, clock=lambda: dt.datetime.now(dt.UTC), sleep=time.sleep):
    path = root / OUTPUT
    weather, weather_time = acquire("NWS forecast", forecast, clock, sleep)
    try:
        alert, alert_time = acquire("NWS alerts", hub.fetch_nws_alert, clock, sleep)
    except Rejected:
        alert, alert_time = None, clock()
        report("Alert status unknown. Check NWS directly. Publishing as degraded if valid.", "warning")

    def alerts(_):
        if alert is None:
            raise RuntimeError("Alert status unavailable")
        return alert

    now = clock()
    require(weather_time.date() == now.astimezone(hub.EASTERN).date(),
            "Refresh crossed Eastern midnight. Await next current-day run.")
    data = hub.build_snapshot(root, now, weather_loader=lambda _: weather, alert_loader=alerts)
    data["sources"]["nws_nbm"]["retrieved_at"] = weather_time.isoformat()
    data["sources"]["nws_alerts"]["retrieved_at"] = alert_time.isoformat()
    validate(data)
    previous = hub._read_json(path)
    if previous and isinstance(previous.get("meta"), dict):
        then = timestamp(previous["meta"].get("generated_at"))
        require(not then or then <= now, "Refusing to replace a newer snapshot.")
    payload = json.dumps(data, allow_nan=False, indent=2, sort_keys=True) + "\n"
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent,
                                         delete=False) as output:
            temp = Path(output.name)
            output.write(payload)
        temp.replace(path)
    finally:
        if temp:
            temp.unlink(missing_ok=True)
    complete = sum(row["data_status"] == "Complete" for row in data["timeline"])
    report(f"Validated REVIEWED snapshot at {now.isoformat()}. 16 intervals ({complete} complete), "
           f"7 days. MORG {data['sources']['econet']['status']}, "
           f"NWS alerts {data['sources']['nws_alerts']['status']}.")
    return data


def main():
    try:
        refresh(Path("."))
    except Exception as exc:
        reason = str(exc) if isinstance(exc, Rejected) else type(exc).__name__
        report(f"Hub refresh stopped. {reason} Previous publication retained.", "error")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

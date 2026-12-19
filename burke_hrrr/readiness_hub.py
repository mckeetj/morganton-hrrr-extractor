"""Build the current Morganton Operational Readiness Hub snapshot.

The builder intentionally separates source acquisition from Hub methodology:
- NWS digital/grid data supply objective weather values and active alerts.
- The Daily Downburst Model publishes the reviewed downburst handoff.
- MORG ECONet supplies antecedent rainfall context.
- Load Stress remains a manual Morganton Electric assessment.

The generated snapshot always defaults to REVIEWED. It never designates itself
OPERATIONAL.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import math
import re
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from .econet import MAX_CURRENT_AGE_MINUTES
from .hub_econet import HOURLY, timestamp, valid_hourly
from .vegetation_context import (
    MIN_RAIN_COVERAGE_PCT,
    automated_vegetation_context,
    evaluated_vegetation_context,
)
from .preliminary_outlook import make_preliminary_outlook

EASTERN = ZoneInfo("America/New_York")
LAT = 35.745
LON = -81.684
USER_AGENT = "MorgantonElectricOperationalReadiness/1.0 (tmckee@morgantonnc.gov)"
NWS_POINT_URL = f"https://api.weather.gov/points/{LAT},{LON}"
NWS_ALERT_URL = (
    "https://api.weather.gov/alerts/active?"
    + urllib.parse.urlencode({"point": f"{LAT},{LON}"})
)
NWS_DWML_URL = (
    "https://forecast.weather.gov/MapClick.php"
    f"?lat={LAT}&lon={LON}&FcstType=digitalDWML"
)

ALERT_PRIORITY = {
    "Tornado Warning": 100,
    "Severe Thunderstorm Warning": 90,
    "Tornado Watch": 80,
    "Severe Thunderstorm Watch": 70,
    "Flash Flood Warning": 65,
    "Flood Warning": 60,
    "Ice Storm Warning": 58,
    "Winter Storm Warning": 56,
    "High Wind Warning": 54,
    "Flood Watch": 50,
    "Winter Storm Watch": 48,
    "Winter Weather Advisory": 46,
    "Wind Advisory": 44,
}


def _parse_time(value: str | None) -> dt.datetime | None:
    if not value:
        return None
    parsed = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=EASTERN)
    return parsed


def _parse_duration(value: str) -> dt.timedelta:
    match = re.fullmatch(
        r"P(?:(?P<days>\d+)D)?(?:T(?:(?P<hours>\d+)H)?(?:(?P<minutes>\d+)M)?)?",
        value,
    )
    if not match:
        raise ValueError(f"unsupported ISO-8601 duration: {value}")
    return dt.timedelta(
        days=int(match.group("days") or 0),
        hours=int(match.group("hours") or 0),
        minutes=int(match.group("minutes") or 0),
    )


def _parse_valid_time(value: str) -> tuple[dt.datetime, dt.datetime]:
    start_text, duration_text = value.split("/", 1)
    start = _parse_time(start_text)
    if start is None:
        raise ValueError(f"invalid validTime: {value}")
    return start, start + _parse_duration(duration_text)


def _overlaps(
    start: dt.datetime,
    end: dt.datetime,
    window_start: dt.datetime,
    window_end: dt.datetime,
) -> bool:
    return start < window_end and end > window_start


def _fully_inside(
    start: dt.datetime,
    end: dt.datetime,
    window_start: dt.datetime,
    window_end: dt.datetime,
) -> bool:
    return start >= window_start and end <= window_end


def _fetch_json(url: str) -> dict[str, Any]:
    request = urllib.request.Request(
        url,
        headers={
            "User-Agent": USER_AGENT,
            "Accept": "application/geo+json, application/json",
        },
    )
    with urllib.request.urlopen(request, timeout=30) as response:
        return json.loads(response.read().decode("utf-8"))


def _fetch_text(url: str) -> str:
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(request, timeout=30) as response:
        return response.read().decode("utf-8")


def _read_json(path: Path) -> dict[str, Any] | None:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return None
    return value if isinstance(value, dict) else None


def _finite_number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    return number if math.isfinite(number) else None


def _dwml_layouts(root: ET.Element) -> dict[str, list[tuple[dt.datetime, dt.datetime]]]:
    layouts: dict[str, list[tuple[dt.datetime, dt.datetime]]] = {}
    for layout in root.findall(".//time-layout"):
        key = layout.findtext("layout-key")
        if not key:
            continue
        starts = layout.findall("start-valid-time")
        ends = layout.findall("end-valid-time")
        rows: list[tuple[dt.datetime, dt.datetime]] = []
        for index, start_el in enumerate(starts):
            start = _parse_time(start_el.text)
            if start is None:
                continue
            end = _parse_time(ends[index].text) if index < len(ends) else None
            if end is None:
                end = start + dt.timedelta(hours=1)
            rows.append((start, end))
        layouts[key] = rows
    return layouts


def source_aligned_qpf_24(
    dwml_text: str,
    now: dt.datetime,
) -> dict[str, Any]:
    """Return the NWS-provided 24 consecutive one-hour QPF slots.

    The window starts with the one-hour source interval containing now.
    If no containing interval exists, it starts with the first future interval.
    Values are never minute-prorated.
    """
    root = ET.fromstring(dwml_text)
    creation_time = _parse_time(root.findtext(".//creation-date"))
    layouts = _dwml_layouts(root)
    qpf = root.find(".//hourly-qpf")
    if qpf is None:
        raise ValueError("NWS digital forecast did not include hourly-qpf")

    layout_key = qpf.attrib.get("time-layout")
    times = layouts.get(layout_key or "", [])
    values = qpf.findall("value")
    rows: list[dict[str, Any]] = []
    for index, value_el in enumerate(values):
        if index >= len(times):
            break
        start, end = times[index]
        nil = value_el.attrib.get(
            "{http://www.w3.org/2001/XMLSchema-instance}nil"
        )
        value = (
            None
            if nil == "true" or value_el.text is None
            else _finite_number(float(value_el.text))
        )
        rows.append({"start": start, "end": end, "value": value})

    now = now.astimezone(EASTERN)
    first_index = None
    for index, row in enumerate(rows):
        if row["start"] <= now < row["end"]:
            first_index = index
            break
        if row["start"] > now:
            first_index = index
            break
    if first_index is None:
        raise ValueError("NWS hourly-qpf has no current/future interval")

    selected = rows[first_index : first_index + 24]
    if len(selected) != 24:
        raise ValueError("NWS hourly-qpf does not cover 24 source hours")

    for index, row in enumerate(selected):
        if row["value"] is None:
            raise ValueError("NWS hourly-qpf contains a missing value")
        if row["end"] - row["start"] != dt.timedelta(hours=1):
            raise ValueError("NWS hourly-qpf interval is not one hour")
        if index and selected[index - 1]["end"] != row["start"]:
            raise ValueError("NWS hourly-qpf intervals are not contiguous")

    return {
        "source_creation_time": creation_time,
        "window_start": selected[0]["start"],
        "window_end": selected[-1]["end"],
        "qpf_24_in": sum(float(row["value"]) for row in selected),
        "interval_count": 24,
        "hourly_rows": rows,
    }


def _grid_values(
    grid: dict[str, Any],
    key: str,
) -> tuple[str | None, list[dict[str, Any]]]:
    prop = grid.get("properties", {}).get(key)
    if not isinstance(prop, dict):
        return None, []
    values = prop.get("values")
    return prop.get("uom"), values if isinstance(values, list) else []


def _max_grid_value(
    values: list[dict[str, Any]],
    window_start: dt.datetime,
    window_end: dt.datetime,
) -> float | None:
    result: list[float] = []
    for row in values:
        valid_time = row.get("validTime")
        number = _finite_number(row.get("value"))
        if not isinstance(valid_time, str) or number is None:
            continue
        start, end = _parse_valid_time(valid_time)
        if _overlaps(start, end, window_start, window_end):
            result.append(number)
    return max(result) if result else None


def _min_grid_value(
    values: list[dict[str, Any]],
    window_start: dt.datetime,
    window_end: dt.datetime,
) -> float | None:
    result: list[float] = []
    for row in values:
        valid_time = row.get("validTime")
        number = _finite_number(row.get("value"))
        if not isinstance(valid_time, str) or number is None:
            continue
        start, end = _parse_valid_time(valid_time)
        if _overlaps(start, end, window_start, window_end):
            result.append(number)
    return min(result) if result else None


def conservative_accumulation(
    values: list[dict[str, Any]],
    window_start: dt.datetime,
    window_end: dt.datetime,
) -> float | None:
    """Sum gridded accumulation values without prorating partial intervals.

    A partially overlapping source interval is safe only when its accumulation
    is exactly zero. A non-zero partial interval makes the requested total
    unavailable rather than inventing a fraction.
    """
    total = 0.0
    saw_coverage = False
    for row in values:
        valid_time = row.get("validTime")
        number = _finite_number(row.get("value"))
        if not isinstance(valid_time, str) or number is None:
            continue
        start, end = _parse_valid_time(valid_time)
        if not _overlaps(start, end, window_start, window_end):
            continue
        saw_coverage = True
        if _fully_inside(start, end, window_start, window_end):
            total += number
        elif abs(number) > 1e-12:
            return None
    return total if saw_coverage else None


def _kmh_to_mph(value: float) -> float:
    return value / 1.609344


def _c_to_f(value: float) -> float:
    return value * 9.0 / 5.0 + 32.0


def _mm_to_in(value: float) -> float:
    return value / 25.4



def _converted_grid_series(
    values: list[dict[str, Any]],
    converter=None,
) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for row in values:
        valid_time = row.get("validTime")
        number = _finite_number(row.get("value"))
        if not isinstance(valid_time, str) or number is None:
            continue
        start, end = _parse_valid_time(valid_time)
        if converter is not None:
            number = converter(number)
        rows.append({"start": start, "end": end, "value": number})
    return rows


def _series_max(
    rows: list[dict[str, Any]],
    window_start: dt.datetime,
    window_end: dt.datetime,
) -> float | None:
    values = [
        float(row["value"])
        for row in rows
        if _overlaps(row["start"], row["end"], window_start, window_end)
        and _finite_number(row.get("value")) is not None
    ]
    return max(values) if values else None


def _series_min(
    rows: list[dict[str, Any]],
    window_start: dt.datetime,
    window_end: dt.datetime,
) -> float | None:
    values = [
        float(row["value"])
        for row in rows
        if _overlaps(row["start"], row["end"], window_start, window_end)
        and _finite_number(row.get("value")) is not None
    ]
    return min(values) if values else None


def _sum_hourly_qpf(
    rows: list[dict[str, Any]],
    window_start: dt.datetime,
    window_end: dt.datetime,
) -> float | None:
    selected = [
        row
        for row in rows
        if _fully_inside(row["start"], row["end"], window_start, window_end)
    ]
    if not selected:
        return None
    selected.sort(key=lambda row: row["start"])
    cursor = window_start
    total = 0.0
    for row in selected:
        if row["start"] != cursor:
            return None
        if row["end"] - row["start"] != dt.timedelta(hours=1):
            return None
        number = _finite_number(row.get("value"))
        if number is None:
            return None
        total += number
        cursor = row["end"]
    if cursor != window_end:
        return None
    return total


def _band(value: float, thresholds: tuple[float, ...]) -> int:
    for index, threshold in enumerate(thresholds):
        if value < threshold:
            return index
    return len(thresholds)


def _wind_level(value: float | None) -> int | None:
    return None if value is None else _band(value, (25.0, 35.0, 45.0, 58.0))


def _qpf_vulnerability_level(value: float | None) -> int | None:
    return None if value is None else _band(value, (0.50, 1.00, 2.00, 3.00))


def _qpf_direct_level(value: float | None) -> int | None:
    level = _qpf_vulnerability_level(value)
    return None if level is None else min(level, 1)


def _rain_level(value: float | None) -> int | None:
    return None if value is None else _band(value, (1.00, 2.00, 3.00, 5.00))


def _downburst_level(value: float | None) -> int | None:
    return None if value is None else _band(value, (25.0, 45.0, 65.0, 80.0))


def _ice_level(value: float | None) -> int | None:
    return None if value is None else _band(value, (0.01, 0.10, 0.25, 0.50))


def _snow_level(value: float | None) -> int | None:
    if value is None:
        return None
    if value < 1.0:
        return 0
    if value < 2.0:
        return 1
    if value < 4.0:
        return 2
    return 3


def _cold_level(value: float | None) -> int | None:
    if value is None:
        return None
    if value > 20.0:
        return 0
    if value >= 10.0:
        return 1
    return 2


def _spc_level(category: str | None) -> int | None:
    if category is None:
        return None
    return {
        "General": 0,
        "Thunderstorms": 0,
        "Marginal": 1,
        "Slight": 1,
        "Enhanced": 2,
        "Moderate": 3,
        "High": 4,
    }.get(category)


def _tree_level(
    wind_level: int | None,
    downburst_level: int | None,
    qpf_level: int | None,
    rain_level: int | None,
) -> int | None:
    if None in (wind_level, downburst_level, qpf_level, rain_level):
        return None
    assert wind_level is not None
    assert downburst_level is not None
    assert qpf_level is not None
    assert rain_level is not None

    downburst_floor = 0
    if downburst_level == 2:
        downburst_floor = 1
    elif downburst_level == 3:
        downburst_floor = 2
    elif downburst_level >= 4:
        downburst_floor = 3

    mechanical = max(wind_level, downburst_floor)
    moisture = max(qpf_level, rain_level)

    if mechanical == 0:
        return 0 if moisture < 2 else 1
    if mechanical == 1:
        return 1
    level = mechanical
    if moisture >= 2:
        level = min(4, level + 1)
    return level


def _planning_components(
    *,
    wind_gust_mph: float | None,
    qpf_24_in: float | None,
    rainfall_72_in: float | None,
    ice_accretion_in: float | None,
    snowfall_in: float | None,
    min_temp_f: float | None,
    downburst_index: float | None,
    spc_category: str | None,
    load_stress_level: int | None,
) -> dict[str, int | None]:
    wind_level = _wind_level(wind_gust_mph)
    qpf_vulnerability = _qpf_vulnerability_level(qpf_24_in)
    rain_level = _rain_level(rainfall_72_in)
    downburst_level = _downburst_level(downburst_index)
    tree_level = _tree_level(
        wind_level,
        downburst_level,
        qpf_vulnerability,
        rain_level,
    )
    load_level = (
        None
        if load_stress_level is None
        else max(0, min(4, load_stress_level - 1))
    )
    return {
        "Tree Failure": tree_level,
        "Downburst": downburst_level,
        "Forecast Surface Gust": wind_level,
        "Forecast QPF — direct contribution": _qpf_direct_level(qpf_24_in),
        "SPC Outlook": _spc_level(spc_category),
        "Ice": _ice_level(ice_accretion_in),
        "Snow": _snow_level(snowfall_in),
        "Cold Weather": _cold_level(min_temp_f),
        "Load Stress": load_level,
    }


def _planning_floor(
    components: dict[str, int | None],
) -> tuple[int, str]:
    available = [(name, level) for name, level in components.items() if level is not None]
    if not available:
        return 0, "No supported hazard"
    level = max(value for _, value in available)
    preferred = [
        "Tree Failure",
        "Downburst",
        "Forecast Surface Gust",
        "Ice",
        "Snow",
        "Cold Weather",
        "Forecast QPF — direct contribution",
        "SPC Outlook",
        "Load Stress",
    ]
    tied = {name for name, value in available if value == level}
    for name in preferred:
        if name in tied:
            return level, name
    return level, next(iter(tied))


def _timeline_label(value: dt.datetime, now: dt.datetime) -> str:
    local = value.astimezone(EASTERN)
    date = local.date()
    if date == now.astimezone(EASTERN).date():
        prefix = "Today"
    elif date == now.astimezone(EASTERN).date() + dt.timedelta(days=1):
        prefix = "Tomorrow"
    else:
        prefix = local.strftime("%a")
    hour = local.strftime("%I %p").lstrip("0")
    return f"{prefix} {hour}"


def build_timeline(
    nws: dict[str, Any],
    now: dt.datetime,
    rainfall_72_in: float | None,
    downburst_index: int | None,
    spc_category: str | None,
    downburst_valid_date: str | None,
    load_stress_level: int | None,
) -> list[dict[str, Any]]:
    # Work in elapsed UTC hours so repeated/skipped Eastern DST hours cannot
    # create a gap or overlap in the source-aligned forecast intervals.
    base = nws["qpf_window_start"].astimezone(dt.UTC)
    offsets = (*range(0, 24, 3), *range(24, 72, 6))
    rows: list[dict[str, Any]] = []
    for offset in offsets:
        valid = base + dt.timedelta(hours=offset)
        interval_hours = 3 if offset < 24 else 6
        short_end = valid + dt.timedelta(hours=interval_hours)
        forward_end = valid + dt.timedelta(hours=24)

        gust = _series_max(nws["gust_series"], valid, short_end)
        interval_qpf = _sum_hourly_qpf(nws["qpf_hourly_rows"], valid, short_end)
        qpf_24 = _sum_hourly_qpf(nws["qpf_hourly_rows"], valid, forward_end)
        min_temp = _series_min(nws["temperature_series"], valid, forward_end)
        snow = conservative_accumulation(
            nws["snow_raw_values"], valid, forward_end
        )
        if snow is not None and nws["snow_uom"] == "wmoUnit:mm":
            snow = _mm_to_in(snow)
        ice = conservative_accumulation(
            nws["ice_raw_values"], valid, forward_end
        )
        if ice is not None and nws["ice_uom"] == "wmoUnit:mm":
            ice = _mm_to_in(ice)

        local_date = valid.astimezone(EASTERN).date().isoformat()
        downburst_available = (
            downburst_index is not None
            and downburst_valid_date is not None
            and local_date == downburst_valid_date
            and (short_end - dt.timedelta(microseconds=1))
            .astimezone(EASTERN).date().isoformat() == downburst_valid_date
        )
        bucket_downburst = downburst_index if downburst_available else None
        bucket_spc = spc_category if downburst_available else None

        nws_fields = {
            "forecast gust": gust,
            "interval QPF": interval_qpf,
            "next-24-hour QPF": qpf_24,
            "minimum temperature": min_temp,
            "snowfall": snow,
            "ice accretion": ice,
        }
        missing_nws = [name for name, value in nws_fields.items() if value is None]
        complete = (
            downburst_available and bucket_spc is not None and not missing_nws
            and rainfall_72_in is not None and load_stress_level is not None
        )
        note = (
            "Current Downburst assessment applies throughout this forecast interval."
            if downburst_available
            else "Downburst is not assessed for the full forecast interval beyond the current Daily Downburst Model valid date."
        )
        if missing_nws:
            note += " Unavailable NWS fields: " + ", ".join(missing_nws) + "."
        if rainfall_72_in is None:
            note += " ECONet antecedent rainfall baseline is unavailable."

        rows.append(
            {
                "label": _timeline_label(valid, now),
                "valid_time": valid.astimezone(EASTERN).isoformat(),
                "interval_end": short_end.astimezone(EASTERN).isoformat(),
                "forecast_hour": offset,
                "interval_hours": interval_hours,
                "downburst_index": bucket_downburst,
                "downburst_status": "Available" if downburst_available else "Not Assessed",
                "spc_category": bucket_spc,
                "spc_status": "Available" if bucket_spc is not None else "Not Assessed",
                "wind_gust_mph": None if gust is None else round(gust, 1),
                "interval_qpf_in": None if interval_qpf is None else round(interval_qpf, 4),
                "qpf_24_in": None if qpf_24 is None else round(qpf_24, 4),
                "rainfall_72_in": rainfall_72_in,
                **({"rainfall_72_status": "Current observed baseline"}
                   if rainfall_72_in is not None else {}),
                "ice_accretion_in": None if ice is None else round(ice, 4),
                "snowfall_in": None if snow is None else round(snow, 4),
                "min_temp_f": None if min_temp is None else round(min_temp, 1),
                "load_stress_level": load_stress_level,
                "load_stress_status": "Manual" if load_stress_level is not None else "Not Assessed",
                "data_status": "Complete" if complete else "Partial",
                "note": note,
            }
        )
    return rows


def build_daily(
    nws: dict[str, Any],
    now: dt.datetime,
    rainfall_72_in: float | None,
    downburst_index: int | None,
    spc_category: str | None,
    downburst_valid_date: str | None,
    load_stress_level: int | None,
) -> list[dict[str, Any]]:
    # Keep consecutive 24-hour source windows across both DST transitions.
    base = nws["qpf_window_start"].astimezone(dt.UTC)
    results: list[dict[str, Any]] = []
    for day_index in range(7):
        start = base + dt.timedelta(hours=24 * day_index)
        end = start + dt.timedelta(hours=24)
        local_date = start.astimezone(EASTERN).date()
        gust = _series_max(nws["gust_series"], start, end)
        qpf_24 = _sum_hourly_qpf(nws["qpf_hourly_rows"], start, end)
        min_temp = _series_min(nws["temperature_series"], start, end)
        snow = conservative_accumulation(nws["snow_raw_values"], start, end)
        if snow is not None and nws["snow_uom"] == "wmoUnit:mm":
            snow = _mm_to_in(snow)
        ice = conservative_accumulation(nws["ice_raw_values"], start, end)
        if ice is not None and nws["ice_uom"] == "wmoUnit:mm":
            ice = _mm_to_in(ice)

        # A rolling 24h period may only overlap the daily handoff.
        # Keep the known hazard as a floor without extending it past midnight.
        downburst_available = (
            downburst_index is not None and local_date.isoformat() == downburst_valid_date
        )
        full_coverage = downburst_available and (
            end - dt.timedelta(microseconds=1)
        ).astimezone(EASTERN).date() == local_date
        bucket_downburst = downburst_index if downburst_available else None
        bucket_spc = spc_category if downburst_available else None

        components = _planning_components(
            wind_gust_mph=gust,
            qpf_24_in=qpf_24,
            rainfall_72_in=rainfall_72_in,
            ice_accretion_in=ice,
            snowfall_in=snow,
            min_temp_f=min_temp,
            downburst_index=bucket_downburst,
            spc_category=bucket_spc,
            load_stress_level=load_stress_level,
        )
        level, hazard = _planning_floor(components)

        required_nws = all(
            value is not None for value in (gust, qpf_24, min_temp, snow, ice)
        )
        completeness = (
            "Complete"
            if full_coverage and required_nws and rainfall_72_in is not None
            and bucket_spc is not None and load_stress_level is not None
            else "Partial"
        )

        if day_index == 0:
            label = "Today"
        elif day_index == 1:
            label = "Tomorrow"
        else:
            label = local_date.strftime("%a")

        note_parts = []
        if gust is not None:
            note_parts.append(f"Max gust {gust:.0f} mph")
        if qpf_24 is not None:
            note_parts.append(f"24h QPF {qpf_24:.2f} in")
        if min_temp is not None:
            note_parts.append(f"Min temp {min_temp:.0f} F")
        if downburst_available:
            note_parts.append(f"Downburst Index {bucket_downburst}" + (
                "" if full_coverage else " applies only until midnight Eastern"
            ))
        else:
            note_parts.append("Downburst not assessed for this planning period")
        if completeness == "Partial":
            note_parts.append("planning floor only")

        results.append(
            {
                "label": label,
                "forecast_date": local_date.isoformat(),
                "window_start": start.astimezone(EASTERN).isoformat(),
                "window_end": end.astimezone(EASTERN).isoformat(),
                "overall_level": level,
                "primary_hazard": hazard if level > 0 else "None",
                "note": "; ".join(note_parts) + ".",
                "data_status": completeness,
                "downburst_status": "Available" if full_coverage else "Not Assessed",
                "downburst_coverage": ("Full" if full_coverage else
                                       "Partial" if downburst_available else "None"),
                "wind_gust_mph": None if gust is None else round(gust, 1),
                "qpf_24_in": None if qpf_24 is None else round(qpf_24, 4),
                "min_temp_f": None if min_temp is None else round(min_temp, 1),
                "ice_accretion_in": None if ice is None else round(ice, 4),
                "snowfall_in": None if snow is None else round(snow, 4),
            }
        )
    return results


def _source_call(stage, function, *args):
    """Attach a fixed diagnostic tag without recording request URLs or bodies."""
    try:
        return function(*args)
    except Exception as exc:
        exc.hub_stage = stage
        raise


def fetch_nws_weather(now: dt.datetime) -> dict[str, Any]:
    point = _source_call("NWS point", _fetch_json, NWS_POINT_URL)
    grid_url = point.get("properties", {}).get("forecastGridData")
    if not isinstance(grid_url, str):
        raise ValueError("NWS point metadata did not provide forecastGridData")
    grid = _source_call("NWS grid", _fetch_json, grid_url)
    dwml = _source_call("NWS digital forecast", _fetch_text, NWS_DWML_URL)
    qpf = _source_call("NWS hourly precipitation", source_aligned_qpf_24, dwml, now)

    qpf_start = qpf["window_start"]
    qpf_end = qpf["window_end"]
    forecast_end = qpf_start.astimezone(dt.UTC) + dt.timedelta(hours=72)

    gust_uom, gust_values = _grid_values(grid, "windGust")
    gust_converter = _kmh_to_mph if gust_uom == "wmoUnit:km_h-1" else None
    gust_series = _converted_grid_series(gust_values, gust_converter)
    gust = _series_max(gust_series, qpf_start, qpf_end)

    temp_uom, temp_values = _grid_values(grid, "temperature")
    temp_converter = _c_to_f if temp_uom == "wmoUnit:degC" else None
    temperature_series = _converted_grid_series(temp_values, temp_converter)
    min_temp = _series_min(temperature_series, qpf_start, forecast_end)

    snow_uom, snow_values = _grid_values(grid, "snowfallAmount")
    snow = conservative_accumulation(snow_values, qpf_start, forecast_end)
    if snow is not None and snow_uom == "wmoUnit:mm":
        snow = _mm_to_in(snow)

    ice_uom, ice_values = _grid_values(grid, "iceAccumulation")
    ice = conservative_accumulation(ice_values, qpf_start, forecast_end)
    if ice is not None and ice_uom == "wmoUnit:mm":
        ice = _mm_to_in(ice)

    update_time = _parse_time(grid.get("properties", {}).get("updateTime"))

    return {
        "grid_url": grid_url,
        "source_update_time": update_time or qpf["source_creation_time"],
        "qpf_window_start": qpf_start,
        "qpf_window_end": qpf_end,
        "qpf_24_in": qpf["qpf_24_in"],
        "qpf_hourly_rows": qpf["hourly_rows"],
        "wind_gust_mph": gust,
        "gust_series": gust_series,
        "min_temp_f": min_temp,
        "temperature_series": temperature_series,
        "snowfall_in": snow,
        "snow_uom": snow_uom,
        "snow_raw_values": snow_values,
        "ice_accretion_in": ice,
        "ice_uom": ice_uom,
        "ice_raw_values": ice_values,
    }


def fetch_nws_alert(now: dt.datetime) -> dict[str, Any]:
    data = _fetch_json(NWS_ALERT_URL)
    candidates: list[dict[str, Any]] = []
    if not isinstance(data, dict) or not isinstance(data.get("features"), list):
        raise ValueError("Missing NWS alert collection")
    for feature in data["features"]:
        properties = feature.get("properties", {})
        event = properties.get("event")
        if not isinstance(event, str) or not event.strip():
            raise ValueError("Missing NWS event name")
        if properties.get("status", "Actual") != "Actual" or properties.get("messageType") == "Cancel":
            continue
        expires = _parse_time(properties.get("expires"))
        ends = _parse_time(properties.get("ends"))
        effective = _parse_time(properties.get("effective"))
        onset = _parse_time(properties.get("onset"))
        end = min((t for t in (ends, expires) if t), default=None)
        # alerts/active represents currently issued products. Preserve an
        # issued watch even when its hazard onset is later today/tomorrow; the
        # Hub needs to display that watch before the effective period begins.
        # Only discard products whose expiration/end time has already passed.
        _start = onset or effective
        if end and now >= end:
            continue
        candidates.append(properties)

    if not candidates:
        return {
            "event": "None",
            "source_time": None,
            "notes": "No active NWS alert returned for the Morganton point.",
        }

    def key(properties: dict[str, Any]) -> tuple[int, dt.datetime]:
        event = str(properties.get("event") or "")
        sent = _parse_time(properties.get("sent")) or dt.datetime.min.replace(
            tzinfo=dt.UTC
        )
        return ALERT_PRIORITY.get(event, 1), sent

    chosen = max(candidates, key=key)
    event = str(chosen.get("event") or "None")
    source_time = (
        _parse_time(chosen.get("sent"))
        or _parse_time(chosen.get("effective"))
        or _parse_time(chosen.get("onset"))
    )
    expiration = min((stamp for stamp in (_parse_time(chosen.get("expires")),
                                          _parse_time(chosen.get("ends"))) if stamp), default=None)
    area = chosen.get("areaDesc")
    headline = chosen.get("headline")
    notes_parts = [f"Active NWS alert selected for Hub display: {event}."]
    if area:
        notes_parts.append(f"Area: {area}.")
    if headline:
        notes_parts.append(f"Headline: {headline}")
    return {
        "event": event,
        "source_time": source_time,
        "expires": expiration,
        "display": (headline or event)[:240],
        "notes": " ".join(notes_parts),
    }


def _choose_econet(repo_root: Path, now: dt.datetime) -> dict[str, Any] | None:
    candidates = []
    now = now.astimezone(dt.UTC)
    for filename in (HOURLY, "morg-econet-0830.json", "morg-econet-1030.json"):
        value = _read_json(repo_root / "current" / filename)
        if not value or (filename == HOURLY and not valid_hourly(value, now)):
            continue
        try:
            generated = timestamp(value.get("generated_at"))
            rain = value["rainfall"]["72h"]
            amount = _finite_number(rain.get("total_inches"))
            # A fresh soil sample cannot make an older rainfall record current.
            observed = timestamp(rain.get("through_observation_time",
                                          value["freshness"].get("latest_accepted_observation_time")))
            if (not generated or generated > now or not observed or observed > generated
                    or amount is None or amount < 0 or value.get("status") == "unavailable"
                    or value.get("station", {}).get("id", "MORG") != "MORG"
                    or value.get("quality_control", {}).get("flag_metadata_verified") is False
                    or ("coverage_percent" in rain and not MIN_RAIN_COVERAGE_PCT <= rain["coverage_percent"] <= 100)):
                continue
            candidates.append(dict(value, _filename=filename, _generated=generated,
                                   _observed=observed))
        except (KeyError, AttributeError, TypeError):
            continue
    return max(candidates, key=lambda item: (item["_observed"], item["_generated"]), default=None)


def _econet_context(
    repo_root: Path,
    now: dt.datetime,
) -> tuple[float | None, dict[str, Any]]:
    econet = _choose_econet(repo_root, now)
    if econet is None:
        return None, {
            "status": "Unavailable",
            "notes": "No usable MORG rainfall record passed the observation and coverage checks.",
        }

    rainfall = econet.get("rainfall", {}).get("72h", {}).get("total_inches")
    rainfall_value = _finite_number(rainfall)
    latest = econet["_observed"]
    source_threshold_minutes = _finite_number(
        econet.get("freshness", {}).get("maximum_current_age_minutes")
    )
    # An ECONet source file may predate a freshness-policy change.
    # Apply the current approved policy in the Hub without rewriting source history.
    threshold_minutes = MAX_CURRENT_AGE_MINUTES
    status = "Available"
    age_hours = None
    if latest is not None:
        age_hours = (now.astimezone(dt.UTC) - latest).total_seconds() / 3600.0
    if (
        latest is None
        or source_threshold_minutes is None
        or age_hours is None
        or age_hours * 60.0 > threshold_minutes
    ):
        status = "Stale"

    if econet.get("status") == "stale" and "through_observation_time" not in econet["rainfall"]["72h"]:
        status = "Stale"
    coverage = econet.get("rainfall", {}).get("72h", {}).get("coverage_percent")
    notes = (
        f"MORG ECONet source file {econet['_filename']}. "
        f"Rolling 72-hour rainfall={rainfall_value if rainfall_value is not None else 'unavailable'} in"
    )
    if coverage is not None:
        notes += f" with {coverage}% coverage."
    else:
        notes += "."
    if latest is not None:
        notes += f" Latest accepted observation={latest.astimezone(EASTERN).isoformat()}."
    if threshold_minutes is not None:
        notes += f" Freshness threshold={threshold_minutes} minutes."

    source = {
        "status": status,
        "retrieved_at": econet["_generated"].isoformat(),
        "notes": notes,
    }
    if latest is not None:
        source["observation_time"] = latest.astimezone(EASTERN).isoformat()
    if threshold_minutes is not None:
        source["freshness_threshold_hours"] = threshold_minutes / 60.0

    # Use permitted derived observations only; never republish the exact
    # current/absolute soil moisture readings from NCSCO CLOUDS.
    stale_depths = []
    soil_context: dict[str, Any] = {}
    for depth in ("10cm", "20cm"):
        raw = econet.get("soil_moisture", {}).get(depth, {})
        if not isinstance(raw, dict):
            raw = {}
        sample = timestamp(raw.get("observation_time"))
        if raw and (not sample or not 0 <= (now.astimezone(dt.UTC) - sample).total_seconds()
                    <= threshold_minutes * 60):
            stale_depths.append(depth)
        soil_context[depth] = {
            "status": raw.get("status"),
            "observation_time": raw.get("observation_time"),
            "seven_day_percentile": _finite_number(raw.get("seven_day_percentile")),
            "change_24h_m3m3": _finite_number(raw.get("change_24h_m3m3")),
            "qc_score": raw.get("qc_score"),
            "qc_status": raw.get("qc_status"),
        }
    source["derived_context"] = {
        "station_id": econet.get("station", {}).get("id"),
        "qc_metadata_verified": econet.get("quality_control", {}).get(
            "flag_metadata_verified"
        ) is True,
        "rainfall_24_in": _finite_number(
            econet.get("rainfall", {}).get("24h", {}).get("total_inches")
        ),
        "rainfall_72_in": rainfall_value,
        "rainfall_24_coverage_percent": _finite_number(
            econet.get("rainfall", {}).get("24h", {}).get("coverage_percent")
        ),
        "rainfall_72_coverage_percent": _finite_number(
            econet.get("rainfall", {}).get("72h", {}).get("coverage_percent")
        ),
        "rainfall_168_in": _finite_number(
            econet.get("rainfall", {}).get("168h", {}).get("total_inches")
        ),
        "rainfall_168_coverage_percent": _finite_number(
            econet.get("rainfall", {}).get("168h", {}).get("coverage_percent")
        ),
        "soil_moisture": soil_context,
    }
    if stale_depths:
        source["stale_soil_depths"] = stale_depths
        source["notes"] += " Stale soil observations at " + ", ".join(stale_depths) + "."
    if source["status"] == "Stale":
        source["notes"] += " Last known only. Excluded from current risk calculations."
    return rainfall_value, source


def _hrrr_source(repo_root: Path, now: dt.datetime) -> dict[str, Any]:
    hrrr = _read_json(repo_root / "current" / "burke-hrrr-12z.json")
    if hrrr is None:
        return {"status": "Unavailable", "notes": "HRRR repository snapshot unavailable."}

    generated = _parse_time(hrrr.get("generated_at"))
    published = _parse_time(hrrr.get("snapshot_published_at"))
    cycle = _parse_time(hrrr.get("cycle_initialized"))
    through = _parse_time(hrrr.get("through"))
    today = now.astimezone(EASTERN).date()
    status = "Available"
    if cycle is None or cycle.astimezone(EASTERN).date() != today:
        status = "Stale"
    if through is not None and through <= now:
        status = "Stale"

    source: dict[str, Any] = {
        "status": status,
        "notes": (
            "Burke County HRRR decision-support extraction. Used as an input to "
            "the late-morning Daily Downburst Model, not as the Hub Downburst Index."
        ),
    }
    if generated is not None:
        source["observation_time"] = generated.isoformat()
    if published is not None:
        source["retrieved_at"] = published.isoformat()
    elif generated is not None:
        source["retrieved_at"] = generated.isoformat()
    return source


def _downburst_handoff(
    repo_root: Path,
    now: dt.datetime,
) -> tuple[int | None, str | None, dict[str, Any], dict[str, Any]]:
    value = _read_json(repo_root / "current" / "downburst-outlook.json")
    unavailable = {
        "status": "Unavailable",
        "notes": "No valid current Daily Downburst Model handoff was available.",
    }
    if value is None:
        return None, None, unavailable, unavailable.copy()

    valid_date = value.get("valid_date")
    today = now.astimezone(EASTERN).date().isoformat()
    index = _finite_number(value.get("downburst_index"))
    issued = _parse_time(value.get("issued_at"))
    if (
        valid_date != today
        or index is None
        or not 0 <= index <= 100
        or issued is None
    ):
        return None, None, unavailable, unavailable.copy()

    spc_category = value.get("spc_category")
    allowed_spc = {
        "General",
        "Thunderstorms",
        "Marginal",
        "Slight",
        "Enhanced",
        "Moderate",
        "High",
    }
    if spc_category not in allowed_spc:
        spc_category = None

    basis = value.get("index_basis")
    verdict = value.get("verdict")
    confidence = value.get("confidence")
    source_run = value.get("source_run")

    # The 8:30 AM Initial is intentionally superseded by the late-morning
    # Model Refresh. After 11:20 AM local time, do not silently keep using an
    # 8:30 handoff if the 11:00 publication failed. Make the Hub degrade
    # visibly until a current late-morning handoff arrives.
    local_now = now.astimezone(EASTERN)
    late_refresh_cutoff = local_now.replace(
        hour=11, minute=20, second=0, microsecond=0
    )
    if source_run == "8:30 AM Initial" and local_now >= late_refresh_cutoff:
        stale = {
            "status": "Stale",
            "observation_time": issued.isoformat(),
            "retrieved_at": now.isoformat(),
            "notes": (
                "The 8:30 AM Initial Downburst handoff has passed the "
                "11:20 AM late-refresh cutoff, but no current 11:00 AM "
                "Model Refresh handoff is published. Treat Downburst and "
                "SPC handoff inputs as unresolved until refreshed."
            ),
        }
        return None, None, stale, stale.copy()

    model_type = value.get("model_type")
    model_version = value.get("deterministic_model_version")
    if model_type == "Deterministic":
        model_label = (
            f"Deterministic Downburst Model v{model_version}"
            if model_version
            else "Deterministic Downburst Model"
        )
    else:
        model_label = "Daily Downburst Model"

    downburst_source = {
        "status": "Available",
        "observation_time": issued.isoformat(),
        "retrieved_at": now.isoformat(),
        "notes": (
            f"{model_label} handoff from {source_run or 'current run'}; "
            f"verdict={verdict}; index={int(index)}; confidence={confidence}. "
            f"{basis or ''}"
        ).strip(),
    }

    if spc_category is None:
        spc_source: dict[str, Any] = {
            "status": "Unavailable",
            "notes": "Current Downburst handoff did not include a supported SPC category.",
        }
    else:
        spc_time = _parse_time(value.get("spc_issued_at"))
        spc_source = {
            "status": "Available",
            "retrieved_at": now.isoformat(),
            "notes": (
                f"SPC category carried by the {model_label} handoff: "
                f"{spc_category}."
            ),
        }
        if spc_time is not None:
            spc_source["observation_time"] = spc_time.isoformat()
        else:
            spc_source["notes"] += " Exact SPC issue time was not established."
    return int(index), spc_category, downburst_source, spc_source


def _load_stress(
    repo_root: Path,
    now: dt.datetime,
) -> tuple[int | None, dict[str, Any]]:
    value = _read_json(repo_root / "current" / "load-stress.json")
    if value is None:
        return None, {
            "status": "Not Assessed",
            "notes": "No current manual Morganton Electric Load Stress assessment file.",
        }
    level = value.get("level")
    if isinstance(level, bool) or not isinstance(level, int) or level not in range(1, 6):
        return None, {
            "status": "Not Assessed",
            "notes": "Load Stress assessment file did not contain a valid Level 1-5 value.",
        }
    assessed = timestamp(value.get("assessed_at"))
    age = (now.astimezone(dt.UTC) - assessed).total_seconds() if assessed else None
    review = ("Unknown assessment time" if age is None or age < 0 else
              "Review due" if age >= 86400 else "Current")
    labels = {
        1: "Normal",
        2: "Awareness",
        3: "Elevated",
        4: "Storm Posture",
        5: "Major Event",
    }
    source: dict[str, Any] = {
        "status": "Manual",
        "retrieved_at": now.isoformat(),
        "notes": (
            f"Morganton Electric manual Load Stress assessment: Level {level} — "
            f"{labels[level]}. Not inferred from weather."
        ),
    }
    source["review_status"] = review
    source["review_interval_hours"] = 24
    if assessed is not None and age >= 0:
        source["observation_time"] = assessed.astimezone(EASTERN).isoformat()
        source["review_due_at"] = (assessed + dt.timedelta(hours=24)).isoformat()
    if review != "Current":
        source["notes"] += " Reaffirm the manual level. The prior value remains in effect pending review."
    return level, source


def build_snapshot(
    repo_root: Path,
    now: dt.datetime | None = None,
    *,
    weather_loader=None,
    alert_loader=None,
) -> dict[str, Any]:
    now = now or dt.datetime.now(dt.UTC)
    if now.tzinfo is None:
        now = now.replace(tzinfo=dt.UTC)
    now = now.astimezone(EASTERN)

    missing: list[str] = []
    sources: dict[str, Any] = {}
    severe: dict[str, Any] = {}
    winter: dict[str, Any] = {}
    nws: dict[str, Any] | None = None
    timeline: list[dict[str, Any]] = []
    daily: list[dict[str, Any]] = []

    try:
        nws = (weather_loader or fetch_nws_weather)(now)
        if nws["wind_gust_mph"] is not None:
            severe["wind_gust_mph"] = round(nws["wind_gust_mph"], 1)
        else:
            missing.append("severe.wind_gust_mph")
        severe["qpf_24_in"] = round(float(nws["qpf_24_in"]), 4)
        if nws["min_temp_f"] is not None:
            winter["min_temp_f"] = round(nws["min_temp_f"], 1)
        else:
            missing.append("winter.min_temp_f")
        if nws["snowfall_in"] is not None:
            winter["snowfall_in"] = round(nws["snowfall_in"], 4)
        else:
            missing.append("winter.snowfall_in")
        if nws["ice_accretion_in"] is not None:
            winter["ice_accretion_in"] = round(nws["ice_accretion_in"], 4)
        else:
            missing.append("winter.ice_accretion_in")

        source_time = nws["source_update_time"]
        sources["nws_nbm"] = {
            "status": "Available",
            "observation_time": source_time.isoformat() if source_time else now.isoformat(),
            "retrieved_at": now.isoformat(),
            "valid_time": nws["qpf_window_start"].isoformat(),
            "notes": (
                "Schema source bucket retained for backward compatibility. Actual source is "
                "NWS Digital Forecast / NDFD and api.weather.gov grid data for Morganton. "
                f"Source-aligned 24-hour QPF window {nws['qpf_window_start'].isoformat()} "
                f"through {nws['qpf_window_end'].isoformat()}, 24 consecutive NWS one-hour "
                "QPF slots, no minute-level prorating. Wind gust uses the maximum NWS grid "
                "windGust overlapping the same 24-hour window. Minimum temperature uses "
                "NWS hourly grid temperature through 72 hours. Snow and ice use NWS grid "
                "accumulation intervals conservatively; non-zero partial boundary intervals "
                "are unavailable rather than prorated. The 72-hour timeline uses "
                "eight 3-hour intervals followed by eight 6-hour intervals. Interval "
                "QPF sums consecutive NWS hourly slots; next-24-hour QPF is retained "
                "separately for tree-moisture vulnerability."
            ),
        }
    except Exception as exc:
        missing.extend(
            [
                "severe.wind_gust_mph",
                "severe.qpf_24_in",
                "winter.min_temp_f",
                "winter.snowfall_in",
                "winter.ice_accretion_in",
            ]
        )
        sources["nws_nbm"] = {
            "status": "Unavailable",
            "retrieved_at": now.isoformat(),
            "notes": f"NWS Digital Forecast / grid retrieval failed ({type(exc).__name__})",
        }

    try:
        alert = (alert_loader or fetch_nws_alert)(now)
        severe["nws_alert"] = alert["event"]
        # The point feed is display evidence only. Never synthesize a utility
        # service-area verification flag or infer a type from a headline.
        if alert["event"] != "None":
            severe["nws_alert_display"] = alert.get("display") or alert["event"][:240]
            if alert["event"] in {"Severe Thunderstorm Watch", "Severe Thunderstorm Warning",
                                  "Tornado Watch", "Tornado Warning"}:
                severe["nws_alert_type"] = alert["event"]
                severe["nws_alert_active"] = True
            if alert.get("expires"):
                severe["nws_alert_valid_until"] = alert["expires"].isoformat()
        alert_source: dict[str, Any] = {
            "status": "Available",
            "retrieved_at": now.isoformat(),
            "notes": alert["notes"],
        }
        if alert["source_time"] is not None:
            alert_source["observation_time"] = alert["source_time"].isoformat()
        sources["nws_alerts"] = alert_source
    except Exception as exc:
        sources["nws_alerts"] = {
            "status": "Unavailable",
            "retrieved_at": now.isoformat(),
            "notes": f"NWS alert retrieval failed; alert applicability unknown ({type(exc).__name__})",
        }
        missing.append("severe.nws_alert_applicability")

    rainfall_72, econet_source = _econet_context(repo_root, now)
    sources["econet"] = econet_source
    if econet_source["status"] != "Available":
        if rainfall_72 is not None:
            severe["last_known_rainfall_72_in"] = rainfall_72
        rainfall_72 = None
    if rainfall_72 is not None:
        severe["rainfall_72_in"] = rainfall_72
    else:
        missing.append("severe.rainfall_72_in")

    derived_econet = econet_source.get("derived_context", {})
    if derived_econet.get("rainfall_168_in") is not None:
        severe["rainfall_168_in"] = derived_econet["rainfall_168_in"]
    if derived_econet.get("soil_moisture"):
        severe["soil_moisture_context"] = derived_econet["soil_moisture"]

    # Prefer a validated, same-date independent briefing if one was provided.
    # Otherwise derive the conservative daily moisture screening result from
    # QC-accepted ECONet context. This does NOT alter the downburst score,
    # calculated tree-failure composite, forecast risk, or management posture.
    # Rainfall and soil sensors can report on different minutes. Only the
    # vegetation screen depends on both streams being within three hours.
    stale_depths = econet_source.get("stale_soil_depths", [])
    vegetation_input = dict(econet_source, status="Stale") if stale_depths else econet_source
    vegetation_assessment, vegetation_source = evaluated_vegetation_context(
        repo_root, now, vegetation_input
    )
    if vegetation_assessment is None:
        manual_source = vegetation_source
        vegetation_assessment, vegetation_source = automated_vegetation_context(
            now, vegetation_input
        )
        if manual_source.get("status") == "Unavailable":
            vegetation_source["manual_handoff_status"] = "Rejected"
            vegetation_source["manual_handoff_note"] = manual_source.get("notes")
    sources["vegetation_vulnerability"] = vegetation_source
    if vegetation_assessment is not None:
        severe["vegetation_vulnerability"] = vegetation_assessment

    # Vegetation screening above checks QC as of retrieval. Publish current
    # health separately so stale samples cannot appear current downstream.
    for depth in stale_depths:
        soil = derived_econet["soil_moisture"][depth]
        if soil["status"] == "current":
            soil["status"] = "stale"
    sources["hrrr"] = _hrrr_source(repo_root, now)

    downburst_index, spc_category, downburst_source, spc_source = _downburst_handoff(
        repo_root, now
    )
    sources["downburst_workflow"] = downburst_source
    sources["spc"] = spc_source
    if downburst_index is not None:
        severe["downburst_index"] = downburst_index
    else:
        missing.append("severe.downburst_index")
    if spc_category is not None:
        severe["spc_category"] = spc_category
    else:
        missing.append("severe.spc_category")

    load_level, load_source = _load_stress(repo_root, now)
    sources["load_stress"] = load_source
    if load_level is not None:
        winter["load_stress_level"] = load_level
    else:
        missing.append("winter.load_stress_level")

    handoff = _read_json(repo_root / "current" / "downburst-outlook.json") or {}
    downburst_valid_date = handoff.get("valid_date")
    if not isinstance(downburst_valid_date, str):
        downburst_valid_date = None

    if nws is not None:
        timeline = build_timeline(
            nws,
            now,
            rainfall_72,
            downburst_index,
            spc_category,
            downburst_valid_date,
            load_level,
        )
        daily = build_daily(
            nws,
            now,
            rainfall_72,
            downburst_index,
            spc_category,
            downburst_valid_date,
            load_level,
        )

    for row in timeline + daily:
        row["rainfall_72_freshness"] = econet_source["status"]
        row["load_stress_review"] = load_source.get("review_status", "Not Assessed")
        if econet_source["status"] == "Stale":
            row["note"] = row["note"].replace("ECONet antecedent rainfall baseline is unavailable.", "").strip()
            row["note"] += " MORG rainfall is stale and excluded."
        elif rainfall_72 is None and "window_start" in row:
            row["note"] += " MORG rainfall is unavailable."
    missing = sorted(set(missing))
    completeness = "Complete controlling inputs" if not missing else "Partial / Degraded"
    if stale_depths and rainfall_72 is not None:
        completeness = ("Rainfall current" if not missing else completeness) + " · Soil observations stale"
    if load_source.get("review_status") not in (None, "Current"):
        completeness = ("Weather inputs available" if not missing and not stale_depths else completeness) + " · Load Stress review due"
    notes = (
        "Automatically assembled controlled-pilot snapshot from the Morganton weather "
        "workflow. Defaults to REVIEWED and never self-designates OPERATIONAL. Daily "
        "Downburst Model supplies the reviewed Downburst Index/SPC handoff; NWS Digital "
        "Forecast/grid data supply wind, QPF, temperature, snow and ice; MORG ECONet "
        "supplies antecedent rainfall and permitted derived soil context; "
        "a QC-validated automated vegetation-moisture screening result (or "
        "separately validated, same-day qualitative briefing when supplied) "
        "is kept separate from calculated forecast risk; Load Stress remains manual."
    )
    if missing:
        notes += " Unavailable or unresolved fields: " + ", ".join(missing) + "."

    return {
        "meta": {
            "mode": "REVIEWED",
            "generated_at": now.isoformat(),
            "forecast_window": "72 hours",
            "forecast_valid_through": timeline[-1]["interval_end"] if timeline else None,
            "planning_valid_through": daily[-1]["window_end"] if daily else None,
            "confidence": f"Automated pilot snapshot — {completeness}",
            "notes": notes,
        },
        "severe": severe,
        "winter": winter,
        "sources": sources,
        "timeline": timeline,
        "daily": daily,
        "preliminary_outlook": make_preliminary_outlook(now, severe, sources, daily),
    }


def parser() -> argparse.ArgumentParser:
    result = argparse.ArgumentParser(description=__doc__)
    result.add_argument(
        "--output",
        type=Path,
        default=Path("current/operational-readiness-hub.json"),
    )
    result.add_argument(
        "--now",
        help="Optional ISO-8601 time for deterministic validation.",
    )
    return result


def main(argv: list[str] | None = None) -> int:
    args = parser().parse_args(argv)
    now = _parse_time(args.now) if args.now else None
    snapshot = build_snapshot(Path("."), now=now)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(
        json.dumps(snapshot, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    print(
        json.dumps(
            {
                "output": str(args.output),
                "generated_at": snapshot["meta"]["generated_at"],
                "mode": snapshot["meta"]["mode"],
                "confidence": snapshot["meta"]["confidence"],
                "severe": snapshot["severe"],
                "winter": snapshot["winter"],
            },
            indent=2,
            sort_keys=True,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

"""Offline failure injection. Never contacts a weather service or live repository."""
import contextlib
import datetime as dt
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from urllib.error import HTTPError

from burke_hrrr import hub_refresh as worker, readiness_hub as hub
from tests import test_readiness_hub as fixtures


class RefreshTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.path = self.root / worker.OUTPUT
        self.path.parent.mkdir()
        self.previous = b'{"meta":{"generated_at":"2026-12-01T15:00:00Z"}}'
        self.path.write_bytes(self.previous)
        self.now = dt.datetime(2026, 12, 19, 17, 17, tzinfo=hub.EASTERN)
        base = self.now.replace(minute=0)
        nws = fixtures.ReadinessHubTests()._dst_outlook_fixture(base)
        nws.update(qpf_24_in=0.3, wind_gust_mph=20, min_temp_f=22, snowfall_in=0,
                   ice_accretion_in=0, source_update_time=base)
        self.weather = self.enterContext(patch.object(hub, "fetch_nws_weather", return_value=nws))
        self.alert = self.enterContext(patch.object(hub, "fetch_nws_alert", return_value={
            "event": "None", "source_time": None, "notes": "Fixture"}))
        self.waits = []
        self.summary = self.root / "summary.md"
        self.enterContext(patch.dict(os.environ, {"GITHUB_STEP_SUMMARY": str(self.summary)}))
        self.logs = self.enterContext(contextlib.redirect_stdout(io.StringIO()))

    def run_worker(self):
        return worker.refresh(self.root, lambda: self.now, self.waits.append)

    def test_transient_recovery_does_not_repeat_alert_lookup(self):
        self.weather.side_effect = [TimeoutError(), HTTPError("private", 503, "", {}, None),
                                    self.weather.return_value]
        result = self.run_worker()
        self.assertEqual(self.waits, [30, 60])
        self.assertEqual(self.alert.call_count, 1)
        self.assertEqual(json.loads(self.path.read_text()), result)
        self.assertIn("attempt 3/3", self.summary.read_text())
        self.assertNotIn("private", self.logs.getvalue())

    def test_failed_forecast_retains_last_publication(self):
        self.weather.side_effect = TimeoutError("sensitive input")
        with self.assertRaisesRegex(worker.Rejected, "3 attempt"):
            self.run_worker()
        self.assertEqual(self.waits, [30, 60])
        self.assertEqual(self.weather.call_count, 3)
        self.assertEqual(self.path.read_bytes(), self.previous)
        self.assertNotIn("sensitive", self.summary.read_text())

    def test_http_403_stops_without_retry(self):
        self.weather.side_effect = HTTPError("private", 403, "", {}, None)
        with self.assertRaisesRegex(worker.Rejected, "HTTP 403"):
            self.run_worker()
        self.assertFalse(self.waits)
        self.assertEqual(self.path.read_bytes(), self.previous)

    def test_rate_limit_and_server_deadline(self):
        self.weather.side_effect = [HTTPError("", 429, "", {"Retry-After": "80"}, None),
                                    HTTPError("", 429, "", {"Retry-After": "600"}, None)]
        with self.assertRaises(worker.Rejected):
            self.run_worker()
        self.assertEqual(self.waits, [80])

    def test_bad_grid_does_not_become_zero(self):
        self.weather.return_value["ice_accretion_in"] = None
        with self.assertRaisesRegex(worker.Rejected, "ice_accretion_in"):
            self.run_worker()
        self.assertEqual(self.path.read_bytes(), self.previous)

    def test_unsupported_programming_error_is_not_retried(self):
        self.weather.side_effect = TypeError()
        with self.assertRaises(worker.Rejected):
            self.run_worker()
        self.assertEqual(self.waits, [])

    def test_alert_only_outage_is_unknown(self):
        self.alert.side_effect = TimeoutError("sensitive input")
        data = self.run_worker()
        self.assertEqual(self.waits, [30, 60])
        self.assertEqual(self.weather.call_count, 1)
        self.assertNotIn("nws_alert", data["severe"])
        self.assertEqual(data["sources"]["nws_alerts"]["status"], "Unavailable")
        self.assertIn("Degraded", data["meta"]["confidence"])
        self.assertNotIn("sensitive", self.path.read_text())

    def test_point_alert_never_asserts_service_area(self):
        self.alert.return_value = {"event": "Tornado Watch", "display": "Official watch",
                                   "expires": self.now + dt.timedelta(hours=2),
                                   "source_time": self.now, "notes": "point only"}
        data = self.run_worker()["severe"]
        self.assertEqual(data["nws_alert_type"], "Tornado Watch")
        self.assertNotIn("nws_alert_geographically_applicable", data)
        self.assertIn("nws_alert_valid_until", data)
        self.alert.return_value.update(event="Flood Warning", display="Text mentions Tornado Watch")
        other = self.run_worker()["severe"]
        self.assertEqual(other["nws_alert"], "Flood Warning")
        self.assertNotIn("nws_alert_type", other)

    def test_short_timeline_and_bad_mode_block_replace(self):
        real = hub.build_snapshot
        for key in ("timeline", "daily", "mode", "gap", "soil", "nan", "stale", "length"):
            def invalid(*args, **kwargs):
                data = real(*args, **kwargs)
                if key in ("timeline", "daily"):
                    data[key].pop()
                elif key == "mode":
                    data["meta"]["mode"] = "OPERATIONAL"
                elif key == "gap":
                    data["timeline"][2]["valid_time"] = data["timeline"][1]["valid_time"]
                elif key == "soil":
                    data["sources"]["current_value_m3m3"] = 1
                elif key == "stale":
                    data["severe"]["rainfall_72_in"] = 0.0
                elif key == "length":
                    data["daily"][3]["window_end"] = data["daily"][4]["window_end"]
                else:
                    data["timeline"][1]["min_temp_f"] = float("nan")
                return data
            with self.subTest(key=key), patch.object(hub, "build_snapshot", invalid):
                with self.assertRaises((worker.Rejected, ValueError)):
                    self.run_worker()
                self.assertEqual(self.path.read_bytes(), self.previous)

    def test_failed_atomic_replace_cleans_up(self):
        with patch.object(Path, "replace", side_effect=OSError()):
            with self.assertRaises(OSError):
                self.run_worker()
        self.assertEqual(list(self.path.parent.iterdir()), [self.path])
        self.assertEqual(self.path.read_bytes(), self.previous)

    def test_older_refresh_cannot_roll_back(self):
        newer = b'{"meta":{"generated_at":"2026-12-20T16:30:00Z"}}'
        self.path.write_bytes(newer)
        with self.assertRaisesRegex(worker.Rejected, "newer"):
            self.run_worker()
        self.assertEqual(self.path.read_bytes(), newer)


class FeedTests(unittest.TestCase):
    def test_empty_vs_malformed_alerts(self):
        now = dt.datetime.now(dt.UTC)
        with patch.object(hub, "_fetch_json") as fetch:
            for body in ({}, {"features": None}, {"features": [{}]}):
                fetch.return_value = body
                with self.assertRaises(ValueError):
                    hub.fetch_nws_alert(now)
            fetch.return_value = {"features": []}
            self.assertEqual(hub.fetch_nws_alert(now)["event"], "None")

    def test_ignore_expired_cancelled_and_test_alerts(self):
        now = dt.datetime.now(dt.UTC)
        future = (now + dt.timedelta(hours=1)).isoformat()
        past = (now - dt.timedelta(hours=1)).isoformat()
        features = [{"properties": dict({"event": "Tornado Warning"}, **extra)}
                    for extra in ({"expires": past, "ends": future}, {"status": "Test"},
                                  {"messageType": "Cancel"}, {"event": "Wind Advisory", "expires": future})]
        with patch.object(hub, "_fetch_json", return_value={"features": features}):
            alert = hub.fetch_nws_alert(now)
            self.assertEqual(alert["event"], "Wind Advisory")
            self.assertEqual(alert["expires"].isoformat(), future)

    def test_grid_error_identifies_stage_without_url(self):
        with patch.object(hub, "_fetch_json", side_effect=[
                {"properties": {"forecastGridData": "private"}}, TimeoutError("private")]):
            with self.assertRaises(TimeoutError) as error:
                hub.fetch_nws_weather(dt.datetime.now(dt.UTC))
        self.assertEqual(error.exception.hub_stage, "NWS grid")

"""SYNTHETIC UNIT TEST ONLY. Проверка М01* без доступа к ERA5 и каталогу."""
import json
from pathlib import Path
import tempfile
import unittest

import numpy as np

from arktika import pmc_blind as blind
from scripts import diagnose_pmc_radius as diag
from scripts import verify_pmc_blind as verify


class RadiusTest(unittest.TestCase):
    def setUp(self):
        # Плоские концентрические полосы шириной 1 км.
        self.r = np.arange(.5, 363.)
        self.area = 2 * np.pi * self.r * 1e6
        self.constant = np.full_like(self.r, 1e-4)

    def replay(self, q):
        args = (self.r, q, self.area)
        out = {}
        radius, reason = blind._radius(*args, .35, out)
        rows = diag.profile(*args)
        summary = diag.scan(rows)
        diag.check_replay(args, summary, None)
        return radius, reason, out, rows

    def test_uniform_and_zero_are_different_decisions(self):
        radius, reason, out, rows = self.replay(self.constant)
        self.assertIsNone(radius)
        self.assertEqual(reason, "no_crossing")
        np.testing.assert_allclose([row["alpha"] for row in rows], 2.)
        self.assertAlmostEqual(out["ring_mean_at_alpha_min_s1"], 1e-4)
        self.assertAlmostEqual(out["gamma_at_alpha_min_m2_s"],
                               np.pi * (out["alpha_min_radius_km"] * 1000)**2 * 1e-4)
        radius, reason, out, rows = self.replay(0 * self.constant)
        self.assertIsNone(radius)
        self.assertEqual(reason, "no_positive_circulation")
        self.assertFalse(out)
        self.assertTrue(all(row["scan_state"] == "skip_gamma" for row in rows))

    def test_linear_crossing_stops_before_lower_minimum(self):
        q = np.exp(-.5 * (self.r / 50)**2) * self.constant
        radius, reason, out, rows = self.replay(q)
        self.assertIsNone(reason)
        i = next(i for i, row in enumerate(rows) if row["scan_state"] == "stop_crossing")
        left, right = rows[i-1:i+1]
        self.assertGreater(left["alpha"], .35)
        self.assertLess(right["alpha"], .35)
        self.assertAlmostEqual(np.interp(.35, [right["alpha"], left["alpha"]],
                                         [right["radius_km"], left["radius_km"]]), radius)
        self.assertEqual(out["alpha_min_radius_km"], right["radius_km"])
        self.assertEqual(rows[i+1]["scan_state"], "after_stop")
        self.assertLess(rows[i+1]["alpha"], out["alpha_min"])
        self.assertAlmostEqual(radius, self.replay(q * 7)[0])

    def test_missing_data_and_gap(self):
        self.constant[0] = np.nan
        radius, reason, out, rows = self.replay(self.constant)
        self.assertEqual((radius, reason, out), (None, "insufficient_coverage", {}))
        self.assertEqual(rows[3]["scan_state"], "stop_coverage")
        self.assertTrue(np.isnan(rows[3]["gamma_m2_s"]))
        rows = [dict(radius_km=r, status=status, alpha=a) for r, status, a in
                [(20, "ok", .5), (35, "coverage", np.nan), (50, "ok", .1)]]
        self.assertIsNone(diag.scan(rows)["crossing_km"])

    def test_sector_integrals_keep_sign_and_empty_cells(self):
        r, az, area, signed, lsm = map(np.array, ([140, 140], [0, 45], [2., 3.], [4., -1.], [0., 1.]))
        sectors = [row for row in diag.ring_sectors("test", r, az, area, signed, lsm)
                   if row["radius_km"] == 140 and row["surface"] == "all"]
        self.assertEqual(sectors[0]["q_integral_m2_s"], 8.)
        self.assertEqual(sectors[1]["negative_integral_m2_s"], -3.)
        self.assertIsNone(sectors[2]["q_integral_m2_s"])


class VerificationTest(unittest.TestCase):
    def test_nearest_includes_undefined_alpha_but_excludes_early_rejections(self):
        ref = (74., 22.)
        selected = dict(lat_deg=74., lon_deg=24., radius_status="crossing", r_gamma_km=92.)
        failed = dict(lat_deg=74., lon_deg=22.1, radius_status="insufficient_coverage",
                      reason="insufficient_coverage")
        frame = dict(candidates=[selected], rejected=[
            dict(lat_deg=74., lon_deg=22., reason="open_core"), failed])
        self.assertEqual(verify.nearest_center(frame, ref)[0], failed)
        self.assertIsNone(verify.radius_report(frame, ref)["alpha_min"])
        self.assertEqual(verify.radius_report(frame, ref, selected_only=True)["r_gamma_km"], 92.)
        failed.pop("radius_status")
        failed["center_sea"] = None
        self.assertIs(verify.nearest_center(frame, ref)[0], failed)
        self.assertIsNone(verify.radius_report(dict(candidates=[], rejected=[]), ref))

    def test_unknown_time_rejected_before_io(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaisesRegex(ValueError, "Срок отсутствует"):
                list(verify.make_inputs(Path(tmp), True, only_stamp="2023-03-08T12:30:00Z"))
            self.assertFalse(list(Path(tmp).iterdir()))

    def test_diagnostics_do_not_control_search(self):
        lat, lon = np.arange(69, 79.01, .25), np.arange(2, 42.01, .25)
        x, y = np.meshgrid((lon-22) * 111.2 * np.cos(np.radians(74)), (lat-74) * 111.2)
        w = .2 * np.exp(-(x*x + y*y) / (2 * 80**2))
        args = (-y*w, x*w, lat, lon)
        kw = dict(lsm=np.zeros_like(w), msl_hpa=1000-20*w)
        fields = {}
        frame = blind.detect_blind(*args, **kw, diagnostics=fields)
        self.assertEqual(frame, blind.detect_blind(*args, **kw))
        json.dumps(frame, allow_nan=False)
        nearest, _ = verify.nearest_center(frame, diag.REF)
        self.assertEqual(nearest["radius_status"], "crossing")
        arrays, rows, probes, summaries, _, _, _ = diag.build(frame, fields, nearest, False)
        np.testing.assert_array_equal(arrays["q_baseline"], np.maximum(arrays["q_signed"], 0))
        official, = [s for s in summaries if s["production"]]
        self.assertAlmostEqual(official["crossing_km"], nearest["r_gamma_km"])
        self.assertFalse(any(r["radius_km"] == 141.3 for r in rows))
        self.assertTrue(all(r["scan_state"] == "probe_not_used" for r in probes))
        self.assertEqual(blind.BlindDetectorConfig().alpha_crit, .35)

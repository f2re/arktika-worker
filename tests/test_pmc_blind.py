"""Analytic and deliberately adverse fields. No satellite or ERA5 data are fabricated here."""
import json
import unittest

import numpy as np

from arktika.pmc_blind import (
    BlindDetectorConfig, EARTH_RADIUS_M, _budget, _phase, _pressure,
    build_soft_coastal_orographic_mask, detect_blind, spherical_kinematics_850,
)


class TestBlindKinematics(unittest.TestCase):
    def test_solid_body_on_sphere(self):
        lat, lon = np.linspace(64, 80, 65), np.linspace(0, 60, 241)
        phi = np.radians(lat[:, None])
        u = 15 * np.cos(phi) * np.ones((len(lat), len(lon)))
        zeta, delta, d, area = spherical_kinematics_850(u, u * 0, lat, lon)
        np.testing.assert_allclose(zeta, 30 * np.sin(phi) * np.ones_like(u) / EARTH_RADIUS_M, atol=1e-10)
        self.assertLess(np.abs(delta).max(), 1e-12)
        self.assertLess(d.max(), 1e-10)
        self.assertAlmostEqual(area[0, 0] / area[-1, 0], np.cos(phi[0, 0]) / np.cos(phi[-1, 0]))

    def test_masked_stencil_is_not_zero(self):
        a = np.ma.array(np.ones((7, 7)), mask=False)
        a[3, 3] = np.ma.masked
        zeta, delta, d, _ = spherical_kinematics_850(a, np.zeros((7, 7)), np.arange(60, 67), np.arange(7))
        for values in (zeta, delta, d):
            self.assertTrue(np.isnan(values[3, 2:5]).all())
            self.assertTrue(np.isnan(values[2:5, 3]).all())
            self.assertTrue(np.isfinite(values[1, 1]))

    def test_lsm_and_terrain(self):
        weight = build_soft_coastal_orographic_mask(
            [1, 0, 0, np.nan], [np.nan, -100, 600, 0], BlindDetectorConfig())
        np.testing.assert_allclose(weight, [1, .25, .25 * np.exp(-4), np.nan], equal_nan=True)

    def test_budget_scaling_and_sign(self):
        q = np.array([0, 1, 2, 4], dtype=float)
        area = np.array([4, 1, 1, 1], dtype=float)
        k, rate = _budget(q, area, 3 * q)
        self.assertAlmostEqual(k, 3)
        self.assertAlmostEqual(rate, 0)
        self.assertGreater(_budget(q, area, q ** 2)[1], 0)
        self.assertLess(_budget(q, area, -q ** 2)[1], 0)
        self.assertIsNone(_budget(q, area, q * np.nan)[1])
        self.assertEqual(_phase(-.025, .8, 0, "sea"), _phase(.025, .8, None, "sea"))

    def test_pressure_overlap_is_area_weighted(self):
        r = np.arange(0, 181, 10)
        area = np.full(r.shape, 7e9)
        a = (r < 40).astype(float)
        result = _pressure(r, a * 4e-5, 3 * a, area, 100)
        self.assertAlmostEqual(result["iou_mean"], 1)
        self.assertAlmostEqual(result["s_top"], 2)
        self.assertEqual(_pressure(r, a, np.roll(a, 5), area, 100)["iou_mean"], 0)
        self.assertIsNone(_pressure(r, a, None, area, 100)["s_top"])


class TestBlindSearch(unittest.TestCase):
    def setUp(self):
        self.lat = np.arange(65, 75.01, .25)
        self.lon = np.arange(-20, 20.01, .25)
        self.x, self.y = np.meshgrid(
            self.lon * 111.2 * np.cos(np.radians(70)), (self.lat - 70) * 111.2)
        self.zero = np.zeros_like(self.x)

    def vortex(self, scale=80, offset=0):
        x = self.x - offset
        w = .2 * np.exp(-(x ** 2 + self.y ** 2) / (2 * scale ** 2))
        return -self.y * w, x * w, 1000 - 20 * w

    def search(self, scale=80, **kw):
        u, v, _ = self.vortex(scale)
        return detect_blind(u, v, self.lat, self.lon, **kw)

    def test_marine_candidate_and_diagnostics(self):
        result = self.search(lsm=self.zero, msl_hpa=self.vortex()[2])
        json.dumps(result, allow_nan=False)
        self.assertEqual(result["candidate_count"], 1)
        c = result["candidates"][0]
        self.assertEqual(c["confirmation_status"], "not_confirmed")
        self.assertEqual(c["marine_status"], "sea")
        self.assertAlmostEqual(c["lat_deg"], 70, delta=.05)
        self.assertAlmostEqual(c["lon_deg"], 0, delta=.05)
        self.assertTrue(90 < c["r_gamma_km"] < 115)
        self.assertGreater(c["roundness_q"], .98)
        self.assertGreater(c["conc_k"], 1.6)
        self.assertGreater(c["s_top"], 0)
        self.assertLessEqual(c["alpha_min"], .35)
        self.assertTrue(c["cyclonic_disk_mean"])
        self.assertTrue(np.isfinite([c["sigma_ext"], c["gamma_def_norm"], c["gamma_k_norm"]]).all())

    def test_two_separate_cores(self):
        u, v, _ = self.vortex(60, -260)
        u2, v2, _ = self.vortex(60, 260)
        result = detect_blind(u + u2, v + v2, self.lat, self.lon)
        self.assertEqual(result["candidate_count"], 2)
        self.assertGreater(abs(np.diff([c["lon_deg"] for c in result["candidates"]])[0]), 10)

    def test_reversed_axes_dateline_2d_mesh(self):
        u, v, _ = self.vortex()
        lon, lat = np.meshgrid((self.lon + 360) % 360 - 180, self.lat)
        reverse = np.s_[::-1, ::-1]
        c = detect_blind(u[reverse], v[reverse], lat[reverse], lon[reverse])["candidates"][0]
        self.assertAlmostEqual(abs(c["lon_deg"]), 180, delta=.05)
        self.assertEqual(c["marine_status"], "unknown")
        self.assertIsNone(c["s_top"])
        self.assertAlmostEqual(c["r_gamma_km"], self.search()["candidates"][0]["r_gamma_km"], places=5)

    def test_no_cyclone_in_calm_or_pure_shear(self):
        for v in (self.zero, self.x * .1):
            result = detect_blind(self.zero, v, self.lat, self.lon)
            self.assertEqual(result["candidate_count"] + result["rejected_count"], 0)

    def test_rejections(self):
        for reason, kwargs in (
            ("land", dict(lsm=self.zero + 1)),
            ("radius", dict(scale=250)),
            ("no_crossing", dict(scale=400)),
            ("concentration", dict(scale=200)),
            ("shape", dict(config={"q_min_wave": 1})),
        ):
            with self.subTest(reason=reason):
                result = self.search(**kwargs)
                self.assertEqual(result["candidate_count"], 0)
                self.assertIn(reason, result["rejection_counts"])
                self.assertEqual(sum(result["rejection_counts"].values()), result["rejected_count"])

    def test_domain_and_holes(self):
        self.assertEqual(self.search(domain_mask=self.x > 300)["candidate_count"], 0)
        u, v, p = self.vortex()
        p[self.x > 50] = np.nan
        self.assertIsNone(self.search(msl_hpa=p)["candidates"][0]["s_top"])
        u[self.x > 150] = np.nan
        result = detect_blind(u, v, self.lat, self.lon)
        self.assertEqual(result["candidate_count"], 0)
        self.assertIn("insufficient_coverage", result["rejection_counts"])

    def test_bad_inputs(self):
        for kw in (dict(lsm=self.zero + 2), dict(msl_hpa=self.zero + 100000),
                   dict(config={"alpha_crit": np.nan}), dict(dem_m=self.zero),
                   dict(domain_mask=self.zero.astype(bool)), dict(lsm=self.zero[:-1]),
                   dict(lsm=self.zero + np.nan)):
            with self.assertRaises(ValueError):
                self.search(**kw)
        for lat in (-self.lat, self.lat + 20, self.lat * 0):
            with self.assertRaises(ValueError):
                detect_blind(self.zero, self.zero, lat, self.lon)

"""Each test checks a formula against an independent ground truth: a known parameter,
a closed form, or a seeded simulation."""
import math
import random
import statistics
import unittest

from cipher_swarm import quant as q


def ar1_series(b, n, seed, sd=1e-4, mean=1e-4):
    rng = random.Random(seed)
    x, out = mean, []
    for _ in range(n):
        x = mean + b * (x - mean) + rng.gauss(0, sd)
        out.append(x)
    return out


def gbm_bars(n, sigma, seed, drift=0.0, steps=60):
    """OHLC bars from a finely sampled driftless walk; open = previous close."""
    rng = random.Random(seed)
    p, bars = 100.0, [(100.0, 100.0, 100.0, 100.0)]
    s = sigma / math.sqrt(steps)
    for _ in range(n):
        o = h = l = p
        for _ in range(steps):
            p *= math.exp(rng.gauss(drift / steps, s))
            h, l = max(h, p), min(l, p)
        bars.append((o, h, l, p))
    return bars


class TestCarry(unittest.TestCase):
    def test_annualization(self):
        # 0.01% per 8h = 10.95% a year
        self.assertAlmostEqual(q.annualize_funding_pct(0.0001, 8), 10.95, places=6)
        # the same daily carry paid hourly annualizes the same
        self.assertAlmostEqual(q.annualize_funding_pct(0.0001 / 8, 1), 10.95, places=6)

    def test_breakeven(self):
        self.assertAlmostEqual(q.breakeven_periods(30, 0.0001), 30.0)
        self.assertEqual(q.breakeven_periods(30, 0.0), q.CAP)
        self.assertEqual(q.breakeven_periods(30, -0.0001), q.CAP)

    def test_amortized_cost(self):
        # 30 bps round trip held 14 days = 0.3% * 365/14
        self.assertAlmostEqual(q.amortized_cost_apr_pct(30, 14), 0.3 * 365 / 14)

    def test_half_life_recovers_known_ar1(self):
        b = 0.9
        hl = q.half_life_periods(ar1_series(b, 20000, seed=1))
        self.assertAlmostEqual(hl, -math.log(2) / math.log(b), delta=0.6)  # true = 6.58

    def test_half_life_edges(self):
        self.assertEqual(q.half_life_periods([1.0, 2.0, 3.0, 4.0, 5.0]), q.CAP)  # b = 1
        self.assertEqual(q.half_life_periods([1.0, -1.0] * 10), 0.0)  # b < 0


class TestLiquidation(unittest.TestCase):
    def test_distance(self):
        self.assertAlmostEqual(q.short_liq_distance(3, 0.005), 1 / 3 - 0.005)
        self.assertEqual(q.short_liq_distance(500, 0.005), 0.0)

    def test_touch_probability_matches_simulation(self):
        sigma, hours, dist = 0.01, 48, 0.08
        analytic = q.touch_probability(dist, sigma, hours)
        rng, hits, n, steps = random.Random(7), 0, 4000, 192
        s = sigma * math.sqrt(hours / steps)
        barrier = math.log1p(dist)
        for _ in range(n):
            x = 0.0
            for _ in range(steps):
                x += rng.gauss(0, s)
                if x >= barrier:
                    hits += 1
                    break
        mc = hits / n
        # discrete monitoring misses some touches, so MC sits slightly below the continuous answer
        self.assertLess(mc, analytic + 0.02)
        self.assertGreater(mc, analytic - 0.06)

    def test_touch_probability_monotone_and_bounded(self):
        p = [q.touch_probability(0.1, 0.01, h) for h in (1, 24, 168, 720)]
        self.assertEqual(p, sorted(p))
        self.assertLessEqual(p[-1], 1.0)
        self.assertEqual(q.touch_probability(0.0, 0.01, 24), 1.0)
        self.assertEqual(q.touch_probability(0.1, 0.0, 24), 0.0)


class TestVolatility(unittest.TestCase):
    def test_yang_zhang_recovers_sigma(self):
        sigma = 0.01
        yz = math.sqrt(q.yang_zhang_var(gbm_bars(1500, sigma, seed=3, steps=1000)))
        self.assertAlmostEqual(yz, sigma, delta=0.0006)

    def test_yang_zhang_exact_small_case_with_gaps(self):
        """Pins the formula on bars whose opens gap away from the previous close."""
        bars = [(100, 101, 99, 100), (101, 103, 100, 102), (101, 102, 98, 99),
                (100, 104, 99, 103), (102, 103, 100, 101), (103, 106, 102, 105)]
        o = [math.log(bars[i][0] / bars[i - 1][3]) for i in range(1, 6)]
        c = [math.log(bars[i][3] / bars[i][0]) for i in range(1, 6)]
        rs = []
        for i in range(1, 6):
            O, H, L, C = bars[i]
            rs.append(math.log(H / C) * math.log(H / O) + math.log(L / C) * math.log(L / O))
        n = 5
        k = 0.34 / (1.34 + (n + 1) / (n - 1))
        want = statistics.variance(o) + k * statistics.variance(c) + (1 - k) * sum(rs) / n
        self.assertAlmostEqual(q.yang_zhang_var(bars), want, places=12)

    def test_yang_zhang_coarse_high_low_biases_low(self):
        """Documented limitation: range estimators read low when highs/lows are coarsely sampled."""
        coarse = math.sqrt(q.yang_zhang_var(gbm_bars(800, 0.01, seed=3, steps=60)))
        fine = math.sqrt(q.yang_zhang_var(gbm_bars(800, 0.01, seed=3, steps=1000)))
        self.assertLess(coarse, fine)

    def test_yang_zhang_is_more_precise_than_close_to_close(self):
        sigma, errs_yz, errs_cc = 0.01, [], []
        for seed in range(30):
            bars = gbm_bars(100, sigma, seed=100 + seed)
            errs_yz.append(math.sqrt(q.yang_zhang_var(bars)) - sigma)
            errs_cc.append(statistics.stdev(q.log_returns([b[3] for b in bars])) - sigma)
        self.assertLess(statistics.pstdev(errs_yz), statistics.pstdev(errs_cc))

    def test_garch_recovers_parameters(self):
        rng, a, b, var = random.Random(11), 0.10, 0.85, 1e-4
        omega, h, r = var * (1 - a - b), var, []
        for _ in range(6000):
            x = rng.gauss(0, math.sqrt(h))
            r.append(x)
            h = omega + a * x * x + b * h
        fit = q.garch11_fit(r)
        self.assertAlmostEqual(fit["alpha"], a, delta=0.04)
        self.assertAlmostEqual(fit["beta"], b, delta=0.05)

    def test_garch_horizon_converges_to_unconditional(self):
        fit = {"alpha": 0.1, "beta": 0.8, "uncond_var": 1e-4, "next_var": 4e-4}
        self.assertAlmostEqual(q.garch_horizon_var(fit, 1), 4e-4)
        self.assertAlmostEqual(q.garch_horizon_var(fit, 2000) / 2000, 1e-4, delta=2e-6)

    def test_ols_exact(self):
        X = [[1.0, i, i * i] for i in range(10)]
        y = [2 + 3 * i - 0.5 * i * i for i in range(10)]
        for got, want in zip(q.ols(X, y), [2, 3, -0.5]):
            self.assertAlmostEqual(got, want, places=8)

    def test_har_tracks_a_volatility_regime_shift(self):
        rng = random.Random(5)
        r = [rng.gauss(0, 0.005) for _ in range(1000)] + [rng.gauss(0, 0.02) for _ in range(200)]
        f_hi = q.har_forecast_var(r)
        f_lo = q.har_forecast_var(r[:1000])
        self.assertGreater(f_hi, 4 * f_lo)
        self.assertAlmostEqual(math.sqrt(f_lo / 24), 0.005, delta=0.002)


class TestRegime(unittest.TestCase):
    def test_random_walk_vr_near_one(self):
        rng = random.Random(9)
        vr, z = q.variance_ratio([rng.gauss(0, 1) for _ in range(4000)], 24)
        self.assertAlmostEqual(vr, 1.0, delta=0.15)
        self.assertLess(abs(z), 2.5)

    def test_trending_vs_mean_reverting(self):
        def ar_returns(phi, seed):
            rng, x, out = random.Random(seed), 0.0, []
            for _ in range(4000):
                x = phi * x + rng.gauss(0, 1)
                out.append(x)
            return out
        vr_up, z_up = q.variance_ratio(ar_returns(0.3, 1), 24)
        vr_dn, z_dn = q.variance_ratio(ar_returns(-0.3, 2), 24)
        self.assertGreater(vr_up, 1.5)
        self.assertGreater(z_up, 2)
        self.assertLess(vr_dn, 0.7)
        self.assertLess(z_dn, -2)

    def test_hurst_orders_persistence(self):
        def ar(phi, seed):
            rng, x, out = random.Random(seed), 0.0, []
            for _ in range(4096):
                x = phi * x + rng.gauss(0, 1)
                out.append(x)
            return out
        h_rw, h_up, h_dn = q.hurst_rs(ar(0, 1)), q.hurst_rs(ar(0.4, 1)), q.hurst_rs(ar(-0.4, 1))
        self.assertLess(h_dn, h_rw)
        self.assertLess(h_rw, h_up)
        self.assertAlmostEqual(h_rw, 0.55, delta=0.1)  # R/S is biased up in small samples


class TestAuditFixes(unittest.TestCase):
    def test_robust_variance_ratio_holds_size_under_volatility_clustering(self):
        """GARCH returns have no autocorrelation, so a 5% test should reject about 5% of the time.
        The homoskedastic z over-rejects; the robust z* stays near nominal."""
        rng = random.Random(42)
        rej_h = rej_r = 0
        n = 150
        for _ in range(n):
            a, b, var = 0.15, 0.82, 1e-4
            omega, h, r = var * (1 - a - b), var, []
            for _ in range(720):
                x = rng.gauss(0, math.sqrt(h))
                r.append(x)
                h = omega + a * x * x + b * h
            _, zh = q.variance_ratio(r, 24, robust=False)
            _, zr = q.variance_ratio(r, 24, robust=True)
            rej_h += abs(zh) > 1.96
            rej_r += abs(zr) > 1.96
        self.assertGreater(rej_h, rej_r)
        self.assertLess(rej_r / n, 0.10)

    def test_robust_z_matches_homoskedastic_on_iid_data(self):
        rng = random.Random(3)
        r = [rng.gauss(0, 1) for _ in range(5000)]
        _, zh = q.variance_ratio(r, 24, robust=False)
        _, zr = q.variance_ratio(r, 24, robust=True)
        self.assertAlmostEqual(zh, zr, delta=0.25)

    def test_t3_cdf(self):
        self.assertAlmostEqual(q.t3_cdf(0), 0.5)
        self.assertAlmostEqual(q.t3_cdf(1.5) + q.t3_cdf(-1.5), 1.0)
        # numerical integral of the t3 density
        pdf = lambda t: 6 * math.sqrt(3) / (math.pi * (3 + t * t) ** 2)
        x, steps = 2.0, 20000
        integ = sum(pdf(-60 + (i + 0.5) * (x + 60) / steps) for i in range(steps)) * (x + 60) / steps
        self.assertAlmostEqual(q.t3_cdf(x), integ, places=3)

    def test_fat_tailed_touch_is_more_pessimistic_in_the_tail(self):
        for d in (0.2, 0.33, 0.5):
            self.assertGreater(q.touch_probability_fat(d, 0.006, 168), q.touch_probability(d, 0.006, 168))

    def test_liq_label_uses_the_worse_of_normal_and_fat(self):
        from cipher_swarm.rules import label_liq
        # moderate z: normal is higher; far tail: fat is higher. Either way the label follows the max.
        self.assertEqual(label_liq({"touch_prob_168h": 0.2, "touch_prob_168h_fat": 0.001}), "unsafe")
        self.assertEqual(label_liq({"touch_prob_168h": 0.0, "touch_prob_168h_fat": 0.03}), "caution")
        z_mid = 1.5
        self.assertGreater(2 * (1 - q.norm_cdf(z_mid)), 2 * (1 - q.t3_cdf(z_mid * math.sqrt(3))))

    def test_infer_interval(self):
        self.assertEqual(q.infer_interval_h([0, 28800, 57600, 86400]), 8.0)
        self.assertEqual(q.infer_interval_h([0, 3600, 7200, 10800, 14400]), 1.0)
        self.assertEqual(q.infer_interval_h([0, 14400, 28800, 30000, 43200]), 4.0)  # one odd gap ignored


class TestIntegrity(unittest.TestCase):
    def test_clean_series_passes(self):
        oi, vol = [100, 105, 103, 110], [0, 6, 2, 7]
        self.assertEqual(q.oi_volume_violations(oi, vol)["violation_frac"], 0.0)

    def test_excess_change_flagged(self):
        oi, vol = [100, 105, 150, 140], [0, 6, 10, 20]
        out = q.oi_volume_violations(oi, vol)
        self.assertAlmostEqual(out["violation_frac"], 1 / 3)
        self.assertAlmostEqual(out["max_excess_ratio"], 4.5)

    def test_misaligned_rejected(self):
        with self.assertRaises(ValueError):
            q.oi_volume_violations([1, 2], [1])


if __name__ == "__main__":
    unittest.main()

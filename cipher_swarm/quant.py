"""Pure-maths building blocks for the research tools. Stdlib only, deterministic.

Every function here is a plain function of its inputs, so the verifier can
recompute any agent claim exactly. Conventions:
  * returns are natural-log returns,
  * "per period" means one funding period of the given venue,
  * annualized volatility uses 8760 hours per year,
  * values that would be infinite are capped at CAP so they survive JSON.
"""
from __future__ import annotations

import math
import statistics
from typing import Optional, Sequence

CAP = 9999.0
HOURS_PER_YEAR = 24 * 365


def log_returns(closes: Sequence[float]) -> list[float]:
    return [math.log(b / a) for a, b in zip(closes, closes[1:])]


def norm_cdf(x: float) -> float:
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


# ---------------------------------------------------------------- carry
def infer_interval_h(timestamps_s) -> float:
    """Funding interval from the data itself (median gap). Binance sets it per symbol (8h, 4h, 1h)."""
    ts = sorted(timestamps_s)
    if len(ts) < 3:
        raise ValueError("need at least 3 funding timestamps")
    gaps = sorted(b - a for a, b in zip(ts, ts[1:]))
    return round(gaps[len(gaps) // 2] / 3600.0, 3)


def annualize_funding_pct(mean_rate_per_period: float, interval_h: float) -> float:
    """Mean funding per period -> simple annualized percent."""
    return mean_rate_per_period * (HOURS_PER_YEAR / interval_h) * 100.0


def amortized_cost_apr_pct(round_trip_bps: float, hold_days: float) -> float:
    """A one-off round-trip cost spread over the holding period, as an annual percent."""
    return (round_trip_bps / 1e4) * (365.0 / hold_days) * 100.0


def breakeven_periods(round_trip_bps: float, mean_rate_per_period: float) -> float:
    """Funding periods needed to pay back the round-trip cost. CAP if funding is not positive."""
    if mean_rate_per_period <= 0:
        return CAP
    return min(CAP, (round_trip_bps / 1e4) / mean_rate_per_period)


def ar1_coef(xs: Sequence[float]) -> float:
    """OLS slope b in x_t = a + b*x_{t-1} + e."""
    x0, x1 = xs[:-1], xs[1:]
    m0, m1 = statistics.fmean(x0), statistics.fmean(x1)
    var = sum((a - m0) ** 2 for a in x0)
    if var == 0:
        return 0.0
    return sum((a - m0) * (b - m1) for a, b in zip(x0, x1)) / var


def half_life_periods(xs: Sequence[float]) -> float:
    """Mean-reversion half-life from the AR(1) slope: -ln2 / ln b.
    b <= 0 -> 0 (reverts within a period); b >= 1 -> CAP (no reversion)."""
    b = ar1_coef(xs)
    if b <= 0:
        return 0.0
    if b >= 1:
        return CAP
    return min(CAP, -math.log(2) / math.log(b))


# ---------------------------------------------------------------- liquidation risk
def short_liq_distance(leverage: float, maint_margin: float) -> float:
    """Approximate fractional price rise that liquidates an isolated short at this leverage."""
    return max(0.0, 1.0 / leverage - maint_margin)


def touch_probability(distance: float, sigma_per_hour: float, hours: float) -> float:
    """P(price touches S*(1+distance) within `hours`), driftless log-Brownian motion,
    reflection principle: 2 * (1 - Phi(ln(1+d) / (sigma * sqrt(T))))."""
    if distance <= 0:
        return 1.0
    if sigma_per_hour <= 0 or hours <= 0:
        return 0.0
    z = math.log1p(distance) / (sigma_per_hour * math.sqrt(hours))
    return min(1.0, 2.0 * (1.0 - norm_cdf(z)))


def t3_cdf(x: float) -> float:
    """CDF of Student's t with 3 degrees of freedom (closed form)."""
    u = x / math.sqrt(3.0)
    return 0.5 + (math.atan(u) + u / (1 + u * u)) / math.pi


def touch_probability_fat(distance: float, sigma_per_hour: float, hours: float) -> float:
    """Heavy-tailed variant: the horizon move is Student-t(3) scaled to the same variance.
    Crypto tail indices are roughly 1.5-3, so the normal version understates tail risk.
    A conservative heuristic (reflection applied to the t endpoint), not an exact first-passage law."""
    if distance <= 0:
        return 1.0
    if sigma_per_hour <= 0 or hours <= 0:
        return 0.0
    z = math.log1p(distance) / (sigma_per_hour * math.sqrt(hours))
    return min(1.0, 2.0 * (1.0 - t3_cdf(z * math.sqrt(3.0))))


# ---------------------------------------------------------------- volatility
def yang_zhang_var(bars: Sequence[tuple]) -> float:
    """Yang-Zhang per-bar variance from (open, high, low, close) bars, drift-independent.
    The first bar only supplies the previous close.
    Caveat: if highs/lows are sampled coarsely (not from ticks) the range term reads low;
    in simulation, 60 samples per bar under-estimate sigma by about 10%."""
    if len(bars) < 3:
        raise ValueError("need at least 3 bars")
    o_ret, c_ret, rs = [], [], []
    for (_, _, _, pc), (o, h, l, c) in zip(bars, bars[1:]):
        o_ret.append(math.log(o / pc))
        c_ret.append(math.log(c / o))
        u, d, cc = math.log(h / o), math.log(l / o), math.log(c / o)
        rs.append(u * (u - cc) + d * (d - cc))
    n = len(o_ret)
    k = 0.34 / (1.34 + (n + 1) / (n - 1))
    return statistics.variance(o_ret) + k * statistics.variance(c_ret) + (1 - k) * statistics.fmean(rs)


def annualized_vol_pct(var_per_hour: float) -> float:
    return math.sqrt(max(0.0, var_per_hour) * HOURS_PER_YEAR) * 100.0


def _garch_nll(r: Sequence[float], alpha: float, beta: float, var: float) -> float:
    omega = var * (1 - alpha - beta)
    h, nll = var, 0.0
    for x in r:
        nll += math.log(h) + x * x / h
        h = omega + alpha * x * x + beta * h
    return nll


def garch11_fit(r: Sequence[float]) -> dict:
    """GARCH(1,1) with variance targeting, fitted by deterministic grid search + one refinement.
    Returns alpha, beta, omega, the unconditional variance and the next-step variance."""
    mu = statistics.fmean(r)
    e = [x - mu for x in r]
    var = statistics.fmean([x * x for x in e])
    if var <= 0:
        raise ValueError("zero variance")
    best = (float("inf"), 0.05, 0.90)
    for a in [0.02 * i for i in range(1, 16)]:
        for b in [0.60 + 0.02 * j for j in range(20)]:
            if a + b < 0.999:
                v = _garch_nll(e, a, b, var)
                if v < best[0]:
                    best = (v, a, b)
    _, a0, b0 = best
    for a in [a0 + 0.005 * i for i in range(-4, 5)]:
        for b in [b0 + 0.005 * j for j in range(-4, 5)]:
            if a > 0 and b > 0 and a + b < 0.999:
                v = _garch_nll(e, a, b, var)
                if v < best[0]:
                    best = (v, a, b)
    _, a, b = best
    omega = var * (1 - a - b)
    h = var
    for x in e:
        h = omega + a * x * x + b * h
    return {"alpha": round(a, 6), "beta": round(b, 6), "omega": omega, "uncond_var": var, "next_var": h}


def garch_horizon_var(fit: dict, steps: int) -> float:
    """Sum of k-step-ahead variance forecasts for k = 1..steps."""
    p = fit["alpha"] + fit["beta"]
    v, h1 = fit["uncond_var"], fit["next_var"]
    return sum(v + p ** (k - 1) * (h1 - v) for k in range(1, steps + 1))


def ols(X: Sequence[Sequence[float]], y: Sequence[float]) -> list[float]:
    """Least squares via normal equations and Gaussian elimination with partial pivoting."""
    k = len(X[0])
    A = [[sum(row[i] * row[j] for row in X) for j in range(k)] for i in range(k)]
    b = [sum(row[i] * t for row, t in zip(X, y)) for i in range(k)]
    for col in range(k):
        piv = max(range(col, k), key=lambda r: abs(A[r][col]))
        if abs(A[piv][col]) < 1e-18:
            raise ValueError("singular design matrix")
        A[col], A[piv] = A[piv], A[col]
        b[col], b[piv] = b[piv], b[col]
        for r in range(col + 1, k):
            f = A[r][col] / A[col][col]
            for c in range(col, k):
                A[r][c] -= f * A[col][c]
            b[r] -= f * b[col]
    beta = [0.0] * k
    for i in reversed(range(k)):
        beta[i] = (b[i] - sum(A[i][j] * beta[j] for j in range(i + 1, k))) / A[i][i]
    return beta


def har_forecast_var(r: Sequence[float], horizon: int = 24) -> float:
    """Intraday HAR on hourly returns. Target: next-`horizon`-hour realized variance.
    Regressors (all scaled to `horizon` hours): last hour, last 24h mean, last 168h mean."""
    sq = [x * x for x in r]
    n = len(sq)
    if n < 168 + horizon + 50:
        raise ValueError("not enough data for HAR")
    pre = [0.0]
    for s in sq:
        pre.append(pre[-1] + s)

    def feats(t):  # information up to and including hour t
        return [1.0, sq[t] * horizon,
                (pre[t + 1] - pre[t + 1 - 24]) / 24 * horizon,
                (pre[t + 1] - pre[t + 1 - 168]) / 168 * horizon]

    X, y = [], []
    for t in range(167, n - horizon):
        X.append(feats(t))
        y.append(pre[t + 1 + horizon] - pre[t + 1])
    beta = ols(X, y)
    f = sum(b * x for b, x in zip(beta, feats(n - 1)))
    floor = (pre[n] - pre[n - 168]) / 168 * horizon * 0.05
    return max(f, floor)  # HAR can go negative; floor at 5% of the weekly level


# ---------------------------------------------------------------- regime
def variance_ratio(r: Sequence[float], q: int, robust: bool = True) -> tuple[float, float]:
    """Lo-MacKinlay variance ratio with overlapping q-sums.
    VR > 1: positive autocorrelation (trending). VR < 1: mean reversion.
    robust=True (default) returns the heteroskedasticity-consistent z*(q). Crypto volatility clusters,
    and the homoskedastic z then rejects 'random walk' far too often."""
    T = len(r)
    if T < 4 * q:
        raise ValueError("not enough data for variance ratio")
    mu = statistics.fmean(r)
    var1 = sum((x - mu) ** 2 for x in r) / (T - 1)
    sums, s = [], sum(r[:q])
    sums.append(s)
    for i in range(q, T):
        s += r[i] - r[i - q]
        sums.append(s)
    m = q * (T - q + 1) * (1 - q / T)
    varq = sum((x - q * mu) ** 2 for x in sums) / m
    vr = varq / var1 if var1 > 0 else 1.0
    if not robust:
        return vr, (vr - 1) / math.sqrt(2 * (2 * q - 1) * (q - 1) / (3 * q * T))
    e2 = [(x - mu) ** 2 for x in r]
    s2 = sum(e2)
    theta = 0.0
    for j in range(1, q):
        delta = T * sum(e2[t] * e2[t - j] for t in range(j, T)) / (s2 * s2)
        theta += (2 * (q - j) / q) ** 2 * delta
    return vr, (math.sqrt(T) * (vr - 1) / math.sqrt(theta)) if theta > 0 else 0.0


def hurst_rs(r: Sequence[float], sizes: Sequence[int] = (8, 16, 32, 64, 128)) -> float:
    """Rescaled-range Hurst exponent: slope of log(mean R/S) on log(block size).
    About 0.5 for a random walk's increments, above 0.5 for persistence."""
    xs, ys = [], []
    for n in sizes:
        blocks = len(r) // n
        if blocks < 2:
            continue
        rs_vals = []
        for b in range(blocks):
            seg = r[b * n:(b + 1) * n]
            m = statistics.fmean(seg)
            cum, lo, hi = 0.0, 0.0, 0.0
            for x in seg:
                cum += x - m
                lo, hi = min(lo, cum), max(hi, cum)
            sd = statistics.pstdev(seg)
            if sd > 0:
                rs_vals.append((hi - lo) / sd)
        if rs_vals:
            xs.append(math.log(n))
            ys.append(math.log(statistics.fmean(rs_vals)))
    if len(xs) < 3:
        raise ValueError("not enough data for Hurst")
    mx, my = statistics.fmean(xs), statistics.fmean(ys)
    return sum((a - mx) * (b - my) for a, b in zip(xs, ys)) / sum((a - mx) ** 2 for a in xs)


# ---------------------------------------------------------------- data integrity
def oi_volume_violations(oi: Sequence[float], volume: Sequence[float]) -> dict:
    """Open interest can change by at most the volume traded in the same interval.
    oi[i] is the level at the end of interval i, volume[i] the volume traded during it.
    Returns the share of intervals that break the bound and the worst excess ratio."""
    if len(oi) != len(volume) or len(oi) < 2:
        raise ValueError("oi and volume must be aligned and have >= 2 points")
    bad, worst = 0, 0.0
    for i in range(1, len(oi)):
        d = abs(oi[i] - oi[i - 1])
        v = volume[i]
        if d > v * (1 + 1e-9):
            bad += 1
            worst = max(worst, d / v if v > 0 else CAP)
    return {"violation_frac": bad / (len(oi) - 1), "max_excess_ratio": min(CAP, worst)}


# ---------------------------------------------------------------- forecasting helpers
def ar1_fit(xs: Sequence[float]) -> tuple[float, float, float]:
    """OLS fit of x_t = a + b*x_{t-1} + e. Returns (mean level mu, b, residual sd)."""
    b = ar1_coef(xs)
    x0, x1 = xs[:-1], xs[1:]
    a = statistics.fmean(x1) - b * statistics.fmean(x0)
    res = [y - (a + b * x) for x, y in zip(x0, x1)]
    sd = statistics.pstdev(res) if len(res) > 1 else 0.0
    mu = a / (1 - b) if abs(1 - b) > 1e-9 else statistics.fmean(xs)
    return mu, b, sd


def ar1_mean_forecast(x_last: float, mu: float, b: float, sd: float, k: int) -> tuple[float, float]:
    """Mean and sd of the average of the next k values of a fitted AR(1).
    Exact for the mean; the variance sums the AR(1) moving-average weights of each shock."""
    b = max(-0.999, min(0.999, b))
    m = mu + (x_last - mu) * sum(b ** j for j in range(1, k + 1)) / k
    # avg = (1/k) sum_{j=1..k} x_{t+j}; shock e_{t+i} contributes (1/k) * sum_{j=i..k} b^(j-i)
    var = sum(((1 - b ** (k - i + 1)) / (1 - b) / k) ** 2 for i in range(1, k + 1)) * sd * sd
    return m, math.sqrt(var)


def logit(p: float) -> float:
    p = min(1 - 1e-6, max(1e-6, p))
    return math.log(p / (1 - p))


def expit(x: float) -> float:
    return 1 / (1 + math.exp(-x)) if x >= 0 else math.exp(x) / (1 + math.exp(x))


def aggregate_logodds(ps: Sequence[float], weights: Optional[Sequence[float]] = None, extremize: float = 1.0) -> float:
    """Weighted mean in log-odds, then scaled by `extremize` (>1 pushes away from 0.5; Satopaa et al.)."""
    if not ps:
        raise ValueError("no forecasts to aggregate")
    w = list(weights) if weights is not None else [1.0] * len(ps)
    tot = sum(w)
    return expit(extremize * sum(wi * logit(p) for wi, p in zip(w, ps)) / tot)


def brier(p: float, y: int) -> float:
    return (p - y) ** 2


def log_loss(p: float, y: int) -> float:
    p = min(1 - 1e-6, max(1e-6, p))
    return -math.log(p if y else 1 - p)


def conformal_quantile(scores: Sequence[float], alpha: float) -> float:
    """Split-conformal threshold: the ceil((m+1)(1-alpha))-th smallest score (inf if too few)."""
    s = sorted(scores)
    k = math.ceil((len(s) + 1) * (1 - alpha))
    return s[k - 1] if 1 <= k <= len(s) else float("inf")


# ---------------------------------------------------------------- resampling
def stationary_bootstrap(n: int, mean_block: float, rng) -> list[int]:
    """Politis-Romano stationary bootstrap: indices built from blocks of geometric length (mean
    `mean_block`) starting at random points, wrapping around. Keeps short-range dependence."""
    if n <= 0:
        return []
    p = 1.0 / max(1.0, mean_block)
    out, i = [], rng.randrange(n)
    while len(out) < n:
        out.append(i)
        i = rng.randrange(n) if rng.random() < p else (i + 1) % n
    return out


# ---------------------------------------------------------------- change points (BOCPD)
def bocpd_var(x: Sequence[float], hazard_h: float = 250.0, alpha0: float = 2.0, r_max: Optional[int] = None) -> list[float]:
    """Bayesian online change-point detection (Adams & MacKay 2007) for a change in VARIANCE of a
    zero-mean series (hourly returns). Each run segment has unknown precision with a Gamma(alpha, beta)
    prior; the predictive is Student-t with 2*alpha degrees of freedom. The series is scaled by its own
    standard deviation first, and beta0 = alpha0 - 1 so the prior variance has mean 1.
    Returns the posterior over the current run length (index r = hours since the last change)."""
    n = len(x)
    if n == 0:
        return [1.0]
    s = statistics.pstdev(x) or 1.0
    z = [v / s for v in x]
    r_max = r_max or n
    h = 1.0 / hazard_h
    beta0 = alpha0 - 1.0
    # alpha depends only on run length: alpha_r = alpha0 + r/2, so the t constants can be precomputed
    consts = []
    for r in range(r_max + 1):
        nu = 2 * alpha0 + r
        consts.append(math.lgamma((nu + 1) / 2) - math.lgamma(nu / 2) - 0.5 * math.log(nu * math.pi))
    probs, betas = [1.0], [beta0]
    for v in z:
        v2 = v * v
        grow, cp = [], 0.0
        for r, (p, b) in enumerate(zip(probs, betas)):
            a = alpha0 + r / 2
            nu = 2 * alpha0 + r
            s2 = b / a
            lp = consts[r] - 0.5 * math.log(s2) - (nu + 1) / 2 * math.log1p(v2 / (nu * s2))
            w = p * math.exp(lp)
            grow.append(w * (1 - h))
            cp += w * h
        probs = [cp] + grow
        betas = [beta0] + [b + v2 / 2 for b in betas]
        if len(probs) > r_max + 1:
            probs, betas = probs[:r_max + 1], betas[:r_max + 1]
        tot = sum(probs)
        probs = [p / tot for p in probs] if tot > 0 else [1.0] + [0.0] * (len(probs) - 1)
    return probs


def kendall_tau(xs: Sequence[float], ys: Sequence[float]) -> float:
    """Kendall's tau-a (ties count as neither concordant nor discordant)."""
    n = len(xs)
    if n < 2:
        return 0.0
    c = d = 0
    for i in range(n):
        for j in range(i + 1, n):
            s = (xs[i] - xs[j]) * (ys[i] - ys[j])
            if s > 0:
                c += 1
            elif s < 0:
                d += 1
    return (c - d) / (n * (n - 1) / 2)


def lag1_autocorr(xs: Sequence[float]) -> float:
    m = statistics.fmean(xs)
    den = sum((v - m) ** 2 for v in xs)
    if den == 0:
        return 0.0
    return sum((xs[i] - m) * (xs[i - 1] - m) for i in range(1, len(xs))) / den


# ---------------------------------------------------------------- logistic regression (meta-labeling)
def _solve(A: list[list[float]], b: list[float]) -> list[float]:
    """Gaussian elimination with partial pivoting (small dense systems)."""
    n = len(b)
    M = [row[:] + [b[i]] for i, row in enumerate(A)]
    for c in range(n):
        piv = max(range(c, n), key=lambda r: abs(M[r][c]))
        if abs(M[piv][c]) < 1e-12:
            raise ValueError("singular system")
        M[c], M[piv] = M[piv], M[c]
        for r in range(n):
            if r != c and M[r][c] != 0:
                f = M[r][c] / M[c][c]
                M[r] = [x - f * y for x, y in zip(M[r], M[c])]
    return [M[i][n] / M[i][i] for i in range(n)]


def logistic_fit(X: Sequence[Sequence[float]], y: Sequence[int], l2: float = 1.0, iters: int = 25) -> list[float]:
    """L2-regularized logistic regression by Newton-Raphson (IRLS). X rows include the intercept column;
    the intercept (column 0) is not penalized."""
    k = len(X[0])
    w = [0.0] * k
    for _ in range(iters):
        g = [l2 * w[j] if j else 0.0 for j in range(k)]
        Hm = [[(l2 if (i == j and i) else 0.0) for j in range(k)] for i in range(k)]
        for row, t in zip(X, y):
            p = expit(sum(a * b for a, b in zip(w, row)))
            e, s = p - t, max(p * (1 - p), 1e-9)
            for i in range(k):
                g[i] += e * row[i]
                ri = row[i] * s
                for j in range(i, k):
                    Hm[i][j] += ri * row[j]
        for i in range(k):
            for j in range(i):
                Hm[i][j] = Hm[j][i]
        step = _solve(Hm, g)
        w = [a - b for a, b in zip(w, step)]
        if max(abs(v) for v in step) < 1e-8:
            break
    return w


def logistic_predict(w: Sequence[float], row: Sequence[float]) -> float:
    return expit(sum(a * b for a, b in zip(w, row)))

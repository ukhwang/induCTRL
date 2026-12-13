"""Upper-probe concentration proxy, using a measured monotonic calibration."""
from bisect import bisect_left
from math import isfinite
from statistics import mean, pstdev


def interpolate(x, xs, ys):
    if not xs[0] <= x <= xs[-1]:
        raise ValueError("outside calibration")
    i = max(1, bisect_left(xs, x))
    return ys[i-1] + (ys[i]-ys[i-1]) * (x-xs[i-1]) / (xs[i]-xs[i-1])


def evaluate(config, grams, litres, points, at, on_s):
    """Return (latest D30, eligible). None score means unusable evidence."""
    try:
        target = float(grams) / float(litres)
        noise = float(config["sensor_noise_v"])
        adc = float(config.get("adc_resolution_v", 0))
        pairs = sorted((float(c), float(v)) for c, v in config["calibration"])
        cs, vs = zip(*pairs)
        if not all(map(isfinite, (*cs, *vs, target, noise, adc, at, on_s))):
            return None, False
        if min(float(grams), float(litres), noise) <= 0 or adc < 0 or cs[0] < 0 or len(cs) < 2:
            return None, False
        if any(a >= b for a,b in zip(cs, cs[1:])):
            return None, False
        if not (all(a < b for a,b in zip(vs, vs[1:])) or all(a > b for a,b in zip(vs, vs[1:]))):
            return None, False
        ref = interpolate(target, cs, vs)
        delta = min(abs(interpolate(target*k, cs, vs)-ref) for k in (.95, 1.05))
        if delta < max(3*noise, adc):
            return None, False
        if vs[0] > vs[-1]:
            cs, vs = cs[::-1], vs[::-1]
        window = points[-40:]
        if len(window) < 40 or not 0 <= at-window[-1][0] <= 1.5:
            return None, False
        if any(not .5 <= b[0]-a[0] <= 1.5 for a,b in zip(window, window[1:])):
            return None, False
        estimates = [interpolate(v, vs, cs) for _,v in window]
        eligible = on_s >= 60 and window[-1][0]-window[29][0] >= 10
        for i in range(11):
            segment = estimates[i:i+30]
            score = max(0., 100*(1-abs(mean(segment)-target)/target))
            eligible = eligible and window[i+29][0]-window[i][0] >= 28.5 and score >= 95 and pstdev(segment)/target <= .02
        return score, eligible
    except (ArithmeticError, TypeError, ValueError, KeyError, IndexError):
        return None, False

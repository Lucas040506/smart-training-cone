"""Deterministic ray-cast simulation of a trainee circling the radar (test data only).

Produces raw frames ([angle°, distance mm, quality]) with true occlusion between the
two legs, a few static obstacles and room walls. Never presented as hardware data.
"""
import math
import random

BASE = 1794400000000
OBSTACLES = [(1.8, 1.2, .2), (-1.5, -1.6, .15), (-2.0, 1.0, .1)]


def _cast(angle, circles, room=3.0):
    ux, uy = math.cos(angle), math.sin(angle)
    best = None
    for cx, cy, rho in circles:
        b = ux * cx + uy * cy
        disc = rho * rho - (cx * cx + cy * cy - b * b)
        if disc < 0:
            continue
        t = b - math.sqrt(disc)
        if t > .15 and (best is None or t < best):
            best = t
    # Square room walls at +-room metres.
    for value in (ux, uy):
        if abs(value) > 1e-9:
            t = room / abs(value)
            best = t if best is None or t < best else best
    return best


def trajectory(plan, start_deg=0.0, dt=.1):
    """plan: [("still", s) | ("cw", deg, s) | ("ccw", deg, s) | ("away", s)] -> [(t, theta|None)]."""
    samples, t, theta = [], 0.0, start_deg
    for item in plan:
        kind = item[0]
        if kind in ("still", "away"):
            steps = round(item[1] / dt)
            for _ in range(steps):
                samples.append((t, None if kind == "away" else theta))
                t += dt
        else:
            degrees, seconds = item[1], item[2]
            steps = max(1, round(seconds / dt))
            sign = 1 if kind == "cw" else -1
            for i in range(steps):
                theta += sign * degrees / steps
                samples.append((t, theta))
                t += dt
    return samples


def frames(plan, radius=.8, step_deg=24.0, resolution_deg=.4, noise_m=.006, seed=7, dt=.1,
           mount="upright", start_deg=0.0, drop=(), swing=.3):
    """Render frames. 'drop' is a set of frame numbers whose scans never arrive (gaps)."""
    rng = random.Random(seed)
    samples = trajectory(plan, start_deg, dt)
    sign = 1 if mount == "upright" else -1
    feet = [None, None]
    moving = [None, None]
    result = []
    for number, (t, theta) in enumerate(samples):
        circles = list(OBSTACLES)
        if theta is not None:
            for k, offset in enumerate((-.1, .1)):
                shift = k * step_deg
                target = math.floor((theta - shift) / (2 * step_deg)) * 2 * step_deg + shift + step_deg
                if feet[k] is None:
                    feet[k] = target
                elif moving[k] is None and abs(target - feet[k]) > 1e-6:
                    moving[k] = (feet[k], target, t)
                if moving[k]:
                    old, new, began = moving[k]
                    share = min(1.0, (t - began) / swing)
                    feet[k] = old + (new - old) * share
                    if share >= 1:
                        moving[k] = None
                a = math.radians(sign * feet[k])
                r = radius + offset
                circles.append((r * math.cos(a), r * math.sin(a), .055))
        else:
            feet = [None, None]
            moving = [None, None]
        if number in drop:
            continue
        points = []
        start = rng.uniform(0, resolution_deg)
        steps = int(360 / resolution_deg)
        for i in range(steps):
            angle = (start + i * resolution_deg) % 360
            distance = _cast(math.radians(angle), circles)
            if distance is None:
                continue
            distance += rng.gauss(0, noise_m)
            points.append([round(angle, 3), round(distance * 1000, 1), 47])
        result.append({"type": "frame", "id": number, "received_at_ms": BASE + round(t * 1000),
                       "raw_count": len(points), "zero_count": 0, "points": points, "estimated_scan_start_us": number * 100000})
    return result


def group(cw=360, ccw=360, lap_seconds=10, turn=1.0, rest=3.0):
    return [("cw", cw, lap_seconds * cw / 360), ("still", turn), ("ccw", ccw, lap_seconds * ccw / 360), ("still", rest)]

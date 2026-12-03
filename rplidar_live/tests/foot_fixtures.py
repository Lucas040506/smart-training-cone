"""Deterministic synthetic scans for QA, never presented as hardware captures."""
import math

BASE = 1794312000000


def blob(x, y, radius=.035, count=10):
    points = []
    for i in range(count):
        a = i * math.pi * 2 / count
        px, py = x + radius * math.cos(a), y + radius * math.sin(a)
        points.append([math.degrees(math.atan2(py, px)) % 360, math.hypot(px, py) * 1000, 188])
    return points


BACKGROUND = blob(2, 0) + blob(0, 2) + blob(-2, 0)


def scans(steps=32, pause_at=None):
    positions = [.7, 1.1]
    values = []
    def append(feet=False):
        index=len(values)
        cloud=BACKGROUND + (blob(positions[0], .25)+blob(positions[1], -.25) if feet else [])
        values.append({"type":"frame", "id":index, "received_at_ms":BASE+index*120,
                       "raw_count":len(cloud),"zero_count":0,"points":cloud})
    for _ in range(19):
        append()
    for _ in range(5):
        append(True)
    for step in range(steps):
        foot=step%2
        old=positions[foot]
        target=(.95 if old<.8 else .7) if foot==0 else (1.35 if old<1.2 else 1.1)
        for frame in range(6):
            positions[foot]=old+(target-old)*min(1,(frame+1)/2)
            append(True)
        if pause_at==step:
            for _ in range(12):
                append(True)
    return values


def marker(frames,index):
    return {"time_ms":frames[index]["received_at_ms"],"frame_id":frames[index]["id"],"frame_index":index}

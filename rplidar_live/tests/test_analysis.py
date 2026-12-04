import unittest

import sim
from analysis.feet import FeetTracker
from analysis.laps import LapDetector
from analysis.params import DEFAULTS, describe, validate
from analysis.perception import Perception
from analysis.scoring import evaluate_feet, summarize, time_score


def detect(plan, groups=3, params=None, **options):
    p = validate(params)
    perception, laps = Perception(p), LapDetector(p, groups)
    events = []
    for index, frame in enumerate(sim.frames(plan, mount=p["mount"], **options)):
        observation = perception.feed(frame, index)
        if observation:
            events.extend(observation["events"])
            laps.feed(observation)
    return laps, events, perception


def seconds(stamp):
    return (stamp["time_ms"] - sim.BASE) / 1000


ENTER = [("away", 3), ("still", 2)]


class ParamsTests(unittest.TestCase):
    def test_defaults_valid_and_schema_complete(self):
        self.assertEqual(validate(), DEFAULTS)
        self.assertEqual({row["key"] for row in describe()["schema"]}, set(DEFAULTS))

    def test_rejects_bad_values(self):
        for values in ({"inner_m": 1, "outer_m": .6}, {"detect_m": 1}, {"tolerance_pct": 0}, {"inner_m": float("nan")},
                       {"mount": "sideways"}, {"unknown": 1}, {"lap_min_deg": 400}, {"cluster_min_points": 2.5}):
            with self.assertRaises(ValueError):
                validate(values)


class LapTests(unittest.TestCase):
    def test_three_groups_correct_with_accurate_boundaries(self):
        laps, events, _ = detect(ENTER + sim.group() * 3)
        self.assertTrue(laps.finished)
        self.assertEqual([r["status"] for r in laps.rounds], ["correct"] * 3)
        first = laps.rounds[0]
        # Truth: start 5.0 s, clockwise done 15.0 s, turn until 16.0 s, done 26.0 s.
        # The simulated gait only moves the first foot ~0.7 s after the body starts.
        self.assertAlmostEqual(seconds(first["start"]), 5.0, delta=1.0)
        self.assertAlmostEqual(seconds(first["clockwise_end"]), 15.0, delta=1.0)
        self.assertAlmostEqual(seconds(first["counterclockwise_start"]), 16.0, delta=1.0)
        self.assertAlmostEqual(seconds(first["end"]), 26.0, delta=1.0)
        self.assertGreater(sum(e["valid"] for e in events), 70)

    def test_missing_lap_and_wrong_order_are_incorrect(self):
        laps, _, _ = detect(ENTER + sim.group(cw=200) + [("ccw", 360, 10), ("still", 1), ("cw", 360, 10), ("still", 3)], groups=2)
        self.assertEqual([r["status"] for r in laps.rounds], ["incorrect", "incorrect"])
        self.assertIn("漏圈", laps.rounds[0]["reason"])
        self.assertIn("顺序错误", laps.rounds[1]["reason"])

    def test_inverted_mount_flips_direction(self):
        laps, _, _ = detect(ENTER + sim.group(), groups=1, params={"mount": "inverted"})
        self.assertEqual(laps.rounds[0]["status"], "correct")
        upright, _, _ = detect(ENTER + [("ccw", 360, 10), ("still", 1), ("cw", 360, 10), ("still", 3)], groups=1)
        self.assertEqual(upright.rounds[0]["status"], "incorrect")

    def test_rest_between_groups_is_not_timed_and_pause_inside_is(self):
        plan = ENTER + [("cw", 180, 5), ("still", 3), ("cw", 180, 5), ("still", 1), ("ccw", 360, 10), ("still", 3)]
        laps, _, _ = detect(plan, groups=1)
        row = laps.rounds[0]
        self.assertEqual(row["status"], "correct")
        self.assertAlmostEqual((row["end"]["time_ms"] - row["start"]["time_ms"]) / 1000, 24.0, delta=1.5)

    def test_long_interruption_retries_same_group(self):
        attempt = ENTER + [("cw", 200, 6)]
        for interruption, drop, reason in (
            ([("cw", 100, 3.5)], set(range(110, 145)), "点云采集中断"),
            ([("away", 3.5)], (), "训练者位置暂时丢失"),
        ):
            with self.subTest(reason=reason):
                plan = attempt + interruption + [("still", 0.2)]
                waiting, _, _ = detect(plan, groups=1, drop=drop)
                self.assertFalse(waiting.finished)
                self.assertEqual(waiting.rounds, [])
                self.assertEqual(waiting.progress()["phase"], "retrying")
                self.assertEqual(waiting.progress()["retries"], 1)
                self.assertIn(reason, waiting.progress()["retry_reason"])

                laps, _, _ = detect(plan + [("still", 2)] + sim.group(), groups=1, drop=drop)
                self.assertTrue(laps.finished)
                self.assertEqual([(r["number"], r["status"]) for r in laps.rounds], [(1, "correct")])
                self.assertGreater(seconds(laps.rounds[0]["start"]), 15)

    def test_stopping_short_still_ends_the_group(self):
        laps, _, _ = detect(ENTER + sim.group(ccw=290, rest=10), groups=1)
        self.assertEqual(laps.rounds[0]["status"], "incorrect")
        self.assertIn("中途停止", laps.rounds[0]["reason"])

    def test_early_finish_marks_open_group_unfinished(self):
        laps, _, _ = detect(ENTER + [("cw", 200, 6)], groups=2)
        laps.finish()
        self.assertEqual(laps.rounds[0]["status"], "unfinished")
        self.assertEqual(laps.progress()["phase"], "finished")

    def test_sparse_esp32_like_scans_still_detect_laps(self):
        laps, _, _ = detect(ENTER + sim.group(), groups=1, resolution_deg=1.6)
        self.assertEqual(laps.rounds[0]["status"], "correct")


class PerceptionTests(unittest.TestCase):
    def test_standing_trainee_is_not_absorbed_and_obstacles_are(self):
        p = validate()
        perception = Perception(p)
        observations = [perception.feed(f, i) for i, f in enumerate(sim.frames([("away", 3), ("still", 30)]))]
        self.assertEqual(observations[0]["status"], "warming")
        self.assertTrue(all(o["person"] for o in observations[60:]))
        self.assertTrue(all(abs(o["person"]["r"] - .8) < .15 for o in observations[60:]))
        self.assertFalse(any(o["events"] for o in observations), "standing still must not create steps")

    def test_out_of_order_frames_are_skipped(self):
        frames = sim.frames([("away", 3)])
        perception = Perception()
        perception.feed(frames[5], 5)
        self.assertIsNone(perception.feed(frames[4], 4))

    def test_merged_feet_never_count_as_steps(self):
        p = validate()
        feet = FeetTracker(p)
        blob = {"x": .9, "y": 0, "extent_m": .5, "points": 30, "foot": False}
        for n in range(6):
            feet.update([], [blob], sim.BASE + n * 100, n, n)
        self.assertFalse(any(e["valid"] for e in feet.events))


class ScoringTests(unittest.TestCase):
    def test_time_score_formula(self):
        for value, expected in ((25, 100), (30, 100), (33, 90), (45, 50), (60, 0), (90, 0)):
            self.assertAlmostEqual(time_score(value, 30), expected)

    def test_summary_counts_and_averages(self):
        stamp = lambda s: {"time_ms": int(s * 1000), "frame_id": 0, "frame_index": None}
        rounds = [{"number": 1, "status": "correct", "start": stamp(0), "clockwise_end": stamp(13), "counterclockwise_start": stamp(14), "end": stamp(33)},
                  {"number": 2, "status": "unassessed", "start": stamp(40), "end": stamp(45)},
                  {"number": 3, "status": "incorrect", "start": stamp(50), "end": stamp(60)}]
        rows, summary = summarize(rounds, {"groups": 4, "target_seconds": 30})
        self.assertAlmostEqual(rows[0]["score"], 90)
        self.assertEqual(rows[0]["turning_seconds"], 1)
        self.assertEqual(summary["unstarted"], 1)
        self.assertEqual(summary["correctness"], 50)
        self.assertAlmostEqual(summary["coverage"], 200 / 3)

    def test_feet_scores_only_inside_direction_windows(self):
        laps, events, _ = detect(ENTER + sim.group(), groups=1)
        rows, _ = summarize(laps.rounds, {"groups": 1, "target_seconds": 30})
        result = evaluate_feet(events, [], rows, validate(), "test")
        self.assertEqual(result["hit"]["score"], 100)
        self.assertEqual([s["direction"] for s in result["segments"]], ["clockwise", "counterclockwise"])
        self.assertIsNotNone(result["rhythm"]["score"])
        turning = (rows[0]["clockwise_end"]["time_ms"], rows[0]["counterclockwise_start"]["time_ms"])
        self.assertFalse(any(turning[0] < e["time_ms"] <= turning[1] for e in result["events"]))


if __name__ == "__main__":
    unittest.main()

import copy
import json
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request

from foot_metrics import FootTracker, FootAnalysisManager, config, evaluate
from foot_fixtures import BASE, BACKGROUND, blob, scans, marker
from recordings import RecordingStore
from server import Handler, LidarController, ThreadingHTTPServer
from training import TrainingReports


class TrackerTests(unittest.TestCase):
    def test_background_stationary_feet_do_not_generate_steps(self):
        tracker=FootTracker()
        for frame in scans(0):
            tracker.feed(frame,frame["id"])
        for index in range(24,70):
            tracker.feed({"id":index,"received_at_ms":BASE+index*120,"points":BACKGROUND+blob(.7,.25)+blob(1.1,-.25)},index)
        self.assertEqual(tracker.status,"ready")
        self.assertEqual(len(tracker.latest["tracks"]),2)
        self.assertEqual(tracker.events,[])

    def test_separate_centers_and_outside_target_steps_are_preserved(self):
        frames=scans(16)
        tracker=FootTracker()
        for frame in frames:
            tracker.feed(frame,frame["id"])
        self.assertEqual(len(tracker.events),16)
        self.assertTrue(all(event["valid"] for event in tracker.events))
        window={"number":1,"start":marker(frames,23),"clockwise_end":marker(frames,len(frames)-1),"end":marker(frames,len(frames)-1)}
        result=evaluate(tracker.events,tracker.gaps,[window],tracker.config)
        self.assertEqual(result["hit"]["score"],50)
        self.assertEqual(result["hit"]["miss"],8)
        self.assertEqual(result["rhythm"]["score"],100)
        self.assertEqual(result["rhythm"]["valid"],15)
        self.assertEqual(len({event["track_id"] for event in tracker.events}),2)

    def test_real_pause_affects_rhythm_but_static_repeats_are_not_steps(self):
        tracker=FootTracker()
        frames=scans(16,pause_at=7)
        for frame in frames:
            tracker.feed(frame,frame["id"])
        result=evaluate(tracker.events,tracker.gaps,[{"number":1,"start":marker(frames,23),"end":marker(frames,len(frames)-1)}],tracker.config)
        self.assertEqual(len(tracker.events),16)
        self.assertEqual(result["rhythm"]["valid"],15)
        self.assertLess(result["rhythm"]["score"],100)
        self.assertEqual(result["segments"][0]["rhythm"]["reference_ms"],720)

    def test_gap_does_not_manufacture_a_landing_or_bridge_rhythm(self):
        tracker=FootTracker()
        frames=scans(3)
        for frame in frames[:26]:
            tracker.feed(frame,frame["id"])
        next_frame=copy.deepcopy(frames[26])
        next_frame["received_at_ms"]+=1000
        tracker.feed(next_frame,26)
        self.assertTrue(tracker.gaps)
        self.assertTrue(any(not event["valid"] for event in tracker.events))
        self.assertFalse(any(event["valid"] for event in tracker.events))

    def test_merged_candidates_never_count_as_two_feet_or_two_landings(self):
        tracker=FootTracker()
        for frame in scans(0):
            tracker.feed(frame,frame["id"])
        for index in range(24,30):
            tracker.feed({"id":index,"received_at_ms":BASE+index*120,"points":BACKGROUND+blob(.9,.06)+blob(.9,-.06)},index)
        self.assertFalse(any(event["valid"] for event in tracker.events))
        self.assertTrue(any(not event["valid"] for event in tracker.events))
        self.assertLessEqual(len(tracker.latest["tracks"]),1)

    def test_invalid_config_and_reverse_time_are_rejected(self):
        for values in ({"inner_m":1,"outer_m":.6},{"detect_m":1},{"tolerance_pct":0},{"inner_m":float("nan")}):
            with self.assertRaises(ValueError):
                config(values)
        tracker=FootTracker()
        frame=scans(0)[0]
        tracker.feed(frame)
        with self.assertRaises(ValueError):
            tracker.feed(frame)

    def test_sampling_floor_small_samples_and_turn_boundaries(self):
        events=[]
        at=BASE
        for index,delta in enumerate([0]+[360,480]*6):
            at+=delta
            events.append({"id":index+1,"track_id":index%2+1,"time_ms":at,"valid":True,"distance_m":.8,"scan_period_ms":120})
        rows=[{"number":1,"start":{"time_ms":BASE-1},"clockwise_end":{"time_ms":at}}]
        result=evaluate(events,[],rows,config({"tolerance_pct":5}))
        self.assertEqual(result["rhythm"]["score"],100)
        # Splitting into short directions excludes the boundary interval and gives no tiny-sample score.
        rows[0].update(clockwise_end={"time_ms":events[5]["time_ms"]},counterclockwise_start={"time_ms":events[7]["time_ms"]},end={"time_ms":at})
        result=evaluate(events,[],rows,config())
        self.assertIsNone(result["rhythm"]["score"])
        self.assertEqual(result["rhythm"]["insufficient_segments"],2)

    def test_same_track_uncertain_and_same_frame_pairs_not_used_for_rhythm(self):
        common={"valid":True,"distance_m":.8,"scan_period_ms":120}
        events=[{**common,"id":1,"track_id":1,"time_ms":BASE},
                {**common,"id":2,"track_id":1,"time_ms":BASE+500},
                {**common,"id":3,"track_id":2,"time_ms":BASE+500}]
        result=evaluate(events,[],[{"number":1,"start":{"time_ms":BASE-1},"end":{"time_ms":BASE+1000}}],config())
        self.assertEqual(result["segments"][0]["rhythm"]["valid"],0)
        self.assertEqual(result["segments"][0]["rhythm"]["unknown"],2)


class AnalysisTests(unittest.TestCase):
    def setUp(self):
        self.folder=tempfile.TemporaryDirectory()
        self.store=RecordingStore(self.folder.name)
        self.frames=scans(32)
        self.recording=self.store.start("synthetic-qa-only",115200,label="合成测试点云，非硬件实测")
        for frame in self.frames:
            self.store.append(frame)
        self.store.finish()
        self.manager=FootAnalysisManager(self.store)

    def tearDown(self):
        self.manager.close()
        self.store.close()
        self.folder.cleanup()

    def ready(self,manager=None):
        manager=manager or self.manager
        created=manager.create({"kind":"recording","recording_id":self.recording["id"]},config(),0)
        item=manager.get(created["id"])
        deadline=time.monotonic()+4
        while item.snapshot()["status"]=="processing" and time.monotonic()<deadline:
            time.sleep(.01)
        self.assertEqual(item.snapshot()["status"],"ready",item.snapshot())
        return item

    def payload(self,item):
        return {"version":1,"method":"manual","finished":True,"created_at_ms":BASE,"client_id":"training_foot_test_00001",
                "source":{"kind":"recording","recording_id":self.recording["id"]},"config":{"mode":"custom","groups":1,"target_seconds":30},
                "rounds":[{"number":1,"status":"correct","start":marker(self.frames,23),"clockwise_end":marker(self.frames,119),
                           "counterclockwise_start":marker(self.frames,120),"end":marker(self.frames,len(self.frames)-1)}],
                "foot_analysis":{"id":item.id}}

    def test_history_order_and_seek_are_deterministic_and_do_not_change_raw_frames(self):
        item=self.ready()
        self.assertEqual(len(item.tracker.events),32)
        frame100=copy.deepcopy(item.models[100])
        first=item.result(self.payload(item)["rounds"])
        self.assertEqual(first,item.result(self.payload(item)["rounds"]))
        self.assertEqual(item.models[100],frame100)
        self.assertEqual(first["hit"]["score"],50)
        self.assertEqual(first["rhythm"]["score"],100)
        self.assertEqual(first["rhythm"]["scored_segments"],2)
        self.assertEqual(self.store.get(self.recording["id"])["frame_count"],len(self.frames))

    def test_live_processing_matches_history_at_same_raw_times(self):
        history=self.ready()
        created=self.manager.create({"kind":"live","recording_id":None},config())
        live=self.manager.get(created["id"])
        for frame in self.frames:
            self.manager.feed_live(frame)
        self.assertEqual([(e['track_id'],e['time_ms'],e['distance_m']) for e in live.tracker.events],[(e['track_id'],e['time_ms'],e['distance_m']) for e in history.tracker.events])

    def test_saved_reports_contain_computed_metrics_and_survive_restart(self):
        item=self.ready()
        reports=TrainingReports(self.store,self.manager)
        payload=self.payload(item)
        payload["foot_metrics"]={"hit":{"score":100}}
        saved=reports.save(payload)
        self.assertEqual(saved["foot_metrics"]["hit"]["score"],50)
        self.assertEqual(saved["foot_metrics"]["rhythm"]["score"],100)
        self.assertEqual(reports.list()["items"][0]["foot_summary"]["hit_score"],50)
        self.assertEqual(reports.save(payload),saved)
        self.manager.close()
        self.store.close()
        self.store=RecordingStore(self.folder.name)
        self.manager=FootAnalysisManager(self.store)
        self.assertEqual(TrainingReports(self.store,self.manager).get(saved["id"]),saved)
        self.assertEqual(TrainingReports(self.store,self.manager).save(payload),saved)

    def test_expired_analysis_saves_lap_results_without_fabricating_metrics(self):
        item=self.ready()
        payload=self.payload(item)
        self.manager.items.clear()
        saved=TrainingReports(self.store,self.manager).save(payload)
        self.assertEqual(saved["foot_metrics"]["status"],"unavailable")
        self.assertEqual(saved["summary"]["correct"],1)

    def test_http_calibration_status_frame_and_evaluation(self):
        controller=LidarController("test",115200,self.store)
        server=ThreadingHTTPServer(("127.0.0.1",0),Handler)
        server.daemon_threads=True
        server.controller=controller
        worker=threading.Thread(target=server.serve_forever,daemon=True)
        worker.start()
        base=f"http://127.0.0.1:{server.server_port}"
        def request(path,payload=None):
            req=urllib.request.Request(base+path,data=json.dumps(payload).encode() if payload is not None else None,headers={"Content-Type":"application/json"})
            with urllib.request.urlopen(req,timeout=4) as response:
                return json.load(response)
        try:
            with self.assertRaises(urllib.error.HTTPError) as rejected:
                request('/api/foot-analyses',{"source":{"kind":"live"}})
            self.assertEqual(rejected.exception.code,400)
            created=request('/api/foot-analyses',{"source":{"kind":"recording","recording_id":self.recording['id']},"background_index":0})
            identifier=created['id']
            deadline=time.monotonic()+4
            while request('/api/foot-analyses/'+identifier)['status']=='processing' and time.monotonic()<deadline:
                time.sleep(.01)
            model=request(f'/api/foot-analyses/{identifier}/frames/100')
            self.assertEqual(model['frame_id'],100)
            payload=self.payload(controller.foot_analyses.get(identifier))
            score=request(f'/api/foot-analyses/{identifier}/evaluate',{"rounds":payload['rounds']})
            self.assertEqual(score['hit']['score'],50)
            saved=request('/api/training-reports',payload)
            self.assertEqual(saved['foot_metrics']['rhythm']['score'],100)
            self.assertTrue(request(f'/api/foot-analyses/{identifier}/close',{})['closed'])
        finally:
            controller.close(); server.shutdown(); server.server_close(); worker.join()


if __name__=='__main__':
    unittest.main()

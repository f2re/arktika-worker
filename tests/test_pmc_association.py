import unittest
from arktika.pmc_association import evaluate_blind_detection_metrics as score, link_blind_frames, seed_frames
from arktika.pmc_blind_service import run_blind


def frame(hour, *xs):
    return dict(valid_time=f"2020-01-01T{hour:02}:00:00Z", candidates=[
        dict(lat_deg=70., lon_deg=x, candidate_id=str(j), steering_u_ms=5, steering_v_ms=0)
        for j,x in enumerate(xs)])


class Association(unittest.TestCase):
    def test_global_matching_beats_greedy(self):
        t = frame(0)["valid_time"]
        detected = [(t,0,0.3),(t,0,-0.8)]
        observed = [(t,0,0),(t,0,1.)]
        result = score(detected,observed,100,complete_coverage=True)
        self.assertEqual(result, score(detected[::-1],observed[::-1],100,complete_coverage=True))
        self.assertEqual((result["TP"],result["FAR"],result["CSI"]), (2,0,1))

    def test_sync_and_coverage(self):
        x = (frame(0)["valid_time"],70,179.)
        y = (frame(1)["valid_time"],70,-179.)
        r = score([x],[y])
        self.assertEqual((r["FN"],r["TP"],r["FP"],r["FAR"],r["CSI"]), (1,0,None,None,None))
        self.assertIsNone(score([],[],complete_coverage=True)["POD"])
        self.assertIsNone(score([],[],complete_coverage=True)["FAR"])
        self.assertEqual(score([x,x],[x],complete_coverage=True)["FAR"],.5)
        with self.assertRaises(ValueError):
            score([("2020-01-01",70.,20.)],[])

    def test_motion_gate_gap_and_persistence(self):
        tr = link_blind_frames([frame(0,179),frame(3,-179),frame(6,-178)])
        self.assertEqual(len(tr),1)
        self.assertTrue(tr[0]["persistent"])
        for mid in (frame(3),frame(3,30)):
            tracks = link_blind_frames([frame(0,0),mid,frame(6,1)])
            self.assertFalse(any(t["persistent"] for t in tracks))
        self.assertEqual(len(link_blind_frames([frame(0,0),frame(6,1)])),2)
        with self.assertRaises(ValueError):
            link_blind_frames([frame(0,0),frame(0,1)])

    def test_one_to_one_ambiguity(self):
        tr = link_blind_frames([frame(0,1,2),frame(1,1.5)])
        self.assertEqual(len(tr),2)
        self.assertEqual(sum(len(t["nodes"]) for t in tr),3)
        self.assertTrue(next(t for t in tr if len(t["nodes"])==2)["nodes"][1]["ambiguous"])

    def test_seed_is_separate_and_requires_sea(self):
        f = frame(0,0,0.1,10)
        f.update(rejected=f["candidates"], candidates=[], parameters={"min_separation_km":150.})
        for j,c in enumerate(f["rejected"]):
            c.update(rc_peak_s1=1e-4,center_sea=j!=2,reason_label="Нет радиуса")
        seeds = list(seed_frames([f]))[0]["candidates"]
        self.assertEqual(len(seeds),1)
        self.assertTrue(seeds[0]["candidate_id"].startswith("seed"))
        self.assertEqual(f["candidates"],[])

    def test_no_truth_or_arbitrary_input(self):
        grid = dict(crs="EPSG:3995", width=20, height=20, transform=[10,0,0,0,-10,0],
                    resolution_x_m=10,resolution_y_m=10)
        for payload in (dict(field_id="a",truth=[]),dict(field_ids=["a","a"]),
                        dict(field_ids=[]),dict(field_ids=["a"],context_by_field={"z":{}}),
                        dict(field_id="x",context_ids={"raw":[]}),dict(field_id="x",field_ids=["z"])):
            with self.assertRaises(ValueError):
                run_blind(None,dict(target_grid=grid,**payload))

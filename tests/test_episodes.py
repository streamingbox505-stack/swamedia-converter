import os, sys, unittest
sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
from swamedia import pipeline
from swamedia.episodes import parse_detail_page
from swamedia.drive import DriveError

HTML = open(os.path.join(os.path.dirname(__file__), "fixtures", "details_sample.html"), encoding="utf-8").read()


class FakeDrive:
    def __init__(self, names): self.names = names
    def get_meta(self, fid, rk=None):
        if fid not in self.names: raise DriveError("not_found", fid)
        return {"id": fid, "name": self.names[fid], "mimeType": "video/mp4", "size": "10", "modifiedTime": "t"}
    def list_page(self, *a, **k): return {"files": []}


class Episodes(unittest.TestCase):
    def test_parse_public_and_locked(self):
        eps = parse_detail_page(HTML)
        self.assertEqual([e["episode"] for e in eps], [1, 2, 3, 4])
        self.assertFalse(eps[0]["locked"]); self.assertTrue(eps[0]["file_id"])
        self.assertFalse(eps[1]["locked"])
        self.assertTrue(eps[2]["locked"] and eps[2]["file_id"] is None)

    def test_plan_adds_missing_episode_without_number_in_filename(self):
        eps = parse_detail_page(HTML)
        f1, f2 = eps[0]["file_id"], eps[1]["file_id"]
        drive = FakeDrive({f1: "video one.mp4", f2: "video two.mp4"})
        rec = {"id": 5, "type": "series", "title": "T", "dj_dubber": "DJ X", "video_url": f"https://drive.google.com/file/d/{f1}/view"}
        plan = pipeline.plan_item("5", rec, drive, eps)
        by = {t["file_id"] if "file_id" in t else t["key"].split(":")[1]: t for t in plan["tasks"]}
        self.assertEqual(len(plan["tasks"]), 2)
        self.assertEqual(sorted(t["episode"] for t in plan["tasks"]), [1, 2])
        self.assertTrue(all(t["status"] == "approved" for t in plan["tasks"]))
        self.assertEqual(sum(i["type"] == "locked_episode" for i in plan["issues"]), 2)


if __name__ == "__main__":
    unittest.main()

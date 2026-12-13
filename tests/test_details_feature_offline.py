"""Offline smoke test for the action=details episode/part extraction, no network calls."""
import sys, os
import os; sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from swamedia.collector import extract_episode_entries
from swamedia.pipeline import episode_info_from_entry, resolve_files, plan_item
from swamedia.drive import DriveRef


class FakeDrive:
    """Fake Drive API: file ids map directly to names/mime, no real network."""
    def __init__(self, meta_by_id):
        self.meta_by_id = meta_by_id

    def get_meta(self, file_id, resource_key=None):
        return self.meta_by_id[file_id]

    def list_page(self, folder_id, page_token=None, resource_key=None):
        raise AssertionError("no folders expected in this test")


def drive_file_url(file_id):
    return f"https://drive.google.com/file/d/{file_id}/view"


# ---- series: id=25056, 19 episodes (test with 3 for brevity) ----
series_details = {
    "movie": {
        "seasons": [
            {"label": "Season 1", "season_num": 1, "episodes": [
                {"ep_num": 1, "title": "Episode 1", "video_url": drive_file_url("ep1drv"), "download_url": None},
                {"ep_num": 2, "title": "Episode 2", "video_url": drive_file_url("ep2drv"), "download_url": None},
                {"ep_num": 3, "title": "Episode 3", "video_url": drive_file_url("ep3drv"), "download_url": None},
            ]}
        ],
        "parts": [],
    }
}

# ---- movie with parts: id=19377, type="movie", ep_count=0, parts_count=0, but seasons[].episodes has Part 1/Part 2 ----
movie_parts_details = {
    "movie": {
        "seasons": [
            {"label": None, "season_num": None, "episodes": [
                {"ep_num": None, "title": "Part 1", "video_url": drive_file_url("part1drv"), "download_url": None},
                {"ep_num": None, "title": "Part 2", "video_url": drive_file_url("part2drv"), "download_url": None},
            ]}
        ],
        "parts": [],
    }
}

# ---- plain movie: no details worth using -> falls back to get_movies.php single link ----
empty_details = {"movie": {"seasons": [], "parts": [], "video_url": drive_file_url("ep1drv")}}


def fake_meta_for(file_id, name):
    return {"id": file_id, "name": name, "mimeType": "video/mp4", "size": "123456",
            "modifiedTime": "2026-01-01T00:00:00Z", "md5Checksum": "deadbeef", "resourceKey": None}


drive = FakeDrive({
    "ep1drv": fake_meta_for("ep1drv", "ep1.mp4"),
    "ep2drv": fake_meta_for("ep2drv", "ep2.mp4"),
    "ep3drv": fake_meta_for("ep3drv", "ep3.mp4"),
    "part1drv": fake_meta_for("part1drv", "part1.mp4"),
    "part2drv": fake_meta_for("part2drv", "part2.mp4"),
})

details_store = {"25056": series_details, "19377": movie_parts_details, "99999": empty_details}


def fetch_details(item_id):
    return details_store[str(item_id)]


def test_extract_episode_entries_series():
    entries = extract_episode_entries(series_details)
    assert len(entries) == 3, entries
    assert [e["ep_num"] for e in entries] == [1, 2, 3]
    assert entries[0]["season"] == 1


def test_extract_episode_entries_movie_parts_via_seasons():
    entries = extract_episode_entries(movie_parts_details)
    assert len(entries) == 2, entries
    assert entries[0]["title"] == "Part 1" and entries[1]["title"] == "Part 2"
    assert entries[0]["ep_num"] is None  # API gave no ep_num -> must come from title


def test_episode_info_from_entry_uses_api_number():
    info = episode_info_from_entry({"season": 1, "ep_num": 5, "title": "Episode 5"})
    assert info.status == "ok" and info.season == 1 and info.episode == 5


def test_episode_info_from_entry_falls_back_to_title_part():
    info = episode_info_from_entry({"season": None, "ep_num": None, "title": "Part 2"})
    assert info.status == "ok" and info.part == 2, info


def test_resolve_files_series_all_episodes_found():
    rec = {"id": "25056", "type": "series", "title": "Some Series", "dj_dubber": "DJ X"}
    files, issues, ep_overrides = resolve_files(rec, drive, item_id="25056", fetch_details=fetch_details)
    assert len(files) == 3, files
    eps = sorted(ep_overrides[f.id].episode for f in files)
    assert eps == [1, 2, 3], ep_overrides


def test_resolve_files_movie_with_parts_both_found_despite_type_movie_zero_counts():
    rec = {"id": "19377", "type": "movie", "title": "Some Movie", "dj_dubber": "DJ Y"}
    files, issues, ep_overrides = resolve_files(rec, drive, item_id="19377", fetch_details=fetch_details)
    assert len(files) == 2, files
    parts = sorted(ep_overrides[f.id].part for f in files)
    assert parts == [1, 2], ep_overrides


def test_plan_item_series_all_three_approved_no_review():
    rec = {"id": "25056", "type": "series", "title": "Some Series", "dj_dubber": "DJ X"}
    plan = plan_item("25056", rec, drive, fetch_details=fetch_details)
    statuses = [t["status"] for t in plan["tasks"]]
    assert statuses == ["approved", "approved", "approved"], plan


def test_plan_item_movie_parts_both_approved_no_review():
    rec = {"id": "19377", "type": "movie", "title": "Some Movie", "dj_dubber": "DJ Y"}
    plan = plan_item("19377", rec, drive, fetch_details=fetch_details)
    statuses = [t["status"] for t in plan["tasks"]]
    assert statuses == ["approved", "approved"], plan


def test_resolve_files_empty_details_falls_back_cleanly():
    rec = {"id": "99999", "type": "movie", "title": "Plain Movie", "dj_dubber": "DJ Z",
           "video_url": drive_file_url("ep1drv")}  # reuse an existing drive file as the plain single link
    files, issues, ep_overrides = resolve_files(rec, drive, item_id="99999", fetch_details=fetch_details)
    assert len(files) == 1 and not ep_overrides, (files, ep_overrides)


if __name__ == "__main__":
    tests = [v for k, v in list(globals().items()) if k.startswith("test_")]
    for t in tests:
        t()
        print("OK", t.__name__)
    print(f"\n{len(tests)} tests passed")

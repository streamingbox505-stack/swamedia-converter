"""Offline tests for the HF_REPOS multi-repo pool (no real HF network calls)."""
import os, sys, tempfile, unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

from swamedia.hf_state import pick_active_repo, PoolFullError
from swamedia import cli as cli_mod
from swamedia import pipeline, policy

GB = 1024 ** 3


class PickActiveRepo(unittest.TestCase):
    def test_picks_first_repo_with_room(self):
        usage = {"r1": 300 * GB, "r2": 10 * GB, "r3": 0}
        active, prev = pick_active_repo(["r1", "r2", "r3"], "tok", 300 * GB, usage_fn=lambda r, t: usage[r])
        self.assertEqual(active, "r2")
        self.assertEqual(sorted(prev), ["r1", "r3"])

    def test_first_repo_still_active_when_it_has_room(self):
        usage = {"r1": 1 * GB, "r2": 0}
        active, prev = pick_active_repo(["r1", "r2"], "tok", 300 * GB, usage_fn=lambda r, t: usage[r])
        self.assertEqual(active, "r1")
        self.assertEqual(prev, ["r2"])

    def test_raises_pool_full_when_every_repo_is_full(self):
        with self.assertRaises(PoolFullError):
            pick_active_repo(["r1", "r2"], "tok", 300 * GB, usage_fn=lambda r, t: 300 * GB)


class ResolveHfRepos(unittest.TestCase):
    def setUp(self):
        self._env = dict(os.environ)

    def tearDown(self):
        os.environ.clear(); os.environ.update(self._env)

    def test_falls_back_to_single_HF_REPO_when_HF_REPOS_unset(self):
        os.environ.pop("HF_REPOS", None)
        os.environ["HF_REPO"] = "only/repo"
        os.environ.pop("HF_PREV_REPOS", None)
        active, prev = cli_mod.resolve_hf_repos("tok")
        self.assertEqual(active, "only/repo")
        self.assertIsNone(prev)  # load_prev_states() will itself fall back to HF_PREV_REPOS

    def test_HF_REPOS_picks_first_with_room_and_merges_manual_prev(self):
        os.environ["HF_REPOS"] = "a/r1,a/r2,a/r3"
        os.environ["HF_REPO_MAX_GB"] = "300"
        os.environ["HF_PREV_REPOS"] = "a/legacy"
        usage = {"a/r1": 299.9 * GB, "a/r2": 1 * GB, "a/r3": 0}

        import swamedia.hf_state as hf_state
        real_pick_active_repo = hf_state.pick_active_repo
        hf_state.pick_active_repo = lambda repos, token, max_bytes: real_pick_active_repo(
            repos, token, max_bytes, usage_fn=lambda r, t: usage[r])
        try:
            active, prev = cli_mod.resolve_hf_repos("tok")
        finally:
            hf_state.pick_active_repo = real_pick_active_repo

        self.assertEqual(active, "a/r1")
        self.assertEqual(sorted(prev), sorted(["a/r2", "a/r3", "a/legacy"]))

    def test_exits_blocked_when_pool_full(self):
        os.environ["HF_REPOS"] = "a/r1,a/r2"
        os.environ["HF_REPO_MAX_GB"] = "300"
        os.environ.pop("HF_PREV_REPOS", None)

        import swamedia.hf_state as hf_state
        real_pick_active_repo = hf_state.pick_active_repo
        hf_state.pick_active_repo = lambda repos, token, max_bytes: real_pick_active_repo(
            repos, token, max_bytes, usage_fn=lambda r, t: 300 * GB)
        try:
            with self.assertRaises(SystemExit):
                cli_mod.resolve_hf_repos("tok")
        finally:
            hf_state.pick_active_repo = real_pick_active_repo


class TaskRepoStamping(unittest.TestCase):
    """An uploaded task must remember exactly which repo it landed in, so a later pool
    rotation (a different repo becomes 'active') can never mislabel where a file lives."""

    def test_uploaded_task_remembers_its_own_repo(self):
        from tests.test_all import FakeStore, FakeDrive, rec, make_sample
        d = tempfile.mkdtemp()
        src = os.path.join(d, "s.mp4")
        make_sample(src)
        r = rec(id="5", video_url="https://drive.google.com/drive/folders/ROOT")
        store = FakeStore(repo="pool/repo-7")
        approved = {"items": [{"id": "5", "source_version": policy.source_version(r), "approved_by": "o", "approved_at": "x"}]}
        rep = pipeline.run_convert(store, FakeDrive(src), {"5": r}, approved, os.path.join(d, "w"), enabled=True)
        self.assertEqual(rep["uploaded"], 1)
        tasks = store.json[pipeline.STATE_PATH]["tasks"]
        (t,) = tasks.values()
        self.assertEqual(t["repo"], "pool/repo-7")


if __name__ == "__main__":
    unittest.main()

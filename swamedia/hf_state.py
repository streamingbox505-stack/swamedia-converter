"""Private Hugging Face dataset adapter. Refuses to write unless the repo is PRIVATE."""
from __future__ import annotations
import json, os, sys, tempfile, time
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime


def _retry_delay(error, attempt):
    response = getattr(error, "response", None)
    headers = getattr(response, "headers", {}) or {}
    value = headers.get("Retry-After") or headers.get("retry-after")
    if value:
        try:
            return max(0, float(value))
        except (ValueError, TypeError):
            try:
                return max(0, (parsedate_to_datetime(value) - datetime.now(timezone.utc)).total_seconds())
            except (ValueError, TypeError, OverflowError):
                pass
    # HF's reported quota window is five minutes; do not immediately hammer it again.
    if getattr(response, "status_code", None) == 429:
        return 300
    return min(20 * 2 ** attempt, 300)


def _hf_call(fn, *args, **kwargs):
    """Bounded retries for provider quota/transient failures; auth errors still fail closed."""
    for attempt in range(6):
        try:
            return fn(*args, **kwargs)
        except Exception as error:
            code = getattr(getattr(error, "response", None), "status_code", None)
            if attempt == 5 or code not in (409, 412, 429, 500, 502, 503, 504):
                raise
            time.sleep(_retry_delay(error, attempt))


class PublicRepoError(RuntimeError):
    pass


class HFStore:
    def __init__(self, repo: str, token: str, api=None):
        if not repo:
            raise ValueError("HF_REPO is required (no default)")
        self.repo = repo
        if api is None:
            from huggingface_hub import HfApi
            api = HfApi(token=token)
        self.api = api
        self._repo_info = None
        self._info_checked_at = 0
        self._public_warning_shown = False

    def ensure_private(self, *, force=False):
        # Cache only visibility metadata, never mutable task state. Writes always refresh.
        if force or self._repo_info is None or time.monotonic() - self._info_checked_at >= 60:
            info = _hf_call(self.api.repo_info, self.repo, repo_type="dataset")
            self._repo_info = info
            self._info_checked_at = time.monotonic()
        info = self._repo_info
        if getattr(info, "private", False) is not True:
            if os.environ.get("HF_ALLOW_PUBLIC", "").lower() == "true":  # owner's explicit opt-in
                if not self._public_warning_shown:
                    print("WARNING: HF dataset is PUBLIC (HF_ALLOW_PUBLIC=true); files are downloadable by anyone", file=sys.stderr)
                    self._public_warning_shown = True
                return
            raise PublicRepoError(f"STOP: dataset {self.repo} is not private. Make it private yourself; this tool never changes visibility.")

    def load_json(self, path: str, default):
        self.ensure_private()
        try:
            p = _hf_call(self.api.hf_hub_download, self.repo, path, repo_type="dataset", local_dir=tempfile.mkdtemp())
        except Exception as e:  # entry-not-found => first run
            if type(e).__name__ in {"EntryNotFoundError", "RemoteEntryNotFoundError", "FileNotFoundError"}:
                return default
            raise
        return json.load(open(p, encoding="utf-8"))

    def list_files(self, prefix: str) -> list[str]:
        """Repo files under a directory prefix (e.g. state/shards)."""
        self.ensure_private()
        pre = prefix.rstrip("/") + "/"
        return sorted(f for f in _hf_call(self.api.list_repo_files, self.repo, repo_type="dataset") if f.startswith(pre))

    def commit(self, videos: list[tuple[str, str]], jsons: dict[str, object], message: str, deletes=()):
        """videos: [(local_path, path_in_repo)]; jsons: {path_in_repo: obj}; deletes: [path_in_repo].
        One atomic commit. Retries 429/5xx/412 with backoff (parallel shards commit at the same time)."""
        from huggingface_hub import CommitOperationAdd, CommitOperationDelete
        tmp = tempfile.mkdtemp()
        ops = [CommitOperationAdd(path_in_repo=dst, path_or_fileobj=src) for src, dst in videos]
        for dst, obj in jsons.items():
            lp = os.path.join(tmp, dst.replace("/", "__"))
            json.dump(obj, open(lp, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
            ops.append(CommitOperationAdd(path_in_repo=dst, path_or_fileobj=lp))
        ops += [CommitOperationDelete(path_in_repo=d) for d in deletes]
        def write():
            self.ensure_private(force=True)  # recheck visibility after any retry wait, too
            return self.api.create_commit(self.repo, ops, repo_type="dataset", commit_message=message)
        return _hf_call(write)

    def verify_remote(self, path: str, size: int) -> bool:
        """Read-back: file exists in the private repo with the expected size."""
        self.ensure_private()
        infos = _hf_call(self.api.get_paths_info, self.repo, [path], repo_type="dataset")
        return bool(infos) and getattr(infos[0], "size", None) == size


def repo_usage_bytes(repo: str, token: str, api=None) -> int:
    """Total bytes currently committed to a private HF dataset repo (sum of every file's
    size, via the repo's own file listing -- not local bookkeeping, so it's correct even
    across several machines/CI runs writing to the same repo)."""
    if api is None:
        from huggingface_hub import HfApi
        api = HfApi(token=token)
    info = _hf_call(api.repo_info, repo, repo_type="dataset", files_metadata=True)
    return sum((getattr(s, "size", None) or 0) for s in (info.siblings or []))


class PoolFullError(RuntimeError):
    pass


def pick_active_repo(repos: list[str], tokens: dict, max_bytes: int, usage_fn=repo_usage_bytes) -> tuple[str, list[str]]:
    """repos: your configured HF dataset repo names, in fill order (e.g. HF_REPOS=
    "user/swamedia-01,other-user/swamedia-02"). tokens: {repo: token} -- lets repos live under
    DIFFERENT HF accounts, each checked with its own token (see HF_TOKENS in cli.resolve_hf_repos).
    Returns (active_repo, prev_repos): the first repo with real headroom under max_bytes becomes
    where NEW files are written; every other configured repo (earlier ones that filled up, and
    later ones not started yet) is returned as read-only history, for inherit_ready() to recognize
    their ready videos and never reconvert them.

    Raises PoolFullError when every configured repo is at/over max_bytes -- that's the signal
    to create one more private HF dataset repo and add its name (and token, if a new account) to
    HF_REPOS/HF_TOKENS.
    """
    for r in repos:
        if usage_fn(r, tokens[r]) < max_bytes:
            return r, [x for x in repos if x != r]
    raise PoolFullError(
        f"All {len(repos)} HF_REPOS are at/over the {max_bytes} byte cap: {', '.join(repos)}. "
        "Create a new PRIVATE HF dataset repo and add its name to HF_REPOS."
    )

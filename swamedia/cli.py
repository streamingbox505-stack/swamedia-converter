"""CLI: python -m swamedia.cli --mode discover|dry-run|convert"""
from __future__ import annotations
import argparse, base64, json, os, sys
from collections import Counter

from . import pipeline, policy
from .collector import PageCache, api_url, fetch_json, DetailsCache, fetch_details_json


def _fetch_page(kind, page):
    return fetch_json(api_url(kind, page))


def _make_fetch_details(cache_dir):
    """action=details is fetched per-item (not per-page), so it gets its own on-disk cache
    keyed by item id -- same idea as PageCache for the catalog pages."""
    cache = DetailsCache(cache_dir)

    def _fetch_details(item_id):
        data = cache.get(item_id)
        if data is None:
            data = fetch_details_json(item_id)
            cache.put(item_id, data)
        return data
    return _fetch_details


def load_service_account(raw):
    """Accepts the key as plain JSON or as base64 of that JSON. Never prints the value."""
    raw = raw.strip()
    for attempt in (lambda: json.loads(raw), lambda: json.loads(base64.b64decode(raw, validate=False).decode("utf-8"))):
        try:
            info = attempt()
            if isinstance(info, dict) and info.get("private_key") and info.get("client_email"):
                return info
        except Exception:
            pass
    sys.exit("BLOCKED: GDRIVE_SERVICE_ACCOUNT_JSON is not valid service-account JSON (plain or base64). Value not shown.")


def _drive_client():
    raw = os.environ.get("GDRIVE_SERVICE_ACCOUNT_JSON")
    if not raw:
        sys.exit("BLOCKED: GDRIVE_SERVICE_ACCOUNT_JSON secret missing (Drive API access required).")
    from google.oauth2 import service_account
    from google.auth.transport.requests import Request
    creds = service_account.Credentials.from_service_account_info(
        load_service_account(raw), scopes=["https://www.googleapis.com/auth/drive.readonly"])

    def token():
        if not creds.valid:
            creds.refresh(Request())
        return creds.token
    from .drive import DriveClient
    return DriveClient(token)


def load_blocklist(path):
    if not path or not os.path.exists(path):
        return []
    return [w.strip().lower() for w in open(path, encoding="utf-8") if w.strip() and not w.lstrip().startswith("#")]


def auto_approvals(records, blocklist):
    """Owner-enabled automatic approval. policy.classify exclusions still apply (exclusion beats approval);
    blocklist words skip an item (it stays unapproved). Returns (approvals dict, skipped_count)."""
    import re
    pats = [re.compile(r"(?<!\w)" + re.escape(w) + r"(?!\w)", re.I) for w in blocklist]
    from datetime import datetime, timezone
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    items, skipped = [], 0
    for rid, rec in records.items():
        if policy.classify(rec).status != "source_regular":
            continue
        text = f"{rec.get('title','')} {rec.get('dj','')}"
        if any(p.search(text) for p in pats):
            skipped += 1
            continue
        items.append({"id": rid, "source_version": policy.source_version(rec), "approved_by": "auto-rules", "approved_at": now})
    return {"items": items}, skipped


def load_prev_states(store_cls, token, repos=None, repo_tokens=None):
    """repos, when given, overrides HF_PREV_REPOS (used by the HF_REPOS auto-rotation path
    below, which already knows exactly which other repos are in the pool). Otherwise:
    HF_PREV_REPOS="user/old1,user/old2" (oldest first): read-only; their ready videos are reused.
    repo_tokens, when given, maps a repo name to the token for ITS account (see HF_TOKENS below);
    a repo missing from that map falls back to the default `token`."""
    if repos is None:
        repos = [r.strip() for r in os.environ.get("HF_PREV_REPOS", "").split(",") if r.strip()]
    out = []
    for repo in repos:
        tok = (repo_tokens or {}).get(repo, token)
        out.append((repo, pipeline.load_state(store_cls(repo, tok))[0]["tasks"]))
    return out


def resolve_hf_repos(default_token):
    """Picks which HF dataset repo new files are written to, and which others are read-only
    history -- so a nearly-full dataset repo stops being a manual chore.

    HF_REPOS="user/swamedia-01,other-user/swamedia-02,..." (comma-separated, fill order): the
    first repo with real headroom (checked against the repo's actual current size, via the HF
    API -- not a local counter) becomes the active write target; every other repo in the list is
    treated as read-only history automatically (their ready videos are recognized and never
    reconverted -- same mechanism as HF_PREV_REPOS, just automatic). HF_REPO_MAX_GB sets the
    per-repo cap (default 300 GB; HF's own soft guidance for a single dataset repo).

    HF_TOKENS (optional): comma-separated tokens, SAME ORDER and SAME COUNT as HF_REPOS, one per
    repo -- needed when the repos in the pool live under different HF accounts (one token can't
    read/write an account it has no access to). Omit it and every repo uses HF_TOKEN, as before
    (fine when all repos are on one account). Given but mismatched in count: BLOCKED, rather than
    silently pairing the wrong token with the wrong repo.

    When every repo in HF_REPOS is full, this exits with BLOCKED and tells you to add a new
    one -- it will never silently keep writing to an over-full repo.

    Falls back to the single HF_REPO (+ optional HF_PREV_REPOS) variables, unchanged, when
    HF_REPOS isn't set at all -- existing single-repo setups need no changes.

    Returns (active_repo, prev_repos, repo_tokens): repo_tokens maps every repo name (active and
    prev) to the token to use for IT specifically; pass it on to load_prev_states and look up the
    active repo's own token in it rather than assuming default_token applies to every repo.
    """
    repos_csv = os.environ.get("HF_REPOS", "").strip()
    if not repos_csv:
        return os.environ.get("HF_REPO", ""), None, {}  # None => load_prev_states falls back to HF_PREV_REPOS itself
    from .hf_state import pick_active_repo, PoolFullError
    repos = [r.strip() for r in repos_csv.split(",") if r.strip()]
    tokens_csv = os.environ.get("HF_TOKENS", "").strip()
    if tokens_csv:
        tokens_list = [t.strip() for t in tokens_csv.split(",")]
        if len(tokens_list) != len(repos):
            sys.exit(f"BLOCKED: HF_TOKENS has {len(tokens_list)} token(s) but HF_REPOS has {len(repos)} "
                      f"repo(s) -- they must match 1:1, in the same order.")
        repo_tokens = dict(zip(repos, tokens_list))
    else:
        repo_tokens = {r: default_token for r in repos}
    max_bytes = int(float(os.environ.get("HF_REPO_MAX_GB", "300")) * 1024 ** 3)
    try:
        active, prev = pick_active_repo(repos, repo_tokens, max_bytes)
    except PoolFullError as e:
        sys.exit(f"BLOCKED: {e}")
    manual_prev = [r.strip() for r in os.environ.get("HF_PREV_REPOS", "").split(",") if r.strip()]
    prev += [r for r in manual_prev if r not in prev and r != active]
    for r in manual_prev:
        repo_tokens.setdefault(r, default_token)
    print(f"HF storage: writing to {active} ({len(prev)} other repo(s) in HF_REPOS kept read-only)", file=sys.stderr)
    return active, prev, repo_tokens


def _write(out, name, obj):
    with open(os.path.join(out, name), "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=1)


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--mode", choices=["discover", "dry-run", "convert", "sync-d1", "merge-shards", "restore-manifest"], default="discover")
    ap.add_argument("--kind", choices=["all", "movie", "series"], default="all")
    ap.add_argument("--catalog-url", default=os.environ.get("SWAMEDIA_CATALOG_URL") or None, help="Exom catalog URL; SwaMedia discovery is disabled")
    ap.add_argument("--sources", choices=["exom", "jambo", "all"], default="exom", help="Discovery source; existing workflows retain Exom")
    ap.add_argument("--only-item-id")
    ap.add_argument("--max-files", type=int, default=5)
    ap.add_argument("--approvals", help="local approved_items.json (else read from private HF dataset)")
    ap.add_argument("--auto-approve", action="store_true", help="approve every source_regular item not matching --blocklist (policy exclusions still win)")
    ap.add_argument("--blocklist", default="blocklist.txt")
    ap.add_argument("--shard", help="I/N: parallel worker I of N (only items with id %% N == I; writes only its own state file)")
    ap.add_argument("--batch-size", type=int, default=1, help="files per HF commit")
    ap.add_argument("--manual-retry", action="store_true")
    ap.add_argument("--out", default="out")
    ap.add_argument("--workdir", default="work")
    ap.add_argument("--budget-minutes", type=int, default=310)
    a = ap.parse_args(argv)
    os.makedirs(a.out, exist_ok=True)
    if a.mode == "restore-manifest":
        from .hf_state import HFStore
        # Explicit target: do not let pool rotation write into a different dataset.
        target = os.environ["HF_REPO"]
        token = os.environ.get("HF_TOKEN", "")
        if os.environ.get("HF_TOKENS", "").strip():
            repos = [v.strip() for v in os.environ.get("HF_REPOS", "").split(",") if v.strip()]
            tokens = [v.strip() for v in os.environ["HF_TOKENS"].split(",")]
            if len(repos) != len(tokens) or target not in repos:
                sys.exit("BLOCKED: target must exist in matching HF_REPOS/HF_TOKENS")
            token = tokens[repos.index(target)]
        if not token:
            sys.exit("BLOCKED: Hugging Face token missing for target")
        store = HFStore(target, token)
        result = pipeline.restore_manifest(store)
        _write(a.out, "restore_manifest_report.json", result)
        print(json.dumps(result))
        return
    kinds = ("movie", "series") if a.kind == "all" else (a.kind,)
    records, decisions, stats, warnings, conflicts = pipeline.discover(_fetch_page, PageCache(os.path.join(a.workdir, "pages")), kinds, catalog_url=a.catalog_url, sources=a.sources,
        jambo_client=__import__("swamedia.jambo", fromlist=["JamboClient"]).JamboClient(cache_dir=os.path.join(a.workdir, "jambo")) if a.sources in {"jambo", "all"} else None)
    report = pipeline.discovery_report(records, decisions, stats, warnings, conflicts)
    _write(a.out, "discovery_report.json", report)
    _write(a.out, "review_manifest.json", pipeline.review_manifest(records, decisions, conflicts))
    summary = [f"mode={a.mode}", f"records={report['distinct_records']}", f"status={report['status_counts']}"] + warnings
    auto = None
    if a.auto_approve:
        auto, skipped = auto_approvals(records, load_blocklist(a.blocklist))
        summary.append(f"auto-approve: approved={len(auto['items'])} blocklist_skipped={skipped}")
    hf_token = os.environ.get("HF_TOKEN", "")
    if a.mode == "sync-d1":
        from . import d1
        from .hf_state import HFStore
        active_repo, prev_repos, repo_tokens = resolve_hf_repos(hf_token)
        store = HFStore(active_repo, repo_tokens.get(active_repo, hf_token))  # enforces PRIVATE
        approvals = auto if auto is not None else (json.load(open(a.approvals, encoding="utf-8")) if a.approvals else store.load_json("approved_items.json", {"items": []}))
        approved, _ = policy.approved_ids(records, approvals)
        tasks = pipeline.load_state(store)[0]["tasks"]
        pipeline.inherit_ready(tasks, load_prev_states(HFStore, hf_token, repos=prev_repos, repo_tokens=repo_tokens))
        # Also refresh the HF-hosted catalog JSON here, not just D1: the content-api Worker can
        # read manifest/serving.json straight from HF (cheap, cacheable) instead of querying D1
        # on every request, which is what was burning through the D1 daily quota. D1 stays the
        # system of record for the admin/import tooling; HF becomes the read path the app uses.
        store.commit([], {pipeline.SERVING_PATH: pipeline.build_serving(records, approved, tasks, store.load_json(pipeline.SERVING_PATH, {"items": {}}))},
                     "swamedia: refresh serving.json (sync-d1)")
        stmts = d1.build_statements(records, decisions, approved, tasks, store.repo)
        d1.write_sql_file(stmts, os.path.join(a.workdir, "d1_sync.sql"))  # local only, contains links: NOT uploaded as artifact
        failures = []
        n = d1.sync(d1.D1Client(os.environ["CF_ACCOUNT_ID"], os.environ["D1_DATABASE_ID"], os.environ["CF_API_TOKEN"]), stmts, failures=failures)
        summary.append(f"d1 statements={n} approved={len(approved)} media_rows={len(tasks)} failed={len(failures)}")
        summary += [f"d1 FAILED {lab}: {why}" for lab, why in failures[:50]]
        if failures:
            open(os.path.join(a.out, "summary.md"), "w").write("\n".join(f"- {x}" for x in summary) + "\n")
            print("\n".join(summary))
            sys.exit(1)
    elif a.mode == "merge-shards":
        from .hf_state import HFStore
        active_repo, prev_repos, repo_tokens = resolve_hf_repos(hf_token)
        store = HFStore(active_repo, repo_tokens.get(active_repo, hf_token))
        approvals = auto if auto is not None else (json.load(open(a.approvals, encoding="utf-8")) if a.approvals else None)
        summary.append(f"merge-shards: {pipeline.merge_shards(store, records, approvals, load_prev_states(HFStore, hf_token, repos=prev_repos, repo_tokens=repo_tokens))}")
    elif a.mode != "discover":
        approvals = auto if auto is not None else (json.load(open(a.approvals, encoding="utf-8")) if a.approvals else None)
        drive = _drive_client() if os.environ.get("GDRIVE_SERVICE_ACCOUNT_JSON") else None
        if drive is None and any(r.kind in {"file", "folder"} for rec in records.values() for r in pipeline.extract_sources(rec)[0]):
            sys.exit("BLOCKED: GDRIVE_SERVICE_ACCOUNT_JSON missing for Drive sources")
        original_details = _make_fetch_details(os.path.join(a.workdir, "details"))
        fetch_details = lambda rid: {} if records.get(str(rid), {}).get("source_provider") in {"exom_catalog", "jambo"} else original_details(rid)
        if a.mode == "dry-run":
            if approvals is None:
                sys.exit("dry-run needs --approvals approved_items.json")
            ok, problems = policy.approved_ids(records, approvals)
            plans = [pipeline.plan_item(i, records[i], drive, fetch_details=fetch_details) for i in sorted(ok)
                     if not a.only_item_id or i == a.only_item_id][: a.max_files if a.only_item_id is None else None]
            c = Counter(t["status"] for p in plans for t in p["tasks"])
            _write(a.out, "dry_run_report.json", {"items": len(plans), "task_status": dict(c), "approval_problems": problems,
                   "conflicts": [x for p in plans for x in p["conflicts"]],
                   "issues": Counter(i["type"] for p in plans for i in p["issues"])})
            summary.append(f"dry-run items={len(plans)} tasks={dict(c)}")
        else:
            from .hf_state import HFStore
            active_repo, prev_repos, repo_tokens = resolve_hf_repos(hf_token)
            store = HFStore(active_repo, repo_tokens.get(active_repo, hf_token))
            shard = None
            if a.shard:
                try:
                    si, sn = (int(x) for x in a.shard.split("/"))
                    assert sn >= 1 and 0 <= si < sn
                except Exception:
                    sys.exit("BLOCKED: --shard must look like I/N with 0 <= I < N")
                shard = (si, sn)
            rep = pipeline.run_convert(store, drive, records, approvals, os.path.join(a.workdir, "tmp"), kind=a.kind,
                                       only_item_id=a.only_item_id, max_files=a.max_files, manual_retry=a.manual_retry,
                                       enabled=os.environ.get("ENABLE_CONVERSION", "").lower() == "true",
                                       budget_seconds=a.budget_minutes * 60, batch_size=a.batch_size, shard=shard,
                                       prev_states=load_prev_states(HFStore, hf_token, repos=prev_repos, repo_tokens=repo_tokens),
                                       fetch_details=fetch_details)
            _write(a.out, "convert_report.json", rep)
            summary.append(f"convert: {rep}")
    open(os.path.join(a.out, "summary.md"), "w").write("\n".join(f"- {s}" for s in summary) + "\n")
    print("\n".join(summary))


if __name__ == "__main__":
    main()

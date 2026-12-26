"""Orchestration: discover -> dry-run -> convert (private HF, resume, fail-closed)."""
from __future__ import annotations
import json, os, shutil, time, zlib
from collections import Counter

from . import policy, state as st
from .collector import crawl_kind, extract_sources, folder_conflicts, extract_episode_entries
from .converter import convert, ConvertError
from .drive import DriveError, DriveFile, DriveRef, walk_folder
from .media import direct_file, download_mp4, download_media, cleanup_media
from .naming import normalize_dj, parse_episode, sort_key, find_conflicts, EpisodeInfo

STATE_PATH, SERVING_PATH, PURGE_PATH = "state/tasks.json", "manifest/serving.json", "reports/purge_report.json"
SHARD_DIR = "state/shards"


# ---------- parallel shards ----------
def shard_of(item_id, n: int) -> int:
    """Every task of one item belongs to exactly one shard (disjoint work => no state conflicts)."""
    s = str(item_id)
    return (int(s) if s.isdigit() else zlib.crc32(s.encode())) % n


def shard_path(i: int, n: int) -> str:
    return f"{SHARD_DIR}/{i}-of-{n}.json"


def load_state(store):
    """tasks.json overlaid with any leftover shard files. Returns (state, shard_paths_to_delete_on_next_commit)."""
    state = store.load_json(STATE_PATH, {"tasks": {}})
    paths = list(store.list_files(SHARD_DIR)) if hasattr(store, "list_files") else []
    for p in paths:
        state["tasks"].update(store.load_json(p, {"tasks": {}}).get("tasks", {}))
    return state, paths


def inherit_ready(tasks: dict, prev_states) -> int:
    """prev_states: [(repo, tasks_dict)] of earlier (full) datasets. Their ready videos are adopted as-is
    (task['repo'] says where the file lives), so they are never converted again. Newest repo wins."""
    n = 0
    for repo, ptasks in prev_states:
        for k, t in ptasks.items():
            if t.get("status") == "uploaded" and t.get("ready") and not (tasks.get(k) or {}).get("ready"):
                tasks[k] = {**t, "repo": t.get("repo") or repo}
                n += 1
    return n


def merge_shards(store, records, approvals, prev_states=()):
    """Fold all shard files into tasks.json + serving manifest in ONE commit (also deletes the shard files)."""
    store.ensure_private()
    approved, _ = policy.approved_ids(records, store.load_json("approved_items.json", {"items": []}) if approvals is None else approvals)
    state, paths = load_state(store)
    if not paths:
        return {"merged_shards": 0}
    tasks = state["tasks"]
    inherit_ready(tasks, prev_states)
    store.commit([], {STATE_PATH: state, SERVING_PATH: build_serving(records, approved, tasks, store.load_json(SERVING_PATH, {"items": {}})),
                      PURGE_PATH: purge_report(records, tasks)}, f"swamedia: merge {len(paths)} shard(s)", deletes=paths)
    c = Counter(t["status"] for t in tasks.values())
    return {"merged_shards": len(paths), "task_counts": dict(c), "ready": sum(1 for t in tasks.values() if t.get("ready"))}


# ---------- discovery ----------
def discover(fetch_page, cache=None, kinds=("movie", "series"), catalog_url=None, sources="exom", jambo_client=None):
    # Exom is the only discovery source; never crawl the old SwaMedia API.
    from .collector import CATALOG_URL, fetch_catalog, catalog_records
    records, stats, warnings = {}, [], []
    if sources in {"exom", "all"}:
        records, s, warnings = catalog_records(fetch_catalog(catalog_url or CATALOG_URL), kinds)
        stats.append(s)
    if sources in {"jambo", "all"}:
        from .jambo import collect
        extra, extra_stats, errors = collect(jambo_client, kinds)
        records.update(extra)
        stats.extend(extra_stats)
        warnings.extend("JAMBO " + json.dumps(e, ensure_ascii=False) for e in errors)
    decisions = {rid: policy.classify(rec) for rid, rec in records.items()}
    conflicts = folder_conflicts({i: records[i] for i, d in decisions.items() if d.status != "excluded"})
    return records, decisions, stats, warnings, conflicts


def review_manifest(records, decisions, conflicts):
    conflicted = {i for c in conflicts for i in c["item_ids"]}
    items = []
    for rid, d in sorted(decisions.items(), key=lambda x: int(x[0]) if x[0].isdigit() else 0):
        if d.status != "source_regular":
            continue
        rec = records[rid]
        refs, unsupported = extract_sources(rec)
        items.append({"id": rid, "title": rec.get("title"), "dj": normalize_dj(rec.get("dj_dubber", "")),
                      "dj_raw": rec.get("dj_dubber"), "type": rec.get("type"), "age_rating": rec.get("age_rating"),
                      "status": "source_regular", "content_verified": False,
                      "source_version": policy.source_version(rec),
                      "drive_folders": sum(r.kind == "folder" for r in refs), "drive_files": sum(r.kind == "file" for r in refs),
                      "direct_sources": {k: sum(r.kind == k for r in refs) for k in ("mp4", "avi", "hls")},
                      "unsupported_sources": len(unsupported), "folder_conflict": rid in conflicted,
                      "approve": False})  # owner flips to true, then exports approved_items.json
    return {"note": "source_regular != content_verified. Owner must approve item IDs/folder mappings.", "items": items}


def discovery_report(records, decisions, stats, warnings, conflicts):
    c = Counter(d.status for d in decisions.values())
    return {"api": stats, "distinct_records": len(records), "status_counts": dict(c),
            "exclusion_reasons": dict(Counter(r for d in decisions.values() if d.status == "excluded" for r in d.reasons)),
            "review_reasons": dict(Counter(r for d in decisions.values() if d.status == "needs_review" for r in d.reasons)),
            "folder_conflicts": len(conflicts), "warnings": warnings,
            "claim": "collected list records only; nothing downloaded, converted or verified"}


# ---------- planning ----------
def episode_info_from_entry(entry) -> EpisodeInfo:
    """Authoritative season/episode/part straight from action=details -- never a filename
    guess. Only falls back to parsing the entry's own title text (e.g. "Part 2") when the
    API gave no ep_num at all."""
    season = entry.get("season")
    ep_num = entry.get("ep_num")
    try:
        ep_num = int(ep_num) if ep_num is not None else None
    except (TypeError, ValueError):
        ep_num = None
    if ep_num is not None:
        return EpisodeInfo(season=season, episode=ep_num, part=None, status="ok")
    parsed = parse_episode(entry.get("title") or "")
    if parsed.status == "ok" and (parsed.episode is not None or parsed.part is not None):
        if parsed.season is None:
            parsed.season = season
        return parsed
    return EpisodeInfo(status="needs_review", reason="details_entry_missing_number")


def resolve_episode_file(entry, drive):
    """Resolve ONE action=details episode/part entry's own link(s) to a single DriveFile.
    Mirrors the file/folder handling in resolve_files() below, scoped to one episode."""
    issues = []
    for ref in entry["refs"]:
        try:
            if ref.kind in {"mp4", "avi", "hls"}:
                return direct_file(ref), issues
            if ref.kind == "file":
                m = drive.get_meta(ref.id, ref.resource_key)
                if m.get("mimeType") == "application/vnd.google-apps.folder":
                    ref = DriveRef("folder", ref.id, ref.resource_key)
                else:
                    from .drive import is_media_candidate
                    if not is_media_candidate(m.get("name", ""), m.get("mimeType", "")):
                        continue
                    f = DriveFile(m["id"], m["name"], m["mimeType"], int(m["size"]) if m.get("size") else None,
                                  m.get("modifiedTime", ""), m.get("md5Checksum"), m.get("resourceKey"), ())
                    if policy.has_adult_marker(f.name):
                        f.status, f.reason = "excluded", "adult_marker_in_name_or_path"
                    return f, issues
            fs, iss = walk_folder(ref, drive.list_page)
            issues += iss
            cand = [f for f in fs if f.status != "excluded"]
            if len(cand) == 1:
                return cand[0], issues
            if len(cand) > 1:
                issues.append({"type": "episode_ref_multi_file_folder", "ref": ref.id,
                               "detail": f"{len(cand)} files; expected exactly one per episode/part entry"})
        except DriveError as e:
            issues.append({"type": e.kind, "ref": ref.id, "detail": str(e)})
    return None, issues


def resolve_exom_episodes(rec, drive):
    """Use each catalog episode's own source and explicit numbers, not playlist names."""
    from .collector import _refs_from_record_fields
    import re

    def number(value, minimum):
        if isinstance(value, bool) or not isinstance(value, (int, str)):
            return None
        if isinstance(value, str) and not re.fullmatch(r"[0-9]+", value.strip()):
            return None
        value = int(value)
        return value if value >= minimum else None

    files, issues, overrides = {}, [], {}
    for index, episode in enumerate(rec["episodes"]):
        if not isinstance(episode, dict):
            issues.append({"type": "invalid_catalog_episode", "index": index})
            continue
        refs, unsupported = _refs_from_record_fields(episode, ("videoUrl", "streamUrl"))
        issues += [{"type": "unsupported_source", **u} for u in unsupported]
        if not refs:
            issues.append({"type": "catalog_episode_missing_source", "index": index})
            continue
        f, iss = resolve_episode_file({"refs": refs}, drive)
        issues += iss
        if f is None:
            continue
        season = number(episode.get("seasonNumber"), 0)
        ep = number(episode.get("episodeNumber"), 1)
        info = EpisodeInfo(season=season, episode=ep)
        if season is None or ep is None:
            info.status, info.reason = "needs_review", "catalog_episode_missing_or_invalid_number"
        if f.id in overrides and overrides[f.id] != info:
            info = EpisodeInfo(status="needs_review", reason="catalog_source_multiple_episode_numbers")
        files.setdefault(f.id, f)
        overrides[f.id] = info
    return list(files.values()), issues, overrides


def resolve_files(rec, drive, *, item_id=None, fetch_details=None):
    """Return (files, issues, ep_overrides) for an item: folders recursed, single files via
    metadata, PLUS (when fetch_details is given) every episode/part it exposes.

    fetch_details accepts two shapes:
      - a callable(item_id) -> action=details JSON (the original shape; entries come from
        extract_episode_entries() with season/ep_num/refs/unsupported).
      - a list already parsed by swamedia.episodes.parse_detail_page() -- each entry is
        {episode, file_id, resource_key, locked}, one per episode card on the series'
        details.php page. A locked=True entry has no public Drive link (a VIP/premium card):
        its lock is never bypassed, it's only reported via a "locked_episode" issue so review
        knows that episode is missing on purpose, not by a bug.

    ep_overrides: {file_id: EpisodeInfo} built straight from this data -- these files skip
    filename-guessing entirely in plan_item(). Series with real season/episode breakdowns,
    and multi-part movies (type="movie" but several Drive files), are both covered this way;
    an item with nothing usable in either source simply falls through to the original
    behaviour (its get_movies.php video_url/download_url, exactly as before).
    """
    if rec.get("source_provider") == "jambo":
        from .jambo import resolve_files as resolve_jambo_files
        return resolve_jambo_files(rec)
    # Explicit EXOM episodes are authoritative. Do not add the parent stream as
    # another unnumbered task, or call the retired details API for this record.
    if (rec.get("source_provider") == "exom_catalog" and rec.get("type") == "series"
            and isinstance(rec.get("episodes"), list) and rec["episodes"]):
        return resolve_exom_episodes(rec, drive)
    ep_overrides: dict = {}
    files, issues = {}, []
    if fetch_details is not None and item_id is not None:
        if callable(fetch_details):
            try:
                details = fetch_details(item_id)
            except Exception as e:
                details = None
                issues.append({"type": "details_fetch_failed", "item_id": str(item_id), "detail": str(e)})
            for entry in (extract_episode_entries(details) if details else []):
                issues += [{"type": "unsupported_source", **u} for u in entry["unsupported"]]
                f, iss = resolve_episode_file(entry, drive)
                issues += iss
                if f is None:
                    continue
                files.setdefault(f.id, f)
                ep_overrides[f.id] = episode_info_from_entry(entry)
        else:
            for entry in fetch_details:
                if not entry.get("file_id"):
                    issues.append({"type": "locked_episode", "episode": entry.get("episode")})
                    continue
                if entry.get("locked"):
                    # Gateway sasa ndiyo inayoamua ruhusa; hatuzuii tena hapa -- tunaiweka tu
                    # kama issue ya taarifa ili review ijue ilikuwa locked kwenye chanzo.
                    issues.append({"type": "locked_episode_included", "episode": entry.get("episode")})
                try:
                    m = drive.get_meta(entry["file_id"], entry.get("resource_key"))
                except DriveError as e:
                    issues.append({"type": e.kind, "ref": entry["file_id"], "detail": str(e)})
                    continue
                from .drive import is_media_candidate
                if not is_media_candidate(m.get("name", ""), m.get("mimeType", "")):
                    continue
                f = DriveFile(m["id"], m["name"], m["mimeType"], int(m["size"]) if m.get("size") else None,
                              m.get("modifiedTime", ""), m.get("md5Checksum"), m.get("resourceKey"), ())
                if policy.has_adult_marker(f.name):
                    f.status, f.reason = "excluded", "adult_marker_in_name_or_path"
                files.setdefault(f.id, f)
                ep_overrides[f.id] = EpisodeInfo(season=None, episode=entry.get("episode"), part=None, status="ok")
    refs, unsupported = extract_sources(rec)
    issues += [{"type": "unsupported_source", **u} for u in unsupported]
    for ref in refs:
        try:
            if ref.kind in {"mp4", "avi", "hls"}:
                files.setdefault(ref.id, direct_file(ref))
                continue
            if ref.kind == "file":
                m = drive.get_meta(ref.id, ref.resource_key)
                if m.get("mimeType") == "application/vnd.google-apps.folder":
                    ref = DriveRef("folder", ref.id, ref.resource_key)
                else:
                    from .drive import is_media_candidate
                    if is_media_candidate(m.get("name", ""), m.get("mimeType", "")):
                        f = DriveFile(m["id"], m["name"], m["mimeType"], int(m["size"]) if m.get("size") else None,
                                      m.get("modifiedTime", ""), m.get("md5Checksum"), m.get("resourceKey"), ())
                        if policy.has_adult_marker(f.name):
                            f.status, f.reason = "excluded", "adult_marker_in_name_or_path"
                        files.setdefault(f.id, f)
                    continue
            fs, iss = walk_folder(ref, drive.list_page)
            for f in fs:
                files.setdefault(f.id, f)
            issues += iss
        except DriveError as e:
            issues.append({"type": e.kind, "ref": ref.id, "detail": str(e)})
    return list(files.values()), issues, ep_overrides


def plan_item(item_id, rec, drive, fetch_details=None):
    files, issues, ep_overrides = resolve_files(rec, drive, item_id=item_id, fetch_details=fetch_details)
    eps = [{"file_id": f.id, "episode": ep_overrides.get(f.id) or parse_episode(f.name)} for f in files]
    conflicts = find_conflicts(eps)
    conflicted = {fid for c in conflicts for fid in c["file_ids"]}
    single_movie = (rec.get("type") == "movie" and len([f for f in files if f.status == "candidate"]) == 1
                    and not ep_overrides)
    tasks = []
    for f, e in sorted(zip(files, [x["episode"] for x in eps]), key=lambda p: sort_key(p[1], p[0].name)):
        if f.status == "excluded":
            status = "excluded"
        elif e.status != "ok" and not (single_movie and e.reason == "no_explicit_number"):
            status = "needs_review"
        elif f.id in conflicted:
            status, e.reason = "needs_review", "duplicate_episode_number"
        else:
            status = "approved"
        tasks.append(st.new_task(item_id, f, e, status, st.resume_key(item_id, f.id, f.source_version)))
        if getattr(f, "source_url", None):
            tasks[-1].update(source_kind=getattr(f, "source_kind", "mp4"), source_url=f.source_url)
        if f.status == "excluded":
            tasks[-1]["review_reason"] = f.reason
    return {"item_id": item_id, "tasks": tasks, "conflicts": conflicts, "issues": issues}


# ---------- serving manifest (opaque; no HF/Drive URLs) ----------
def build_serving(records, approvals_ok, tasks, previous=None):
    """Retain published media and recover uploaded legacy tasks without rediscovery.

    Unknown Exom tasks still require current review. Numeric legacy IDs were
    previously uploaded; recovering them never fetches the retired SwaMedia API.
    Explicit exclusions and blocked tasks always override retention.
    """
    from copy import deepcopy
    from pathlib import PurePosixPath
    items = deepcopy((previous or {}).get("items", {}))
    excluded = {rid for rid, rec in records.items() if policy.classify(rec).status == "excluded"}
    for rid in excluded:
        items.pop(rid, None)
    for t in tasks.values():
        rid = str(t["item_id"])
        media_id = st.media_id(t["key"])
        if t.get("blocked") or not t.get("ready"):
            if rid in items:
                items[rid]["episodes"] = [e for e in items[rid]["episodes"] if e["media_id"] != media_id]
            continue
        if rid in excluded:
            continue
        rec = records.get(rid)
        if rec is not None and rid not in approvals_ok:
            continue
        if rec is None and not rid.isdigit():
            continue
        path = t.get("path", "")
        if not path or ".." in PurePosixPath(path).parts or not path.startswith(f"videos/swamedia/{rid}/"):
            continue
        if rec is None and t.get("status") != "uploaded":
            continue
        if rec is None:
            # Use the actual uploaded filename, never fabricated catalog metadata.
            rec = {"title": PurePosixPath(t.get("original_name") or path).stem,
                   "type": "series" if t.get("episode") is not None else "movie"}
        it = items.setdefault(rid, {"title": rec.get("title"), "dj": normalize_dj(rec.get("dj_dubber", "")),
                                    "type": rec.get("type"), **({"source": "JAMBO MOVIES"} if rec.get("source_provider") == "jambo" else {}), "episodes": []})
        episode = {"media_id": media_id, "season": t.get("season"), "episode": t.get("episode"),
                   "part": t.get("part"), "path": path,
                   **({"repo": t["repo"]} if t.get("repo") else {})}
        it["episodes"] = [e for e in it["episodes"] if e["media_id"] != media_id]
        it["episodes"].append(episode)
    items = {rid: it for rid, it in items.items() if it.get("episodes")}
    for it in items.values():
        it["episodes"].sort(key=lambda e: (e.get("season") or 0, e.get("episode") if e.get("episode") is not None else 10**9, e.get("part") or 0))
    return {"schema": 1, "items": items}


def restore_manifest(store):
    """Repair the existing dataset only; no discovery, D1 writes, or conversions."""
    store.ensure_private()
    state, _ = load_state(store)
    tasks = state["tasks"]
    for t in tasks.values():
        if t.get("ready") and t.get("status") == "uploaded" and not t.get("repo"):
            t["repo"] = store.repo
    previous = store.load_json(SERVING_PATH, {"schema": 1, "items": {}})
    manifest = build_serving({}, set(), tasks, previous)
    store.commit([], {SERVING_PATH: manifest}, "swamedia: restore uploaded tasks in serving manifest")
    return {"items": len(manifest["items"]),
            "episodes": sum(len(it["episodes"]) for it in manifest["items"].values())}


def purge_report(records, tasks):
    """Excluded items whose MP4s may already exist; we never delete silently."""
    rows = [t["path"] for t in tasks.values() if t["status"] == "uploaded" and t["item_id"] in records
            and policy.classify(records[t["item_id"]]).status == "excluded"]
    return {"needs_separate_deletion_approval": rows}


# ---------- convert ----------
def run_convert(store, drive, records, approvals, workdir, *, kind="all", only_item_id=None, max_files=5,
                batch_size=1, budget_seconds=340 * 60 - 1800, manual_retry=False, enabled=False, now_fn=st.now_utc,
                shard=None, prev_states=(), fetch_details=None):
    """Returns a sanitized report dict. Never downloads/uploads unless enabled AND approved."""
    rep = {"processed": 0, "uploaded": 0, "ready": 0, "failed": 0, "blocked": 0, "pending": 0, "problems": []}
    if not enabled:
        rep["problems"].append("ENABLE_CONVERSION is not true; nothing was downloaded/uploaded")
        return rep
    store.ensure_private()
    approved, problems = policy.approved_ids(records, store.load_json("approved_items.json", {"items": []}) if approvals is None else approvals)
    rep["problems"] += [f"approval {i}: {why}" for i, why in problems]
    pending_deletes = []
    if shard:  # parallel mode: read-only base + this shard's own file; writes ONLY the shard file
        si, sn = shard
        spath = shard_path(si, sn)
        state = store.load_json(STATE_PATH, {"tasks": {}})
        state["tasks"].update(store.load_json(spath, {"tasks": {}}).get("tasks", {}))
    else:
        state, pending_deletes = load_state(store)
    tasks = state["tasks"]
    rep["inherited"] = inherit_ready(tasks, prev_states)

    def mine(item_id):
        return not shard or shard_of(item_id, shard[1]) == shard[0]

    def payload():
        if shard:
            return {spath: {"shard": list(shard), "tasks": {k: v for k, v in tasks.items() if mine(v["item_id"])}}}
        return {STATE_PATH: state, SERVING_PATH: build_serving(records, approved, tasks, store.load_json(SERVING_PATH, {"items": {}})), PURGE_PATH: purge_report(records, tasks)}

    started = time.time()
    # Priorities: items that already have ready media come first (so new episodes of live series are found and
    # converted soon); other items are planned only until enough work is found for this run.
    ready_items = {t["item_id"] for t in tasks.values() if t.get("ready")}
    order = sorted(approved, key=lambda r: (0 if r in ready_items else 1, int(r) if str(r).isdigit() else 0, str(r)))
    found = 0
    for rid in order:
        rec = records[rid]
        if not mine(rid):
            continue
        if (kind != "all" and rec.get("type") != kind) or (only_item_id and rid != str(only_item_id)):
            continue
        if not only_item_id and rid not in ready_items and found >= max_files:
            break  # enough convertible work found; skip planning the rest (saves Drive calls and time)
        if time.time() - started > budget_seconds * 0.4:
            rep["problems"].append("planning stopped early (time budget); remaining items planned next run")
            break
        plan = plan_item(rid, rec, drive, fetch_details=fetch_details)
        rep["problems"] += [f"item {rid}: {i['type']}" for i in plan["issues"] if i["type"] in {"permission", "quota", "unsupported_source"}]
        for t in plan["tasks"]:
            existing = tasks.get(t["key"])
            # Repair only the old EXOM playlist-name review failure. Preserve
            # uploaded progress, permission blocks and failed-task cooldowns.
            if (rec.get("source_provider") == "exom_catalog" and rec.get("type") == "series"
                    and t["status"] == "approved" and t.get("episode") is not None
                    and existing and existing.get("status") == "needs_review"
                    and existing.get("review_reason") == "no_explicit_number"):
                existing = {**existing, "status": "approved"}
            tasks[t["key"]] = st.merge_task(existing, t)
            tk = tasks[t["key"]]
            if st.eligible(tk, now_fn()) and not (tk["status"] == "uploaded" and tk.get("ready")):
                found += 1
    if manual_retry:
        for t in tasks.values():
            if t["status"] == "failed":
                st.manual_retry(t)
    todo = [t for t in tasks.values() if mine(t["item_id"]) and t["item_id"] in approved and st.eligible(t, now_fn())
            and (kind == "all" or records[t["item_id"]].get("type") == kind)
            and (not only_item_id or t["item_id"] == str(only_item_id)) and not (t["status"] == "uploaded" and t["ready"])]
    todo.sort(key=lambda t: 0 if t["item_id"] in ready_items else 1)  # stable: keeps file order inside each group
    os.makedirs(workdir, exist_ok=True)
    batch = []  # (task, local_mp4)

    def flush():
        if not batch:
            return
        try:
            nonlocal pending_deletes
            for t, _ in batch:
                t["status"] = "uploaded"  # provisional; rolled back below if commit fails
                t["repo"] = store.repo  # record WHERE it actually landed -- never rely on a
                                         # possibly-different "active" repo read later at sync-d1 time
                if shard:
                    t["ready"] = True  # commit is atomic (video + shard state), so ready is true iff it succeeds
            store.commit([(p, t["path"]) for t, p in batch], payload(), f"swamedia: {len(batch)} file(s)", deletes=pending_deletes)
            pending_deletes = []
            for t, p in batch:
                if not shard:
                    t["ready"] = store.verify_remote(t["path"], os.path.getsize(p))
                rep["uploaded"] += 1; rep["ready"] += int(t["ready"])
                t["attempts"], t["reason"] = 0, None
                os.remove(p)  # clean output only AFTER upload verified
            if not shard:
                store.commit([], {STATE_PATH: state, SERVING_PATH: build_serving(records, approved, tasks, store.load_json(SERVING_PATH, {"items": {}}))}, "swamedia: mark ready")
        except Exception as e:  # upload failure != Drive failure
            for t, _ in batch:
                st.mark_failed(t, f"upload: {type(e).__name__}", "network", now_fn(), stage="upload")
                rep["failed"] += 1
        batch.clear()

    for t in todo[:max_files]:
        if time.time() - started > budget_seconds:
            break
        src, dst = os.path.join(workdir, f"{t['file_id']}.src"), os.path.join(workdir, f"{t['file_id']}.mp4")
        try:
            t["status"] = "downloading"
            if t.get("source_kind") in {"mp4", "avi", "hls"}:
                if t["source_kind"] == "mp4":
                    download_mp4(t["source_url"], src)
                else:
                    download_media(t["source_url"], src, t["source_kind"])  # direct HTTPS source (not Google Drive)
            else:
                f = DriveFile(t["file_id"], t["original_name"], "", None, t["modified"], t["md5"], None, tuple(t["folder_trail"]))
                meta = drive.get_meta(t["file_id"]) if hasattr(drive, "get_meta") else {}
                f.size = int(meta["size"]) if meta.get("size") else None
                f.resource_key = meta.get("resourceKey")
                drive.download(f, src)
            info = convert(src, dst)
            t.update(status="converted", info=info)
            rep["processed"] += 1
            batch.append((t, dst))
            if len(batch) >= batch_size:
                flush()
        except DriveError as e:
            st.mark_failed(t, e.kind, "permission" if e.kind == "permission" else "other", now_fn())
            rep["failed"] += 1
        except ConvertError as e:
            st.mark_failed(t, "convert: " + str(e)[:120], "other", now_fn(), stage="convert"); rep["failed"] += 1
        finally:
            cleanup_media(src)
    flush()
    try:
        store.commit([], payload(), "swamedia: checkpoint", deletes=pending_deletes)
    except Exception as e:
        rep["problems"].append(f"checkpoint commit failed: {type(e).__name__}; pending tasks stay pending")
    pc = Counter(rep["problems"])
    rep["problems"] = [f"{k} (x{v})" if v > 1 else k for k, v in list(pc.items())[:100]]
    if len(pc) > 100:
        rep["problems"].append(f"... {len(pc) - 100} more distinct problems omitted")
    c = Counter(t["status"] for t in tasks.values())
    rep["blocked"] = sum(1 for t in tasks.values() if t.get("blocked"))
    rep["pending"] = c["approved"] + c["failed"] + c["downloading"] + c["converted"]
    rep["task_counts"] = dict(c)
    return rep

"""Orchestration: discover -> dry-run -> convert (private HF, resume, fail-closed)."""
from __future__ import annotations
import json, os, shutil, time, zlib
from collections import Counter

from . import policy, state as st
from .collector import crawl_kind, extract_sources, folder_conflicts, extract_episode_entries, normalize_record, build_catalog, access_denied
from .media import direct_file, download_mp4
from .converter import convert, ConvertError
from .drive import DriveError, DriveFile, DriveRef, walk_folder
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
    store.commit([], {STATE_PATH: state, "manifest/catalog.json": build_catalog(records), SERVING_PATH: build_serving(records, approved, tasks),
                      PURGE_PATH: purge_report(records, tasks)}, f"swamedia: merge {len(paths)} shard(s)", deletes=paths)
    c = Counter(t["status"] for t in tasks.values())
    return {"merged_shards": len(paths), "task_counts": dict(c), "ready": sum(1 for t in tasks.values() if t.get("ready"))}


# ---------- discovery ----------
def discover(fetch_page, cache=None, kinds=("movie", "series"), fetch_home=None, fetch_details=None):
    records, stats, warnings = {}, [], []
    for k in kinds:
        r, s, w = crawl_kind(k, fetch_page, cache)
        for rid, rec in r.items():
            if rid in records:
                warnings.append(f"id {rid} appears under both kinds; kept first")
                continue
            records[rid] = normalize_record(rec)
        stats.append(s); warnings += w
    if fetch_home:
        home = fetch_home()
        for section in ("bongo_movies", "bongo_series"):
            if ("series" if section == "bongo_series" else "movie") not in kinds:
                continue
            for rec in home.get(section) or []:
                if rec.get("id") in (None, ""):
                    continue
                rid = str(rec["id"])
                records[rid] = normalize_record({**rec, **records.get(rid, {}), "is_bongo": True})
    if fetch_details:
        for rid, rec in list(records.items()):
            try:
                data = fetch_details(rid)
                if not data or not data.get("success", True) or not isinstance(data.get("movie"), dict):
                    raise ValueError("Missing details")
                records[rid] = normalize_record({**rec, **data["movie"], "_details": data})
            except Exception:
                rec["_details_failed"] = True
                warnings.append(f"id {rid}: details unavailable; no single-source fallback")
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
    if entry.get("entry_kind") == "part" or (entry.get("title") or "").lower().startswith("part "):
        parsed = parse_episode(entry.get("title") or "")
        return EpisodeInfo(season=season, episode=None, part=parsed.part or ep_num, status="ok" if parsed.part or ep_num else "needs_review")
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
            if ref.kind == "mp4":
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
    an item falls back to single details fields only when both collections are empty.
    Unavailable or locked episodes never cause a fallback to the catalog link.
    """
    ep_overrides: dict = {}
    files, issues = {}, []
    details_source = rec.get("_details")
    if rec.get("_details_failed"):
        return [], [{"type": "details_unavailable"}], {}
    if details_source is not None or (fetch_details is not None and item_id is not None):
        if details_source is not None or callable(fetch_details):
            try:
                details = details_source if details_source is not None else fetch_details(item_id)
                if not details or not details.get("success", True) or not isinstance(details.get("movie"), dict):
                    raise ValueError("Missing details")
            except Exception:
                return [], [{"type": "details_unavailable"}], {}
            entries = extract_episode_entries(details)
            for entry in entries:
                issues += [{"type": "unsupported_source", **u} for u in entry["unsupported"]]
                if entry["locked"]:
                    issues.append({"type": "locked_episode", "episode": entry["ep_num"]})
                    continue
                f, iss = resolve_episode_file(entry, drive)
                issues += iss
                if f is None:
                    issues.append({"type": "episode_source_unavailable", "episode": entry["ep_num"]})
                    continue
                if f.id in files:
                    issues.append({"type": "shared_episode_source", "episode": entry["ep_num"]})
                    continue
                f.entry_metadata = {k: entry[k] for k in ("title", "season_label", "duration_min", "is_free", "sources")}
                files[f.id] = f
                ep_overrides[f.id] = episode_info_from_entry(entry)
            if entries:
                return list(files.values()), issues, ep_overrides
            # Both collections are empty: only the full details item's single source is authoritative.
            rec = details["movie"]
            if access_denied(rec.get("can_access")):
                return [], [{"type": "locked_episode"}], {}
        else:
            for entry in fetch_details:
                if entry.get("locked") or not entry.get("file_id"):
                    issues.append({"type": "locked_episode", "episode": entry.get("episode")})
                    continue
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
            if fetch_details:
                return list(files.values()), issues, ep_overrides
    if access_denied(rec.get("can_access")):
        return [], [{"type": "locked_episode"}], {}
    refs, unsupported = extract_sources(rec)
    issues += [{"type": "unsupported_source", **u} for u in unsupported]
    for ref in refs:
        try:
            if ref.kind == "mp4":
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
        tasks[-1].update(getattr(f, "entry_metadata", {}))
        if getattr(f, "source_url", None):
            tasks[-1].update(source_kind="mp4", source_url=f.source_url)
        if f.status == "excluded":
            tasks[-1]["review_reason"] = f.reason
    return {"item_id": item_id, "tasks": tasks, "conflicts": conflicts, "issues": issues}


# ---------- serving manifest (opaque; no HF/Drive URLs) ----------
def build_serving(records, approvals_ok, tasks):
    items = {}
    for t in tasks.values():
        rid = t["item_id"]
        if not t.get("ready") or rid not in approvals_ok or rid not in records:
            continue
        if policy.classify(records[rid]).status == "excluded" or access_denied(records[rid].get("can_access")) or records[rid].get("_details_failed"):
            continue  # exclusion beats everything
        rec = records[rid]
        it = items.setdefault(rid, {"title": rec.get("title"), "dj": normalize_dj(rec.get("dj_dubber", "")),
                                    "type": rec.get("type"), "episodes": []})
        it["episodes"].append({"media_id": st.media_id(t["key"]), "season": t["season"], "episode": t["episode"],
                               "part": t["part"], "path": t["path"],
                               **{k: t[k] for k in ("title", "season_label", "duration_min", "is_free") if k in t},
                               **({"repo": t["repo"]} if t.get("repo") else {})})  # path is SERVER-SIDE only
    for it in items.values():
        it["episodes"].sort(key=lambda e: (e["season"] or 0, e["episode"] if e["episode"] is not None else 10**9, e["part"] or 0))
    return {"schema": 1, "items": items}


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
        return {STATE_PATH: state, "manifest/catalog.json": build_catalog(records), SERVING_PATH: build_serving(records, approved, tasks), PURGE_PATH: purge_report(records, tasks)}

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
        rep["problems"] += [f"item {rid}: {i['type']}" for i in plan["issues"] if i["type"] in {"permission", "quota", "unsupported_source", "details_unavailable", "locked_episode", "episode_source_unavailable", "shared_episode_source"}]
        if rec.get("_details") or rec.get("_details_failed"):
            current = {t["key"] for t in plan["tasks"]}
            for old in tasks.values():
                if old["item_id"] == rid and old["key"] not in current:
                    old.update(status="needs_review", ready=False, review_reason="source_removed_or_locked")
        for t in plan["tasks"]:
            tasks[t["key"]] = st.merge_task(tasks.get(t["key"]), t)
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
                store.commit([], {STATE_PATH: state, SERVING_PATH: build_serving(records, approved, tasks)}, "swamedia: mark ready")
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
            f = DriveFile(t["file_id"], t["original_name"], "", None, t["modified"], t["md5"], None, tuple(t["folder_trail"]))
            if t.get("source_kind") == "mp4":
                download_mp4(t["source_url"], src)
            else:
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
            if os.path.exists(src):
                os.remove(src)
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

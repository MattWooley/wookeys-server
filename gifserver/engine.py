"""The search engine behind the endpoints: gather candidates from the sources, look at them, judge them, rank them,
remember them, and make previews and message-ready GIFs.

A cold search, step by step (times are budgets, most searches use far less):
  1. Ask the sources for the query's own keywords at once, while the planner (if smart) thinks of better phrasings.
     Candidates from that first pass start downloading and are judged as soon as seven are ready.
  2. With the plan, ask the sources for each phrasing. In "first" mode each phrasing walks the provider list in order
     and stops at the first source that gives enough; in "aggregate" mode every source is asked at once.
  3. Pick the pool (36 by default) round-robin across phrasings, so each phrasing's best make it in. The rest are kept
     for the next page.
  4. Download each candidate's small rendition, take three frames and a perceptual hash, drop near-duplicates.
  5. Judges score and caption them; scores, captions and picks go into the index.
  6. Rank, store the ranked list (the next identical search is one SQLite lookup), build the page's previews in
     parallel, and start building the top GIFs in the background so a tap is instant.
"""

import base64
import json
import math
import threading
import time
from concurrent.futures import ThreadPoolExecutor, wait
from concurrent.futures import TimeoutError as FutureTimeout
from dataclasses import dataclass
from pathlib import Path
import re
import tempfile
from urllib.parse import quote, urlsplit

from . import API_VERSION, NAME, gifbytes, media as media_mod
from .net import FetchError, Refused
from .providers import ProviderError, candidate, rendition
# The public WooKeys server ships without these three (see export_public.py), and then turns away pasted links to
# their sites rather than fetch them.
try:
    from .providers import giphy as giphy_mod
except ImportError:
    giphy_mod = None
try:
    from .providers import klipy as klipy_mod
except ImportError:
    klipy_mod = None
try:
    from .providers import tenor_page
except ImportError:
    tenor_page = None
from .providers.cache import CacheProvider
from .swarm import ModelFailed
from .util import heuristic_plan, log, new_search_id, normalize_query, stable_key, valid_id

DEFAULT_MAX_SIDE = 480
DEFAULT_MAX_BYTES = 3_000_000
SMALL_MAX_BYTES = 12 * 1024 * 1024
DROP_BELOW = 0.2  # judged this low: not a result at all
DUP_DISTANCE = 6  # perceptual hashes this close are the same GIF
STILL_SECONDS = 0.25  # shorter than this, it doesn't move: a picture uploaded as a GIF
STILL_FACTOR = 0.75  # still the right meme, but below the ones that move


class ApiError(Exception):
    def __init__(self, status, code, message):
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message


def bad_request(message):
    return ApiError(400, "bad_request", message)


@dataclass
class SearchRequest:
    query: str
    limit: int = 12
    offset: int = 0
    width: int = 160
    animated: bool = True
    inline: bool = True
    providers: object = None
    mode: str = "first"
    smart: bool = True


class KeyedLocks:
    def __init__(self):
        self._locks = {}
        self._lock = threading.Lock()

    def __call__(self, key):
        engine_lock = self

        class _Held:
            def __enter__(self_inner):
                with engine_lock._lock:
                    entry = engine_lock._locks.setdefault(key, [threading.Lock(), 0])
                    entry[1] += 1
                entry[0].acquire()
                self_inner.entry = entry

            def __exit__(self_inner, *exc):
                self_inner.entry[0].release()
                with engine_lock._lock:
                    self_inner.entry[1] -= 1
                    if self_inner.entry[1] == 0:
                        engine_lock._locks.pop(key, None)

        return _Held()


class Engine:
    def __init__(self, store, fetcher, media, providers, order, swarm=None, *, verbose=False, search_budget=15.0,
                 pool_size=36, prebuild=3, provider_timeout=6.0):
        self.store = store
        self.fetcher = fetcher
        self.media = media
        self.providers = providers
        self.order = [p for p in order if p in providers]
        self.swarm = swarm
        self.verbose = verbose
        self.search_budget = search_budget
        self.pool_size = pool_size
        self.prebuild = prebuild
        self.provider_timeout = provider_timeout
        for provider in providers.values():
            provider.timeout = provider_timeout
        self.io = ThreadPoolExecutor(max_workers=32, thread_name_prefix="io")
        self.bg = ThreadPoolExecutor(max_workers=2, thread_name_prefix="bg")
        self.locks = KeyedLocks()
        self.probes = {}
        self.searches = 0

    # -- health

    def health(self) -> dict:
        ids = self.order + [p for p in self.providers if p not in self.order]
        return {
            "ok": True,
            "version": API_VERSION,
            "name": NAME,
            "providers": [self.providers[p].status() for p in ids],
            "order": self.order,
            "smart": self.swarm is not None,
            "index": {"gifs": self.store.count()},
        }

    # -- search

    def search(self, req: SearchRequest) -> dict:
        started = time.monotonic()
        norm = normalize_query(req.query)
        if not norm:
            raise bad_request("Type something to search for.")
        warnings = []
        wanted = req.providers if req.providers is not None else self.order
        use = []
        for pid in wanted:
            provider = self.providers.get(pid)
            if provider is None:
                warnings.append(f"{str(pid)[:24]}: unknown source")
            elif not provider.enabled:
                warnings.append(f"{pid}: disabled")
            elif pid not in use:
                use.append(pid)
        if not use:
            raise bad_request("None of those sources is available.")
        smart = bool(req.smart and self.swarm is not None)
        marks = [self.providers[pid].fingerprint() for pid in use]
        key = stable_key(norm, use, req.mode, smart, marks) if any(marks) else stable_key(norm, use, req.mode, smart)
        need = req.offset + req.limit
        entry = self.store.get_results(key)
        cached = True
        info = {}
        if entry is None or (len(entry["ids"]) < need and not entry["state"].get("exhausted")):
            with self.locks("search:" + key):  # the same search twice at once runs once
                entry = self.store.get_results(key)
                if entry is None or (len(entry["ids"]) < need and not entry["state"].get("exhausted")):
                    entry, info = self._fill(norm, req, use, smart, key, entry, warnings, started)
                    cached = False
        page_ids = entry["ids"][req.offset:need]
        scores = dict(zip(entry["ids"], entry["scores"]))
        results, fetched = self._page(page_ids, scores, req, until=started + self.search_budget)
        if fetched:
            cached = False
        if self.prebuild:  # after the page is built, so it never competes with the previews
            for result in results[:self.prebuild]:
                if result["bytes"] is None:
                    self.bg.submit(self._quietly, self.gif, result["id"], DEFAULT_MAX_SIDE, DEFAULT_MAX_BYTES, True)
        served = max(entry["state"].get("served", 0), min(need, len(entry["ids"])))
        if served != entry["state"].get("served"):
            entry["state"]["served"] = served
            self.store.put_results(entry)
        more = need < len(entry["ids"]) or not entry["state"].get("exhausted")
        search_id = new_search_id()
        self.store.put_search(search_id, norm)
        took = int((time.monotonic() - started) * 1000)
        self.searches += 1
        if cached:
            detail = "from the index"
        else:
            detail = (f"{info.get('candidates', 0)} candidates, {info.get('judged', 0)} judged"
                      f"{', ' + str(info.get('late')) + ' late batches' if info.get('late') else ''}")
        log(f"search: {len(norm)} chars, {req.mode}{', smart' if smart else ''}, offset {req.offset} -> "
            f"{len(results)} results in {took} ms ({detail})")
        if self.verbose:
            log(f"  query {norm!r} plan {entry['plan']}")
        body = {
            "search_id": search_id,
            "query": req.query,
            "took_ms": took,
            "cached": cached,
            "plan": entry["plan"],
            "results": results,
            "next_offset": need if more and results else None,
        }
        all_warnings = list(dict.fromkeys(warnings + ([] if cached else info.get("warnings", []))))
        if all_warnings:
            body["warnings"] = all_warnings
        if not cached and not results and info.get("failed_all"):
            raise ApiError(502, "upstream", "Every GIF source failed. Try again in a moment.")
        return body

    def _fill(self, norm, req, use, smart, key, entry, warnings, started):
        """Runs one round of gathering, judging and ranking; returns the updated result list and what happened."""
        if entry is None:
            entry = {"key": key, "query": norm, "plan": None, "ids": [], "scores": [], "warnings": [],
                     "state": {"leftover": [], "queried": [], "served": 0, "exhausted": False}}
        state = entry["state"]
        need = req.offset + req.limit
        want = max(need, len(entry["ids"]) + self.pool_size) - len(entry["ids"])
        gather = Gather(self, use, req.mode, set(entry["ids"]), state.get("queried", []))
        gather.add_leftovers(state.get("leftover", []))
        judging = Judging(self, norm) if smart else None
        analyses = {}

        def start_analysis(cands):
            for cand in cands:
                if cand["id"] not in analyses:
                    analyses[cand["id"]] = self.io.submit(self._analyze, cand)
                    if judging:
                        analyses[cand["id"]].add_done_callback(lambda f, c=cand: judging.offer(c, f))

        # 1. The query's own words, while the planner thinks.
        plan = entry["plan"]
        planner = None
        if plan is None:
            stored = self.store.get_plan(norm) if smart else None
            if stored:
                plan = stored
            elif smart:
                planner = self.swarm.plan_async(norm)
        first_phrases = plan or heuristic_plan(norm)
        # While the planner thinks, assume its phrasings will share the pool; without one, these are all there is.
        per_phrase = math.ceil(want / (max(3, len(first_phrases)) if planner else len(first_phrases))) + 3
        budget = self.search_budget
        gather.run(first_phrases, per_phrase, until=started + 0.35 * budget)
        # Start looking at the literal phrasings' best now. They all stay in the pool, so nothing looked at (and
        # judged) is thrown away; with a plan coming they take about half of it.
        early = gather.select(first_phrases, want // 2 if planner else want)
        start_analysis(early)

        # 2. The plan.
        if planner is not None:
            try:
                plan_until = started + min(self.swarm.planner_deadline, 0.45 * budget)
                plan = planner.result(timeout=max(0.2, plan_until - time.monotonic()))
                self.store.put_plan(norm, plan)
            except (FutureTimeout, ModelFailed) as error:
                log(f"planner: {'took too long' if isinstance(error, FutureTimeout) else error}")
                planner.add_done_callback(lambda f: self._store_late_plan(norm, f))
                plan = None
            except Exception as error:  # noqa: BLE001 - no plan only means the plain phrasing is used
                log(f"planner failed: {type(error).__name__}: {error}")
                plan = None
            plan = plan or first_phrases
            extra = [p for p in plan if p not in first_phrases]
            if extra:
                per_phrase = math.ceil(want / max(3, len(set(plan) | set(first_phrases)))) + 3
                gather.run(extra, per_phrase, until=min(started + 0.55 * budget, time.monotonic() + 4))
        plan = plan or first_phrases
        phrases = list(dict.fromkeys(plan + first_phrases))

        # 3. The pool: the early ones, then round-robin across every phrasing.
        pool, taken = list(early), {c["id"] for c in early}
        for cand in gather.select(phrases, want + len(early)):
            if len(pool) >= want:
                break
            if cand["id"] not in taken:
                taken.add(cand["id"])
                pool.append(cand)
        start_analysis(pool)
        state["leftover"] = gather.leftovers(pool, keep=120)
        state["queried"] = sorted(gather.queried)

        # 4. Look at every candidate.
        pending = [analyses[c["id"]] for c in pool]
        wait(pending, timeout=max(0.5, started + 0.65 * budget - time.monotonic()))
        looked = []
        for cand in pool:
            future = analyses[cand["id"]]
            if future.done() and not future.cancelled() and future.exception() is None:
                cand.update(future.result()["fields"])
                looked.append(cand)
        failed_media = len(pool) - len(looked)
        kept, dupes = _dedupe(looked)

        # 5. Judge.
        judged, on_time, late = {}, 0, 0
        known = self.store.hits_for(norm, [c["id"] for c in kept])
        if judging:
            judging.on_late = lambda found: self._late_judgement(key, norm, found)
            judging.flush()
            judged, on_time, late = judging.collect(started + 0.85 * budget)

        # 6. Rank and remember.
        self._remember(kept, norm, judged)
        ranked = self._rank(kept, judged, known, smart)
        new_ids = [c["id"] for c, s in ranked if s >= DROP_BELOW]
        new_scores = [round(s, 4) for c, s in ranked if s >= DROP_BELOW]
        entry["ids"] += new_ids
        entry["scores"] += new_scores
        entry["plan"] = phrases
        entry["warnings"] = sorted(set(warnings + gather.warnings))
        failed_all = gather.failed_all()
        if not failed_all:  # an outage is not an answer: keep nothing, so the next search asks the sources again
            state["exhausted"] = not pool
            self.store.put_results(entry)
        info = {
            "candidates": len(pool), "judged": len(judged), "late": late, "dupes": dupes, "broken": failed_media,
            "warnings": gather.warnings, "failed_all": failed_all,
        }
        if self.verbose:
            log(f"  pool {len(pool)}, looked {len(looked)}, dupes {dupes}, judged {len(judged)} "
                f"({on_time} batches on time, {late} late), kept {len(new_ids)}")
        return entry, info

    def _rank(self, kept, judged, known, smart):
        ranked = []
        count = max(1, len(kept))
        for pos, cand in enumerate(kept):
            share = pos / count
            hit = known.get(cand["id"])
            if cand["id"] in judged:
                score = judged[cand["id"]][0]
            elif hit and hit[0] is not None:
                score = hit[0]
            elif smart:
                score = 0.55 - 0.25 * share  # its judge was late or failed: provider order, mid-table
            else:
                score = 0.9 - 0.5 * share
                if cand.get("from_cache") and cand.get("judged"):
                    score = max(score, 0.9 * cand["judged"])
            if 0 < (cand.get("duration") or 1) < STILL_SECONDS:
                score *= STILL_FACTOR
            picks_here = hit[1] if hit else 0
            score += min(0.15, 0.05 * picks_here) + min(0.05, 0.01 * (cand.get("picks") or 0))
            ranked.append((cand, max(0.0, min(1.0, score))))
        ranked.sort(key=lambda pair: -pair[1])  # stable: ties keep provider order
        return ranked

    def _remember(self, kept, norm, judged):
        for cand in kept:
            self.store.upsert(cand)
        ids = {c["id"] for c in kept}
        notes = [(gif_id, norm, score, caption) for gif_id, (score, caption) in judged.items() if gif_id in ids]
        if notes:
            self.store.note_many(notes)

    def _late_judgement(self, key, norm, found):
        """A judge answered after its search had moved on: store what it said, and reorder the part of the result
        list nobody has been shown yet."""
        notes = [(gif_id, norm, score, caption) for gif_id, (score, caption) in found.items()]
        self.store.note_many(notes)
        entry = self.store.get_results(key)
        if entry:
            self._rerank_unserved(entry, {gid: s for gid, (s, _) in found.items()})

    def _rerank_unserved(self, entry, new_scores):
        served = entry["state"].get("served", 0)
        pairs = list(zip(entry["ids"], entry["scores"]))
        head, tail = pairs[:served], pairs[served:]
        changed = False
        for i, (gif_id, score) in enumerate(tail):
            if gif_id in new_scores:
                tail[i] = (gif_id, round(new_scores[gif_id], 4))
                changed = True
        if not changed:
            return
        tail = [p for p in tail if p[1] >= DROP_BELOW]
        tail.sort(key=lambda p: -p[1])
        entry["ids"] = [p[0] for p in head + tail]
        entry["scores"] = [p[1] for p in head + tail]
        self.store.put_results(entry)

    def _store_late_plan(self, norm, future):
        try:
            self.store.put_plan(norm, future.result())
        except Exception:  # noqa: BLE001
            pass

    # -- looking at candidates

    def _analyze(self, cand) -> dict:
        """Downloads a candidate's small rendition and makes the judges' frames and the perceptual hash. Returns
        {"fields": {...}, "strip": jpeg}."""
        strip_key = f"strip:{cand['id']}"
        strip = self.store.get_blob(strip_key)
        if strip is not None and cand.get("phash") is not None:
            return {"fields": {}, "strip": strip}
        path, probe = self._source(cand, ("small", "gif_small", "mp4", "gif"), SMALL_MAX_BYTES)
        strip, phash = self.media.analyze(path, probe)
        self.store.put_blob(strip_key, strip)
        fields = {"phash": phash, "duration": cand.get("duration") or probe.duration or None}
        if not cand.get("width"):
            fields.update(width=probe.width, height=probe.height)
        return {"fields": fields, "strip": strip}

    def _source(self, cand, names, max_bytes):
        """(local path, probe) of the first rendition among `names` that downloads and reads."""
        last = None
        tried = set()
        for name in names:
            spec = (cand.get("media") or {}).get(name)
            if not spec or spec["url"] in tried:
                continue
            tried.add(spec["url"])
            try:
                return self._download(spec["url"], max_bytes)
            except (FetchError, media_mod.MediaError) as error:
                last = error
        raise last or media_mod.MediaError("no media to read")

    def _download(self, url, max_bytes=None):
        key = "src:" + url
        with self.locks(key):
            path = self.store.blob_path(key)
            if path is None:
                body = self._read_local(url)
                if body is None:
                    body = self.fetcher.get(url, max_bytes=max_bytes or self.fetcher.max_bytes, timeout=8,
                                            retries=1).body
                kind = gifbytes.sniff(body)
                if kind not in ("gif", "mp4", "webm", "webp", "png"):
                    raise media_mod.MediaError("that link isn't a GIF or video")
                path = self.store.put_blob(key, body)
        probe = self.probes.get(path.name)
        if probe is None:
            probe = self.media.probe(path)
            if len(self.probes) > 20000:
                self.probes.clear()
            self.probes[path.name] = probe
        return path, probe

    def _read_local(self, url):
        """Media a source keeps itself (the folder's `folder:` URLs), or None for a URL to fetch from the web."""
        for provider in self.providers.values():
            try:
                body = provider.read_local(url)
            except ProviderError as error:
                raise media_mod.MediaError(str(error))
            if body is not None:
                return body
        return None

    # -- pages of results

    def _page(self, ids, scores, req, until=None):
        """Result objects for these ids, previews built in parallel. Returns (results, whether a source was asked).

        A preview not ready by `until` is sent as a URL instead (the keyboard fetches it); it keeps building."""
        gifs = self.store.get_many(ids)
        width = _bucket(req.width)
        fetched = threading.Event()

        def one(gif_id):
            gif = gifs.get(gif_id)
            if gif is None:
                return None
            try:
                preview, used_network = self._preview(gif, width, req.animated)
            except (FetchError, media_mod.MediaError, OSError) as error:
                log(f"preview failed for {gif_id}: {error}")
                return None
            if used_network:
                fetched.set()
            return self._result(gif, scores.get(gif_id, 0.5), preview, width, req)

        futures = [(gif_id, self.io.submit(one, gif_id)) for gif_id in ids]
        results = []
        for gif_id, future in futures:
            try:
                results.append(future.result(timeout=None if until is None else max(0.05, until - time.monotonic())))
            except FutureTimeout:
                fetched.set()
                gif = gifs.get(gif_id)
                if gif:
                    results.append(self._result(gif, scores.get(gif_id, 0.5), None, width, req))
        return [r for r in results if r], fetched.is_set()

    def _result(self, gif, score, preview, width, req):
        """One result object. `preview` is None when it is still being built: the result then carries its URL."""
        gif_id = gif["id"]
        path = self.store.blob_path(f"gif:{gif_id}:{DEFAULT_MAX_SIDE}:{DEFAULT_MAX_BYTES}")
        size = path.stat().st_size if path else None
        w = gif.get("width") or (preview or {}).get("width") or 0
        h = gif.get("height") or (preview or {}).get("height") or 0
        if w and h and max(w, h) > DEFAULT_MAX_SIDE:
            factor = DEFAULT_MAX_SIDE / max(w, h)
            w, h = max(1, round(w * factor)), max(1, round(h * factor))
        url = f"/v1/preview/{gif_id}?w={width}&a={1 if req.animated else 0}"
        if preview is None:
            side = max(w, h, 1)
            webp = self.media.webp_animated if req.animated else self.media.webp_still
            out_preview = {"type": "image/webp" if webp else "image/gif",
                           "width": max(1, round((w or side) * min(1.0, width / side))),
                           "height": max(1, round((h or side) * min(1.0, width / side))),
                           "frames": 30 if req.animated else 1, "url": url}
        else:
            out_preview = {"type": preview["type"], "width": preview["width"], "height": preview["height"],
                           "frames": preview["frames"]}
            if req.inline:
                out_preview["data"] = base64.b64encode(preview["data"]).decode()
            else:
                out_preview["url"] = url
        return {
            "id": gif_id,
            "title": gif.get("title") or gif.get("caption") or "",
            "source": {"provider": gif["provider"], "url": gif.get("page_url") or ""},
            "width": w or out_preview["width"],
            "height": h or out_preview["height"],
            "bytes": size,
            "score": round(float(score), 3),
            "preview": out_preview,
            "gif": f"/v1/gif/{gif_id}",
        }

    def _preview(self, gif, width, animated):
        key = f"pv:{gif['id']}:{width}:{1 if animated else 0}"
        meta_key = key + ":meta"
        data = self.store.get_blob(key)
        meta = self.store.get_blob(meta_key)
        if data is not None and meta is not None:
            info = json.loads(meta)
            return {"data": data, **info}, False
        with self.locks(key):
            data = self.store.get_blob(key)
            meta = self.store.get_blob(meta_key)
            if data is not None and meta is not None:
                return {"data": data, **json.loads(meta)}, False
            had = self._has_source(gif, ("small", "gif_small", "mp4", "gif"))
            path, probe = self._source(gif, ("small", "gif_small", "mp4", "gif"), SMALL_MAX_BYTES)
            built = self.media.build_preview(path, probe, width, animated)
            info = {"type": built.type, "width": built.width, "height": built.height, "frames": built.frames}
            self.store.put_blob(key, built.data)
            self.store.put_blob(meta_key, json.dumps(info).encode())
            return {"data": built.data, **info}, not had

    def _has_source(self, gif, names):
        for name in names:
            spec = (gif.get("media") or {}).get(name)
            if spec:
                return bool(self.store.has_blobs(["src:" + spec["url"]]))
        return False

    def preview(self, gif_id, width, animated) -> dict:
        if not valid_id(gif_id):
            raise ApiError(404, "not_found", "No such GIF.")
        gif = self.store.get(gif_id)
        if gif is None:
            raise ApiError(404, "not_found", "No such GIF.")
        try:
            preview, _ = self._preview(gif, _bucket(width), animated)
        except (FetchError, media_mod.MediaError) as error:
            raise ApiError(502, "upstream", f"Couldn't make that preview: {error}")
        return preview

    # -- message-ready GIFs

    def gif(self, gif_id, max_side=DEFAULT_MAX_SIDE, max_bytes=DEFAULT_MAX_BYTES, background=False):
        """(path, sha) of the GIF at these limits, building it the first time."""
        if not valid_id(gif_id):
            raise ApiError(404, "not_found", "No such GIF.")
        key = f"gif:{gif_id}:{max_side}:{max_bytes}"
        path = self.store.blob_path(key)
        if path is not None:
            return path, path.name
        gif = self.store.get(gif_id)
        if gif is None:
            raise ApiError(404, "not_found", "No such GIF.")
        with self.locks(key):
            path = self.store.blob_path(key)
            if path is not None:
                return path, path.name
            started = time.monotonic()
            try:
                data, how = self._build_gif(gif, max_side, max_bytes, background)
            except (FetchError, media_mod.MediaError) as error:
                raise ApiError(502, "upstream", f"Couldn't get that GIF: {error}")
            if not gifbytes.is_message_ready(data, max_side, max_bytes):
                raise ApiError(500, "internal", "That GIF came out wrong.")
            path = self.store.put_blob(key, data)
            log(f"gif {gif_id}: {how} -> {len(data)} bytes in {int((time.monotonic() - started) * 1000)} ms")
            return path, path.name

    def _build_gif(self, gif, max_side, max_bytes, background=False):
        media = gif.get("media") or {}
        renditions = [r for r in media.values() if r and r.get("kind") == "gif" and r.get("w") and r.get("h")]
        sides = [max(r["w"], r["h"]) for r in media.values() if r and r.get("w") and r.get("kind") in ("gif", "mp4")]
        target = min(max_side, max(sides) if sides else max_side)
        fitting = [r for r in renditions
                   if max(r["w"], r["h"]) <= max_side and (not r.get("bytes") or r["bytes"] <= max_bytes)]
        if fitting:
            best = max(fitting, key=lambda r: max(r["w"], r["h"]))
            if max(best["w"], best["h"]) >= 0.75 * target:
                try:
                    path, probe = self._download(best["url"])
                    data = path.read_bytes()
                    if probe.kind == "gif" and len(data) <= max_bytes and max(probe.width, probe.height) <= max_side:
                        return gifbytes.loop_forever(data), "as-is"
                except (FetchError, media_mod.MediaError):
                    pass
        path, probe = self._source(gif, ("mp4", "gif", "webp", "gif_small", "small"), self.fetcher.max_bytes)
        with tempfile.TemporaryDirectory(prefix="wkgif-") as tmp:
            out = Path(tmp) / "out.gif"
            stats = self.media.build_gif(path, probe, out, max_side, max_bytes, background)
            return out.read_bytes(), f"{stats['how']} from {probe.kind}"

    # -- links people paste

    def resolve(self, url, width=160, animated=True, inline=True) -> dict:
        if not isinstance(url, str) or len(url) > 2048:
            raise bad_request("Send a link.")
        try:
            parts = self.fetcher.check_url(url.strip())
        except Refused as error:
            raise bad_request(f"Can't use that link: {error}.")
        site = _site_left_out(parts.hostname)
        if site:
            raise bad_request(f"Can't use that link: {site}'s terms don't let a server like this one fetch its GIFs.")
        try:
            cand = self._resolve_candidate(url.strip())
            result = self._analyze(cand)
            cand.update(result["fields"])
        except Refused as error:
            raise bad_request(f"Can't use that link: {error}.")
        except (FetchError, media_mod.MediaError, ProviderError) as error:
            raise ApiError(502, "upstream", f"Couldn't get a GIF from that link: {error}")
        self.store.upsert(cand)
        gif = self.store.get(cand["id"])
        req = SearchRequest(query="link", width=width, animated=animated, inline=inline)
        try:
            preview, _ = self._preview(gif, _bucket(width), animated)
        except (FetchError, media_mod.MediaError) as error:
            raise ApiError(502, "upstream", f"Couldn't make a preview of that link: {error}")
        return self._result(gif, 1.0, preview, _bucket(width), req)

    def _resolve_candidate(self, url) -> dict:
        parts = urlsplit(url)
        host = (parts.hostname or "").lower()
        path = parts.path
        # GIPHY: a page (giphy.com/gifs/slug-ID), a media link or i.giphy.com/ID.gif
        giphy_id = None
        match = re.search(r"/(?:gifs|clips|stickers|embed)/(?:[\w-]*-)?([A-Za-z0-9]{8,40})/?$", path)
        if giphy_mod is not None and host.endswith("giphy.com") and match:
            giphy_id = match.group(1)
        match = re.search(r"/media/(?:v1\.[^/]+/)?([A-Za-z0-9]{8,40})/", path)
        if giphy_mod is not None and host.endswith("giphy.com") and match:
            giphy_id = match.group(1)
        match = re.match(r"^/([A-Za-z0-9]{8,40})\.(?:gif|webp|mp4)$", path)
        if giphy_mod is not None and host == "i.giphy.com" and match:
            giphy_id = match.group(1)
        if giphy_id:
            base = f"https://media.giphy.com/media/{giphy_id}"
            slug = path.rstrip("/").rsplit("/", 1)[-1]
            title = slug.rsplit("-", 1)[0].replace("-", " ") if "-" in slug else ""
            return candidate("giphy", giphy_id, title=title, page_url=f"https://giphy.com/gifs/{giphy_id}", media={
                "mp4": rendition(f"{base}/giphy.mp4", kind="mp4"),
                "gif": rendition(f"{base}/giphy.gif", kind="gif"),
                "small": rendition(f"{base}/200w.mp4", kind="mp4"),
            })
        # Tenor: a view page holds the item in its store, shaped like a search result.
        if tenor_page is not None and host.endswith("tenor.com") and path.startswith("/view/"):
            page = self.fetcher.get(url, timeout=8, retries=1).text()
            item = tenor_page.view_item(page)
            if item:
                found = tenor_page.item_to_candidate(item, 0)
                if found:
                    return found
            meta = tenor_page.parse_view_page(page)
            return self._direct_candidate(meta.get("og:video") or meta.get("og:image"), url,
                                          meta.get("og:title", ""))
        # imgur: .gifv pages and bare ids are MP4s underneath.
        if host in ("imgur.com", "i.imgur.com", "www.imgur.com"):
            match = re.match(r"^/([A-Za-z0-9]{5,10})(?:\.(?:gifv|gif|mp4|webm))?$", path)
            if match:
                return self._direct_candidate(f"https://i.imgur.com/{match.group(1)}.mp4", url)
        return self._direct_candidate(url, url)

    def _direct_candidate(self, url, page_url, title=""):
        """A link straight to media, or to a page whose og:video / og:image tags point at some."""
        if not url:
            raise media_mod.MediaError("no GIF or video at that link")
        response = self.fetcher.get(url, timeout=10, retries=1)
        kind = gifbytes.sniff(response.body)
        if kind == "html" or response.content_type.startswith("text/html"):
            page = response.text()
            found = None
            for prop in ("og:video:secure_url", "og:video:url", "og:video", "og:image:secure_url", "og:image",
                         "twitter:image"):
                match = re.search(r'<meta[^>]+(?:property|name)="' + re.escape(prop) + r'"[^>]+content="([^"]+)"',
                                  page)
                if match:
                    found = match.group(1).replace("&amp;", "&")
                    break
            title_match = re.search(r'<meta[^>]+property="og:title"[^>]+content="([^"]*)"', page)
            if not found:
                raise media_mod.MediaError("no GIF or video on that page")
            response = self.fetcher.get(found, timeout=10, retries=1)
            url = found
            kind = gifbytes.sniff(response.body)
            title = title or (title_match.group(1) if title_match else "")
        if kind not in ("gif", "mp4", "webm", "webp", "png"):
            raise media_mod.MediaError("that link isn't a GIF or video")
        self.store.put_blob("src:" + url, response.body)
        spec = rendition(url, kind="gif" if kind == "gif" else ("mp4" if kind == "mp4" else kind))
        name = "gif" if kind == "gif" else "mp4"
        media = {name: spec, "small": spec}
        if not title:
            title = Path(urlsplit(page_url).path).stem.replace("-", " ").replace("_", " ")[:80]
        return candidate("url", url, title=title, page_url=page_url, media=media)

    # -- picks

    def picked(self, gif_id, search_id=None, query=None):
        if not valid_id(gif_id):
            raise bad_request("That isn't a GIF id.")
        if self.store.get(gif_id) is None:
            raise ApiError(404, "not_found", "No such GIF.")
        norm = normalize_query(query) if isinstance(query, str) and query.strip() else None
        if norm is None and isinstance(search_id, str):
            norm = self.store.search_query(search_id)
        self.store.note(gif_id, query=norm, picked=True)
        if norm:
            for entry in self.store.results_for_query(norm):
                if gif_id in entry["ids"]:
                    index = entry["ids"].index(gif_id)
                    boosted = min(1.0, entry["scores"][index] + 0.05)
                    self._rerank_unserved(entry, {gif_id: boosted})

    # -- helpers

    @staticmethod
    def _quietly(fn, *args):
        try:
            fn(*args)
        except Exception as error:  # noqa: BLE001 - background work; the real request will report its own errors
            log(f"background: {type(error).__name__}: {getattr(error, 'message', error)}")

    def close(self):
        if self.swarm:
            self.swarm.close()
        self.io.shutdown(wait=False, cancel_futures=True)
        self.bg.shutdown(wait=False, cancel_futures=True)


class Gather:
    """Candidate lists per (provider, phrase, page), and the walk that fills them."""

    def __init__(self, engine, use, mode, exclude, queried):
        self.engine = engine
        self.use = use
        self.mode = mode
        self.exclude = set(exclude)
        self.queried = {tuple(q) for q in queried}
        self.lists = {}
        self.warnings = []
        self.errors = {}
        self.answered = set()
        self.extra = []
        self._lock = threading.Lock()

    def add_leftovers(self, leftovers):
        self.extra = [c for c in leftovers if c["id"] not in self.exclude]

    def _query(self, pid, phrase, page, per_phrase):
        provider = self.engine.providers[pid]
        try:
            found = provider.search(phrase, max(per_phrase, 30), page)
        except Exception as error:  # noqa: BLE001 - any source failure becomes a warning
            message = str(getattr(error, "message", error)) or type(error).__name__
            with self._lock:
                self.errors[pid] = message
            return
        for item in found:
            item["phrase"] = phrase
        with self._lock:
            self.lists[(pid, phrase, page)] = found
            self.answered.add(pid)

    def _new_count(self, phrase):
        seen = set()
        for (pid, ph, _), found in self.lists.items():
            if ph != phrase:
                continue
            for item in found:
                if item["id"] in self.exclude:
                    continue
                if pid == "cache" and not CacheProvider.good(item):
                    continue
                seen.add(item["id"])
        return len(seen)

    def run(self, phrases, per_phrase, until):
        """Fills the lists for these phrases, stopping at `until` (a monotonic time)."""
        if self.mode == "aggregate":
            jobs = []
            for phrase in phrases:
                for pid in self.use:
                    page = self._next_page(pid, phrase)
                    if page is not None:
                        jobs.append((pid, phrase, page))
            self._run_jobs(jobs, per_phrase, until)
        else:
            def walk(phrase):
                for page in range(0, 5):
                    for pid in self.use:
                        if self._new_count(phrase) >= per_phrase or time.monotonic() > until:
                            return
                        if (pid, phrase, page) in self.queried:
                            continue
                        if page > 0 and not self.engine.providers[pid].pages:
                            continue
                        self.queried.add((pid, phrase, page))
                        self._run_jobs([(pid, phrase, page)], per_phrase, until, mark=False)

            futures = [self.engine.io.submit(walk, phrase) for phrase in phrases]
            wait(futures, timeout=max(0.1, until - time.monotonic()))
        self._settle_warnings()

    def _next_page(self, pid, phrase):
        for page in range(0, 5):
            if (pid, phrase, page) in self.queried:
                continue
            if page > 0 and not self.engine.providers[pid].pages:
                return None
            return page
        return None

    def _run_jobs(self, jobs, per_phrase, until, mark=True):
        futures = []
        for pid, phrase, page in jobs:
            if mark:
                self.queried.add((pid, phrase, page))
            futures.append((pid, self.engine.io.submit(self._query, pid, phrase, page, per_phrase)))
        done, not_done = wait([f for _, f in futures], timeout=max(0.1, until - time.monotonic()))
        for pid, future in futures:
            if future in not_done:
                with self._lock:
                    self.errors.setdefault(pid, "took too long")

    def _settle_warnings(self):
        with self._lock:
            for pid, message in self.errors.items():
                note = f"{pid}: {message}"[:120]
                if note not in self.warnings and not any(w.startswith(pid + ":") for w in self.warnings):
                    self.warnings.append(note)

    def failed_all(self) -> bool:
        """Every source asked failed, not counting the server's own index: it always answers, if only with nothing,
        so it can't vouch that a search came up empty."""
        return bool(self.errors) and not (self.answered - {"cache"})

    def _ordered_lists(self, phrases):
        out = []
        for phrase in phrases:
            for pid in self.use:
                pages = sorted(page for (p, ph, page) in self.lists if p == pid and ph == phrase)
                merged = []
                for page in pages:
                    merged += self.lists[(pid, phrase, page)]
                if merged:
                    out.append(merged)
        return out

    def select(self, phrases, count):
        """Up to `count` candidates, round-robin across phrasings (and sources within one), best ranks first."""
        lists = self._ordered_lists(phrases)
        if self.extra:
            lists.insert(0, self.extra)
        chosen, seen = [], set(self.exclude)
        depth = 0
        while len(chosen) < count and any(depth < len(lst) for lst in lists):
            for lst in lists:
                if depth < len(lst):
                    item = lst[depth]
                    if item["id"] not in seen:
                        seen.add(item["id"])
                        chosen.append(item)
                        if len(chosen) >= count:
                            break
            depth += 1
        return chosen

    def leftovers(self, pool, keep):
        taken = {c["id"] for c in pool} | self.exclude
        rest = []
        for item in self.select(list(dict.fromkeys(p for (_, p, _) in self.lists)), len(pool) + keep):
            if item["id"] not in taken:
                rest.append({k: v for k, v in item.items() if k != "strip"})
        return rest[:keep]


class Judging:
    """Batches of candidates sent to judges as soon as they've been looked at."""

    def __init__(self, engine, query):
        self.engine = engine
        self.query = query
        self.waiting = []
        self.futures = []  # (submitted at, ids, future)
        self.on_late = None
        self.judged_ids = set()
        self.sent_ids = set()
        self._lock = threading.Lock()
        self.closed = False

    def offer(self, cand, future):
        if future.cancelled() or future.exception() is not None:
            return
        strip = future.result()["strip"]
        with self._lock:
            if self.closed or cand["id"] in self.sent_ids:
                return
            self.sent_ids.add(cand["id"])
            self.waiting.append((cand, strip))
            if len(self.waiting) >= self.engine.swarm.batch:
                batch, self.waiting = self.waiting, []
                self._submit(batch)

    def flush(self):
        with self._lock:
            self.closed = True
            if self.waiting:
                batch, self.waiting = self.waiting, []
                # Split a big remainder evenly rather than one full batch and a runt.
                from .swarm import _split
                for part in _split(batch, self.engine.swarm.batch):
                    self._submit(part)

    def _submit(self, batch):
        swarm = self.engine.swarm
        query = self.query

        def run():
            from .swarm import JUDGE_SYSTEM, judge_content, parse_judgement
            reply = swarm.call(JUDGE_SYSTEM, judge_content(query, batch), wait_for_slot=swarm.judge_deadline)
            judged = parse_judgement(reply, len(batch))
            return {batch[i][0]["id"]: value for i, value in judged.items()}

        self.futures.append((time.monotonic(), [c["id"] for c, _ in batch], swarm.pool.submit(run)))

    def collect(self, hard_deadline):
        results, on_time, late = {}, 0, 0
        deadline = self.engine.swarm.judge_deadline
        for submitted, ids, future in list(self.futures):
            until = min(submitted + deadline, hard_deadline)
            try:
                results.update(future.result(timeout=max(0.0, until - time.monotonic())))
                on_time += 1
            except FutureTimeout:
                late += 1
                future.add_done_callback(self._deliver_late)
            except ModelFailed as error:
                log(f"judge failed: {error}")
            except Exception as error:  # noqa: BLE001 - one judge failing must not fail the search
                log(f"judge failed: {type(error).__name__}: {error}")
        self.judged_ids = set(results)
        return results, on_time, late

    def _deliver_late(self, future):
        try:
            found = future.result()
        except Exception:  # noqa: BLE001
            return
        if self.on_late:
            try:
                self.on_late(found)
            except Exception as error:  # noqa: BLE001
                log(f"late judge: {type(error).__name__}: {error}")


def _site_left_out(host):
    """The site a link belongs to when this copy of the server was built without that site's source, else None."""
    host = (host or "").lower().rstrip(".")
    for site, name, module in (("giphy.com", "GIPHY", giphy_mod), ("klipy.com", "KLIPY", klipy_mod),
                               ("tenor.com", "Tenor", tenor_page)):
        if module is None and (host == site or host.endswith("." + site)):
            return name
    return None


def _dedupe(cands):
    """Drops candidates whose middle frame looks like an earlier one's (the same GIF on two sites). Two GIFs from your
    own folder are never copies of each other: they are separate files you chose, however alike."""
    kept, dupes = [], 0
    for cand in cands:
        phash = cand.get("phash")
        usable = phash is not None and 3 <= bin(phash & (2**64 - 1)).count("1") <= 61
        if usable and any(k.get("phash") is not None and media_mod.hamming(phash, k["phash"]) <= DUP_DISTANCE
                          and not cand.get("provider") == k.get("provider") == "folder" for k in kept):
            dupes += 1
            continue
        kept.append(cand)
    return kept, dupes


def _bucket(width) -> int:
    """Preview widths rounded to 16 px, so nearby cell sizes share cached previews."""
    return max(64, min(320, int(round(int(width) / 16.0)) * 16))

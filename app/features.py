"""Bettarr's memory and helpers: requests, failures, hidden releases, "good enough" and folder check.
Everything it remembers is in state.json. It never moves, renames or deletes a file in your library."""
import datetime, json, os, re, threading, time

core = None          # the app module: call(), Oops, queue() and friends
lock = threading.RLock()
cache = {}
VIDEO = re.compile(r"\.(mkv|mp4|avi|m4v|mov|wmv|ts|m2ts|mpg|mpeg|iso|webm)$", re.I)
SKIP = re.compile(r"sample|trailer|featurette|^extras?$|behind the scenes|deleted scenes|@eadir|recycle|\$RECYCLE|^\.", re.I)
UNRELATED = re.compile(r"unknown (movie|series)|wrong (movie|series)|unable to (parse|identify)|wasn't requested|"
                       r"wrong (episode|season)|doesn't match|not match", re.I)


def init(module):
    global core
    core = module


def path():
    return os.path.join(core.DATA, "state.json")


def load():
    try:
        with open(path(), encoding="utf-8") as f:
            data = json.load(f)
    except (FileNotFoundError, ValueError):
        data = {}
    if not isinstance(data, dict):
        data = {}
    for k, v in (("hidden", {}), ("dismissed", []), ("requests", []), ("good", {"radarr": {}, "sonarr": {}})):
        if not isinstance(data.get(k), type(v)):       # written by a different build
            data[k] = v
    for app in ("radarr", "sonarr"):
        data["good"].setdefault(app, {})
    data["requests"] = [r for r in data["requests"] if isinstance(r, dict) and
                        {"id", "app", "item", "eps", "title", "at", "status", "command", "release", "reason"} <= set(r)]
    return data


def store(data):
    with open(path() + ".new", "w", encoding="utf-8") as f:
        json.dump(data, f)
    os.replace(path() + ".new", path())


def norm(text):
    return re.sub(r"[^a-z0-9]+", ".", str(text or "").lower().replace("'", "")).strip(".")


def stamp(text):
    try:
        return datetime.datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp()
    except (AttributeError, ValueError):
        return 0


def history(app, fresh=False):
    """The last 90 days of what Radarr or Sonarr did."""
    hit = cache.get(("history", app))
    if hit and not fresh and time.time() - hit[0] < 20:
        return hit[1]
    since = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=90)
    extra = {"includeMovie": "true"} if app == "radarr" else {"includeSeries": "true", "includeEpisode": "true"}
    rows = core.call(app, "history/since", {"date": since.strftime("%Y-%m-%dT%H:%M:%SZ"), **extra}) or []
    cache[("history", app)] = (time.time(), rows)
    return rows


def why_failed(event):
    d = event.get("data") or {}
    return d.get("message") or d.get("reason") or "The download failed."


def failed_releases(app):
    """Release name -> why it failed, so search can warn about it."""
    out = {}
    try:
        for e in history(app):
            if e.get("eventType") == "downloadFailed":
                out[norm(e.get("sourceTitle"))] = why_failed(e)
    except core.Oops:
        pass
    return out


def failures():
    with lock:
        data = load()
    out, errors = {}, []
    for app in ("radarr", "sonarr"):
        try:
            rows = history(app)
        except core.Oops as e:
            errors.append(str(e))
            continue
        for e in sorted(rows, key=lambda r: r.get("date", "")):
            if e.get("eventType") != "downloadFailed":
                continue
            fid = f"{app}:{e.get('downloadId') or e['id']}"
            if fid in data["dismissed"]:
                continue
            if fid in out:
                out[fid]["episodes"].append(e.get("episodeId"))
                continue
            if app == "radarr":
                title, item = (e.get("movie") or {}).get("title"), e.get("movieId")
            else:
                ep = e.get("episode") or {}
                title, item = (e.get("series") or {}).get("title"), e.get("seriesId")
                if title and ep:
                    title += f" S{ep.get('seasonNumber', 0):02d}E{ep.get('episodeNumber', 0):02d}"
            out[fid] = {"id": fid, "app": app, "title": title or e.get("sourceTitle"), "item": item,
                        "release": e.get("sourceTitle") or "", "at": stamp(e.get("date")), "reason": why_failed(e),
                        "episodes": [e.get("episodeId")], "season": (e.get("episode") or {}).get("seasonNumber")}
    return {"items": sorted(out.values(), key=lambda f: -f["at"]), "errors": errors,
            "hidden": len(data["hidden"])}


def dismiss(b):
    """Clear a failure from the list. With hide, that release also leaves search results."""
    with lock:
        data = load()
        if b.get("id"):
            data["dismissed"] = (data["dismissed"] + [str(b["id"])])[-3000:]
        if b.get("hide") and b.get("release"):
            data["hidden"][norm(b["release"])] = {"title": str(b["release"])[:300], "at": time.time()}
        store(data)
    return {}


def unhide():
    with lock:
        data = load()
        data["hidden"] = {}
        store(data)
    return {}


def annotate(app, releases):
    with lock:
        hidden = load()["hidden"]
    bad = failed_releases(app)
    for r in releases:
        k = norm(r["title"])
        r["hidden"] = k in hidden
        r["failed"] = bad.get(k)
        r["unrelated"] = any(UNRELATED.search(w) for w in r["why"])
    return releases


def targets(b):
    """The title and episode numbers a request is about."""
    app = b["app"]
    if app == "radarr":
        item = int(b["movieId"])
        return item, None, core.call(app, f"movie/{item}")["title"]
    if b.get("episodeId"):
        e = core.call(app, f"episode/{int(b['episodeId'])}")
        item = e["seriesId"]
        title = core.call(app, f"series/{item}")["title"]
        if b.get("pack"):
            eps = core.call(app, "episode", {"seriesId": item, "seasonNumber": e["seasonNumber"]})
            return item, [x["id"] for x in eps], f"{title} season {e['seasonNumber']}"
        return item, [e["id"]], f"{title} S{e['seasonNumber']:02d}E{e['episodeNumber']:02d}"
    if b.get("wholeShow"):
        item = int(b["wholeShow"])
        ids = [e["id"] for e in core.episodes(item) if e["file"] and e["file"]["belowGoal"]]
        return item, ids, core.call(app, f"series/{item}")["title"]
    item, season = int(b["seriesId"]), int(b["seasonNumber"])
    eps = core.call(app, "episode", {"seriesId": item, "seasonNumber": season})
    return item, [x["id"] for x in eps], f"{core.call(app, f'series/{item}')['title']} season {season}"


def record(b, command=None, release=None):
    """Write down a request so it stays on the Downloads page until you clear it."""
    try:
        item, eps, title = targets(b)
        with lock:
            data = load()
            data["requests"] = [r for r in data["requests"]
                                if (r["app"], r["item"], r["eps"]) != (b["app"], item, eps)]
            data["requests"].append({"id": f"{int(time.time() * 1000)}", "app": b["app"], "item": item, "eps": eps,
                                     "title": title, "at": time.time(), "command": command, "release": release,
                                     "status": None, "reason": ""})
            data["requests"] = data["requests"][-200:]
            store(data)
    except Exception as e:
        print("Couldn't note the request:", repr(e), flush=True)


def judge(r, queue, rows):
    """Where one request has got to: (status, reason)."""
    mine = (lambda e: e.get("movieId") == r["item"]) if r["app"] == "radarr" else (
        lambda e: e.get("episodeId") in (r["eps"] or []))
    events = [e for e in rows if mine(e) and stamp(e.get("date")) >= r["at"] - 90]
    if r["release"]:
        events = [e for e in events if norm(e.get("sourceTitle")) == norm(r["release"])] or events
    waiting = [q for q in queue if (q.get("movieId") == r["item"] if r["app"] == "radarr"
                                    else q.get("episodeId") in (r["eps"] or []))]
    if waiting:
        q = waiting[0]
        notes = [m for s in q.get("statusMessages") or [] for m in s.get("messages") or []]
        notes += [q["errorMessage"]] if q.get("errorMessage") else []
        if (q.get("trackedDownloadState") or "") in ("importPending", "importBlocked") and notes:
            return "waiting", notes[0]
        if q.get("trackedDownloadStatus") in ("warning", "error") or q.get("status") in ("warning", "failed", "stalled"):
            return "stalled", notes[0] if notes else "The download has a problem."
        return "downloading", ""
    events.sort(key=lambda e: e.get("date", ""))
    last = next((e for e in reversed(events) if e.get("eventType") in ("downloadFailed", "downloadFolderImported")), None)
    if last:
        return ("done", "") if last["eventType"] == "downloadFolderImported" else ("failed", why_failed(last))
    age = time.time() - r["at"]
    if r["release"] or any(e.get("eventType") == "grabbed" for e in events):
        return ("downloading", "") if age < 180 else ("gone", "It left the download list without finishing.")
    if r["command"]:
        try:
            c = core.call(r["app"], f"command/{int(r['command'])}")
            if c.get("status") in ("queued", "started"):
                return "searching", ""
        except core.Oops as e:
            if e.status != 404:
                return "searching", ""
    if age < 90:
        return "searching", ""
    return "none", "Nothing better was found. Try interactive search."


def requests():
    with lock:
        data = load()
    queues, out, final = {}, [], {}
    for r in data["requests"]:
        if not r["status"]:
            try:
                if r["app"] not in queues:
                    queues[r["app"]] = (core.queue_records(r["app"]), history(r["app"]))
                status, reason = judge(r, *queues[r["app"]])
            except core.Oops:
                status, reason = "unknown", ""
            if status in ("done", "failed", "none", "gone"):
                final[r["id"]] = (status, reason)
        else:
            status, reason = r["status"], r["reason"]
        out.append({**r, "status": status, "reason": reason})
    if final:
        with lock:
            data = load()
            for r in data["requests"]:
                if r["id"] in final:
                    r["status"], r["reason"] = final[r["id"]]
            store(data)
    return out[::-1]


def clear_request(b):
    with lock:
        data = load()
        data["requests"] = [r for r in data["requests"]
                            if not (r["id"] == str(b.get("id")) or b.get("all") and r["status"] == "done")]
        store(data)
    return {}


def retry(b):
    """Try the next release after a failure: same picture size first, never one that failed or is hidden."""
    app, failed = b["app"], str(b.get("release") or "")
    if app == "radarr":
        params = {"movieId": int(b["item"])}
    else:
        eps = [e for e in b.get("episodes") or [] if e]
        if len(eps) > 1:
            params = {"seriesId": int(b["item"]), "seasonNumber": int(b["season"])}
        else:
            params = {"episodeId": int(eps[0])}
    found = [r for r in core.releases(app, params)
             if r["allowed"] and not (r["hidden"] or r["failed"] or r["unrelated"]) and norm(r["title"]) != norm(failed)]
    if len(params) == 2:
        found = [r for r in found if r["season"]]
    m = re.search(r"(2160|1080|720|480)p", failed, re.I)
    same = [r for r in found if m and r["res"] == int(m[1])]
    best = (same or [r for r in found if not r["why"]] or [None])[0]
    if not best:
        raise core.Oops("No other release of that quality right now. Try interactive search.", 404)
    what = {"app": app, **({"movieId": params["movieId"]} if app == "radarr" else params)}
    core.grab({**what, "guid": best["guid"], "indexerId": best["indexerId"], "title": best["title"],
               "pack": best["season"]})
    return {"title": best["title"]}


def good_ids(app):
    return {int(k) for k in load()["good"][app]}


def set_good(b):
    """"Good enough": stop offering upgrades, and switch off Monitored for just these titles."""
    app, good = b["app"], bool(b.get("good", True))
    with lock:
        data = load()
        marks = data["good"][app]
        if app == "radarr":
            ids = {int(i) for i in b.get("movieIds") or []}
            movies = [m for m in core.call(app, "movie") if m["id"] in ids]
            if good:
                changed = [m["id"] for m in movies if m.get("movieFile") and str(m["id"]) not in marks]
                for m in movies:
                    if m["id"] in changed:
                        marks[str(m["id"])] = bool(m.get("monitored"))
                off, monitored = [i for i in changed if marks[str(i)]], False
            else:
                changed = [i for i in ids if str(i) in marks]
                off, monitored = [i for i in changed if marks.pop(str(i))], True
            if off:
                core.call(app, "movie/editor", body={"movieIds": off, "monitored": monitored}, method="PUT")
        else:
            eps = []
            for sid in {int(i) for i in b.get("seriesIds") or []}:
                eps += [e for e in core.call(app, "episode", {"seriesId": sid})]
            for eid in b.get("episodeIds") or []:
                eps.append(core.call(app, f"episode/{int(eid)}"))
            if good:
                changed = [e for e in eps if e.get("episodeFileId") and str(e["id"]) not in marks]
                for e in changed:
                    marks[str(e["id"])] = {"was": bool(e.get("monitored")), "series": e["seriesId"]}
                off, monitored = [e["id"] for e in changed if e.get("monitored")], False
            else:
                changed = [e for e in eps if str(e["id"]) in marks]
                off, monitored = [e["id"] for e in changed if marks.pop(str(e["id"]))["was"]], True
            if off:
                core.call(app, "episode/monitor", body={"episodeIds": off, "monitored": monitored}, method="PUT")
        store(data)
    return {"changed": len(changed)}


def languages():
    names = set()
    for app in ("radarr", "sonarr"):
        try:
            names.update(x["name"] for x in core.call(app, "language") if x.get("id", 0) > 0)
        except core.Oops:
            pass
    return sorted(names - {"Any", "Original", "Unknown"})


# ---- Folder check: look only, and say what to move where ----

def listing(app, folder):
    j = core.call(app, "filesystem", {"path": folder.rstrip("/") + "/", "includeFiles": "true"}) or {}
    return ([d for d in j.get("directories", []) if not SKIP.search(d["name"])],
            [f for f in j.get("files", []) if VIDEO.search(f["name"]) and not SKIP.search(f["name"])])


def videos(app, folder, depth=1):
    dirs, files = listing(app, folder)
    for d in dirs if depth else []:
        files += videos(app, d["path"], depth - 1)
    return files


def name_year(text):
    text = VIDEO.sub("", text)
    m = re.match(r"(.+?)[ ._\-\(\[]+((19|20)\d\d)(?!\d|p)", text)
    return (norm(m[1]), int(m[2])) if m else (norm(text), None)


def matches(name, titles):
    title, year = name_year(name)
    found = titles.get(title, [])
    return [t for t in found if not year or abs((t.get("year") or 0) - year) <= (0 if len(found) > 1 else 1)]


def base(p):
    return p.rstrip("/").rsplit("/", 1)[-1]


def folders(app, main=""):
    roots = core.call(app, "rootfolder")
    items = core.call(app, "movie" if app == "radarr" else "series")
    main = main.rstrip("/") if any(r["path"].rstrip("/") == main.rstrip("/") for r in roots) else ""
    titles, out = {}, []
    for t in items:
        for name in {t["title"], t.get("originalTitle") or t["title"]}:
            titles.setdefault(norm(name), []).append(t)
    known = {t["path"].rstrip("/") for t in items}

    def missing(t):
        if app == "radarr":
            return not t.get("movieFile")
        s = t.get("statistics") or {}
        return s.get("episodeFileCount", 0) < s.get("episodeCount", 0)

    def target(t):
        here = t["path"].rstrip("/")
        return f"{main}/{base(here)}" if main and not here.startswith(main + "/") else here

    def add(kind, src, to="", t=None, note="", **more):
        out.append({"kind": kind, "from": src, "to": to, "id": t["id"] if t else None,
                    "title": f"{t['title']} ({t.get('year')})" if t else base(src), "note": note, **more})

    for root in roots:
        top = root["path"].rstrip("/")
        dirs, files = listing(app, top)
        for f in files:
            found = matches(f["name"], titles) if app == "radarr" else []
            if len(found) == 1 and missing(found[0]):
                add("loose", f["path"], target(found[0]), found[0], "Make this folder and move the file into it.")
            else:
                add("loose", f["path"], f"{top}/{VIDEO.sub('', f['name'])}", None,
                    "Loose file. Put it in its own folder, named like Title (Year).")
        for d in dirs:
            here = d["path"].rstrip("/")
            if here in known:
                continue
            found = matches(d["name"], titles)
            want = [t for t in found if missing(t)]
            if not videos(app, here):
                continue
            if len(want) == 1:
                t = want[0]
                who = "Radarr" if app == "radarr" else "Sonarr"
                add("move", here, target(t), t, use=here, note=
                    f"{who} looks for it at the second address. Move the folder there, or change the title's "
                    f"folder in {who} to the first one." if target(t) == t["path"].rstrip("/") else
                    f"Move the folder to your chosen place, then change the title's folder in {who} to match.")
            elif found:
                add("unsure", here, "", None, "Could be: " + ", ".join(
                    f"{t['title']} ({t.get('year')})" + ("" if missing(t) else ", which already has a file") for t in found[:4]))
            else:
                add("unknown", here, "", None, "Not matched to anything you've added. Add the title, or rename the folder.")
    for t in items:
        if not missing(t):
            continue
        try:
            found = videos(app, t["path"])
        except core.Oops:
            continue
        have = (t.get("statistics") or {}).get("episodeFileCount", 0) if app == "sonarr" else 0
        if len(found) > have:
            extra = len(found) - have
            add("unlinked", t["path"], "", t, "Nothing to move." + (
                "" if app == "radarr" else f" {extra} video file{'s' if extra > 1 else ''} not linked."))
    return {"items": out[:600], "roots": [r["path"].rstrip("/") for r in roots]}


def disks():
    """Free and total space behind each library folder."""
    out = {}
    for app in ("radarr", "sonarr"):
        try:
            spaces = core.call(app, "diskspace")
            for root in core.call(app, "rootfolder"):
                p = root["path"].rstrip("/")
                under = [d for d in spaces if (p + "/").startswith(d["path"].rstrip("/") + "/")]
                d = max(under, key=lambda d: len(d["path"]), default={})
                out[p] = {"path": core.host_path(p), "free": root.get("freeSpace") or d.get("freeSpace") or 0,
                          "total": d.get("totalSpace") or 0}
        except core.Oops:
            pass
    return list(out.values())


def use_folder(b):
    """Tell Radarr or Sonarr the title now lives here. No file is moved."""
    app, i = b["app"], int(b["id"])
    folder = str(b.get("folder", "")).rstrip("/")
    roots = [r["path"].rstrip("/") for r in core.call(app, "rootfolder")]
    if folder.rsplit("/", 1)[0] not in roots or not videos(app, folder):
        raise core.Oops("That folder isn't in a library folder, or has no video in it.", 400)
    kind = "movie" if app == "radarr" else "series"
    t = core.call(app, f"{kind}/{i}")
    stats = t.get("statistics") or {}
    if t.get("movieFile") or stats.get("episodeFileCount"):
        raise core.Oops("This title already has files where it is. Change its folder in "
                        f"{core.NAMES[app]} yourself.", 409)
    if any(x["path"].rstrip("/") == folder for x in core.call(app, kind)):
        raise core.Oops("Another title already uses that folder.", 409)
    t["path"] = folder
    core.call(app, f"{kind}/{i}", {"moveFiles": "false"}, body=t, method="PUT")
    rescan(b)
    return {}


def rescan(b):
    app, i = b["app"], int(b["id"])
    cmd = {"name": "RescanMovie", "movieId": i} if app == "radarr" else {"name": "RescanSeries", "seriesId": i}
    return {"command": core.call(app, "command", body=cmd)["id"]}


def link(b):
    """Import files that already sit in the title's own folder. Radarr and Sonarr leave them where they are."""
    app, i = b["app"], int(b["id"])
    t = core.call(app, f"{'movie' if app == 'radarr' else 'series'}/{i}")
    inside = t["path"].rstrip("/") + "/"
    params = {"folder": t["path"], "filterExistingFiles": "true", ("movieId" if app == "radarr" else "seriesId"): i}
    files = []
    for f in core.call(app, "manualimport", params, timeout=600):
        # Only files inside this title's folder, so nothing can be moved.
        if f.get("rejections") or not f["path"].startswith(inside):
            continue
        item = {k: f.get(k) for k in ("path", "quality", "languages", "releaseGroup")}
        if app == "radarr":
            item["movieId"] = i
        else:
            item["seriesId"], item["episodeIds"] = i, [e["id"] for e in f.get("episodes") or []]
            item["releaseType"] = f.get("releaseType")
            if not item["episodeIds"]:
                continue
        files.append(item)
    if app == "radarr":
        files = sorted(files, key=lambda f: f["path"])[:1]
    if not files:
        raise core.Oops(f"{core.NAMES[app]} can't import these by itself. Open the title there to see why.", 409)
    core.call(app, "command", body={"name": "ManualImport", "importMode": "auto", "files": files})
    return {"count": len(files)}

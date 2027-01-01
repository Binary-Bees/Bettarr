"""Bettarr: see, upgrade and shrink the files Radarr and Sonarr manage.
Python standard library only. API keys stay here and never reach the browser."""
import hashlib, hmac, json, os, re, secrets, sys, threading, time, urllib.error, urllib.parse, urllib.request
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import features

HERE = os.path.dirname(os.path.abspath(__file__))
DATA = os.environ.get("DATA_DIR") or HERE
SETTINGS = os.path.join(DATA, "settings.json")
try:
    with open(SETTINGS, encoding="utf-8") as f:
        SET = json.load(f)        # written by the first-time setup page
except (OSError, ValueError):
    SET = {}
PASSWORD = os.environ.get("APP_PASSWORD") or SET.get("password", "")
APPS = {n: {"url": (os.environ.get(n.upper() + "_URL") or SET.get(n + "_url", "")).rstrip("/"),
            "key": os.environ.get(n.upper() + "_API_KEY") or SET.get(n + "_key", "")} for n in ("radarr", "sonarr")}
SETUP_CODE = secrets.token_hex(4)
NAMES = {"radarr": "Radarr", "sonarr": "Sonarr"}
COOKIE = "bettarr"
DAYS = 90
VERSION = "3.4"
# Changing the password signs every device out.
def signing_key(password):
    return hashlib.scrypt(password.encode(), salt=b"bettarr-cookie", n=16384, r=8, p=1)


SIGN_KEY = signing_key(PASSWORD)
MANIFEST = json.dumps({"name": "Bettarr", "short_name": "Bettarr", "start_url": "/", "display": "standalone",
                       "background_color": "#0f172a", "theme_color": "#0f172a",
                       "icons": [
                           {"src": "/icon-192.png?v=32", "sizes": "192x192", "type": "image/png"},
                           {"src": "/icon-512.webp?v=32", "sizes": "512x512", "type": "image/webp"},
                           {"src": "/icon-512.webp?v=32", "sizes": "512x512", "type": "image/webp", "purpose": "maskable"}]}).encode()
IMAGES = {"/logo.webp": "image/webp", "/icon-192.png": "image/png", "/favicon.png": "image/png", "/icon-512.webp": "image/webp"}
OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))
# Reasons that only mean "this is not better than what you have".
NOT_UPGRADE = re.compile(r"not (an?|a quality revision|a custom format) ?.*upgrade|existing file.*(preferred|better|equal)", re.I)


class Oops(Exception):
    def __init__(self, message, status=502):
        super().__init__(message)
        self.status = status


def api_key(app):
    """Use the key from the yml if there is one, otherwise read it from the app's own config.xml."""
    if APPS[app]["key"]:
        return APPS[app]["key"]
    try:
        with open(f"/keys/{app}.xml", encoding="utf-8-sig") as f:
            m = re.search(r"<ApiKey>\s*(\w+)\s*</ApiKey>", f.read())
            return m[1] if m else ""
    except OSError as e:
        print(f"Can't read the {app} key file: {e}", flush=True)
        return ""


def call(app, path, params=None, body=None, method=None, timeout=60, raw=False):
    cfg, key = APPS[app], api_key(app)
    if not cfg["url"]:
        raise Oops(f"{NAMES[app]}'s address is missing from the yml file.", 503)
    if not key:
        raise Oops(f"Couldn't read {NAMES[app]}'s API key. Check the path to its config.xml in the yml file.", 503)
    url = cfg["url"] + "/api/v3/" + path
    if params:
        url += "?" + urllib.parse.urlencode(params)
    data = None if body is None else json.dumps(body).encode()
    req = urllib.request.Request(url, data=data, method=method or ("POST" if data else "GET"), headers={
        "X-Api-Key": key, "Content-Type": "application/json"})
    try:
        with OPENER.open(req, timeout=timeout) as r:
            content = r.read()
            if raw:
                return content, r.headers.get("Content-Type", "")
            return json.loads(content) if content else None
    except urllib.error.HTTPError as e:
        text = e.read().decode("utf-8", "replace")
        if e.code == 401:
            raise Oops(f"{NAMES[app]} refused the API key.")
        try:
            j = json.loads(text)
            j = j[0] if isinstance(j, list) and j else j
            text = j.get("errorMessage") or j.get("message") or text
        except (ValueError, AttributeError):
            pass
        raise Oops(f"{NAMES[app]} said: {text[:300] or e.code}", 404 if e.code == 404 else 502)
    except json.JSONDecodeError:
        raise Oops(f"{NAMES[app]} sent something unexpected. Check its address.")
    except TimeoutError:
        raise Oops(f"{NAMES[app]} took too long to answer. Try again.")
    except (urllib.error.URLError, OSError) as e:
        print(f"Can't reach {app}: {e}", flush=True)
        raise Oops(f"Can't reach {NAMES[app]}. It may be asleep on your media schedule. Turn it on and try again.")


def height(quality, pixels):
    """Vertical resolution. DVD and unknown files have none, so use the picture size."""
    if quality.get("resolution"):
        return quality["resolution"]
    m = re.match(r"(\d+)x(\d+)", pixels or "")
    if not m:
        return 0
    w, h = int(m[1]), int(m[2])
    return next((r for r, mw, mh in ((2160, 3000, 1600), (1080, 1700, 900), (720, 1100, 650)) if w >= mw or h >= mh), 480)


def slim_file(f):
    if not f:
        return None
    q = (f.get("quality") or {}).get("quality") or {}
    m = f.get("mediaInfo") or {}
    return {"id": f["id"], "size": f.get("size", 0), "quality": q.get("name", "Unknown"),
            "res": height(q, m.get("resolution")), "name": os.path.basename(f.get("relativePath") or ""),
            "video": m.get("videoCodec") or "", "hdr": m.get("videoDynamicRangeType") or "",
            "audio": " ".join(str(x) for x in (m.get("audioCodec"), m.get("audioChannels")) if x),
            "pixels": m.get("resolution") or "", "time": m.get("runTime") or "",
            "belowGoal": bool(f.get("qualityCutoffNotMet")), "edition": f.get("edition") or "",
            "audioLangs": m.get("audioLanguages") or "", "read": bool(m)}


def goals(app):
    """Vertical resolution each quality profile aims for, or 0 when its upgrades are off."""
    out = {}
    for p in call(app, "qualityprofile"):
        out[p["id"]] = 0
        for i in p.get("items", []) if p.get("upgradeAllowed") else []:
            members = [i] if i.get("quality") else i.get("items", [])
            if (i["quality"]["id"] if i.get("quality") else i.get("id")) == p.get("cutoff"):
                out[p["id"]] = max((m["quality"].get("resolution") or 0 for m in members), default=0)
    return out


def mark(f, goal):
    """The apps can rate a 720p web file above a 1080p TV one, so compare the picture size too."""
    if f and f["res"] < goal:
        f["belowGoal"] = True
    return f


def unmark(f, good):
    if f and good:
        f["belowGoal"] = False
    return f


def host_path(p):
    """Radarr and Sonarr see folders inside their containers. PATH_MAP="/movies=/mnt/Movies;..." shows the real ones."""
    pairs = (x.split("=", 1) for x in os.environ.get("PATH_MAP", "").split(";") if "=" in x)
    for inside, outside in sorted(((a.strip().rstrip("/"), b.strip().rstrip("/")) for a, b in pairs), key=lambda x: -len(x[0])):
        if inside and p and (p == inside or p.startswith(inside + "/")):
            return outside + p[len(inside):]
    return p or ""


def movies():
    goal, good = goals("radarr"), features.good_ids("radarr")
    return [{"good": m["id"] in good, "id": m["id"], "title": m["title"], "sort": m.get("sortTitle") or m["title"].lower(),
             "year": m.get("year"), "minutes": m.get("runtime") or 0, "profile": m.get("qualityProfileId"),
             "path": host_path((m.get("movieFile") or {}).get("path") or m.get("path")), "root": host_path((m.get("rootFolderPath") or "").rstrip("/")),
             "overview": m.get("overview") or "", "file": unmark(mark(slim_file(m.get("movieFile")), goal.get(m.get("qualityProfileId"), 0)), m["id"] in good)}
            for m in call("radarr", "movie")]


def shows():
    out, marks = [], features.load()["good"]["sonarr"]
    for s in call("sonarr", "series"):
        st = s.get("statistics") or {}
        out.append({"id": s["id"], "title": s["title"], "sort": s.get("sortTitle") or s["title"].lower(),
                    "year": s.get("year"), "profile": s.get("qualityProfileId"), "overview": s.get("overview") or "", "path": host_path(s.get("path")), "root": host_path((s.get("rootFolderPath") or "").rstrip("/")),
                    "have": st.get("episodeFileCount", 0), "total": st.get("episodeCount", 0),
                    "size": st.get("sizeOnDisk", 0),
                    "good": sum(m["series"] == s["id"] for m in marks.values())})
    return out


def episodes(series_id):
    with ThreadPoolExecutor(4) as pool:
        a = pool.submit(call, "sonarr", "episode", {"seriesId": series_id})
        b = pool.submit(call, "sonarr", "episodefile", {"seriesId": series_id})
        c = pool.submit(call, "sonarr", f"series/{int(series_id)}")
        d = pool.submit(goals, "sonarr")
        goal = d.result().get(c.result().get("qualityProfileId"), 0)
        eps, files = a.result(), {f["id"]: mark(slim_file(f), goal) for f in b.result()}
    good = features.good_ids("sonarr")
    for e in eps:
        if e["id"] in good:
            unmark(files.get(e.get("episodeFileId")), True)
    return [{"id": e["id"], "good": e["id"] in good, "season": e["seasonNumber"], "number": e["episodeNumber"],
             "title": e.get("title") or "TBA", "aired": e.get("airDate") or "",
             "minutes": e.get("runtime") or 0, "file": files.get(e.get("episodeFileId"))}
            for e in sorted(eps, key=lambda e: (e["seasonNumber"], e["episodeNumber"]))]


def show_files():
    """Height, size and room to improve of every episode file, per show, so the page can flag shows."""
    goal, good = goals("sonarr"), features.good_ids("sonarr")

    def one(s):
        done = set()
        if good:
            done = {e.get("episodeFileId") for e in call("sonarr", "episode", {"seriesId": s["id"]}) if e["id"] in good}
        files = (unmark(mark(slim_file(f), goal.get(s.get("qualityProfileId"), 0)), f["id"] in done)
                 for f in call("sonarr", "episodefile", {"seriesId": s["id"]}))
        return s["id"], [(f["res"], f["size"], f["belowGoal"], f["quality"]) for f in files]
    with ThreadPoolExecutor(4) as pool:
        return dict(pool.map(one, call("sonarr", "series")))


def profiles(app):
    out = []
    for p in call(app, "qualityprofile"):
        names = {}
        for i in p.get("items", []):
            q = i.get("quality")
            names[q["id"] if q else i.get("id")] = q["name"] if q else i.get("name")
        out.append({"id": p["id"], "name": p["name"], "upgrades": p.get("upgradeAllowed", False),
                    "goal": names.get(p.get("cutoff"), "")})
    return out


def releases(app, params):
    out = []
    for r in call(app, "release", params, timeout=300):
        q = (r.get("quality") or {}).get("quality") or {}
        why = [x if isinstance(x, str) else x.get("reason", "") for x in r.get("rejections") or []]
        # A file for some other episode would replace the wrong thing.
        other = not r.get("fullSeason") and any(re.search(r"wasn't requested|wrong (episode|season)", w, re.I) for w in why)
        out.append({"guid": r["guid"], "indexerId": r["indexerId"], "title": r["title"], "size": r.get("size", 0),
                    "quality": q.get("name", "Unknown"), "res": q.get("resolution") or 0,
                    "indexer": r.get("indexer") or "", "protocol": r.get("protocol") or "",
                    "seeders": r.get("seeders"), "days": r.get("age", 0), "score": r.get("customFormatScore", 0),
                    "languages": [l["name"] for l in r.get("languages") or []],
                    "season": bool(r.get("fullSeason")), "weight": r.get("releaseWeight", 0),
                    "allowed": r.get("downloadAllowed", True) and not other, "why": why})
    if not out:
        try:
            order = ("IndexerSearchCheck", "IndexerStatusCheck", "IndexerLongTermStatusCheck")
            down = [h["message"] for h in sorted((h for h in call(app, "health") if h.get("source") in order),
                                                 key=lambda h: order.index(h["source"]))]
        except Oops:
            down = []
        if down:
            name = "Radarr" if app == "radarr" else "Sonarr"
            raise Oops(f"{name} has a problem with its search sources, so nothing was searched. Check that Prowlarr "
                       f"or your indexers are running. {name} says: {down[0]}", 502)
    return features.annotate(app, sorted(out, key=lambda r: r["weight"]))


def queue_records(app):
    extra = ({"includeMovie": "true", "includeUnknownMovieItems": "true"} if app == "radarr" else
             {"includeSeries": "true", "includeEpisode": "true", "includeUnknownSeriesItems": "true"})
    return call(app, "queue", {"page": 1, "pageSize": 500, **extra})["records"]


def queue(app):
    out = OrderedDict()
    for r in queue_records(app):
        key = r.get("downloadId") or str(r["id"])
        if key in out:            # a season pack lists one line per episode
            out[key]["count"] += 1
            continue
        if app == "radarr":
            title = (r.get("movie") or {}).get("title")
        else:
            title = (r.get("series") or {}).get("title")
            e = r.get("episode")
            if title and e:
                title += f" S{e['seasonNumber']:02d}E{e['episodeNumber']:02d}"
        notes = [m for s in r.get("statusMessages") or [] for m in s.get("messages") or []]
        if r.get("errorMessage"):
            notes.append(r["errorMessage"])
        state = r.get("trackedDownloadState") or ""
        waiting = state in ("importPending", "importBlocked") and bool(notes)
        out[key] = {"key": key, "app": app, "downloadId": r.get("downloadId"), "title": title or r.get("title"),
                    "release": r.get("title"), "size": r.get("size", 0), "left": r.get("sizeleft", 0),
                    "status": r.get("status") or "", "state": state, "eta": r.get("timeleft") or "",
                    "quality": ((r.get("quality") or {}).get("quality") or {}).get("name", ""),
                    "notes": list(dict.fromkeys(notes)), "count": 1,
                    "canReplace": waiting and all(NOT_UPGRADE.search(n) for n in notes)}
    return list(out.values())


def upgrade(b):
    """Ask for an automatic search. It follows the quality settings already in place and never changes them."""
    app = b["app"]
    remember(b)
    if app == "radarr":
        cmd = {"name": "MoviesSearch", "movieIds": [int(b["movieId"])]}
    elif b.get("wholeShow"):
        # Only the episodes that can improve, so missing ones aren't pulled in by surprise.
        ids = [e["id"] for e in episodes(int(b["wholeShow"])) if e["file"] and e["file"]["belowGoal"]]
        if not ids:
            raise Oops("Every episode already meets your setting.", 409)
        cmd = {"name": "EpisodeSearch", "episodeIds": ids}
    else:
        cmd = ({"name": "EpisodeSearch", "episodeIds": [int(b["episodeId"])]} if b.get("episodeId") else
               {"name": "SeasonSearch", "seriesId": int(b["seriesId"]), "seasonNumber": int(b["seasonNumber"])})
    command = call(app, "command", body=cmd)["id"]
    features.record(b, command=command)
    return {"command": command}


def grab(b):
    remember(b)
    call(b["app"], "release", timeout=120, body={"guid": str(b["guid"]), "indexerId": int(b["indexerId"])})
    features.record(b, release=str(b.get("title") or "")[:300] or None)


def replace(b):
    """Finish a download Radarr/Sonarr parked because it is not an upgrade."""
    app, did = b["app"], b["downloadId"]
    recs = [r for r in queue_records(app) if r.get("downloadId") == did]
    if not did or not recs:
        raise Oops("That download is no longer waiting.", 404)
    files, problems = [], []
    for f in call(app, "manualimport", {"downloadId": did, "filterExistingFiles": "false"}, timeout=180):
        why = [x.get("reason", "") for x in f.get("rejections") or []]
        bad = [w for w in why if not NOT_UPGRADE.search(w)]
        item = {"path": f["path"], "folderName": f.get("folderName"), "quality": f.get("quality"),
                "languages": f.get("languages"), "releaseGroup": f.get("releaseGroup"),
                "indexerFlags": f.get("indexerFlags", 0), "downloadId": did}
        if app == "radarr":
            item["movieId"] = (f.get("movie") or {}).get("id")
            match = item["movieId"] and item["movieId"] == recs[0].get("movieId")
        else:
            item["seriesId"] = (f.get("series") or {}).get("id")
            item["episodeIds"] = [e["id"] for e in f.get("episodes") or []]
            item["releaseType"] = f.get("releaseType")
            match = item["episodeIds"] and set(item["episodeIds"]) <= {r.get("episodeId") for r in recs}
        if bad or not match:
            problems += bad or ["the file doesn't match what you asked for"]
        else:
            files.append(item)
    if not files or (app == "radarr" and len(files) > 1):
        raise Oops(f"Not safe to replace automatically ({'; '.join(problems) or 'no single matching file'}). "
                   f"Your old file is untouched. Finish this one in {NAMES[app]} under Activity.", 409)
    return {"command": call(app, "command", body={"name": "ManualImport", "importMode": "auto", "files": files})["id"]}


jobs, job_lock = {}, threading.Lock()


def start_job(fn, *args):
    job = secrets.token_urlsafe(12)
    now = time.time()
    with job_lock:
        for old in [k for k, v in jobs.items() if now - v["at"] > 1800]:
            del jobs[old]
        if sum(not v["done"] for v in jobs.values()) >= 8:
            raise Oops("Too many searches at once. Wait for one to finish.", 429)
        entry = jobs[job] = {"at": now, "done": False}

    def run():
        try:
            result = {"result": fn(*args)}
        except Oops as e:
            result = {"error": str(e)}
        except Exception as e:
            print("Job failed:", repr(e), flush=True)
            result = {"error": "Something unexpected went wrong. Try again."}
        entry.update(result, done=True)
    threading.Thread(target=run, daemon=True).start()
    return {"job": job}


def read_job(job):
    with job_lock:
        e = jobs.get(job)
    if not e:
        raise Oops("That search has expired. Please try again.", 404)
    return {k: v for k, v in e.items() if k != "at"}


# Space saved: note the size of what you have before asking for another file, and compare once it changes.
SAVINGS = os.path.join(DATA, "savings.json")
savings_lock, settled_at = threading.Lock(), 0.0


def load_savings():
    try:
        with open(SAVINGS, encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return {"total": 0, "pending": [], "used": []}


def store_savings(data):
    with open(SAVINGS + ".new", "w", encoding="utf-8") as f:
        json.dump(data, f)
    os.replace(SAVINGS + ".new", SAVINGS)


def current_files(app, item):
    """Which file each movie or episode has now, and how big each file is."""
    if app == "radarr":
        f = call(app, f"movie/{item}").get("movieFile")
        return ({item: f["id"]}, {f["id"]: f["size"]}) if f else ({}, {})
    eps = call(app, "episode", {"seriesId": item})
    files = call(app, "episodefile", {"seriesId": item})
    return ({e["id"]: e["episodeFileId"] for e in eps if e.get("episodeFileId")},
            {f["id"]: f["size"] for f in files})


def settle(data):
    """Add up the swaps that have finished. Only a smaller result counts."""
    batches, keep = OrderedDict(), []
    for p in data["pending"]:
        batches.setdefault((p["batch"], p["app"], p["item"]), []).append(p)
    for (_, app, item), entries in batches.items():
        try:
            where, files = current_files(app, item)
        except Oops as e:
            if e.status != 404:       # asleep or unreachable: look again later
                keep += entries
            continue
        before = after = 0
        for p in entries:
            new = {where[i] for i in p["ids"] if i in where}
            if p["old"] in files or not new:
                if time.time() - p["at"] < 30 * 86400:
                    keep.append(p)
                continue
            before += p["size"]
            for n in new:
                if f"{app}:{n}" not in data["used"]:
                    data["used"].append(f"{app}:{n}")
                    after += files[n]
        data["total"] += max(0, before - after)
    data["pending"], data["used"] = keep, data["used"][-2000:]


def remember(b):
    """Note the current file(s) before a search or download. Never gets in the way of it."""
    app = b["app"]
    try:
        season, wanted = None, None
        if app == "radarr":
            item = int(b["movieId"])
        elif b.get("episodeId"):
            e = call(app, f"episode/{int(b['episodeId'])}")
            item = e["seriesId"]
            if b.get("pack"):
                season = e["seasonNumber"]
            else:
                wanted = {e["id"]}
        elif b.get("wholeShow"):
            item = int(b["wholeShow"])
        else:
            item, season = int(b["seriesId"]), int(b["seasonNumber"])
        if season is not None:
            wanted = {e["id"] for e in call(app, "episode", {"seriesId": item, "seasonNumber": season})}
        with savings_lock:
            data = load_savings()
            settle(data)
            where, files = current_files(app, item)
            seen = {p["old"] for p in data["pending"] if p["app"] == app}
            batch = secrets.token_hex(6)
            for fid in {f for i, f in where.items() if wanted is None or i in wanted} - seen:
                data["pending"].append({"app": app, "item": item, "old": fid, "size": files[fid], "batch": batch,
                                        "ids": [i for i, f in where.items() if f == fid], "at": time.time()})
            store_savings(data)
    except Exception as e:
        print("Couldn't note the current file size:", repr(e), flush=True)


def saved():
    global settled_at
    with savings_lock:
        data = load_savings()
        if data["pending"] and time.time() - settled_at > 15:
            settled_at = time.time()
            settle(data)
            store_savings(data)
        return {"bytes": data["total"]}


def discard(b):
    """Throw away a download. Files already in the library aren't touched."""
    app, key = b["app"], str(b["key"])
    ids = [r["id"] for r in queue_records(app) if (r.get("downloadId") or str(r["id"])) == key]
    if not ids:
        raise Oops("That download is already gone.", 404)
    call(app, "queue/bulk", {"removeFromClient": "true", "blocklist": "false"}, body={"ids": ids}, method="DELETE",
         timeout=90)


posters, poster_lock = OrderedDict(), threading.Lock()


def poster(app, item_id):
    key = (app, item_id)
    with poster_lock:
        if key in posters:
            posters.move_to_end(key)
            return posters[key]
    content, kind = call(app, f"mediacover/{item_id}/poster-250.jpg", raw=True, timeout=20)
    if not kind.startswith("image/"):
        raise Oops("No poster", 404)
    with poster_lock:
        posters[key] = (content, kind)
        while len(posters) > 1500:
            posters.popitem(last=False)
    return content, kind


def status(app):
    try:
        return {"ok": True, "version": call(app, "system/status", timeout=10)["version"]}
    except Oops as e:
        return {"ok": False, "error": str(e)}


def pick_app(value):
    if value not in APPS:
        raise Oops("Unknown app", 400)
    return value


def route_get(path, q):
    if path == "/api/status":
        return {"version": VERSION, "apps": {a: status(a) for a in APPS}}
    if path == "/api/saved":
        return saved()
    if path == "/api/movies":
        return movies()
    if path == "/api/shows":
        return shows()
    if path == "/api/showfiles":
        return show_files()
    if path == "/api/episodes":
        return episodes(int(q["id"]))
    if path == "/api/profiles":
        return profiles(pick_app(q.get("app")))
    if path == "/api/queue":
        return queue(pick_app(q.get("app")))
    if path == "/api/command":
        c = call(pick_app(q.get("app")), f"command/{int(q['id'])}")
        return {"status": c.get("status"), "message": c.get("message") or ""}
    if path == "/api/releases":
        app = pick_app(q.get("app"))
        keys = ("movieId",) if app == "radarr" else ("episodeId",) if q.get("episodeId") else ("seriesId", "seasonNumber")
        return start_job(releases, app, {k: int(q[k]) for k in keys})
    if path == "/api/failures":
        return features.failures()
    if path == "/api/requests":
        return features.requests()
    if path == "/api/disks":
        return features.disks()
    if path == "/api/languages":
        return features.languages()
    if path == "/api/folders":
        return start_job(features.folders, pick_app(q.get("app")), q.get("main", ""))
    if path == "/api/job":
        return read_job(q.get("id"))
    raise Oops("Not found", 404)


def route_post(path, b):
    if path == "/api/dismiss":
        return features.dismiss(b)
    if path == "/api/unhide":
        return features.unhide()
    if path == "/api/clear":
        return features.clear_request(b)
    pick_app(b.get("app"))
    if path == "/api/good":
        return start_job(features.set_good, b)
    if path == "/api/retry":
        return start_job(features.retry, b)
    if path == "/api/rescan":
        return features.rescan(b)
    if path == "/api/usefolder":
        return start_job(features.use_folder, b)
    if path == "/api/link":
        return start_job(features.link, b)
    if path == "/api/discard":
        return start_job(discard, b)
    if path == "/api/upgrade":
        return upgrade(b)
    if path == "/api/replace":
        return start_job(replace, b)
    if path == "/api/grab":
        return start_job(grab, b)
    raise Oops("Not found", 404)


def setup(b):
    """First start without a password: save one, with the addresses and keys."""
    global PASSWORD, SIGN_KEY
    if not hmac.compare_digest(str(b.get("code", "")).strip().lower(), SETUP_CODE):
        time.sleep(2)
        raise Oops("That setup code isn't right. It's in the container's log.", 403)
    password = str(b.get("password", ""))
    if len(password) < 10:
        raise Oops("Use 10 characters or more.", 400)
    new = {"password": password}
    for n in ("radarr", "sonarr"):
        new[n + "_url"] = str(b.get(n + "_url", "")).strip().rstrip("/")
        new[n + "_key"] = str(b.get(n + "_key", "")).strip()
        if new[n + "_url"] and not re.match(r"https?://", new[n + "_url"]):
            raise Oops(f"{NAMES[n]}'s address should start with http://", 400)
    fd = os.open(SETTINGS, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(new, f)
    for n in APPS:
        APPS[n]["url"] = APPS[n]["url"] or new[n + "_url"]
        APPS[n]["key"] = APPS[n]["key"] or new[n + "_key"]
    PASSWORD, SIGN_KEY = password, signing_key(password)


fails, login_lock = {}, threading.Lock()


def sign(text):
    return hmac.new(SIGN_KEY, text.encode(), hashlib.sha256).hexdigest()


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def send(self, status, content, kind="application/json", cache="no-store", extra=()):
        self.send_response(status)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(content)))
        self.send_header("Cache-Control", cache)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        for k, v in extra:
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(content)

    def allowed(self):
        m = re.search(rf"(?:^|; ){COOKIE}=(\d+)\.([0-9a-f]+)", self.headers.get("Cookie", ""))
        return bool(m) and int(m[1]) > time.time() and hmac.compare_digest(m[2], sign(m[1]))

    def login(self, given):
        who = self.headers.get("CF-Connecting-IP") or self.client_address[0]
        now = time.time()
        with login_lock:
            for k in [k for k, v in fails.items() if now - v[-1] > 900]:
                del fails[k]
            if len(fails.get(who, [])) >= 8:
                raise Oops("Too many wrong tries. Wait 15 minutes.", 429)
            ok = hmac.compare_digest(str(given).encode(), PASSWORD.encode())
            if ok:
                fails.pop(who, None)
            else:
                fails.setdefault(who, []).append(now)
        if not ok:
            time.sleep(1)
            raise Oops("That password isn't right.", 403)
        self.send(200, b"{}", extra=[self.cookie()])

    def cookie(self):
        until = str(int(time.time() + DAYS * 86400))
        secure = "; Secure" if self.headers.get("X-Forwarded-Proto") == "https" else ""
        return "Set-Cookie", f"{COOKIE}={until}.{sign(until)}; Path=/; Max-Age={DAYS * 86400}; HttpOnly; SameSite=Lax{secure}"

    def handle_one(self, post):
        url = urllib.parse.urlsplit(self.path)
        try:
            if post:
                size = int(self.headers.get("Content-Length") or 0)
                if size > 100_000:
                    self.close_connection = True
                    raise Oops("Too big", 413)
                raw = self.rfile.read(size)
            if url.path == "/healthz":
                return self.send(200, b"ok", "text/plain")
            if url.path == "/manifest.json":
                return self.send(200, MANIFEST, "application/manifest+json", "max-age=3600")
            if url.path in IMAGES:
                with open(HERE + url.path, "rb") as f:
                    return self.send(200, f.read(), IMAGES[url.path], "max-age=86400")
            if not post and url.path == "/":
                with open(os.path.join(HERE, "index.html" if PASSWORD else "setup.html"), "rb") as f:
                    page = f.read()
                # Opening the app starts the sign-in period over.
                return self.send(200, page, "text/html; charset=utf-8", "no-store", [self.cookie()] if self.allowed() else ())
            # Other web sites can't add this header, so they can't trigger actions.
            if post and self.headers.get("X-Bettarr") != "1":
                raise Oops("Blocked", 403)
            if not PASSWORD:
                if post and url.path == "/api/setup":
                    setup(json.loads(raw))
                    return self.send(200, b"{}", extra=[self.cookie()])
                raise Oops("Finish the setup first.", 401)
            if post and url.path == "/api/login":
                return self.login(json.loads(raw).get("password", ""))
            if not self.allowed():
                raise Oops("Please sign in.", 401)
            if post:
                return self.send(200, json.dumps(route_post(url.path, json.loads(raw))).encode())
            m = re.fullmatch(r"/poster/(radarr|sonarr)/(\d+)", url.path)
            if m:
                content, kind = poster(m[1], int(m[2]))
                return self.send(200, content, kind, "private, max-age=86400")
            result = route_get(url.path, dict(urllib.parse.parse_qsl(url.query)))
            self.send(200, json.dumps(result).encode())
        except Oops as e:
            self.send(e.status, json.dumps({"error": str(e)}).encode())
        except (KeyError, ValueError, TypeError, AttributeError) as e:
            print("Unexpected:", url.path, repr(e), flush=True)
            self.send(400, json.dumps({"error": "Something in that request or answer wasn't understood."}).encode())
        except (BrokenPipeError, ConnectionResetError):
            self.close_connection = True

    def do_GET(self):
        self.handle_one(False)

    def do_POST(self):
        self.handle_one(True)

    def log_message(self, fmt, *args):
        pass


if __name__ == "__main__":
    if PASSWORD == "change-this-password" or 0 < len(PASSWORD) < 10:
        raise SystemExit("Set APP_PASSWORD in the yml file to your own password, 10 characters or more.")
    features.init(sys.modules[__name__])
    if not PASSWORD:
        print(f"First-time setup: open Bettarr in your browser and enter the setup code {SETUP_CODE}", flush=True)
    port = int(os.environ.get("PORT", "8095"))
    print(f"Bettarr is running on port {port}", flush=True)
    ThreadingHTTPServer(("0.0.0.0", port), Handler).serve_forever()

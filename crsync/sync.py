"""One-time bootstrap and daily refresh. Only the compiled CLI talks to Crunchyroll."""

import os, sys, time, json, gzip, hashlib, re, sqlite3, unicodedata, urllib.request, urllib.error
from pathlib import Path
from collections import Counter
import source as src

BASE = Path(__file__).resolve().parent
SEED = "4ea7b87282ab224bd1fdb5aa944aff52032890fd94ce10a1da106d0474c27101"
DAY = 86400
REPORT = {"issues": {}, "updates": Counter()}
BLOCK = {"GXYZ123", "G24H1VVJQ", "G6XJHE8GZ", "G6190VXEY", "G68VDQ776", "GZJH3DXQD"}


def js(x):
    return json.dumps(
        x, ensure_ascii=False, allow_nan=False, separators=(",", ":"), sort_keys=True
    )


def sha(x):
    return hashlib.sha256(x.encode()).hexdigest()


def require(ok, code):
    if not ok:
        raise src.Stop(code)


def fold(x):
    return " ".join(unicodedata.normalize("NFKC", x or "").casefold().split())


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **kw):
        return None


class D1:
    def __init__(self):
        account = os.environ.pop("CF_ACCOUNT_ID", "").strip()
        database = os.environ.pop("CF_DATABASE_ID", "").strip()
        self.token = os.environ.pop("CF_D1_TOKEN", "").strip()
        require(
            re.fullmatch("[a-fA-F0-9]{32}", account)
            and re.fullmatch("[0-9a-fA-F-]{36}", database)
            and self.token,
            "check_Cloudflare_secrets",
        )
        self.url = f"https://api.cloudflare.com/client/v4/accounts/{account}/d1/database/{database}/query"
        self.opener = urllib.request.build_opener(NoRedirect())
        self.last = 0
        self.writes = self.reads = 0

    def __call__(self, sql, args=()):
        require(self.writes < 80000 and self.reads < 4000000, "local_usage_guard")
        # D1's REST API accepts string parameters. SQL casts numeric values when needed.
        body = js({"sql": sql, "params": list(map(str, args))}).encode()
        req = urllib.request.Request(
            self.url,
            body,
            {
                "Content-Type": "application/json",
                "Authorization": "Bearer " + self.token,
            },
        )
        for attempt in range(3):
            time.sleep(max(0, self.last + 0.35 - time.monotonic()))
            self.last = time.monotonic()
            try:
                with self.opener.open(req, timeout=65) as f:
                    result = json.load(f)
            except urllib.error.HTTPError as e:
                if e.code == 429:
                    raise src.Stop("D1_rate_limit")
                if e.code not in (500, 502, 503, 504):
                    raise src.Stop("D1_HTTP_" + str(e.code))
            except (TimeoutError, urllib.error.URLError, ConnectionError):
                pass
            else:
                if not result.get("success"):
                    codes = [
                        str(e.get("code", "unknown"))
                        for e in result.get("errors", [])
                        if isinstance(e, dict)
                    ]
                    raise src.Stop("D1_rejected_" + ",".join(codes))
                x = result["result"][0]
                require(x.get("success", True), "D1_statement_failed")
                meta = x.get("meta", {})
                self.writes += meta.get("rows_written", 0)
                self.reads += meta.get("rows_read", 0)
                REPORT.update(
                    rows_written=self.writes,
                    rows_read=self.reads,
                    db_bytes=meta.get("size_after"),
                )
                return x.get("results", [])
            time.sleep(3**attempt)
        raise src.Stop("D1_network")


class Local:
    def __init__(self):
        self.cx = sqlite3.connect(":memory:")
        self.cx.row_factory = sqlite3.Row
        self.cx.execute("pragma foreign_keys=on")

    def __call__(self, sql, args=()):
        return [dict(r) for r in self.cx.execute(sql, list(map(str, args)))]


def state(db):
    data = db("SELECT * FROM cr_state WHERE id=1")
    require(
        data and data[0]["version"] in (1, 2) and data[0]["region"] == "US", "wrong_database"
    )
    return data[0]


def schema(db):
    tables = {
        r["name"]
        for r in db(
            "SELECT name FROM sqlite_master WHERE type IN ('table','view') AND name NOT LIKE 'sqlite_%' AND name NOT LIKE '_cf_%' AND name NOT LIKE 'd1_migrations'"
        )
    }
    require(
        tables <= {"cr_series", "cr_seasons", "cr_state", "cr_catalog", "cr_episodes"},
        "use_a_dedicated_empty_database",
    )
    for sql in (BASE / "schema.sql").read_text().split(";"):
        if sql.strip():
            db(sql)
    db("INSERT OR IGNORE INTO cr_state(id,version,region) VALUES(1,1,'US')")
    return state(db)


def purge_ratings(db):
    """Clean legacy documents once. Never touch queue state or availability."""
    st = state(db)
    require(st["ready"] == 1, "run_setup_first")
    if st["version"] == 2:
        return "already_cleaned"
    # Only top-level audience fields were accepted in v1. The rating inside
    # extended_maturity_rating is an age classification and must survive.
    removed = saved = 0
    for table in ("cr_series", "cr_seasons"):
        detail = table == "cr_seasons"
        predicate = "json_type(doc,'$.rating') IS NOT NULL"
        if detail:
            predicate += """ OR EXISTS (SELECT 1 FROM json_each(episodes) AS e
                             WHERE json_type(e.value,'$.rating') IS NOT NULL)"""
        cols = "id,doc,fingerprint" + (",episodes" if detail else "")
        cursor = ""
        while True:
            rows = db(f"SELECT {cols} FROM {table} WHERE id>? AND ({predicate}) "
                      f"ORDER BY id LIMIT {1 if detail else 60}", (cursor,))
            if not rows:
                break
            updates = []
            for row in rows:
                cursor = row["id"]
                doc = json.loads(row["doc"])
                doc.pop("rating", None)
                new = js(doc)
                old = row["doc"]
                text = new
                ep = None
                if detail:
                    arr = json.loads(row["episodes"])
                    for entry in arr:
                        entry.pop("rating", None)
                    ep = js(arr)
                    text += "\n" + ep
                    old += "\n" + row["episodes"]
                saved += len(old.encode()) - len(text.encode())
                updates.append([cursor, row["fingerprint"], new, sha(text), ep])
            extra = ",episodes=json_extract(p.value,'$[4]')" if detail else ""
            db(f"""UPDATE {table} AS target
                    SET doc=json_extract(p.value,'$[2]'),
                        fingerprint=json_extract(p.value,'$[3]'){extra}
                    FROM json_each(?) AS p
                    WHERE target.id=json_extract(p.value,'$[0]')
                      AND target.fingerprint=json_extract(p.value,'$[1]')""",
               (js(updates),))
            removed += len(rows)
            if len(rows) < (1 if detail else 60):
                break
        remaining = db(f"SELECT count(*) AS n FROM {table} WHERE {predicate}")[0]["n"]
        require(remaining == 0, "rating_cleanup_incomplete")
    db("UPDATE cr_state SET version=2 WHERE id=1 AND version=1")
    REPORT.update(cleaned_rows=removed, logical_bytes_removed=saved, remaining_rating_rows=0)
    return "ratings_removed"


def sig(x):
    return sha(
        js(
            {
                k: x.get(k)
                for k in (
                    "season_count",
                    "episode_count",
                    "audio_locales",
                    "subtitle_locales",
                    "is_simulcast",
                    "availability_notes",
                )
            }
        )
    )


def series(x, due, issue=""):
    doc = js(x)
    return [
        x["id"],
        x.get("title") or "",
        fold(x.get("title")),
        x.get("series_launch_year"),
        doc,
        sha(doc),
        sig(x),
        due,
        issue,
        int(
            x["id"] in BLOCK
            or x.get("excluded", False)
            or not re.fullmatch("[A-Z0-9]{9,64}", x["id"])
        ),
    ]


def season(x, episodes):
    d = js(x)
    ep = js(episodes)
    require(len(d.encode()) + len(ep.encode()) < 1800000, "season_too_large")
    return [x["id"], x["series_id"], x.get("title") or "", d, ep, sha(d + "\n" + ep)]


def batches(db, kind, rows, seed=False):
    if kind == "series":
        table = "cr_series"
        fields = "id,title,search_key,year,doc,fingerprint,signal,due,issue,blocked"
        update = """title=excluded.title,search_key=excluded.search_key,year=excluded.year,doc=excluded.doc,
  fingerprint=excluded.fingerprint,signal=excluded.signal,blocked=excluded.blocked,misses=0,missing_at=0,
  due=CASE WHEN cr_series.signal<>excluded.signal OR cr_series.misses>0 THEN -2 ELSE cr_series.due END
  WHERE cr_series.fingerprint<>excluded.fingerprint OR cr_series.misses>0 OR cr_series.blocked<>excluded.blocked"""
    else:
        table = "cr_seasons"
        fields = "id,series_id,title,doc,episodes,fingerprint"
        update = """title=excluded.title,doc=excluded.doc,episodes=excluded.episodes,
  fingerprint=excluded.fingerprint,active=1 WHERE cr_seasons.series_id=excluded.series_id
  AND (cr_seasons.fingerprint<>excluded.fingerprint OR cr_seasons.active=0)"""
    select = ",".join(
        "json_extract(value,'$[" + str(i) + "]')" for i in range(len(fields.split(",")))
    )
    sql = (
        f"INSERT INTO {table}({fields}) SELECT {select} FROM json_each(?) WHERE 1 ON CONFLICT(id) DO "
        + ("NOTHING" if seed else "UPDATE SET " + update)
    )

    def send(batch):
        db(sql, ("[" + ",".join(batch) + "]",))
        REPORT["updates"][kind + "_submitted"] += len(batch)

    batch = []
    size = 0
    for row in rows:
        text = js(row)
        n = len(text.encode())
        require(n < 1950000, "oversize_bound_value")
        if batch and (size + n > 350000 or len(batch) >= 96):
            send(batch)
            batch = []
            size = 0
        batch.append(text)
        size += n
    if batch:
        send(batch)


def counts(db):
    x = db("""SELECT (SELECT count(*) FROM cr_series) AS series,count(*) AS seasons,
 coalesce(sum(json_array_length(episodes)),0) AS episodes FROM cr_seasons""")[0]
    REPORT["stored"] = x
    return x


def bootstrap(db):
    path = BASE / "seed.gz"
    require(hashlib.sha256(path.read_bytes()).hexdigest() == SEED, "invalid_seed")
    if schema(db)["ready"]:
        counts(db)
        return "already_initialized"
    pre = {
        k: {v["id"]: v["fingerprint"] for v in db(f"SELECT id,fingerprint FROM cr_{k}")}
        for k in ("series", "seasons")
    }
    expected = {"series": {}, "seasons": {}}
    with gzip.open(path, "rt") as f:

        def stream(kind):
            for l in f:
                tag, priority, x = json.loads(l)
                if kind != tag:
                    continue
                if tag == "series":
                    row = series(
                        x, -1 if priority else 0, "seed_review" if priority else ""
                    )
                    finger = row[5]
                else:
                    row = season(x, x.pop("episodes", []))
                    finger = row[-1]
                key = "series" if tag == "series" else "seasons"
                expected[key][row[0]] = finger
                if row[0] not in pre[key]:
                    yield row

        batches(db, "series", stream("series"), True)
        f.seek(0)
        batches(db, "season", stream("season"), True)
    require(
        counts(db) == dict(series=2120, seasons=3001, episodes=46572), "incomplete_seed"
    )
    for k in expected:
        got = {
            v["id"]: v["fingerprint"] for v in db(f"SELECT id,fingerprint FROM cr_{k}")
        }
        require(expected[k] == got, "seed_key_mismatch")
    db("UPDATE cr_state SET ready=1,version=2 WHERE id=1")
    return "initialized"


def pack(x):
    bases = []
    variants = []
    for a in x.pop("artwork", []):
        w, h = a.get("width"), a.get("height")
        u = a["url"]
        base = u.replace(f"/{w}x{h}/", "/{size}/", 1)
        if base not in bases:
            bases.append(base)
        variants.append([a["kind"], bases.index(base), w, h])
    if variants:
        x["artwork"] = {"bases": bases, "variants": variants}
    if not x.get("versions"):
        x.pop("versions", None)
    return x


def fetch(kind, parent, region):
    if parent != "ROOT" and not re.fullmatch("[A-Z0-9]{9,64}", parent):
        raise src.Skip("unsupported_id")
    args = {
        "series": ["--show-list-raw"],
        "season": ["--show-raw", parent],
        "episode": ["--season-raw", parent],
    }[kind]
    for attempt in range(2):
        try:
            time.sleep(1.25)
            out, c = src.invoke(args, 450 if kind == "series" else 85)
            require(c == region, "region_changed")
            result = src.parse(out, kind, parent)
            break
        except src.Skip as e:
            if str(e) != "transient" or attempt or kind == "series":
                raise
            time.sleep(15)
    if result["problems"]:
        REPORT["issues"][kind + "_" + parent] = dict(result["problems"])
    if set(result["problems"]) - {"no_exportable_artwork", "duplicate_id"}:
        raise src.Skip("invalid_records")
    if kind == "series":
        duplicates = result.get("duplicate_ids", [])
        require(not result["problems"].get("duplicate_id") or duplicates,
                "update_source_py_for_duplicate_tracking")
        REPORT["duplicate_series_ids"] = duplicates
    return [pack(x) for x in result["rows"]]


def refresh(db, sid, region, old, deadline):
    rows = fetch("season", sid, region)
    live = []
    miss = []
    for s in rows:
        if s["excluded"]:
            continue
        if time.time() > deadline:
            raise src.Stop("time_budget")
        tid = s["id"]
        prev = old.get(tid)
        if prev and prev["series_id"] != sid:
            raise src.Skip("parent_collision")
        try:
            eps = fetch("episode", tid, region)
            if any(e.get("series_id") and e["series_id"] != sid for e in eps):
                raise src.Skip("wrong_series")
            kept = [e for e in eps if not e["excluded"]]
            for e in kept:
                e["series_id"] = sid
            if not kept:
                raise src.Skip("no_eligible_episodes")
            if prev and len(kept) < prev["n"]:
                raise src.Skip("episode_count_shrank")
            row = season(s, kept)
            if not prev or row[-1] != prev["fingerprint"] or not prev["active"]:
                if prev:
                    existing = db(
                        "SELECT json_group_array(json_extract(e.value,'$.id')) AS ids FROM cr_seasons t,json_each(t.episodes) e WHERE t.id=?",
                        (tid,),
                    )
                    if existing:
                        before = set(json.loads(existing[0]["ids"]))
                        after = {e["id"] for e in kept}
                        if before - after:
                            raise src.Skip("episode_membership_changed")
                batches(db, "season", [row])
                old[tid] = dict(
                    series_id=sid, n=len(kept), fingerprint=row[-1], active=1
                )
            live.append(tid)
        except src.Skip as e:
            if str(e) in ("cli_failed", "transient") and len(miss) >= 3:
                raise src.Stop("repeated_episode_failures")
            REPORT["issues"]["episode_" + tid] = str(e)
            miss.append(tid)
    if miss:
        raise src.Skip("partial_seasons")
    if not live:
        raise src.Skip("no_eligible_seasons")
    if any(
        v["series_id"] == sid and v["active"] and tid not in live
        for tid, v in old.items()
    ):
        raise src.Skip("season_membership_changed")


def sync(db, reader=None):
    REPORT["duplicate_series_ids"] = []
    REPORT["issues"].pop("series_ROOT", None)
    st = state(db)
    require(st["ready"] == 1, "run_setup_first")
    now = int(time.time())
    deadline = int(os.getenv("START_EPOCH", now)) + 330 * 60
    if st["version"] == 1:
        purge_ratings(db)
    if reader is None:
        token = os.environ.pop("CR_ETP_RT", "").strip().removeprefix("etp_rt=")
        require(
            token and ";" not in token and not any(c.isspace() for c in token),
            "missing_secret",
        )
        _, country = src.invoke(["--token", token], 90)
        require(country == st["region"], "region_changed")
        rows = fetch("series", "ROOT", country)
    else:
        rows = reader
    prior = {
        v["id"]: v
        for v in db("SELECT id,fingerprint,signal,misses,blocked FROM cr_series")
    }
    seen = {x["id"] for x in rows}
    require(
        len(rows) == len(seen)
        and len(rows) >= 1900
        and len(seen & prior.keys())
        >= 0.90 * sum(v["misses"] < 2 for v in prior.values()),
        "inventory_guard",
    )
    warnings = REPORT["issues"].get("series_ROOT", {})
    REPORT["inventory_warnings"] = warnings
    duplicates = set(REPORT["duplicate_series_ids"])
    # Even the first record of a duplicated ID may be wrong.
    skip = duplicates | {x["id"] for x in rows if not x.get("title") or not x.get("artwork")}
    REPORT["held_listings"] = len(skip)
    REPORT["absence_tracking_paused"] = bool(warnings or skip)
    require(len(seen - skip) >= 1900 and len(skip) <= 0.05 * len(seen),
            "too_many_unusable_listings")
    changes = []
    for x in rows:
        sid = x["id"]
        if sid in skip:
            REPORT["issues"][sid] = "ambiguous_duplicate" if sid in duplicates else "bad_listing"
            continue
        r = series(x, -2)
        p = prior.get(sid)
        if not p or p["fingerprint"] != r[5] or p["misses"] or p["blocked"] != r[-1]:
            changes.append(r)
    batches(db, "series", changes)
    if not REPORT["absence_tracking_paused"] and now - st["last_scan"] > 20 * 3600:
        ids = [i for i in prior if i not in seen]
        if ids:
            db(
                "UPDATE cr_series SET misses=min(2,misses+1),missing_at=? WHERE id IN (SELECT value FROM json_each(?)) AND misses<2 AND missing_at<CAST(? AS INTEGER)",
                (now, js(ids), now - 20 * 3600),
            )
        db("UPDATE cr_state SET last_scan=? WHERE id=1", (now,))
    REPORT.update(discovered=len(rows), missing=len(prior.keys() - seen))
    old = {
        v["id"]: v
        for v in db(
            "SELECT id,series_id,active,fingerprint,json_array_length(episodes) n FROM cr_seasons"
        )
    }
    queue = db(
        "SELECT id,checked,issue,due FROM cr_series WHERE blocked=0 AND misses=0 AND due<=CAST(? AS INTEGER) ORDER BY due,checked,id",
        (now,),
    )
    eligible = seen - skip
    queue = [item for item in queue if item["id"] in eligible]
    REPORT["queued"] = len(queue)
    consecutive = 0
    for item in queue[:180]:
        if time.time() > deadline:
            raise src.Stop("time_budget")
        sid = item["id"]
        if sid not in seen:
            continue
        try:
            refresh(db, sid, st["region"], old, deadline)
            issue = ""
            next_due = now + 14 * DAY
            consecutive = 0
        except src.Skip as e:
            issue = str(e)
            REPORT["issues"][sid] = issue
            next_due = (
                now
                + (7 if issue in ("empty_or_unparsed", "no_eligible_seasons") else 1)
                * DAY
            )
            consecutive = consecutive + 1 if issue in ("cli_failed", "transient") else 0
        db(
            "UPDATE cr_series SET due=?,checked=?,issue=? WHERE id=?",
            (next_due, now, issue, sid),
        )
        REPORT["updates"]["checked"] += 1
        if consecutive >= 4:
            raise src.Stop("repeated_cli_failure")
    counts(db)
    return "synced_with_review" if REPORT["issues"] else "synced"


def main():
    status = "failed"
    started = time.time()
    try:
        db = D1()
        mode = sys.argv[1]
        if mode == "setup":
            status = bootstrap(db)
        elif mode == "remove_ratings":
            status = purge_ratings(db)
        elif mode == "sync":
            status = sync(db)
        elif mode == "verify":
            require(state(db)["ready"], "uninitialized")
            counts(db)
            status = "verified"
        else:
            raise src.Stop("bad_mode")
        REPORT["visible"] = db("SELECT count(*) AS n FROM cr_catalog")[0]["n"]
        REPORT["review_queue"] = db(
            "SELECT count(*) AS n FROM cr_series WHERE issue<>''"
        )[0]["n"]
    except (src.Stop, src.Skip) as exc:
        REPORT["reason"] = str(exc)
        status = "failed"
    except Exception as e:
        REPORT["reason"] = type(e).__name__
        status = "failed"
    if "series_ROOT" in REPORT["issues"]:
        REPORT["inventory_warnings"] = REPORT["issues"]["series_ROOT"]
    REPORT.update(status=status, seconds=round(time.time() - started, 1))
    Path("production-report.json").write_text(json.dumps(REPORT, indent=2))
    lines = [
        "## Crunchyroll production",
        "",
        *["**" + k + "** " + str(v) + "\n" for k, v in REPORT.items() if k != "issues"],
        "Review events " + str(len(REPORT["issues"])),
    ]
    print("\n".join(lines))
    if os.getenv("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a") as f:
            print("\n".join(lines), file=f)
    return int(status == "failed")


if __name__ == "__main__":
    sys.exit(main())

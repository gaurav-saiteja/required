"""Read-only catalog collector. All persisted metadata passes a field allowlist."""

import collections as C
import gzip, hashlib, json, os, re, shutil, signal, statistics, subprocess, sys, time
from pathlib import Path
from urllib.parse import urlsplit

ROOT = Path(os.environ.get("WORK", "work")).resolve()
STATE = ROOT / "state"
OUT = ROOT / "export"
BIN = ROOT / "multi-downloader-nx-linux-x64-cli/aniDL"
SCHEMA = 1
ID = re.compile("[A-Za-z0-9][A-Za-z0-9_-]{0,63}")
FIELDS = """title slug slug_title type identifier external_id production_episode_id
series_id season_id season_number season_sequence_number episode episode_number sequence_number
duration_ms series_launch_year release_year season_count episode_count episode_air_date upload_date
premium_available_date free_available_date availability_notes is_mature is_subbed is_dubbed
is_simulcast is_premium_only is_clip is_special is_movie is_offline_available audio_locale
original_audio_locale audio_locales subtitle_locales maturity_ratings extended_maturity_rating
content_descriptors categories genres keywords tags rating""".split()
VERSION = "guid id media_guid audio_locale original is_premium_only subtitle_locales season_guid".split()
EXCLUDE = re.compile(
    r"\b(music videos?|concerts?|live[ -]action|trailers?|behind[ -]the[ -]scenes|promo(?:tional)? videos?)\b",
    re.I,
)
PRIVATE = re.compile(
    r"(?i)bearer\s+|etp_rt=|(?:access|refresh)_token|[\w.+-]+@[\w.-]+\.\w+|https?://"
)


class Stop(Exception):
    pass


class Skip(Exception):
    pass


class Limit(Stop):
    def __init__(self, log):
        super().__init__("rate_limit")
        h = re.search(r"(?im)retry-after\s*:\s*([^\r\n]+)", log)
        # Unknown date format or a long wait means preserve the checkpoint and stop.
        self.wait = (
            900
            if not h
            else (
                max(900, int(h[1]))
                if h[1].strip().isdigit() and len(h[1]) < 8
                else 86400
            )
        )


def encode(x):
    return json.dumps(
        x, ensure_ascii=True, separators=(",", ":"), allow_nan=False
    ).encode()


def digest(b):
    return hashlib.sha256(b).hexdigest()


def save(p, data):
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    tmp.write_bytes(data)
    tmp.replace(p)


def safe(x, depth=0):
    if depth > 5:
        return None
    if isinstance(x, str):
        return None if PRIVATE.search(x) else x
    if isinstance(x, list):
        return [safe(i, depth + 1) for i in x]
    if isinstance(x, dict):
        return {
            k: safe(v, depth + 1)
            for k, v in x.items()
            if k
            in (
                "id",
                "name",
                "title",
                "slug",
                "slug_title",
                "label",
                "value",
                "type",
                "average",
                "total",
                "count",
                "total_count",
                "rating",
                "stars",
                "display_name",
                "localization",
                "description_short",
                "unit",
                "rating_count",
            )
            or re.fullmatch(r"[1-5](?:s|_star)?", k)
        }
    return x if type(x) in (int, float, bool) else None


def artwork(obj):
    if not isinstance(obj, dict):
        return

    def walk(x):
        if isinstance(x, list):
            for item in x:
                yield from walk(item)
        elif isinstance(x, dict):
            link = x.get("source") or x.get("url")
            if isinstance(link, str):
                try:
                    u = urlsplit(link)
                except ValueError:
                    return
                if (
                    u.scheme == "https"
                    and u.hostname
                    and not u.username
                    and not u.password
                    and not u.query
                    and not u.fragment
                    and "@" not in link
                ):
                    yield dict(
                        url=link,
                        **{
                            k: x[k]
                            for k in ("width", "height")
                            if type(x.get(k)) == int
                        },
                    )
            else:
                for item in x.values():
                    yield from walk(item)

    for key, val in obj.items():
        if re.fullmatch("[a-zA-Z_0-9-]{1,48}", key):
            for art in walk(val):
                yield dict(kind=key, **art)


def normalize(r, kind, parent):
    rid = r.get("id")
    if not isinstance(rid, str) or not ID.fullmatch(rid):
        raise Skip("invalid_id")
    meta = r.get(kind + "_metadata")
    m = {**r, **meta} if isinstance(meta, dict) else r
    link = {"season": "series_id", "episode": "season_id"}.get(kind)
    if link and m.get(link) and m[link] != parent:
        raise Skip("parent_mismatch")
    item = {k: safe(m[k]) for k in FIELDS if k in m}
    item["id"] = rid
    if link:
        item[link] = parent
    if kind == "series":
        item["description"] = safe(m.get("description"))
    item["artwork"] = list(artwork(m.get("images")))
    vs = m.get("versions") or []
    if not isinstance(vs, list) or any(not isinstance(v, dict) for v in vs):
        raise Skip("version_shape")
    item["versions"] = [{k: safe(v[k]) for k in VERSION if k in v} for v in vs]
    title = str(item.get("title") or "")
    item["excluded"] = bool(
        EXCLUDE.search(title)
        or m.get("is_clip")
        or m.get("type")
        in ("music_video", "musicVideo", "concert", "trailer", "live_action")
    )
    tags = []
    for name, pat in [
        ("movie", r"\b(movie[s]?|film[s]?)\b"),
        ("extra", r"\b(OVA|OAD|ONA|bonus|recap|prologue|specials?)\b"),
        ("edition", r"\b(special edition|remaster(?:ed)?|uncut|director.s cut)\b"),
    ]:
        if re.search(pat, title, re.I):
            tags.append(name)
    if re.search(
        r"(?i)\b(?:music videos?|concerts?|trailers?|live[ -]action|behind[ -]the[ -]scenes)\b",
        str(item.get("genres") or ""),
    ):
        item["excluded"] = True
    if type(m.get("duration_ms")) in (int, float) and m["duration_ms"] >= 3600000:
        tags.append("long_form")
    if m.get("is_movie"):
        tags.append("movie_flag")
    if m.get("is_special"):
        tags.append("special_flag")
    if kind == "episode" and (
        m.get("episode_number") is None or "." in str(m.get("episode", ""))
    ):
        tags.append("irregular_number")
    item["hints"] = tags
    return item


def parse(out, kind, parent):
    rows = []
    seen = set()
    hints = C.Counter()
    problems = C.Counter()
    for line in out.split("\n"):
        line = re.sub(
            r"^(?:\[[^\]]{1,40}\]\s*)+(?=\{)", "", line.strip().lstrip("\ufeff")
        )
        if not line.startswith("{"):
            continue
        try:
            r = json.loads(line)
            x = normalize(r, kind, parent)
            if x["id"] in seen:
                raise Skip("duplicate_id")
            seen.add(x["id"])
            for m in (r, r.get(kind + "_metadata")):
                if isinstance(m, dict):
                    for k in m:
                        if re.fullmatch("[a-zA-Z_0-9-]{1,48}", k) and re.search(
                            "categor|genre|tag|image|keyword|poster|banner|rating",
                            k,
                            re.I,
                        ):
                            hints[k] += 1
            if r.get("images") and not x["artwork"]:
                problems["no_exportable_artwork"] += 1
            rows.append(x)
        except Skip as e:
            problems[str(e)] += 1
        except (ValueError, TypeError, AttributeError):
            problems["malformed_record"] += 1
    if not rows:
        raise Skip("empty_or_unparsed")
    return dict(rows=rows, problems=problems, field_hints=hints)


def check_output(stdout, stderr, code):
    out = re.sub(r"\x1b\[[0-9;]*m", "", stdout)
    log = "\n".join(
        l
        for l in (out + "\n" + stderr).split("\n")
        if not l.lstrip().startswith(("{", '"', "[{"))
    )
    if re.search(
        r"(?im)too many requests|rate limit(?:ed| exceeded)|(?:HTTP(?:/[\d.]+)?(?: error)?|status(?: code)?|response code|HTTPError)[:= ]+429\b|^\s*429\s*$",
        log,
    ):
        raise Limit(log)
    if re.search(
        r"(?i)access denied|challenge-platform|403 forbidden|401 unauthorized|authentication required|token refresh failed|anonymous authentication|USER: Anonymous|authentication failed|profile failed|no access token|authentication CMS token failed",
        log,
    ):
        raise Stop("access_or_auth")
    if re.search(r"(?i)show list request failed", log):
        raise Stop("incomplete_inventory")
    if re.search(
        r"(?i)timed? ?out|ECONNRESET|EAI_AGAIN|HTTP(?:/[\d.]+)? 50[0234]", log
    ):
        raise Skip("transient")
    if code or re.search(
        r"(?i)request failed|unknown option|invalid value entered|can.t save token", log
    ):
        raise Skip("cli_failed")
    if not re.search(r"USER: .+ \(.+\)", log):
        raise Stop("unconfirmed_profile")
    c = re.search(r"Your Country: ([A-Z]{2})\b", log)
    if not c:
        raise Stop("unconfirmed_country")
    return out, c[1]


def invoke(args, timeout):
    try:
        p = subprocess.run(
            [BIN, "--service", "crunchy", *args],
            cwd=BIN.parent,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            errors="replace",
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        raise Skip("transient")
    return check_output(p.stdout, p.stderr, p.returncode)


def key(kind, parent):
    return kind + "_" + parent


def store(folder, k, obj):
    data = gzip.compress(encode(obj), compresslevel=4, mtime=0)
    path = folder / (k + "." + digest(data) + ".json.gz")
    save(path, data)
    return path


def load(p):
    b = p.read_bytes()
    if digest(b) != p.name.split(".")[-3]:
        raise Stop("checkpoint_checksum")
    obj = json.loads(gzip.decompress(b))
    if (
        obj["schema"] != SCHEMA
        or key(obj["kind"], obj["parent"]) != p.name.split(".")[0]
    ):
        raise Stop("checkpoint_mismatch")
    return obj


def index():
    idx = {}
    for f in STATE.glob("*/*.json.gz"):
        k = f.name.split(".")[0]
        if (
            not re.fullmatch(r"(series_ROOT|(?:season|episode)_[a-zA-Z0-9_-]{1,64})", k)
            or k in idx
        ):
            raise Stop("checkpoint_conflict")
        idx[k] = f
    return idx


def tasks(idx):
    yield "series", "ROOT"
    if "series_ROOT" not in idx:
        return
    for series in load(idx["series_ROOT"])["rows"]:
        if series["excluded"]:
            continue
        sid = series["id"]
        yield "season", sid
        if key("season", sid) in idx:
            for season in load(idx[key("season", sid)])["rows"]:
                if not season["excluded"]:
                    yield "episode", season["id"]


def status(s):
    save(ROOT / "status.json", encode(s))
    print(
        "Stage",
        s.get("stage"),
        "state",
        s["reason"],
        "completed tasks",
        s.get("done", 0),
        "failed",
        len(s.get("failed", {})),
        flush=True,
    )
    if os.getenv("GITHUB_ENV") and s["reason"] != "next":
        with open(os.environ["GITHUB_ENV"], "a") as f:
            print("COLLECT_STOP=yes", file=f)


def collect(stage):
    token = os.environ.pop("CR_ETP_RT", "").strip().removeprefix("etp_rt=")
    start = time.time()
    previous = ROOT / "status.json"
    s = (
        json.loads(previous.read_bytes())
        if previous.exists()
        else dict(
            start=int(os.getenv("START_EPOCH", start)),
            failed={},
            retries=0,
            cache_hit=os.getenv("HIT") == "true",
            limit_events=0,
        )
    )
    s.update(stage=stage, reason="next")
    folder = STATE / str(stage)
    folder.mkdir(parents=True, exist_ok=True)
    signal.signal(signal.SIGTERM, lambda *_: (_ for _ in ()).throw(Stop("terminated")))
    try:
        idx = index()
        s["done"] = len(idx)
        if stage == 0:
            if os.environ.get("RESUME") and "series_ROOT" not in idx:
                raise Stop("missing_resume_inventory")
            if idx and "series_ROOT" not in idx:
                raise Stop("missing_inventory")
            for path in idx.values():
                load(path)
            if not token or ";" in token or any(c.isspace() for c in token):
                raise Stop("missing_or_invalid_secret")
            if (
                subprocess.check_output(
                    [BIN, "--version"],
                    cwd=BIN.parent,
                    stderr=subprocess.DEVNULL,
                    timeout=20,
                ).strip()
                != b"5.8.8"
            ):
                raise Stop("wrong_binary")
            _, s["country"] = invoke(["--token", token], 90)
            if idx and load(idx["series_ROOT"])["country"] != s["country"]:
                raise Stop("resume_region_changed")
            s["resumed_tasks"] = len(idx)
        if s.get("cooldown_until"):
            wait = max(0, s.pop("cooldown_until") - time.time())
            if time.time() + wait + 120 >= s["start"] + 330 * 60:
                raise Stop("rate_limit_budget")
            print("Waiting for service cooldown", round(wait), "seconds", flush=True)
            time.sleep(wait)
        end = min(s["start"] + 330 * 60, start + (600 if stage == 0 else 32 * 60))
        for kind, parent in tasks(idx):
            k = key(kind, parent)
            if k in idx or k in s["failed"]:
                continue
            if stage == 0 and kind != "series":
                break
            if time.time() + 100 > end:
                if end == s["start"] + 330 * 60:
                    s["reason"] = "budget"
                break
            if not re.fullmatch("[A-Z0-9]{9,64}", parent) and kind != "series":
                s["failed"][k] = "unsupported_cli_id"
                continue
            args = {
                "series": ["--show-list-raw"],
                "season": ["--show-raw", parent],
                "episode": ["--season-raw", parent],
            }[kind]
            s["last"] = k
            for attempt in range(2):
                try:
                    if shutil.disk_usage(ROOT).free < 512 * 1024**2:
                        raise Stop("low_disk")
                    time.sleep(1.25)
                    t = time.monotonic()
                    out, country = invoke(args, 450 if kind == "series" else 85)
                    if country != s["country"]:
                        raise Stop("region_changed")
                    obj = parse(out, kind, parent)
                    if kind == "series" and len(obj["rows"]) < 1900:
                        s["below_reference"] = True
                    obj.update(
                        kind=kind,
                        parent=parent,
                        country=country,
                        schema=SCHEMA,
                        seconds=round(time.monotonic() - t, 3),
                        at=int(time.time()),
                    )
                    idx[k] = store(folder, k, obj)
                    s["done"] += 1
                    s["consecutive_errors"] = 0
                    if s["done"] % 50 == 0:
                        print("Saved", s["done"], "tasks", flush=True)
                    break
                except Skip as exc:
                    if (
                        str(exc) == "transient"
                        and attempt == 0
                        and time.time() + 120 < end
                        and kind != "series"
                    ):
                        s["retries"] += 1
                        time.sleep(15)
                        continue
                    s["failed"][k] = str(exc)
                    s["consecutive_errors"] = s.get("consecutive_errors", 0) + 1
                    if kind == "series" or s["consecutive_errors"] >= 5:
                        raise Stop("repeated_or_inventory_failure")
                    break
        else:
            s["reason"] = "exhausted"
    except Limit as e:
        s["limit_events"] += 1
        s["reason"] = "rate_limit"
        if (
            stage > 0
            and stage < 10
            and s["limit_events"] == 1
            and time.time() + e.wait + 120 < s["start"] + 330 * 60
        ):
            s.update(reason="next", cooldown_until=int(time.time()) + e.wait + 1)
    except (Stop, Skip) as e:
        s["reason"] = str(e)

    except Exception as e:
        s["reason"] = "collector_" + type(e).__name__
    status(s)


def verify(path, manifest):
    if set(manifest) != {p.name for p in path.glob("*.jsonl.gz")}:
        raise Stop("manifest_file_set")
    for name, info in manifest.items():
        if not re.fullmatch(r"[a-z_]+\.jsonl\.gz", name) or "/" in name:
            raise Stop("invalid_manifest")
        f = path / name
        if digest(f.read_bytes()) != info["sha256"]:
            raise Stop("export_checksum")
        size = count = 0
        with gzip.open(f, "rb") as stream:
            for line in stream:
                if not isinstance(json.loads(line), dict):
                    raise Stop("non_object")
                count += 1
                size += len(line)
        if size != info["json_bytes"] or count != info["rows"]:
            raise Stop("export_row_count")


def export(s, r):
    idx = index()
    timings = C.defaultdict(list)
    manifest = {}
    streams = {}

    def write(name, obj):
        name += ".jsonl.gz"
        if name not in streams:
            streams[name] = gzip.open(OUT / name, "wb", compresslevel=5)
            manifest[name] = dict(rows=0, json_bytes=0, max_row_bytes=0)
        data = encode(obj) + b"\n"
        streams[name].write(data)
        n = manifest[name]
        n["rows"] += 1
        n["json_bytes"] += len(data)
        n["max_row_bytes"] = max(n["max_row_bytes"], len(data))

    errors = C.Counter()
    notes = C.Counter()
    present = C.defaultdict(C.Counter)
    hints = C.defaultdict(C.Counter)
    ids = C.defaultdict(set)
    version_ids = C.defaultdict(set)
    art = C.Counter()
    langs = C.defaultdict(C.Counter)
    samples = {}
    counts = C.Counter()
    expected = {}
    actual = C.Counter()
    consumed = set()

    def problem(code, k, critical=False):
        (errors if critical else notes)[code] += 1
        write("review", dict(issue=code, source=k, critical=critical))

    if not idx.get("series_ROOT"):
        problem("no_inventory", "ROOT", True)
    parent_map = {}
    for kind, parent in tasks(idx):
        k = key(kind, parent)
        if k not in idx:
            problem(s.get("failed", {}).get(k, "pending"), k, True)
            continue
        if k in consumed:
            problem("shared_task", k, True)
            continue
        consumed.add(k)
        event = load(idx[k])
        if event["country"] != s.get("country"):
            raise Stop("checkpoint_country")
        timings[kind].append(event["seconds"])
        hints[kind].update(event["field_hints"])
        for code, n in event["problems"].items():
            for _ in range(n):
                problem(code, k, code != "no_exportable_artwork")
        counts[kind + "_raw"] += len(event["rows"])
        for row in event["rows"]:
            rid = row["id"]
            if row["excluded"]:
                write(
                    "excluded",
                    dict(kind=kind, parent=parent, id=rid, title=row.get("title")),
                )
                counts[kind + "_excluded"] += 1
                continue
            if rid in ids[kind]:
                problem("repeated_" + kind + "_id", rid, True)
                continue
            ids[kind].add(rid)
            if kind == "series":
                expected[rid] = (row.get("season_count"), row.get("episode_count"))
            if kind == "season":
                actual[("season", parent)] += 1
                parent_map[rid] = parent
            if kind == "episode":
                if not row.get("subtitle_locales"):
                    counts["episode_no_subtitle_list"] += 1
                if row.get("series_id") and row["series_id"] != parent_map.get(parent):
                    problem("wrong_series", rid, True)
                if not row.get("series_id"):
                    row["series_id"] = parent_map.get(parent)
                actual[("episode", row.get("series_id"))] += 1
                if not row.get("versions"):
                    problem("no_episode_versions", rid)
            if kind == "series" and row.get("type") not in ("series", None):
                problem("unusual_inventory_type", rid)
            if not row.get("title"):
                problem("missing_title", rid)
            if not row.get("artwork") and kind != "season":
                problem("missing_artwork", rid)
            if kind == "series" and not row.get("description"):
                problem("missing_description", rid)
            for h in row["hints"]:
                counts["candidate_" + h] += 1
                write(
                    "candidates",
                    dict(
                        kind=kind,
                        id=rid,
                        parent=parent,
                        title=row.get("title"),
                        hint=h,
                        duration_ms=row.get("duration_ms"),
                    ),
                )
            if kind not in samples or (row.get("hints") and len(samples) < 9):
                samples.setdefault(
                    kind
                    + (
                        "_" + row["hints"][0]
                        if row["hints"] and kind in samples
                        else ""
                    ),
                    row.copy(),
                )
            for field, value in row.items():
                if value not in (None, "", [], {}):
                    present[kind][field] += 1
            for name in ("audio_locales", "subtitle_locales"):
                for loc in row.get(name) or []:
                    if isinstance(loc, str):
                        langs[kind + "_" + name][loc] += 1
            for image in row.pop("artwork"):
                art[(image["kind"], image.get("width"), image.get("height"))] += 1
                write("artwork", dict(owner_kind=kind, owner_id=rid, **image))
            for i, v in enumerate(row.pop("versions")):
                guid = v.get("guid") or v.get("id")
                if not isinstance(guid, str) or not guid:
                    problem("missing_version_id", rid)
                elif guid in version_ids[kind]:
                    problem("repeated_version_id", rid)
                else:
                    version_ids[kind].add(guid)
                counts[kind + "_version_rows"] += 1
                if v.get("subtitle_locales"):
                    counts[kind + "_versions_with_subtitles"] += 1
                if isinstance(v.get("audio_locale"), str):
                    langs[kind + "_version_audio"][v["audio_locale"]] += 1
                if not v.get("audio_locale"):
                    problem("missing_version_audio", rid)
                write("versions", dict(owner_kind=kind, owner_id=rid, ordinal=i, **v))
            row["observed_at"] = event["at"]
            write(kind, row)
    for k in set(idx) - consumed:
        problem("orphan_task", k, True)
    for sid, pair in expected.items():
        for name, n in zip(("season", "episode"), pair):
            if type(n) is int and n != actual[name, sid]:
                problem("advertised_" + name + "_delta", sid)
                write(
                    "differences",
                    dict(id=sid, kind=name, advertised=n, observed=actual[name, sid]),
                )
    for stream in streams.values():
        stream.close()
    for name, n in manifest.items():
        raw = (OUT / name).read_bytes()
        n.update(sha256=digest(raw), compressed_bytes=len(raw))
    verify(OUT, manifest)
    save(OUT / "manifest.json", encode(manifest))
    elapsed = max(1, time.time() - s["start"])
    r.update(
        reported_totals={
            name: sum(pair[i] for pair in expected.values() if type(pair[i]) is int)
            for i, name in enumerate(("seasons", "episodes"))
        },
        counts=counts,
        unique_ids={k: len(v) for k, v in ids.items()},
        unique_version_ids={k: len(v) for k, v in version_ids.items()},
        errors=errors,
        review_counts=notes,
        populated=present,
        source_field_hints=hints,
        locales=langs,
        artwork_resolutions=[
            dict(kind=k, width=w, height=h, rows=c)
            for (k, w, h), c in art.most_common()
        ],
        samples=samples,
        files=manifest,
        export_verified=True,
        import_rows=sum(
            v["rows"]
            for k, v in manifest.items()
            if k.split(".")[0] in ("series", "season", "episode", "artwork", "versions")
        ),
        import_json_bytes=sum(
            v["json_bytes"]
            for k, v in manifest.items()
            if k.split(".")[0] in ("series", "season", "episode", "artwork", "versions")
        ),
        total_gzip_bytes=sum(v["compressed_bytes"] for v in manifest.values()),
        measured_seconds=round(elapsed, 1),
        new_tasks_per_minute=round(
            60 * max(0, len(idx) - s.get("resumed_tasks", 0)) / elapsed, 2
        ),
        cli_seconds={
            k: dict(
                count=len(v),
                mean=round(statistics.mean(v), 3),
                p95=sorted(v)[int(0.95 * (len(v) - 1))],
                maximum=max(v),
            )
            for k, v in timings.items()
        },
    )
    if s["reason"] != "exhausted":
        problem_count = s["reason"] if s["reason"] != "next" else "budget"
    elif len(ids["series"]) < 1900:
        problem_count = "inventory_below_baseline"
    elif errors:
        problem_count = "incomplete"
    else:
        problem_count = "finished"
    r["status"] = problem_count


def finish():
    OUT.mkdir(parents=True, exist_ok=True)
    r = dict(
        status="incomplete",
        export_verified=False,
        full_coverage_verified=False,
        version="5.8.8",
        schema=SCHEMA,
    )
    try:
        s = json.loads((ROOT / "status.json").read_bytes())
        r["run"] = s
        r["reference"] = dict(
            country="US", alphabetical_ids=2129, reported_seasons=3011
        )
        r["source_scope"] = (
            "Authenticated alphabetical feed; eligible descendants; no independent completeness guarantee"
        )
        r["size_basis"] = (
            "Uncompressed serialized JSONL import rows before database-specific encoding, pages and indexes"
        )
        export(s, r)
    except Stop as e:
        r["status"] = str(e)
    except Exception as e:
        r["status"] = "export_" + type(e).__name__
    save(OUT / "report.json", json.dumps(r, indent=2).encode())
    text = "## Catalog dry run\n\n" + "\n\n".join(
        f"**{k}** {r.get(k)}"
        for k in (
            "status",
            "export_verified",
            "unique_ids",
            "unique_version_ids",
            "import_rows",
            "import_json_bytes",
            "measured_seconds",
            "errors",
        )
    )
    print(text)
    if os.getenv("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a") as f:
            print(text, file=f)
    return int(r["status"] != "finished")


if __name__ == "__main__":
    if sys.argv[1] == "export":
        sys.exit(finish())
    elif sys.argv[1] == "verify":
        path = Path(sys.argv[2])
        verify(path, json.loads((path / "manifest.json").read_bytes()))
        print("Verified")
    else:
        collect(int(sys.argv[1]))

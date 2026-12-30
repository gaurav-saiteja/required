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
original_audio_locale audio_locales subtitle_locales tenant_categories season_tags maturity_ratings extended_maturity_rating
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
                "category",
                "category_id",
                "category_name",
                "tag",
                "key",
                "text",
                "total",
                "display_value",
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
    localized = m.get("images_localized")
    if isinstance(localized, dict):
        item["localized_artwork"] = {
            locale: list(artwork({locale: v}))
            for locale, v in localized.items()
            if re.fullmatch(r"[a-zA-Z0-9_-]{1,36}", locale)
        }
    item["source_shapes"] = {
        k: type(m[k]).__name__
        for k in ("tenant_categories", "season_tags", "images_localized")
        if k in m
    }
    vs = m.get("versions") or []
    if not isinstance(vs, list) or any(not isinstance(v, dict) for v in vs):
        raise Skip("version_shape")
    item["versions"] = [{k: safe(v[k]) for k in VERSION if k in v} for v in vs]
    title = str(item.get("title") or "")
    # Narrative titles can mention a concert. Never exclude an episode on that word.
    promo = re.search(
        r"(?i)^(?:official |main |teaser )?(?:pv\s*\d*|trailer|teaser|preview|music video)(?:\s|$)",
        title,
    )
    excluded_container = re.search(
        r"(?i)\blive[ -]action\b|orchestra concert|^behind the scenes of ", title
    )
    item["excluded"] = bool(
        (kind != "episode" and excluded_container)
        or (kind == "episode" and promo)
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
    duplicate_ids = set()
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
                duplicate_ids.add(x["id"])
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
    return dict(rows=rows, problems=problems, field_hints=hints, duplicate_ids=sorted(duplicate_ids))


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
            env={
                k: os.environ[k]
                for k in ("HOME", "PATH", "LANG", "TMPDIR", "LC_ALL")
                if k in os.environ
            },
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            errors="replace",
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        raise Skip("transient")
    return check_output(p.stdout, p.stderr, p.returncode)

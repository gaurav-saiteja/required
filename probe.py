"""Read-only aniDL 5.8.8 diagnostics. Never forward CLI output to Actions."""
import collections
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time

ID = r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}"
ANSI = re.compile(r"\x1b\[[0-9;]*m")
FIELDS = """id title slug slug_title description images categories keywords genres
maturity_ratings content_descriptors season_count episode_count audio_locales
subtitle_locales is_subbed is_dubbed series_id season_id season_number
season_sequence_number episode episode_number sequence_number duration_ms
versions audio_locale original_audio_locale availability_notes premium_available_date
episode_air_date upload_date series_launch_year release_year is_premium_only
is_mature is_simulcast is_clip is_movie is_special is_offline_available
identifier production_episode_id external_id extended_maturity_rating rating""".split()
EXCLUDE = re.compile(r'\b(music video|concert|live[ -]action|trailer|behind[ -]the[ -]scenes|promo(?:tional)? video)\b', re.I)
SPECIAL = re.compile(r'\b(OVA|OAD|ONA|special|recap|movie|film|prologue|bonus)\b', re.I)


def valid(row):
    return isinstance(row, dict) and bool(isinstance(row.get('id'),str) and re.fullmatch(ID, row['id']))


def parse_lines(out, stats=None):
    # JSON.stringify emits literal Unicode line separators inside strings.
    # splitlines() tears those records apart. Only LF is a transport delimiter.
    rows = []
    info = collections.Counter()
    for line in out.split('\n'):
        line = line.strip().lstrip('\ufeff')
        start = line.find('{')
        if start < 0:
            continue
        if start and not re.fullmatch(r'(?:\[[^\]]{1,40}\]\s*)+', line[:start]):
            info['unrecognized_prefix'] += 1
            continue
        try:
            obj = json.loads(line[start:])
        except ValueError:
            info['malformed_json'] += 1
            continue
        if not obj.get('id'):
            info['missing_id'] += 1
        elif not valid(obj):
            info['invalid_id'] += 1
        else:
            rows.append(obj)
    bad = sum(info.values())
    if stats is not None:
        stats.update(accepted=len(rows), rejected=bad, reasons=dict(info),
                     unicode_breaks=sum(out.count(x) for x in ('\u0085','\u2028','\u2029')))
    return rows, bad


def metadata(r):
    result = dict(r)
    for key in ('series_metadata', 'season_metadata', 'episode_metadata', 'movie_listing_metadata'):
        if isinstance(r.get(key), dict):
            result.update(r[key])
    return result


def eligible(r):
    return (r.get('type', 'series') in ('series', 'season', 'episode')
            and not r.get('is_clip') and not EXCLUDE.search(str(r.get('title', ''))))


def records(value):
    if isinstance(value, list):
        return [x for x in value if isinstance(x, dict)]
    return []


def coverage(rows, level):
    items = [metadata(r) for r in rows]
    counts = collections.Counter()
    audio, subs, art = set(), set(), set()
    versions = []
    labels = collections.Counter()
    for r in items:
        for k in FIELDS:
            if k == 'description' and level != 'series':
                continue
            if k in r and r[k] not in (None, '', [], {}):
                counts[k] += 1
        if isinstance(r.get('images'), dict):
            art.update(set(r['images']) & {'poster_tall','poster_wide','promo_image','thumbnail','background','banner','logo'})
        vs = records(r.get('versions'))
        versions.extend(vs)
        for v in [r] + vs:
            for key, target in [('audio_locale', audio), ('audio_locales', audio), ('subtitle_locales', subs)]:
                values = v.get(key, [])
                for s in values if isinstance(values, list) else [values]:
                    if isinstance(s, str) and re.fullmatch(r'[a-z]{2,3}(?:-[A-Za-z0-9]{2,4}){0,2}', s):
                        target.add(s)
        for label in set(SPECIAL.findall(str(r.get('title','')).lower())):
            labels[label] += 1
        if re.fullmatch(r'\d+\.\d+', str(r.get('episode',''))):
            labels['decimal_number'] += 1
    return dict(rows=len(rows), unique_ids=len({r['id'] for r in rows}),
                populated=counts, artwork_keys=sorted(art), audio=sorted(audio),
                subtitles=sorted(subs), version_rows=len(versions),
                version_fields={k:sum(bool(v.get(k)) for v in versions)
                                for k in ('guid','id','audio_locale','subtitle_locales','media_guid','original')},
                possible_specials=labels)


def session_value(binary):
    path = binary.parent / 'config/cr_token.yml'
    if path.is_file():
        m = re.search(r'(?m)^refresh_token:\s*([^\s]+)', path.read_text())
        if m:
            return m[1].strip("'\"")
    return None


def label(row):
    # Only title metadata from parsed content records. Never include raw log lines.
    value = row.get('title')
    if not isinstance(value, str) or re.search(r'@|https?://|token|cookie|bearer|[A-Za-z0-9_-]{40}', value, re.I):
        return None
    return ' '.join(value.split())[:120]


def inventory_stats(pool):
    hints = [r for r in pool if re.search(r'\b(movies?|films?|ova|oad|ona)\b',label(r) or '',re.I)]
    counts = [metadata(r).get('season_count') for r in pool]
    return dict(title_hint_count=len(hints),
                examples=[dict(id=r['id'],title=label(r)) for r in hints[:20]],
                series_with_season_count=sum(type(n) is int for n in counts),
                reported_season_sum=sum(n for n in counts if type(n) is int),
                season_count_is_estimate=True)


def compare_seasons(sample, batches):
    seen = set()
    for key in ('id','version_guid','media_guid'):
        seen.clear()
        repeated = set()
        for batch in batches:
            if key == 'id':
                current = {e['id'] for e in batch}
            else:
                field = 'guid' if key == 'version_guid' else key
                current = {v[field] for e in batch for v in records(metadata(e).get('versions'))
                           if isinstance(v.get(field),str) and v[field]}
            repeated.update(current & seen)
            seen.update(current)
        sample[key+'_across_seasons'] = dict(distinct=len(seen), shared=len(repeated))


def episode_hints(eps):
    hints = []
    for row in eps:
        m = metadata(row)
        duration = m.get('duration_ms')
        long_form = type(duration) is int and duration >= 3600000
        if long_form or SPECIAL.search(label(row) or '') or m.get('episode_number') is None or m.get('is_movie') or m.get('is_special'):
            hints.append(dict(id=row['id'],title=label(row),long_form=long_form,
                              movie_flag=m.get('is_movie') is True,
                              special_flag=m.get('is_special') is True,
                              missing_number=m.get('episode_number') is None))
    return hints[:10]


class Stop(Exception):
    pass


def run(binary, report):
    report['probe_revision'] = 4
    token = os.environ.pop('CR_ETP_RT', '').strip().removeprefix('etp_rt=')
    mode = report['mode']
    if mode not in ('sample','inventory','smoke'):
        raise Stop('invalid_mode')
    def cli(name, *args, timeout=90):
        entry = {'check':name}
        report['checks'].append(entry)
        print('Checking', name, flush=True)
        start = time.monotonic()
        try:
            p = subprocess.run([binary,'--service','crunchy',*args], cwd=binary.parent,
                               stdin=subprocess.DEVNULL, capture_output=True,
                               timeout=timeout, text=True, errors='replace')
        except subprocess.TimeoutExpired:
            raise Stop(name+'_timeout')
        entry['seconds'] = round(time.monotonic()-start,2)
        entry['exit'] = p.returncode
        out = ANSI.sub('', p.stdout)
        msg = '\n'.join(line for line in (out+'\n'+ANSI.sub('',p.stderr)).split('\n')
                        if not line.lstrip().startswith(('{','"', '[' + '{')))
        if name in ('help','version'):
            if p.returncode:
                raise Stop(name+'_failed')
            return out
        # Never treat a bare number in catalog output as an HTTP status.
        log_lines = [line.strip() for line in msg.split('\n') if line.strip()
                     and not re.search(r'\[[^\]]*\b(?:Z|S|E|F|M):[A-Za-z0-9_-]+',line)]
        for line in log_lines:
            if re.search(r'(?i)\btoo many requests\b|\brate limit(?:ed| exceeded)\b',line):
                entry['limit_signal'] = 'explicit_limit_message'
            elif re.search(r'(?i)\b(?:HTTP(?:/[\d.]+)?(?: error)?|status(?: code)?|response code|HTTPError)\s*[:= ]+429\b',line):
                entry['limit_signal'] = 'http_status_429'
            elif re.fullmatch(r'(?i)(?:\[error\]\s*)?429[.!]?',line):
                entry['limit_signal'] = 'isolated_429_unconfirmed'
            if entry.get('limit_signal'):
                raise Stop(name+'_rate_limited' if entry['limit_signal']!='isolated_429_unconfirmed' else name+'_ambiguous_429')
        for pattern, error in [(r'\b403 Forbidden|access denied|challenge-platform','access_denied'),
                               (r'USER: Anonymous|Anonymous Authentication','anonymous'),
                               (r'Authentication required|token refresh failed|token authentication failed|authentication CMS token failed|profile failed|no access token','auth_failed'),
                               (r'Show List Request FAILED on page (\d+)','partial_inventory')]:
            match = re.search(pattern,msg,re.I)
            if match:
                if error == 'partial_inventory':
                    entry['failed_page'] = int(match[1])
                    entry['partial_rows'] = len(parse_lines(out)[0])
                raise Stop(name+'_'+error)
        entry['profile'] = bool(re.search(r'USER: .+ \(.+\)', msg))
        country = re.search(r'Your Country: ([A-Z]{2})\b',msg)
        if country:
            entry['country'] = country[1]
            if report.setdefault('country',country[1]) != country[1]:
                raise Stop('region_changed')
        if not entry['profile']:
            raise Stop(name+'_profile_unconfirmed')
        if p.returncode or re.search(r'(?:request |search |newly added )failed|unknown option|invalid value entered|can.t save token',msg,re.I):
            raise Stop(name+'_command_failed')
        saved = session_value(binary)
        if not saved:
            raise Stop(name+'_missing_refresh_state')
        entry['refresh_differs_from_input'] = saved != token
        return out

    if cli('version','--version').strip() != '5.8.8':
        raise Stop('unexpected_version')
    helptext = cli('help','--help')
    flags = 'token show-list-raw show-raw season-raw search search-type page movie-listing new raw rawoutput'.split()
    if any('--'+flag not in helptext for flag in flags):
        raise Stop('missing_cli_option')
    if mode == 'smoke':
        return
    if not token or any(c.isspace() for c in token) or ';' in token:
        raise Stop('set_CR_ETP_RT_to_cookie_value')
    cli('login','--token',token)

    def recent(kind, page):
        name = kind+'_page_'+str(page)
        path = binary.parent / (name+'.json')
        cli(name,'--new','--search-type',kind,'--page',str(page),'--raw','--rawoutput',str(path))
        if not path.is_file():
            raise Stop(name+'_missing_json')
        data = json.loads(path.read_text())
        key = next((k for k in ('data','items') if isinstance(data.get(k),list)),None)
        if not key:
            raise Stop(name+'_unexpected_shape')
        rows = records(data[key])
        if any(not valid(r) for r in rows):
            raise Stop(name+'_unexpected_id')
        total = data.get('total')
        report[name] = {'array':key,'total':total if type(total) is int else None,'rows':len(rows),
                        'matching_type':sum(r.get('type')==kind for r in rows)}
        return rows

    def raw(name, *args):
        out = cli(name,*args,timeout=1800 if name=='inventory' else 120)
        stats = report.setdefault('parsing',{}).setdefault(name,{})
        rows, bad = parse_lines(out,stats)
        if name=='inventory':
            print('Inventory parsing',stats,flush=True)
        if bad:
            report.setdefault('warnings' if name=='inventory' else 'gaps',[]).append(name+'_rejected_rows')
        if not rows:
            raise Stop(name+'_empty_or_invalid_json')
        return rows

    def attempt(fn, *args):
        try:
            return fn(*args)
        except Stop as exc:
            if not str(exc).endswith(('_missing_json','_unexpected_shape','_unexpected_id',
                                       '_empty_or_invalid_json','_command_failed','_partial_inventory')):
                raise
            report.setdefault('warnings' if str(exc).startswith('inventory_') else 'gaps',[]).append(str(exc))
            return []

    a,b = attempt(recent,'series',1),attempt(recent,'series',2)
    ids = lambda rows: {r['id'] for r in rows}
    report['recent_page_overlap'] = len(ids(a)&ids(b))
    pool = a+b
    if mode == 'inventory':
        inventory = attempt(raw,'inventory','--show-list-raw')
        total = report.get('series_page_1',{}).get('total')
        recent_ids = ids(a+b)
        inv_ids = ids(inventory)
        inv = report['inventory'] = dict(rows=len(inventory),unique=len(inv_ids),
            recent_ids_missing=len(recent_ids-inv_ids),
            movie_listings=sum(r.get('type')=='movie_listing' for r in inventory),
            agrees_with_recent_total=len(inv_ids)==total)
        types = collections.Counter()
        for row in inventory:
            kind = row.get('type')
            if kind in ('series','movie_listing','movie','episode','season','music_video','musicVideo','concert','artist'):
                types[kind] += 1
            else:
                types['other' if kind else 'unspecified'] += 1
        inv['types'] = types
        inv['season_summary_before_filters'] = inventory_stats(inventory)
        inv['recent_sample_unique'] = len(recent_ids)
        inv['recent_total'] = total
        inv['delta_vs_recent'] = len(inv_ids)-total if total is not None else None
        issues = []
        if not inventory:
            issues.append('inventory_unavailable')
        if recent_ids-inv_ids:
            issues.append('inventory_missing_sample_ids')
        if len(inv_ids)!=len(inventory):
            issues.append('duplicate_inventory_ids')
        if report.get('parsing',{}).get('inventory',{}).get('rejected'):
            issues.append('inventory_rows_rejected')
        if total is not None and total!=len(inv_ids):
            report.setdefault('warnings',[]).append('different_feed_totals')
            if len(inv_ids)<total:
                issues.append('inventory_smaller_than_recent')
        if issues:
            report.setdefault('gaps',[]).extend(issues)
        pool = inventory
        report['effective_inventory'] = dict(source='alphabetical',unique=len(inv_ids),
            checks_passed=not issues,full_coverage_verified=False)
        print('Alphabetical IDs',len(inv_ids),'recent total',total,'types',dict(types),flush=True)
        if not inventory:
            return
    pool = list({r['id']:r for r in pool if eligible(r)}.values())
    if not pool:
        report.setdefault('gaps',[]).append('no_eligible_browse_rows')
    report['series'] = coverage(pool,'series')
    by_id = {r['id']:r for r in pool}
    if mode == 'inventory':
        report['effective_inventory']['eligible_summary'] = inventory_stats(pool)
    terms = [s.strip() for s in os.getenv('TITLES','SPY x FAMILY,One Piece,Attack on Titan').split(',') if s.strip()][:5]
    selected = []
    def search(term, kind, name):
        if not 3 <= len(term) <= 100 or term.startswith('-') or not term.isprintable():
            raise Stop('invalid_search_term')
        out = cli(name,'--search',term,'--search-type',kind,'--page','1')
        code = 'Z' if kind=='series' else 'F'
        matches = re.findall(r'[\[|]'+code+':('+ID+r')(?=[|\]])',out)
        report[name] = dict(matches=len(set(matches)),empty='Nothing Found' in out)
        report[name]['object_markers'] = {k:len(set(re.findall(r'[\[|]'+k+':('+ID+r')(?=[|\]])',out))) for k in ('Z','S','E','F','M')}
        return matches
    for i,term in enumerate(terms):
        matches = attempt(search,term,'series','series_search_'+str(i+1))
        exact = [r['id'] for r in pool if str(r.get('title','')).casefold()==term.casefold()]
        if exact or matches:
            selected.append((exact or matches)[0])
    limit = max(1,len(terms))
    selected = list(dict.fromkeys(selected+[r['id'] for r in pool]))[:limit]
    if mode == 'inventory':
        candidates = [r['id'] for r in pool if re.search(r'\b(movies?|films?)\b',label(r) or '',re.I)]
        selected += [sid for sid in candidates if sid not in selected][:2]
    report['samples'] = []
    for i,sid in enumerate(selected,1):
        seasons = attempt(raw,'seasons_'+str(i),'--show-raw',sid)
        sample = dict(series_id=sid,seasons=coverage(seasons,'season'),episode_samples=[])
        sample['series_title'] = label(by_id.get(sid,{}))
        batches = []
        report['samples'].append(sample)
        choices = [r for r in seasons if eligible(r)]
        if not choices:
            continue
        sample['season_labels'] = [dict(id=r['id'],title=label(r)) for r in choices[:60]]
        special = next((r for r in choices[1:] if SPECIAL.search(str(r.get('title','')))),choices[-1])
        targets = [choices[0],special]
        if mode == 'inventory':
            targets += [r for r in choices if SPECIAL.search(label(r) or '')][:3]
        for season in {r['id']:r for r in targets}.values():
            eps = attempt(raw,'episodes_'+season['id'],'--season-raw',season['id'])
            clean = [e for e in eps if eligible(e)]
            batches.append(clean)
            count = metadata(season).get('episode_count')
            sample['episode_samples'].append(dict(season_id=season['id'],
                advertised=count if type(count) is int else None,
                hints=episode_hints(clean), source_rows=len(eps),
                observed=coverage(clean,'episode')))
        compare_seasons(sample,batches)
    if not any(s['episode_samples'] for s in report['samples']):
        report.setdefault('gaps',[]).append('no_episode_samples')
    movies = attempt(recent,'movie_listing',1)
    report['movie_metadata'] = coverage([r for r in movies if r.get('type')=='movie_listing'],'movie')
    found = attempt(search,os.getenv('MOVIE','Dragon Ball').strip(),'movie_listing','movie_search')
    listings = found+[r['id'] for r in movies if r.get('type')=='movie_listing']
    if listings:
        out = cli('movie_detail','--movie-listing',listings[0])
        report['movie_detail'] = dict(movie_ids=len(set(re.findall(r'[\[|]M:('+ID+r')(?=[|\]])',out))),
                                      structured_rows=len(parse_lines(out)[0]))
    else:
        report['movie_detail'] = 'no_listing_found'


def main():
    report = dict(mode=os.getenv('MODE','smoke'),cache_hit=os.getenv('HIT')=='true',
                  version='5.8.8',checks=[],status='finished')
    try:
        run(Path(sys.argv[1]).resolve(),report)
        if report.get('gaps'):
            report['status'] = 'partial'
    except Stop as e:
        report['status'] = str(e)
    except Exception as e:
        report['status'] = 'unexpected_'+type(e).__name__
    Path('report.json').write_text(json.dumps(report,indent=2)+'\n')
    summary = ['## Catalog diagnostics','',f"Result **{report['status']}**",
               f"Cache hit **{report['cache_hit']}**",f"CMS country **{report.get('country','unknown')}**",
               '', '| Check | Seconds | Exit |','|---|---:|---:|']
    for key in ('warnings','gaps','effective_inventory'):
        if key in report:
            print(key, {k:v for k,v in report[key].items() if k!='eligible_summary'} if key=='effective_inventory' else report[key])
    for step in report['checks']:
        summary.append(f"| {step['check']} | {step.get('seconds','-')} | {step.get('exit','-')} |")
    for key in ('warnings','gaps'):
        if report.get(key):
            summary.extend(['',key.upper(),', '.join(report[key])])
    if os.getenv('GITHUB_STEP_SUMMARY'):
        with open(os.environ['GITHUB_STEP_SUMMARY'],'a') as file:
            print('\n'.join(summary),file=file)
    print(report['status'])
    return int(report['status']!='finished')


if __name__ == '__main__':
    sys.exit(main())

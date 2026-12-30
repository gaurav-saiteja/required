import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch
import probe


class ProbeTests(unittest.TestCase):
    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.bin = Path(d.name) / 'aniDL'
        (self.bin.parent/'config').mkdir()
        self.report = {'mode':'inventory','checks':[]}
        self.fault = ''
        self.profile = 'USER: private (private@example.test)\nYour Country: US\n'
        self.series = dict(id='ABC123456',type='series',title='Spy',description='SENSITIVE',
                           images={'poster_tall':[[{'source':'do not expose'}]]})

    def fake(self, args, **kwargs):
        self.assertNotIn('CR_ETP_RT', os.environ)
        flag = args[3]
        out = self.profile
        if flag == '--help':
            out = '--token --show-list-raw --show-raw --season-raw --search --search-type --page --movie-listing --new --raw --rawoutput'
        elif flag == '--version':
            out = '5.8.8'
        elif flag == '--token':
            (self.bin.parent/'config/cr_token.yml').write_text('refresh_token: ROTATED')
        elif flag == '--new':
            kind = args[args.index('--search-type')+1]
            obj = self.series if kind=='series' else dict(id='MOV123456',type=kind)
            Path(args[-1]).write_text(json.dumps(dict(total=1,items=[obj])))
        elif flag == '--show-list-raw':
            out += json.dumps(self.series)+'\n'+self.fault
        elif flag == '--show-raw':
            out += '{"id":"SEA123456","episode_count":1}'
        elif flag == '--season-raw':
            out += json.dumps(dict(id='EPS123456',episode='12.5',title='OVA',description='SENSITIVE',
                                   versions=[dict(audio_locale='ja-JP',guid='ABC')],subtitle_locales=['en-US']))
        elif flag == '--search':
            out += '[Z:ABC123456]' if 'series' in args else '[F:MOV123456]'
        elif flag == '--movie-listing':
            out += '[M:XYZ123456]'
        else:
            self.fail(flag)
        return subprocess.CompletedProcess(args,0,out,'')

    def execute(self):
        with patch.dict(os.environ,CR_ETP_RT='SECRET',TITLES='Spy'), patch('subprocess.run',self.fake):
            probe.run(self.bin,self.report)

    def test_success(self):
        self.execute()
        result = json.dumps(self.report)
        for s in ['SECRET','ROTATED','private','SENSITIVE','do not expose']:
            self.assertNotIn(s,result)
        self.assertEqual(self.report['recent_page_overlap'],1)
        self.assertEqual(self.report['movie_detail']['movie_ids'],1)
        obs = self.report['samples'][0]['episode_samples'][0]['observed']
        self.assertEqual(obs['audio'],['ja-JP'])
        self.assertEqual(obs['subtitles'],['en-US'])
        self.assertNotIn('description',obs['populated'])
        self.assertEqual(obs['possible_specials']['ova'],1)
        self.assertTrue(self.report['checks'][-1]['refresh_differs_from_input'])

    def test_partial(self):
        self.fault = 'Show List Request FAILED on page 2!'
        self.execute()
        self.assertIn('inventory_partial_inventory',self.report['warnings'])
        self.assertEqual(self.report['inventory']['rows'],0)

    def test_anonymous(self):
        self.profile = 'USER: Anonymous'
        with self.assertRaisesRegex(probe.Stop,'anonymous'):
            self.execute()

    def test_limit(self):
        self.fault = '429 Too Many Requests'
        with self.assertRaisesRegex(probe.Stop,'rate_limited'):
            self.execute()

    def test_bad_json(self):
        self.assertEqual(probe.parse_lines('unrelated\n{bad'),([],1))

    def test_exclusions(self):
        for name in ['Trailer','Live-action','Behind the Scenes','Music video','Concert']:
            self.assertFalse(probe.eligible({'title':name}))

    def test_overlap(self):
        s = {}
        e = dict(id='EPS123456',versions=[dict(guid='SAME',media_guid='SHARED')])
        probe.compare_seasons(s,[[e],[dict(e,id='EPS123457')]])
        self.assertEqual(s['id_across_seasons']['shared'],0)
        self.assertEqual(s['version_guid_across_seasons']['shared'],1)
        self.assertEqual(s['media_guid_across_seasons']['shared'],1)

    def test_movie_evidence(self):
        row = dict(id='MOV123456',title='A Movie',duration_ms=4000000,season_count=2)
        self.assertTrue(probe.episode_hints([row])[0]['long_form'])
        self.assertEqual(probe.inventory_stats([row])['reported_season_sum'],2)
        self.assertEqual(probe.inventory_stats([row])['title_hint_count'],1)
        self.assertIsNone(probe.label(dict(title='private@example.com')))

    def test_unicode(self):
        obj = dict(self.series,title='a\u2028b\u2029c\u0085d')
        self.assertEqual(probe.parse_lines(json.dumps(obj,ensure_ascii=False)),([obj],0))

    def test_one_bad_record_does_not_erase_inventory(self):
        self.fault = '{bad'
        self.execute()
        self.assertEqual(self.report['inventory']['unique'],1)
        self.assertEqual(self.report['parsing']['inventory']['rejected'],1)
        self.assertIn('inventory_rejected_rows',self.report['warnings'])

    def test_reported_counts(self):
        original = self.fake
        rows = [dict(self.series,id=f'G{i:08}',season_count=2) for i in range(2129)]
        def fake(args,**kwargs):
            result = original(args,**kwargs)
            if args[3]=='--new' and 'series' in args:
                page = int(args[args.index('--page')+1])
                self.assertIn(page,[1,2])
                start = (page-1)*25
                Path(args[-1]).write_text(json.dumps(dict(total=2053,items=rows[start:start+50])))
            if args[3]=='--show-list-raw':
                result.stdout = self.profile+'\n'.join(map(json.dumps,rows))
            return result
        self.fake = fake
        self.execute()
        self.assertFalse(self.report.get('gaps'))
        self.assertEqual(self.report['inventory']['delta_vs_recent'],76)
        self.assertEqual(self.report['inventory']['recent_sample_unique'],75)
        self.assertEqual(self.report['effective_inventory']['eligible_summary']['reported_season_sum'],4258)

    def test_catalog_number(self):
        self.fault='[E:G12345678] Episode 429\nDuration 429 seconds'
        self.execute()
        self.assertFalse(self.report.get('gaps'))

    def test_http_status(self):
        self.fault='HTTP/2 429'
        with self.assertRaisesRegex(probe.Stop,'rate_limited'):
            self.execute()
        self.assertEqual(self.report['checks'][-1]['limit_signal'],'http_status_429')

    def test_missing_sample_id(self):
        self.fault=''
        self.series['type']='series'
        original=self.fake
        def fake(args,**kwargs):
            result=original(args,**kwargs)
            if args[3]=='--show-list-raw':
                result.stdout=self.profile+json.dumps(dict(self.series,id='XYZ123456'))
            return result
        self.fake=fake
        self.execute()
        self.assertIn('inventory_missing_sample_ids',self.report['gaps'])

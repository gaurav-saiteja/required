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
        self.assertIn('inventory_partial_inventory',self.report['gaps'])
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

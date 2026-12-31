import hashlib,json,time,unittest
from unittest.mock import patch
import sync as s
import source

class Ratings(unittest.TestCase):
    def setUp(self):
        self.db=s.Local()
        self.addCleanup(self.db.cx.close)
        s.REPORT['issues']={}

    def test_ignore_score_and_count(self):
        x={'id':'G12345678','title':'A','extended_maturity_rating':{'rating':'14'}}
        for kind in ('series','season','episode'):
            before=source.normalize(dict(x,rating={'average':'4','total':312}),kind,'ROOT')
            after=source.normalize(dict(x,rating={'average':'1','total':431}),kind,'ROOT')
            self.assertEqual(before,after)
            self.assertNotIn('rating',after)
            self.assertEqual(after['extended_maturity_rating']['rating'],'14')

    def test_migrate_and_sync(self):
        db=self.db
        s.schema(db)
        rows=[dict(id=f'G{i:08}',title='Title',artwork={'bases':['ok']},extended_maturity_rating={'rating':'14'}) for i in range(1910)]
        s.batches(db,'series',[s.series(dict(x,rating={'average':'4','total':123}),9999999999) for x in rows])
        season=dict(id='S12345678',series_id=rows[0]['id'],title='A')
        ep=dict(id='E12345678',title='B')
        s.batches(db,'season',[s.season(dict(season,rating={'total':4}),[dict(ep,rating={'total':8})])])
        db("UPDATE cr_state SET ready=1,last_scan=? WHERE id=1",(int(time.time()),))
        def crash(sql,args=()):
            if sql.startswith('UPDATE cr_series') and db("select count(*) n from cr_series where json_type(doc,'$.rating') is null")[0]['n']>0:
                raise RuntimeError
            return db(sql,args)
        with self.assertRaises(RuntimeError):s.purge_ratings(crash)
        self.assertEqual(s.state(db)['version'],1)
        s.purge_ratings(db)
        self.assertEqual(db('select fingerprint from cr_seasons')[0]['fingerprint'],s.season(season,[ep])[-1])
        self.assertEqual(db("select count(*) n from cr_series where json_extract(doc,'$.extended_maturity_rating.rating')='14'")[0]['n'],1910)
        self.assertEqual(s.state(db)['version'],2)
        writes=db.cx.total_changes
        self.assertEqual(s.purge_ratings(db),'already_cleaned')
        s.sync(db,rows)
        self.assertEqual(db.cx.total_changes,writes)

import unittest, time, sqlite3, json, os
from unittest.mock import patch
import sync as s
from source import Skip, Stop, normalize


class Test(unittest.TestCase):
    def setUp(self):
        s.REPORT["issues"] = {}
        self.db = s.Local()
        self.addCleanup(self.db.cx.close)

    def test_real_seed_resume(self):
        d = self.db

        class Crash(Exception):
            pass

        def disrupted(sql, args=()):
            if (
                sql.startswith("INSERT INTO cr_seasons")
                and d("select count(*) n from cr_seasons")[0]["n"] > 20
            ):
                raise Crash
            return d(sql, args)

        with self.assertRaises(Crash):
            s.bootstrap(disrupted)
        self.assertFalse(s.state(d)["ready"])
        self.assertEqual(d("select count(*) n from cr_catalog")[0]["n"], 0)
        self.assertEqual(s.bootstrap(d), "initialized")
        self.assertEqual(s.bootstrap(d), "already_initialized")
        self.assertEqual(d("select count(*) n from cr_episodes")[0]["n"], 46572)
        self.assertEqual(d("select count(*) n from cr_catalog")[0]["n"], 2061)
        self.assertEqual(d("pragma foreign_key_check"), [])
        self.assertEqual(
            d("select count(*) n from cr_catalog where search_key like 'one piece%'")[
                0
            ]["n"]
            > 0,
            True,
        )
        self.assertEqual(d("pragma integrity_check")[0]["integrity_check"], "ok")
        print(
            d(
                "SELECT page_count*page_size AS bytes FROM pragma_page_count(),pragma_page_size()"
            )
        )

    def test_guard(self):
        self.db("create table unrelated(id text)")
        with self.assertRaises(Stop):
            s.schema(self.db)

    def test_sync(self):
        d = self.db
        s.schema(d)
        d("update cr_state set ready=1")
        rows = [
            dict(
                id=f"G{i:08}",
                title="Some title",
                artwork={"variants": []},
                episode_count=1,
            )
            for i in range(1901)
        ]
        s.batches(d, "series", [s.series(x, 9999999999) for x in rows])
        sid = rows[0]["id"]
        tid = "GX1234567"
        rows[0]["episode_count"] = 2

        def fake(k, p, region):
            if k == "season":
                return [dict(id=tid, series_id=sid, title="Season", excluded=False)]
            return [
                dict(id="GEP123456", season_id=tid, title="Episode 1", excluded=False)
            ]

        with patch.object(s, "fetch", fake):
            s.sync(d, rows)
            self.assertEqual(s.counts(d)["episodes"], 1)
            s.refresh(
                d,
                sid,
                "US",
                {tid: dict(series_id=sid, active=1, n=1, fingerprint="old")},
                time.time() + 90,
            )
            self.assertEqual(d("select count(*) n from cr_episodes")[0]["n"], 1)
        with patch.object(
            s, "fetch", side_effect=Skip("empty_or_unparsed")
        ), self.assertRaises(Skip):
            s.refresh(d, sid, "US", {}, time.time() + 90)
        self.assertEqual(s.counts(d)["episodes"], 1)
        with self.assertRaises(Stop):
            s.sync(d, rows[:2])
        for t in (1000000000, 1000090000):
            d("update cr_state set last_scan=0")
            with patch.object(time, "time", return_value=t):
                s.sync(d, rows[1:])
        self.assertEqual(d("select count(*) n from cr_catalog")[0]["n"], 0)
        with patch.object(s, "fetch", fake):
            s.sync(d, rows)
        self.assertEqual(d("select count(*) n from cr_catalog")[0]["n"], 1)

    def test_filters(self):
        for title in (
            "GHOST CONCERT : missing Songs",
            "Concert Preparations",
            "Behind the Scenes Meeting",
        ):
            self.assertFalse(
                normalize(dict(id="G12345678", title=title), "episode", "X")["excluded"]
            )
        self.assertTrue(
            normalize(dict(id="G12345678", title="Main Trailer"), "episode", "X")[
                "excluded"
            ]
        )

    def test_region(self):
        s.schema(self.db)
        self.db("update cr_state set ready=1")
        with patch.dict(os.environ, CR_ETP_RT="fake"), patch.object(
            s.src, "invoke", return_value=("", "IN")
        ), self.assertRaisesRegex(Stop, "region_changed"):
            s.sync(self.db)

    def test_http(self):
        # Execute the REST request bodies against SQLite with the same parameter binding.
        d = self.db

        class Mock:
            def open(self, r, timeout):
                import io

                q = json.loads(r.data)
                rows = d(q["sql"], q["params"])
                return io.BytesIO(
                    json.dumps(
                        {
                            "success": True,
                            "result": [{"results": rows, "success": True}],
                        }
                    ).encode()
                )

        with patch.dict(
            os.environ,
            CF_ACCOUNT_ID="0" * 32,
            CF_DATABASE_ID="0" * 36,
            CF_D1_TOKEN="fake",
        ), patch.object(time, "sleep"):
            rest = s.D1()
            rest.opener = Mock()
            s.bootstrap(rest)
            self.assertEqual(s.counts(d)["episodes"], 46572)

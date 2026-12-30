import os, time, json, gzip, tempfile, unittest
from pathlib import Path
from unittest.mock import patch
import catalog as c


class Collector(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.root = Path(t.name)
        self.calls = []
        self.stages = 1
        self.count = 1
        self.pause = False
        self.region = "US"
        for p in [
            patch.multiple(
                c,
                ROOT=self.root,
                STATE=self.root / "state",
                OUT=self.root / "export",
                invoke=self.fake,
            ),
            patch.dict(
                os.environ,
                {
                    "CR_ETP_RT": "FAKE",
                    "RESUME": "",
                    "START_EPOCH": str(int(time.time())),
                    "GITHUB_ENV": "",
                    "GITHUB_STEP_SUMMARY": "",
                },
            ),
            patch("subprocess.check_output", return_value=b"5.8.8"),
            patch("time.sleep"),
        ]:
            p.start()
            self.addCleanup(p.stop)

    def fake(self, args, timeout):
        self.calls.append(args[0])
        if self.pause and args[0] == "--season-raw":
            raise c.Limit("HTTP 429")
        if args[0] == "--token":
            return "", self.region
        if args[0] == "--show-list-raw":
            rows = [
                dict(
                    id=f"G{i:08}",
                    title="Anime",
                    description="series text",
                    season_count=1,
                    episode_count=1,
                    genres=["Comedy"],
                )
                for i in range(self.count)
            ]
        elif args[0] == "--show-raw":
            rows = [
                dict(id="S" + args[1][1:] + str(j), series_id=args[1], title="S")
                for j in range(1 + int(int(args[1][1:]) < self.stages - 1))
            ]
        else:
            rows = [
                dict(
                    id="E" + args[1][1:],
                    title="Film",
                    description="OMIT",
                    season_id=args[1],
                    audio_locale="ja-JP",
                    subtitle_locales=["en-US"],
                    images={
                        "thumbnail": [
                            [
                                dict(
                                    width=123,
                                    height=45,
                                    source="https://example.org/image.jpg",
                                )
                            ]
                        ]
                    },
                    versions=[
                        dict(guid="V" + args[1], audio_locale="ja-JP", token="PRIVATE")
                    ],
                )
            ]
        return "\n".join(json.dumps(r) for r in rows), self.region

    def summary(self):
        return json.loads((c.ROOT / "status.json").read_bytes())

    def test_export_and_tampering(self):
        c.collect(0)
        c.collect(1)
        c.finish()
        r = json.loads((c.OUT / "report.json").read_bytes())
        self.assertTrue(r["export_verified"])
        self.assertEqual(r["unique_ids"]["episode"], 1)
        self.assertEqual(r["artwork_resolutions"][0]["width"], 123)
        for f in c.OUT.glob("*.gz"):
            text = gzip.decompress(f.read_bytes())
            self.assertNotIn(b"PRIVATE", text)
            self.assertNotIn(b"OMIT", text)
        f.write_bytes(b"bad")
        with self.assertRaises(c.Stop):
            c.verify(c.OUT, r["files"])

    def test_resume(self):
        c.collect(0)
        (self.root / "status.json").unlink()
        os.environ.update(CR_ETP_RT="FAKE", RESUME="1")
        c.collect(0)
        c.collect(1)
        self.assertEqual(self.calls.count("--show-list-raw"), 1)
        self.assertEqual(self.summary()["done"], 3)

    def test_rate_and_recovery(self):
        c.collect(0)
        self.pause = True
        c.collect(1)
        self.assertIn("cooldown_until", self.summary())
        self.pause = False
        c.collect(2)
        self.assertEqual(self.summary()["reason"], "exhausted")
        self.assertEqual(self.calls.count("--show-raw"), 1)

    def test_second_limit(self):
        c.collect(0)
        self.pause = True
        c.collect(1)
        c.collect(2)
        self.assertEqual(self.summary()["reason"], "rate_limit")

    def test_region(self):
        c.collect(0)
        self.region = "IN"
        c.collect(1)
        self.assertEqual(self.summary()["reason"], "region_changed")

    def test_corrupt(self):
        c.collect(0)
        next(iter(c.index().values())).write_bytes(b"bad")
        c.collect(1)
        self.assertEqual(self.summary()["reason"], "checkpoint_checksum")

    def test_invalid_json(self):
        obj = c.parse('{"id":"ABCD","title":"a\u2028b"}\n{broken', "series", "ROOT")
        self.assertEqual(obj["problems"]["malformed_record"], 1)

    def test_parent(self):
        with self.assertRaises(c.Skip):
            c.parse('{"id":"ABCDEFGHJ","season_id":"BUG"}', "episode", "XYZ")

    def test_output(self):
        with self.assertRaises(c.Limit):
            c.check_output("", "HTTP/2 429", 0)
        with self.assertRaises(c.Stop):
            c.check_output("USER: Anonymous", "", 0)
        with self.assertRaises(c.Stop):
            c.check_output(
                "USER: name (private)\nYour Country: US\nShow List Request FAILED on page 5!",
                "",
                0,
            )
        self.assertEqual(
            c.check_output(
                'USER: me (private)\nYour Country: US\n{"title":"429 Too Many Requests"}',
                "",
                0,
            )[1],
            "US",
        )

    def test_metadata(self):
        r = c.normalize(
            dict(
                id="ABC123456",
                title="Trailer",
                description="omit",
                images={"pic": [{"source": "https://example.org/t?t=hidden"}]},
                token="x",
            ),
            "episode",
            "G12345678",
        )
        self.assertTrue(r["excluded"])
        self.assertFalse(r["artwork"])
        self.assertNotIn("description", r)
        self.assertNotIn("token", r)

    def test_no_secret(self):
        os.environ.pop("CR_ETP_RT")
        c.collect(0)
        self.assertFalse(self.calls)

    def test_missing_resume(self):
        os.environ["RESUME"] = "9"
        c.collect(0)
        self.assertFalse(self.calls)

    def test_checkpoint_restart_across_processes(self):
        c.collect(0)
        self.pause = True
        c.collect(1)
        (self.root / "status.json").unlink()
        for path in (c.STATE / "1").glob("*.json.gz"):
            path.rename(c.STATE / "0" / path.name)
        os.environ.update(CR_ETP_RT="FAKE", RESUME="123")
        self.pause = False
        c.collect(0)
        c.collect(1)
        self.assertEqual(self.calls.count("--show-raw"), 1)
        self.assertEqual(self.summary()["resumed_tasks"], 2)
        self.assertEqual(self.summary()["reason"], "exhausted")

    def test_safety_budget(self):
        c.collect(0)
        s = self.summary()
        s["start"] = int(time.time()) - 330 * 60
        (self.root / "status.json").write_text(json.dumps(s))
        c.collect(1)
        self.assertEqual(self.summary()["reason"], "budget")
        self.assertNotIn("--show-raw", self.calls)

    def test_retry_after(self):
        self.assertEqual(c.Limit("Retry-After: 1800").wait, 1800)
        self.assertGreater(c.Limit("Retry-After: Thu, 01 Jan 2026").wait, 21600)

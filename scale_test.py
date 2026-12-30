"""Optional local-only volume test. Uses no network, CLI, or account."""

from test_catalog import Collector
import catalog as c
import json


def run():
    case = Collector()
    case.setUp()
    try:
        case.count = 2120
        case.stages = 883
        fake = case.fake

        def expand(args, timeout):
            data, country = fake(args, timeout)
            if args[0] == "--season-raw":
                example = json.loads(data)
                items = []
                for i in range(20):
                    rid = example["id"] + f"{i:02}"
                    versions = [
                        dict(guid=rid + loc, audio_locale=loc)
                        for loc in ("ja-JP", "en-US", "hi-IN", "te-IN")
                    ]
                    items.append(
                        json.dumps(
                            dict(
                                example, id=rid, episode_number=i + 1, versions=versions
                            )
                        )
                    )
                data = "\n".join(items)
            return data, country

        c.invoke = expand
        c.collect(0)
        c.collect(1)
        assert c.finish() == 0
        r = json.loads((c.OUT / "report.json").read_bytes())
        assert r["unique_ids"] == dict(series=2120, season=3002, episode=60040)
        assert r["unique_version_ids"]["episode"] == 240160
        assert r["export_verified"]
    finally:
        case.doCleanups()


if __name__ == "__main__":
    run()

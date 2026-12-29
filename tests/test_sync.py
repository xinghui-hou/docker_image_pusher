import datetime as dt
import unittest
from unittest.mock import patch, call

from scripts import sync_images as sync
from scripts import update_images as update


class SyncTest(unittest.TestCase):
    images = sync.parse_images([
        "# >>> BEGIN managed: docker.io/ns/example >>>",
        "ns/example:latest",
        "ns/example:v1.0.0",
        "# <<< END managed: docker.io/ns/example <<<",
    ])

    def test_names_and_platforms(self):
        images = sync.parse_images([
            " # ignored", "a/foo", "b/foo:v3", "--platform=arm64 host:5000/ns/bar:v1",
            "--platform linux/arm64 hello@sha256:123",
        ])
        self.assertEqual([i.target for i in images],
                         ["a_foo:latest", "b_foo:v3", "arm64_bar:v1", "linux_arm64_hello:latest"])
        self.assertEqual(images[2].platform, "linux/arm64")
        self.assertFalse(images[0].managed_latest)

    @patch.object(sync, "crane")
    def test_version_first_then_local_alias(self, crane):
        crane.side_effect = ["sha", None, "", "sha", "sha", "old", "", "sha"]
        self.assertEqual(sync.sync(self.images, "registry/ns"), 0)
        copies = [c for c in crane.call_args_list if c.args[0] == "copy"]
        self.assertEqual(copies, [
            call("copy", "--jobs", "2", "ns/example@sha", "registry/ns/example:v1.0.0"),
            call("copy", "--jobs", "2", "registry/ns/example@sha", "registry/ns/example:latest"),
        ])

    @patch.object(sync, "crane", return_value="sha")
    def test_existing_tags_and_dry_run(self, crane):
        self.assertEqual(sync.sync(self.images, "registry/ns"), 0)
        self.assertEqual(crane.call_count, 4)
        self.assertEqual(sync.sync(self.images), 0)
        self.assertEqual(crane.call_count, 6)
        self.assertTrue(all(c.args[0] == "digest" for c in crane.call_args_list))

    @patch.object(sync, "crane")
    def test_verify_failure_keeps_latest_and_continues(self, crane):
        images = self.images[:1] + sync.parse_images(["other:stable"]) + self.images[1:]
        crane.side_effect = ["sha", None, "", "wrong", "other", "other", "sha"]
        self.assertEqual(sync.sync(images, "registry/ns"), 1)
        self.assertIn(call("digest", "--platform", "linux/amd64", "other:stable"), crane.call_args_list)
        self.assertNotIn("registry/ns/example:latest", str(crane.call_args_list))

    @patch.object(sync, "crane")
    def test_latest_moved_after_discovery(self, crane):
        crane.side_effect = ["sha", "sha", "new"]
        self.assertEqual(sync.sync(self.images, "registry/ns"), 1)
        self.assertEqual(crane.call_count, 3)


class VersionTest(unittest.TestCase):
    def test_hub_fractional_seconds(self):
        row, = update._rows_from_results([{"last_updated": "2026-10-30T01:46:51.58698Z"}])
        self.assertEqual(row["last_updated"].microsecond, 586980)

    def test_unapproved_variant_holds_block(self):
        rows = [{"name": tag, "digest": "shared"} for tag in ("latest", "v0.4.1-rocm")]
        self.assertEqual(update.build_block({"source": "ns/repo"}, rows, 90, 3),
                         ([], "no-match"))

    def test_keep_three_and_pin_latest(self):
        rows = [{"name": tag, "digest": tag, "last_updated": dt.datetime.now(dt.timezone.utc)}
                for tag in ("v0.4.0", "v0.4.1", "v0.3.0", "v0.2.0", "v0.1.0")]
        rows.append(dict(rows[-1], name="latest"))
        block, _ = update.build_block({"source": "ns/repo"}, rows, 90, 3)
        self.assertEqual(block[2:-1], ["ns/repo:latest", "ns/repo:v0.4.1",
                                       "ns/repo:v0.3.0", "ns/repo:v0.1.0"])


if __name__ == "__main__":
    unittest.main()

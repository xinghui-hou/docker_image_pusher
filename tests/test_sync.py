import datetime as dt
import unittest
from unittest.mock import patch, call
import subprocess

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


class TransferTest(unittest.TestCase):
    @patch("pathlib.Path.read_text", return_value="wchar: 0")
    @patch.object(subprocess, "Popen")
    def test_stuck_copy_is_stopped(self, popen, read):
        proc = popen.return_value.__enter__.return_value
        timeout = subprocess.TimeoutExpired("crane", 60)
        proc.communicate.side_effect = [timeout] * 4 + [("", "")]
        result = sync.copy_image(["crane", "copy"])
        proc.kill.assert_called_once()
        self.assertIn("timeout", result.stderr)

    @patch("pathlib.Path.read_text", side_effect=[f"wchar: {i * 2**22}" for i in range(6)])
    @patch.object(subprocess, "Popen")
    def test_large_layer_can_keep_streaming(self, popen, read):
        proc = popen.return_value.__enter__.return_value
        proc.returncode = 0
        proc.communicate.side_effect = [subprocess.TimeoutExpired("crane", 60)] * 6 + [("", "")]
        self.assertEqual(sync.copy_image(["crane", "copy"]).returncode, 0)
        proc.kill.assert_not_called()


class VersionTest(unittest.TestCase):
    def test_hub_fractional_seconds(self):
        row, = update._rows_from_results([{"last_updated": "2026-10-30T01:46:51.58698Z"}])
        self.assertEqual(row["last_updated"].microsecond, 586980)

    now = dt.datetime(2026, 12, 29, 19, tzinfo=dt.timezone.utc)
    cutoff = update.months_ago(now, 3)

    def block(self, tags, latest, expired=()):
        rows = [{"name": tag, "digest": tag, "images": [],
                 "last_updated": self.cutoff - dt.timedelta(seconds=int(tag in expired))}
                for tag in tags]
        rows.append({"name": "latest", "digest": latest, "images": []})
        cfg = {"source": "ns/repo", "preferred_variants": ["", "-cu128"]}
        block, _ = update.build_block(cfg, rows, self.cutoff, 3)
        return [line.split(":")[-1] for line in block if not line.startswith("#")]

    def test_three_calendar_months(self):
        self.assertEqual(self.cutoff, self.now.replace(month=9))
        may = self.now.replace(year=2024, month=5, day=31)
        self.assertEqual(update.months_ago(may, 3), may.replace(month=2, day=29))

    def test_full_versions_and_alias(self):
        tags = ["v0.4.0", "v0.4.1", "v0.4.1.post1", "v0.4.10", "v0.4.10-cu128",
                "v0.5.0rc1", "v0.5.0-rc1", "nightly", "v0.6.0-rocm", "v0.9.0"]
        self.assertEqual(self.block(tags, "v0.4.10", expired=["v0.9.0"]),
                         ["latest", "v0.4.10", "v0.4.1.post1", "v0.4.1"])

    def test_latest_does_not_displace_third_version(self):
        tags = ["v0.4.0", "v0.4.1", "v0.3.0", "v0.2.0"]
        self.assertEqual(self.block(tags, "v0.2.0"), ["v0.4.1", "v0.4.0", "v0.3.0"])

    def test_no_backfill_or_prerelease(self):
        tags = ["v0.1.0", "v0.2.0", "v0.3.0-rocm"]
        for alias in ("v0.1.0", "v0.3.0-rocm", "missing"):
            self.assertEqual(self.block(tags, alias, expired=["v0.1.0"]), ["v0.2.0"])


if __name__ == "__main__":
    unittest.main()

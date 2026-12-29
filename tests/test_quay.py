import datetime as dt
import json
from unittest import TestCase
from unittest.mock import patch

from scripts import sync_images as sync
from scripts import update_images as update

SRC = "quay.io/ascend/vllm-ascend"
CFG = dict(source=SRC, preferred_variants=["-a3-openeuler"],
           platforms=["linux/arm64", "linux/amd64"], latest_policy="highest")
CUTOFF = dt.datetime(2026, 9, 29, tzinfo=dt.timezone.utc)


def tag(version, offset=0):
    return dict(name=f"v{version}-a3-openeuler", manifest_digest=f"sha256:{version}",
                is_manifest_list=True, start_ts=CUTOFF.timestamp() + offset)


def index(*archs):
    return json.dumps({"manifests": [{"platform": {"os": "linux", "architecture": a}}
                                     for a in archs]})


class QuayTest(TestCase):
    @patch.object(update, "http_get_json")
    def test_filter_before_selecting_three(self, get):
        multi = dict(manifest_data=index("arm64", "amd64"))
        get.side_effect = [
            {"tags": [tag("0.35.0rc1"), tag("0.31.0"), tag("0.30.0.post2"),
                      dict(tag("0.36.0"), name="v0.36.0-a5-openeuler")],
             "has_additional": True},
            dict(manifest_data=index("amd64")), multi,
            {"tags": [tag("0.30.0.post1"), tag("0.30.0"), tag("0.29.0"),
                      tag("0.32.0", -1)], "has_additional": False}, multi, multi, multi,
        ]
        rows = update.fetch_quay_tags(CFG, CUTOFF)
        block, _ = update.build_block(CFG, rows, CUTOFF)
        self.assertIn("page=2", get.call_args_list[3].args[0])
        self.assertEqual(block[0], f"# >>> BEGIN managed: {SRC} >>>")
        images = sync.parse_images(block)
        self.assertEqual([i.target for i in images], [
            "vllm-ascend:v0.30.0.post2-a3-openeuler",
            "vllm-ascend:v0.30.0.post1-a3-openeuler",
            "vllm-ascend:v0.30.0-a3-openeuler", "vllm-ascend:latest"])
        self.assertTrue(images[-1].managed_latest)
        self.assertEqual(images[-1].source, images[0].source)
        self.assertTrue(all(i.platform == "linux/arm64,linux/amd64" for i in images))

    @patch.object(sync, "crane")
    def test_never_fall_back_to_amd64(self, crane):
        crane.side_effect = ["sha", index("amd64")]
        with self.assertRaisesRegex(RuntimeError, "arm64"):
            sync.index_digest(SRC + ":stable", "linux/arm64,linux/amd64")

    @patch.object(sync, "crane")
    def test_copies_index_by_digest(self, crane):
        multi = index("amd64", "arm64")
        crane.side_effect = ["sha", multi, None, "", "sha", "sha", multi]
        images = sync.parse_images([f"--platform=linux/arm64,linux/amd64 {SRC}:v1.0.0"])
        self.assertEqual(sync.sync(images, "registry/ns"), 0)
        crane.assert_any_call("copy", "--jobs", "2", SRC + "@sha", "registry/ns/vllm-ascend:v1.0.0")

    def test_registry_is_part_of_source(self):
        self.assertEqual(update.source_of(SRC + ":v0.1"), SRC)
        self.assertNotEqual(update.source_of("other.io/ascend/vllm-ascend:v0.1"), SRC)

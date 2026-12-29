from unittest import TestCase
from unittest.mock import patch

from scripts import preview_cleanup as preview


class CleanupTest(TestCase):
    def test_only_managed_history_for_matching_source(self):
        tags = preview.managed_tags([
            "org/demo:v0.1",
            "# >>> BEGIN managed: quay.io/ascend/demo >>>",
            "--platform=linux/arm64,linux/amd64 --tag=latest quay.io/ascend/demo:v1.3",
            "--platform=linux/arm64,linux/amd64 quay.io/ascend/demo:v1.2",
            "other/demo:v1.1",
            "# <<< END managed: quay.io/ascend/demo <<<",
            "quay.io/ascend/demo:v1.0",
        ])
        self.assertEqual(tags, {"quay.io/ascend/demo": {"v1.2"}})

    def test_protect_manual_tags_newer_versions_and_shared_digests(self):
        tags = {"v1.0": "a", "v1.1": "b", "v1.2": "c", "v1.3": "d",
                "latest": "a", "v1.4": "e", "v1.5": "f", "v0.1": "g",
                "v1.0-rc": "h", "v0.2": "i", "rollback": "i"}
        past = set(tags) - {"v0.1"}
        active = {"v1.3", "v1.4"}
        self.assertEqual(preview.candidates(tags, active, {"v1.1"}, past, [""], 3), {"v1.2"})

    def test_version_order_and_retention_floor(self):
        tags = {t: t for t in ["v0.9", "v0.10", "v0.10.post1", "v0.10.post2"]}
        for keep, expected in [(3, {"v0.9"}), (4, set())]:
            self.assertEqual(preview.candidates(tags, {"v0.10.post2"}, set(),
                                                set(tags), [""], keep), expected)

    def test_empty_or_incomplete_manifest(self):
        tags = {"v1.0": "a", "v1.1": "b"}
        for active in [set(), {"v1.2"}, {"v1.1", "v1.2"}]:
            self.assertEqual(preview.candidates(tags, active, set(), set(tags), [""], 1), set())

    @patch.object(preview, "history", return_value={"org/demo": {"v1.0"}})
    @patch.object(preview, "load_config", return_value={"images": [{"source": "org/demo"}]})
    @patch.object(preview.Path, "read_text", return_value=(
        "# >>> BEGIN managed: docker.io/org/demo >>>\norg/demo:v1.1\n"
        "# <<< END managed: docker.io/org/demo <<<\n"))
    @patch.object(preview, "crane", side_effect=["v1.0\nv1.1", "a", "b"])
    @patch("sys.argv", ["preview_cleanup", "registry/ns"])
    def test_only_reads_registry(self, crane, *_):
        preview.main()
        self.assertEqual([c.args[0] for c in crane.call_args_list], ["ls", "digest", "digest"])

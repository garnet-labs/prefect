import datetime
import io
import unittest
from contextlib import redirect_stdout
from unittest.mock import Mock, call, patch

from mirror import API, BRANCH, FORK, SOURCE, WORKFLOW, Mirror, main, replay_target

HEAD = "b" * 40
BASE_TIP = "a" * 40
MERGE_BASE = "c" * 40


class EligibilityTest(unittest.TestCase):
    def test_targets_match_only_install_inputs_from_one_ecosystem(self):
        cases = (
            ([{"filename": "uv.lock"}], "python"),
            ([{"filename": "ui/package-lock.json"}], "ui"),
            (
                [
                    {"filename": "ui-v2/package.json"},
                    {"filename": "ui-v2/package-lock.json"},
                ],
                "ui-v2",
            ),
            (
                [{"filename": "uv.lock"}, {"filename": ".github/workflows/test.yml"}],
                None,
            ),
            ([{"filename": "uv.lock"}, {"filename": "ui/package-lock.json"}], None),
            ([{"filename": "uv.lock", "previous_filename": "other.lock"}], None),
            ([], None),
        )
        for files, expected in cases:
            with self.subTest(files=files):
                self.assertEqual(replay_target(files), expected)


class SyncTest(unittest.TestCase):
    def setUp(self):
        self.api = Mock(spec=API)
        self.api.dry_run = True
        self.mirror = Mirror(self.api, 35)
        now = datetime.datetime.now(datetime.timezone.utc)
        self.pr = {
            "state": "closed",
            "merged_at": (now - datetime.timedelta(days=17)).isoformat(),
            "user": {"login": "dependabot[bot]", "id": 49699333, "type": "Bot"},
            "head": {"repo": {"full_name": SOURCE}, "sha": HEAD},
            "base": {"ref": BRANCH, "sha": BASE_TIP},
            "changed_files": 1,
        }

    def test_dry_run_uses_merge_base_and_never_needs_fork(self):
        self.api.call.side_effect = [
            self.pr,
            self.pr,
            {"merge_base_commit": {"sha": MERGE_BASE}},
        ]
        self.api.pages.return_value = [{"filename": "uv.lock"}]

        result = self.mirror.sync(42)

        self.assertEqual(
            result,
            {
                "status": "dry-run",
                "upstream_base": MERGE_BASE,
                "upstream_head": HEAD,
                "target": "python",
                "files": ["uv.lock"],
            },
        )
        self.assertEqual(
            self.api.call.call_args_list,
            [
                call(SOURCE, "pulls/42"),
                call(SOURCE, "pulls/42"),
                call(SOURCE, f"compare/{BASE_TIP}...{HEAD}?per_page=1"),
            ],
        )
        self.api.pages.assert_called_once_with(SOURCE, "pulls/42/files")
        self.api.write.assert_not_called()

    def test_manual_replay_rejects_non_dependabot_and_old_merges(self):
        for overrides in (
            {"user": {"login": "dependabot[bot]", "id": 42, "type": "Bot"}},
            {"merged_at": "2020-01-01T00:00:00Z"},
            {"merged_at": None},
            {"base": {"ref": "different", "sha": BASE_TIP}},
        ):
            with self.subTest(overrides=overrides):
                self.api.call.return_value = {**self.pr, **overrides}
                self.assertEqual(self.mirror.sync(42)["status"], "skipped")
                self.api.pages.assert_not_called()
                self.api.write.assert_not_called()

    def test_short_live_sweep_preserves_open_mirror_of_old_merge(self):
        self.api.dry_run = False
        self.api.dependency_candidates.return_value = []
        self.api.pages.return_value = [
            {
                "number": 101,
                "state": "open",
                "created_at": self.pr["merged_at"],
                "body": (
                    f"<!-- garnet-shadow-mirror upstream=42 upstream_head={HEAD} "
                    f"upstream_base={MERGE_BASE} -->"
                ),
                "head": {"repo": {"full_name": FORK}, "ref": "shadow/pr/python/42"},
                "base": {"repo": {"full_name": FORK}, "ref": "shadow/base/python/42"},
            }
        ]
        self.api.call.return_value = self.pr
        with (
            patch("mirror.API", return_value=self.api),
            patch.dict("os.environ", {"SHADOW_MIRROR_TOKEN": "unused"}),
            patch("sys.argv", ["mirror.py", "sync", "--lookback-days", "1"]),
            redirect_stdout(io.StringIO()),
        ):
            self.assertEqual(main(), 0)

        self.api.call.assert_called_once_with(SOURCE, "pulls/42")
        self.api.write.assert_not_called()

    def test_changed_source_snapshot_is_not_replayed(self):
        self.api.call.side_effect = [
            self.pr,
            {**self.pr, "head": {**self.pr["head"], "sha": "d" * 40}},
        ]
        self.api.pages.return_value = [{"filename": "uv.lock"}]
        result = self.mirror.sync(42)
        self.assertEqual(result["status"], "source changed during discovery")
        self.api.write.assert_not_called()

    def test_write_boundary(self):
        with self.assertRaises(ValueError):
            API("unused", dry_run=True).write("pulls", {})
        with self.assertRaises(ValueError):
            API("unused", dry_run=False).call(SOURCE, "pulls", "POST", {})


class ReplayTest(unittest.TestCase):
    def test_baseline_records_before_creating_head_from_that_baseline(self):
        api = Mock(spec=API)
        api.dry_run = False
        api.pages.return_value = []
        api.call.return_value = {"workflow_runs": [{"id": 1}]}
        api.write.side_effect = [
            {"sha": "baseline"},
            None,
            {"sha": "head"},
            None,
            {"number": 1, "html_url": "mirror-pr"},
        ]
        mirror = Mirror(api, 35)
        mirror.get_ref = Mock(return_value=None)
        mirror.tree = Mock(side_effect=["baseline-tree", "head-tree"])
        mirror.workflow = "trusted recorder"

        self.assertEqual(
            mirror.replay(
                42,
                {"title": "Bump package", "head": {"sha": HEAD}},
                [{"filename": "ui-v2/package-lock.json"}],
                MERGE_BASE,
                {},
                "ui-v2",
            ),
            {"status": "created", "url": "mirror-pr"},
        )
        calls = api.mock_calls
        create_base = call.write(
            "git/refs", {"ref": "refs/heads/shadow/base/ui-v2/42", "sha": "baseline"}
        )
        baseline_run = call.call(
            FORK,
            f"actions/workflows/{WORKFLOW}/runs?"
            "branch=shadow%2Fbase%2Fui-v2%2F42&head_sha=baseline",
        )
        create_head = call.write(
            "git/commits",
            {"tree": "head-tree", "parents": ["baseline"], "message": "Bump package"},
        )
        self.assertLess(calls.index(create_base), calls.index(baseline_run))
        self.assertLess(calls.index(baseline_run), calls.index(create_head))
        self.assertEqual(mirror.tree.call_args_list, [call(MERGE_BASE), call(HEAD)])
        self.assertEqual(api.write.call_args.args[1]["head"], "shadow/pr/ui-v2/42")
        self.assertEqual(api.write.call_args.args[1]["base"], "shadow/base/ui-v2/42")

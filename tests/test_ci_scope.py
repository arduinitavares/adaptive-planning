"""A focused CI run needs a verified PR diff containing only known guidance paths."""
import subprocess
import unittest
from unittest.mock import patch

from scripts import ci_tests


class TestScope(unittest.TestCase):
    def test_only_exact_guidance_paths_qualify(self):
        self.assertTrue(ci_tests.guidance_only(b"SKILL.md\0docs/operations.md\0tests/test_issue_triage.mjs\0"))
        for paths in (b"", b"README.md", b"unknown.md\0", b"README.md\nSKILL.md\0",
                      b"adaptive_planning/app.py\0README.md\0", b".github/workflows/ci.yml\0",
                      b"tests/test_service_interop.py\0", b"scripts/ci_tests.py\0", b"uv.lock\0"):
            with self.subTest(paths=paths):
                self.assertFalse(ci_tests.guidance_only(paths))

    def test_require_the_exact_merge_parents_and_fail_back_to_discovery(self):
        with patch("subprocess.check_output") as git:
            self.assertFalse(ci_tests.focused("push", "base", "head"))
            self.assertFalse(ci_tests.focused("pull_request", "", "head"))
            git.assert_not_called()
            for parents in (b"base\n", b"other head\n", b"base other\n"):
                git.return_value = parents
                self.assertFalse(ci_tests.focused("pull_request", "base", "head"))
            git.side_effect = [b"base head\n", subprocess.CalledProcessError(1, "git")]
            self.assertFalse(ci_tests.focused("pull_request", "base", "head"))
            git.side_effect = [b"base head\n", b"README.md\0"]
            self.assertTrue(ci_tests.focused("pull_request", "base", "head"))
            diff = git.call_args.args[0]
            self.assertIn("--no-renames", diff)
            self.assertIn("-z", diff)
            self.assertEqual(diff[-3:], ["HEAD^1", "HEAD", "--"])

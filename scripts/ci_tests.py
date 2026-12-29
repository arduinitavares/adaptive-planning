"""Select the Python checks for the merge commit checked out by CI."""
import os
import subprocess
import sys


# Keep this list narrow. New paths, including changes to this selector or its
# workflow, always run full discovery. The Node checks run on every change.
GUIDANCE = {
    b"README.md", b"SKILL.md",
    b"references/live-dashboard.md", b"references/measurements.md", b"references/superpowers-planning.md",
    b"docs/operations.md", b"docs/release-verification.md", b"docs/agents/triage-labels.md",
    b"docs/clients/codex.md", b"docs/clients/antigravity.md", b"docs/clients/copilot.md",
    b".github/ai-config.json", b".github/workflows/issue-triage.yml", b"tests/test_issue_triage.mjs",
}
GUIDANCE_TESTS = (
    "tests.test_ci_scope", "tests.test_service_instructions", "tests.test_service_core",
    "tests.test_service_imports", "tests.test_service_interop", "tests.test_visible_roadmap",
    "tests.test_planning_scenarios", "tests.test_roadmap_contract",
)


def guidance_only(paths: bytes) -> bool:
    return paths.endswith(b"\0") and all(path in GUIDANCE for path in paths[:-1].split(b"\0"))


def focused(event: str, base: str, head: str) -> bool:
    if event != "pull_request" or not base or not head:
        return False
    try:
        parents = subprocess.check_output(["git", "show", "-s", "--format=%P", "HEAD"]).split()
        if parents != [base.encode(), head.encode()]:
            return False
        # Count both sides of a rename. A deletion outside the list must never
        # look like a guidance-only edit, even with unusual file names.
        paths = subprocess.check_output(["git", "diff", "--no-renames", "--name-only", "-z", "HEAD^1", "HEAD", "--"])
    except (OSError, subprocess.CalledProcessError):
        return False
    return guidance_only(paths)


if __name__ == "__main__":
    if focused(os.getenv("GITHUB_EVENT_NAME", ""), os.getenv("PR_BASE", ""), os.getenv("PR_HEAD", "")):
        print("Running guidance and client contract tests", flush=True)
        args = GUIDANCE_TESTS
    else:
        print("Running full Python discovery", flush=True)
        args = ("discover", "-s", "tests", "-p", "test_*.py")
    os.execv(sys.executable, [sys.executable, "-B", "-m", "unittest", *args, "--durations", "10"])

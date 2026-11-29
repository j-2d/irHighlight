import unittest
from pathlib import Path

import yaml

WORKFLOW_PATH = (
    Path(__file__).resolve().parents[1] / ".github" / "workflows" / "build-exe.yml"
)


class WorkflowGateTests(unittest.TestCase):
    """Guard the PR gate: removing it must fail the test suite."""

    @classmethod
    def setUpClass(cls):
        cls.workflow = yaml.safe_load(WORKFLOW_PATH.read_text(encoding="utf-8"))
        # YAML 1.1 (PyYAML) parses the `on:` key as the boolean True.
        cls.triggers = cls.workflow.get("on")
        if cls.triggers is None:
            cls.triggers = cls.workflow.get(True)

    def test_pull_request_trigger_is_limited_to_main(self):
        self.assertIn("pull_request", self.triggers)
        self.assertEqual(["main"], self.triggers["pull_request"]["branches"])

    def test_push_trigger_is_limited_to_main(self):
        self.assertIn("push", self.triggers)
        self.assertEqual(["main"], self.triggers["push"]["branches"])

    def test_test_job_has_the_required_check_name(self):
        jobs = self.workflow["jobs"]
        self.assertIn("test", jobs)
        self.assertEqual("Run tests", jobs["test"]["name"])

    def test_build_job_depends_on_test(self):
        jobs = self.workflow["jobs"]
        self.assertIn("build", jobs)
        self.assertEqual("test", jobs["build"]["needs"])

    def test_build_job_runs_only_on_push(self):
        jobs = self.workflow["jobs"]
        self.assertEqual("github.event_name == 'push'", jobs["build"]["if"])


if __name__ == "__main__":
    unittest.main()

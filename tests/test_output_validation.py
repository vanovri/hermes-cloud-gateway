import importlib.util
from pathlib import Path
import sys
import tempfile
import types
import unittest
from unittest.mock import Mock, patch


OPS = Path(__file__).resolve().parents[1] / "ops"
constants = types.ModuleType("hermes_constants")
constants.get_hermes_home = lambda: None
with patch.dict(sys.modules, {"hermes_constants": constants}):
    spec = importlib.util.spec_from_file_location("output_validation", OPS / "output_validation.py")
    output_validation = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(output_validation)


def environment_modules(builder):
    tools = types.ModuleType("tools")
    tools.__path__ = []
    environments = types.ModuleType("tools.environments")
    environments.__path__ = []
    local = types.ModuleType("tools.environments.local")
    local.build_subprocess_env = builder
    return {
        "tools": tools,
        "tools.environments": environments,
        "tools.environments.local": local,
    }


class OutputValidationTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.home = Path(self.temporary.name) / "profile"
        self.scripts = self.home / "scripts"
        self.scripts.mkdir(parents=True)
        (self.scripts / "validate.py").write_text("pass\n")

    def test_validator_must_be_a_python_file_inside_profile_scripts(self):
        # The first two files exist, so only the folder check and the suffix check can reject them.
        (self.home / "outside.py").write_text("pass\n")
        (self.scripts / "validate.sh").write_text("true\n")
        builder = Mock(return_value={})
        with patch.dict(sys.modules, environment_modules(builder)), \
                patch.object(output_validation, "get_hermes_home", return_value=self.home), \
                patch.object(output_validation.subprocess, "run") as run:
            for validator in ("../outside.py", "validate.sh", "missing.py"):
                with self.subTest(validator=validator), self.assertRaisesRegex(ValueError, "inside profile scripts"):
                    output_validation.prepare_output({"output_validator": validator}, "result")
        run.assert_not_called()

    def test_prepare_is_cached_and_commit_uses_prepared_output(self):
        builder = Mock(return_value={"PROFILE": "test"})
        process = Mock(returncode=0, stdout="prepared\n")
        with patch.dict(sys.modules, environment_modules(builder)), \
                patch.object(output_validation, "get_hermes_home", return_value=self.home), \
                patch.object(output_validation.subprocess, "run", return_value=process) as run:
            job = {"output_validator": "validate.py"}
            self.assertEqual(output_validation.prepare_output(job, "raw"), "prepared")
            self.assertEqual(output_validation.prepare_output(job, "prepared"), "prepared")
            output_validation.commit_output(job, "prepared")

        self.assertEqual(run.call_count, 2)
        self.assertEqual(run.call_args.args[0][-1], "commit")
        self.assertEqual(run.call_args.kwargs["input"], "prepared")
        self.assertEqual(run.call_args.kwargs["env"]["HERMES_HOME"], str(self.home))
        self.assertEqual(run.call_args.kwargs["timeout"], 75)
        self.assertEqual(builder.call_count, 2)
        builder.assert_called_with(strip_launch_profile=True)

    def test_failed_or_empty_validator_output_is_rejected(self):
        builder = Mock(return_value={})
        responses = [Mock(returncode=1, stdout="ignored"), Mock(returncode=0, stdout=" \n")]
        with patch.dict(sys.modules, environment_modules(builder)), \
                patch.object(output_validation, "get_hermes_home", return_value=self.home), \
                patch.object(output_validation.subprocess, "run", side_effect=responses):
            for _ in responses:
                with self.assertRaisesRegex(ValueError, "failed closed"):
                    output_validation.prepare_output({"output_validator": "validate.py"}, "result")


if __name__ == "__main__":
    unittest.main()

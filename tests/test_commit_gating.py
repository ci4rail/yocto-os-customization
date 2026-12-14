"""Commit gating: a candidate is committed only once the Core OS is healthy.

The Core OS Health monitor answers through ``ci4rail-health-status``: exit 0
means every Critical service is healthy, anything else means not (yet)
healthy, with a one-line reason on stdout.  See ci4rail/yocto-images#162.
"""

import contextlib
import importlib.machinery
import importlib.util
import io
import json
import os
import stat
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from os_customization import manager as manager_module
from os_customization.manager import CustomizationManager, wait_until_core_os_healthy

REPO_ROOT = Path(__file__).resolve().parents[1]
CHECK_HELPER = REPO_ROOT / "libexec" / "os-customization-check"
SET_TOOL = REPO_ROOT / "bin" / "os-customization-set"


class FakeClock:
    """Monotonic clock whose sleep advances time instantly."""

    def __init__(self) -> None:
        self.now = 1000.0

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds


def scripted_health_status(directory: Path, answers: list[tuple[int, str]]) -> Path:
    """Create a fake health-status command that gives one answer per call.

    The last answer repeats once the script is exhausted.
    """
    state = directory / "calls"
    state.write_text("0", encoding="utf-8")
    command = directory / "ci4rail-health-status"
    command.write_text(
        "#!/bin/sh\n"
        f"answers='{json.dumps(answers)}'\n"
        f"state='{state}'\n"
        "n=$(cat \"$state\")\n"
        "echo $((n + 1)) > \"$state\"\n"
        "exec python3 -c 'import json,sys; a=json.loads(sys.argv[1]); "
        "code, reason = a[min(int(sys.argv[2]), len(a) - 1)]; print(reason); sys.exit(code)' "
        "\"$answers\" \"$n\"\n",
        encoding="utf-8",
    )
    command.chmod(command.stat().st_mode | stat.S_IXUSR)
    return command


def calls(command: Path) -> int:
    return int((command.parent / "calls").read_text(encoding="utf-8"))


class WaitUntilCoreOsHealthyTests(unittest.TestCase):
    def setUp(self) -> None:
        self._temp = tempfile.TemporaryDirectory()
        self.directory = Path(self._temp.name)
        self.clock = FakeClock()

    def tearDown(self) -> None:
        self._temp.cleanup()

    def wait(self, command: Path, deadline_seconds: float = 600, poll_interval_seconds: float = 5):
        return wait_until_core_os_healthy(
            command=command,
            deadline_seconds=deadline_seconds,
            poll_interval_seconds=poll_interval_seconds,
            monotonic=self.clock.monotonic,
            sleep=self.clock.sleep,
        )

    def test_healthy_at_first_answer(self) -> None:
        command = scripted_health_status(self.directory, [(0, "all critical services healthy")])

        healthy, reason = self.wait(command)

        self.assertTrue(healthy)
        self.assertEqual(calls(command), 1)
        self.assertEqual(self.clock.now, 1000.0)

    def test_waits_through_unhealthy_answers_until_healthy(self) -> None:
        command = scripted_health_status(
            self.directory,
            [
                (1, "grace period: docker.service not active yet"),
                (1, "grace period: docker.service not active yet"),
                (0, "all critical services healthy"),
            ],
        )

        healthy, reason = self.wait(command, poll_interval_seconds=5)

        self.assertTrue(healthy)
        self.assertEqual(calls(command), 3)
        self.assertEqual(self.clock.now, 1010.0)

    def test_gives_up_at_the_deadline_with_the_monitors_reason(self) -> None:
        command = scripted_health_status(self.directory, [(1, "docker.service: probe failed")])

        healthy, reason = self.wait(command, deadline_seconds=600, poll_interval_seconds=60)

        self.assertFalse(healthy)
        self.assertIn("docker.service: probe failed", reason)
        self.assertIn("600", reason)
        # Polls until the deadline, not beyond it.
        self.assertEqual(self.clock.now, 1600.0)
        self.assertEqual(calls(command), 11)

    def test_core_os_without_health_monitor_counts_as_healthy(self) -> None:
        healthy, reason = self.wait(self.directory / "missing" / "ci4rail-health-status")

        self.assertTrue(healthy)
        self.assertIn("no Health monitor", reason)
        self.assertEqual(self.clock.now, 1000.0)

    def test_hanging_health_status_counts_as_unhealthy(self) -> None:
        command = self.directory / "ci4rail-health-status"
        command.write_text("#!/bin/sh\nexec sleep 30\n", encoding="utf-8")
        command.chmod(0o755)

        healthy, reason = wait_until_core_os_healthy(
            command=command,
            deadline_seconds=0,
            poll_interval_seconds=5,
            command_timeout_seconds=0.2,
            monotonic=self.clock.monotonic,
            sleep=self.clock.sleep,
        )

        self.assertFalse(healthy)
        self.assertIn("did not answer", reason)


def load_check_helper():
    loader = importlib.machinery.SourceFileLoader("os_customization_check", str(CHECK_HELPER))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


class CheckHelperCommitGatingTests(unittest.TestCase):
    """``os-customization-check`` commits a candidate only on a healthy Core OS."""

    def setUp(self) -> None:
        self._temp = tempfile.TemporaryDirectory()
        self.directory = Path(self._temp.name)
        self.root = self.directory / "state"
        self.manager = CustomizationManager(root=self.root)
        self.manager.ensure_layout()
        self.manager.slot("A").manifest_path.write_text(
            json.dumps({"format_version": 1, "version": "candidate", "health_checks": []}),
            encoding="utf-8",
        )
        status = self.manager.read_status()
        status.update({"candidate_slot": "A", "candidate_version": "candidate", "candidate_state": "pending"})
        self.manager.write_status(status)
        boot_selection = self.directory / "boot-selection.json"
        boot_selection.write_text(json.dumps({"selected_slot": "A"}), encoding="utf-8")
        self.environment = {
            "OS_CUSTOMIZATION_ROOT": str(self.root),
            "OS_CUSTOMIZATION_BOOT_SELECTION_PATH": str(boot_selection),
            "OS_CUSTOMIZATION_REBOOT": "0",
        }

    def tearDown(self) -> None:
        self._temp.cleanup()

    def run_check(self, health_status: Path) -> tuple[int, str]:
        helper = load_check_helper()
        stderr = io.StringIO()
        with mock.patch.dict(os.environ, self.environment), mock.patch.multiple(
            manager_module,
            CORE_OS_HEALTH_STATUS_COMMAND=health_status,
            CORE_OS_HEALTH_DEADLINE_SECONDS=0.3,
            CORE_OS_HEALTH_POLL_INTERVAL_SECONDS=0.01,
        ), contextlib.redirect_stderr(stderr):
            returncode = helper.main()
        return returncode, stderr.getvalue()

    def test_commits_when_core_os_is_healthy(self) -> None:
        command = scripted_health_status(
            self.directory, [(1, "grace period"), (0, "all critical services healthy")]
        )

        returncode, _ = self.run_check(command)

        self.assertEqual(returncode, 0)
        status = self.manager.read_status()
        self.assertIsNone(status["candidate_slot"])
        self.assertEqual(status["active_slot"], "A")
        self.assertEqual(status["last_good_slot"], "A")

    def test_rolls_back_when_core_os_stays_unhealthy_until_the_deadline(self) -> None:
        command = scripted_health_status(self.directory, [(1, "docker.service: probe failed")])

        returncode, stderr = self.run_check(command)

        self.assertEqual(returncode, 1)
        status = self.manager.read_status()
        self.assertIsNone(status["candidate_slot"])
        self.assertEqual(status["candidate_state"], "rolled-back")
        self.assertIsNone(status["active_slot"])
        self.assertIn("docker.service: probe failed", status["rollback_reason"])
        self.assertIn("docker.service: probe failed", stderr)

    def health_status_running(self, set_arguments: str) -> Path:
        """Fake health-status that runs os-customization-set, then reports healthy.

        It reports unhealthy if os-customization-set does not finish in time,
        e.g. because the lifecycle lock is held.
        """
        command = self.directory / "ci4rail-health-status"
        command.write_text(
            "#!/bin/sh\n"
            f"PYTHONPATH='{REPO_ROOT / 'python'}' timeout 5 '{sys.executable}' '{SET_TOOL}' --root '{self.root}' "
            f"{set_arguments} >/dev/null || {{ echo 'os-customization-set blocked'; exit 1; }}\n"
            "echo healthy\n",
            encoding="utf-8",
        )
        command.chmod(0o755)
        return command

    def test_lifecycle_status_stays_readable_while_waiting(self) -> None:
        returncode, stderr = self.run_check(self.health_status_running("status"))

        self.assertEqual(returncode, 0, stderr)
        self.assertEqual(self.manager.read_status()["active_slot"], "A")

    def test_candidate_rolled_back_while_waiting_is_not_committed(self) -> None:
        returncode, stderr = self.run_check(self.health_status_running("rollback"))

        self.assertEqual(returncode, 1, stderr)
        status = self.manager.read_status()
        self.assertIsNone(status["active_slot"])
        self.assertEqual(status["candidate_state"], "rolled-back")
        self.assertEqual(status["rollback_reason"], "manual rollback requested")

    def test_commits_on_core_os_without_health_monitor(self) -> None:
        returncode, _ = self.run_check(self.directory / "missing" / "ci4rail-health-status")

        self.assertEqual(returncode, 0)
        self.assertEqual(self.manager.read_status()["active_slot"], "A")


if __name__ == "__main__":
    unittest.main()

"""Tests for the sandboxed command runner (Run 78: OpenHands sandbox port)."""
import os
import tempfile
import time
import unittest
from unittest import mock

from src.execution.sandbox import (
    DEFAULT_MAX_CPU_SEC,
    DEFAULT_MAX_MEMORY_MB,
    DEFAULT_TIMEOUT_SEC,
    MAX_TIMEOUT_SEC,
    SandboxRunner,
    build_sandbox_env,
    is_secret_env_name,
)


class TestSecretEnvNames(unittest.TestCase):
    def test_secret_markers(self):
        for name in (
            "API_KEY",
            "GEMINI_API_KEY",
            "MY_TOKEN",
            "SECRET",
            "DB_PASSWORD",
            "PASSWD",
            "CREDENTIALS",
            "PRIVATE_KEY",
            "BEARER",
            "AUTH_HEADER",
        ):
            self.assertTrue(is_secret_env_name(name), name)

    def test_safe_names(self):
        for name in ("PATH", "HOME", "LANG", "USERNAME", "SAFE_FLAG", "MY_VAR", "", None):
            self.assertFalse(is_secret_env_name(name), repr(name))


class TestBuildSandboxEnv(unittest.TestCase):
    def test_allowlist_passthrough_but_no_secrets(self):
        with mock.patch.dict(os.environ, {"ELORA_TEST_FAKE_KEY": "leak-me"}, clear=False):
            env, dropped = build_sandbox_env()
        self.assertIn("PATH", env)
        self.assertNotIn("ELORA_TEST_FAKE_KEY", env)
        self.assertNotIn("GEMINI_API_KEY", env)
        self.assertNotIn("INCEPTION_API_KEY", env)
        self.assertEqual(dropped, [])

    def test_extra_env_secret_names_dropped(self):
        env, dropped = build_sandbox_env(
            {"MY_API_KEY": "x", "SAFE_FLAG": "yes", "OTHER_TOKEN": "y"}
        )
        self.assertEqual(env.get("SAFE_FLAG"), "yes")
        self.assertNotIn("MY_API_KEY", env)
        self.assertNotIn("OTHER_TOKEN", env)
        self.assertEqual(dropped, ["MY_API_KEY", "OTHER_TOKEN"])

    def test_run_dir_temp_vars(self):
        env, _ = build_sandbox_env(run_dir="/tmp/sbx-1")
        self.assertEqual(env.get("HOME"), "/tmp/sbx-1")
        self.assertEqual(env.get("TMPDIR"), "/tmp/sbx-1")


class TestSandboxRunner(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = os.path.join(self.tmp.name, "sandbox")
        self.runner = SandboxRunner(self.root)

    def tearDown(self):
        self.tmp.cleanup()

    def test_echo_ok_and_dir_cleaned(self):
        res = self.runner.run("echo hello-sandbox")
        self.assertTrue(res["ok"], res)
        self.assertTrue(res["sandboxed"])
        self.assertEqual(res["exitCode"], 0)
        self.assertIn("hello-sandbox", res["stdout"])
        self.assertFalse(res["timedOut"])
        self.assertNotIn("sandboxDir", res)
        self.assertEqual(os.listdir(self.root), [])

    def test_failing_command(self):
        res = self.runner.run("exit 3")
        self.assertFalse(res["ok"])
        self.assertEqual(res["exitCode"], 3)
        self.assertFalse(res["timedOut"])

    def test_empty_and_nonstring_command(self):
        for bad in ("", "   ", None, 123):
            res = self.runner.run(bad)
            self.assertFalse(res["ok"], repr(bad))
            self.assertIn("error", res)

    def test_stderr_captured_separately(self):
        res = self.runner.run("echo out; echo err 1>&2")
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["stdout"].strip(), "out")
        self.assertEqual(res["stderr"].strip(), "err")

    def test_cwd_is_fresh_sandbox_dir(self):
        res = self.runner.run("pwd", keep_dir=True)
        self.assertTrue(res["ok"], res)
        run_dir = res["sandboxDir"]
        self.assertTrue(run_dir.startswith(os.path.abspath(self.root)))
        self.assertEqual(res["stdout"].strip(), run_dir)
        # A file written by one run is not visible to the next (fresh dir).
        res2 = self.runner.run("ls")
        self.assertEqual(res2["stdout"].strip(), "")

    def test_keep_dir_file_survives(self):
        res = self.runner.run("echo data > created.txt", keep_dir=True)
        self.assertTrue(res["ok"], res)
        with open(os.path.join(res["sandboxDir"], "created.txt")) as f:
            self.assertEqual(f.read().strip(), "data")

    def test_secrets_never_reach_child(self):
        with mock.patch.dict(
            os.environ,
            {"ELORA_TEST_FAKE_API_KEY": "leak-me-123", "ELORA_TEST_TOKEN": "tok-456"},
            clear=False,
        ):
            res = self.runner.run("env")
        self.assertTrue(res["ok"], res)
        self.assertNotIn("leak-me-123", res["stdout"])
        self.assertNotIn("tok-456", res["stdout"])
        self.assertNotIn("ELORA_TEST_FAKE_API_KEY", res["stdout"])
        self.assertIn("PATH=", res["stdout"])

    def test_extra_env_safe_passes_secret_dropped(self):
        res = self.runner.run(
            "echo \"flag=$SAFE_FLAG key=$MY_API_KEY\"",
            extra_env={"SAFE_FLAG": "yes", "MY_API_KEY": "nope"},
        )
        self.assertTrue(res["ok"], res)
        self.assertIn("flag=yes", res["stdout"])
        self.assertNotIn("nope", res["stdout"])
        self.assertEqual(res["droppedEnv"], ["MY_API_KEY"])

    def test_home_and_tmpdir_inside_sandbox(self):
        res = self.runner.run("echo \"home=$HOME tmp=$TMPDIR\"", keep_dir=True)
        self.assertTrue(res["ok"], res)
        self.assertIn("home=" + res["sandboxDir"], res["stdout"])
        self.assertIn("tmp=" + res["sandboxDir"], res["stdout"])

    def test_timeout_kills_and_reports(self):
        started = time.monotonic()
        res = self.runner.run("sleep 10", timeout_sec=1)
        self.assertFalse(res["ok"])
        self.assertTrue(res["timedOut"])
        self.assertIsNone(res["exitCode"])
        self.assertIn("Timed out", res["error"])
        self.assertLess(time.monotonic() - started, 6)

    def test_output_cap_truncates(self):
        # 100 is below the 1024-char floor, so the floor applies; use 1024.
        runner = SandboxRunner(self.root, output_cap_chars=1024)
        res = runner.run("python3 -c 'print(\"y\" * 2000)'")
        self.assertTrue(res["ok"], res)
        self.assertEqual(len(res["stdout"]), 1024)
        self.assertTrue(res["stdoutTruncated"])
        self.assertFalse(res["stderrTruncated"])

    def test_output_cap_floor(self):
        runner = SandboxRunner(self.root, output_cap_chars=100)
        self.assertEqual(runner.output_cap_chars, 1024)

    def test_constructor_clamps(self):
        runner = SandboxRunner(self.root, timeout_sec=9999, max_cpu_sec=0, max_memory_mb=1)
        self.assertEqual(runner.timeout_sec, MAX_TIMEOUT_SEC)
        self.assertEqual(runner.max_cpu_sec, 1)
        self.assertEqual(runner.max_memory_mb, 16)
        self.assertEqual(runner.timeout_sec, 300)
        default_runner = SandboxRunner(self.root, timeout_sec="bogus")
        self.assertEqual(default_runner.timeout_sec, DEFAULT_TIMEOUT_SEC)

    def test_run_timeout_clamped(self):
        # 9999s asked -> clamped to 300s; a fast command still finishes.
        res = self.runner.run("echo fast", timeout_sec=9999)
        self.assertTrue(res["ok"], res)

    def test_posix_resource_limits_apply(self):
        res = self.runner.run("ulimit -v; ulimit -t")
        self.assertTrue(res["ok"], res)
        lines = res["stdout"].strip().splitlines()
        self.assertEqual(lines[0], str(DEFAULT_MAX_MEMORY_MB * 1024))
        self.assertEqual(lines[1], str(DEFAULT_MAX_CPU_SEC))

    def test_guard_blocks_before_spawn(self):
        runner = SandboxRunner(
            self.root, guard=lambda cmd: "nope" if "badword" in cmd else None
        )
        res = runner.run("echo badword here")
        self.assertFalse(res["ok"])
        self.assertTrue(res["blocked"])
        self.assertEqual(res["error"], "nope")
        self.assertEqual(os.listdir(self.root), [])
        ok = runner.run("echo fine")
        self.assertTrue(ok["ok"], ok)

    def test_guard_exception_does_not_block(self):
        def raising_guard(cmd):
            raise RuntimeError("guard broke")

        runner = SandboxRunner(self.root, guard=raising_guard)
        res = runner.run("echo still-runs")
        self.assertTrue(res["ok"], res)

    @unittest.skipIf(os.name == "nt", "cmd.exe exists on Windows")
    def test_spawn_failure_is_honest_error(self):
        runner = SandboxRunner(self.root, shell="cmd")
        res = runner.run("echo hi")
        self.assertFalse(res["ok"])
        self.assertIn("Could not start", res["error"])

    def test_cleanup_stale(self):
        old_dir = os.path.join(self.root, "run-old123456")
        fresh_dir = os.path.join(self.root, "run-fresh12345")
        other_dir = os.path.join(self.root, "not-a-run")
        stray_file = os.path.join(self.root, "run-afile")
        for d in (old_dir, fresh_dir, other_dir):
            os.makedirs(d, exist_ok=True)
        with open(stray_file, "w") as f:
            f.write("x")
        old_time = time.time() - 90000
        os.utime(old_dir, (old_time, old_time))
        removed = self.runner.cleanup_stale(max_age_sec=3600)
        self.assertEqual(removed, 1)
        self.assertFalse(os.path.exists(old_dir))
        self.assertTrue(os.path.isdir(fresh_dir))
        self.assertTrue(os.path.isdir(other_dir))
        self.assertTrue(os.path.isfile(stray_file))

    def test_cleanup_stale_missing_root(self):
        runner = SandboxRunner(os.path.join(self.tmp.name, "nope"))
        self.assertEqual(runner.cleanup_stale(), 0)


class TestPcControllerSandboxTool(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.files_dir = os.path.join(self.tmp.name, "05_Tasks_And_Files")
        os.makedirs(self.files_dir, exist_ok=True)
        patcher = mock.patch(
            "src.automation.pc_controller.get_workspace_paths",
            return_value={"files_dir": self.files_dir, "root": self.tmp.name},
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(self.tmp.cleanup)
        from src.automation.pc_controller import PcController

        self.ctrl = PcController(
            should_send_screenshots=lambda: False,
            send_video_frame=lambda b64: None,
        )

    def test_sandboxed_tool_runs(self):
        res = self.ctrl.execute("run_sandboxed_command", {"command": "echo sandboxed-ok"})
        self.assertTrue(res["ok"], res)
        self.assertTrue(res["sandboxed"])
        self.assertIn("sandboxed-ok", res["stdout"])
        self.assertEqual(res["exitCode"], 0)

    def test_sandboxed_tool_keep_dir(self):
        res = self.ctrl.execute(
            "run_sandboxed_command",
            {"command": "echo kept > kept.txt", "keepDir": True},
        )
        self.assertTrue(res["ok"], res)
        self.assertTrue(os.path.isfile(os.path.join(res["sandboxDir"], "kept.txt")))
        self.assertTrue(res["sandboxDir"].startswith(os.path.join(self.files_dir, "Sandbox")))

    def test_sandboxed_tool_missing_command(self):
        res = self.ctrl.execute("run_sandboxed_command", {"command": "  "})
        self.assertFalse(res["ok"])
        self.assertTrue(res["sandboxed"])

    def test_sandboxed_tool_bad_extra_env_type(self):
        res = self.ctrl.execute(
            "run_sandboxed_command", {"command": "echo hi", "extraEnv": "nope"}
        )
        self.assertFalse(res["ok"])

    def test_sandboxed_tool_guard_blocks_unsafe_scan(self):
        # Same pattern the PowerShell guard refuses: unbounded recurse scan.
        res = self.ctrl.execute(
            "run_sandboxed_command",
            {"command": 'Get-ChildItem -Path "$env:LOCALAPPDATA\\hermes" -Recurse'},
        )
        self.assertFalse(res["ok"], res)
        self.assertTrue(res.get("blocked"))

    def test_tool_declaration_present(self):
        from src.automation.pc_controller import PC_TOOL_DECLARATIONS

        decls = {d["name"]: d for d in PC_TOOL_DECLARATIONS}
        self.assertIn("run_sandboxed_command", decls)
        self.assertIn("command", decls["run_sandboxed_command"]["parameters"]["required"])
        self.assertIn("run_powershell", decls)


if __name__ == "__main__":
    unittest.main()

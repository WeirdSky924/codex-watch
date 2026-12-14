import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from unittest.mock import ANY, DEFAULT, call, patch

from codex_goal_watchdog import __version__
from codex_goal_watchdog.__main__ import (
    _attach_tmux_session,
    _wait_for_guardian_codex,
    guardian_main,
    main,
    start_main,
)
from codex_goal_watchdog.bindings import SessionBinding
from codex_goal_watchdog.tmux_control import RecoveryInProgress


class ConsoleEntrypointTests(unittest.TestCase):
    def setUp(self):
        running = patch("codex_goal_watchdog.__main__.pane_codex_running", return_value=True)
        running.start()
        self.addCleanup(running.stop)

    @patch("codex_goal_watchdog.__main__._stop_session")
    def test_stop_dispatch(self, stop):
        main(["start", "stop", "--session", "alpha"])
        stop.assert_called_once_with("alpha")
        with patch.object(sys, "argv", ["codex-watch", "stop"]):
            start_main()
        stop.assert_called_with("codex-goal")

    def test_stop_bound_session(self):
        binding = SessionBinding("alpha", "550e8400-e29b-41d4-a716-446655440000", Path.cwd())
        with patch.multiple("codex_goal_watchdog.__main__", load_session_binding=DEFAULT,
                            tmux_session_exists=DEFAULT, tmux_get_thread_id=DEFAULT,
                            CodexAppServerClient=DEFAULT, _guardian_unit_installed=DEFAULT,
                            _run_command=DEFAULT) as mocks:
            mocks["load_session_binding"].return_value = binding
            mocks["tmux_session_exists"].side_effect = [True, True, False]
            mocks["tmux_get_thread_id"].return_value = binding.thread_id
            client = mocks["CodexAppServerClient"].return_value.__enter__.return_value
            client.get_goal.return_value = dict(status="active", objective="task", tokenBudget=42)
            client.set_goal.return_value = dict(status="paused")
            main(["stop", "--session", "alpha"])
            mocks["_run_command"].assert_has_calls([
                call(["systemctl", "--user", "disable", "--now", "codex-watch-guardian@alpha.service"]),
                call(["tmux", "kill-session", "-t", "=alpha"]),
            ])
            client.set_goal.assert_called_once_with(thread_id=binding.thread_id,
                objective="task", token_budget=42, status="paused", origin="user")

    def test_wait_for_guardian_recovery_handles_missing_session_and_codex(self):
        session_states = iter([False, True, True])
        codex_states = iter([False, True])
        sleeps = []

        _wait_for_guardian_codex(
            "codex-goal",
            timeout_seconds=10,
            session_exists=lambda _session: next(session_states),
            codex_running=lambda _session: next(codex_states),
            sleeper=sleeps.append,
        )

        self.assertEqual([1, 1], sleeps)

    def test_wait_for_guardian_recovery_reports_timeout_without_interrupting_it(self):
        current_time = [0.0]

        def sleeper(seconds):
            current_time[0] += seconds

        with self.assertRaises(SystemExit) as raised:
            _wait_for_guardian_codex(
                "codex-goal",
                timeout_seconds=2,
                session_exists=lambda _session: False,
                codex_running=lambda _session: False,
                sleeper=sleeper,
                now=lambda: current_time[0],
            )

        self.assertIn("timed out waiting", str(raised.exception))
        self.assertIn("Recovery was not interrupted", str(raised.exception))

    def test_attach_waits_for_guardian_to_restore_missing_session(self):
        session_states = iter([False, False, True])
        attach_error = subprocess.CalledProcessError(1, ["tmux", "attach"])
        attach_calls = []
        sleeps = []

        def runner(command, *, check):
            attach_calls.append((command, check))
            if len(attach_calls) == 1:
                raise attach_error
            return subprocess.CompletedProcess(command, 0)

        _attach_tmux_session(
            "codex-goal",
            runner=runner,
            session_exists=lambda _session: next(session_states),
            sleeper=sleeps.append,
        )

        self.assertEqual(2, len(attach_calls))
        self.assertTrue(all(check for _command, check in attach_calls))
        self.assertEqual([1], sleeps)

    def test_attach_retries_once_when_session_exists_after_failure(self):
        attach_error = subprocess.CalledProcessError(1, ["tmux", "attach"])
        calls = []

        def runner(command, *, check):
            calls.append(command)
            if len(calls) == 1:
                raise attach_error
            return subprocess.CompletedProcess(command, 0)

        _attach_tmux_session(
            "codex-goal",
            runner=runner,
            session_exists=lambda _session: True,
            sleeper=lambda _seconds: None,
        )

        self.assertEqual(2, len(calls))

    def test_attach_preserves_persistent_failure_when_session_exists(self):
        attach_error = subprocess.CalledProcessError(1, ["tmux", "attach"])
        calls = []

        def runner(command, *, check):
            calls.append(command)
            raise attach_error

        with self.assertRaises(subprocess.CalledProcessError) as raised:
            _attach_tmux_session(
                "codex-goal",
                runner=runner,
                session_exists=lambda _session: True,
                sleeper=lambda _seconds: None,
            )

        self.assertIs(attach_error, raised.exception)
        self.assertEqual(2, len(calls))

    @patch("codex_goal_watchdog.__main__.main", return_value=7)
    def test_codex_watch_injects_start_subcommand(self, main_mock):
        with patch.object(sys, "argv", ["codex-watch", "--resume", "--safe"]):
            result = start_main()

        self.assertEqual(7, result)
        main_mock.assert_called_once_with(["start", "--resume", "--safe"])

    @patch("codex_goal_watchdog.__main__.main", return_value=9)
    def test_guardian_entrypoint_injects_guardian_subcommand(self, main_mock):
        with patch.object(
            sys,
            "argv",
            ["codex-watch-guardian", "--session", "backend"],
        ):
            result = guardian_main()

        self.assertEqual(9, result)
        main_mock.assert_called_once_with(["guardian", "--session", "backend"])

    def test_console_entrypoints_report_package_version(self):
        for command in ("codex-watch", "codex-watch-guardian"):
            with self.subTest(command=command):
                entrypoint = start_main if command == "codex-watch" else guardian_main
                output = StringIO()
                with patch.object(sys, "argv", [command, "--version"]):
                    with redirect_stdout(output), self.assertRaises(SystemExit) as raised:
                        entrypoint()

                self.assertEqual(0, raised.exception.code)
                self.assertEqual(f"{command} {__version__}", output.getvalue().strip())

    @patch("codex_goal_watchdog.__main__.tmux_get_thread_id", return_value=None)
    @patch("codex_goal_watchdog.__main__.tmux_session_exists", return_value=True)
    def test_existing_unmanaged_tmux_explains_how_to_connect_codex_session(
        self,
        _session_exists_mock,
        _get_thread_id_mock,
    ):
        with self.assertRaises(SystemExit) as raised:
            main(["start", "--session", "existing-session"])

        message = str(raised.exception)
        self.assertIn("not initialized by codex-watch", message)
        self.assertIn("create or resume a Codex conversation", message)
        self.assertIn("thread UUID", message)
        self.assertIn(
            "codex-watch --session existing-session --thread-id <UUID>",
            message,
        )
        self.assertIn("unused tmux session name", message)
        self.assertIn("codex-watch --session <NEW_SESSION>", message)

    @patch("codex_goal_watchdog.__main__.save_session_binding")
    @patch("codex_goal_watchdog.__main__.handle_goal_prompt")
    @patch("codex_goal_watchdog.__main__.subprocess.run")
    @patch(
        "codex_goal_watchdog.__main__.tmux_get_thread_id",
        return_value="550e8400-e29b-41d4-a716-446655440000",
    )
    @patch("codex_goal_watchdog.__main__.tmux_session_exists", return_value=True)
    @patch("codex_goal_watchdog.__main__.pane_codex_running", return_value=True)
    def test_manual_attach_preserves_paused_goal(
        self,
        _pane_codex_running_mock,
        _session_exists_mock,
        _get_thread_id_mock,
        _run_mock,
        handle_goal_prompt_mock,
        _save_binding_mock,
    ):
        result = main(["start", "--session", "existing-session", "--no-attach"])

        self.assertEqual(0, result)
        handle_goal_prompt_mock.assert_called_once_with(
            "existing-session",
            action="leave_paused",
            prompt="",
            timeout_seconds=0,
            send_fallback_prompt=False,
        )

    @patch("codex_goal_watchdog.__main__.save_session_binding")
    @patch("codex_goal_watchdog.__main__.handle_goal_prompt")
    @patch("codex_goal_watchdog.__main__.execute_steps")
    @patch("codex_goal_watchdog.__main__.pane_codex_running", return_value=False)
    @patch("codex_goal_watchdog.__main__.pane_shell_ready", return_value=True)
    @patch("codex_goal_watchdog.__main__.subprocess.run")
    @patch(
        "codex_goal_watchdog.__main__.tmux_get_thread_id",
        return_value="550e8400-e29b-41d4-a716-446655440000",
    )
    @patch("codex_goal_watchdog.__main__.tmux_session_exists", return_value=True)
    @patch("codex_goal_watchdog.__main__.load_session_binding")
    def test_manual_start_restarts_missing_codex_for_bound_session(
        self,
        load_binding_mock,
        _session_exists_mock,
        _get_thread_id_mock,
        _run_mock,
        _pane_codex_running_mock,
        _pane_shell_ready_mock,
        execute_steps_mock,
        _handle_goal_prompt_mock,
        _save_binding_mock,
    ):
        thread_id = "550e8400-e29b-41d4-a716-446655440000"
        load_binding_mock.return_value = SessionBinding(
            session="project-a",
            thread_id=thread_id,
            cwd=Path.cwd().resolve(),
        )

        result = main(["start", "--session", "project-a", "--no-attach"])

        self.assertEqual(0, result)
        execute_steps_mock.assert_called_once()
        restart_steps = execute_steps_mock.call_args.args[1]
        shell_commands = [
            step.value for step in restart_steps if step.kind == "shell_command"
        ]
        self.assertEqual(1, len(shell_commands))
        self.assertIn(f"resume {thread_id}", shell_commands[0])

    @patch("codex_goal_watchdog.__main__.save_session_binding")
    @patch("codex_goal_watchdog.__main__.handle_goal_prompt")
    @patch("codex_goal_watchdog.__main__.execute_steps")
    @patch("codex_goal_watchdog.__main__.pane_codex_running", return_value=False)
    @patch("codex_goal_watchdog.__main__.pane_shell_ready", return_value=True)
    @patch("codex_goal_watchdog.__main__.subprocess.run")
    @patch(
        "codex_goal_watchdog.__main__.tmux_get_thread_id",
        return_value="550e8400-e29b-41d4-a716-446655440000",
    )
    @patch("codex_goal_watchdog.__main__.tmux_session_exists", return_value=True)
    @patch("codex_goal_watchdog.__main__.load_session_binding")
    def test_manual_start_leaves_active_recovery_to_guardian(
        self,
        load_binding_mock,
        _session_exists_mock,
        _get_thread_id_mock,
        run_mock,
        _pane_codex_running_mock,
        _pane_shell_ready_mock,
        execute_steps_mock,
        handle_goal_prompt_mock,
        _save_binding_mock,
    ):
        thread_id = "550e8400-e29b-41d4-a716-446655440000"
        load_binding_mock.return_value = SessionBinding(
            session="project-a",
            thread_id=thread_id,
            cwd=Path.cwd().resolve(),
        )
        execute_steps_mock.side_effect = RecoveryInProgress(
            "recovery already in progress for tmux session project-a"
        )

        output = StringIO()
        with redirect_stdout(output):
            result = main(
                ["start", "--session", "project-a", "--no-attach"]
            )

        self.assertEqual(0, result)
        self.assertIn("active recovery already owns", output.getvalue())
        handle_goal_prompt_mock.assert_not_called()
        self.assertFalse(
            any(
                call.args
                and call.args[0][:2] == ["tmux", "pipe-pane"]
                for call in run_mock.call_args_list
            )
        )

    def test_interactive_start_waits_for_guardian_before_attaching(self):
        thread_id = "550e8400-e29b-41d4-a716-446655440000"
        events = []
        output = StringIO()

        with (
            patch.multiple(
                "codex_goal_watchdog.__main__",
                tmux_session_exists=DEFAULT,
                load_session_binding=DEFAULT,
                pane_codex_running=DEFAULT,
                pane_shell_ready=DEFAULT,
                execute_steps=DEFAULT,
                save_session_binding=DEFAULT,
                handle_goal_prompt=DEFAULT,
                _guardian_unit_installed=DEFAULT,
                _wait_for_guardian_codex=DEFAULT,
                _attach_tmux_session=DEFAULT,
            ) as mocks,
            patch("codex_goal_watchdog.__main__.tmux_get_thread_id", return_value=thread_id),
            patch(
                "codex_goal_watchdog.__main__.subprocess.run",
                return_value=subprocess.CompletedProcess([], 0, "0\n", ""),
            ),
            redirect_stdout(output),
        ):
            mocks["tmux_session_exists"].return_value = True
            mocks["pane_codex_running"].return_value = False
            mocks["pane_shell_ready"].return_value = True
            mocks["_guardian_unit_installed"].return_value = False
            mocks["load_session_binding"].return_value = SessionBinding(
                session="project-a", thread_id=thread_id, cwd=Path.cwd().resolve()
            )
            mocks["execute_steps"].side_effect = RecoveryInProgress(
                "recovery already in progress for tmux session project-a"
            )
            mocks["_wait_for_guardian_codex"].side_effect = (
                lambda session, **_kwargs: events.append(("wait", session))
            )
            mocks["_attach_tmux_session"].side_effect = lambda session: events.append(
                ("attach", session)
            )
            result = main(["start", "--session", "project-a"])

        self.assertEqual(0, result)
        self.assertEqual([("wait", "project-a"), ("attach", "project-a")], events)
        self.assertGreaterEqual(
            mocks["_wait_for_guardian_codex"].call_args.kwargs["timeout_seconds"],
            30 * 60,
        )
        self.assertIn("Waiting for Guardian to restore Codex", output.getvalue())

    @patch("codex_goal_watchdog.__main__._guardian_unit_installed", return_value=False)
    @patch("codex_goal_watchdog.__main__.save_session_binding")
    @patch("codex_goal_watchdog.__main__.handle_goal_prompt")
    @patch("codex_goal_watchdog.__main__.pane_codex_running", return_value=True)
    @patch("codex_goal_watchdog.__main__.pane_shell_ready", return_value=False)
    @patch("codex_goal_watchdog.__main__.subprocess.run")
    @patch(
        "codex_goal_watchdog.__main__.tmux_get_thread_id",
        return_value="550e8400-e29b-41d4-a716-446655440000",
    )
    @patch("codex_goal_watchdog.__main__.tmux_session_exists", return_value=True)
    @patch("codex_goal_watchdog.__main__.load_session_binding")
    def test_existing_start_prefers_durable_recovery_counters(
        self,
        load_binding_mock,
        _session_exists_mock,
        _get_thread_id_mock,
        run_mock,
        _pane_codex_running_mock,
        _pane_shell_ready_mock,
        _handle_goal_prompt_mock,
        _save_binding_mock,
        _guardian_unit_mock,
    ):
        thread_id = "550e8400-e29b-41d4-a716-446655440000"
        load_binding_mock.return_value = SessionBinding(
            session="project-a",
            thread_id=thread_id,
            cwd=Path.cwd().resolve(),
            recovery_count=4,
            successful_compactions=2,
        )
        run_mock.return_value.returncode = 0
        run_mock.return_value.stdout = "0\n"

        result = main(["start", "--session", "project-a", "--no-attach"])

        self.assertEqual(0, result)
        option_calls = [
            call.args[0]
            for call in run_mock.call_args_list
            if call.args and call.args[0][:3] == ["tmux", "set-option", "-t"]
        ]
        self.assertIn(
            ["tmux", "set-option", "-t", "project-a", "@codex_recovery_count", "4"],
            option_calls,
        )
        self.assertIn(
            [
                "tmux",
                "set-option",
                "-t",
                "project-a",
                "@codex_successful_compactions",
                "2",
            ],
            option_calls,
        )

    @patch("codex_goal_watchdog.__main__.save_session_binding")
    @patch("codex_goal_watchdog.__main__.handle_goal_prompt")
    @patch("codex_goal_watchdog.__main__.subprocess.run")
    @patch(
        "codex_goal_watchdog.__main__.tmux_get_thread_id",
        return_value="550e8400-e29b-41d4-a716-446655440000",
    )
    @patch("codex_goal_watchdog.__main__.tmux_session_exists", return_value=True)
    def test_start_reenables_installed_guardian_for_session(
        self,
        _session_exists_mock,
        _get_thread_id_mock,
        run_mock,
        _handle_goal_prompt_mock,
        _save_binding_mock,
    ):
        with tempfile.TemporaryDirectory() as home:
            unit_path = (
                Path(home)
                / ".config/systemd/user/codex-watch-guardian@.service"
            )
            unit_path.parent.mkdir(parents=True)
            unit_path.touch()

            with patch(
                "codex_goal_watchdog.__main__.Path.home",
                return_value=Path(home),
            ):
                result = main(
                    ["start", "--session", "project-a", "--no-attach"]
                )

        self.assertEqual(0, result)
        self.assertIn(
            call(
                [
                    "systemctl",
                    "--user",
                    "enable",
                    "--now",
                    "codex-watch-guardian@project-a.service",
                ],
                check=True,
                env=ANY,
            ),
            run_mock.call_args_list,
        )

    @patch("codex_goal_watchdog.__main__.save_session_binding")
    @patch("codex_goal_watchdog.__main__.handle_goal_prompt")
    @patch("codex_goal_watchdog.__main__.subprocess.run")
    @patch(
        "codex_goal_watchdog.__main__.tmux_get_thread_id",
        return_value="550e8400-e29b-41d4-a716-446655440000",
    )
    @patch("codex_goal_watchdog.__main__.tmux_session_exists", return_value=True)
    def test_start_skips_guardian_when_service_was_not_installed(
        self,
        _session_exists_mock,
        _get_thread_id_mock,
        run_mock,
        _handle_goal_prompt_mock,
        _save_binding_mock,
    ):
        with tempfile.TemporaryDirectory() as home:
            with patch(
                "codex_goal_watchdog.__main__.Path.home",
                return_value=Path(home),
            ):
                result = main(
                    ["start", "--session", "project-a", "--no-attach"]
                )

        self.assertEqual(0, result)
        systemctl_calls = [
            call
            for call in run_mock.call_args_list
            if call.args[0][0] == "systemctl"
        ]
        self.assertEqual([], systemctl_calls)

    @patch("codex_goal_watchdog.__main__.save_session_binding")
    @patch(
        "codex_goal_watchdog.__main__.load_session_binding",
        return_value=None,
    )
    @patch("codex_goal_watchdog.__main__.handle_goal_prompt")
    @patch("codex_goal_watchdog.__main__.execute_steps")
    @patch(
        "codex_goal_watchdog.__main__.capture_update_prompt_version",
        return_value="0.145.0",
    )
    @patch("codex_goal_watchdog.__main__.wait_for_new_thread_id")
    @patch("codex_goal_watchdog.__main__.subprocess.run")
    @patch("codex_goal_watchdog.__main__.tmux_session_exists", return_value=False)
    def test_fresh_start_handles_update_before_waiting_for_thread_id(
        self,
        _session_exists_mock,
        _run_mock,
        wait_for_thread_mock,
        _capture_update_mock,
        execute_steps_mock,
        _handle_goal_prompt_mock,
        _load_binding_mock,
        _save_binding_mock,
    ):
        thread_id = "550e8400-e29b-41d4-a716-446655440000"

        def wait_for_thread(**kwargs):
            self.assertTrue(kwargs["on_wait"]())
            return thread_id

        wait_for_thread_mock.side_effect = wait_for_thread

        with redirect_stdout(StringIO()):
            result = main(["start", "--session", "fresh-session", "--no-attach"])

        self.assertEqual(0, result)
        update_steps = execute_steps_mock.call_args.args[1]
        self.assertEqual("Enter", update_steps[0].value)
        self.assertEqual("ensure_codex_version", update_steps[2].kind)
        self.assertEqual("0.145.0", update_steps[2].value)

    @patch("codex_goal_watchdog.__main__.save_session_binding")
    @patch("codex_goal_watchdog.__main__.handle_goal_prompt")
    @patch("codex_goal_watchdog.__main__.subprocess.run")
    @patch("codex_goal_watchdog.__main__.find_latest_thread_id")
    @patch("codex_goal_watchdog.__main__.tmux_session_exists", return_value=False)
    @patch("codex_goal_watchdog.__main__.load_session_binding")
    @patch("codex_goal_watchdog.__main__.thread_rollout_size", return_value=312)
    def test_default_start_resumes_thread_pinned_to_watchdog_session(
        self,
        rollout_size_mock,
        load_binding_mock,
        _session_exists_mock,
        find_latest_mock,
        run_mock,
        _handle_goal_prompt_mock,
        save_binding_mock,
    ):
        thread_id = "550e8400-e29b-41d4-a716-446655440000"
        load_binding_mock.return_value = SessionBinding(
            session="project-a",
            thread_id=thread_id,
            cwd=Path.cwd().resolve(),
        )

        result = main(["start", "--session", "project-a", "--no-attach"])

        self.assertEqual(0, result)
        find_latest_mock.assert_not_called()
        new_session_command = next(
            call.args[0]
            for call in run_mock.call_args_list
            if call.args[0][0:2] == ["tmux", "new-session"]
        )
        self.assertIn(f"resume {thread_id}", new_session_command[-1])
        self.assertEqual("project-a", save_binding_mock.call_args.kwargs["session"])
        self.assertEqual(thread_id, save_binding_mock.call_args.kwargs["thread_id"])
        self.assertEqual(Path.cwd().resolve(), save_binding_mock.call_args.kwargs["cwd"])
        rollout_size_mock.assert_called_once_with(thread_id=thread_id)
        self.assertEqual(312, save_binding_mock.call_args.kwargs["launch_profile_offset"])
        self.assertEqual(
            "gpt-5.6-sol",
            save_binding_mock.call_args.kwargs["launch_options"]["primary_model"],
        )

    @patch("codex_goal_watchdog.__main__.save_session_binding")
    @patch("codex_goal_watchdog.__main__.handle_goal_prompt")
    @patch("codex_goal_watchdog.__main__.subprocess.run")
    @patch(
        "codex_goal_watchdog.__main__.tmux_get_thread_id",
        return_value="550e8400-e29b-41d4-a716-446655440000",
    )
    @patch("codex_goal_watchdog.__main__.tmux_session_exists", return_value=True)
    @patch("codex_goal_watchdog.__main__.load_session_binding")
    def test_existing_session_prefers_durable_binding_over_stale_tmux_option(
        self,
        load_binding_mock,
        _session_exists_mock,
        _get_thread_id_mock,
        run_mock,
        _handle_goal_prompt_mock,
        _save_binding_mock,
    ):
        durable_thread_id = "550e8400-e29b-41d4-a716-446655440001"
        load_binding_mock.return_value = SessionBinding(
            session="project-a",
            thread_id=durable_thread_id,
            cwd=Path.cwd().resolve(),
        )

        result = main(["start", "--session", "project-a", "--no-attach"])

        self.assertEqual(0, result)
        pipe_command = next(
            call.args[0][-1]
            for call in run_mock.call_args_list
            if call.args[0][:3] == ["tmux", "pipe-pane", "-o"]
        )
        self.assertIn(durable_thread_id, pipe_command)

    @patch("codex_goal_watchdog.__main__.subprocess.run")
    @patch("codex_goal_watchdog.__main__.tmux_session_exists", return_value=False)
    @patch("codex_goal_watchdog.__main__.load_session_binding")
    def test_default_start_rejects_binding_from_another_directory(
        self,
        load_binding_mock,
        _session_exists_mock,
        run_mock,
    ):
        load_binding_mock.return_value = SessionBinding(
            session="project-a",
            thread_id="550e8400-e29b-41d4-a716-446655440000",
            cwd=Path("/workspace/other"),
        )

        with self.assertRaises(SystemExit) as raised:
            main(["start", "--session", "project-a", "--no-attach"])

        self.assertIn("is bound to /workspace/other", str(raised.exception))
        self.assertIn("--new", str(raised.exception))
        run_mock.assert_not_called()

    @patch("codex_goal_watchdog.__main__.save_session_binding")
    @patch("codex_goal_watchdog.__main__.handle_goal_prompt")
    @patch("codex_goal_watchdog.__main__.subprocess.run")
    @patch(
        "codex_goal_watchdog.__main__.find_latest_thread_id",
        return_value="550e8400-e29b-41d4-a716-446655440001",
    )
    @patch("codex_goal_watchdog.__main__.tmux_session_exists", return_value=False)
    @patch("codex_goal_watchdog.__main__.load_session_binding")
    def test_explicit_resume_uses_latest_directory_thread_not_session_binding(
        self,
        load_binding_mock,
        _session_exists_mock,
        _find_latest_mock,
        run_mock,
        _handle_goal_prompt_mock,
        _save_binding_mock,
    ):
        load_binding_mock.return_value = SessionBinding(
            session="project-a",
            thread_id="550e8400-e29b-41d4-a716-446655440000",
            cwd=Path.cwd().resolve(),
        )

        result = main(
            ["start", "--session", "project-a", "--resume", "--no-attach"]
        )

        self.assertEqual(0, result)
        new_session_command = next(
            call.args[0]
            for call in run_mock.call_args_list
            if call.args[0][0:2] == ["tmux", "new-session"]
        )
        self.assertIn(
            "resume 550e8400-e29b-41d4-a716-446655440001",
            new_session_command[-1],
        )

    @patch("codex_goal_watchdog.__main__.find_latest_thread_id")
    @patch("codex_goal_watchdog.__main__.load_session_binding")
    @patch("codex_goal_watchdog.__main__.tmux_session_exists", return_value=False)
    def test_new_forces_fresh_thread_without_reading_previous_binding(
        self,
        _session_exists_mock,
        load_binding_mock,
        find_latest_mock,
    ):
        output = StringIO()

        with redirect_stdout(output):
            result = main(
                [
                    "start",
                    "--session",
                    "project-a",
                    "--new",
                    "--dry-run",
                    "--no-attach",
                ]
            )

        self.assertEqual(0, result)
        load_binding_mock.assert_not_called()
        find_latest_mock.assert_not_called()
        new_session_line = next(
            line
            for line in output.getvalue().splitlines()
            if line.startswith("tmux new-session")
        )
        self.assertNotIn(" resume ", new_session_line)

    @patch("codex_goal_watchdog.__main__.save_session_binding")
    @patch("codex_goal_watchdog.__main__.handle_goal_prompt")
    @patch("codex_goal_watchdog.__main__.subprocess.run")
    @patch("codex_goal_watchdog.__main__.tmux_session_exists", return_value=False)
    @patch("codex_goal_watchdog.__main__.load_session_binding")
    def test_start_preserves_persisted_runtime_counters(
        self,
        load_binding_mock,
        _session_exists_mock,
        run_mock,
        _handle_goal_prompt_mock,
        _save_binding_mock,
    ):
        load_binding_mock.return_value = SessionBinding(
            session="project-a",
            thread_id="550e8400-e29b-41d4-a716-446655440000",
            cwd=Path.cwd().resolve(),
            recovery_count=4,
            successful_compactions=2,
        )

        result = main(
            [
                "start",
                "--session",
                "project-a",
                "--thread-max-repeated-content",
                "4",
                "--thread-max-repeated-commands",
                "5",
                "--no-attach",
            ]
        )

        self.assertEqual(0, result)
        option_calls = [
            call.args[0]
            for call in run_mock.call_args_list
            if call.args and call.args[0][:3] == ["tmux", "set-option", "-t"]
        ]
        self.assertIn(
            [
                "tmux",
                "set-option",
                "-t",
                "project-a",
                "@codex_recovery_count",
                "4",
            ],
            option_calls,
        )
        self.assertIn(
            [
                "tmux",
                "set-option",
                "-t",
                "project-a",
                "@codex_thread_max_repeated_content",
                "4",
            ],
            option_calls,
        )
        self.assertIn(
            [
                "tmux",
                "set-option",
                "-t",
                "project-a",
                "@codex_thread_max_repeated_commands",
                "5",
            ],
            option_calls,
        )
        self.assertIn(
            [
                "tmux",
                "set-option",
                "-t",
                "project-a",
                "@codex_successful_compactions",
                "2",
            ],
            option_calls,
        )


if __name__ == "__main__":
    unittest.main()

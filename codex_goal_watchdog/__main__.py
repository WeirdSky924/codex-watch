"""Command line entrypoint for codex-goal-watchdog."""

from __future__ import annotations

import argparse
import json
import os
import shlex
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

from . import __version__
from .app_server import CodexAppServerClient
from .bindings import load_session_binding, save_session_binding
from .launcher import (
    build_codex_command,
    normalize_codex_args,
    tmux_attach_command,
    tmux_get_thread_id,
    tmux_new_session_command,
    tmux_pipe_pane_command,
    tmux_set_option_command,
    tmux_set_thread_id_command,
    tmux_session_exists,
)
from .monitor import monitor_stdin
from .guardian import run_guardian
from .paths import default_log_path
from .recovery import (
    DEFAULT_RESUME_PROMPT,
    PROTOCOL_INCOMPATIBILITY_RETRY_SECONDS,
    RecoveryConfig,
    build_shell_restart_steps,
    build_startup_update_steps,
)
from .sessions import (
    DEFAULT_SHELL_SNAPSHOTS_ROOT,
    find_latest_thread_id,
    thread_rollout_size,
    validate_thread_id,
    wait_for_new_thread_id,
)
from .startup_state import restore_startup_options, snapshot_launch_options
from .tmux_control import (
    RecoveryInProgress,
    capture_update_prompt_version,
    execute_steps,
    handle_goal_prompt,
    monitor_pipe_command,
    pane_codex_running,
    pane_shell_ready,
)


def _existing_session_without_thread_message(session: str) -> str:
    session_arg = shlex.quote(session)
    return (
        f"tmux session {session!r} already exists.\n"
        "It was not initialized by codex-watch and has no pinned Codex thread ID.\n"
        "codex-watch cannot safely determine which Codex conversation to monitor.\n\n"
        "To bring an existing Codex conversation under codex-watch:\n"
        "  1. First, create or resume a Codex conversation in the target project.\n"
        "  2. Obtain its thread UUID from Codex's \"To continue this session...\"\n"
        "     message.\n"
        "  3. Resume it in an unused tmux session:\n"
        "     codex-watch --session <NEW_SESSION> --thread-id <UUID>\n\n"
        "If that Codex conversation is already running inside this tmux session,\n"
        "pin the existing session directly:\n"
        f"  codex-watch --session {session_arg} --thread-id <UUID>\n\n"
        "To let codex-watch create a new Codex conversation automatically, use an\n"
        "unused tmux session name:\n"
        "  codex-watch --session <NEW_SESSION>"
    )


def _guardian_unit_installed() -> bool:
    return (
        Path.home()
        / ".config/systemd/user/codex-watch-guardian@.service"
    ).is_file()


def _guardian_enable_command(session: str) -> list[str]:
    return [
        "systemctl",
        "--user",
        "enable",
        "--now",
        f"codex-watch-guardian@{session}.service",
    ]


def _guardian_disable_command(session: str) -> list[str]:
    return [
        "systemctl",
        "--user",
        "disable",
        "--now",
        f"codex-watch-guardian@{session}.service",
    ]


def _systemd_user_environment() -> dict[str, str]:
    environment = os.environ.copy()
    runtime_dir = Path(
        environment.get("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}")
    )
    bus_path = runtime_dir / "bus"
    if runtime_dir.is_dir():
        environment.setdefault("XDG_RUNTIME_DIR", str(runtime_dir))
    if bus_path.exists():
        environment.setdefault(
            "DBUS_SESSION_BUS_ADDRESS", f"unix:path={bus_path}"
        )
    return environment


def _run_command(command: list[str]) -> None:
    options = {"env": _systemd_user_environment()} if command[:2] == [
        "systemctl",
        "--user",
    ] else {}
    subprocess.run(command, check=True, **options)


def _stop_session(session: str) -> None:
    """Stop one watched session while preserving its durable thread binding."""
    binding = load_session_binding(session)
    target = "=" + session
    if not binding or not session or any(c in session for c in ":.*?[]/"):
        raise SystemExit(f"No valid watchdog binding for {session!r}")
    if tmux_session_exists(target) and tmux_get_thread_id(session) != binding.thread_id:
        raise SystemExit(f"Refusing to stop mismatched tmux session {session!r}")
    if _guardian_unit_installed():
        _run_command(_guardian_disable_command(session))

    if tmux_session_exists(target):
        _run_command(["tmux", "kill-session", "-t", target])

    if not tmux_session_exists(target):
        with CodexAppServerClient() as app_server:
            goal = app_server.get_goal(binding.thread_id)
            if goal is not None and goal.get("status") == "active":
                updated = app_server.set_goal(
                    thread_id=binding.thread_id,
                    objective=goal["objective"],
                    status="paused",
                    token_budget=goal.get("tokenBudget"),
                    origin="user",
                )
                if updated.get("status") != "paused":
                    raise SystemExit("Could not verify Goal pause")
    else:
        raise SystemExit(f"Session {session!r} is still running")

    print(
        f"[codex-goal-watchdog] stopped session {session!r}; "
        "its thread binding is preserved. Run codex-watch to restart it.",
        flush=True,
    )


def _attach_tmux_session(
    session: str,
    *,
    runner=None,
    session_exists=None,
    sleeper=time.sleep,
) -> None:
    if runner is None:
        runner = subprocess.run
    if session_exists is None:
        session_exists = tmux_session_exists

    command = tmux_attach_command(session)
    immediate_retry_used = False
    while True:
        try:
            runner(command, check=True)
            return
        except subprocess.CalledProcessError:
            if session_exists(session):
                if immediate_retry_used:
                    raise
                immediate_retry_used = True
                sleeper(1)
                continue

            immediate_retry_used = False
            print(
                "[codex-goal-watchdog] tmux session disappeared while "
                "attaching; waiting for Guardian to restore it "
                "(Ctrl-C to stop waiting)",
                flush=True,
            )
            while not session_exists(session):
                sleeper(1)
            print(
                "[codex-goal-watchdog] tmux session is back; attaching again",
                flush=True,
            )


def _wait_for_guardian_codex(
    session: str,
    *,
    timeout_seconds: float,
    session_exists=None,
    codex_running=None,
    sleeper=time.sleep,
    now=time.monotonic,
) -> None:
    if session_exists is None:
        session_exists = tmux_session_exists
    if codex_running is None:
        codex_running = pane_codex_running

    deadline = now() + max(0, timeout_seconds)
    while True:
        if session_exists(session) and codex_running(session):
            return
        remaining = deadline - now()
        if remaining <= 0:
            break
        sleeper(min(1, remaining))

    raise SystemExit(
        "[codex-goal-watchdog] timed out waiting for the active Guardian "
        f"recovery to restore Codex in tmux session {session!r} "
        f"after {max(0, timeout_seconds):g}s. Recovery was not interrupted; "
        "check codex-watch-guardian status and logs, then retry."
    )


def _active_recovery_wait_seconds(args: argparse.Namespace) -> int:
    return max(
        args.cooldown_seconds + 90,
        args.compact_wait_seconds + 90,
        PROTOCOL_INCOMPATIBILITY_RETRY_SECONDS + 90,
    )


def main(argv: list[str] | None = None) -> int:
    effective_argv = list(sys.argv[1:] if argv is None else argv)
    # The shell wrapper prepends start even for subcommands.
    if effective_argv[:2] == ["start", "stop"]:
        effective_argv.pop(0)
    parser = argparse.ArgumentParser(
        prog="codex-goal-watchdog",
        description="Run Codex CLI in tmux and auto-recover selected upstream stalls.",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    start = subparsers.add_parser("start", help="start or attach to a watched tmux session")
    start.add_argument(
        "--version", action="version", version=f"codex-watch {__version__}"
    )
    start.add_argument("--session", default="codex-goal")
    start.add_argument("--primary-model", default="gpt-5.6-sol")
    start.add_argument("--primary-reasoning-effort", default="max")
    start.add_argument("--compact-model", default="gpt-5.6-luna")
    start.add_argument("--compact-reasoning-effort", default="xhigh")
    start.add_argument("--resume-prompt", default=DEFAULT_RESUME_PROMPT)
    start.add_argument("--cooldown-seconds", type=int, default=300)
    start.add_argument("--max-recoveries", type=int, default=0)
    start.add_argument("--compact-wait-seconds", type=int, default=600)
    start.add_argument(
        "--thread-max-compactions",
        type=int,
        default=0,
        help=(
            "legacy compatibility option; ignored because Codex owns "
            "context compaction"
        ),
    )
    start.add_argument(
        "--thread-max-rollout-bytes", type=int, default=512 * 1024 * 1024
    )
    start.add_argument(
        "--thread-max-context-tokens",
        type=int,
        default=0,
        help=(
            "legacy compatibility option; ignored because Codex owns "
            "context-window management"
        ),
    )
    start.add_argument("--thread-no-progress-tokens", type=int, default=1_000_000)
    start.add_argument("--thread-no-event-seconds", type=int, default=30 * 60)
    start.add_argument("--thread-health-poll-seconds", type=int, default=30)
    start.add_argument("--thread-max-repeated-content", type=int, default=3)
    start.add_argument("--thread-max-repeated-commands", type=int, default=3)
    start.add_argument("--log-path", default="")
    start_mode = start.add_mutually_exclusive_group()
    start_mode.add_argument("--resume", action="store_true")
    start_mode.add_argument("--thread-id", default="")
    start_mode.add_argument(
        "--new",
        action="store_true",
        help="create a new thread and replace this watchdog session's binding",
    )
    approval_mode = start.add_mutually_exclusive_group()
    approval_mode.add_argument(
        "--safe",
        action="store_true",
        help="do not add --dangerously-bypass-approvals-and-sandbox",
    )
    approval_mode.add_argument(
        "--unsafe",
        dest="safe",
        action="store_false",
        help="override a saved --safe setting with the default bypass mode",
    )
    start.add_argument("--no-attach", action="store_true")
    start.add_argument("--dry-run", action="store_true")
    start.add_argument("codex_args", nargs=argparse.REMAINDER)

    monitor = subparsers.add_parser("monitor", help="internal tmux pipe monitor")
    monitor.add_argument("--session", required=True)
    monitor.add_argument("--thread-id", required=True)
    monitor.add_argument("--primary-model", default="gpt-5.6-sol")
    monitor.add_argument("--primary-reasoning-effort", default="max")
    monitor.add_argument("--compact-model", default="gpt-5.6-luna")
    monitor.add_argument("--compact-reasoning-effort", default="xhigh")
    monitor.add_argument("--codex-args-json", default="[]")
    monitor.add_argument("--resume-prompt", default=DEFAULT_RESUME_PROMPT)
    monitor.add_argument("--cooldown-seconds", type=int, default=300)
    monitor.add_argument("--max-recoveries", type=int, default=0)
    monitor.add_argument("--compact-wait-seconds", type=int, default=600)
    monitor.add_argument(
        "--thread-max-compactions",
        type=int,
        default=0,
        help=argparse.SUPPRESS,
    )
    monitor.add_argument(
        "--thread-max-rollout-bytes", type=int, default=512 * 1024 * 1024
    )
    monitor.add_argument(
        "--thread-max-context-tokens",
        type=int,
        default=0,
        help=argparse.SUPPRESS,
    )
    monitor.add_argument("--thread-no-progress-tokens", type=int, default=1_000_000)
    monitor.add_argument("--thread-no-event-seconds", type=int, default=30 * 60)
    monitor.add_argument("--thread-health-poll-seconds", type=int, default=30)
    monitor.add_argument("--thread-max-repeated-content", type=int, default=3)
    monitor.add_argument("--thread-max-repeated-commands", type=int, default=3)

    guardian = subparsers.add_parser(
        "guardian", help="supervise and restore the tmux output monitor"
    )
    guardian.add_argument(
        "--version",
        action="version",
        version=f"codex-watch-guardian {__version__}",
    )
    guardian.add_argument("--session", default="codex-goal")
    guardian.add_argument("--poll-seconds", type=float, default=5)

    stop = subparsers.add_parser(
        "stop", help="stop one watched Codex session and its Guardian"
    )
    stop.add_argument("--session", default="codex-goal")

    args = parser.parse_args(effective_argv)
    if args.command == "stop":
        _stop_session(args.session)
        return 0
    if args.command == "guardian":
        run_guardian(args.session, poll_seconds=args.poll_seconds)
        return 0
    if args.command == "monitor":
        config = RecoveryConfig(
            thread_id=validate_thread_id(args.thread_id),
            primary_model=args.primary_model,
            primary_reasoning_effort=args.primary_reasoning_effort,
            compact_model=args.compact_model,
            compact_reasoning_effort=args.compact_reasoning_effort,
            codex_args=tuple(json.loads(args.codex_args_json)),
            cooldown_seconds=args.cooldown_seconds,
            max_recoveries=args.max_recoveries,
            compact_wait_seconds=args.compact_wait_seconds,
            thread_max_compactions=args.thread_max_compactions,
            thread_max_rollout_bytes=args.thread_max_rollout_bytes,
            thread_max_context_tokens=args.thread_max_context_tokens,
            thread_no_progress_tokens=args.thread_no_progress_tokens,
            thread_no_event_seconds=args.thread_no_event_seconds,
            thread_health_poll_seconds=args.thread_health_poll_seconds,
            thread_max_repeated_content=args.thread_max_repeated_content,
            thread_max_repeated_commands=args.thread_max_repeated_commands,
            resume_prompt=args.resume_prompt,
        )
        monitor_stdin(args.session, config)
        return 0

    root_dir = Path(__file__).resolve().parents[1]
    working_dir = Path.cwd().resolve()
    session_exists = tmux_session_exists(args.session)
    thread_id = validate_thread_id(args.thread_id) if args.thread_id else None
    should_resume = args.resume or thread_id is not None
    session_binding = (
        None if args.new else load_session_binding(args.session)
    )
    started_after = datetime.now(timezone.utc)
    unmanaged_existing_session = False

    if session_exists:
        if args.new:
            raise SystemExit(
                f"tmux session {args.session!r} already exists; "
                "use another --session name or close it before using --new"
            )
        if (
            session_binding is not None
            and not thread_id
            and session_binding.cwd != working_dir
        ):
            raise SystemExit(
                f"codex-watch session {args.session!r} is bound to "
                f"{session_binding.cwd}, but the current directory is "
                f"{working_dir}. Start from the bound directory, use a "
                "different --session name, or pass --new to replace the binding."
            )
        pinned_thread_id = tmux_get_thread_id(args.session)
        # A watchdog binding is the durable owner.  The tmux option is a
        # compatibility fallback and may lag after tmux recreation or /clear.
        thread_id = thread_id or (
            session_binding.thread_id
            if session_binding is not None
            else pinned_thread_id
        )
        if thread_id is None:
            if args.dry_run:
                thread_id = "00000000-0000-0000-0000-000000000000"
            else:
                unmanaged_existing_session = True
    elif args.resume and thread_id is None:
        thread_id = find_latest_thread_id(cwd=working_dir)
        if thread_id is None and not args.dry_run:
            raise SystemExit(f"no Codex thread found for {working_dir}")
    elif thread_id is None and not args.new:
        if session_binding is not None:
            if session_binding.cwd != working_dir:
                raise SystemExit(
                    f"codex-watch session {args.session!r} is bound to "
                    f"{session_binding.cwd}, but the current directory is "
                    f"{working_dir}. Start from the bound directory, use a "
                    "different --session name, or pass --new to replace the binding."
                )
            thread_id = session_binding.thread_id
            should_resume = True

    restore_startup_options(args, effective_argv, session_binding, thread_id)
    log_path = args.log_path or str(default_log_path())
    raw_codex_args = args.codex_args
    if raw_codex_args and raw_codex_args[0] == "--":
        raw_codex_args = raw_codex_args[1:]
    codex_args = normalize_codex_args(raw_codex_args, safe_mode=args.safe)
    launch_profile_offset = (
        thread_rollout_size(thread_id=thread_id)
        if (
            thread_id
            and session_binding is not None
            and session_binding.thread_id == thread_id
        )
        else 0
    )

    codex_command = build_codex_command(
        model=args.primary_model,
        reasoning_effort=args.primary_reasoning_effort,
        codex_args=codex_args,
        resume_thread_id=thread_id if should_resume else None,
    )

    def run_command(command: list[str]) -> None:
        if args.dry_run:
            print(shlex.join(command))
            return
        _run_command(command)

    def recover_startup_update() -> bool:
        expected_version = capture_update_prompt_version(args.session)
        if expected_version is None:
            return False
        print(
            "[codex-goal-watchdog] installing startup Codex update: "
            f"target={expected_version}",
            flush=True,
        )
        execute_steps(
            args.session,
            build_startup_update_steps(codex_command, expected_version),
        )
        return True

    if unmanaged_existing_session:
        if not recover_startup_update():
            raise SystemExit(_existing_session_without_thread_message(args.session))
        thread_id = wait_for_new_thread_id(
            cwd=working_dir,
            started_after=started_after,
            shell_snapshots_root=DEFAULT_SHELL_SNAPSHOTS_ROOT,
            on_wait=recover_startup_update,
        )
        if thread_id is None:
            raise SystemExit(
                "Codex was updated but its new thread ID could not be detected"
            )

    if not session_exists:
        run_command(tmux_new_session_command(args.session, codex_command))
        if thread_id is None:
            if args.dry_run:
                thread_id = "00000000-0000-0000-0000-000000000000"
            else:
                thread_id = wait_for_new_thread_id(
                    cwd=working_dir,
                    started_after=started_after,
                    shell_snapshots_root=DEFAULT_SHELL_SNAPSHOTS_ROOT,
                    on_wait=recover_startup_update,
                )
                if thread_id is None:
                    raise SystemExit(
                        "Codex started but its thread ID could not be detected; "
                        "rerun with --thread-id <UUID>"
                    )

    assert thread_id is not None
    initial_recovery_count = 0
    initial_successful_compactions = 0
    if session_exists:
        tmux_values: dict[str, int] = {}
        for name, destination in (
            ("@codex_recovery_count", "recovery"),
            ("@codex_successful_compactions", "compactions"),
        ):
            result = subprocess.run(
                ["tmux", "show-option", "-v", "-t", args.session, name],
                capture_output=True,
                text=True,
                check=False,
            )
            try:
                value = max(0, int(result.stdout.strip()))
            except (AttributeError, TypeError, ValueError):
                value = -1
            tmux_values[destination] = value
            if destination == "recovery":
                initial_recovery_count = max(0, value)
            else:
                initial_successful_compactions = max(0, value)
        if session_binding is not None and session_binding.thread_id == thread_id:
            # The durable binding is the owner.  A valid but stale tmux option
            # must not erase recovery state during a reconnect or manual start.
            initial_recovery_count = session_binding.recovery_count
            initial_successful_compactions = session_binding.successful_compactions
    elif session_binding is not None and session_binding.thread_id == thread_id:
        initial_recovery_count = session_binding.recovery_count
        initial_successful_compactions = session_binding.successful_compactions
    if not args.dry_run:
        run_command(tmux_set_thread_id_command(args.session, thread_id))
        save_session_binding(
            session=args.session,
            thread_id=thread_id,
            cwd=working_dir,
            launch_options=snapshot_launch_options(args, raw_codex_args),
            launch_profile_offset=launch_profile_offset,
        )
        option_values = {
            "@codex_primary_model": args.primary_model,
            "@codex_primary_effort": args.primary_reasoning_effort,
            "@codex_compact_model": args.compact_model,
            "@codex_compact_effort": args.compact_reasoning_effort,
            "@codex_args_json": json.dumps(codex_args),
            "@codex_cooldown_seconds": str(args.cooldown_seconds),
            "@codex_max_recoveries": str(args.max_recoveries),
            "@codex_recovery_count": str(initial_recovery_count),
            "@codex_successful_compactions": str(
                initial_successful_compactions
            ),
            "@codex_compact_wait_seconds": str(args.compact_wait_seconds),
            "@codex_thread_max_compactions": str(args.thread_max_compactions),
            "@codex_thread_max_rollout_bytes": str(
                args.thread_max_rollout_bytes
            ),
            "@codex_thread_max_context_tokens": str(
                args.thread_max_context_tokens
            ),
            "@codex_thread_no_progress_tokens": str(
                args.thread_no_progress_tokens
            ),
            "@codex_thread_no_event_seconds": str(args.thread_no_event_seconds),
            "@codex_thread_health_poll_seconds": str(
                args.thread_health_poll_seconds
            ),
            "@codex_thread_max_repeated_content": str(
                args.thread_max_repeated_content
            ),
            "@codex_thread_max_repeated_commands": str(
                args.thread_max_repeated_commands
            ),
            "@codex_log_path": log_path,
            "@codex_resume_prompt": args.resume_prompt,
        }
        for name, value in option_values.items():
            run_command(tmux_set_option_command(args.session, name, value))

    missing_bound_codex = (
        session_exists
        and thread_id is not None
        and not pane_codex_running(args.session)
        and pane_shell_ready(args.session)
    )
    if missing_bound_codex:
        recovery_config = RecoveryConfig(
            thread_id=thread_id,
            primary_model=args.primary_model,
            primary_reasoning_effort=args.primary_reasoning_effort,
            compact_model=args.compact_model,
            compact_reasoning_effort=args.compact_reasoning_effort,
            codex_args=tuple(codex_args),
            cooldown_seconds=args.cooldown_seconds,
            max_recoveries=args.max_recoveries,
            compact_wait_seconds=args.compact_wait_seconds,
            resume_prompt=args.resume_prompt,
        )
        next_recovery_attempt = initial_recovery_count + 1
        if (
            args.max_recoveries > 0
            and initial_recovery_count >= args.max_recoveries
        ):
            raise SystemExit(
                "codex-watch will not restart the missing Codex process: "
                "max recoveries reached; increase --max-recoveries or reset "
                "the binding only after a verified success"
            )
        print(
            "[codex-goal-watchdog] Codex process is missing from the bound "
            f"session; restarting pinned thread {thread_id}",
            flush=True,
        )
        try:
            execute_steps(
                args.session,
                build_shell_restart_steps(
                    recovery_config,
                    recovery_attempt=next_recovery_attempt,
                    resume_goal=False,
                ),
                dry_run=args.dry_run,
            )
        except RecoveryInProgress as exc:
            print(
                "[codex-goal-watchdog] An active recovery already owns "
                f"tmux session {args.session!r}; {exc}. "
                "Leaving recovery to the active watchdog.",
                flush=True,
            )
            if not args.no_attach:
                timeout_seconds = _active_recovery_wait_seconds(args)
                print(
                    "[codex-goal-watchdog] Waiting for Guardian to restore "
                    f"Codex before attaching (up to {timeout_seconds}s; "
                    "Ctrl-C to stop waiting).",
                    flush=True,
                )
                _wait_for_guardian_codex(
                    args.session,
                    timeout_seconds=timeout_seconds,
                )
                _attach_tmux_session(args.session)
            return 0
    pipe_command = monitor_pipe_command(
        root_dir=str(root_dir),
        session=args.session,
        thread_id=thread_id,
        primary_model=args.primary_model,
        primary_reasoning_effort=args.primary_reasoning_effort,
        compact_model=args.compact_model,
        compact_reasoning_effort=args.compact_reasoning_effort,
        codex_args=codex_args,
        resume_prompt=args.resume_prompt,
        log_path=log_path,
        cooldown_seconds=args.cooldown_seconds,
        max_recoveries=args.max_recoveries,
        compact_wait_seconds=args.compact_wait_seconds,
        thread_max_compactions=args.thread_max_compactions,
        thread_max_rollout_bytes=args.thread_max_rollout_bytes,
        thread_max_context_tokens=args.thread_max_context_tokens,
        thread_no_progress_tokens=args.thread_no_progress_tokens,
        thread_no_event_seconds=args.thread_no_event_seconds,
        thread_health_poll_seconds=args.thread_health_poll_seconds,
        thread_max_repeated_content=args.thread_max_repeated_content,
        thread_max_repeated_commands=args.thread_max_repeated_commands,
    )

    run_command(tmux_pipe_pane_command(args.session, pipe_command))
    if _guardian_unit_installed():
        run_command(_guardian_enable_command(args.session))
    if not args.dry_run:
        goal_recovery_skipped = not pane_codex_running(args.session)
        if not goal_recovery_skipped:
            try:
                handle_goal_prompt(
                    args.session,
                    action="leave_paused",
                    prompt="",
                    timeout_seconds=0,
                    send_fallback_prompt=False,
                )
            except TimeoutError:
                goal_recovery_skipped = not pane_codex_running(args.session)
                if not goal_recovery_skipped:
                    raise
        if goal_recovery_skipped:
            print(
                "[codex-goal-watchdog] Codex is not running in the tmux pane; "
                "skipping Goal recovery input. Fix the Codex startup error, "
                "then run codex-watch again.",
                flush=True,
            )
    if not args.no_attach:
        _attach_tmux_session(args.session)
    return 0


def start_main() -> int:
    arguments = sys.argv[1:]
    if arguments and arguments[0] in {"start", "stop"}:
        return main(arguments)
    return main(["start", *arguments])


def guardian_main() -> int:
    return main(["guardian", *sys.argv[1:]])


if __name__ == "__main__":
    raise SystemExit(main())

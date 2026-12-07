"""
    Tests for :class:`MacosLogManager`.

    All tests use a ``_MockCommandRunner`` that records every ``run``
    call and returns pre-seeded :class:`RunResult` values keyed by
    argv tuple.  No live ``log show`` / ``log stream`` /
    ``newsyslog`` is invoked.
"""

import json
import threading
import time

from dataclasses import dataclass, field
from typing import Callable, Optional

from ccai import testbase

from ccai.interfaces.icommandrunner import RunnerCapabilities, RunResult

from ccai.sysman.macos.logmanagement import (
    MacosLogActionStatus,
    MacosLogManager,
    MacosLogManagerConfig,
    MacosLogQueryError,
    MacosRotationPolicy,
)


@dataclass
class _MockCommandRunner:
    """
        Minimal ``ICommandRunner`` stand-in that records every call
        and returns pre-seeded :class:`RunResult` values keyed by
        argv tuple.
    """

    results: dict = field(default_factory=dict)
    default_result: Optional[RunResult] = None
    calls: list = field(default_factory=list)

    def run(
        self,
        args: list,
        *,
        elevated: bool = False,
        cwd: Optional[str] = None,
        env: Optional[dict] = None,
        stdin: Optional[str] = None,
        timeout: Optional[float] = None,
        on_output: Optional[Callable[[str], None]] = None,
        on_error: Optional[Callable[[str], None]] = None,
        capture_output: bool = True,
    ) -> RunResult:
        call_record = {
            "args": list(args),
            "elevated": elevated,
            "stdin": stdin,
        }
        self.calls.append(call_record)

        key = tuple(args)
        if key in self.results:
            rtnval = self.results[key]
            return rtnval

        if self.default_result is not None:
            rtnval = self.default_result
            return rtnval

        rtnval = RunResult(exit_code=0, stdout="", stderr="")
        return rtnval


def _ndjson_lines(entries: list) -> str:
    """
        Build a multi-line ``log show --style ndjson`` stdout payload
        from a list of dicts.
    """
    lines = []
    for entry in entries:
        lines.append(json.dumps(entry))
    rtnval = "\n".join(lines) + "\n"
    return rtnval


# ----------------------------------------------------------------------
# get_log
# ----------------------------------------------------------------------


def test_get_log_constructs_log_show_command():
    """
        get_log builds the canonical
        ``log show --predicate 'subsystem == "<name>"' --last <window>
        --style ndjson`` argv.
    """
    runner = _MockCommandRunner()
    runner.default_result = RunResult(
        exit_code=0, stdout="", stderr="",
    )
    manager = MacosLogManager(
        runner=runner, config=MacosLogManagerConfig(),
    )
    manager.get_log(name="com.apple.network", lines=50)
    last_call = runner.calls[-1]
    testbase.assert_equal(
        last_call["args"],
        [
            "log", "show",
            "--predicate", 'subsystem == "com.apple.network"',
            "--last", "1h",
            "--style", "ndjson",
        ],
    )
    testbase.assert_equal(last_call["elevated"], False)
    return


def test_get_log_includes_since_when_provided():
    """
        get_log emits ``--start <iso>`` only when the parameter is
        set.
    """
    runner = _MockCommandRunner()
    runner.default_result = RunResult(
        exit_code=0, stdout="", stderr="",
    )
    manager = MacosLogManager(
        runner=runner, config=MacosLogManagerConfig(),
    )
    manager.get_log(
        name="com.apple.network",
        lines=10,
        since="2024-01-01T00:00:00Z",
    )
    last_call = runner.calls[-1]
    testbase.assert_equal(
        last_call["args"],
        [
            "log", "show",
            "--predicate", 'subsystem == "com.apple.network"',
            "--start", "2024-01-01T00:00:00Z",
            "--style", "ndjson",
        ],
    )
    return


def test_get_log_parses_ndjson_payload():
    """
        get_log decodes one entry per ndjson line.
    """
    payload = _ndjson_lines([
        {
            "timestamp": "2024-01-01 00:00:00",
            "processImagePath": "/usr/sbin/configd",
            "subsystem": "com.apple.network",
            "eventMessage": "first message",
        },
        {
            "timestamp": "2024-01-01 00:01:00",
            "process": "configd",
            "subsystem": "com.apple.network",
            "eventMessage": "second message",
        },
    ])
    runner = _MockCommandRunner()
    runner.default_result = RunResult(
        exit_code=0, stdout=payload, stderr="",
    )
    manager = MacosLogManager(
        runner=runner, config=MacosLogManagerConfig(),
    )
    entries = manager.get_log(name="com.apple.network", lines=100)
    testbase.assert_equal(entries.total_count, 2)
    testbase.assert_equal(entries.entries[0].process, "configd")
    testbase.assert_equal(entries.entries[0].subsystem, "com.apple.network")
    testbase.assert_equal(entries.entries[0].message, "first message")
    testbase.assert_equal(entries.entries[1].process, "configd")
    return


def test_get_log_raises_query_error_on_failure():
    """
        get_log raises :class:`MacosLogQueryError` when ``log show``
        exits non-zero with non-empty stderr.
    """
    runner = _MockCommandRunner()
    runner.default_result = RunResult(
        exit_code=1, stdout="", stderr="permission denied",
    )
    manager = MacosLogManager(
        runner=runner, config=MacosLogManagerConfig(),
    )
    raised = False
    try:
        manager.get_log(name="com.apple.network", lines=10)
    except MacosLogQueryError:
        raised = True
    testbase.assert_true(raised)
    return


def test_get_log_trims_to_lines_cap():
    """
        get_log trims the parsed list when more entries arrive than
        ``lines`` requested.
    """
    payload = _ndjson_lines([
        {"timestamp": "t1", "eventMessage": "a"},
        {"timestamp": "t2", "eventMessage": "b"},
        {"timestamp": "t3", "eventMessage": "c"},
    ])
    runner = _MockCommandRunner()
    runner.default_result = RunResult(
        exit_code=0, stdout=payload, stderr="",
    )
    manager = MacosLogManager(
        runner=runner, config=MacosLogManagerConfig(),
    )
    entries = manager.get_log(name="com.apple.foo", lines=2)
    testbase.assert_equal(entries.total_count, 2)
    testbase.assert_equal(entries.entries[0].message, "b")
    testbase.assert_equal(entries.entries[1].message, "c")
    return


# ----------------------------------------------------------------------
# tail_log
# ----------------------------------------------------------------------


def test_tail_log_uses_log_stream_and_yields_entries():
    """
        tail_log dispatches ``log stream`` and yields one entry per
        ndjson line in the runner's stdout.
    """
    payload = _ndjson_lines([
        {
            "timestamp": "t1",
            "subsystem": "com.apple.foo",
            "eventMessage": "alpha",
        },
        {
            "timestamp": "t2",
            "subsystem": "com.apple.foo",
            "eventMessage": "beta",
        },
    ])
    runner = _MockCommandRunner()
    runner.default_result = RunResult(
        exit_code=0, stdout=payload, stderr="",
    )
    manager = MacosLogManager(
        runner=runner, config=MacosLogManagerConfig(),
    )
    yielded = list(manager.tail_log(name="com.apple.foo", follow=True))
    testbase.assert_equal(len(yielded), 2)
    testbase.assert_equal(yielded[0].message, "alpha")
    testbase.assert_equal(yielded[1].message, "beta")

    last_call = runner.calls[-1]
    testbase.assert_equal(
        last_call["args"],
        [
            "log", "stream",
            "--predicate", 'subsystem == "com.apple.foo"',
            "--style", "ndjson",
        ],
    )
    testbase.assert_equal(last_call["elevated"], False)
    return


# ----------------------------------------------------------------------
# list_logs
# ----------------------------------------------------------------------


def test_list_logs_combines_unified_and_newsyslog_sources():
    """
        list_logs reports unified subsystems from ``log config
        --list`` and drop-ins from ``ls -1 /etc/newsyslog.d``.
    """
    runner = _MockCommandRunner()
    runner.results[("log", "config", "--list")] = RunResult(
        exit_code=0,
        stdout="subsystem: com.apple.network\nsubsystem: com.example\n",
        stderr="",
    )
    runner.results[("ls", "-1", "/etc/newsyslog.d")] = RunResult(
        exit_code=0,
        stdout="apache2.conf\nnginx.conf\n",
        stderr="",
    )
    manager = MacosLogManager(
        runner=runner, config=MacosLogManagerConfig(),
    )
    listed = manager.list_logs()
    testbase.assert_equal(len(listed), 4)
    testbase.assert_equal(listed[0].name, "com.apple.network")
    testbase.assert_equal(listed[0].source, "unified")
    testbase.assert_equal(listed[2].name, "apache2")
    testbase.assert_equal(listed[2].source, "newsyslog")
    testbase.assert_equal(listed[2].path, "/etc/newsyslog.d/apache2.conf")
    return


# ----------------------------------------------------------------------
# rotate_log
# ----------------------------------------------------------------------


def test_rotate_log_uses_drop_in_when_present():
    """
        rotate_log dispatches ``newsyslog -F -f <drop_in>`` when the
        drop-in exists.
    """
    runner = _MockCommandRunner()
    runner.results[("test", "-e", "/etc/newsyslog.d/apache2.conf")] = (
        RunResult(exit_code=0, stdout="", stderr="")
    )
    runner.default_result = RunResult(
        exit_code=0, stdout="", stderr="",
    )
    manager = MacosLogManager(
        runner=runner, config=MacosLogManagerConfig(),
    )
    result = manager.rotate_log(name="apache2")
    testbase.assert_equal(result.status, MacosLogActionStatus.SUCCESS)

    write_calls = [
        c for c in runner.calls
        if c["args"][:2] == ["newsyslog", "-F"]
    ]
    testbase.assert_equal(len(write_calls), 1)
    testbase.assert_equal(
        write_calls[0]["args"],
        ["newsyslog", "-F", "-f", "/etc/newsyslog.d/apache2.conf"],
    )
    testbase.assert_equal(result.path, "/etc/newsyslog.d/apache2.conf")
    return


def test_rotate_log_falls_back_to_global_newsyslog():
    """
        rotate_log falls back to ``newsyslog -F`` when no per-name
        drop-in exists.
    """
    runner = _MockCommandRunner()
    runner.results[("test", "-e", "/etc/newsyslog.d/apache2.conf")] = (
        RunResult(exit_code=1, stdout="", stderr="")
    )
    runner.default_result = RunResult(
        exit_code=0, stdout="", stderr="",
    )
    manager = MacosLogManager(
        runner=runner, config=MacosLogManagerConfig(),
    )
    result = manager.rotate_log(name="apache2")
    testbase.assert_equal(result.status, MacosLogActionStatus.SUCCESS)

    write_calls = [
        c for c in runner.calls
        if c["args"][:2] == ["newsyslog", "-F"]
    ]
    testbase.assert_equal(len(write_calls), 1)
    testbase.assert_equal(write_calls[0]["args"], ["newsyslog", "-F"])
    testbase.assert_equal(result.path, None)
    return


def test_rotate_log_dry_run_does_not_invoke_newsyslog():
    """
        rotate_log in dry-run mode short-circuits without invoking
        ``newsyslog``.
    """
    runner = _MockCommandRunner()
    runner.default_result = RunResult(
        exit_code=0, stdout="", stderr="",
    )
    manager = MacosLogManager(
        runner=runner,
        config=MacosLogManagerConfig(dry_run=True),
    )
    result = manager.rotate_log(name="apache2")
    testbase.assert_equal(result.status, MacosLogActionStatus.DRY_RUN)
    write_calls = [
        c for c in runner.calls
        if c["args"][:1] == ["newsyslog"]
    ]
    testbase.assert_equal(write_calls, [])
    return


# ----------------------------------------------------------------------
# truncate_log
# ----------------------------------------------------------------------


def test_truncate_log_returns_failed_without_drop_in():
    """
        truncate_log returns FAILED when no per-name newsyslog
        drop-in exists, with a descriptive message about the unified
        log limitation.
    """
    runner = _MockCommandRunner()
    runner.results[("test", "-e", "/etc/newsyslog.d/apache2.conf")] = (
        RunResult(exit_code=1, stdout="", stderr="")
    )
    manager = MacosLogManager(
        runner=runner, config=MacosLogManagerConfig(),
    )
    result = manager.truncate_log(name="apache2")
    testbase.assert_equal(result.status, MacosLogActionStatus.FAILED)
    testbase.assert_true(
        "macOS unified logging cannot be truncated" in (result.message or ""),
    )
    truncate_calls = [
        c for c in runner.calls
        if c["args"][:1] == ["truncate"]
    ]
    testbase.assert_equal(truncate_calls, [])
    return


def test_truncate_log_dispatches_truncate_for_file_path():
    """
        truncate_log extracts the log path from the drop-in and
        dispatches ``truncate -s 0 <path>`` against it.
    """
    drop_in_body = (
        "# Generated by ccai\n"
        "/var/log/apache2/error_log root:wheel 640 7 * $D0 Z\n"
    )
    runner = _MockCommandRunner()
    runner.results[("test", "-e", "/etc/newsyslog.d/apache2.conf")] = (
        RunResult(exit_code=0, stdout="", stderr="")
    )
    runner.results[("cat", "/etc/newsyslog.d/apache2.conf")] = (
        RunResult(exit_code=0, stdout=drop_in_body, stderr="")
    )
    runner.results[("cat", "/var/log/apache2/error_log")] = (
        RunResult(exit_code=0, stdout="some content\n", stderr="")
    )
    runner.default_result = RunResult(
        exit_code=0, stdout="", stderr="",
    )
    manager = MacosLogManager(
        runner=runner, config=MacosLogManagerConfig(),
    )
    result = manager.truncate_log(name="apache2")
    testbase.assert_equal(result.status, MacosLogActionStatus.SUCCESS)
    truncate_calls = [
        c for c in runner.calls
        if c["args"][:1] == ["truncate"]
    ]
    testbase.assert_equal(len(truncate_calls), 1)
    testbase.assert_equal(
        truncate_calls[0]["args"],
        ["truncate", "-s", "0", "/var/log/apache2/error_log"],
    )
    return


def test_truncate_log_skipped_when_file_already_empty():
    """
        truncate_log returns SKIPPED when the target file is already
        zero bytes.
    """
    drop_in_body = (
        "/var/log/apache2/error_log root:wheel 640 7 * $D0 Z\n"
    )
    runner = _MockCommandRunner()
    runner.results[("test", "-e", "/etc/newsyslog.d/apache2.conf")] = (
        RunResult(exit_code=0, stdout="", stderr="")
    )
    runner.results[("cat", "/etc/newsyslog.d/apache2.conf")] = (
        RunResult(exit_code=0, stdout=drop_in_body, stderr="")
    )
    runner.results[("cat", "/var/log/apache2/error_log")] = (
        RunResult(exit_code=0, stdout="", stderr="")
    )
    manager = MacosLogManager(
        runner=runner, config=MacosLogManagerConfig(),
    )
    result = manager.truncate_log(name="apache2")
    testbase.assert_equal(result.status, MacosLogActionStatus.SKIPPED)
    truncate_calls = [
        c for c in runner.calls
        if c["args"][:1] == ["truncate"]
    ]
    testbase.assert_equal(truncate_calls, [])
    return


# ----------------------------------------------------------------------
# configure_rotation
# ----------------------------------------------------------------------


def test_configure_rotation_writes_via_tee():
    """
        configure_rotation dispatches ``tee /etc/newsyslog.d/<name>.conf``
        with the rendered policy on stdin when no existing content
        matches.
    """
    runner = _MockCommandRunner()
    runner.results[("cat", "/etc/newsyslog.d/apache2.conf")] = (
        RunResult(exit_code=1, stdout="", stderr="")
    )
    runner.default_result = RunResult(
        exit_code=0, stdout="", stderr="",
    )
    manager = MacosLogManager(
        runner=runner, config=MacosLogManagerConfig(),
    )
    policy = MacosRotationPolicy(
        frequency="daily",
        rotate_count=5,
        compress=True,
        size_kb=512,
    )
    result = manager.configure_rotation(name="apache2", policy=policy)
    testbase.assert_equal(result.status, MacosLogActionStatus.SUCCESS)

    tee_calls = [
        c for c in runner.calls
        if c["args"][:1] == ["tee"]
    ]
    testbase.assert_equal(len(tee_calls), 1)
    testbase.assert_equal(
        tee_calls[0]["args"], ["tee", "/etc/newsyslog.d/apache2.conf"],
    )
    rendered = tee_calls[0]["stdin"]
    testbase.assert_true("/var/log/apache2.log" in rendered)
    testbase.assert_true("root:wheel" in rendered)
    testbase.assert_true(" 640 5 512 $D0 Z" in rendered)
    return


def test_configure_rotation_skipped_when_content_matches():
    """
        configure_rotation returns SKIPPED when the existing drop-in
        body matches the rendered desired content.
    """
    runner = _MockCommandRunner()
    policy = MacosRotationPolicy(
        frequency="weekly",
        rotate_count=4,
        compress=False,
        size_kb=None,
    )

    # Two-pass approach: build the rendered body by running once with
    # an empty existing-body; this gives us the exact bytes the manager
    # would write.  Then seed those bytes as the existing body and
    # confirm the second call skips.
    runner.default_result = RunResult(
        exit_code=0, stdout="", stderr="",
    )
    manager_one = MacosLogManager(
        runner=runner, config=MacosLogManagerConfig(),
    )
    runner.results[("cat", "/etc/newsyslog.d/myapp.conf")] = (
        RunResult(exit_code=1, stdout="", stderr="")
    )
    manager_one.configure_rotation(name="myapp", policy=policy)
    rendered = None
    for c in runner.calls:
        if c["args"][:1] == ["tee"]:
            rendered = c["stdin"]
            break
    testbase.assert_true(rendered is not None)

    # Now seed the rendered body as the existing on-disk content and
    # verify a fresh manager reports SKIPPED.
    runner_two = _MockCommandRunner()
    runner_two.results[("cat", "/etc/newsyslog.d/myapp.conf")] = (
        RunResult(exit_code=0, stdout=rendered, stderr="")
    )
    manager_two = MacosLogManager(
        runner=runner_two, config=MacosLogManagerConfig(),
    )
    result = manager_two.configure_rotation(name="myapp", policy=policy)
    testbase.assert_equal(result.status, MacosLogActionStatus.SKIPPED)
    tee_calls = [
        c for c in runner_two.calls
        if c["args"][:1] == ["tee"]
    ]
    testbase.assert_equal(tee_calls, [])
    return


def test_configure_rotation_dry_run_short_circuits():
    """
        configure_rotation in dry-run mode does not invoke tee.
    """
    runner = _MockCommandRunner()
    manager = MacosLogManager(
        runner=runner,
        config=MacosLogManagerConfig(dry_run=True),
    )
    policy = MacosRotationPolicy(frequency="daily")
    result = manager.configure_rotation(name="apache2", policy=policy)
    testbase.assert_equal(result.status, MacosLogActionStatus.DRY_RUN)
    tee_calls = [
        c for c in runner.calls
        if c["args"][:1] == ["tee"]
    ]
    testbase.assert_equal(tee_calls, [])
    return


# ----------------------------------------------------------------------
# Elevation
# ----------------------------------------------------------------------


def test_writes_elevate_when_configured_reads_do_not():
    """
        Writes pass ``elevated=True`` when the config requests it;
        reads and idempotency probes never elevate.
    """
    runner = _MockCommandRunner()
    runner.results[("cat", "/etc/newsyslog.d/apache2.conf")] = (
        RunResult(exit_code=1, stdout="", stderr="")
    )
    runner.default_result = RunResult(
        exit_code=0, stdout="", stderr="",
    )
    manager = MacosLogManager(
        runner=runner,
        config=MacosLogManagerConfig(elevated=True),
    )
    policy = MacosRotationPolicy(frequency="daily")
    manager.configure_rotation(name="apache2", policy=policy)
    # Run a read.
    manager.get_log(name="com.apple.network", lines=10)

    write_calls = [
        c for c in runner.calls
        if c["args"][:1] == ["tee"]
    ]
    testbase.assert_equal(len(write_calls), 1)
    testbase.assert_equal(write_calls[0]["elevated"], True)

    read_calls = [
        c for c in runner.calls
        if c["args"][:1] == ["log"] or c["args"][:1] == ["cat"]
    ]
    elevated_reads = [c for c in read_calls if c["elevated"]]
    testbase.assert_equal(elevated_reads, [])
    return


# ----------------------------------------------------------------------
# MYT-118: tail_log is bounded (follow=True) or non-streaming
# (follow=False)
# ----------------------------------------------------------------------


@dataclass
class _TimeoutRecordingRunner:
    """
        ``ICommandRunner`` stand-in that also records the ``timeout``
        handed to each ``run`` call.
    """

    stdout: str = ""
    calls: list = field(default_factory=list)

    def run(
        self,
        args: list,
        *,
        elevated: bool = False,
        cwd: Optional[str] = None,
        env: Optional[dict] = None,
        stdin: Optional[str] = None,
        timeout: Optional[float] = None,
        on_output: Optional[Callable[[str], None]] = None,
        on_error: Optional[Callable[[str], None]] = None,
        capture_output: bool = True,
    ) -> RunResult:
        call_record = {
            "args": list(args),
            "elevated": elevated,
            "timeout": timeout,
        }
        self.calls.append(call_record)
        rtnval = RunResult(exit_code=0, stdout=self.stdout, stderr="")
        return rtnval


def test_tail_log_follow_bounds_the_stream_with_a_timeout():
    """
        MYT-118: ``log stream`` never exits on its own, so the
        following tail hands the runner a timeout (30 s by default)
        instead of blocking forever.
    """
    payload = _ndjson_lines([
        {"timestamp": "t1", "subsystem": "s", "eventMessage": "alpha"},
    ])
    runner = _TimeoutRecordingRunner(stdout=payload)
    manager = MacosLogManager(
        runner=runner, config=MacosLogManagerConfig(),
    )
    yielded = list(manager.tail_log(name="s", follow=True))

    testbase.assert_equal(len(yielded), 1)
    testbase.assert_equal(len(runner.calls), 1)
    testbase.assert_equal(runner.calls[0]["args"][:2], ["log", "stream"])
    testbase.assert_equal(runner.calls[0]["timeout"], 30.0)
    return


def test_tail_log_follow_honours_configured_timeout():
    """
        MYT-118: ``MacosLogManagerConfig.tail_timeout`` is forwarded to
        the runner.
    """
    runner = _TimeoutRecordingRunner()
    manager = MacosLogManager(
        runner=runner, config=MacosLogManagerConfig(tail_timeout=2.5),
    )
    list(manager.tail_log(name="s", follow=True))

    testbase.assert_equal(runner.calls[0]["timeout"], 2.5)
    return


def test_tail_log_without_follow_uses_log_show():
    """
        MYT-118: ``follow=False`` runs the non-streaming ``log show
        --last <window>`` and yields the backlog once.
    """
    payload = _ndjson_lines([
        {"timestamp": "t1", "subsystem": "s", "eventMessage": "alpha"},
        {"timestamp": "t2", "subsystem": "s", "eventMessage": "beta"},
    ])
    runner = _TimeoutRecordingRunner(stdout=payload)
    manager = MacosLogManager(
        runner=runner, config=MacosLogManagerConfig(default_window="5m"),
    )
    yielded = list(manager.tail_log(name="s", follow=False))

    testbase.assert_equal(len(yielded), 2)
    testbase.assert_equal(yielded[1].message, "beta")
    testbase.assert_equal(len(runner.calls), 1)
    testbase.assert_equal(
        runner.calls[0]["args"],
        [
            "log", "show",
            "--predicate", 'subsystem == "s"',
            "--last", "5m",
            "--style", "ndjson",
        ],
    )
    testbase.assert_equal(runner.calls[0]["elevated"], False)
    return


# ----------------------------------------------------------------------
# MYT-118 / W11 F2: a runner that declares streaming_output makes the
# following tail live
# ----------------------------------------------------------------------


@dataclass
class _StreamingRunner:
    """
        ``ICommandRunner`` stand-in that declares ``streaming_output``
        and, when called with ``stream_output=True``, hands
        ``on_output`` the configured chunks one at a time, recording
        how many entries the caller had seen after each chunk.
    """

    chunks: list = field(default_factory=list)
    seen_entries: list = field(default_factory=list)
    seen_after_chunk: list = field(default_factory=list)
    calls: list = field(default_factory=list)
    streaming: bool = True

    @property
    def capabilities(self) -> RunnerCapabilities:
        rtnval = RunnerCapabilities(streaming_output=self.streaming)
        return rtnval

    def run(
        self,
        args: list,
        *,
        elevated: bool = False,
        cwd: Optional[str] = None,
        env: Optional[dict] = None,
        stdin: Optional[str] = None,
        timeout: Optional[float] = None,
        on_output: Optional[Callable[[str], None]] = None,
        on_error: Optional[Callable[[str], None]] = None,
        capture_output: bool = True,
        stream_output: bool = False,
    ) -> RunResult:
        call_record = {
            "args": list(args),
            "elevated": elevated,
            "timeout": timeout,
            "stream_output": stream_output,
            "has_on_output": on_output is not None,
        }
        self.calls.append(call_record)

        if stream_output is True and on_output is not None:
            for chunk in self.chunks:
                on_output(chunk)
                self.seen_after_chunk.append(len(self.seen_entries))

        rtnval = RunResult(
            exit_code=-1, stdout="".join(self.chunks), stderr="",
            timed_out=True,
        )
        return rtnval


def test_tail_log_follow_streams_entries_live_when_runner_declares_it():
    """
        MYT-118: with a runner that declares ``streaming_output`` the
        following tail passes ``stream_output=True`` and the bounded
        timeout, ``on_entry`` gets each entry as soon as its line is
        complete (a chunk may split a line), and the generator still
        yields every entry.
    """
    line_a = json.dumps({"timestamp": "t1", "subsystem": "s", "eventMessage": "alpha"})
    line_b = json.dumps({"timestamp": "t2", "subsystem": "s", "eventMessage": "beta"})
    line_c = json.dumps({"timestamp": "t3", "subsystem": "s", "eventMessage": "gamma"})
    runner = _StreamingRunner(chunks=[
        line_a + "\n" + line_b[:10],
        line_b[10:] + "\n",
        line_c,
    ])
    manager = MacosLogManager(
        runner=runner, config=MacosLogManagerConfig(tail_timeout=4.0),
    )
    yielded = list(manager.tail_log(
        name="s", follow=True, on_entry=runner.seen_entries.append,
    ))

    testbase.assert_equal(len(runner.calls), 1)
    testbase.assert_equal(runner.calls[0]["args"][:2], ["log", "stream"])
    testbase.assert_equal(runner.calls[0]["stream_output"], True)
    testbase.assert_equal(runner.calls[0]["timeout"], 4.0)
    testbase.assert_equal(runner.calls[0]["elevated"], False)

    # Live: alpha after the first chunk, beta after the second; gamma
    # has no newline, so it arrives when the run ends.
    testbase.assert_equal(runner.seen_after_chunk, [1, 2, 2])
    live_messages = [e.message for e in runner.seen_entries]
    testbase.assert_equal(live_messages, ["alpha", "beta", "gamma"])
    testbase.assert_equal(
        [e.message for e in yielded], ["alpha", "beta", "gamma"],
    )
    return


def test_tail_log_follow_stays_batch_when_runner_does_not_stream():
    """
        MYT-118: a runner whose capabilities say ``streaming_output``
        is False gets the plain bounded call; ``on_entry`` still sees
        every entry, once, after the run.
    """
    payload = _ndjson_lines([
        {"timestamp": "t1", "subsystem": "s", "eventMessage": "alpha"},
        {"timestamp": "t2", "subsystem": "s", "eventMessage": "beta"},
    ])
    runner = _StreamingRunner(chunks=[payload], streaming=False)
    manager = MacosLogManager(
        runner=runner, config=MacosLogManagerConfig(),
    )
    seen: list = []
    yielded = list(manager.tail_log(name="s", follow=True, on_entry=seen.append))

    testbase.assert_equal(runner.calls[0]["stream_output"], False)
    testbase.assert_equal(runner.calls[0]["has_on_output"], False)
    testbase.assert_equal(runner.calls[0]["timeout"], 30.0)
    testbase.assert_equal(runner.seen_after_chunk, [])
    testbase.assert_equal([e.message for e in seen], ["alpha", "beta"])
    testbase.assert_equal([e.message for e in yielded], ["alpha", "beta"])
    return


def test_tail_log_on_entry_with_a_runner_that_declares_nothing():
    """
        MYT-118: a runner without ``capabilities`` (the existing test
        runners do not accept ``stream_output``) keeps the batch path;
        ``on_entry`` is called for each entry, also for
        ``follow=False``.
    """
    payload = _ndjson_lines([
        {"timestamp": "t1", "subsystem": "s", "eventMessage": "alpha"},
    ])
    for follow in (True, False):
        runner = _TimeoutRecordingRunner(stdout=payload)
        manager = MacosLogManager(
            runner=runner, config=MacosLogManagerConfig(),
        )
        seen: list = []
        yielded = list(manager.tail_log(
            name="s", follow=follow, on_entry=seen.append,
        ))
        testbase.assert_equal([e.message for e in seen], ["alpha"])
        testbase.assert_equal(len(yielded), 1)
    return


# ----------------------------------------------------------------------
# A live tail_log generator: with a streaming runner, entries are
# yielded while log stream runs
# ----------------------------------------------------------------------


class _GatedStreamingRunner:
    """
        A streaming runner whose run waits after each line until the
        test lets it go on (or ``wait`` seconds pass), so a test can
        tell whether an entry was yielded while the run was going.
        With ``endless`` it keeps emitting lines until its callback
        raises.
    """

    capabilities = RunnerCapabilities(streaming_output=True)

    def __init__(self, messages, *, wait=10.0, endless=False, fail_with=None):
        self.messages = list(messages)
        self.wait = wait
        self.endless = endless
        self.fail_with = fail_with
        self.go_on = threading.Event()
        self.waited_out = []
        self.callback_error = None
        self.lines_sent = 0
        self.finished = threading.Event()
        self.thread_names = []

    def run(self, args, *, elevated=False, timeout=None, on_output=None, stream_output=False, **kwargs):
        self.thread_names.append(threading.current_thread().name)
        try:
            index = 0
            while index < len(self.messages) or self.endless:
                message = self.messages[index % len(self.messages)]
                line = json.dumps({"timestamp": "t%d" % index, "subsystem": "s", "eventMessage": message})
                try:
                    on_output(line + "\n")
                except BaseException as xcpt:
                    self.callback_error = xcpt
                    raise
                self.lines_sent += 1
                index += 1
                if self.endless:
                    if self.lines_sent >= 10000:
                        break
                    time.sleep(0.005)
                    continue
                self.waited_out.append(not self.go_on.wait(self.wait))
                self.go_on.clear()
            if self.fail_with is not None:
                raise self.fail_with
            rtnval = RunResult(exit_code=-1, stdout="", stderr="", timed_out=True)
            return rtnval
        finally:
            self.finished.set()


def test_tail_log_follow_yields_each_entry_while_the_stream_runs():
    runner = _GatedStreamingRunner(["alpha", "beta", "gamma"])
    manager = MacosLogManager(runner=runner, config=MacosLogManagerConfig(tail_timeout=30.0))
    seen = []
    messages = []
    for entry in manager.tail_log(name="s", follow=True, on_entry=seen.append):
        messages.append(entry.message)
        testbase.assert_false(runner.finished.is_set(), "entry %r came after the run" % entry.message)
        runner.go_on.set()
    testbase.assert_equal(messages, ["alpha", "beta", "gamma"])
    testbase.assert_equal([e.message for e in seen], messages)
    testbase.assert_equal(runner.waited_out, [False, False, False])
    testbase.assert_true(runner.thread_names[0] != threading.current_thread().name)
    return


def test_tail_log_follow_raises_what_the_run_raises_after_the_entries_before_it():
    class TransportBroke(Exception):
        pass

    runner = _GatedStreamingRunner(["alpha"], wait=0.0, fail_with=TransportBroke("gone"))
    manager = MacosLogManager(runner=runner, config=MacosLogManagerConfig())
    messages = []
    raised = None
    try:
        for entry in manager.tail_log(name="s", follow=True):
            messages.append(entry.message)
    except TransportBroke as xcpt:
        raised = xcpt
    testbase.assert_equal(messages, ["alpha"])
    testbase.assert_true(raised is runner.fail_with)
    return


def test_tail_log_follow_raises_what_on_entry_raises():
    class StopHere(Exception):
        pass

    def on_entry(entry):
        raise StopHere(entry.message)

    runner = _GatedStreamingRunner(["alpha", "beta"], wait=0.0)
    manager = MacosLogManager(runner=runner, config=MacosLogManagerConfig())
    raised = None
    try:
        list(manager.tail_log(name="s", follow=True, on_entry=on_entry))
    except StopHere as xcpt:
        raised = xcpt
    testbase.assert_true(raised is not None, "on_entry's exception was lost")
    testbase.assert_equal(runner.lines_sent, 0)
    return


def test_closing_the_tail_generator_stops_the_run_at_its_next_output():
    runner = _GatedStreamingRunner(["alpha"], endless=True)
    manager = MacosLogManager(runner=runner, config=MacosLogManagerConfig())
    tail = manager.tail_log(name="s", follow=True)
    first = next(tail)
    tail.close()
    testbase.assert_equal(first.message, "alpha")
    testbase.assert_true(runner.finished.wait(10.0), "the run did not stop")
    testbase.assert_true(runner.callback_error is not None, "the run was not told to stop")
    testbase.assert_true(runner.lines_sent < 10000, "the run went on to its end")
    return

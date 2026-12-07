"""
    Tests for :class:`MacosLocalCommandRunner`.

    Tests use the real :mod:`subprocess` against harmless commands
    (``/bin/echo``, ``/usr/bin/true``, ``/usr/bin/false``, ``/bin/cat``).
    Where a deterministic outcome is hard to achieve in real subprocess
    (timeout, aspect ordering), :func:`unittest.mock.patch` is used
    instead.
"""

import logging
import os
import shutil
import subprocess
import sys
import tempfile
import threading

from unittest import mock

from ccai import testbase

from ccai.errors.exceptions import SkipError

from ccai.interfaces.icommandrunner import (
    RunnerCapabilities,
    SecretArg,
    runner_capabilities,
)

from ccai.sysman.macos.runners.aspects import (
    MacosPersistenceAspect,
    MacosPersistenceAspectConfig,
)
from ccai.sysman.macos.runners.aspects.base import IMacosExecutionAspect
from ccai.sysman.macos.runners.local import (
    MacosLocalCommandRunner,
    MacosLocalRunnerConfig,
)
from ccai.sysman.macos.runners.models import (
    MacosExecutionContext,
    MacosRunResult,
)


def _resolve_binary(*candidates: str) -> str:
    """
        Pick the first executable path from ``candidates`` that exists
        on the current host, or return an empty string when none are
        available.  This lets tests run identically on Linux (where
        ``/bin/true`` / ``/bin/false`` exist) and macOS (where they
        live under ``/usr/bin``).
    """
    for path in candidates:
        if os.path.isfile(path) and os.access(path, os.X_OK):
            return path
    return ""


_ECHO = _resolve_binary("/bin/echo", "/usr/bin/echo")
_TRUE = _resolve_binary("/usr/bin/true", "/bin/true")
_FALSE = _resolve_binary("/usr/bin/false", "/bin/false")
_CAT = _resolve_binary("/bin/cat", "/usr/bin/cat")


def _has_binary(path: str) -> bool:
    """
        Return True when ``path`` is an executable file on disk.
    """
    if path is None or len(path) == 0:
        return False
    rtnval = os.path.isfile(path) and os.access(path, os.X_OK)
    return rtnval


def test_run_success_returns_zero_exit():
    """
        A command that exits zero must produce a result with
        ``exit_code == 0`` and ``success == True``.
    """
    if not _has_binary(_TRUE):
        return
    runner = MacosLocalCommandRunner(MacosLocalRunnerConfig())
    result = runner.run([_TRUE])
    testbase.assert_equal(result.exit_code, 0)
    testbase.assert_true(result.success)
    testbase.assert_equal(result.transport, "local")
    return


def test_run_failure_returns_nonzero_exit():
    """
        A command that exits non-zero must produce a result with a
        non-zero exit code and ``success == False``.
    """
    if not _has_binary(_FALSE):
        return
    runner = MacosLocalCommandRunner(MacosLocalRunnerConfig())
    result = runner.run([_FALSE])
    testbase.assert_false(result.exit_code == 0)
    testbase.assert_false(result.success)
    return


def test_run_captures_stdout_and_stderr():
    """
        Stdout written by the child must appear in
        :attr:`MacosRunResult.stdout`.
    """
    if not _has_binary(_ECHO):
        return
    runner = MacosLocalCommandRunner(MacosLocalRunnerConfig())
    result = runner.run([_ECHO, "hello-macos"])
    testbase.assert_true("hello-macos" in result.stdout)
    testbase.assert_equal(result.stderr, "")
    return


def test_run_with_env_passes_env():
    """
        Caller-supplied env values must be visible to the child
        process when the runner merges with :data:`os.environ`.
    """
    runner = MacosLocalCommandRunner(MacosLocalRunnerConfig())
    completed = subprocess.CompletedProcess(
        args=["env"], returncode=0, stdout="MACOS_TEST_VAR=42\n", stderr="",
    )
    with mock.patch("subprocess.run", return_value=completed) as run_mock:
        runner.run(["env"], env={"MACOS_TEST_VAR": "42"})
    env_passed = run_mock.call_args.kwargs["env"]
    testbase.assert_equal(env_passed["MACOS_TEST_VAR"], "42")
    return


def test_run_with_cwd_uses_cwd():
    """
        The cwd argument must be forwarded to :func:`subprocess.run`.
    """
    runner = MacosLocalCommandRunner(MacosLocalRunnerConfig())
    completed = subprocess.CompletedProcess(
        args=["pwd"], returncode=0, stdout="/tmp\n", stderr="",
    )
    with mock.patch("subprocess.run", return_value=completed) as run_mock:
        runner.run(["pwd"], cwd="/tmp")
    testbase.assert_equal(run_mock.call_args.kwargs["cwd"], "/tmp")
    return


def test_run_with_stdin_passes_stdin():
    """
        Stdin payload must be piped to the child.
    """
    if not _has_binary(_CAT):
        return
    runner = MacosLocalCommandRunner(MacosLocalRunnerConfig())
    result = runner.run([_CAT], stdin="macos-stdin-payload")
    testbase.assert_equal(result.exit_code, 0)
    testbase.assert_true("macos-stdin-payload" in result.stdout)
    return


def test_run_with_elevated_prepends_sudo():
    """
        ``elevated=True`` must prepend ``sudo -n`` to the argv.
    """
    runner = MacosLocalCommandRunner(
        MacosLocalRunnerConfig(sudo_path="/usr/bin/sudo"),
    )
    completed = subprocess.CompletedProcess(
        args=["/usr/bin/sudo", "-n", "ls"], returncode=0, stdout="", stderr="",
    )
    with mock.patch("subprocess.run", return_value=completed) as run_mock:
        runner.run(["ls"], elevated=True)
    actual_args = run_mock.call_args.args[0]
    testbase.assert_equal(actual_args[0], "/usr/bin/sudo")
    testbase.assert_equal(actual_args[1], "-n")
    testbase.assert_equal(actual_args[2], "ls")
    return


def test_run_with_elevated_and_env_preserves_the_named_variables():
    """
        ``elevated=True`` together with an explicit env must prepend
        ``sudo -n --preserve-env=<names>`` (D69: sudo-rs, Ubuntu's sudo
        since 25.10, ignores ``-E``).
    """
    runner = MacosLocalCommandRunner(
        MacosLocalRunnerConfig(sudo_path="/usr/bin/sudo"),
    )
    completed = subprocess.CompletedProcess(
        args=["/usr/bin/sudo", "-n", "--preserve-env=FOO,BAR_2", "ls"], returncode=0, stdout="", stderr="",
    )
    with mock.patch("subprocess.run", return_value=completed) as run_mock:
        runner.run(["ls"], elevated=True, env={"FOO": "bar", "BAR_2": "x"})
    actual_args = run_mock.call_args.args[0]
    testbase.assert_equal(actual_args[0], "/usr/bin/sudo")
    testbase.assert_equal(actual_args[1], "-n")
    testbase.assert_equal(actual_args[2], "--preserve-env=FOO,BAR_2")
    testbase.assert_equal(actual_args[3], "ls")
    return


def test_run_with_timeout_returns_timed_out_true():
    """
        A subprocess timeout must surface as
        ``timed_out=True`` and ``exit_code=-1``.
    """
    runner = MacosLocalCommandRunner(MacosLocalRunnerConfig())
    expired = subprocess.TimeoutExpired(cmd=["sleep", "10"], timeout=1.0)
    with mock.patch("subprocess.run", side_effect=expired):
        result = runner.run(["sleep", "10"], timeout=1.0)
    testbase.assert_true(result.timed_out)
    testbase.assert_equal(result.exit_code, -1)
    testbase.assert_false(result.success)
    return


def test_run_with_on_output_callback_streams():
    """
        The ``on_output`` callback must receive the captured stdout.
    """
    chunks_out: list = []
    chunks_err: list = []
    runner = MacosLocalCommandRunner(MacosLocalRunnerConfig())
    completed = subprocess.CompletedProcess(
        args=["echo"], returncode=0, stdout="hi", stderr="warn",
    )
    with mock.patch("subprocess.run", return_value=completed):
        runner.run(
            ["echo"],
            on_output=chunks_out.append,
            on_error=chunks_err.append,
        )
    testbase.assert_equal(chunks_out, ["hi"])
    testbase.assert_equal(chunks_err, ["warn"])
    return


def test_run_without_capture_does_not_collect():
    """
        ``capture_output=False`` must not raise and must produce a
        result; ``stdout`` and ``stderr`` are empty under capture-off
        because the child writes to the parent's tty.
    """
    runner = MacosLocalCommandRunner(MacosLocalRunnerConfig())
    completed = subprocess.CompletedProcess(
        args=["echo"], returncode=0, stdout=None, stderr=None,
    )
    with mock.patch("subprocess.run", return_value=completed) as run_mock:
        result = runner.run(["echo", "off"], capture_output=False)
    testbase.assert_equal(result.exit_code, 0)
    testbase.assert_equal(result.stdout, "")
    testbase.assert_equal(result.stderr, "")
    testbase.assert_equal(run_mock.call_args.kwargs["capture_output"], False)
    return


def test_run_missing_executable_returns_nonzero():
    """
        A missing executable must produce a non-zero result rather
        than raising.
    """
    runner = MacosLocalCommandRunner(MacosLocalRunnerConfig())
    result = runner.run(["/no/such/binary/zzz"])
    testbase.assert_false(result.exit_code == 0)
    testbase.assert_false(result.success)
    return


def test_run_dry_run_skips_subprocess():
    """
        Dry-run mode must not invoke :func:`subprocess.run`.
    """
    runner = MacosLocalCommandRunner(MacosLocalRunnerConfig(dry_run=True))
    with mock.patch("subprocess.run") as run_mock:
        result = runner.run(["rm", "-rf", "/tmp/junk"])
    testbase.assert_true(result.dry_run)
    testbase.assert_equal(result.exit_code, 0)
    run_mock.assert_not_called()
    return


def test_metrics_track_success_and_failure():
    """
        Successful and failed runs must each increment the
        appropriate metrics counter.
    """
    runner = MacosLocalCommandRunner(MacosLocalRunnerConfig())
    ok = subprocess.CompletedProcess(
        args=["t"], returncode=0, stdout="", stderr="",
    )
    bad = subprocess.CompletedProcess(
        args=["f"], returncode=1, stdout="", stderr="bad",
    )
    with mock.patch("subprocess.run", side_effect=[ok, bad]):
        runner.run(["t"])
        runner.run(["f"])
    metrics = runner.get_metrics()
    testbase.assert_equal(metrics.success_count, 1)
    testbase.assert_equal(metrics.failure_count, 1)
    testbase.assert_equal(metrics.last_error, "bad")
    return


def test_aspect_invocation_order():
    """
        Aspects must run before-execute in registration order and
        after-execute in reverse.
    """
    events: list = []

    class _Recorder:
        enabled = True

        def __init__(self, name: str) -> None:
            self._name = name
            return

        def before_execute(self, context: MacosExecutionContext) -> None:
            events.append(("before", self._name))
            return

        def after_execute(
            self,
            context: MacosExecutionContext,
            result: MacosRunResult,
        ) -> MacosRunResult:
            events.append(("after", self._name))
            return result

    runner = MacosLocalCommandRunner(MacosLocalRunnerConfig())
    aspect_a = _Recorder(name="A")
    aspect_b = _Recorder(name="B")
    runner.add_aspect(aspect_a)
    runner.add_aspect(aspect_b)

    completed = subprocess.CompletedProcess(
        args=["echo"], returncode=0, stdout="", stderr="",
    )
    with mock.patch("subprocess.run", return_value=completed):
        runner.run(["echo"])

    expected = [
        ("before", "A"),
        ("before", "B"),
        ("after", "B"),
        ("after", "A"),
    ]
    testbase.assert_equal(events, expected)
    testbase.assert_true(isinstance(aspect_a, IMacosExecutionAspect))
    return


# ----------------------------------------------------------------------
# W11 F2: foundations 1.4.0 runner capabilities.  These tests run a
# real child through ``sys.executable`` so they behave the same on
# Linux, macOS and Windows.
# ----------------------------------------------------------------------


class _CapturedLogRecords(logging.Handler):
    """
        Logging handler that keeps every formatted record so a test can
        check that a secret never reached a log line.
    """

    def __init__(self) -> None:
        super().__init__(level=logging.DEBUG)
        self.messages: list[str] = []
        return

    def emit(self, record: logging.LogRecord) -> None:
        self.messages.append(record.getMessage())
        return


class _RecordSink:
    """
        In-memory JSON-line sink for :class:`MacosPersistenceAspect`.
    """

    def __init__(self) -> None:
        self.lines: list[str] = []
        return

    def write(self, line: str) -> None:
        self.lines.append(line)
        return


def _python_child(code: str) -> list:
    """
        Argv that runs ``code`` in a fresh interpreter without writing
        bytecode.
    """
    rtnval = [sys.executable, "-B", "-c", code]
    return rtnval


def _recording_runner() -> tuple:
    """
        A runner with a persistence aspect that records the output, a
        root-logger capture and the sink.

        :returns: ``(runner, sink, log_capture)``.
    """
    runner = MacosLocalCommandRunner(MacosLocalRunnerConfig())
    sink = _RecordSink()
    runner.add_aspect(MacosPersistenceAspect(
        MacosPersistenceAspectConfig(sink=sink, log_environment=True),
    ))
    log_capture = _CapturedLogRecords()
    rtnval = (runner, sink, log_capture)
    return rtnval


def test_local_runner_declares_every_capability():
    """
        W11 F2: the local runner declares all four foundations 1.4.0
        capabilities.
    """
    runner = MacosLocalCommandRunner(MacosLocalRunnerConfig())
    declared = runner_capabilities(runner)
    testbase.assert_equal(declared, RunnerCapabilities(
        private_stdin=True,
        binary_stdin=True,
        streaming_output=True,
        secret_args=True,
    ))
    return


def test_binary_stdin_round_trips_every_byte_value():
    """
        binary_stdin: ``bytes`` stdin reaches the child unchanged and
        ``capture_bytes=True`` returns the raw stdout.
    """
    payload = bytes(range(256)) + b"\r\n\x00tail"
    runner = MacosLocalCommandRunner(MacosLocalRunnerConfig())
    result = runner.run(
        _python_child(
            "import sys; sys.stdout.buffer.write(sys.stdin.buffer.read())"
        ),
        stdin=payload,
        capture_bytes=True,
    )
    testbase.assert_equal(result.exit_code, 0)
    testbase.assert_equal(result.stdout_bytes, payload)
    testbase.assert_true(isinstance(result.stdout, str))
    testbase.assert_true(result.stdout.endswith("\n\x00tail"))
    return


def test_bytes_stdin_without_capture_bytes_leaves_stdout_bytes_unset():
    """
        binary_stdin: ``bytes`` stdin alone decodes stdout as text and
        leaves ``stdout_bytes`` as ``None``.
    """
    runner = MacosLocalCommandRunner(MacosLocalRunnerConfig())
    result = runner.run(
        _python_child(
            "import sys; sys.stdout.write(str(len(sys.stdin.buffer.read())))"
        ),
        stdin=b"\x00\x01\x02\xff",
    )
    testbase.assert_equal(result.exit_code, 0)
    testbase.assert_equal(result.stdout, "4")
    testbase.assert_equal(result.stdout_bytes, None)
    return


def test_capture_bytes_with_text_stdin():
    """
        binary_stdin: ``capture_bytes=True`` also works with ``str``
        stdin, which is encoded the way the text path encodes it.
    """
    runner = MacosLocalCommandRunner(MacosLocalRunnerConfig())
    result = runner.run(
        _python_child(
            "import sys; sys.stdout.buffer.write(sys.stdin.buffer.read())"
        ),
        stdin="plain-text",
        capture_bytes=True,
    )
    testbase.assert_equal(result.stdout_bytes, b"plain-text")
    testbase.assert_equal(result.stdout, "plain-text")
    return


def test_plain_text_call_keeps_the_text_subprocess_path():
    """
        A ``str`` stdin without the new keywords still calls
        :func:`subprocess.run` in text mode with the text as input, and
        ``stdout_bytes`` stays ``None``.
    """
    runner = MacosLocalCommandRunner(MacosLocalRunnerConfig())
    completed = subprocess.CompletedProcess(
        args=["cat"], returncode=0, stdout="out", stderr="",
    )
    with mock.patch("subprocess.run", return_value=completed) as run_mock:
        result = runner.run(["cat"], stdin="text-in")
    testbase.assert_equal(run_mock.call_args.kwargs["text"], True)
    testbase.assert_equal(run_mock.call_args.kwargs["input"], "text-in")
    testbase.assert_equal(result.stdout, "out")
    testbase.assert_equal(result.stdout_bytes, None)
    return


def test_dry_run_with_capture_bytes_returns_empty_bytes():
    """
        A dry run asked for bytes returns ``b""`` rather than ``None``.
    """
    runner = MacosLocalCommandRunner(MacosLocalRunnerConfig(dry_run=True))
    result = runner.run(["anything"], capture_bytes=True)
    testbase.assert_true(result.dry_run)
    testbase.assert_equal(result.stdout_bytes, b"")
    return


def test_stream_output_delivers_chunks_before_completion():
    """
        streaming_output: the child prints ``ready`` and then waits for
        a file that only the ``on_output`` callback creates.  Without
        live delivery the child would wait until the timeout.
    """
    with tempfile.TemporaryDirectory() as work_dir:
        go_file = os.path.join(work_dir, "go")
        code = (
            "import os, sys, time\n"
            "print('ready', flush=True)\n"
            "deadline = time.monotonic() + 20\n"
            "while not os.path.exists(sys.argv[1]):\n"
            "    if time.monotonic() > deadline:\n"
            "        sys.exit(3)\n"
            "    time.sleep(0.02)\n"
            "print('done', flush=True)\n"
            "sys.stderr.write('warned\\n')\n"
        )
        chunks: list = []
        err_chunks: list = []

        def _on_output(chunk: str) -> None:
            chunks.append(chunk)
            if "ready" in chunk:
                with open(go_file, "w") as go_handle:
                    go_handle.write("go")
            return

        runner = MacosLocalCommandRunner(MacosLocalRunnerConfig())
        result = runner.run(
            _python_child(code) + [go_file],
            timeout=30.0,
            on_output=_on_output,
            on_error=err_chunks.append,
            stream_output=True,
        )

    testbase.assert_false(result.timed_out)
    testbase.assert_equal(result.exit_code, 0)
    testbase.assert_equal(result.stdout, "ready\ndone\n")
    testbase.assert_equal(result.stderr, "warned\n")
    testbase.assert_equal("".join(chunks), "ready\ndone\n")
    testbase.assert_true(chunks[0].startswith("ready"))
    testbase.assert_equal("".join(err_chunks), "warned\n")
    return


def test_stream_output_timeout_stops_the_child_and_joins_readers():
    """
        streaming_output: a command that never ends is killed at the
        timeout, the chunks seen so far were delivered, the result
        holds the captured output and no reader thread is left.
    """
    code = (
        "import time\n"
        "while True:\n"
        "    print('tick', flush=True)\n"
        "    time.sleep(0.05)\n"
    )
    chunks: list = []
    runner = MacosLocalCommandRunner(MacosLocalRunnerConfig())
    result = runner.run(
        _python_child(code),
        timeout=1.5,
        on_output=chunks.append,
        stream_output=True,
    )

    testbase.assert_true(result.timed_out)
    testbase.assert_equal(result.exit_code, -1)
    testbase.assert_greater(len(chunks), 0)
    testbase.assert_true("tick" in result.stdout)
    testbase.assert_equal("".join(chunks), result.stdout)
    leftover = [
        t.name for t in threading.enumerate()
        if t.name.startswith("macos-local-")
    ]
    testbase.assert_equal(leftover, [])
    return


def test_stream_output_with_bytes_stdin_and_capture_bytes():
    """
        streaming_output combined with binary_stdin: stdin is written
        on its own thread and the raw stdout is still returned.
    """
    payload = bytes(range(256)) * 512
    runner = MacosLocalCommandRunner(MacosLocalRunnerConfig())
    result = runner.run(
        _python_child(
            "import sys; sys.stdout.buffer.write(sys.stdin.buffer.read())"
        ),
        stdin=payload,
        capture_bytes=True,
        stream_output=True,
        timeout=30.0,
    )
    testbase.assert_equal(result.exit_code, 0)
    testbase.assert_equal(result.stdout_bytes, payload)
    return


def test_stream_output_reraises_a_callback_exception():
    """
        streaming_output: an exception raised by ``on_output`` is not
        swallowed by the reader thread; ``run`` raises it.
    """

    def _failing_callback(chunk: str) -> None:
        raise ValueError("callback failed")

    runner = MacosLocalCommandRunner(MacosLocalRunnerConfig())
    with testbase.raises(ValueError, match="callback failed"):
        runner.run(
            _python_child("print('x')"),
            on_output=_failing_callback,
            stream_output=True,
            timeout=30.0,
        )
    return


def test_stream_output_missing_executable_returns_127():
    """
        streaming_output: a missing executable gives the same exit-127
        result as the text path.
    """
    runner = MacosLocalCommandRunner(MacosLocalRunnerConfig())
    result = runner.run(["/no/such/binary/zzz"], stream_output=True)
    testbase.assert_equal(result.exit_code, 127)
    return


def test_without_stream_output_callbacks_get_one_call():
    """
        Without ``stream_output`` the callbacks are called once, after
        completion, with the whole output (the original behaviour).
    """
    code = (
        "import time\n"
        "print('a', flush=True)\n"
        "time.sleep(0.2)\n"
        "print('b', flush=True)\n"
    )
    chunks: list = []
    runner = MacosLocalCommandRunner(MacosLocalRunnerConfig())
    result = runner.run(_python_child(code), on_output=chunks.append)
    testbase.assert_equal(chunks, [result.stdout])
    testbase.assert_equal(result.stdout, "a\nb\n")
    return


def test_private_stdin_is_absent_from_records_logs_and_result():
    """
        private_stdin: stdin reaches the child, and on every path its
        content is absent from the argv, the result, the persistence
        record and the log records.
    """
    secret = "stdin-secret-7f3a"
    code = (
        "import sys\n"
        "data = sys.stdin.buffer.read()\n"
        "sys.stdout.write('ok' if data.startswith(b'stdin-secret') else 'bad')\n"
    )
    root_logger = logging.getLogger()
    for variant in ("text", "bytes", "stream"):
        runner, sink, log_capture = _recording_runner()
        root_logger.addHandler(log_capture)
        try:
            if variant == "text":
                result = runner.run(_python_child(code), stdin=secret)
            elif variant == "bytes":
                result = runner.run(
                    _python_child(code),
                    stdin=secret.encode(),
                    capture_bytes=True,
                )
            else:
                result = runner.run(
                    _python_child(code),
                    stdin=secret,
                    stream_output=True,
                    timeout=30.0,
                )
        finally:
            root_logger.removeHandler(log_capture)

        testbase.assert_equal(result.stdout, "ok")
        testbase.assert_true(secret not in " ".join(result.command))
        testbase.assert_true(secret not in repr(result))
        testbase.assert_equal(len(sink.lines), 1)
        testbase.assert_true(secret not in sink.lines[0])
        for message in log_capture.messages:
            testbase.assert_true(secret not in message)
    return


def test_secret_arg_reaches_the_child_but_not_the_record():
    """
        secret_args: the child receives the real value of a
        :class:`SecretArg`; the persistence record, the result repr and
        the log records do not show it.
    """
    secret = "argv-secret-91c2"
    # The child echoes the value reversed, so neither the -c code nor
    # the recorded stdout contains the secret itself.
    code = "import sys; sys.stdout.write(sys.argv[1][::-1])"
    root_logger = logging.getLogger()
    for stream in (False, True):
        runner, sink, log_capture = _recording_runner()
        root_logger.addHandler(log_capture)
        try:
            result = runner.run(
                _python_child(code) + [SecretArg(secret)],
                stream_output=stream,
                timeout=30.0,
            )
        finally:
            root_logger.removeHandler(log_capture)

        testbase.assert_equal(result.stdout, secret[::-1])
        testbase.assert_true(isinstance(result.command[-1], SecretArg))
        testbase.assert_true(secret not in repr(result))
        testbase.assert_equal(len(sink.lines), 1)
        testbase.assert_true(secret not in sink.lines[0])
        testbase.assert_true("<redacted>" in sink.lines[0])
        for message in log_capture.messages:
            testbase.assert_true(secret not in message)
    return


def test_secret_arg_missing_executable_message_is_masked():
    """
        secret_args: the exit-127 message never shows a secret element.
    """
    secret = "/no/such/secret-path-55aa"
    runner = MacosLocalCommandRunner(MacosLocalRunnerConfig())
    result = runner.run([SecretArg(secret)])
    testbase.assert_equal(result.exit_code, 127)
    testbase.assert_true(secret not in result.stderr)
    return


def test_elevated_run_with_env_reaches_the_command_through_real_sudo():
    """
        D69: with a real sudo (sudo-rs on Ubuntu 25.10+, classic sudo
        elsewhere) the variables given in ``env`` reach the elevated command.
        Runs where sudo needs no password (the GitHub runners).
    """
    sudo_path = shutil.which("sudo")
    if os.name != "posix" or sudo_path is None:
        raise SkipError("The real sudo check needs a POSIX host with sudo.")
    if subprocess.run([sudo_path, "-n", "true"], capture_output=True).returncode != 0:
        raise SkipError("The real sudo check needs sudo without a password.")
    runner = MacosLocalCommandRunner(MacosLocalRunnerConfig(sudo_path=sudo_path))
    program = "import os; print(os.geteuid()); print(os.environ.get('CCAI_D69'))"
    result = runner.run([sys.executable, "-c", program], elevated=True, env={"CCAI_D69": "kept"})
    testbase.assert_equal(result.exit_code, 0, repr(result))
    testbase.assert_equal(result.stdout.split(), ["0", "kept"], repr(result))
    return

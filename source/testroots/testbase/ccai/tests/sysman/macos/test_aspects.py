"""
    Skeleton tests for the macOS execution aspects.

    Each aspect gets construction and one or two basic behaviour
    checks.  The intent is to anchor the public surface; deeper
    coverage will land alongside the SSH runner backend.
"""

from ccai import testbase

from ccai.interfaces.icommandrunner import SecretArg

from ccai.sysman.macos.runners.aspects import (
    MacosPersistenceAspect,
    MacosPersistenceAspectConfig,
    MacosRetryAspect,
    MacosRetryAspectConfig,
    MacosTimeoutAspect,
    MacosTimeoutAspectConfig,
)
from ccai.sysman.macos.runners.models import (
    MacosExecutionContext,
    MacosRunResult,
)


def _empty_context() -> MacosExecutionContext:
    """
        Build a fresh, neutral execution context for use in tests.
    """
    rtnval = MacosExecutionContext(
        args=["echo"],
        elevated=False,
        cwd=None,
        env=None,
        timeout=None,
        transport="local",
        dry_run=False,
    )
    return rtnval


class _ListSink:
    """
        In-memory replacement for a JSON-line file sink.
    """

    def __init__(self) -> None:
        self.lines: list[str] = []
        return

    def write(self, line: str) -> None:
        self.lines.append(line)
        return


def test_persistence_aspect_writes_record():
    """
        The persistence aspect writes one JSON line per execution.
    """
    sink = _ListSink()
    aspect = MacosPersistenceAspect(
        MacosPersistenceAspectConfig(sink=sink),
    )
    context = _empty_context()
    aspect.before_execute(context)
    result = MacosRunResult(
        exit_code=0,
        stdout="hi",
        stderr="",
        command=["echo"],
    )
    aspect.after_execute(context, result)
    testbase.assert_equal(len(sink.lines), 1)
    testbase.assert_true("\"exit_code\": 0" in sink.lines[0])
    return


def test_retry_aspect_recommends_retry_on_known_exit_code():
    """
        The retry aspect recommends a retry when the exit code is in
        the configured retryable set and the attempt is below the
        ceiling.
    """
    aspect = MacosRetryAspect(
        MacosRetryAspectConfig(
            max_retries=3,
            retryable_exit_codes=[42],
        ),
    )
    result = MacosRunResult(
        exit_code=42,
        stdout="",
        stderr="",
        command=["thing"],
    )
    decision = aspect.should_retry(result=result, attempt=0)
    testbase.assert_true(decision.should_retry)
    testbase.assert_true("42" in decision.reason)
    return


def test_retry_aspect_stops_after_max_retries():
    """
        The retry aspect stops recommending retries once
        ``max_retries`` is reached.
    """
    aspect = MacosRetryAspect(
        MacosRetryAspectConfig(max_retries=2, retryable_exit_codes=[1]),
    )
    result = MacosRunResult(
        exit_code=1,
        stdout="",
        stderr="",
        command=["thing"],
    )
    decision = aspect.should_retry(result=result, attempt=2)
    testbase.assert_false(decision.should_retry)
    testbase.assert_true("max retries" in decision.reason)
    return


def test_timeout_aspect_applies_default_timeout():
    """
        The timeout aspect injects the configured default when no
        timeout is set on the context.
    """
    aspect = MacosTimeoutAspect(
        MacosTimeoutAspectConfig(default_timeout=30.0),
    )
    context = _empty_context()
    aspect.before_execute(context)
    testbase.assert_equal(context.timeout, 30.0)
    return


def test_timeout_aspect_respects_caller_value_when_override_allowed():
    """
        With ``allow_override=True`` the caller's timeout wins.
    """
    aspect = MacosTimeoutAspect(
        MacosTimeoutAspectConfig(default_timeout=30.0, allow_override=True),
    )
    context = _empty_context()
    context.timeout = 5.0
    aspect.before_execute(context)
    testbase.assert_equal(context.timeout, 5.0)
    return


def test_timeout_aspect_forces_default_when_override_disallowed():
    """
        With ``allow_override=False`` the default always wins.
    """
    aspect = MacosTimeoutAspect(
        MacosTimeoutAspectConfig(default_timeout=10.0, allow_override=False),
    )
    context = _empty_context()
    context.timeout = 5.0
    aspect.before_execute(context)
    testbase.assert_equal(context.timeout, 10.0)
    return


# ----------------------------------------------------------------------
# MYT-247 / MYT-248: recorded commands carry no password values
# ----------------------------------------------------------------------


def test_persistence_aspect_redacts_password_arguments():
    """
        MYT-247 / MYT-248: the value following a password-bearing flag
        is not written to the sink; the executed argv on the result is
        left as it is.
    """
    sink = _ListSink()
    aspect = MacosPersistenceAspect(
        MacosPersistenceAspectConfig(sink=sink),
    )
    executed = [
        "sudo", "-n", "sysadminctl",
        "-resetPasswordFor", "bob",
        "-newPassword", "S3cret-new",
        "-adminUser", "admin",
        "-adminPassword", "S3cret-admin",
    ]
    context = _empty_context()
    aspect.before_execute(context)
    result = MacosRunResult(
        exit_code=0,
        stdout="",
        stderr="",
        command=list(executed),
    )
    aspect.after_execute(context, result)

    testbase.assert_equal(len(sink.lines), 1)
    testbase.assert_true("S3cret-new" not in sink.lines[0])
    testbase.assert_true("S3cret-admin" not in sink.lines[0])
    testbase.assert_true("-newPassword" in sink.lines[0])
    testbase.assert_true("<redacted>" in sink.lines[0])
    testbase.assert_true("bob" in sink.lines[0])
    testbase.assert_equal(result.command, executed)

    join_sink = _ListSink()
    join_aspect = MacosPersistenceAspect(
        MacosPersistenceAspectConfig(sink=join_sink),
    )
    join_context = _empty_context()
    join_aspect.before_execute(join_context)
    join_result = MacosRunResult(
        exit_code=0,
        stdout="",
        stderr="",
        command=[
            "dsconfigad", "-add", "corp.example",
            "-username", "joiner", "-password", "S3cret-join",
        ],
    )
    join_aspect.after_execute(join_context, join_result)
    testbase.assert_true("S3cret-join" not in join_sink.lines[0])
    testbase.assert_true("joiner" in join_sink.lines[0])
    return


def test_persistence_aspect_keeps_ordinary_arguments():
    """
        MYT-247 / MYT-248: a command without secret-bearing flags is
        recorded unchanged.
    """
    sink = _ListSink()
    aspect = MacosPersistenceAspect(
        MacosPersistenceAspectConfig(sink=sink),
    )
    context = _empty_context()
    aspect.before_execute(context)
    result = MacosRunResult(
        exit_code=0,
        stdout="",
        stderr="",
        command=["pkill", "-TERM", "-P", "4242"],
    )
    aspect.after_execute(context, result)

    testbase.assert_equal(len(sink.lines), 1)
    testbase.assert_true(
        "[\"pkill\", \"-TERM\", \"-P\", \"4242\"]" in sink.lines[0],
    )
    testbase.assert_true("<redacted>" not in sink.lines[0])
    return


def test_persistence_aspect_redacts_secret_arg_elements():
    """
        W11 F2 secret_args: a :class:`SecretArg` element is written to
        the sink as ``<redacted>``; the result keeps the element.
    """
    sink = _ListSink()
    aspect = MacosPersistenceAspect(
        MacosPersistenceAspectConfig(sink=sink),
    )
    secret = SecretArg("token-value-3e9d")
    context = _empty_context()
    aspect.before_execute(context)
    result = MacosRunResult(
        exit_code=0,
        stdout="",
        stderr="",
        command=["vmrun", "-gp", secret, "start"],
    )
    aspect.after_execute(context, result)

    testbase.assert_equal(len(sink.lines), 1)
    testbase.assert_true("token-value-3e9d" not in sink.lines[0])
    testbase.assert_true(
        "[\"vmrun\", \"-gp\", \"<redacted>\", \"start\"]" in sink.lines[0],
    )
    testbase.assert_true(result.command[2] is secret)
    return


class _FlakyRunner:
    """
        Runner double that fails with a retryable exit code until the
        last attempt and records the keywords of every call.
    """

    def __init__(self, failures: int) -> None:
        self._failures = failures
        self.calls: list = []
        return

    def run(self, args, **kwargs) -> MacosRunResult:
        self.calls.append((list(args), dict(kwargs)))
        exit_code = 0
        if len(self.calls) <= self._failures:
            exit_code = 75
        rtnval = MacosRunResult(exit_code=exit_code, stdout="", stderr="", command=list(args))
        return rtnval


def test_run_with_retries_sends_the_same_stdin_on_every_attempt():
    """
        Every retried attempt gets the same stdin and the same optional
        keywords as the first one.
    """
    aspect = MacosRetryAspect(
        MacosRetryAspectConfig(max_retries=3, backoff_base=0.0, retryable_exit_codes=[75]),
    )
    runner = _FlakyRunner(failures=2)
    on_output = []
    result = aspect.run_with_retries(
        runner,
        ["tee", "/etc/example"],
        elevated=True,
        stdin=b"file-content",
        on_output=on_output.append,
        capture_bytes=True,
        stream_output=True,
    )
    testbase.assert_equal(result.exit_code, 0)
    testbase.assert_equal(result.retry_count, 2)
    testbase.assert_equal(len(runner.calls), 3)
    for _, kwargs in runner.calls:
        testbase.assert_equal(kwargs["stdin"], b"file-content")
        testbase.assert_equal(kwargs["elevated"], True)
        testbase.assert_equal(kwargs["capture_bytes"], True)
        testbase.assert_equal(kwargs["stream_output"], True)
        testbase.assert_true(kwargs["on_output"] == on_output.append)
    return


def test_run_with_retries_omits_keywords_that_were_not_given():
    """
        Without stdin or the new keywords, the runner sees the same
        call as before they existed.
    """
    aspect = MacosRetryAspect(
        MacosRetryAspectConfig(max_retries=1, backoff_base=0.0, retryable_exit_codes=[75]),
    )
    runner = _FlakyRunner(failures=1)
    aspect.run_with_retries(runner, ["true"])
    testbase.assert_equal(len(runner.calls), 2)
    for _, kwargs in runner.calls:
        testbase.assert_equal(sorted(kwargs), ["cwd", "elevated", "env", "timeout"])
    return

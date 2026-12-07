"""
    Tests for :class:`MacosSshCommandRunner` (W12 P3): the SSH runner over
    codecraftai-interop's SshAgent.

    The first part drives the runner with a recording fake agent; the
    end-to-end part runs real commands through codecraftai-protocol-ssh's
    embedded server on 127.0.0.1 with interop's SshAgent, on every SSH
    backend the installed interop offers ("paramiko" and "native" in 1.x,
    "native" since 2.0).
"""

import base64
import os
import shutil
import socket
import subprocess
import sys

from dataclasses import dataclass, field
from typing import Any, Optional
from unittest import mock

from ccai import testbase

from ccai.errors.exceptions import ConfigurationError, SemanticError, SkipError
from ccai.interfaces.icommandrunner import SecretArg, runner_capabilities

from ccai.sysman.common.sshposixcommand import SECRET_VARIABLE_PREFIX
from ccai.sysman.common.sshrunnersupport import LOSSLESS_DECODE_ERRORS, PERMISSIVE_EXPECTED_STATUS

from ccai.sysman.macos.runners.models import MacosSshErrorType
from ccai.sysman.macos.runners.ssh import (
    MacosSshCommandRunner,
    MacosSshRunnerConfig,
)

from ccai.tests.sysman.macos.sshrunnertestserver import (
    LOOPBACK,
    SSH_BACKENDS,
    TEST_PASSWORD,
    TEST_USERNAME,
    RunnerTestServer,
    private_home,
)


@dataclass
class _FakeSshAgent:
    """
        Records each ``run_cmd`` call and returns queued results.
    """
    queued_results: list = field(default_factory=list)
    raise_on_run: Optional[BaseException] = None
    calls: list = field(default_factory=list)

    def run_cmd(self, command: str, **kwargs: Any) -> tuple:
        call = {"command": command}
        call.update(kwargs)
        self.calls.append(call)
        if self.raise_on_run is not None:
            raise self.raise_on_run
        if len(self.queued_results) > 0:
            return self.queued_results.pop(0)
        return (0, "", "")


def _runner(agent: _FakeSshAgent, **config) -> MacosSshCommandRunner:
    rtnval = MacosSshCommandRunner(MacosSshRunnerConfig(agent=agent, **config))
    return rtnval


def test_ssh_runner_declares_its_capabilities():
    """
        The SSH runner declares private_stdin, binary_stdin, secret_args and
        streaming_output (interop 2.1.0).  Constructing it does not connect.
    """
    runner = MacosSshCommandRunner(MacosSshRunnerConfig(host="example.invalid"))
    declared = runner_capabilities(runner)
    testbase.assert_true(declared.private_stdin)
    testbase.assert_true(declared.binary_stdin)
    testbase.assert_true(declared.streaming_output)
    testbase.assert_true(declared.secret_args)
    testbase.assert_equal(runner.agent, None)
    return


def test_dry_run_sends_nothing():
    agent = _FakeSshAgent()
    result = _runner(agent, dry_run=True).run(["softwareupdate", "-l"], capture_bytes=True)
    testbase.assert_equal(agent.calls, [])
    testbase.assert_true(result.dry_run)
    testbase.assert_equal(result.exit_code, 0)
    testbase.assert_equal(result.transport, "ssh")
    testbase.assert_equal(result.stdout_bytes, b"")
    return


def test_command_line_and_aspects_reach_the_agent():
    agent = _FakeSshAgent(queued_results=[(5, "out", "err")])
    result = _runner(agent, default_timeout=42).run(["ls", "-la", "/var/log dir"], cwd="/tmp", env={"A": "1"})
    call = agent.calls[0]
    testbase.assert_equal(call["command"], "export A=1 && cd /tmp && ls -la '/var/log dir' < /dev/null")
    testbase.assert_equal(call["aspects"].expected_status, PERMISSIVE_EXPECTED_STATUS)
    testbase.assert_equal(call["aspects"].completion_timeout, 42)
    testbase.assert_equal(call["aspects"].decode_errors, LOSSLESS_DECODE_ERRORS)
    testbase.assert_true("stdin" not in call)
    testbase.assert_equal((result.exit_code, result.stdout, result.stderr), (5, "out", "err"))
    testbase.assert_equal(result.transport, "ssh")
    return


def test_elevation_uses_non_interactive_sudo_and_keeps_the_env_variables():
    agent = _FakeSshAgent()
    runner = _runner(agent)
    runner.run(["id", "-u"], elevated=True)
    runner.run(["id", "-u"], elevated=True, env={"A": "1"})
    testbase.assert_equal(agent.calls[0]["command"], "/usr/bin/sudo -n id -u < /dev/null")
    testbase.assert_true(agent.calls[1]["command"].endswith("/usr/bin/sudo -n --preserve-env=A id -u < /dev/null"))
    return


def test_stdin_goes_to_the_channel_not_the_command_line():
    agent = _FakeSshAgent()
    _runner(agent).run(["tee", "/etc/x"], stdin="top-secret-payload\n", timeout=7)
    call = agent.calls[0]
    testbase.assert_true("top-secret-payload" not in call["command"])
    testbase.assert_true("/dev/null" not in call["command"])
    testbase.assert_equal(call["stdin"], "top-secret-payload\n")
    testbase.assert_equal(call["aspects"].completion_timeout, 7)
    return


def test_bytes_stdin_is_base64_on_the_channel_and_decoded_remotely():
    agent = _FakeSshAgent()
    _runner(agent).run(["dd", "of=/tmp/x"], stdin=b"\x00\xff")
    call = agent.calls[0]
    testbase.assert_true(call["command"].startswith("base64 --decode | dd"))
    testbase.assert_equal(base64.b64decode(call["stdin"]), b"\x00\xff")
    return


def test_secret_arg_value_travels_on_the_channel_only():
    agent = _FakeSshAgent()
    result = _runner(agent).run(["chpasswd-tool", SecretArg("hunter2-value")])
    call = agent.calls[0]
    testbase.assert_true("hunter2-value" not in call["command"])
    testbase.assert_true('"${}0"'.format(SECRET_VARIABLE_PREFIX) in call["command"])
    testbase.assert_equal(base64.b64decode(call["stdin"].split("\n")[0]), b"hunter2-value")
    testbase.assert_true("hunter2-value" not in repr(result.command))
    return


def test_capture_bytes_recovers_raw_output():
    raw = b"\xff\xfe ok \xc3\xa9"
    agent = _FakeSshAgent(queued_results=[(0, raw.decode("utf-8", LOSSLESS_DECODE_ERRORS), "")])
    result = _runner(agent).run(["cat", "/bin/true"], capture_bytes=True)
    testbase.assert_equal(result.stdout_bytes, raw)
    result = _runner(_FakeSshAgent()).run(["true"])
    testbase.assert_equal(result.stdout_bytes, None)
    return


def test_callbacks_get_the_whole_output_once():
    seen = []
    agent = _FakeSshAgent(queued_results=[(0, "o", "e")])
    _runner(agent).run(["x"], on_output=lambda text: seen.append(("out", text)),
                       on_error=lambda text: seen.append(("err", text)))
    testbase.assert_equal(seen, [("out", "o"), ("err", "e")])
    return


def test_timeout_is_a_timed_out_result_and_counted():
    agent = _FakeSshAgent(raise_on_run=socket.timeout())
    runner = _runner(agent)
    result = runner.run(["sleep", "100"])
    testbase.assert_true(result.timed_out)
    testbase.assert_equal(result.exit_code, -1)
    metrics = runner.get_metrics()
    testbase.assert_equal(metrics.timeout_count, 1)
    testbase.assert_equal(metrics.connection_error_count, 0)
    testbase.assert_equal(metrics.last_error_type, MacosSshErrorType.TIMEOUT_ERROR)
    return


def test_interop_and_paramiko_errors_are_classified_alike():
    """
        Both interop backends' authentication failures give AUTH_ERROR.
    """
    from ccai.interop.protocols.ssh.exceptions import SshAuthenticationError, SshHostKeyError
    # paramiko's exceptions are checked while an interop 1.x with the
    # paramiko backend is installed; interop 2.0 removed paramiko (W12 P4).
    paramiko = _installed_paramiko()

    cases = [
        (SshAuthenticationError("denied"), MacosSshErrorType.AUTH_ERROR),
        (SshHostKeyError("changed"), MacosSshErrorType.HOST_KEY_ERROR),
        (ConnectionRefusedError(), MacosSshErrorType.NETWORK_ERROR),
    ]
    if paramiko is not None:
        cases.extend([
            (paramiko.AuthenticationException("denied"), MacosSshErrorType.AUTH_ERROR),
            (paramiko.BadHostKeyException("h", mock.Mock(), mock.Mock()), MacosSshErrorType.HOST_KEY_ERROR),
        ])
    for error, expected in cases:
        runner = _runner(_FakeSshAgent(raise_on_run=error))
        result = runner.run(["true"])
        testbase.assert_equal(result.exit_code, -1)
        testbase.assert_equal(runner.get_metrics().last_error_type, expected, repr(error))
        testbase.assert_equal(runner.get_metrics().connection_error_count, 1)
    return


def test_misuse_errors_are_raised_not_turned_into_results():
    agent = _FakeSshAgent(raise_on_run=SemanticError("stdin with a PTY"))
    raised = None
    try:
        _runner(agent).run(["cat"], stdin="x")
    except SemanticError as err:
        raised = err
    testbase.assert_true(raised is not None)
    return


def test_bad_environment_name_is_refused_before_anything_is_sent():
    agent = _FakeSshAgent()
    raised = None
    try:
        _runner(agent).run(["true"], env={"A; reboot": "1"})
    except SemanticError as err:
        raised = err
    testbase.assert_true(raised is not None)
    testbase.assert_equal(agent.calls, [])
    return


def test_missing_host_is_a_configuration_error_at_run_time():
    runner = MacosSshCommandRunner(MacosSshRunnerConfig())
    raised = None
    try:
        runner.run(["true"])
    except ConfigurationError as err:
        raised = err
    testbase.assert_true(raised is not None)
    return


def test_agent_is_built_on_first_run_with_only_the_settings_given():
    captured = []

    def fake_agent(*, host, primary_credential, **kwargs):
        captured.append({"host": host, "credential": primary_credential, "kwargs": kwargs})
        return _FakeSshAgent()

    from ccai.interop.aspects import AspectsCmd
    from ccai.credentials.sshcredential import SshCredential

    with mock.patch("ccai.sysman.macos.runners.ssh._import_ssh_deps",
                    return_value=(fake_agent, AspectsCmd, SshCredential)):
        runner = MacosSshCommandRunner(MacosSshRunnerConfig(host="h.example", username="ops", port=2222))
        testbase.assert_equal(captured, [])
        runner.run(["true"])
        runner.run(["true"])
        MacosSshCommandRunner(MacosSshRunnerConfig(
            host="h.example", username="ops", backend="native", known_hosts_path="/kh", verify_host_keys=False,
        )).run(["true"])
    testbase.assert_equal(len(captured), 2)
    testbase.assert_equal(captured[0]["host"], "h.example")
    testbase.assert_equal(captured[0]["kwargs"], {"port": 2222})
    testbase.assert_equal(captured[0]["credential"].username, "ops")
    testbase.assert_equal(captured[1]["kwargs"],
                          {"port": 22, "backend": "native", "known_hosts_path": "/kh", "verify_host_keys": False})
    return


# ----------------------------------------------------------------------
# End to end: the embedded SSH server, interop's SshAgent, both backends
# ----------------------------------------------------------------------

# Prints its argv and stdin (repr), the working directory and CCAI_P3, and
# exits with status 3.
PROGRAM = (
    "import os, sys; data = sys.stdin.buffer.read(); "
    "print(repr(sys.argv[1:])); print(repr(data)); print(os.getcwd()); "
    "print(repr(os.environ.get('CCAI_P3'))); sys.exit(3)"
)


def _require_posix_tools():
    if os.name != "posix" or shutil.which("base64") is None:
        raise SkipError("The end-to-end SSH runner tests need a POSIX host with 'base64'.")
    return


def _e2e_runner(server: RunnerTestServer, backend: str, **config) -> MacosSshCommandRunner:
    # A short inactivity timeout, so a command that waits on its stdin fails
    # the test quickly instead of after interop's default.
    from ccai.interop.aspects import AspectsCmd
    aspects = AspectsCmd(connection_timeout=20, connection_interval=0.2, inactivity_timeout=30,
                         inactivity_interval=0.01, completion_timeout=60)
    options = {"host": LOOPBACK, "port": server.port, "username": TEST_USERNAME, "password": TEST_PASSWORD,
               "known_hosts_path": server.known_hosts_path, "backend": backend, "default_timeout": 60,
               "aspects": aspects}
    options.update(config)
    rtnval = MacosSshCommandRunner(MacosSshRunnerConfig(**options))
    return rtnval


def test_end_to_end_secrets_bytes_cwd_env_and_status_on_both_backends():
    _require_posix_tools()
    secrets = ["pa ss'\"$x`y`\n\n", "", "ünï", "-n"]
    payload = b"\x00\xff\r\nbin"
    for backend in SSH_BACKENDS:
        with private_home():
            with RunnerTestServer() as server:
                workdir = os.path.join(server.workdir, "sub dir")
                os.mkdir(workdir)
                runner = _e2e_runner(server, backend)
                args = [sys.executable, "-c", PROGRAM, SecretArg(secrets[0]), "plain", SecretArg(secrets[1]),
                        SecretArg(secrets[2]), SecretArg(secrets[3])]
                result = runner.run(args, stdin=payload, cwd=workdir, env={"CCAI_P3": "v 'x'"},
                                    capture_bytes=True)
                exec_commands = list(server.exec_commands)
            testbase.assert_equal(server.leftover_threads, [], backend)

        context = "%s: %r" % (backend, result)
        lines = result.stdout.splitlines()
        testbase.assert_equal(result.exit_code, 3, context)
        testbase.assert_equal(lines[0], repr([secrets[0], "plain", secrets[1], secrets[2], secrets[3]]), context)
        testbase.assert_equal(lines[1], repr(payload), context)
        testbase.assert_equal(os.path.realpath(lines[2]), os.path.realpath(workdir), context)
        testbase.assert_equal(lines[3], repr("v 'x'"), context)
        testbase.assert_equal(result.stdout_bytes, result.stdout.encode("utf-8"), context)
        for secret in (secrets[0], secrets[2]):
            testbase.assert_true(all(secret not in command for command in exec_commands), context)
        testbase.assert_equal(runner.get_metrics().success_count, 0)
        testbase.assert_equal(runner.get_metrics().failure_count, 1)
    return


def test_end_to_end_raw_output_text_stdin_and_success_on_both_backends():
    _require_posix_tools()
    program = "import sys; d = sys.stdin.buffer.read(); sys.stdout.buffer.write(b'\\xff\\x00' + d)"
    for backend in SSH_BACKENDS:
        with private_home():
            with RunnerTestServer() as server:
                runner = _e2e_runner(server, backend)
                result = runner.run([sys.executable, "-c", program], stdin="lïne\n", capture_bytes=True)
                empty = runner.run([sys.executable, "-c", program], capture_bytes=True)
            testbase.assert_equal(server.leftover_threads, [], backend)
        testbase.assert_equal(result.exit_code, 0, backend)
        testbase.assert_equal(result.stdout_bytes, b"\xff\x00" + "lïne\n".encode("utf-8"), backend)
        testbase.assert_equal(empty.stdout_bytes, b"\xff\x00", backend)
        testbase.assert_equal(runner.get_metrics().success_count, 2, backend)
    return


def test_end_to_end_wrong_password_is_an_auth_error_on_both_backends():
    _require_posix_tools()
    for backend in SSH_BACKENDS:
        with private_home():
            with RunnerTestServer() as server:
                runner = _e2e_runner(server, backend, password="wrong-password")
                result = runner.run(["true"])
            testbase.assert_equal(server.leftover_threads, [], backend)
        testbase.assert_equal(result.exit_code, -1, backend)
        testbase.assert_true("wrong-password" not in result.stderr, backend)
        testbase.assert_equal(runner.get_metrics().last_error_type, MacosSshErrorType.AUTH_ERROR,
                              "%s: %s" % (backend, runner.get_metrics().last_error))
    return


def test_end_to_end_unknown_host_key_is_refused_on_both_backends():
    """
        Without the server's key in known_hosts the connection is refused (the
        secure default): a HOST_KEY_ERROR, and nothing runs.
    """
    _require_posix_tools()
    for backend in SSH_BACKENDS:
        with private_home() as home:
            empty_known_hosts = os.path.join(home, "known_hosts_empty")
            open(empty_known_hosts, "w").close()
            with RunnerTestServer() as server:
                runner = _e2e_runner(server, backend, known_hosts_path=empty_known_hosts)
                result = runner.run(["true"])
                exec_commands = list(server.exec_commands)
            testbase.assert_equal(server.leftover_threads, [], backend)
        testbase.assert_equal(result.exit_code, -1, backend)
        testbase.assert_equal(exec_commands, [], backend)
        testbase.assert_equal(runner.get_metrics().last_error_type, MacosSshErrorType.HOST_KEY_ERROR,
                              "%s: %s" % (backend, runner.get_metrics().last_error))
    return


def test_end_to_end_elevation_runs_through_sudo_n():
    """
        ``elevated=True`` runs ``sudo -n --preserve-env``: as root with the variable kept
        where sudo needs no password (the GitHub runners), otherwise a sudo
        failure (sudo -n never prompts).
    """
    _require_posix_tools()
    if shutil.which("sudo") is None:
        raise SkipError("The elevation check needs sudo.")
    passwordless = subprocess.run(["sudo", "-n", "true"], capture_output=True).returncode == 0
    program = "import os; print(os.geteuid()); print(os.environ.get('CCAI_P3'))"
    with private_home():
        with RunnerTestServer() as server:
            runner = _e2e_runner(server, "native", sudo_path=shutil.which("sudo"))
            result = runner.run([sys.executable, "-c", program], elevated=True, env={"CCAI_P3": "kept"})
        testbase.assert_equal(server.leftover_threads, [])
    if passwordless:
        testbase.assert_equal(result.exit_code, 0, repr(result))
        testbase.assert_equal(result.stdout.split(), ["0", "kept"])
    else:
        testbase.assert_true(result.exit_code != 0, repr(result))
        testbase.assert_true("sudo" in result.stderr.lower() or "password" in result.stderr.lower(),
                             repr(result))
    return


def _installed_paramiko():
    """
        :returns: The paramiko module when it is installed (interop 1.x
                  brings it), otherwise None (interop 2.0 removed it).
    """
    import importlib
    import importlib.util

    rtnval = None
    if importlib.util.find_spec("paramiko") is not None:
        rtnval = importlib.import_module("paramiko")
    return rtnval


# ----------------------------------------------------------------------
# Streaming output (stream_output=True, interop 2.1.0)
# ----------------------------------------------------------------------
class _ChunkingAgent(_FakeSshAgent):
    """
        Passes ``out_chunks`` / ``err_chunks`` to the run_cmd callbacks it is
        given, then returns their concatenation (or raises ``raise_on_run``).
    """

    def __init__(self, out_chunks=(), err_chunks=(), raise_on_run=None):
        super().__init__(raise_on_run=raise_on_run)
        self.out_chunks = list(out_chunks)
        self.err_chunks = list(err_chunks)

    def run_cmd(self, command, **kwargs):
        self.calls.append(dict(kwargs, command=command))
        for name, chunks in (("on_output", self.out_chunks), ("on_error", self.err_chunks)):
            if name in kwargs:
                for chunk in chunks:
                    kwargs[name](chunk)
        if self.raise_on_run is not None:
            raise self.raise_on_run
        return (0, "".join(self.out_chunks), "".join(self.err_chunks))


class _CallbackStop(Exception):
    pass


def test_stream_output_passes_the_chunks_while_the_command_runs():
    agent = _ChunkingAgent(out_chunks=["one ", "two\n"], err_chunks=["warn\n"])
    out, err = [], []
    result = _runner(agent).run(["prog"], on_output=out.append, on_error=err.append, stream_output=True)
    testbase.assert_equal(out, ["one ", "two\n"])
    testbase.assert_equal(err, ["warn\n"])
    testbase.assert_equal((result.exit_code, result.stdout, result.stderr), (0, "one two\n", "warn\n"))
    return


def test_without_stream_output_the_callbacks_get_the_output_once():
    agent = _ChunkingAgent(out_chunks=["one ", "two\n"], err_chunks=["warn\n"])
    out, err = [], []
    _runner(agent).run(["prog"], on_output=out.append, on_error=err.append)
    testbase.assert_false("on_output" in agent.calls[0] or "on_error" in agent.calls[0], repr(agent.calls))
    testbase.assert_equal((out, err), (["one two\n"], ["warn\n"]))
    return


def test_a_failing_stream_callback_propagates_and_a_transport_failure_is_a_result():
    def on_output(text):
        raise _CallbackStop(text)

    raised = None
    try:
        _runner(_ChunkingAgent(out_chunks=["x"])).run(["prog"], on_output=on_output, stream_output=True)
    except _CallbackStop as xcpt:
        raised = xcpt
    testbase.assert_true(raised is not None, "the callback's exception was turned into a result")

    out = []
    agent = _ChunkingAgent(out_chunks=["partial"], raise_on_run=RuntimeError("connection reset"))
    result = _runner(agent).run(["prog"], on_output=out.append, stream_output=True)
    testbase.assert_equal(result.exit_code, -1)
    testbase.assert_equal(out, ["partial"])
    return


def test_end_to_end_stream_output_arrives_before_the_command_finishes_on_both_backends():
    """
        The program prints a line, then waits until the callback has created
        a marker file: it only prints 'second' when the first line reached
        the callback while it was running.
    """
    _require_posix_tools()
    import tempfile
    program = (
        "import os, sys, time\n"
        "marker = sys.argv[1]\n"
        "print('first', flush=True)\n"
        "end = time.monotonic() + 30\n"
        "while not os.path.exists(marker) and time.monotonic() < end:\n"
        "    time.sleep(0.02)\n"
        "print('second' if os.path.exists(marker) else 'not-streamed', flush=True)\n"
    )
    for backend in SSH_BACKENDS:
        with private_home():
            with RunnerTestServer() as server:
                marker = os.path.join(tempfile.mkdtemp(dir=server.workdir), "marker")
                chunks = []

                def on_output(text, marker=marker, chunks=chunks):
                    chunks.append(text)
                    if not os.path.exists(marker):
                        with open(marker, "w") as marker_file:
                            marker_file.write("x")
                    return

                runner = _e2e_runner(server, backend)
                result = runner.run([sys.executable, "-c", program, marker], on_output=on_output,
                                    stream_output=True)
            testbase.assert_equal(server.leftover_threads, [], backend)
        context = "%s: %r %r" % (backend, result, chunks)
        testbase.assert_equal(result.exit_code, 0, context)
        testbase.assert_equal(result.stdout.splitlines(), ["first", "second"], context)
        testbase.assert_equal("".join(chunks), result.stdout, context)
    return

"""
    Local command runner for macOS.

    :class:`MacosLocalCommandRunner` implements
    :class:`ccai.interfaces.icommandrunner.ICommandRunner` using
    Python's :mod:`subprocess` module.  Elevation is provided by
    prepending ``sudo -n`` (and ``--preserve-env=<names>`` when an explicit env is supplied)
    to the argv vector before dispatch, matching the macOS sysman
    contract.  macOS does not have a separate "elevated" UAC concept
    like Windows; ``sudo`` is sufficient.

    The runner supports the standard aspect-composition hooks
    (``add_aspect`` / ``remove_aspect``) and tracks per-instance
    reliability metrics for parity with
    :class:`MacosSshCommandRunner`.

    Declared capabilities (foundations 1.4.0, see
    :attr:`MacosLocalCommandRunner.capabilities`):

    * ``private_stdin``: ``stdin`` goes to the child through a pipe.
      It is never put on argv, in the execution context, in a result,
      a persistence record or an error message.
    * ``binary_stdin``: ``stdin`` may be ``bytes``; with
      ``capture_bytes=True`` the raw stdout is returned in
      :attr:`MacosRunResult.stdout_bytes`.
    * ``streaming_output``: with ``stream_output=True`` the child's
      pipes are read by one thread each and ``on_output`` /
      ``on_error`` get every chunk as it arrives.  The timeout still
      kills the child and the reader threads are joined.
    * ``secret_args``: the runner writes no log lines of its own; the
      persistence aspect redacts
      :class:`ccai.interfaces.icommandrunner.SecretArg` elements and a
      missing-executable message masks them.

    A plain call (``str`` or no ``stdin``, neither new keyword) takes
    the original :func:`subprocess.run` text path unchanged.
"""

import codecs
import errno
import io
import locale
import os
import subprocess
import threading
import time

from dataclasses import dataclass
from typing import IO, TYPE_CHECKING, Callable, Optional, Union

from ccai.interfaces.icommandrunner import (
    DEFAULT_REDACTION_PLACEHOLDER,
    RunnerCapabilities,
    SecretArg,
)

from ccai.sysman.macos.runners.models import (
    MacosExecutionContext,
    MacosRunResult,
    MacosSshReliabilityMetrics,
)


if TYPE_CHECKING:
    from ccai.sysman.macos.runners.aspects.base import IMacosExecutionAspect


__all__ = [
    "MacosLocalCommandRunner",
    "MacosLocalRunnerConfig",
]


# Everything this runner delivers on every platform it runs on
# (macOS in production; the tests also run it on Linux and Windows).
_LOCAL_CAPABILITIES = RunnerCapabilities(
    private_stdin=True,
    binary_stdin=True,
    streaming_output=True,
    secret_args=True,
)

# Largest chunk one ``read1`` call returns on the streaming path.
_STREAM_CHUNK_SIZE = 65536

# After the child has ended (normally or killed at the timeout), how
# long to wait for a reader thread to see end-of-file.  A grandchild
# that inherited the pipe can keep it open; the run then returns with
# what was captured instead of hanging.
_READER_JOIN_GRACE_SECONDS = 5.0

_TIMEOUT_MESSAGE = "Command timed out"

@dataclass
class MacosLocalRunnerConfig:
    """
        Configuration for :class:`MacosLocalCommandRunner`.

        :param dry_run: When True, no subprocess is spawned and a
                        synthetic success result is returned.
        :param sudo_path: Path to the sudo binary used for elevation.
        :param merge_env_with_process: When True (the default), an
                                       explicit ``env`` is merged with
                                       :data:`os.environ`.  When False,
                                       ``env`` replaces the process
                                       env entirely (the standard
                                       :func:`subprocess.run` semantic).
    """

    dry_run: bool = False
    sudo_path: str = "/usr/bin/sudo"
    merge_env_with_process: bool = True


class MacosLocalCommandRunner:
    """
        ``ICommandRunner`` implementation that runs commands locally
        via :func:`subprocess.run`.
    """

    def __init__(
        self,
        config: Optional[MacosLocalRunnerConfig] = None,
    ) -> None:
        """
            :param config: Runner configuration.  Defaults are used
                           when ``None`` is supplied.
        """
        if config is None:
            config = MacosLocalRunnerConfig()

        self._config: MacosLocalRunnerConfig = config
        self._aspects: list["IMacosExecutionAspect"] = []
        self._metrics: MacosSshReliabilityMetrics = MacosSshReliabilityMetrics()
        return

    @property
    def capabilities(self) -> RunnerCapabilities:
        """
            The optional runner features this runner delivers:
            ``private_stdin``, ``binary_stdin``, ``streaming_output``
            and ``secret_args`` (see the module docstring).
        """
        return _LOCAL_CAPABILITIES

    @property
    def config(self) -> MacosLocalRunnerConfig:
        """
            The active :class:`MacosLocalRunnerConfig`.
        """
        return self._config

    @property
    def aspects(self) -> list["IMacosExecutionAspect"]:
        """
            Snapshot of registered aspects in registration order.
        """
        rtnval = list(self._aspects)
        return rtnval

    def add_aspect(self, aspect: "IMacosExecutionAspect") -> None:
        """
            Register an aspect to participate in subsequent executions.
        """
        self._aspects.append(aspect)
        return

    def remove_aspect(self, aspect: "IMacosExecutionAspect") -> None:
        """
            Unregister a previously registered aspect.  Silent when
            the aspect was not registered.
        """
        if aspect in self._aspects:
            self._aspects.remove(aspect)
        return

    def get_metrics(self) -> Optional[MacosSshReliabilityMetrics]:
        """
            Return the accumulated execution metrics for this runner.
        """
        return self._metrics

    def reset_metrics(self) -> None:
        """
            Reset all execution counters.
        """
        self._metrics = MacosSshReliabilityMetrics()
        return

    def run(
        self,
        args: list[str],
        *,
        elevated: bool = False,
        cwd: Optional[str] = None,
        env: Optional[dict[str, str]] = None,
        stdin: Optional[Union[str, bytes]] = None,
        timeout: Optional[float] = None,
        on_output: Optional[Callable[[str], None]] = None,
        on_error: Optional[Callable[[str], None]] = None,
        capture_output: bool = True,
        capture_bytes: bool = False,
        stream_output: bool = False,
    ) -> MacosRunResult:
        """
            Execute a single command locally.

            :param args: Argument vector for the command.  Elements may
                         be :class:`ccai.interfaces.icommandrunner.SecretArg`;
                         the child receives the real value.
            :param elevated: When True, prepend ``sudo -n`` to the argv
                             (and ``--preserve-env=<names>`` when ``env`` is supplied).
            :param cwd: Working directory for the command.
            :param env: Environment overrides.  Behaviour controlled by
                        :attr:`MacosLocalRunnerConfig.merge_env_with_process`.
            :param stdin: Optional stdin payload, written to the
                          child's standard input through a pipe.
                          ``bytes`` are sent unchanged; ``str`` is
                          encoded with the locale encoding (as
                          :func:`subprocess.run` does in text mode).
            :param timeout: Timeout in seconds; ``None`` means no
                            timeout.
            :param on_output: Callback invoked with the captured stdout
                              (once, after completion, unless
                              ``stream_output`` is True).
            :param on_error: Callback invoked with the captured stderr
                             (once, after completion, unless
                             ``stream_output`` is True).
            :param capture_output: When False, stdout/stderr are
                                   inherited from the parent process and
                                   the callbacks receive nothing.
            :param capture_bytes: When True (and ``capture_output`` is
                                  True), :attr:`MacosRunResult.stdout_bytes`
                                  holds the raw stdout.  ``stdout`` still
                                  holds the decoded text.
            :param stream_output: When True, ``on_output`` / ``on_error``
                                  are called with each chunk as it
                                  arrives (from a reader thread) and not
                                  again at completion.  The result still
                                  holds the complete output.

            :returns: A :class:`MacosRunResult`.
        """
        context = MacosExecutionContext(
            args=list(args),
            elevated=elevated,
            cwd=cwd,
            env=env,
            timeout=timeout,
            transport="local",
            dry_run=self._config.dry_run,
        )

        self._apply_before_aspects(context=context)

        if context.dry_run is True:
            dry_stdout_bytes: Optional[bytes] = None
            if capture_bytes is True and capture_output is True:
                dry_stdout_bytes = b""
            dry_result = MacosRunResult(
                exit_code=0,
                stdout="",
                stderr="",
                command=list(context.args),
                dry_run=True,
                transport="local",
                stdout_bytes=dry_stdout_bytes,
            )
            final_dry = self._apply_after_aspects(context=context, result=dry_result)
            return final_dry

        invocation_args = list(context.args)
        if context.elevated is True:
            sudo_prefix = [self._config.sudo_path, "-n"]
            if context.env is not None and len(context.env) > 0:
                # sudo resets the environment; --preserve-env=<names> keeps the
                # caller's variables.  sudo-rs (Ubuntu's sudo since 25.10)
                # ignores -E, so -E is not used (D69).
                sudo_prefix.append("--preserve-env={}".format(",".join(context.env.keys())))
            invocation_args = sudo_prefix + invocation_args

        invocation_env = self._compose_env(env=context.env)

        start_monotonic = time.monotonic()
        if stream_output is True:
            invocation_result = self._invoke_streaming(
                args=invocation_args,
                cwd=context.cwd,
                env=invocation_env,
                timeout=context.timeout,
                capture_output=capture_output,
                capture_bytes=capture_bytes,
                on_output=on_output,
                on_error=on_error,
                stdin=stdin,
            )
        elif capture_bytes is True or isinstance(stdin, bytes):
            invocation_result = self._invoke_binary(
                args=invocation_args,
                cwd=context.cwd,
                env=invocation_env,
                timeout=context.timeout,
                capture_output=capture_output,
                capture_bytes=capture_bytes,
                on_output=on_output,
                on_error=on_error,
                stdin=stdin,
            )
        else:
            invocation_result = self._invoke_subprocess(
                args=invocation_args,
                cwd=context.cwd,
                env=invocation_env,
                timeout=context.timeout,
                capture_output=capture_output,
                on_output=on_output,
                on_error=on_error,
                stdin=stdin,
            )
        end_monotonic = time.monotonic()

        invocation_result.duration_ms = (end_monotonic - start_monotonic) * 1000.0
        self._update_metrics(result=invocation_result)
        final_result = self._apply_after_aspects(
            context=context,
            result=invocation_result,
        )
        return final_result

    def _compose_env(
        self,
        *,
        env: Optional[dict[str, str]],
    ) -> Optional[dict[str, str]]:
        """
            Compose the environment dict that will be handed to
            :func:`subprocess.run`.

            :param env: Caller-supplied env overrides.

            :returns: ``None`` when ``env`` is ``None`` (subprocess
                      inherits the parent env), or a dict assembled per
                      the runner's merge policy.
        """
        if env is None:
            return None

        if self._config.merge_env_with_process is True:
            merged_env = dict(os.environ)
            merged_env.update(env)
            return merged_env

        replacement_env = dict(env)
        return replacement_env

    def _update_metrics(self, *, result: MacosRunResult) -> None:
        """
            Update the cumulative metrics based on a single subprocess
            invocation outcome.
        """
        if result.exit_code == 0 and result.timed_out is False:
            self._metrics.success_count = self._metrics.success_count + 1
        else:
            self._metrics.failure_count = self._metrics.failure_count + 1

        if result.timed_out is True:
            self._metrics.timeout_count = self._metrics.timeout_count + 1

        if len(result.stderr) > 0 and result.exit_code != 0:
            self._metrics.last_error = result.stderr

        if result.duration_ms is not None:
            self._metrics.total_duration_ms = (
                self._metrics.total_duration_ms + result.duration_ms
            )
            if self._metrics.min_duration_ms is None:
                self._metrics.min_duration_ms = result.duration_ms
            elif result.duration_ms < self._metrics.min_duration_ms:
                self._metrics.min_duration_ms = result.duration_ms
            if self._metrics.max_duration_ms is None:
                self._metrics.max_duration_ms = result.duration_ms
            elif result.duration_ms > self._metrics.max_duration_ms:
                self._metrics.max_duration_ms = result.duration_ms
            total_count = self._metrics.success_count + self._metrics.failure_count
            if total_count > 0:
                self._metrics.avg_duration_ms = (
                    self._metrics.total_duration_ms / total_count
                )
        return

    def _apply_before_aspects(
        self,
        *,
        context: MacosExecutionContext,
    ) -> None:
        """
            Invoke ``before_execute`` on every enabled aspect in
            registration order.
        """
        for aspect in self._aspects:
            if aspect.enabled is True:
                aspect.before_execute(context)
        return

    def _apply_after_aspects(
        self,
        *,
        context: MacosExecutionContext,
        result: MacosRunResult,
    ) -> MacosRunResult:
        """
            Invoke ``after_execute`` on every enabled aspect in
            reverse registration order, threading the result through
            each.
        """
        current = result
        for aspect in reversed(self._aspects):
            if aspect.enabled is True:
                current = aspect.after_execute(context, current)
        return current

    def _invoke_subprocess(
        self,
        *,
        args: list[str],
        cwd: Optional[str],
        env: Optional[dict[str, str]],
        timeout: Optional[float],
        capture_output: bool,
        on_output: Optional[Callable[[str], None]],
        on_error: Optional[Callable[[str], None]],
        stdin: Optional[str],
    ) -> MacosRunResult:
        """
            Invoke :func:`subprocess.run` and map the outcome to a
            :class:`MacosRunResult`.
        """
        try:
            proc = subprocess.run(
                args,
                cwd=cwd,
                env=env,
                timeout=timeout,
                capture_output=capture_output,
                text=True,
                input=stdin,
            )
        except subprocess.TimeoutExpired as te:
            partial_stdout: str = ""
            partial_stderr: str = "Command timed out"
            if te.stdout is not None:
                if isinstance(te.stdout, bytes):
                    partial_stdout = te.stdout.decode(errors="replace")
                else:
                    partial_stdout = te.stdout
            if te.stderr is not None:
                if isinstance(te.stderr, bytes):
                    partial_stderr = te.stderr.decode(errors="replace")
                else:
                    partial_stderr = te.stderr

            timeout_result = MacosRunResult(
                exit_code=-1,
                stdout=partial_stdout,
                stderr=partial_stderr,
                command=list(args),
                timed_out=True,
                transport="local",
            )
            return timeout_result
        except FileNotFoundError as fnf:
            missing_result = _missing_executable_result(fnf=fnf, args=args)
            return missing_result

        stdout_text = ""
        stderr_text = ""
        if proc.stdout is not None:
            stdout_text = proc.stdout
        if proc.stderr is not None:
            stderr_text = proc.stderr

        if on_output is not None and len(stdout_text) > 0:
            on_output(stdout_text)
        if on_error is not None and len(stderr_text) > 0:
            on_error(stderr_text)

        subprocess_result = MacosRunResult(
            exit_code=proc.returncode,
            stdout=stdout_text,
            stderr=stderr_text,
            command=list(args),
            transport="local",
        )
        return subprocess_result

    def _invoke_binary(
        self,
        *,
        args: list[str],
        cwd: Optional[str],
        env: Optional[dict[str, str]],
        timeout: Optional[float],
        capture_output: bool,
        capture_bytes: bool,
        on_output: Optional[Callable[[str], None]],
        on_error: Optional[Callable[[str], None]],
        stdin: Optional[Union[str, bytes]],
    ) -> MacosRunResult:
        """
            Invoke :func:`subprocess.run` in binary mode (``bytes``
            stdin and/or ``capture_bytes``) and map the outcome to a
            :class:`MacosRunResult`.  The callbacks are called once,
            after completion, as on the text path.
        """
        try:
            proc = subprocess.run(
                args,
                cwd=cwd,
                env=env,
                timeout=timeout,
                capture_output=capture_output,
                input=_encode_stdin(stdin=stdin),
            )
        except subprocess.TimeoutExpired as te:
            timeout_result = _build_result(
                args=args,
                exit_code=-1,
                stdout_raw=te.stdout,
                stderr_raw=te.stderr,
                capture_bytes=capture_bytes,
                timed_out=True,
            )
            return timeout_result
        except FileNotFoundError as fnf:
            missing_result = _missing_executable_result(fnf=fnf, args=args)
            return missing_result

        binary_result = _build_result(
            args=args,
            exit_code=proc.returncode,
            stdout_raw=proc.stdout,
            stderr_raw=proc.stderr,
            capture_bytes=capture_bytes,
            timed_out=False,
        )

        if on_output is not None and len(binary_result.stdout) > 0:
            on_output(binary_result.stdout)
        if on_error is not None and len(binary_result.stderr) > 0:
            on_error(binary_result.stderr)

        return binary_result

    def _invoke_streaming(
        self,
        *,
        args: list[str],
        cwd: Optional[str],
        env: Optional[dict[str, str]],
        timeout: Optional[float],
        capture_output: bool,
        capture_bytes: bool,
        on_output: Optional[Callable[[str], None]],
        on_error: Optional[Callable[[str], None]],
        stdin: Optional[Union[str, bytes]],
    ) -> MacosRunResult:
        """
            Run the command with :class:`subprocess.Popen`, read stdout
            and stderr on one thread each and hand every decoded chunk
            to ``on_output`` / ``on_error`` as it arrives.

            The child is killed at ``timeout`` exactly as
            :func:`subprocess.run` does, then the reader threads are
            joined.  An exception raised by a callback stops further
            callback calls, the output is still drained so the child
            is not blocked, and the same exception is re-raised here
            once the child has ended.
        """
        stdin_payload = _encode_stdin(stdin=stdin)

        stdin_pipe = None
        if stdin_payload is not None:
            stdin_pipe = subprocess.PIPE
        output_pipe = None
        if capture_output is True:
            output_pipe = subprocess.PIPE

        try:
            proc = subprocess.Popen(
                args,
                cwd=cwd,
                env=env,
                stdin=stdin_pipe,
                stdout=output_pipe,
                stderr=output_pipe,
            )
        except FileNotFoundError as fnf:
            missing_result = _missing_executable_result(fnf=fnf, args=args)
            return missing_result

        failures: list[BaseException] = []
        stop_callbacks = threading.Event()
        stdout_chunks: list[bytes] = []
        stderr_chunks: list[bytes] = []
        workers: list[threading.Thread] = []

        if proc.stdin is not None:
            workers.append(_start_worker(
                name="macos-local-stdin",
                target=_feed_stdin,
                kwargs={"pipe": proc.stdin, "payload": stdin_payload},
                failures=failures,
            ))
        if proc.stdout is not None:
            workers.append(_start_worker(
                name="macos-local-stdout",
                target=_pump_output,
                kwargs={
                    "pipe": proc.stdout,
                    "chunks": stdout_chunks,
                    "callback": on_output,
                    "stop_callbacks": stop_callbacks,
                },
                failures=failures,
            ))
        if proc.stderr is not None:
            workers.append(_start_worker(
                name="macos-local-stderr",
                target=_pump_output,
                kwargs={
                    "pipe": proc.stderr,
                    "chunks": stderr_chunks,
                    "callback": on_error,
                    "stop_callbacks": stop_callbacks,
                },
                failures=failures,
            ))

        timed_out = False
        try:
            proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            timed_out = True
            proc.kill()
            proc.wait()

        join_bound: Optional[float] = None
        if timed_out is True or timeout is not None:
            join_bound = _READER_JOIN_GRACE_SECONDS
        for worker in workers:
            worker.join(join_bound)

        # A reader still blocked (a grandchild holds the pipe) must not
        # call back into the caller after run() has returned.
        stop_callbacks.set()

        if len(failures) > 0:
            raise failures[0]

        stdout_raw: Optional[bytes] = None
        stderr_raw: Optional[bytes] = None
        if capture_output is True:
            stdout_raw = b"".join(list(stdout_chunks))
            stderr_raw = b"".join(list(stderr_chunks))

        exit_code: Optional[int] = proc.returncode
        if timed_out is True:
            exit_code = -1

        streaming_result = _build_result(
            args=args,
            exit_code=exit_code,
            stdout_raw=stdout_raw,
            stderr_raw=stderr_raw,
            capture_bytes=capture_bytes,
            timed_out=timed_out,
        )
        return streaming_result


def _output_encoding() -> str:
    """
        The encoding :func:`subprocess.run` uses for ``text=True``
        output when no encoding is given (the locale encoding, or
        UTF-8 in Python's UTF-8 mode).
    """
    rtnval = locale.getpreferredencoding(False)
    return rtnval


def _decode_output(*, data: bytes) -> str:
    """
        Decode captured output the way :func:`subprocess.run` does in
        text mode: locale encoding, then universal newlines.  Bytes
        that do not decode become U+FFFD instead of raising, because
        the binary paths exist for output that may not be text.
    """
    text = data.decode(_output_encoding(), errors="replace")
    rtnval = text.replace("\r\n", "\n").replace("\r", "\n")
    return rtnval


def _encode_stdin(*, stdin: Optional[Union[str, bytes]]) -> Optional[bytes]:
    """
        Turn a ``stdin`` payload into the bytes written to the child.
        ``bytes`` are passed unchanged; ``str`` is encoded with the
        locale encoding, as :func:`subprocess.run` does in text mode.
    """
    if stdin is None:
        return None
    if isinstance(stdin, bytes):
        return stdin
    rtnval = stdin.encode(_output_encoding())
    return rtnval


def _build_result(
    *,
    args: list[str],
    exit_code: Optional[int],
    stdout_raw: Optional[bytes],
    stderr_raw: Optional[bytes],
    capture_bytes: bool,
    timed_out: bool,
) -> MacosRunResult:
    """
        Build a :class:`MacosRunResult` from raw captured output.
        ``None`` output means it was not captured.
    """
    stdout_text = ""
    if stdout_raw is not None:
        stdout_text = _decode_output(data=stdout_raw)

    stderr_text = ""
    if stderr_raw is not None:
        stderr_text = _decode_output(data=stderr_raw)
    if timed_out is True and len(stderr_text) == 0:
        stderr_text = _TIMEOUT_MESSAGE

    stdout_bytes: Optional[bytes] = None
    if capture_bytes is True and stdout_raw is not None:
        stdout_bytes = stdout_raw

    rtnval = MacosRunResult(
        exit_code=exit_code,
        stdout=stdout_text,
        stderr=stderr_text,
        command=list(args),
        timed_out=timed_out,
        transport="local",
        stdout_bytes=stdout_bytes,
    )
    return rtnval


def _missing_executable_result(
    *,
    fnf: FileNotFoundError,
    args: list[str],
) -> MacosRunResult:
    """
        Map a missing executable to the exit-127 result.  The message
        is ``str(fnf)`` with every
        :class:`ccai.interfaces.icommandrunner.SecretArg` value masked.
    """
    message = str(fnf)
    for arg in args:
        if isinstance(arg, SecretArg) and len(arg) > 0:
            message = message.replace(str(arg), DEFAULT_REDACTION_PLACEHOLDER)

    rtnval = MacosRunResult(
        exit_code=127,
        stdout="",
        stderr=message,
        command=list(args),
        transport="local",
    )
    return rtnval


def _start_worker(
    *,
    name: str,
    target: Callable[..., None],
    kwargs: dict,
    failures: list[BaseException],
) -> threading.Thread:
    """
        Start a daemon thread running ``target(**kwargs)``.  Whatever
        it raises is appended to ``failures`` so the calling thread can
        re-raise it unchanged (an exception in a thread is otherwise
        only printed).
    """

    def _guarded() -> None:
        try:
            target(**kwargs)
        except BaseException as ex:
            failures.append(ex)
        return

    worker = threading.Thread(target=_guarded, name=name, daemon=True)
    worker.start()
    return worker


def _feed_stdin(*, pipe: IO[bytes], payload: bytes) -> None:
    """
        Write ``payload`` to the child's stdin and close it.  A child
        that exits without reading all of it is not an error, the same
        as in :meth:`subprocess.Popen.communicate`.
    """
    try:
        if len(payload) > 0:
            pipe.write(payload)
    except BrokenPipeError:
        pass
    except OSError as ose:
        # Windows reports a closed pipe as EINVAL.
        if ose.errno != errno.EINVAL:
            raise

    try:
        pipe.close()
    except BrokenPipeError:
        pass
    except OSError as ose:
        if ose.errno != errno.EINVAL:
            raise
    return


def _pump_output(
    *,
    pipe: IO[bytes],
    chunks: list[bytes],
    callback: Optional[Callable[[str], None]],
    stop_callbacks: threading.Event,
) -> None:
    """
        Read ``pipe`` until end-of-file, keeping every raw chunk in
        ``chunks`` and handing the decoded text of each to
        ``callback``.  The incremental decoder never splits a
        multi-byte character or a ``\\r\\n`` pair across two calls.
        After a callback raised, the pipe is still drained but no
        further calls are made.
    """
    decoder = io.IncrementalNewlineDecoder(
        codecs.getincrementaldecoder(_output_encoding())(errors="replace"),
        translate=True,
    )
    callback_error: Optional[BaseException] = None

    try:
        while True:
            data = pipe.read1(_STREAM_CHUNK_SIZE)
            final = len(data) == 0
            if not final:
                chunks.append(data)

            if callback is not None and callback_error is None:
                text = decoder.decode(data, final=final)
                if len(text) > 0 and not stop_callbacks.is_set():
                    try:
                        callback(text)
                    except BaseException as ex:
                        # Not handled here: kept so the pipe is still
                        # drained (the child must not block on a full
                        # pipe) and re-raised unchanged below, then
                        # again in the calling thread.
                        callback_error = ex

            if final:
                break
    finally:
        pipe.close()

    if callback_error is not None:
        raise callback_error
    return

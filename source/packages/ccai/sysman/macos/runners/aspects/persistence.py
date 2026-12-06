"""
    Persistence aspect that records every command execution to a
    JSON-line sink.  The sink is any object exposing a ``write(line)``
    method; the canonical implementation is a file opened in append
    mode, but tests can supply an in-memory list adapter.
"""

import json
import logging
import time
import uuid

from dataclasses import dataclass
from typing import Any, Optional

from ccai.interfaces.icommandrunner import redact_argv

from ccai.sysman.macos.runners.models import (
    MacosExecutionContext,
    MacosRunResult,
)


LOGGER = logging.getLogger(__name__)

_METADATA_ENTRY_ID_KEY = "macos_persistence.entry_id"
_METADATA_START_TIME_KEY = "macos_persistence.start_time"

_REDACTED = "<redacted>"

# Arguments whose FOLLOWING argv token is a secret (macOS sysadminctl,
# dsconfigad, diskutil and openssl spellings).  Compared in lower case.
# The record written to the sink must not carry these values even when
# the command itself has to receive them on argv.
_SECRET_VALUE_FLAGS = frozenset([
    "-password",
    "--password",
    "-newpassword",
    "-oldpassword",
    "-adminpassword",
    "-localpassword",
    "-passphrase",
    "-passin",
    "-passout",
])


def _redact_recorded_command(*, command: list) -> list:
    """
        Return a copy of ``command`` with every
        :class:`ccai.interfaces.icommandrunner.SecretArg` element and
        the value that follows any secret-bearing flag replaced by
        ``"<redacted>"``.  A ``SecretArg`` is a ``str``, so without the
        first step ``json.dumps`` would write its value.

        :param command: The argv that was executed.

        :returns: A new list; ``command`` is left intact.
    """
    rtnval: list = []
    redact_next = False
    for token in redact_argv(command, placeholder=_REDACTED):
        if redact_next:
            rtnval.append(_REDACTED)
            redact_next = False
            continue
        rtnval.append(token)
        if isinstance(token, str) and token.lower() in _SECRET_VALUE_FLAGS:
            redact_next = True
    return rtnval


@dataclass
class MacosPersistenceAspectConfig:
    """
        Configuration for :class:`MacosPersistenceAspect`.

        :param sink: Object exposing a ``write(line)`` method.  Each
                     completed execution produces one JSON line followed
                     by a newline character.
        :param log_environment: Whether to include the command env in
                                the recorded entry.  Defaults to
                                ``False`` to avoid leaking secrets.
        :param log_output: Whether to include captured stdout/stderr in
                           the recorded entry.
        :param fail_on_storage_error: When True, sink failures bubble.
                                      When False, failures are logged
                                      and execution continues.
    """

    sink: Any
    log_environment: bool = False
    log_output: bool = True
    fail_on_storage_error: bool = False


class MacosPersistenceAspect:
    """
        Execution aspect that writes a JSON-line record per command
        execution to a configured sink.
    """

    def __init__(self, config: MacosPersistenceAspectConfig) -> None:
        """
            :param config: Persistence configuration.
        """
        self._config: MacosPersistenceAspectConfig = config
        self._enabled: bool = True
        return

    @property
    def enabled(self) -> bool:
        """
            Whether the aspect is active.
        """
        return self._enabled

    @enabled.setter
    def enabled(self, value: bool) -> None:
        self._enabled = value
        return

    @property
    def config(self) -> MacosPersistenceAspectConfig:
        """
            The active :class:`MacosPersistenceAspectConfig`.
        """
        return self._config

    def before_execute(self, context: MacosExecutionContext) -> None:
        """
            Tag the context with an entry id and start timestamp so that
            ``after_execute`` can correlate the completion record.
        """
        entry_id = str(uuid.uuid4())
        start_time = time.time()
        context.metadata[_METADATA_ENTRY_ID_KEY] = entry_id
        context.metadata[_METADATA_START_TIME_KEY] = start_time
        return

    def after_execute(
        self,
        context: MacosExecutionContext,
        result: MacosRunResult,
    ) -> MacosRunResult:
        """
            Serialise the completed execution to the sink as a single
            JSON line.
        """
        entry_id = context.metadata.get(_METADATA_ENTRY_ID_KEY)
        if entry_id is None:
            LOGGER.warning("MacosPersistenceAspect: missing entry id; skipping write")
            return result

        start_time = context.metadata.get(_METADATA_START_TIME_KEY)
        end_time = time.time()

        logged_env: Optional[dict[str, str]] = None
        if self._config.log_environment is True and context.env is not None:
            logged_env = dict(context.env)

        if self._config.log_output is True:
            stdout_text = result.stdout
            stderr_text = result.stderr
        else:
            stdout_text = ""
            stderr_text = ""

        record = {
            "entry_id": entry_id,
            "command": _redact_recorded_command(command=result.command),
            "cwd": context.cwd,
            "env": logged_env,
            "transport": context.transport,
            "elevated": context.elevated,
            "dry_run": context.dry_run,
            "exit_code": result.exit_code,
            "stdout": stdout_text,
            "stderr": stderr_text,
            "duration_ms": result.duration_ms,
            "timestamp_start": start_time,
            "timestamp_end": end_time,
            "timed_out": result.timed_out,
            "retry_count": result.retry_count,
        }

        line = json.dumps(record, default=str)
        try:
            self._config.sink.write(line + "\n")
        except Exception as ex:
            if self._config.fail_on_storage_error is True:
                raise
            LOGGER.warning("MacosPersistenceAspect: sink write failed: %s", ex)

        return result

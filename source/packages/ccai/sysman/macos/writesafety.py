"""
    Shared guard for the macOS feature managers that rewrite
    configuration files through the injected :class:`ICommandRunner`.

    A verb that reads a file with ``cat``, edits the text and writes
    the whole file back with ``tee`` must know *why* a read failed.
    Only "the file does not exist" may be treated as an empty starting
    point; any other failure (permission denied, I/O error, a timed-out
    or broken transport) leaves the current content unknown, and
    writing a freshly rendered file over it would destroy whatever the
    file holds.  :func:`read_failure_means_missing` makes that
    distinction so every manager applies the same rule.
"""


__all__ = [
    "READ_FAILED_MESSAGE",
    "read_failure_means_missing",
]


# Message recorded on the ``FAILED`` result of a write verb that could
# not determine the current content of the file it was about to rewrite.
READ_FAILED_MESSAGE = (
    "could not read the current file content; nothing was written"
)

_FILE_ABSENT_MARKER = "no such file"


def read_failure_means_missing(*, run_result) -> bool:
    """
        Decide whether a failed ``cat`` means the file does not exist.

        ``cat`` reports a missing file as ``No such file or
        directory``.  A failure with any other diagnostic (permission
        denied, I/O error) or a timed-out / broken transport leaves the
        content unknown, and the caller must not treat it as an empty
        file.  A failure with no diagnostic at all is taken as
        "missing": that is what a runner that captures no stderr
        reports, and ``cat`` itself never fails silently.

        :param run_result: The ``RunResult`` of the failed read.

        :returns: True when the file can be treated as missing.
    """
    if getattr(run_result, "timed_out", False):
        rtnval = False
        return rtnval
    if run_result.exit_code is None:
        rtnval = False
        return rtnval

    stderr_text = (run_result.stderr or "").strip().lower()
    if len(stderr_text) == 0:
        rtnval = True
        return rtnval

    rtnval = _FILE_ABSENT_MARKER in stderr_text
    return rtnval

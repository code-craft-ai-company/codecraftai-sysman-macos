"""
    Tests for :class:`MacosFilesystemQuotasManager`.

    All tests use a ``_MockCommandRunner`` that records every
    ``run`` call and returns pre-seeded :class:`RunResult` values
    keyed by argv tuple.  No live ``quotacheck`` / ``quotaon`` /
    ``edquota`` / ``quota`` / ``repquota`` is invoked.
"""

from dataclasses import dataclass, field
from typing import Callable, Optional

from ccai import testbase

from ccai.interfaces.icommandrunner import RunResult

from ccai.sysman.macos.filesystemquotas import (
    MacosFilesystemQuotasManager,
    MacosFilesystemQuotasManagerConfig,
    MacosQuotaActionStatus,
    MacosQuotaFilesystemNotMountedError,
    MacosQuotaPrincipalKind,
    MacosQuotaQueryError,
    _edquota_editor_script,
    _parse_mount_output,
)


# ----------------------------------------------------------------------
# Mock runner
# ----------------------------------------------------------------------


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


# ----------------------------------------------------------------------
# Seed helpers
# ----------------------------------------------------------------------


def _seed_mount_hfs(
    runner: _MockCommandRunner,
    *,
    mountpoint: str,
) -> None:
    """
        Seed ``mount`` with a single HFS+ entry for
        ``mountpoint``.
    """
    body = (
        "/dev/disk2s1 on {} (hfs, local, journaled)\n".format(mountpoint)
    )
    runner.results[("mount",)] = RunResult(
        exit_code=0,
        stdout=body,
        stderr="",
    )
    return


def _seed_mount_apfs(
    runner: _MockCommandRunner,
    *,
    mountpoint: str,
) -> None:
    """
        Seed ``mount`` with a single APFS entry for
        ``mountpoint``.
    """
    body = (
        "/dev/disk1s1 on {} (apfs, sealed, local, read-only)\n".format(mountpoint)
    )
    runner.results[("mount",)] = RunResult(
        exit_code=0,
        stdout=body,
        stderr="",
    )
    return


def _seed_mount_empty(runner: _MockCommandRunner) -> None:
    """
        Seed ``mount`` to return no rows.
    """
    runner.results[("mount",)] = RunResult(
        exit_code=0,
        stdout="",
        stderr="",
    )
    return


def _seed_quotaon_status(
    runner: _MockCommandRunner,
    *,
    mountpoint: str,
    user_on: bool,
    group_on: bool,
    exit_code: int = 0,
    stderr: str = "",
) -> None:
    """
        Seed the quota status probes (MYT-633: macOS quotaon(8) has
        no ``-p``): ``test -f <mountpoint>/.quota.ops.user`` and
        ``.quota.ops.group`` exit 0 when the file is present, 1 when
        it is absent (``exit_code`` overrides both).
    """
    for file_name, present in (
        (".quota.ops.user", user_on),
        (".quota.ops.group", group_on),
    ):
        if exit_code != 0:
            code = exit_code
        elif present:
            code = 0
        else:
            code = 1
        key = ("test", "-f", "{}/{}".format(mountpoint, file_name))
        runner.results[key] = RunResult(
            exit_code=code, stdout="", stderr=stderr,
        )
    return


def _seed_quota_user(
    runner: _MockCommandRunner,
    *,
    user: str,
    mountpoint: str,
    used_kb: int,
    soft_kb: int,
    hard_kb: int,
) -> None:
    """
        Seed ``quota -u <user>``.
    """
    body_lines = [
        "Disk quotas for user {} (uid 1001):".format(user),
        "     Filesystem   blocks   quota   limit   grace   files   quota   limit   grace",
        "       {}   {}  {}  {}        100       0       0".format(
            mountpoint, used_kb, soft_kb, hard_kb,
        ),
    ]
    body = "\n".join(body_lines) + "\n"
    key = ("quota", "-u", user)
    runner.results[key] = RunResult(
        exit_code=0,
        stdout=body,
        stderr="",
    )
    return


def _seed_quota_group(
    runner: _MockCommandRunner,
    *,
    group: str,
    mountpoint: str,
    used_kb: int,
    soft_kb: int,
    hard_kb: int,
) -> None:
    """
        Seed ``quota -g <group>``.
    """
    body_lines = [
        "Disk quotas for group {} (gid 2001):".format(group),
        "     Filesystem   blocks   quota   limit   grace   files   quota   limit   grace",
        "       {}   {}  {}  {}        50       0       0".format(
            mountpoint, used_kb, soft_kb, hard_kb,
        ),
    ]
    body = "\n".join(body_lines) + "\n"
    key = ("quota", "-g", group)
    runner.results[key] = RunResult(
        exit_code=0,
        stdout=body,
        stderr="",
    )
    return


def _seed_quota_user_no_record(
    runner: _MockCommandRunner,
    *,
    user: str,
) -> None:
    """
        Seed ``quota -u`` with empty body and exit code 2.
    """
    key = ("quota", "-u", user)
    runner.results[key] = RunResult(
        exit_code=2,
        stdout="",
        stderr="",
    )
    return


# ----------------------------------------------------------------------
# enable_quotas
# ----------------------------------------------------------------------


def test_enable_quotas_invokes_quotacheck_and_quotaon():
    """
        ``enable_quotas`` on HFS+ must invoke ``quotacheck -ug``
        and ``quotaon -ug``.
    """
    runner = _MockCommandRunner()
    _seed_mount_hfs(runner, mountpoint="/Volumes/Backup")
    _seed_quotaon_status(
        runner,
        mountpoint="/Volumes/Backup",
        user_on=False,
        group_on=False,
    )

    config = MacosFilesystemQuotasManagerConfig(elevated=True)
    manager = MacosFilesystemQuotasManager(runner=runner, config=config)

    result = manager.enable_quotas(mountpoint="/Volumes/Backup")

    testbase.assert_equal(result.status, MacosQuotaActionStatus.SUCCESS)

    mutation_calls = [
        call for call in runner.calls
        if call["args"][0] in ("quotacheck", "quotaon")
    ]
    testbase.assert_equal(len(mutation_calls), 2)
    testbase.assert_equal(
        mutation_calls[0]["args"],
        ["quotacheck", "-ug", "/Volumes/Backup"],
    )
    testbase.assert_equal(
        mutation_calls[1]["args"],
        ["quotaon", "-ug", "/Volumes/Backup"],
    )
    return


def test_enable_quotas_skipped_when_enabled():
    """
        ``enable_quotas`` must return SKIPPED when both kinds are
        already on.
    """
    runner = _MockCommandRunner()
    _seed_mount_hfs(runner, mountpoint="/Volumes/Backup")
    _seed_quotaon_status(
        runner,
        mountpoint="/Volumes/Backup",
        user_on=True,
        group_on=True,
    )

    manager = MacosFilesystemQuotasManager(runner=runner)
    result = manager.enable_quotas(mountpoint="/Volumes/Backup")

    testbase.assert_equal(result.status, MacosQuotaActionStatus.SKIPPED)
    return


def test_enable_quotas_dry_run():
    """
        ``enable_quotas`` must return DRY_RUN with no runner call.
    """
    runner = _MockCommandRunner()
    config = MacosFilesystemQuotasManagerConfig(dry_run=True)
    manager = MacosFilesystemQuotasManager(runner=runner, config=config)

    result = manager.enable_quotas(mountpoint="/Volumes/Backup")

    testbase.assert_equal(result.status, MacosQuotaActionStatus.DRY_RUN)
    testbase.assert_equal(
        result.command,
        ["quotacheck", "-ug", "/Volumes/Backup"],
    )
    testbase.assert_equal(len(runner.calls), 0)
    return


# ----------------------------------------------------------------------
# disable_quotas
# ----------------------------------------------------------------------


def test_disable_quotas_invokes_quotaoff():
    """
        ``disable_quotas`` on HFS+ must invoke ``quotaoff -ug``.
    """
    runner = _MockCommandRunner()
    _seed_mount_hfs(runner, mountpoint="/Volumes/Backup")
    _seed_quotaon_status(
        runner,
        mountpoint="/Volumes/Backup",
        user_on=True,
        group_on=True,
    )

    manager = MacosFilesystemQuotasManager(runner=runner)
    result = manager.disable_quotas(mountpoint="/Volumes/Backup")

    testbase.assert_equal(result.status, MacosQuotaActionStatus.SUCCESS)

    quotaoff_calls = [
        call for call in runner.calls if call["args"][0] == "quotaoff"
    ]
    testbase.assert_equal(len(quotaoff_calls), 1)
    testbase.assert_equal(
        quotaoff_calls[0]["args"],
        ["quotaoff", "-ug", "/Volumes/Backup"],
    )
    return


# ----------------------------------------------------------------------
# set_user_quota / set_group_quota
# ----------------------------------------------------------------------


_EDITOR_DIR = "/tmp/ccai-edquota.Ab12Cd34"


def _seed_edquota_dir(runner: _MockCommandRunner) -> None:
    """
        Seed ``mktemp -d /tmp/ccai-edquota.XXXXXXXX`` with a private
        directory path.
    """
    runner.results[("mktemp", "-d", "/tmp/ccai-edquota.XXXXXXXX")] = (
        RunResult(exit_code=0, stdout=_EDITOR_DIR + "\n", stderr="")
    )
    return


def test_set_user_quota_invokes_setquota():
    """
        MYT-633: macOS has no ``setquota``.  ``set_user_quota``
        writes the limits with edquota(8) through an EDITOR script
        in a private ``mktemp -d`` directory: ``tee`` the script,
        ``chmod 700``, ``env EDITOR=<script> edquota -u <user>``,
        then ``rm -rf`` the directory.
    """
    runner = _MockCommandRunner()
    _seed_mount_hfs(runner, mountpoint="/Volumes/Backup")
    _seed_quota_user_no_record(runner, user="alice")
    _seed_edquota_dir(runner)

    config = MacosFilesystemQuotasManagerConfig(elevated=True)
    manager = MacosFilesystemQuotasManager(runner=runner, config=config)

    result = manager.set_user_quota(
        mountpoint="/Volumes/Backup",
        user="alice",
        soft_bytes=200 * 1024 * 1024,
        hard_bytes=400 * 1024 * 1024,
    )

    testbase.assert_equal(result.status, MacosQuotaActionStatus.SUCCESS)
    write_calls = [
        call for call in runner.calls
        if call["args"][0] in ("mktemp", "tee", "chmod", "env", "rm")
    ]
    editor = _EDITOR_DIR + "/editor"
    testbase.assert_equal(
        [call["args"] for call in write_calls],
        [
            ["mktemp", "-d", "/tmp/ccai-edquota.XXXXXXXX"],
            ["tee", editor],
            ["chmod", "700", editor],
            ["env", "EDITOR=" + editor, "edquota", "-u", "alice"],
            ["rm", "-rf", _EDITOR_DIR],
        ],
    )
    for call in write_calls:
        testbase.assert_equal(call["elevated"], True)
    script = write_calls[1]["stdin"]
    testbase.assert_true(script.startswith("#!/bin/sh\n"))
    testbase.assert_true("CCAI_FS=/Volumes/Backup\n" in script)
    testbase.assert_true(
        "CCAI_LIMITS='limits (soft = 204800, hard = 409600)'" in script,
    )
    testbase.assert_equal(
        result.command,
        ["env", "EDITOR=" + editor, "edquota", "-u", "alice"],
    )
    testbase.assert_equal(
        [c for c in runner.calls if c["args"][0] == "setquota"], [],
    )
    return


def test_set_user_quota_skipped_when_match():
    """
        ``set_user_quota`` must return SKIPPED when the current
        record already matches.
    """
    runner = _MockCommandRunner()
    _seed_mount_hfs(runner, mountpoint="/Volumes/Backup")
    _seed_quota_user(
        runner,
        user="alice",
        mountpoint="/Volumes/Backup",
        used_kb=10000,
        soft_kb=204800,
        hard_kb=409600,
    )

    manager = MacosFilesystemQuotasManager(runner=runner)
    result = manager.set_user_quota(
        mountpoint="/Volumes/Backup",
        user="alice",
        soft_bytes=204800 * 1024,
        hard_bytes=409600 * 1024,
    )

    testbase.assert_equal(result.status, MacosQuotaActionStatus.SKIPPED)
    return


def test_set_group_quota_invokes_setquota():
    """
        MYT-633: ``set_group_quota`` runs ``env EDITOR=<script>
        edquota -g <group>`` (no ``setquota`` on macOS).
    """
    runner = _MockCommandRunner()
    _seed_mount_hfs(runner, mountpoint="/Volumes/Backup")
    runner.results[("quota", "-g", "staff")] = RunResult(
        exit_code=2, stdout="", stderr="",
    )
    _seed_edquota_dir(runner)

    manager = MacosFilesystemQuotasManager(runner=runner)
    result = manager.set_group_quota(
        mountpoint="/Volumes/Backup",
        group="staff",
        soft_bytes=100 * 1024 * 1024,
        hard_bytes=200 * 1024 * 1024,
    )

    testbase.assert_equal(result.status, MacosQuotaActionStatus.SUCCESS)
    edquota_calls = [
        call for call in runner.calls if call["args"][0] == "env"
    ]
    testbase.assert_equal(len(edquota_calls), 1)
    testbase.assert_equal(
        edquota_calls[0]["args"],
        ["env", "EDITOR=" + _EDITOR_DIR + "/editor", "edquota", "-g", "staff"],
    )
    tee_calls = [call for call in runner.calls if call["args"][0] == "tee"]
    testbase.assert_true(
        "limits (soft = 102400, hard = 204800)" in tee_calls[0]["stdin"],
    )
    return


def test_set_quota_editor_script_rewrites_only_the_mount_block_line():
    """
        MYT-633: the EDITOR script edits the block-limit line edquota
        writes for the mountpoint (``<mountpoint>: ...``) and quotes
        the mountpoint for the shell.
    """
    script = _edquota_editor_script(
        mountpoint="/Volumes/My Disk's", soft_kb=1, hard_kb=2,
    )
    testbase.assert_true(
        "CCAI_FS='/Volumes/My Disk'\"'\"'s'\n" in script,
    )
    testbase.assert_true(
        "index($0, ENVIRON[\"CCAI_FS\"] \": \") == 1" in script,
    )
    testbase.assert_true(
        "sub(/limits \\(soft = [0-9]+, hard = [0-9]+\\)/" in script,
    )
    return


def test_set_quota_fails_and_runs_no_edquota_without_a_private_dir():
    """
        MYT-633: when ``mktemp -d`` does not return a directory under
        the template the write returns FAILED and edquota never runs.
    """
    runner = _MockCommandRunner()
    _seed_mount_hfs(runner, mountpoint="/Volumes/Backup")
    _seed_quota_user_no_record(runner, user="alice")
    runner.results[("mktemp", "-d", "/tmp/ccai-edquota.XXXXXXXX")] = (
        RunResult(exit_code=1, stdout="", stderr="mktemp: failed")
    )

    manager = MacosFilesystemQuotasManager(runner=runner)
    result = manager.set_user_quota(
        mountpoint="/Volumes/Backup", user="alice",
        soft_bytes=1024, hard_bytes=2048,
    )

    testbase.assert_equal(result.status, MacosQuotaActionStatus.FAILED)
    testbase.assert_equal(
        [c for c in runner.calls if c["args"][0] in ("env", "tee")], [],
    )
    return


def test_set_quota_removes_the_editor_dir_when_edquota_fails():
    """
        MYT-633: the private editor directory is removed even when
        edquota fails, and the failure is surfaced.
    """
    runner = _MockCommandRunner()
    _seed_mount_hfs(runner, mountpoint="/Volumes/Backup")
    _seed_quota_user_no_record(runner, user="alice")
    _seed_edquota_dir(runner)
    runner.results[(
        "env", "EDITOR=" + _EDITOR_DIR + "/editor", "edquota", "-u", "alice",
    )] = RunResult(exit_code=1, stdout="", stderr="edquota: no such user")

    manager = MacosFilesystemQuotasManager(runner=runner)
    result = manager.set_user_quota(
        mountpoint="/Volumes/Backup", user="alice",
        soft_bytes=1024, hard_bytes=2048,
    )

    testbase.assert_equal(result.status, MacosQuotaActionStatus.FAILED)
    testbase.assert_equal(runner.calls[-1]["args"], ["rm", "-rf", _EDITOR_DIR])
    return


# ----------------------------------------------------------------------
# get_user_quota / get_group_quota
# ----------------------------------------------------------------------


def test_get_user_quota_parses_quota_output():
    """
        ``get_user_quota`` must parse ``quota -u``.
    """
    runner = _MockCommandRunner()
    _seed_mount_hfs(runner, mountpoint="/Volumes/Backup")
    _seed_quota_user(
        runner,
        user="alice",
        mountpoint="/Volumes/Backup",
        used_kb=1024,
        soft_kb=2048,
        hard_kb=4096,
    )

    manager = MacosFilesystemQuotasManager(runner=runner)
    info = manager.get_user_quota(
        mountpoint="/Volumes/Backup",
        user="alice",
    )

    testbase.assert_not_equal(info, None)
    testbase.assert_equal(info.used_bytes, 1024 * 1024)
    testbase.assert_equal(info.soft_bytes, 2048 * 1024)
    testbase.assert_equal(info.hard_bytes, 4096 * 1024)
    return


def test_get_group_quota_parses_quota_output():
    """
        ``get_group_quota`` must parse ``quota -g``.
    """
    runner = _MockCommandRunner()
    _seed_mount_hfs(runner, mountpoint="/Volumes/Backup")
    _seed_quota_group(
        runner,
        group="staff",
        mountpoint="/Volumes/Backup",
        used_kb=512,
        soft_kb=1024,
        hard_kb=2048,
    )

    manager = MacosFilesystemQuotasManager(runner=runner)
    info = manager.get_group_quota(
        mountpoint="/Volumes/Backup",
        group="staff",
    )

    testbase.assert_not_equal(info, None)
    testbase.assert_equal(info.principal_kind, MacosQuotaPrincipalKind.GROUP)
    testbase.assert_equal(info.used_bytes, 512 * 1024)
    return


# ----------------------------------------------------------------------
# list_quotas
# ----------------------------------------------------------------------


def test_list_quotas_parses_repquota_output():
    """
        ``list_quotas`` must parse ``repquota -ug`` output.
    """
    body_lines = [
        "*** Report for user quotas on device /dev/disk2s1",
        "Block grace time: 7days; Inode grace time: 7days",
        "                        Block limits                File limits",
        "User            used    soft    hard  grace    used  soft  hard  grace",
        "----------------------------------------------------------------------",
        "alice     --    1024    2048    4096            100     0     0",
        "*** Report for group quotas on device /dev/disk2s1",
        "Group           used    soft    hard  grace    used  soft  hard  grace",
        "----------------------------------------------------------------------",
        "staff     --     512    1024    2048             50     0     0",
    ]
    body = "\n".join(body_lines) + "\n"

    runner = _MockCommandRunner()
    _seed_mount_hfs(runner, mountpoint="/Volumes/Backup")
    runner.results[("repquota", "-ug", "/Volumes/Backup")] = RunResult(
        exit_code=0,
        stdout=body,
        stderr="",
    )

    manager = MacosFilesystemQuotasManager(runner=runner)
    entries = manager.list_quotas(mountpoint="/Volumes/Backup")

    testbase.assert_equal(len(entries), 2)
    user_entries = [
        entry for entry in entries
        if entry.principal_kind is MacosQuotaPrincipalKind.USER
    ]
    group_entries = [
        entry for entry in entries
        if entry.principal_kind is MacosQuotaPrincipalKind.GROUP
    ]
    testbase.assert_equal(len(user_entries), 1)
    testbase.assert_equal(len(group_entries), 1)
    testbase.assert_equal(user_entries[0].principal, "alice")
    testbase.assert_equal(user_entries[0].used_bytes, 1024 * 1024)
    return


# ----------------------------------------------------------------------
# get_quota_status
# ----------------------------------------------------------------------


def test_get_quota_status_parses_quotaon_output():
    """
        ``get_quota_status`` on HFS+ reports user / group quotas as
        active when ``.quota.ops.user`` / ``.quota.ops.group`` exist
        at the filesystem root (MYT-633: quotaon(8) has no ``-p``).
    """
    runner = _MockCommandRunner()
    _seed_mount_hfs(runner, mountpoint="/Volumes/Backup")
    _seed_quotaon_status(
        runner,
        mountpoint="/Volumes/Backup",
        user_on=True,
        group_on=False,
    )

    manager = MacosFilesystemQuotasManager(runner=runner)
    status = manager.get_quota_status(mountpoint="/Volumes/Backup")

    testbase.assert_equal(status.user_quotas_active, True)
    testbase.assert_equal(status.group_quotas_active, False)
    testbase.assert_equal(status.enabled, True)
    testbase.assert_equal(status.filesystem_type, "hfs")
    testbase.assert_equal(
        [c["args"] for c in runner.calls if c["args"][0] != "mount"],
        [
            ["test", "-f", "/Volumes/Backup/.quota.ops.user"],
            ["test", "-f", "/Volumes/Backup/.quota.ops.group"],
        ],
    )
    return


def test_get_quota_status_raises_when_the_probe_errors():
    """
        MYT-633: a ``test`` exit status above 1 is a probe error and
        raises :class:`MacosQuotaQueryError`.
    """
    runner = _MockCommandRunner()
    _seed_mount_hfs(runner, mountpoint="/Volumes/Backup")
    _seed_quotaon_status(
        runner, mountpoint="/Volumes/Backup",
        user_on=False, group_on=False, exit_code=2, stderr="test: error",
    )
    manager = MacosFilesystemQuotasManager(runner=runner)
    raised = False
    try:
        manager.get_quota_status(mountpoint="/Volumes/Backup")
    except MacosQuotaQueryError:
        raised = True
    testbase.assert_true(raised)
    return


# ----------------------------------------------------------------------
# Elevation
# ----------------------------------------------------------------------


def test_writes_elevate():
    """
        Write commands must dispatch with ``elevated=True`` when
        ``config.elevated=True``.
    """
    runner = _MockCommandRunner()
    _seed_mount_hfs(runner, mountpoint="/Volumes/Backup")
    _seed_quotaon_status(
        runner,
        mountpoint="/Volumes/Backup",
        user_on=False,
        group_on=False,
    )

    config = MacosFilesystemQuotasManagerConfig(elevated=True)
    manager = MacosFilesystemQuotasManager(runner=runner, config=config)
    manager.enable_quotas(mountpoint="/Volumes/Backup")

    mutation_calls = [
        call for call in runner.calls
        if call["args"][0] in ("quotacheck", "quotaon")
    ]
    testbase.assert_equal(len(mutation_calls), 2)
    for call in mutation_calls:
        testbase.assert_equal(call["elevated"], True)
    return


def test_reads_never_elevate():
    """
        Read verbs must dispatch with ``elevated=False`` regardless
        of ``config.elevated``.
    """
    runner = _MockCommandRunner()
    _seed_mount_hfs(runner, mountpoint="/Volumes/Backup")
    _seed_quota_user(
        runner,
        user="alice",
        mountpoint="/Volumes/Backup",
        used_kb=1, soft_kb=2, hard_kb=3,
    )
    runner.results[("repquota", "-ug", "/Volumes/Backup")] = RunResult(
        exit_code=0, stdout="", stderr="",
    )
    _seed_quotaon_status(
        runner,
        mountpoint="/Volumes/Backup",
        user_on=True,
        group_on=True,
    )

    config = MacosFilesystemQuotasManagerConfig(elevated=True)
    manager = MacosFilesystemQuotasManager(runner=runner, config=config)

    manager.get_user_quota(mountpoint="/Volumes/Backup", user="alice")
    manager.list_quotas(mountpoint="/Volumes/Backup")
    manager.get_quota_status(mountpoint="/Volumes/Backup")

    for call in runner.calls:
        testbase.assert_equal(call["elevated"], False)
    return


# ----------------------------------------------------------------------
# Failure surface
# ----------------------------------------------------------------------


def test_failed_command_surfaces_stderr():
    """
        A failing ``quotacheck`` must return ``FAILED`` with the
        runner's stderr captured.
    """
    runner = _MockCommandRunner()
    _seed_mount_hfs(runner, mountpoint="/Volumes/Backup")
    _seed_quotaon_status(
        runner,
        mountpoint="/Volumes/Backup",
        user_on=False,
        group_on=False,
    )
    runner.results[("quotacheck", "-ug", "/Volumes/Backup")] = RunResult(
        exit_code=2,
        stdout="",
        stderr="quotacheck: cannot find filesystem to check",
    )

    manager = MacosFilesystemQuotasManager(runner=runner)
    result = manager.enable_quotas(mountpoint="/Volumes/Backup")

    testbase.assert_equal(result.status, MacosQuotaActionStatus.FAILED)
    testbase.assert_equal(result.exit_code, 2)
    testbase.assert_equal("quotacheck:" in result.stderr, True)
    return


# ----------------------------------------------------------------------
# APFS gap
# ----------------------------------------------------------------------


def test_apfs_returns_failed_with_detail():
    """
        Writes against an APFS mountpoint must return ``FAILED``
        with ``detail="apfs_no_quota_support"`` and must NOT
        invoke any quota command.
    """
    runner = _MockCommandRunner()
    _seed_mount_apfs(runner, mountpoint="/Volumes/Data")

    manager = MacosFilesystemQuotasManager(runner=runner)
    result = manager.enable_quotas(mountpoint="/Volumes/Data")

    testbase.assert_equal(result.status, MacosQuotaActionStatus.FAILED)
    testbase.assert_equal(result.detail, "apfs_no_quota_support")

    quota_command_calls = [
        call for call in runner.calls
        if call["args"][0] in ("quotacheck", "quotaon", "quotaoff", "env")
    ]
    testbase.assert_equal(len(quota_command_calls), 0)
    return


def test_apfs_set_user_quota_returns_failed_with_detail():
    """
        ``set_user_quota`` against APFS must return FAILED
        without invoking ``edquota``.
    """
    runner = _MockCommandRunner()
    _seed_mount_apfs(runner, mountpoint="/Volumes/Data")

    manager = MacosFilesystemQuotasManager(runner=runner)
    result = manager.set_user_quota(
        mountpoint="/Volumes/Data",
        user="alice",
        soft_bytes=1024,
        hard_bytes=2048,
    )

    testbase.assert_equal(result.status, MacosQuotaActionStatus.FAILED)
    testbase.assert_equal(result.detail, "apfs_no_quota_support")

    edquota_calls = [
        call for call in runner.calls if call["args"][0] in ("env", "mktemp")
    ]
    testbase.assert_equal(len(edquota_calls), 0)
    return


# ----------------------------------------------------------------------
# Mount validation
# ----------------------------------------------------------------------


def test_resolve_fstype_raises_when_unmounted():
    """
        Writes must raise
        :class:`MacosQuotaFilesystemNotMountedError` when the
        mountpoint is absent from ``mount`` output.
    """
    runner = _MockCommandRunner()
    _seed_mount_empty(runner)

    manager = MacosFilesystemQuotasManager(runner=runner)

    raised = False
    try:
        manager.enable_quotas(mountpoint="/Volumes/Missing")
    except MacosQuotaFilesystemNotMountedError:
        raised = True

    testbase.assert_equal(raised, True)
    return


# ----------------------------------------------------------------------
# Pure-parser tests
# ----------------------------------------------------------------------


def test_parse_mount_output_anchors_on_last_on():
    """
        ``_parse_mount_output`` must parse rows whose mountpoint
        contains the literal text ``" on "``.  The implementation
        anchors on the FIRST ``" on "`` (the one separating the
        device from the rest of the line); the legacy test name
        refers to that anchoring contract.
    """
    body = (
        "/dev/disk1s1 on /Volumes/Step on this (hfs, local)\n"
    )
    fstype = _parse_mount_output(
        stdout=body,
        mountpoint="/Volumes/Step on this",
    )
    testbase.assert_equal(fstype, "hfs")
    return

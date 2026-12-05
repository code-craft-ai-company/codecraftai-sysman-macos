"""
    Tests for :class:`MacosSshServerConfigurationManager`.

    Tests use a ``_MockCommandRunner`` that records every ``run`` call
    and returns pre-seeded :class:`RunResult` values keyed by argv
    tuple.  All file I/O (``cat`` / ``tee``) and service interaction
    (``launchctl``) is exercised entirely through the runner.
"""

import base64
import hashlib

from dataclasses import dataclass, field
from typing import Callable, Optional

from ccai import testbase

from ccai.interfaces.icommandrunner import RunResult

from ccai.sysman.common.featurebase import FeatureConfig

from ccai.sysman.macos.sshserverconfiguration import (
    MacosSshActionStatus,
    MacosSshMatchBlock,
    MacosSshServerConfigurationManager,
    MacosSshServerConfigurationManagerConfig,
)


# ----------------------------------------------------------------------
# Mock runner + helpers
# ----------------------------------------------------------------------


@dataclass
class _MockCommandRunner:
    """
        Minimal ``ICommandRunner`` stand-in.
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


def _ok(stdout: str = "", stderr: str = "") -> RunResult:
    rtnval = RunResult(exit_code=0, stdout=stdout, stderr=stderr)
    return rtnval


def _fail(
    stdout: str = "", stderr: str = "", exit_code: int = 1,
) -> RunResult:
    rtnval = RunResult(exit_code=exit_code, stdout=stdout, stderr=stderr)
    return rtnval


def _build_test_key(*, label: str = "demo@host") -> tuple:
    """
        Synthesise a deterministic OpenSSH ``authorized_keys`` line.
    """
    raw_body = ("test-key-body-" + label).encode("ascii")
    while len(raw_body) % 3 != 0:
        raw_body = raw_body + b"x"
    encoded = base64.b64encode(raw_body).decode("ascii")
    line = "ssh-ed25519 {} {}".format(encoded, label)

    digest_bytes = hashlib.sha256(base64.b64decode(encoded)).digest()
    fingerprint = "SHA256:" + base64.b64encode(
        digest_bytes,
    ).decode("ascii").rstrip("=")
    return (line, fingerprint)


_SSHD_CONFIG_PATH = "/etc/ssh/sshd_config"
_AUTHORIZED_KEYS_PATH = "/Users/alice/.ssh/authorized_keys"


# ----------------------------------------------------------------------
# Read verbs
# ----------------------------------------------------------------------


def test_get_sshd_setting_parses_value():
    """
        get_sshd_setting returns the parsed value.
    """
    runner = _MockCommandRunner()
    runner.results[("cat", _SSHD_CONFIG_PATH)] = _ok(
        stdout=(
            "# header\n"
            "Port 22\n"
            "PermitRootLogin no\n"
            "Match User git\n"
            "    PasswordAuthentication no\n"
        ),
    )

    manager = MacosSshServerConfigurationManager(
        runner=runner,
        config=MacosSshServerConfigurationManagerConfig(),
    )
    setting = manager.get_sshd_setting(keyword="PermitRootLogin")

    testbase.assert_equal(setting is not None, True)
    testbase.assert_equal(setting.keyword, "PermitRootLogin")
    testbase.assert_equal(setting.value, "no")
    testbase.assert_equal(setting.source_file, _SSHD_CONFIG_PATH)
    testbase.assert_equal(runner.calls[-1]["elevated"], False)
    return


def test_list_sshd_settings_parses_top_level():
    """
        list_sshd_settings returns top-level keywords only.
    """
    runner = _MockCommandRunner()
    runner.results[("cat", _SSHD_CONFIG_PATH)] = _ok(
        stdout=(
            "Port 22\n"
            "PermitRootLogin no\n"
            "Match User git\n"
            "    PasswordAuthentication no\n"
        ),
    )

    manager = MacosSshServerConfigurationManager(
        runner=runner,
        config=MacosSshServerConfigurationManagerConfig(),
    )
    settings = manager.list_sshd_settings()

    testbase.assert_equal(settings["Port"], "22")
    testbase.assert_equal(settings["PermitRootLogin"], "no")
    testbase.assert_equal(len(settings), 2)
    return


def test_list_match_blocks_parses_blocks():
    """
        list_match_blocks parses every Match block in declaration
        order.
    """
    runner = _MockCommandRunner()
    runner.results[("cat", _SSHD_CONFIG_PATH)] = _ok(
        stdout=(
            "Port 22\n"
            "Match User git\n"
            "    PasswordAuthentication no\n"
            "Match Address 10.0.0.0/8\n"
            "    PermitRootLogin yes\n"
        ),
    )

    manager = MacosSshServerConfigurationManager(
        runner=runner,
        config=MacosSshServerConfigurationManagerConfig(),
    )
    blocks = manager.list_match_blocks()

    testbase.assert_equal(len(blocks), 2)
    testbase.assert_equal(blocks[0].criteria, "User git")
    testbase.assert_equal(
        blocks[0].settings["PasswordAuthentication"], "no",
    )
    testbase.assert_equal(blocks[1].criteria, "Address 10.0.0.0/8")
    return


def test_list_authorized_keys_parses_user_keys():
    """
        list_authorized_keys parses entries with options + comment.
    """
    runner = _MockCommandRunner()
    line_a, fp_a = _build_test_key(label="alice@laptop")
    line_b, fp_b = _build_test_key(label="alice@desktop")
    options_line = "no-pty,from=\"10.0.0.0/8\" {}".format(line_b)
    runner.results[("cat", _AUTHORIZED_KEYS_PATH)] = _ok(
        stdout=(
            "# main key\n"
            "{}\n"
            "{}\n"
        ).format(line_a, options_line),
    )

    manager = MacosSshServerConfigurationManager(
        runner=runner,
        config=MacosSshServerConfigurationManagerConfig(),
    )
    keys = manager.list_authorized_keys(user="alice")

    testbase.assert_equal(len(keys), 2)
    testbase.assert_equal(keys[0].key_type, "ssh-ed25519")
    testbase.assert_equal(keys[0].comment, "alice@laptop")
    testbase.assert_equal(keys[0].fingerprint, fp_a)
    testbase.assert_equal(keys[1].fingerprint, fp_b)
    testbase.assert_equal(
        keys[1].options, 'no-pty,from="10.0.0.0/8"',
    )
    return


# ----------------------------------------------------------------------
# Write verbs — set_sshd_setting
# ----------------------------------------------------------------------


def test_set_sshd_setting_writes_when_absent():
    """
        set_sshd_setting writes via tee when the keyword is missing.
    """
    runner = _MockCommandRunner(default_result=_ok())
    runner.results[("cat", _SSHD_CONFIG_PATH)] = _ok(
        stdout="Port 22\n",
    )

    manager = MacosSshServerConfigurationManager(
        runner=runner,
        config=MacosSshServerConfigurationManagerConfig(elevated=True),
    )
    result = manager.set_sshd_setting(
        keyword="PermitRootLogin", value="no",
    )

    testbase.assert_equal(result.status, MacosSshActionStatus.SUCCESS)
    tee_calls = [c for c in runner.calls if c["args"][0] == "tee"]
    testbase.assert_equal(len(tee_calls), 1)
    testbase.assert_equal(
        tee_calls[0]["args"], ["tee", _SSHD_CONFIG_PATH],
    )
    testbase.assert_equal(
        "PermitRootLogin no" in tee_calls[0]["stdin"], True,
    )
    testbase.assert_equal(tee_calls[0]["elevated"], True)
    return


def test_set_sshd_setting_skipped_when_already_set():
    """
        set_sshd_setting returns SKIPPED when the value already
        matches.
    """
    runner = _MockCommandRunner()
    runner.results[("cat", _SSHD_CONFIG_PATH)] = _ok(
        stdout="Port 22\nPermitRootLogin no\n",
    )

    manager = MacosSshServerConfigurationManager(
        runner=runner,
        config=MacosSshServerConfigurationManagerConfig(elevated=True),
    )
    result = manager.set_sshd_setting(
        keyword="PermitRootLogin", value="no",
    )

    testbase.assert_equal(result.status, MacosSshActionStatus.SKIPPED)
    tee_calls = [c for c in runner.calls if c["args"][0] == "tee"]
    testbase.assert_equal(tee_calls, [])
    return


def test_set_sshd_setting_replaces_existing_value():
    """
        set_sshd_setting replaces an existing different value.
    """
    runner = _MockCommandRunner(default_result=_ok())
    runner.results[("cat", _SSHD_CONFIG_PATH)] = _ok(
        stdout="Port 22\nPermitRootLogin yes\n",
    )

    manager = MacosSshServerConfigurationManager(
        runner=runner,
        config=MacosSshServerConfigurationManagerConfig(elevated=True),
    )
    result = manager.set_sshd_setting(
        keyword="PermitRootLogin", value="no",
    )

    testbase.assert_equal(result.status, MacosSshActionStatus.SUCCESS)
    tee_calls = [c for c in runner.calls if c["args"][0] == "tee"]
    rendered = tee_calls[0]["stdin"]
    testbase.assert_equal("PermitRootLogin yes" in rendered, False)
    testbase.assert_equal("PermitRootLogin no" in rendered, True)
    return


def test_dry_run_short_circuits_set_sshd_setting():
    """
        Dry-run short-circuits without invoking writes.
    """
    runner = _MockCommandRunner()
    runner.results[("cat", _SSHD_CONFIG_PATH)] = _ok(stdout="Port 22\n")

    manager = MacosSshServerConfigurationManager(
        runner=runner,
        config=MacosSshServerConfigurationManagerConfig(
            dry_run=True, elevated=True,
        ),
    )
    result = manager.set_sshd_setting(
        keyword="PermitRootLogin", value="no",
    )

    testbase.assert_equal(result.status, MacosSshActionStatus.DRY_RUN)
    tee_calls = [c for c in runner.calls if c["args"][0] == "tee"]
    testbase.assert_equal(tee_calls, [])
    testbase.assert_equal(result.command, ["tee", _SSHD_CONFIG_PATH])
    return


# ----------------------------------------------------------------------
# remove_sshd_setting
# ----------------------------------------------------------------------


def test_remove_sshd_setting_skipped_when_absent():
    """
        remove_sshd_setting returns SKIPPED when the keyword is not
        present.
    """
    runner = _MockCommandRunner()
    runner.results[("cat", _SSHD_CONFIG_PATH)] = _ok(stdout="Port 22\n")

    manager = MacosSshServerConfigurationManager(
        runner=runner,
        config=MacosSshServerConfigurationManagerConfig(),
    )
    result = manager.remove_sshd_setting(keyword="PermitRootLogin")

    testbase.assert_equal(result.status, MacosSshActionStatus.SKIPPED)
    tee_calls = [c for c in runner.calls if c["args"][0] == "tee"]
    testbase.assert_equal(tee_calls, [])
    return


def test_remove_sshd_setting_rewrites_file():
    """
        remove_sshd_setting writes the file with the keyword removed.
    """
    runner = _MockCommandRunner(default_result=_ok())
    runner.results[("cat", _SSHD_CONFIG_PATH)] = _ok(
        stdout="Port 22\nPermitRootLogin yes\n",
    )

    manager = MacosSshServerConfigurationManager(
        runner=runner,
        config=MacosSshServerConfigurationManagerConfig(elevated=True),
    )
    result = manager.remove_sshd_setting(keyword="PermitRootLogin")

    testbase.assert_equal(result.status, MacosSshActionStatus.SUCCESS)
    tee_calls = [c for c in runner.calls if c["args"][0] == "tee"]
    rendered = tee_calls[0]["stdin"]
    testbase.assert_equal("PermitRootLogin" in rendered, False)
    testbase.assert_equal("Port 22" in rendered, True)
    return


# ----------------------------------------------------------------------
# Match blocks
# ----------------------------------------------------------------------


def test_add_match_block_appends_to_config():
    """
        add_match_block writes a new Match section to the file.
    """
    runner = _MockCommandRunner(default_result=_ok())
    runner.results[("cat", _SSHD_CONFIG_PATH)] = _ok(stdout="Port 22\n")

    manager = MacosSshServerConfigurationManager(
        runner=runner,
        config=MacosSshServerConfigurationManagerConfig(elevated=True),
    )
    result = manager.add_match_block(
        criteria="User git",
        settings={"PasswordAuthentication": "no"},
    )

    testbase.assert_equal(result.status, MacosSshActionStatus.SUCCESS)
    tee_calls = [c for c in runner.calls if c["args"][0] == "tee"]
    rendered = tee_calls[0]["stdin"]
    testbase.assert_equal("Match User git" in rendered, True)
    testbase.assert_equal(
        "PasswordAuthentication no" in rendered, True,
    )
    return


def test_remove_match_block_skipped_when_absent():
    """
        remove_match_block returns SKIPPED when no matching block
        exists.
    """
    runner = _MockCommandRunner()
    runner.results[("cat", _SSHD_CONFIG_PATH)] = _ok(stdout="Port 22\n")

    manager = MacosSshServerConfigurationManager(
        runner=runner,
        config=MacosSshServerConfigurationManagerConfig(elevated=True),
    )
    result = manager.remove_match_block(criteria="User git")

    testbase.assert_equal(result.status, MacosSshActionStatus.SKIPPED)
    tee_calls = [c for c in runner.calls if c["args"][0] == "tee"]
    testbase.assert_equal(tee_calls, [])
    return


def test_remove_match_block_rewrites_file():
    """
        remove_match_block rewrites the file with the matched block
        removed.
    """
    runner = _MockCommandRunner(default_result=_ok())
    runner.results[("cat", _SSHD_CONFIG_PATH)] = _ok(
        stdout=(
            "Port 22\n"
            "Match User git\n"
            "    PasswordAuthentication no\n"
        ),
    )

    manager = MacosSshServerConfigurationManager(
        runner=runner,
        config=MacosSshServerConfigurationManagerConfig(elevated=True),
    )
    result = manager.remove_match_block(criteria="User git")

    testbase.assert_equal(result.status, MacosSshActionStatus.SUCCESS)
    tee_calls = [c for c in runner.calls if c["args"][0] == "tee"]
    rendered = tee_calls[0]["stdin"]
    testbase.assert_equal("Match" in rendered, False)
    return


# ----------------------------------------------------------------------
# Operational verbs
# ----------------------------------------------------------------------


def test_reload_sshd_invokes_launchctl_kickstart():
    """
        reload_sshd invokes ``launchctl kickstart -k
        system/com.openssh.sshd``.
    """
    runner = _MockCommandRunner(default_result=_ok())

    manager = MacosSshServerConfigurationManager(
        runner=runner,
        config=MacosSshServerConfigurationManagerConfig(elevated=True),
    )
    result = manager.reload_sshd()

    testbase.assert_equal(result.status, MacosSshActionStatus.SUCCESS)
    testbase.assert_equal(
        runner.calls[-1]["args"],
        ["launchctl", "kickstart", "-k", "system/com.openssh.sshd"],
    )
    testbase.assert_equal(runner.calls[-1]["elevated"], True)
    return


def test_test_sshd_config_invokes_sshd_dash_t():
    """
        test_sshd_config invokes ``sshd -t``.
    """
    runner = _MockCommandRunner(default_result=_ok())

    manager = MacosSshServerConfigurationManager(
        runner=runner,
        config=MacosSshServerConfigurationManagerConfig(elevated=True),
    )
    result = manager.test_sshd_config()

    testbase.assert_equal(result.status, MacosSshActionStatus.SUCCESS)
    testbase.assert_equal(runner.calls[-1]["args"], ["sshd", "-t"])
    testbase.assert_equal(runner.calls[-1]["elevated"], True)
    return


# ----------------------------------------------------------------------
# Authorized-key verbs
# ----------------------------------------------------------------------


def test_add_authorized_key_writes_when_absent():
    """
        add_authorized_key writes the user's authorized_keys via tee.
    """
    runner = _MockCommandRunner(default_result=_ok())
    runner.results[("cat", _AUTHORIZED_KEYS_PATH)] = _ok(stdout="")

    line, _ = _build_test_key(label="alice@laptop")

    manager = MacosSshServerConfigurationManager(
        runner=runner,
        config=MacosSshServerConfigurationManagerConfig(elevated=True),
    )
    result = manager.add_authorized_key(user="alice", key=line)

    testbase.assert_equal(result.status, MacosSshActionStatus.SUCCESS)
    tee_calls = [c for c in runner.calls if c["args"][0] == "tee"]
    testbase.assert_equal(len(tee_calls), 1)
    testbase.assert_equal(
        tee_calls[0]["args"], ["tee", _AUTHORIZED_KEYS_PATH],
    )
    testbase.assert_equal(line in tee_calls[0]["stdin"], True)
    testbase.assert_equal(result.user, "alice")
    return


def test_add_authorized_key_skipped_when_already_present():
    """
        add_authorized_key returns SKIPPED when the same fingerprint
        is already present.
    """
    runner = _MockCommandRunner(default_result=_ok())
    line, _ = _build_test_key(label="alice@laptop")
    runner.results[("cat", _AUTHORIZED_KEYS_PATH)] = _ok(
        stdout=line + "\n",
    )

    manager = MacosSshServerConfigurationManager(
        runner=runner,
        config=MacosSshServerConfigurationManagerConfig(elevated=True),
    )
    result = manager.add_authorized_key(user="alice", key=line)

    testbase.assert_equal(result.status, MacosSshActionStatus.SKIPPED)
    tee_calls = [c for c in runner.calls if c["args"][0] == "tee"]
    testbase.assert_equal(tee_calls, [])
    return


def test_add_authorized_key_failed_on_parse_error():
    """
        add_authorized_key returns FAILED when the key fails to parse.
    """
    runner = _MockCommandRunner()

    manager = MacosSshServerConfigurationManager(
        runner=runner,
        config=MacosSshServerConfigurationManagerConfig(elevated=True),
    )
    result = manager.add_authorized_key(
        user="alice", key="not a real key",
    )

    testbase.assert_equal(result.status, MacosSshActionStatus.FAILED)
    testbase.assert_equal(result.message, "key line failed to parse")
    return


def test_remove_authorized_key_finds_by_fingerprint():
    """
        remove_authorized_key removes the line whose fingerprint
        matches.
    """
    runner = _MockCommandRunner(default_result=_ok())
    line_a, fp_a = _build_test_key(label="alice@laptop")
    line_b, fp_b = _build_test_key(label="alice@desktop")
    runner.results[("cat", _AUTHORIZED_KEYS_PATH)] = _ok(
        stdout=line_a + "\n" + line_b + "\n",
    )

    manager = MacosSshServerConfigurationManager(
        runner=runner,
        config=MacosSshServerConfigurationManagerConfig(elevated=True),
    )
    result = manager.remove_authorized_key(
        user="alice", fingerprint=fp_a,
    )

    testbase.assert_equal(result.status, MacosSshActionStatus.SUCCESS)
    tee_calls = [c for c in runner.calls if c["args"][0] == "tee"]
    written = tee_calls[0]["stdin"]
    testbase.assert_equal(line_a in written, False)
    testbase.assert_equal(line_b in written, True)
    return


def test_remove_authorized_key_skipped_when_fingerprint_absent():
    """
        remove_authorized_key returns SKIPPED when no matching line.
    """
    runner = _MockCommandRunner(default_result=_ok())
    line, _ = _build_test_key(label="alice@laptop")
    runner.results[("cat", _AUTHORIZED_KEYS_PATH)] = _ok(
        stdout=line + "\n",
    )

    manager = MacosSshServerConfigurationManager(
        runner=runner,
        config=MacosSshServerConfigurationManagerConfig(elevated=True),
    )
    result = manager.remove_authorized_key(
        user="alice", fingerprint="SHA256:nope",
    )

    testbase.assert_equal(result.status, MacosSshActionStatus.SKIPPED)
    tee_calls = [c for c in runner.calls if c["args"][0] == "tee"]
    testbase.assert_equal(tee_calls, [])
    return


# ----------------------------------------------------------------------
# Elevation, error surfaces
# ----------------------------------------------------------------------


def test_writes_pass_elevated_true():
    """
        Every mutating verb passes ``elevated=True`` when configured.
    """
    runner = _MockCommandRunner(default_result=_ok())
    runner.results[("cat", _SSHD_CONFIG_PATH)] = _ok(stdout="Port 22\n")

    manager = MacosSshServerConfigurationManager(
        runner=runner,
        config=MacosSshServerConfigurationManagerConfig(elevated=True),
    )
    manager.set_sshd_setting(keyword="PermitRootLogin", value="no")
    manager.reload_sshd()
    manager.test_sshd_config()

    write_calls = [c for c in runner.calls if c["args"][0] != "cat"]
    testbase.assert_equal(len(write_calls) > 0, True)
    for call in write_calls:
        testbase.assert_equal(call["elevated"], True)
    return


def test_reads_never_elevate():
    """
        Read verbs never pass ``elevated=True``.
    """
    runner = _MockCommandRunner()
    runner.results[("cat", _SSHD_CONFIG_PATH)] = _ok(
        stdout="Port 22\nMatch User git\n    PasswordAuthentication no\n",
    )
    line, _ = _build_test_key(label="alice@laptop")
    runner.results[("cat", _AUTHORIZED_KEYS_PATH)] = _ok(
        stdout=line + "\n",
    )

    manager = MacosSshServerConfigurationManager(
        runner=runner,
        config=MacosSshServerConfigurationManagerConfig(elevated=True),
    )
    manager.list_sshd_settings()
    manager.get_sshd_setting(keyword="Port")
    manager.list_match_blocks()
    manager.list_authorized_keys(user="alice")

    for call in runner.calls:
        testbase.assert_equal(call["elevated"], False)
    return


def test_failed_command_returns_failed():
    """
        A failed tee write maps to FAILED with stderr / exit_code.
    """
    runner = _MockCommandRunner()
    runner.results[("cat", _SSHD_CONFIG_PATH)] = _ok(stdout="Port 22\n")
    runner.results[("tee", _SSHD_CONFIG_PATH)] = _fail(
        stderr="tee: permission denied",
    )

    manager = MacosSshServerConfigurationManager(
        runner=runner,
        config=MacosSshServerConfigurationManagerConfig(elevated=True),
    )
    result = manager.set_sshd_setting(
        keyword="PermitRootLogin", value="no",
    )

    testbase.assert_equal(result.status, MacosSshActionStatus.FAILED)
    testbase.assert_equal(result.exit_code, 1)
    testbase.assert_equal(result.stderr, "tee: permission denied")
    return


# ----------------------------------------------------------------------
# Parser corner cases
# ----------------------------------------------------------------------


def test_parser_handles_match_block_followed_by_eof():
    """
        list_match_blocks captures the last block when it runs to EOF.
    """
    runner = _MockCommandRunner()
    runner.results[("cat", _SSHD_CONFIG_PATH)] = _ok(
        stdout=(
            "Port 22\n"
            "Match User git\n"
            "    AllowTcpForwarding yes\n"
        ),
    )

    manager = MacosSshServerConfigurationManager(
        runner=runner,
        config=MacosSshServerConfigurationManagerConfig(),
    )
    blocks = manager.list_match_blocks()

    testbase.assert_equal(len(blocks), 1)
    testbase.assert_equal(
        isinstance(blocks[0], MacosSshMatchBlock), True,
    )
    testbase.assert_equal(blocks[0].criteria, "User git")
    testbase.assert_equal(blocks[0].settings["AllowTcpForwarding"], "yes")
    return



# ----------------------------------------------------------------------
# MYT-484: the manager is usable with the default (omitted) config
# ----------------------------------------------------------------------


def test_default_config_is_the_typed_config():
    """
        MYT-484: constructing the manager without a config yields the
        typed config, so feature-specific fields can be read.
    """
    manager = MacosSshServerConfigurationManager(runner=_MockCommandRunner())

    testbase.assert_true(isinstance(manager.config, MacosSshServerConfigurationManagerConfig))
    testbase.assert_equal(
        manager.config.sshd_config_path, MacosSshServerConfigurationManagerConfig().sshd_config_path,
    )
    testbase.assert_equal(manager.config.dry_run, False)
    testbase.assert_equal(manager.config.elevated, False)
    return


def test_plain_feature_config_is_promoted_to_the_typed_config():
    """
        MYT-484: a base ``FeatureConfig`` keeps its ``dry_run`` /
        ``elevated`` flags and gains the feature defaults.
    """
    manager = MacosSshServerConfigurationManager(
        runner=_MockCommandRunner(),
        config=FeatureConfig(dry_run=True, elevated=True),
    )

    testbase.assert_true(isinstance(manager.config, MacosSshServerConfigurationManagerConfig))
    testbase.assert_equal(manager.config.dry_run, True)
    testbase.assert_equal(manager.config.elevated, True)
    testbase.assert_equal(
        manager.config.sshd_config_path, MacosSshServerConfigurationManagerConfig().sshd_config_path,
    )
    return


def test_typed_config_is_kept_as_given():
    """
        MYT-484: a typed config passed by the caller is used as is.
    """
    config = MacosSshServerConfigurationManagerConfig(elevated=True)
    manager = MacosSshServerConfigurationManager(runner=_MockCommandRunner(), config=config)

    testbase.assert_true(manager.config is config)
    return


def test_get_sshd_setting_works_with_the_default_config():
    """
        MYT-484: the trigger from the report -- a manager built
        without a config reads ``sshd_config_path`` from the typed
        default instead of raising AttributeError.
    """
    runner = _MockCommandRunner()
    runner.results[("cat", _SSHD_CONFIG_PATH)] = _ok(stdout="Port 2222\n")

    manager = MacosSshServerConfigurationManager(runner=runner)
    setting = manager.get_sshd_setting(keyword="Port")

    testbase.assert_true(setting is not None)
    testbase.assert_equal(setting.value, "2222")
    return


# ----------------------------------------------------------------------
# MYT-191: a failed read is not an empty file
# ----------------------------------------------------------------------


_PERMISSION_DENIED = "cat: {}: Permission denied"
_NO_SUCH_FILE = "cat: {}: No such file or directory"
_READ_FAILED = "could not read the current file content; nothing was written"


def _tee_calls(runner: _MockCommandRunner) -> list:
    rtnval = [c for c in runner.calls if c["args"][:1] == ["tee"]]
    return rtnval


def test_add_authorized_key_does_not_overwrite_an_unreadable_file():
    """
        MYT-191: when ``cat`` fails with "Permission denied" the
        existing keys are unknown; the verb fails and writes nothing
        (it used to replace the file with only the new key).
    """
    line, _ = _build_test_key(label="new@host")
    runner = _MockCommandRunner()
    runner.results[("cat", _AUTHORIZED_KEYS_PATH)] = _fail(
        stderr=_PERMISSION_DENIED.format(_AUTHORIZED_KEYS_PATH),
    )

    manager = MacosSshServerConfigurationManager(
        runner=runner,
        config=MacosSshServerConfigurationManagerConfig(elevated=True),
    )
    result = manager.add_authorized_key(user="alice", key=line)

    testbase.assert_equal(result.status, MacosSshActionStatus.FAILED)
    testbase.assert_equal(result.message, _READ_FAILED)
    testbase.assert_equal(result.command, ["cat", _AUTHORIZED_KEYS_PATH])
    testbase.assert_equal(result.user, "alice")
    testbase.assert_true("Permission denied" in result.stderr)
    testbase.assert_equal(_tee_calls(runner), [])
    return


def test_add_authorized_key_creates_a_missing_file():
    """
        MYT-191: "No such file or directory" is still the empty
        starting point; the new key is written.
    """
    line, _ = _build_test_key(label="new@host")
    runner = _MockCommandRunner()
    runner.results[("cat", _AUTHORIZED_KEYS_PATH)] = _fail(
        stderr=_NO_SUCH_FILE.format(_AUTHORIZED_KEYS_PATH),
    )

    manager = MacosSshServerConfigurationManager(
        runner=runner,
        config=MacosSshServerConfigurationManagerConfig(elevated=True),
    )
    result = manager.add_authorized_key(user="alice", key=line)

    testbase.assert_equal(result.status, MacosSshActionStatus.SUCCESS)
    tee_calls = _tee_calls(runner)
    testbase.assert_equal(len(tee_calls), 1)
    testbase.assert_true(line in tee_calls[0]["stdin"])
    return


def test_remove_authorized_key_fails_on_an_unreadable_file():
    """
        MYT-191: an unreadable ``authorized_keys`` is reported FAILED,
        not SKIPPED "file does not exist" (a revocation must not
        silently do nothing).
    """
    _, fingerprint = _build_test_key(label="old@host")
    runner = _MockCommandRunner()
    runner.results[("cat", _AUTHORIZED_KEYS_PATH)] = _fail(
        stderr=_PERMISSION_DENIED.format(_AUTHORIZED_KEYS_PATH),
    )

    manager = MacosSshServerConfigurationManager(
        runner=runner,
        config=MacosSshServerConfigurationManagerConfig(elevated=True),
    )
    result = manager.remove_authorized_key(
        user="alice", fingerprint=fingerprint,
    )

    testbase.assert_equal(result.status, MacosSshActionStatus.FAILED)
    testbase.assert_equal(result.message, _READ_FAILED)
    testbase.assert_equal(_tee_calls(runner), [])
    return


def test_sshd_config_writes_fail_on_an_unreadable_file():
    """
        MYT-191: set / remove setting and add / remove match block
        never rewrite ``sshd_config`` from a failed read.
    """
    runner = _MockCommandRunner()
    runner.results[("cat", _SSHD_CONFIG_PATH)] = _fail(
        stderr="cat: {}: Input/output error".format(_SSHD_CONFIG_PATH),
    )
    manager = MacosSshServerConfigurationManager(
        runner=runner,
        config=MacosSshServerConfigurationManagerConfig(elevated=True),
    )

    results = [
        manager.set_sshd_setting(keyword="Port", value="2222"),
        manager.remove_sshd_setting(keyword="Port"),
        manager.add_match_block(
            criteria="User git", settings={"X11Forwarding": "no"},
        ),
        manager.remove_match_block(criteria="User git"),
    ]

    for result in results:
        testbase.assert_equal(result.status, MacosSshActionStatus.FAILED)
        testbase.assert_equal(result.message, _READ_FAILED)
        testbase.assert_equal(result.command, ["cat", _SSHD_CONFIG_PATH])
    testbase.assert_equal(_tee_calls(runner), [])
    return


def test_set_sshd_setting_treats_a_timed_out_read_as_unknown():
    """
        MYT-191: a read that timed out says nothing about the file
        content, whatever its stderr.
    """

    @dataclass
    class _TimedOutResult:
        exit_code: int = -1
        stdout: str = ""
        stderr: str = ""
        timed_out: bool = True

    runner = _MockCommandRunner()
    runner.results[("cat", _SSHD_CONFIG_PATH)] = _TimedOutResult()
    manager = MacosSshServerConfigurationManager(
        runner=runner,
        config=MacosSshServerConfigurationManagerConfig(),
    )
    result = manager.set_sshd_setting(keyword="Port", value="2222")

    testbase.assert_equal(result.status, MacosSshActionStatus.FAILED)
    testbase.assert_equal(_tee_calls(runner), [])
    return


# ----------------------------------------------------------------------
# MYT-191 (D38): the read that feeds a write uses the write's elevation
# ----------------------------------------------------------------------

def test_write_verbs_read_with_the_write_elevation():
    """
        MYT-191: the ``cat`` of ``authorized_keys`` / ``sshd_config``
        inside a write verb runs with ``config.elevated``, so another
        user's 0600 file is read (and kept) instead of failing.
    """
    line, _ = _build_test_key(label="new@host")
    for elevated in [True, False]:
        runner = _MockCommandRunner()
        runner.results[("cat", _AUTHORIZED_KEYS_PATH)] = _ok(stdout="")
        runner.results[("cat", _SSHD_CONFIG_PATH)] = _ok(stdout="")
        manager = MacosSshServerConfigurationManager(
            runner=runner,
            config=MacosSshServerConfigurationManagerConfig(
                elevated=elevated,
            ),
        )
        manager.add_authorized_key(user="alice", key=line)
        manager.set_sshd_setting(keyword="PermitRootLogin", value="no")

        cat_calls = [c for c in runner.calls if c["args"][0] == "cat"]
        testbase.assert_equal(len(cat_calls), 2)
        for call in cat_calls:
            testbase.assert_equal(call["elevated"], elevated)
    return


def test_read_verbs_still_never_elevate():
    """
        MYT-191 / D38: read verbs keep ``elevated=False``.
    """
    runner = _MockCommandRunner()
    runner.results[("cat", _AUTHORIZED_KEYS_PATH)] = _ok(stdout="")
    runner.results[("cat", _SSHD_CONFIG_PATH)] = _ok(stdout="")
    manager = MacosSshServerConfigurationManager(
        runner=runner,
        config=MacosSshServerConfigurationManagerConfig(elevated=True),
    )
    manager.list_authorized_keys(user="alice")
    manager.list_sshd_settings()

    testbase.assert_true(len(runner.calls) >= 2)
    for call in runner.calls:
        testbase.assert_equal(call["elevated"], False)
    return

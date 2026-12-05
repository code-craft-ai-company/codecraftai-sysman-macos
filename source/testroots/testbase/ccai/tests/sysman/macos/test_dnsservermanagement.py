"""
    Tests for :class:`MacosDnsServerManager`.

    All tests use a ``_MockCommandRunner`` that records every
    ``run`` call and returns pre-seeded :class:`RunResult` values
    keyed by argv tuple.  No live BIND invocations.
"""

from dataclasses import dataclass, field
from typing import Callable, Optional

from ccai import testbase

from ccai.interfaces.icommandrunner import RunResult

from ccai.sysman.macos.dnsservermanagement import (
    MacosDnsActionStatus,
    MacosDnsManagerConfig,
    MacosDnsQueryError,
    MacosDnsRecordSpec,
    MacosDnsServerManager,
    MacosDnsZoneInfo,
    MacosDnsZoneSpec,
    MacosDnsZoneStatus,
    _bump_soa_serial,
    _parse_zone_records,
    _render_initial_zone_file,
    _render_record_line,
    _render_zone_block,
)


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
            "env": env,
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


def _seed_test_dash_e(
    runner: _MockCommandRunner,
    *,
    path: str,
    exists: bool,
) -> None:
    if exists:
        result = RunResult(exit_code=0, stdout="", stderr="")
    else:
        result = RunResult(exit_code=1, stdout="", stderr="")
    runner.results[("test", "-e", path)] = result
    return


def _seed_cat(
    runner: _MockCommandRunner,
    *,
    path: str,
    body: Optional[str],
) -> None:
    if body is None:
        result = RunResult(
            exit_code=1, stdout="", stderr="No such file",
        )
    else:
        result = RunResult(exit_code=0, stdout=body, stderr="")
    runner.results[("cat", path)] = result
    return


# ----------------------------------------------------------------------
# add_zone
# ----------------------------------------------------------------------


def test_add_zone_invokes_rndc():
    """
        add_zone tees the zone block to ``/etc/named.conf``,
        tees the zone-data file to ``/var/named/db.<name>``,
        validates with ``named-checkconf`` /
        ``named-checkzone``, and dispatches ``rndc reconfig``.
    """
    runner = _MockCommandRunner()
    runner.default_result = RunResult(exit_code=0, stdout="", stderr="")
    _seed_cat(runner, path="/etc/named.conf", body="")
    _seed_test_dash_e(
        runner,
        path="/var/named/db.example.com",
        exists=False,
    )

    config = MacosDnsManagerConfig(elevated=True)
    manager = MacosDnsServerManager(runner=runner, config=config)
    spec = MacosDnsZoneSpec(name="example.com", zone_type="primary")
    result = manager.add_zone(name="example.com", spec=spec)
    testbase.assert_equal(
        result.status, MacosDnsActionStatus.SUCCESS,
    )

    tee_calls = [
        call for call in runner.calls
        if len(call["args"]) >= 1 and call["args"][0] == "tee"
    ]
    testbase.assert_equal(len(tee_calls), 2)
    tee_targets = [call["args"][1] for call in tee_calls]
    testbase.assert_equal("/etc/named.conf" in tee_targets, True)
    testbase.assert_equal(
        "/var/named/db.example.com" in tee_targets, True,
    )
    rndc_calls = [
        call for call in runner.calls
        if call["args"] == ["rndc", "reconfig"]
    ]
    testbase.assert_equal(len(rndc_calls), 1)
    testbase.assert_equal(rndc_calls[0]["elevated"], True)
    return


def test_add_zone_skipped_when_present():
    """
        add_zone returns SKIPPED when the sentinel block AND the
        zone-data file already exist.
    """
    runner = _MockCommandRunner()
    spec = MacosDnsZoneSpec(name="example.com", zone_type="primary")
    zone_file_path = "/var/named/db.example.com"
    zone_block = _render_zone_block(
        name="example.com", spec=spec, zone_file_path=zone_file_path,
    )
    existing_local = (
        "# >>> codecraftai-zone:example.com >>>\n"
        + zone_block
        + "# <<< codecraftai-zone:example.com <<<\n"
    )
    _seed_cat(runner, path="/etc/named.conf", body=existing_local)
    _seed_test_dash_e(runner, path=zone_file_path, exists=True)

    manager = MacosDnsServerManager(
        runner=runner, config=MacosDnsManagerConfig(),
    )
    result = manager.add_zone(name="example.com", spec=spec)
    testbase.assert_equal(
        result.status, MacosDnsActionStatus.SKIPPED,
    )
    tee_calls = [
        call for call in runner.calls
        if call["args"][0] == "tee"
    ]
    testbase.assert_equal(len(tee_calls), 0)
    return


def test_add_zone_dry_run():
    """
        With ``dry_run=True`` add_zone records the intended
        argv but does not invoke ``tee`` or ``rndc``.
    """
    runner = _MockCommandRunner()
    config = MacosDnsManagerConfig(dry_run=True)
    manager = MacosDnsServerManager(runner=runner, config=config)
    spec = MacosDnsZoneSpec(name="example.com")
    result = manager.add_zone(name="example.com", spec=spec)
    testbase.assert_equal(
        result.status, MacosDnsActionStatus.DRY_RUN,
    )
    tee_calls = [
        call for call in runner.calls
        if call["args"][0] == "tee"
    ]
    testbase.assert_equal(len(tee_calls), 0)
    rndc_calls = [
        call for call in runner.calls
        if call["args"][0] == "rndc"
    ]
    testbase.assert_equal(len(rndc_calls), 0)
    return


# ----------------------------------------------------------------------
# remove_zone
# ----------------------------------------------------------------------


def test_remove_zone_invokes_rndc():
    """
        remove_zone strips the sentinel block via tee, deletes
        the zone-data file via rm, validates, and dispatches
        ``rndc reconfig``.
    """
    runner = _MockCommandRunner()
    runner.default_result = RunResult(exit_code=0, stdout="", stderr="")

    spec = MacosDnsZoneSpec(name="example.com")
    zone_block = _render_zone_block(
        name="example.com",
        spec=spec,
        zone_file_path="/var/named/db.example.com",
    )
    existing_local = (
        "# >>> codecraftai-zone:example.com >>>\n"
        + zone_block
        + "# <<< codecraftai-zone:example.com <<<\n"
    )
    _seed_cat(runner, path="/etc/named.conf", body=existing_local)
    _seed_test_dash_e(
        runner,
        path="/var/named/db.example.com",
        exists=True,
    )

    config = MacosDnsManagerConfig(elevated=True)
    manager = MacosDnsServerManager(runner=runner, config=config)
    result = manager.remove_zone(name="example.com")
    testbase.assert_equal(
        result.status, MacosDnsActionStatus.SUCCESS,
    )
    rm_calls = [
        call for call in runner.calls
        if call["args"][0] == "rm"
    ]
    testbase.assert_equal(len(rm_calls), 1)
    testbase.assert_equal(
        rm_calls[0]["args"], ["rm", "-f", "/var/named/db.example.com"],
    )
    return


def test_remove_zone_skipped_when_absent():
    """
        remove_zone returns SKIPPED when neither the sentinel
        block nor the zone-data file is present.
    """
    runner = _MockCommandRunner()
    _seed_cat(runner, path="/etc/named.conf", body="")
    _seed_test_dash_e(
        runner, path="/var/named/db.ghost.com", exists=False,
    )

    manager = MacosDnsServerManager(
        runner=runner, config=MacosDnsManagerConfig(),
    )
    result = manager.remove_zone(name="ghost.com")
    testbase.assert_equal(
        result.status, MacosDnsActionStatus.SKIPPED,
    )
    rm_calls = [
        call for call in runner.calls
        if call["args"][0] == "rm"
    ]
    testbase.assert_equal(len(rm_calls), 0)
    return


# ----------------------------------------------------------------------
# list_zones
# ----------------------------------------------------------------------


def test_list_zones_parses_named_conf_output():
    """
        list_zones returns one row per managed sentinel block
        plus rows for any operator-authored zones surfaced by
        ``named-checkconf -p``.
    """
    runner = _MockCommandRunner()
    runner.default_result = RunResult(exit_code=0, stdout="", stderr="")
    spec = MacosDnsZoneSpec(name="example.com")
    zone_block = _render_zone_block(
        name="example.com",
        spec=spec,
        zone_file_path="/var/named/db.example.com",
    )
    existing_local = (
        "# >>> codecraftai-zone:example.com >>>\n"
        + zone_block
        + "# <<< codecraftai-zone:example.com <<<\n"
    )
    _seed_cat(runner, path="/etc/named.conf", body=existing_local)
    _seed_cat(
        runner,
        path="/var/named/db.example.com",
        body=_render_initial_zone_file(name="example.com"),
    )

    runner.results[("named-checkconf", "-p")] = RunResult(
        exit_code=0,
        stdout=(
            "zone \"localhost\" {\n"
            "    type master;\n"
            "    file \"/var/named/localhost.zone\";\n"
            "};\n"
            "zone \"example.com\" {\n"
            "    type master;\n"
            "    file \"/var/named/db.example.com\";\n"
            "};\n"
        ),
        stderr="",
    )

    manager = MacosDnsServerManager(
        runner=runner, config=MacosDnsManagerConfig(),
    )
    rows = manager.list_zones()
    testbase.assert_equal(len(rows) >= 2, True)
    by_name = {row.name: row for row in rows}
    testbase.assert_equal(
        isinstance(by_name["example.com"], MacosDnsZoneInfo), True,
    )
    testbase.assert_equal(by_name["example.com"].is_active, True)
    testbase.assert_equal(by_name["localhost"].is_active, False)
    return


# ----------------------------------------------------------------------
# add_record
# ----------------------------------------------------------------------


def test_add_record_invokes_rndc():
    """
        add_record reads the zone file, appends the rendered
        line, bumps the SOA serial, writes via tee, and
        dispatches ``rndc reload <zone>``.
    """
    runner = _MockCommandRunner()
    runner.default_result = RunResult(exit_code=0, stdout="", stderr="")
    starting_body = _render_initial_zone_file(name="example.com")
    _seed_cat(
        runner,
        path="/var/named/db.example.com",
        body=starting_body,
    )

    config = MacosDnsManagerConfig(elevated=True)
    manager = MacosDnsServerManager(runner=runner, config=config)
    record = MacosDnsRecordSpec(
        name="www", record_type="A", value="203.0.113.5", ttl=300,
    )
    result = manager.add_record(zone="example.com", record=record)
    testbase.assert_equal(
        result.status, MacosDnsActionStatus.SUCCESS,
    )
    tee_calls = [
        call for call in runner.calls
        if call["args"][0] == "tee"
    ]
    testbase.assert_equal(len(tee_calls), 1)
    testbase.assert_equal(
        tee_calls[0]["args"], ["tee", "/var/named/db.example.com"],
    )
    testbase.assert_equal(
        "www 300 IN A 203.0.113.5" in tee_calls[0]["stdin"], True,
    )
    reload_calls = [
        call for call in runner.calls
        if call["args"] == ["rndc", "reload", "example.com"]
    ]
    testbase.assert_equal(len(reload_calls), 1)
    return


def test_add_record_skipped_when_present():
    """
        add_record returns SKIPPED when an identical record is
        already on disk.
    """
    runner = _MockCommandRunner()
    record = MacosDnsRecordSpec(
        name="www", record_type="A", value="203.0.113.5",
    )
    record_line = _render_record_line(record=record)
    starting_body = (
        _render_initial_zone_file(name="example.com")
        + record_line + "\n"
    )
    _seed_cat(
        runner,
        path="/var/named/db.example.com",
        body=starting_body,
    )

    manager = MacosDnsServerManager(
        runner=runner, config=MacosDnsManagerConfig(),
    )
    result = manager.add_record(zone="example.com", record=record)
    testbase.assert_equal(
        result.status, MacosDnsActionStatus.SKIPPED,
    )
    tee_calls = [
        call for call in runner.calls
        if call["args"][0] == "tee"
    ]
    testbase.assert_equal(len(tee_calls), 0)
    return


# ----------------------------------------------------------------------
# remove_record
# ----------------------------------------------------------------------


def test_remove_record_invokes_rndc():
    """
        remove_record drops the matching line, bumps the SOA
        serial, writes via tee, and dispatches
        ``rndc reload <zone>``.
    """
    runner = _MockCommandRunner()
    runner.default_result = RunResult(exit_code=0, stdout="", stderr="")
    record = MacosDnsRecordSpec(
        name="www", record_type="A", value="203.0.113.5",
    )
    starting_body = (
        _render_initial_zone_file(name="example.com")
        + _render_record_line(record=record) + "\n"
    )
    _seed_cat(
        runner,
        path="/var/named/db.example.com",
        body=starting_body,
    )

    config = MacosDnsManagerConfig(elevated=True)
    manager = MacosDnsServerManager(runner=runner, config=config)
    result = manager.remove_record(zone="example.com", record=record)
    testbase.assert_equal(
        result.status, MacosDnsActionStatus.SUCCESS,
    )
    tee_calls = [
        call for call in runner.calls
        if call["args"][0] == "tee"
    ]
    testbase.assert_equal(len(tee_calls), 1)
    new_body = tee_calls[0]["stdin"]
    testbase.assert_equal("203.0.113.5" in new_body, False)
    reload_calls = [
        call for call in runner.calls
        if call["args"] == ["rndc", "reload", "example.com"]
    ]
    testbase.assert_equal(len(reload_calls), 1)
    return


# ----------------------------------------------------------------------
# list_records
# ----------------------------------------------------------------------


def test_list_records_parses_zone_file_output():
    """
        list_records parses A, AAAA, CNAME, and TXT records.
    """
    runner = _MockCommandRunner()
    body_lines: list = []
    body_lines.append("$TTL 3600")
    body_lines.append(
        "@ IN SOA ns1.example.com. hostmaster.example.com. (",
    )
    body_lines.append("    2024042400        ; Serial")
    body_lines.append("    3600              ; Refresh")
    body_lines.append("    600               ; Retry")
    body_lines.append("    1209600           ; Expire")
    body_lines.append("    86400 )           ; Minimum")
    body_lines.append("@ IN NS ns1.example.com.")
    body_lines.append("www IN A 203.0.113.5")
    body_lines.append("ipv6 IN AAAA 2001:db8::1")
    body_lines.append("alias IN CNAME www")
    body_lines.append("@ IN TXT \"v=spf1 -all\"")
    body_text = "\n".join(body_lines) + "\n"

    _seed_cat(
        runner,
        path="/var/named/db.example.com",
        body=body_text,
    )

    manager = MacosDnsServerManager(
        runner=runner, config=MacosDnsManagerConfig(),
    )
    records = manager.list_records(zone="example.com")
    by_type: dict = {}
    for record in records:
        by_type.setdefault(record.record_type, []).append(record)

    testbase.assert_equal("A" in by_type, True)
    testbase.assert_equal(by_type["A"][0].value, "203.0.113.5")
    testbase.assert_equal("AAAA" in by_type, True)
    testbase.assert_equal("CNAME" in by_type, True)
    testbase.assert_equal("TXT" in by_type, True)
    return


# ----------------------------------------------------------------------
# reload_zone / get_zone_status
# ----------------------------------------------------------------------


def test_reload_zone_invokes_rndc():
    """
        reload_zone dispatches ``rndc reload <zone>``.
    """
    runner = _MockCommandRunner()
    runner.default_result = RunResult(exit_code=0, stdout="", stderr="")
    config = MacosDnsManagerConfig(elevated=True)
    manager = MacosDnsServerManager(runner=runner, config=config)
    result = manager.reload_zone(name="example.com")
    testbase.assert_equal(
        result.status, MacosDnsActionStatus.SUCCESS,
    )
    reload_calls = [
        call for call in runner.calls
        if call["args"] == ["rndc", "reload", "example.com"]
    ]
    testbase.assert_equal(len(reload_calls), 1)
    testbase.assert_equal(reload_calls[0]["elevated"], True)
    return


def test_get_zone_status_parses_rndc_output():
    """
        get_zone_status parses the ``rndc zonestatus`` output.
    """
    runner = _MockCommandRunner()
    runner.results[("rndc", "zonestatus", "example.com")] = RunResult(
        exit_code=0,
        stdout=(
            "name: example.com\n"
            "type: master\n"
            "files: /var/named/db.example.com\n"
            "serial: 2024042401\n"
            "loaded: Wed, 24 Apr 2024 12:00:00 GMT\n"
        ),
        stderr="",
    )

    manager = MacosDnsServerManager(
        runner=runner, config=MacosDnsManagerConfig(),
    )
    status = manager.get_zone_status(name="example.com")
    testbase.assert_equal(
        isinstance(status, MacosDnsZoneStatus), True,
    )
    testbase.assert_equal(status.is_loaded, True)
    testbase.assert_equal(status.serial, 2024042401)
    return


# ----------------------------------------------------------------------
# Elevation / failure
# ----------------------------------------------------------------------


def test_writes_elevate():
    """
        With ``elevated=True``, every write dispatch sets
        ``elevated=True`` on the runner call.
    """
    runner = _MockCommandRunner()
    runner.default_result = RunResult(exit_code=0, stdout="", stderr="")
    _seed_cat(runner, path="/etc/named.conf", body="")
    _seed_test_dash_e(
        runner, path="/var/named/db.example.com", exists=False,
    )

    config = MacosDnsManagerConfig(elevated=True)
    manager = MacosDnsServerManager(runner=runner, config=config)
    spec = MacosDnsZoneSpec(name="example.com")
    manager.add_zone(name="example.com", spec=spec)

    tee_calls = [
        call for call in runner.calls
        if call["args"][0] == "tee"
    ]
    testbase.assert_equal(len(tee_calls) >= 1, True)
    for call in tee_calls:
        testbase.assert_equal(call["elevated"], True)

    rndc_calls = [
        call for call in runner.calls
        if call["args"] == ["rndc", "reconfig"]
    ]
    testbase.assert_equal(len(rndc_calls), 1)
    testbase.assert_equal(rndc_calls[0]["elevated"], True)
    return


def test_reads_never_elevate():
    """
        Read verbs (and their ``cat``, ``test -e``,
        ``named-checkconf -p``, ``rndc zonestatus`` calls) never
        elevate (D38: only reads that feed a write elevate).
    """
    runner = _MockCommandRunner()
    runner.default_result = RunResult(exit_code=0, stdout="", stderr="")
    config = MacosDnsManagerConfig(elevated=True)
    manager = MacosDnsServerManager(runner=runner, config=config)

    runner.results[("named-checkconf", "-p")] = RunResult(
        exit_code=0, stdout="", stderr="",
    )
    runner.results[("rndc", "zonestatus", "example.com")] = RunResult(
        exit_code=0, stdout="name: example.com\n", stderr="",
    )

    manager.list_zones()
    manager.list_records(zone="example.com")
    manager.get_zone_status(name="example.com")

    read_argv0_first = ("cat", "test", "named-checkconf")
    for call in runner.calls:
        argv0 = call["args"][0]
        if argv0 in read_argv0_first:
            testbase.assert_equal(call["elevated"], False)
        if (
            len(call["args"]) >= 2
            and call["args"][0] == "rndc"
            and call["args"][1] == "zonestatus"
        ):
            testbase.assert_equal(call["elevated"], False)
    return


def test_failed_command_surfaces_stderr():
    """
        When tee returns non-zero the manager surfaces the
        exit code and stderr.
    """
    runner = _MockCommandRunner()
    _seed_cat(runner, path="/etc/named.conf", body="")
    _seed_test_dash_e(
        runner, path="/var/named/db.example.com", exists=False,
    )
    runner.results[("tee", "/etc/named.conf")] = RunResult(
        exit_code=2, stdout="", stderr="permission denied",
    )

    manager = MacosDnsServerManager(
        runner=runner, config=MacosDnsManagerConfig(),
    )
    spec = MacosDnsZoneSpec(name="example.com")
    result = manager.add_zone(name="example.com", spec=spec)
    testbase.assert_equal(
        result.status, MacosDnsActionStatus.FAILED,
    )
    testbase.assert_equal(result.exit_code, 2)
    testbase.assert_equal(result.stderr, "permission denied")
    return


def test_list_zones_raises_on_unexpected_failure():
    """
        list_zones raises MacosDnsQueryError when
        ``named-checkconf -p`` exits non-zero with non-empty
        stderr.
    """
    runner = _MockCommandRunner()
    _seed_cat(runner, path="/etc/named.conf", body="")
    runner.results[("named-checkconf", "-p")] = RunResult(
        exit_code=1, stdout="", stderr="syntax error",
    )

    manager = MacosDnsServerManager(
        runner=runner, config=MacosDnsManagerConfig(),
    )
    raised = False
    try:
        manager.list_zones()
    except MacosDnsQueryError:
        raised = True
    testbase.assert_equal(raised, True)
    return


def test_render_record_line_supports_priority():
    """
        The renderer emits the priority field as the leading
        rdata token for MX records.
    """
    record = MacosDnsRecordSpec(
        name="@",
        record_type="MX",
        value="mail.example.com.",
        priority=10,
    )
    line = _render_record_line(record=record)
    testbase.assert_equal(
        "@ IN MX 10 mail.example.com." in line, True,
    )
    return


def test_parse_zone_records_round_trip():
    """
        Records survive a render-then-parse cycle.
    """
    record = MacosDnsRecordSpec(
        name="www", record_type="A", value="203.0.113.5", ttl=300,
    )
    body = (
        _render_initial_zone_file(name="example.com")
        + _render_record_line(record=record) + "\n"
    )
    parsed = _parse_zone_records(content=body)
    found = False
    for entry in parsed:
        if (
            entry.name == "www"
            and entry.record_type == "A"
            and entry.value == "203.0.113.5"
        ):
            found = True
    testbase.assert_equal(found, True)
    return


def test_bump_soa_serial_increments_when_today():
    """
        _bump_soa_serial increments the existing serial when it
        already targets a date >= today.
    """
    body = (
        "@ IN SOA ns1.example.com. hostmaster.example.com. (\n"
        "    9999999999      ; Serial\n"
        "    3600            ; Refresh\n"
        "    600             ; Retry\n"
        "    1209600         ; Expire\n"
        "    86400 )         ; Minimum\n"
    )
    new_body = _bump_soa_serial(content=body)
    testbase.assert_equal("9999999999" in new_body, False)
    return


# ----------------------------------------------------------------------
# MYT-191: named.conf is never rewritten from a failed read
# ----------------------------------------------------------------------


def test_zone_verbs_fail_when_named_conf_cannot_be_read():
    """
        MYT-191: add_zone / remove_zone do not rewrite ``named.conf``
        when its current content could not be read.
    """
    runner = _MockCommandRunner()
    runner.default_result = RunResult(exit_code=0, stdout="", stderr="")
    runner.results[("cat", "/etc/named.conf")] = RunResult(
        exit_code=1, stdout="",
        stderr="cat: /etc/named.conf: Permission denied",
    )

    manager = MacosDnsServerManager(
        runner=runner, config=MacosDnsManagerConfig(elevated=True),
    )
    spec = MacosDnsZoneSpec(name="example.test")
    added = manager.add_zone(name="example.test", spec=spec)
    removed = manager.remove_zone(name="example.test")

    for result in [added, removed]:
        testbase.assert_equal(result.status, MacosDnsActionStatus.FAILED)
        testbase.assert_equal(result.command, ["cat", "/etc/named.conf"])
        testbase.assert_true("Permission denied" in result.stderr)

    writes = [
        call for call in runner.calls
        if call["args"][0] in ("tee", "rm")
    ]
    testbase.assert_equal(writes, [])
    return


# ----------------------------------------------------------------------
# MYT-191 (D38): reads and probes that feed a write use its elevation
# ----------------------------------------------------------------------


def test_write_verb_reads_use_the_write_elevation():
    """
        MYT-191: the ``cat`` / ``test -e`` calls inside add_zone,
        remove_zone, add_record and remove_record run with
        ``config.elevated``.
    """
    for elevated in [True, False]:
        runner = _MockCommandRunner()
        runner.default_result = RunResult(exit_code=0, stdout="", stderr="")
        _seed_cat(runner, path="/etc/named.conf", body="")
        _seed_test_dash_e(
            runner, path="/var/named/db.example.com", exists=False,
        )
        _seed_cat(
            runner,
            path="/var/named/db.example.com",
            body=_render_initial_zone_file(name="example.com"),
        )
        manager = MacosDnsServerManager(
            runner=runner, config=MacosDnsManagerConfig(elevated=elevated),
        )
        record = MacosDnsRecordSpec(
            name="www", record_type="A", value="192.0.2.10",
        )
        manager.add_zone(
            name="example.com", spec=MacosDnsZoneSpec(name="example.com"),
        )
        manager.remove_zone(name="example.com")
        manager.add_record(zone="example.com", record=record)
        manager.remove_record(zone="example.com", record=record)

        probes = [
            call for call in runner.calls
            if call["args"][0] in ("cat", "test")
        ]
        testbase.assert_true(len(probes) >= 6)
        for call in probes:
            testbase.assert_equal(call["elevated"], elevated)
    return


# ----------------------------------------------------------------------
# MYT-631 (D38): ns1 glue record and rollback of a rejected add_zone
# ----------------------------------------------------------------------


def test_initial_zone_file_has_an_address_record_for_ns1():
    """
        MYT-631: the seeded zone carries ``ns1 IN A`` (or ``AAAA``) so
        BIND's in-zone NS integrity check passes.
    """
    body = _render_initial_zone_file(name="example.test")
    testbase.assert_true(
        "@       IN      NS      ns1.example.test.\n" in body,
    )
    testbase.assert_true(body.endswith("ns1     IN      A       127.0.0.1\n"))

    body = _render_initial_zone_file(
        name="example.test", name_server_address="192.0.2.53",
    )
    testbase.assert_true(body.endswith("ns1     IN      A       192.0.2.53\n"))

    body = _render_initial_zone_file(
        name="example.test", name_server_address="2001:db8::53",
    )
    testbase.assert_true(
        body.endswith("ns1     IN      AAAA       2001:db8::53\n"),
    )
    return


def test_add_zone_writes_the_spec_name_server_address():
    """
        MYT-631: add_zone renders ``spec.name_server_address`` into the
        zone file and refuses a value that is not an address.
    """
    runner = _MockCommandRunner()
    runner.default_result = RunResult(exit_code=0, stdout="", stderr="")
    _seed_cat(runner, path="/etc/named.conf", body="")
    _seed_test_dash_e(runner, path="/var/named/db.example.test", exists=False)
    manager = MacosDnsServerManager(
        runner=runner, config=MacosDnsManagerConfig(elevated=True),
    )
    spec = MacosDnsZoneSpec(
        name="example.test", name_server_address="192.0.2.53",
    )
    result = manager.add_zone(name="example.test", spec=spec)
    testbase.assert_equal(result.status, MacosDnsActionStatus.SUCCESS)
    zone_writes = [
        call for call in runner.calls
        if call["args"] == ["tee", "/var/named/db.example.test"]
    ]
    testbase.assert_true(
        "ns1     IN      A       192.0.2.53\n" in zone_writes[0]["stdin"],
    )

    runner = _MockCommandRunner()
    manager = MacosDnsServerManager(
        runner=runner, config=MacosDnsManagerConfig(elevated=True),
    )
    spec = MacosDnsZoneSpec(
        name="example.test", name_server_address="1.2.3.4\nevil IN A 6.6.6.6",
    )
    result = manager.add_zone(name="example.test", spec=spec)
    testbase.assert_equal(result.status, MacosDnsActionStatus.FAILED)
    testbase.assert_equal(
        result.stderr, "spec.name_server_address must be an IP address",
    )
    testbase.assert_equal(runner.calls, [])
    return


def test_add_zone_rolls_back_a_rejected_new_zone():
    """
        MYT-631: when named-checkzone rejects the new zone, the
        rejected files are kept as ``*.rejected``, named.conf gets its
        previous content back, the created zone file is removed and
        ``rndc reconfig`` is not run.
    """
    previous_conf = "options { directory \"/var/named\"; };\n"
    zone_path = "/var/named/db.example.test"
    runner = _MockCommandRunner()
    runner.default_result = RunResult(exit_code=0, stdout="", stderr="")
    _seed_cat(runner, path="/etc/named.conf", body=previous_conf)
    _seed_test_dash_e(runner, path=zone_path, exists=False)
    runner.results[("named-checkzone", "example.test", zone_path)] = RunResult(
        exit_code=1, stdout="", stderr="zone example.test/IN: not loaded",
    )

    manager = MacosDnsServerManager(
        runner=runner, config=MacosDnsManagerConfig(elevated=True),
    )
    result = manager.add_zone(
        name="example.test", spec=MacosDnsZoneSpec(name="example.test"),
    )

    testbase.assert_equal(result.status, MacosDnsActionStatus.FAILED)
    testbase.assert_true("named-checkzone failed" in result.stderr)
    after_check = []
    seen_check = False
    for call in runner.calls:
        if call["args"][0] == "named-checkzone":
            seen_check = True
            continue
        if seen_check:
            after_check.append(call)
    testbase.assert_equal(
        [call["args"] for call in after_check],
        [
            ["tee", "/etc/named.conf.rejected"],
            ["tee", zone_path + ".rejected"],
            ["tee", "/etc/named.conf"],
            ["rm", "-f", zone_path],
        ],
    )
    for call in after_check:
        testbase.assert_equal(call["elevated"], True)
    testbase.assert_true(
        "codecraftai-zone:example.test" in after_check[0]["stdin"],
    )
    testbase.assert_true("SOA" in after_check[1]["stdin"])
    testbase.assert_equal(after_check[2]["stdin"], previous_conf)
    reconfig = [c for c in runner.calls if c["args"][0] == "rndc"]
    testbase.assert_equal(reconfig, [])
    return


def test_add_zone_restores_a_previous_zone_file_when_rejected():
    """
        MYT-631: when the zone file existed before add_zone (block
        missing), a rejected configuration puts its previous content
        back instead of removing it.
    """
    zone_path = "/var/named/db.example.test"
    previous_zone = "; hand-written\n@ IN SOA a. b. ( 1 2 3 4 5 )\n"
    runner = _MockCommandRunner()
    runner.default_result = RunResult(exit_code=0, stdout="", stderr="")
    _seed_cat(runner, path="/etc/named.conf", body="")
    _seed_cat(runner, path=zone_path, body=previous_zone)
    _seed_test_dash_e(runner, path=zone_path, exists=True)
    runner.results[("named-checkconf",)] = RunResult(
        exit_code=1, stdout="", stderr="syntax error",
    )

    manager = MacosDnsServerManager(
        runner=runner, config=MacosDnsManagerConfig(elevated=True),
    )
    result = manager.add_zone(
        name="example.test", spec=MacosDnsZoneSpec(name="example.test"),
    )

    testbase.assert_equal(result.status, MacosDnsActionStatus.FAILED)
    zone_writes = [
        call for call in runner.calls if call["args"] == ["tee", zone_path]
    ]
    testbase.assert_equal(len(zone_writes), 2)
    testbase.assert_equal(zone_writes[-1]["stdin"], previous_zone)
    removals = [call for call in runner.calls if call["args"][0] == "rm"]
    testbase.assert_equal(removals, [])
    return


def test_add_zone_reports_a_failed_rollback():
    """
        MYT-631: a rollback step that fails is named in the FAILED
        message.
    """
    zone_path = "/var/named/db.example.test"
    runner = _MockCommandRunner()
    runner.default_result = RunResult(exit_code=0, stdout="", stderr="")
    _seed_cat(runner, path="/etc/named.conf", body="")
    _seed_test_dash_e(runner, path=zone_path, exists=False)
    runner.results[("named-checkzone", "example.test", zone_path)] = RunResult(
        exit_code=1, stdout="", stderr="bad zone",
    )
    runner.results[("rm", "-f", zone_path)] = RunResult(
        exit_code=1, stdout="", stderr="rm: busy",
    )

    manager = MacosDnsServerManager(
        runner=runner, config=MacosDnsManagerConfig(elevated=True),
    )
    result = manager.add_zone(
        name="example.test", spec=MacosDnsZoneSpec(name="example.test"),
    )

    testbase.assert_equal(result.status, MacosDnsActionStatus.FAILED)
    testbase.assert_true(
        "rollback of the zone file failed: rm: busy" in result.stderr,
    )
    return

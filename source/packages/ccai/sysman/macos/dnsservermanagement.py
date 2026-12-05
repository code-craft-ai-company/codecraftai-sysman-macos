"""
    macOS dns-server-management feature.

    Implements the cross-OS dns-server-management contract for
    macOS using the BIND 9 daemon (``named``) that ships with
    macOS.  Apple has shipped BIND in the base OS for over a
    decade — even on Apple Silicon — and exposes the daemon as
    a launchd service rather than as a systemd unit.  Every
    verb is dispatched through the injected
    :class:`ICommandRunner` so the manager works identically
    under local and SSH execution.

    Verb / tool mapping:

    +---------------------+-------------------------------------------+
    | Verb                | macOS tool                                |
    +=====================+===========================================+
    | ``add_zone``        | append sentinel-bracketed ``zone {}``     |
    |                     | block to ``/etc/named.conf`` (single-     |
    |                     | file convention) + render zone-data file  |
    |                     | at ``/var/named/db.<name>``, validate     |
    |                     | with ``named-checkconf`` /                |
    |                     | ``named-checkzone``, then                 |
    |                     | ``rndc reconfig``.                        |
    +---------------------+-------------------------------------------+
    | ``remove_zone``     | strip sentinel-bracketed block from       |
    |                     | ``named.conf`` + ``rm`` zone file +       |
    |                     | ``rndc reconfig``.                        |
    +---------------------+-------------------------------------------+
    | ``list_zones``      | parse sentinel-bracketed blocks from      |
    |                     | ``named.conf``;                           |
    |                     | ``named-checkconf -p`` for the full set.  |
    +---------------------+-------------------------------------------+
    | ``add_record`` /    | edit zone-data file, bump SOA serial,     |
    | ``remove_record``   | dispatch ``rndc reload <zone>``.          |
    +---------------------+-------------------------------------------+
    | ``list_records``    | ``cat`` zone-data file then parse.        |
    +---------------------+-------------------------------------------+
    | ``reload_zone``     | ``rndc reload <zone>`` (unconditional).   |
    +---------------------+-------------------------------------------+
    | ``get_zone_status`` | ``rndc zonestatus <zone>`` then parse.    |
    +---------------------+-------------------------------------------+

    macOS BIND-vs-Server.app paths:
        Two layouts are common on macOS:

        * The base-OS BIND that Apple ships uses
          ``/etc/named.conf`` (single-file convention) and
          ``/var/named/`` for zone-data files.  The launchd
          service label is ``org.isc.named``.
        * macOS Server.app (sold separately) installs its own
          BIND under ``/Library/Server/named/`` with a
          parallel ``/Library/Server/named/named.conf``.  The
          launchd label there is the same
          (``org.isc.named``) but the
          ``service_domain`` is ``system`` for stock BIND and
          ``system/com.apple.serverd`` for Server.app's
          managed variant.

        The defaults target the base-OS BIND.  Operators
        running Server.app must override the
        ``MacosDnsManagerConfig`` paths — the manager itself
        does not auto-detect.

    File I/O policy:
        Reads use ``cat``; writes use ``tee`` with the new
        content on stdin; deletions use ``rm``.  This module
        does NOT consume an :class:`IFileOperator`.

    SOA serial bumping:
        Same as the Ubuntu manager: every successful
        :meth:`MacosDnsServerManager.add_record` /
        :meth:`MacosDnsServerManager.remove_record` rewrites
        the SOA record's serial to today's ``YYYYMMDDNN``
        value (with ``NN`` incremented when an existing
        serial already targets today).

    Idempotency:
        * ``add_zone``: when the rendered zone-data file
          already exists AND the ``named.conf`` block already
          contains the canonical ``zone {}`` declaration, the
          verb returns ``SKIPPED``.
        * ``remove_zone``: when neither the zone file nor the
          ``named.conf`` block is present, the verb returns
          ``SKIPPED``.
        * ``add_record``: when an identical record (same
          name, type, value) is already present, the verb
          returns ``SKIPPED``.
        * ``remove_record``: when no matching record is on
          disk, the verb returns ``SKIPPED``.
        * ``reload_zone`` and ``get_zone_status`` never skip.

    Elevation policy:
        Write verbs (``add_zone``, ``remove_zone``,
        ``add_record``, ``remove_record``, ``reload_zone``)
        honour ``config.elevated``, and so do the reads and
        probes that feed them (``cat`` / ``test -e`` of
        ``named.conf`` and the zone file).  Read verbs
        (``list_zones``, ``list_records``, ``get_zone_status``)
        never elevate.

    Failed validation (MYT-631):
        When ``named-checkconf`` / ``named-checkzone`` rejects
        what ``add_zone`` wrote, the rejected files are kept as
        ``<named.conf>.rejected`` and ``<zone file>.rejected``
        for inspection, ``named.conf`` is restored and the zone
        file is restored (or removed when the verb created it).
"""

import datetime
import os
import re

from dataclasses import dataclass
from typing import Optional

from ccai.sysman.common.featurebase import (
    ActionStatus,
    BaseFeatureManager,
    FeatureActionResult,
    FeatureConfig,
)

from ccai.sysman.macos.writesafety import (
    READ_FAILED_MESSAGE,
    read_failure_means_missing,
)


# ----------------------------------------------------------------------
# Module-level constants
# ----------------------------------------------------------------------

_CAT = "cat"
_TEE = "tee"
_RM = "rm"
_TEST = "test"
_RNDC = "rndc"
_NAMED_CHECKCONF = "named-checkconf"
_NAMED_CHECKZONE = "named-checkzone"

_DEFAULT_NAMED_CONF = "/etc/named.conf"
_DEFAULT_ZONE_DIR = "/var/named"
_DEFAULT_SERVICE_LABEL = "org.isc.named"
_DEFAULT_SERVICE_DOMAIN = "system"

_SENTINEL_OPEN_TEMPLATE = "# >>> codecraftai-zone:{name} >>>"
_SENTINEL_CLOSE_TEMPLATE = "# <<< codecraftai-zone:{name} <<<"

_DEFAULT_TTL = 3600
_DEFAULT_SOA_REFRESH = 3600
_DEFAULT_SOA_RETRY = 600
_DEFAULT_SOA_EXPIRE = 1209600
_DEFAULT_SOA_MINIMUM = 86400

# Address given to the seeded ``ns1`` name server when the zone spec
# does not carry one.  BIND refuses to load a zone whose in-zone NS
# target has no address record, so the seed must hold one (MYT-631,
# as the Ubuntu manager).
_DEFAULT_NAME_SERVER_ADDRESS = "127.0.0.1"

_ADDRESS_PATTERN = re.compile(r"^[0-9A-Fa-f:.]+\Z")

# Suffix of the copies a rejected add_zone leaves for inspection.
_REJECTED_SUFFIX = ".rejected"

_VALID_RECORD_TYPES = (
    "A", "AAAA", "CNAME", "MX", "TXT", "SRV", "PTR", "NS", "SOA",
)


MacosDnsActionStatus = ActionStatus


# ----------------------------------------------------------------------
# Data models
# ----------------------------------------------------------------------


@dataclass
class MacosDnsManagerConfig(FeatureConfig):
    """
        Configuration for :class:`MacosDnsServerManager`.

        Inherits ``dry_run`` and ``elevated`` from
        :class:`FeatureConfig`.

        :param named_conf: Path to the ``named.conf`` file.
                           Defaults to ``/etc/named.conf``
                           (Apple base-OS BIND).  Operators
                           running Server.app should override
                           to ``/Library/Server/named/named.conf``.
        :param zone_dir: Directory holding zone-data files.
                         Defaults to ``/var/named``.  Operators
                         running Server.app should override to
                         ``/Library/Server/named``.
        :param service_label: launchd service label for the
                              BIND daemon.  Defaults to
                              ``org.isc.named`` (Apple's
                              built-in BIND service).
        :param service_domain: launchd service domain for the
                               BIND daemon.  Defaults to
                               ``"system"``.  Server.app
                               managed variants live under
                               ``"system/com.apple.serverd"``.
    """
    named_conf: str = _DEFAULT_NAMED_CONF
    zone_dir: str = _DEFAULT_ZONE_DIR
    service_label: str = _DEFAULT_SERVICE_LABEL
    service_domain: str = _DEFAULT_SERVICE_DOMAIN


@dataclass
class MacosDnsActionResult(FeatureActionResult):
    """
        Result of a :class:`MacosDnsServerManager` write verb.

        :param zone: The DNS zone the action targeted, when
                     applicable.
        :param record_name: The owner-name portion of the
                            record the action targeted, when
                            applicable.
        :param message: Optional human-readable detail for
                        ``SKIPPED`` / ``FAILED`` outcomes.
    """
    zone: Optional[str] = None
    record_name: Optional[str] = None
    message: Optional[str] = None


@dataclass
class MacosDnsZoneSpec:
    """
        Declarative specification for a BIND zone on macOS.

        :param name: The zone name (e.g. ``"example.com"``).
        :param zone_type: BIND zone type token.  Defaults to
                          ``"primary"``; the renderer maps this
                          to ``master`` for compatibility with
                          Apple's older base-OS BIND
                          (``named-checkconf`` accepts both).
        :param zone_file: Optional override for the on-disk
                          zone-data file path.  When ``None``,
                          the manager uses
                          ``<zone_dir>/db.<name>``.
        :param allow_update: When ``True``, the rendered
                             ``zone {}`` declaration includes
                             ``allow-update { localhost; };``.
                             Defaults to ``False``.
        :param replication_scope: Reserved for cross-OS parity
                                  with the Windows
                                  AD-integrated zones.  macOS
                                  ignores this field.
        :param name_server_address: IPv4 or IPv6 address published
                                    for the seeded ``ns1.<name>.``
                                    name server.  When ``None`` the
                                    loopback address ``127.0.0.1``
                                    is used as a placeholder so the
                                    new zone loads; replace it with
                                    the server's real address.
    """
    name: str
    zone_type: str = "primary"
    zone_file: Optional[str] = None
    allow_update: bool = False
    replication_scope: Optional[str] = None
    name_server_address: Optional[str] = None


@dataclass
class MacosDnsZoneInfo:
    """
        One row from
        :meth:`MacosDnsServerManager.list_zones`.

        :param name: The zone name.
        :param zone_type: BIND zone type token (``"primary"``,
                          ``"secondary"``, ``"forward"``,
                          ``"stub"``).
        :param zone_file: Path to the zone-data file when
                          declared; ``None`` for forward / stub
                          zones.
        :param record_count: Number of resource records in the
                             zone-data file when the parser
                             could read it; ``None`` otherwise.
        :param is_active: True when the manager could find the
                          declaration in ``named.conf`` between
                          sentinel markers; False when the row
                          was synthesised from
                          ``named-checkconf -p`` output.
    """
    name: str
    zone_type: str
    zone_file: Optional[str]
    record_count: Optional[int]
    is_active: bool


@dataclass
class MacosDnsRecordSpec:
    """
        Declarative specification for a single resource record.

        :param name: Owner-name token (e.g. ``"www"``,
                     ``"mail"``, or ``"@"`` for the apex).
        :param record_type: One of ``"A"``, ``"AAAA"``,
                            ``"CNAME"``, ``"MX"``, ``"TXT"``,
                            ``"SRV"``, ``"PTR"``, ``"NS"``, or
                            ``"SOA"``.
        :param value: Right-hand side rdata text in canonical
                      BIND format.
        :param ttl: Optional TTL in seconds.  ``None`` falls
                    back to the zone's default TTL (``$TTL``).
        :param priority: Optional priority field for MX / SRV
                         records.  When set, the renderer emits
                         it as the leading rdata token.
    """
    name: str
    record_type: str
    value: str
    ttl: Optional[int] = None
    priority: Optional[int] = None


@dataclass
class MacosDnsRecordInfo:
    """
        One row from
        :meth:`MacosDnsServerManager.list_records`.

        :param name: Owner-name token.
        :param record_type: Record type token.
        :param value: Rdata text.
        :param ttl: TTL when the parser could extract it;
                    ``None`` otherwise.
        :param priority: Priority for MX / SRV records when the
                         parser could extract it; ``None``
                         otherwise.
        :param serial: SOA serial parsed from the SOA record;
                       ``None`` for non-SOA rows.
    """
    name: str
    record_type: str
    value: str
    ttl: Optional[int] = None
    priority: Optional[int] = None
    serial: Optional[int] = None


@dataclass
class MacosDnsZoneStatus:
    """
        Result of
        :meth:`MacosDnsServerManager.get_zone_status`.

        :param name: The zone the status describes.
        :param is_loaded: True when ``rndc zonestatus`` reports
                          the zone is loaded.
        :param serial: SOA serial parsed from the
                       ``rndc zonestatus`` output.
        :param last_loaded: ISO-8601 timestamp of the last
                            load, when reported.
        :param transferred_from: Master server address for
                                 secondary zones, when
                                 reported.
    """
    name: str
    is_loaded: bool
    serial: Optional[int] = None
    last_loaded: Optional[str] = None
    transferred_from: Optional[str] = None


class MacosDnsQueryError(Exception):
    """
        Raised when a dns-server read fails for a reason other
        than the target simply being absent.
    """

    def __init__(
        self,
        *,
        command: list,
        exit_code: Optional[int],
        stderr: str,
    ) -> None:
        """
            :param command: The argv that failed.
            :param exit_code: The runner's exit code.
            :param stderr: The runner's captured stderr.
        """
        self.command = list(command)
        self.exit_code = exit_code
        self.stderr = stderr

        err_msg_lines = ["DNS server query command failed."]
        err_msg_lines.append("    COMMAND: {}".format(" ".join(command)))
        err_msg_lines.append("    EXIT_CODE: {}".format(exit_code))
        err_msg_lines.append("    STDERR: {}".format(stderr))
        err_msg = os.linesep.join(err_msg_lines)
        super().__init__(err_msg)
        return


# ----------------------------------------------------------------------
# MacosDnsServerManager
# ----------------------------------------------------------------------


class MacosDnsServerManager(BaseFeatureManager):
    """
        macOS BIND-9 DNS-server manager.

        Every verb is dispatched through the injected
        :class:`ICommandRunner`.  File I/O is performed via
        ``cat`` / ``tee`` / ``rm`` rather than a separate file
        operator.
    """

    result_class = MacosDnsActionResult
    status_class = MacosDnsActionStatus
    feature_name = "dns-server-management"

    def __init__(
        self,
        runner,
        config: Optional[MacosDnsManagerConfig] = None,
    ) -> None:
        """
            :param runner: The command runner used by every
                           dispatch.
            :param config: Manager configuration.  Defaults to
                           a fresh
                           :class:`MacosDnsManagerConfig`
                           when omitted.
        """
        if config is None:
            config = MacosDnsManagerConfig()

        super().__init__(runner=runner, config=config)
        return

    # ------------------------------------------------------------------
    # Write verbs
    # ------------------------------------------------------------------

    def add_zone(
        self,
        name: str,
        spec: MacosDnsZoneSpec,
    ) -> MacosDnsActionResult:
        """
            Declare a new zone in ``named.conf`` and write a
            stub zone-data file.

            Idempotent: returns ``SKIPPED`` when the sentinel
            block is already present in ``named.conf`` AND the
            zone-data file already exists on disk.

            :param name: The zone name.
            :param spec: The :class:`MacosDnsZoneSpec`.

            :returns: The :class:`MacosDnsActionResult`.
        """
        cfg = self._typed_config()
        zone_file_path = self._zone_file_path(name=name, spec=spec)
        write_command = [_TEE, cfg.named_conf]

        address_problem = _find_name_server_address_problem(
            address=spec.name_server_address,
        )
        if address_problem is not None:
            failed = self._build_result(
                status=MacosDnsActionStatus.FAILED,
                zone=name,
                record_name=None,
                command=write_command,
                message=address_problem,
                stderr=address_problem,
            )
            return failed

        if self._config.dry_run:
            dry = self._build_result(
                status=MacosDnsActionStatus.DRY_RUN,
                zone=name,
                record_name=None,
                command=write_command,
            )
            return dry

        existing_local, read_failure = self._read_for_write(
            path=cfg.named_conf,
        )
        if read_failure is not None:
            failed = self._wrap_failure(
                run_result=read_failure,
                command=[_CAT, cfg.named_conf],
                zone=name,
                record_name=None,
                message=READ_FAILED_MESSAGE,
            )
            return failed

        existing_local_text = "" if existing_local is None else existing_local
        block_present = _sentinel_block_present(
            content=existing_local_text, name=name,
        )
        zone_file_present = self._path_exists(
            path=zone_file_path, elevated=self._config.elevated,
        )

        if block_present and zone_file_present:
            skipped = self._build_result(
                status=MacosDnsActionStatus.SKIPPED,
                zone=name,
                record_name=None,
                command=write_command,
                message="zone already declared and zone file present",
            )
            return skipped

        zone_block = _render_zone_block(
            name=name, spec=spec, zone_file_path=zone_file_path,
        )
        new_local = _upsert_sentinel_block(
            content=existing_local_text,
            name=name,
            block_body=zone_block,
        )

        # The zone file is rewritten below; keep its current content
        # so a rejected configuration can be rolled back (MYT-631).
        previous_zone_text: Optional[str] = None
        if zone_file_present:
            previous_zone_text, zone_read_failure = self._read_for_write(
                path=zone_file_path,
            )
            if zone_read_failure is not None:
                failed = self._wrap_failure(
                    run_result=zone_read_failure,
                    command=[_CAT, zone_file_path],
                    zone=name,
                    record_name=None,
                    message=READ_FAILED_MESSAGE,
                )
                return failed

        zone_file_body = _render_initial_zone_file(
            name=name, name_server_address=spec.name_server_address,
        )

        local_write_result = self._runner.run(
            list(write_command),
            elevated=self._config.elevated,
            stdin=new_local,
        )
        if local_write_result.exit_code != 0:
            failed = self._wrap_failure(
                run_result=local_write_result,
                command=write_command,
                zone=name,
                record_name=None,
                message="tee named.conf failed",
            )
            return failed

        zone_write_command = [_TEE, zone_file_path]
        zone_write_result = self._runner.run(
            list(zone_write_command),
            elevated=self._config.elevated,
            stdin=zone_file_body,
        )
        if zone_write_result.exit_code != 0:
            failure_message = "tee zone file failed"
            rollback_problem = self._roll_back_add_zone(
                named_conf=cfg.named_conf,
                previous_local=existing_local_text,
                zone_file_path=zone_file_path,
                previous_zone_text=previous_zone_text,
                rejected_files=None,
            )
            if rollback_problem is not None:
                failure_message = "{}; {}".format(
                    failure_message, rollback_problem,
                )
            failed = self._wrap_failure(
                run_result=zone_write_result,
                command=zone_write_command,
                zone=name,
                record_name=None,
                message=failure_message,
            )
            return failed

        # A rejected configuration is taken back out (MYT-631): left
        # in place, named would keep a stanza for a zone it refuses to
        # load and the next add_zone would report SKIPPED.  The
        # rejected files stay next to the originals as *.rejected.
        validation_failure = self._validate_configuration(
            zone_name=name, zone_file_path=zone_file_path,
        )
        if validation_failure is not None:
            rollback_problem = self._roll_back_add_zone(
                named_conf=cfg.named_conf,
                previous_local=existing_local_text,
                zone_file_path=zone_file_path,
                previous_zone_text=previous_zone_text,
                rejected_files=[
                    (cfg.named_conf, new_local),
                    (zone_file_path, zone_file_body),
                ],
            )
            if rollback_problem is not None:
                validation_failure = "{}; {}".format(
                    validation_failure, rollback_problem,
                )
            failed = self._build_result(
                status=MacosDnsActionStatus.FAILED,
                zone=name,
                record_name=None,
                command=write_command,
                message=validation_failure,
                stderr=validation_failure,
            )
            return failed

        reconfig_command = [_RNDC, "reconfig"]
        reconfig_result = self._runner.run(
            list(reconfig_command),
            elevated=self._config.elevated,
        )
        if reconfig_result.exit_code != 0:
            failed = self._wrap_failure(
                run_result=reconfig_result,
                command=reconfig_command,
                zone=name,
                record_name=None,
                message="rndc reconfig failed after add_zone",
            )
            return failed

        rtnval = MacosDnsActionResult(
            status=MacosDnsActionStatus.SUCCESS,
            detail=name,
            exit_code=reconfig_result.exit_code,
            stdout=reconfig_result.stdout,
            stderr=reconfig_result.stderr,
            command=list(reconfig_command),
            zone=name,
            record_name=None,
        )
        return rtnval

    def remove_zone(self, name: str) -> MacosDnsActionResult:
        """
            Remove a zone declaration and its on-disk zone-data
            file.

            Idempotent: returns ``SKIPPED`` when neither the
            sentinel block nor the zone-data file is present.

            :param name: The zone name to remove.

            :returns: The :class:`MacosDnsActionResult`.
        """
        cfg = self._typed_config()
        zone_file_path = "{}/db.{}".format(cfg.zone_dir, name)
        rm_command = [_RM, "-f", zone_file_path]
        write_command = [_TEE, cfg.named_conf]

        if self._config.dry_run:
            dry = self._build_result(
                status=MacosDnsActionStatus.DRY_RUN,
                zone=name,
                record_name=None,
                command=write_command,
            )
            return dry

        existing_local, read_failure = self._read_for_write(
            path=cfg.named_conf,
        )
        if read_failure is not None:
            failed = self._wrap_failure(
                run_result=read_failure,
                command=[_CAT, cfg.named_conf],
                zone=name,
                record_name=None,
                message=READ_FAILED_MESSAGE,
            )
            return failed

        existing_local_text = "" if existing_local is None else existing_local
        block_present = _sentinel_block_present(
            content=existing_local_text, name=name,
        )
        zone_file_present = self._path_exists(
            path=zone_file_path, elevated=self._config.elevated,
        )

        if not block_present and not zone_file_present:
            skipped = self._build_result(
                status=MacosDnsActionStatus.SKIPPED,
                zone=name,
                record_name=None,
                command=write_command,
                message="zone declaration and zone file already absent",
            )
            return skipped

        if block_present:
            new_local = _remove_sentinel_block(
                content=existing_local_text, name=name,
            )
            local_write_result = self._runner.run(
                list(write_command),
                elevated=self._config.elevated,
                stdin=new_local,
            )
            if local_write_result.exit_code != 0:
                failed = self._wrap_failure(
                    run_result=local_write_result,
                    command=write_command,
                    zone=name,
                    record_name=None,
                    message="tee named.conf failed",
                )
                return failed

        if zone_file_present:
            rm_result = self._runner.run(
                list(rm_command),
                elevated=self._config.elevated,
            )
            if rm_result.exit_code != 0:
                failed = self._wrap_failure(
                    run_result=rm_result,
                    command=rm_command,
                    zone=name,
                    record_name=None,
                    message="rm of zone file failed",
                )
                return failed

        validation_failure = self._validate_configuration(
            zone_name=None, zone_file_path=None,
        )
        if validation_failure is not None:
            failed = self._build_result(
                status=MacosDnsActionStatus.FAILED,
                zone=name,
                record_name=None,
                command=write_command,
                message=validation_failure,
                stderr=validation_failure,
            )
            return failed

        reconfig_command = [_RNDC, "reconfig"]
        reconfig_result = self._runner.run(
            list(reconfig_command),
            elevated=self._config.elevated,
        )
        if reconfig_result.exit_code != 0:
            failed = self._wrap_failure(
                run_result=reconfig_result,
                command=reconfig_command,
                zone=name,
                record_name=None,
                message="rndc reconfig failed after remove_zone",
            )
            return failed

        rtnval = MacosDnsActionResult(
            status=MacosDnsActionStatus.SUCCESS,
            detail=name,
            exit_code=reconfig_result.exit_code,
            stdout=reconfig_result.stdout,
            stderr=reconfig_result.stderr,
            command=list(reconfig_command),
            zone=name,
            record_name=None,
        )
        return rtnval

    def add_record(
        self,
        zone: str,
        record: MacosDnsRecordSpec,
    ) -> MacosDnsActionResult:
        """
            Add a resource record to ``zone``.

            Reads the zone-data file via ``cat``, parses
            existing records, appends the rendered record line,
            bumps the SOA serial, writes via ``tee``, validates,
            and dispatches ``rndc reload <zone>``.

            Idempotent: returns ``SKIPPED`` when an identical
            record is already present.

            :param zone: The zone name.
            :param record: The :class:`MacosDnsRecordSpec`.

            :returns: The :class:`MacosDnsActionResult`.
        """
        cfg = self._typed_config()
        zone_file_path = "{}/db.{}".format(cfg.zone_dir, zone)
        write_command = [_TEE, zone_file_path]

        validation_failure = _validate_record(record=record)
        if validation_failure is not None:
            failed = self._build_result(
                status=MacosDnsActionStatus.FAILED,
                zone=zone,
                record_name=record.name,
                command=write_command,
                message=validation_failure,
                stderr=validation_failure,
            )
            return failed

        if self._config.dry_run:
            dry = self._build_result(
                status=MacosDnsActionStatus.DRY_RUN,
                zone=zone,
                record_name=record.name,
                command=write_command,
            )
            return dry

        existing = self._read_file(
            path=zone_file_path, elevated=self._config.elevated,
        )
        if existing is None:
            failed = self._build_result(
                status=MacosDnsActionStatus.FAILED,
                zone=zone,
                record_name=record.name,
                command=write_command,
                message="zone file not found",
                stderr="zone_file_missing",
            )
            return failed

        existing_records = _parse_zone_records(content=existing)
        if _record_already_present(records=existing_records, record=record):
            skipped = self._build_result(
                status=MacosDnsActionStatus.SKIPPED,
                zone=zone,
                record_name=record.name,
                command=write_command,
                message="record already present",
            )
            return skipped

        new_content = _append_record_line(
            content=existing, record=record,
        )
        new_content = _bump_soa_serial(content=new_content)

        write_result = self._runner.run(
            list(write_command),
            elevated=self._config.elevated,
            stdin=new_content,
        )
        if write_result.exit_code != 0:
            failed = self._wrap_failure(
                run_result=write_result,
                command=write_command,
                zone=zone,
                record_name=record.name,
                message="tee zone file failed",
            )
            return failed

        validation_failure = self._validate_configuration(
            zone_name=zone, zone_file_path=zone_file_path,
        )
        if validation_failure is not None:
            failed = self._build_result(
                status=MacosDnsActionStatus.FAILED,
                zone=zone,
                record_name=record.name,
                command=write_command,
                message=validation_failure,
                stderr=validation_failure,
            )
            return failed

        reload_command = [_RNDC, "reload", zone]
        reload_result = self._runner.run(
            list(reload_command),
            elevated=self._config.elevated,
        )
        if reload_result.exit_code != 0:
            failed = self._wrap_failure(
                run_result=reload_result,
                command=reload_command,
                zone=zone,
                record_name=record.name,
                message="rndc reload failed after add_record",
            )
            return failed

        rtnval = MacosDnsActionResult(
            status=MacosDnsActionStatus.SUCCESS,
            detail=record.name,
            exit_code=reload_result.exit_code,
            stdout=reload_result.stdout,
            stderr=reload_result.stderr,
            command=list(reload_command),
            zone=zone,
            record_name=record.name,
        )
        return rtnval

    def remove_record(
        self,
        zone: str,
        record: MacosDnsRecordSpec,
    ) -> MacosDnsActionResult:
        """
            Remove a resource record from ``zone``.

            Idempotent: returns ``SKIPPED`` when no matching
            record is on disk.

            :param zone: The zone name.
            :param record: The :class:`MacosDnsRecordSpec`.

            :returns: The :class:`MacosDnsActionResult`.
        """
        cfg = self._typed_config()
        zone_file_path = "{}/db.{}".format(cfg.zone_dir, zone)
        write_command = [_TEE, zone_file_path]

        if self._config.dry_run:
            dry = self._build_result(
                status=MacosDnsActionStatus.DRY_RUN,
                zone=zone,
                record_name=record.name,
                command=write_command,
            )
            return dry

        existing = self._read_file(
            path=zone_file_path, elevated=self._config.elevated,
        )
        if existing is None:
            skipped = self._build_result(
                status=MacosDnsActionStatus.SKIPPED,
                zone=zone,
                record_name=record.name,
                command=write_command,
                message="zone file does not exist",
            )
            return skipped

        existing_records = _parse_zone_records(content=existing)
        if not _record_already_present(
            records=existing_records, record=record,
        ):
            skipped = self._build_result(
                status=MacosDnsActionStatus.SKIPPED,
                zone=zone,
                record_name=record.name,
                command=write_command,
                message="record not present",
            )
            return skipped

        new_content = _strip_record_line(
            content=existing, record=record,
        )
        new_content = _bump_soa_serial(content=new_content)

        write_result = self._runner.run(
            list(write_command),
            elevated=self._config.elevated,
            stdin=new_content,
        )
        if write_result.exit_code != 0:
            failed = self._wrap_failure(
                run_result=write_result,
                command=write_command,
                zone=zone,
                record_name=record.name,
                message="tee zone file failed",
            )
            return failed

        validation_failure = self._validate_configuration(
            zone_name=zone, zone_file_path=zone_file_path,
        )
        if validation_failure is not None:
            failed = self._build_result(
                status=MacosDnsActionStatus.FAILED,
                zone=zone,
                record_name=record.name,
                command=write_command,
                message=validation_failure,
                stderr=validation_failure,
            )
            return failed

        reload_command = [_RNDC, "reload", zone]
        reload_result = self._runner.run(
            list(reload_command),
            elevated=self._config.elevated,
        )
        if reload_result.exit_code != 0:
            failed = self._wrap_failure(
                run_result=reload_result,
                command=reload_command,
                zone=zone,
                record_name=record.name,
                message="rndc reload failed after remove_record",
            )
            return failed

        rtnval = MacosDnsActionResult(
            status=MacosDnsActionStatus.SUCCESS,
            detail=record.name,
            exit_code=reload_result.exit_code,
            stdout=reload_result.stdout,
            stderr=reload_result.stderr,
            command=list(reload_command),
            zone=zone,
            record_name=record.name,
        )
        return rtnval

    def reload_zone(self, name: str) -> MacosDnsActionResult:
        """
            Dispatch ``rndc reload <zone>`` unconditionally.

            Honours dry-run and elevation; never skips.

            :param name: The zone name.

            :returns: The :class:`MacosDnsActionResult`.
        """
        command = [_RNDC, "reload", name]

        if self._config.dry_run:
            dry = self._build_result(
                status=MacosDnsActionStatus.DRY_RUN,
                zone=name,
                record_name=None,
                command=command,
            )
            return dry

        run_result = self._runner.run(
            list(command),
            elevated=self._config.elevated,
        )
        rtnval = self._wrap_run_result(
            run_result=run_result,
            command=command,
            zone=name,
            record_name=None,
        )
        return rtnval

    # ------------------------------------------------------------------
    # Read verbs
    # ------------------------------------------------------------------

    def list_zones(self) -> list:
        """
            Enumerate every managed zone.

            :returns: A list of :class:`MacosDnsZoneInfo`.

            :raises MacosDnsQueryError: When
                                        ``named-checkconf -p``
                                        exits non-zero with
                                        non-empty stderr.
        """
        cfg = self._typed_config()
        rtnval: list = []

        local_content = self._read_file(path=cfg.named_conf, elevated=False)
        if local_content is not None:
            managed_blocks = _parse_managed_zone_blocks(
                content=local_content,
            )
            for managed in managed_blocks:
                zone_file = managed.get("zone_file")
                record_count: Optional[int] = None
                if zone_file is not None and len(zone_file) > 0:
                    body = self._read_file(path=zone_file, elevated=False)
                    if body is not None:
                        records = _parse_zone_records(content=body)
                        record_count = len(records)

                info = MacosDnsZoneInfo(
                    name=managed["name"],
                    zone_type=managed.get("zone_type", "primary"),
                    zone_file=zone_file,
                    record_count=record_count,
                    is_active=True,
                )
                rtnval.append(info)

        checkconf_command = [_NAMED_CHECKCONF, "-p"]
        checkconf_result = self._runner.run(
            list(checkconf_command), elevated=False,
        )
        if (
            checkconf_result.exit_code != 0
            and len(checkconf_result.stderr.strip()) > 0
        ):
            raise MacosDnsQueryError(
                command=checkconf_command,
                exit_code=checkconf_result.exit_code,
                stderr=checkconf_result.stderr,
            )

        existing_names = set()
        for managed_info in rtnval:
            existing_names.add(managed_info.name)

        external_zones = _parse_named_checkconf_p(
            content=checkconf_result.stdout,
        )
        for external in external_zones:
            external_name = external["name"]
            if external_name in existing_names:
                continue
            external_info = MacosDnsZoneInfo(
                name=external_name,
                zone_type=external.get("zone_type", "primary"),
                zone_file=external.get("zone_file"),
                record_count=None,
                is_active=False,
            )
            rtnval.append(external_info)
        return rtnval

    def list_records(self, zone: str) -> list:
        """
            Enumerate the resource records in a zone.

            :param zone: The zone name.

            :returns: A list of :class:`MacosDnsRecordInfo`.

            :raises MacosDnsQueryError: When ``cat`` exits
                                        non-zero with non-empty
                                        stderr.
        """
        cfg = self._typed_config()
        zone_file_path = "{}/db.{}".format(cfg.zone_dir, zone)

        cat_command = [_CAT, zone_file_path]
        run_result = self._runner.run(list(cat_command), elevated=False)
        if run_result.exit_code != 0:
            if len(run_result.stderr.strip()) > 0:
                raise MacosDnsQueryError(
                    command=cat_command,
                    exit_code=run_result.exit_code,
                    stderr=run_result.stderr,
                )
            rtnval: list = []
            return rtnval

        rtnval = _parse_zone_records(content=run_result.stdout)
        return rtnval

    def get_zone_status(self, name: str) -> MacosDnsZoneStatus:
        """
            Query a zone's runtime status via
            ``rndc zonestatus <zone>``.

            :param name: The zone name.

            :returns: The :class:`MacosDnsZoneStatus`.

            :raises MacosDnsQueryError: When
                                        ``rndc zonestatus``
                                        exits non-zero with
                                        non-empty stderr.
        """
        command = [_RNDC, "zonestatus", name]
        run_result = self._runner.run(list(command), elevated=False)
        if run_result.exit_code != 0:
            if len(run_result.stderr.strip()) > 0:
                raise MacosDnsQueryError(
                    command=command,
                    exit_code=run_result.exit_code,
                    stderr=run_result.stderr,
                )
            rtnval = MacosDnsZoneStatus(
                name=name,
                is_loaded=False,
                serial=None,
                last_loaded=None,
                transferred_from=None,
            )
            return rtnval

        parsed = _parse_rndc_zonestatus(text=run_result.stdout)
        rtnval = MacosDnsZoneStatus(
            name=name,
            is_loaded=parsed["is_loaded"],
            serial=parsed.get("serial"),
            last_loaded=parsed.get("last_loaded"),
            transferred_from=parsed.get("transferred_from"),
        )
        return rtnval

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _typed_config(self) -> MacosDnsManagerConfig:
        """
            Return the manager's config typed.

            :returns: The :class:`MacosDnsManagerConfig`.
        """
        if isinstance(self._config, MacosDnsManagerConfig):
            rtnval = self._config
        else:
            rtnval = MacosDnsManagerConfig(
                dry_run=self._config.dry_run,
                elevated=self._config.elevated,
            )
        return rtnval

    def _zone_file_path(
        self,
        *,
        name: str,
        spec: MacosDnsZoneSpec,
    ) -> str:
        """
            Resolve the on-disk zone-data file path.

            :param name: The zone name.
            :param spec: The :class:`MacosDnsZoneSpec`.

            :returns: The absolute zone-data file path.
        """
        if spec.zone_file is not None and len(spec.zone_file) > 0:
            rtnval = spec.zone_file
            return rtnval
        cfg = self._typed_config()
        rtnval = "{}/db.{}".format(cfg.zone_dir, name)
        return rtnval

    def _read_file(self, *, path: str, elevated: bool) -> Optional[str]:
        """
            Read a file via ``cat``.

            :param path: The absolute path to read.
            :param elevated: ``False`` for a read verb; the write's
                             elevation (``config.elevated``) when the
                             read feeds a write verb (D38).

            :returns: The file contents on success; ``None``
                      when the file is missing or unreadable.
        """
        command = [_CAT, path]
        run_result = self._runner.run(list(command), elevated=elevated)
        if run_result.exit_code != 0:
            rtnval: Optional[str] = None
            return rtnval
        rtnval = run_result.stdout
        return rtnval

    def _path_exists(self, *, path: str, elevated: bool) -> bool:
        """
            Probe a path's existence via ``test -e``.

            :param path: The absolute path.
            :param elevated: The elevation of the write verb the probe
                             feeds (D38).

            :returns: True when ``test -e`` exits zero.
        """
        command = [_TEST, "-e", path]
        run_result = self._runner.run(list(command), elevated=elevated)
        rtnval = run_result.exit_code == 0
        return rtnval

    def _read_for_write(self, *, path: str) -> tuple:
        """
            Read the file a write verb is about to rewrite.

            Unlike :meth:`_read_file` this tells a missing file apart
            from a read that failed for another reason (permission
            denied, transport failure): only the former may be
            treated as an empty starting point, because the verb
            writes the whole file back.

            The read feeds the write, so it runs with the write's
            elevation (``config.elevated``, D38); read verbs never
            elevate.

            :param path: The absolute path to read.

            :returns: ``(content, failure)``.  ``content`` is the
                      file text, or ``None`` when the file is
                      missing.  ``failure`` is the failed
                      ``RunResult`` when the current content could
                      not be determined, else ``None``.
        """
        command = [_CAT, path]
        run_result = self._runner.run(
            list(command), elevated=self._config.elevated,
        )
        if run_result.exit_code == 0:
            rtnval = (run_result.stdout, None)
            return rtnval
        if read_failure_means_missing(run_result=run_result):
            rtnval = (None, None)
            return rtnval
        rtnval = (None, run_result)
        return rtnval

    def _roll_back_add_zone(
        self,
        *,
        named_conf: str,
        previous_local: str,
        zone_file_path: str,
        previous_zone_text: Optional[str],
        rejected_files: Optional[list],
    ) -> Optional[str]:
        """
            Undo the writes of a failed :meth:`add_zone` (MYT-631).

            When ``rejected_files`` is given (failed validation) each
            rejected text is first written to ``<path>.rejected`` so
            the operator can inspect what BIND refused.  Then the
            previous ``named.conf`` content is put back and the zone
            file is restored to its previous content, or removed when
            the verb created it.

            :param named_conf: Path of ``named.conf``.
            :param previous_local: Its content before the verb ran
                                   (``""`` when it did not exist).
            :param zone_file_path: Path of the zone-data file.
            :param previous_zone_text: The zone file's content before
                                       the verb ran, or ``None`` when
                                       the verb created it.
            :param rejected_files: ``[(path, text), ...]`` to keep as
                                   ``<path>.rejected``, or ``None``.

            :returns: ``None`` when the rollback succeeded; otherwise
                      a message naming the steps that failed.
        """
        problems: list = []

        if rejected_files is not None:
            for rejected_path, rejected_text in rejected_files:
                keep_command = [_TEE, rejected_path + _REJECTED_SUFFIX]
                keep_result = self._runner.run(
                    list(keep_command),
                    elevated=self._config.elevated,
                    stdin=rejected_text,
                )
                if keep_result.exit_code != 0:
                    problems.append(
                        "could not keep {}: {}".format(
                            keep_command[1], keep_result.stderr,
                        ),
                    )

        restore_command = [_TEE, named_conf]
        restore_result = self._runner.run(
            list(restore_command),
            elevated=self._config.elevated,
            stdin=previous_local,
        )
        if restore_result.exit_code != 0:
            problems.append(
                "rollback of named.conf failed: {}".format(
                    restore_result.stderr,
                ),
            )

        if previous_zone_text is None:
            zone_command = [_RM, "-f", zone_file_path]
            zone_result = self._runner.run(
                list(zone_command),
                elevated=self._config.elevated,
            )
        else:
            zone_command = [_TEE, zone_file_path]
            zone_result = self._runner.run(
                list(zone_command),
                elevated=self._config.elevated,
                stdin=previous_zone_text,
            )
        if zone_result.exit_code != 0:
            problems.append(
                "rollback of the zone file failed: {}".format(
                    zone_result.stderr,
                ),
            )

        if len(problems) == 0:
            rtnval: Optional[str] = None
            return rtnval
        rtnval = "; ".join(problems)
        return rtnval

    def _validate_configuration(
        self,
        *,
        zone_name: Optional[str],
        zone_file_path: Optional[str],
    ) -> Optional[str]:
        """
            Run ``named-checkconf`` and (when both arguments
            are supplied) ``named-checkzone <zone> <file>``.

            :param zone_name: The zone name to validate.
            :param zone_file_path: The zone-data file to
                                   validate.

            :returns: ``None`` on pass; an error message on
                      failure.
        """
        checkconf_command = [_NAMED_CHECKCONF]
        checkconf_result = self._runner.run(
            list(checkconf_command),
            elevated=self._config.elevated,
        )
        if checkconf_result.exit_code != 0:
            rtnval: Optional[str] = (
                "named-checkconf failed: {}".format(
                    checkconf_result.stderr,
                )
            )
            return rtnval

        if zone_name is None or zone_file_path is None:
            rtnval = None
            return rtnval

        checkzone_command = [
            _NAMED_CHECKZONE, zone_name, zone_file_path,
        ]
        checkzone_result = self._runner.run(
            list(checkzone_command),
            elevated=self._config.elevated,
        )
        if checkzone_result.exit_code != 0:
            rtnval = "named-checkzone failed: {}".format(
                checkzone_result.stderr,
            )
            return rtnval

        rtnval = None
        return rtnval

    def _build_result(
        self,
        *,
        status: MacosDnsActionStatus,
        zone: Optional[str],
        record_name: Optional[str],
        command: list,
        message: Optional[str] = None,
        stderr: Optional[str] = None,
    ) -> MacosDnsActionResult:
        """
            Construct a :class:`MacosDnsActionResult` without
            invoking the runner.
        """
        rtnval = MacosDnsActionResult(
            status=status,
            detail=zone,
            command=list(command),
            zone=zone,
            record_name=record_name,
            message=message,
            stderr=stderr,
        )
        return rtnval

    def _wrap_failure(
        self,
        *,
        run_result,
        command: list,
        zone: Optional[str],
        record_name: Optional[str],
        message: str,
    ) -> MacosDnsActionResult:
        """
            Map a non-zero :class:`RunResult` to a ``FAILED``
            :class:`MacosDnsActionResult`.
        """
        rtnval = MacosDnsActionResult(
            status=MacosDnsActionStatus.FAILED,
            detail=zone,
            exit_code=run_result.exit_code,
            stdout=run_result.stdout,
            stderr=run_result.stderr,
            command=list(command),
            zone=zone,
            record_name=record_name,
            message=message,
        )
        return rtnval

    def _wrap_run_result(
        self,
        *,
        run_result,
        command: list,
        zone: Optional[str],
        record_name: Optional[str],
    ) -> MacosDnsActionResult:
        """
            Map a :class:`RunResult` to a
            :class:`MacosDnsActionResult`.
        """
        if run_result.exit_code == 0:
            mapped_status = MacosDnsActionStatus.SUCCESS
        else:
            mapped_status = MacosDnsActionStatus.FAILED

        rtnval = MacosDnsActionResult(
            status=mapped_status,
            detail=zone,
            exit_code=run_result.exit_code,
            stdout=run_result.stdout,
            stderr=run_result.stderr,
            command=list(command),
            zone=zone,
            record_name=record_name,
        )
        return rtnval


# ----------------------------------------------------------------------
# Module-level helpers — sentinel block management
# ----------------------------------------------------------------------


def _sentinel_open(*, name: str) -> str:
    """
        Render the sentinel-open comment line for ``name``.
    """
    rtnval = _SENTINEL_OPEN_TEMPLATE.format(name=name)
    return rtnval


def _sentinel_close(*, name: str) -> str:
    """
        Render the sentinel-close comment line for ``name``.
    """
    rtnval = _SENTINEL_CLOSE_TEMPLATE.format(name=name)
    return rtnval


def _sentinel_block_present(*, content: str, name: str) -> bool:
    """
        Probe whether ``content`` already contains a managed
        block for ``name``.
    """
    open_line = _sentinel_open(name=name)
    close_line = _sentinel_close(name=name)
    rtnval = open_line in content and close_line in content
    return rtnval


def _upsert_sentinel_block(
    *,
    content: str,
    name: str,
    block_body: str,
) -> str:
    """
        Replace or append the sentinel block for ``name``.
    """
    open_line = _sentinel_open(name=name)
    close_line = _sentinel_close(name=name)

    if not _sentinel_block_present(content=content, name=name):
        if len(content) > 0 and not content.endswith("\n"):
            new_content = content + "\n"
        else:
            new_content = content
        new_content = new_content + open_line + "\n"
        new_content = new_content + block_body
        if not block_body.endswith("\n"):
            new_content = new_content + "\n"
        new_content = new_content + close_line + "\n"
        rtnval = new_content
        return rtnval

    new_lines: list = []
    inside = False
    inserted = False
    for raw_line in content.splitlines():
        if raw_line == open_line:
            inside = True
            new_lines.append(open_line)
            for body_line in block_body.splitlines():
                new_lines.append(body_line)
            inserted = True
            continue
        if raw_line == close_line:
            inside = False
            new_lines.append(close_line)
            continue
        if inside:
            continue
        new_lines.append(raw_line)
    if not inserted:
        new_lines.append(open_line)
        for body_line in block_body.splitlines():
            new_lines.append(body_line)
        new_lines.append(close_line)
    rtnval = "\n".join(new_lines)
    if len(rtnval) > 0 and not rtnval.endswith("\n"):
        rtnval = rtnval + "\n"
    return rtnval


def _remove_sentinel_block(*, content: str, name: str) -> str:
    """
        Strip the managed block for ``name`` from ``content``.
    """
    open_line = _sentinel_open(name=name)
    close_line = _sentinel_close(name=name)

    new_lines: list = []
    inside = False
    for raw_line in content.splitlines():
        if raw_line == open_line:
            inside = True
            continue
        if raw_line == close_line:
            inside = False
            continue
        if inside:
            continue
        new_lines.append(raw_line)
    rtnval = "\n".join(new_lines)
    if len(rtnval) > 0 and not rtnval.endswith("\n"):
        rtnval = rtnval + "\n"
    return rtnval


# ----------------------------------------------------------------------
# Module-level helpers — zone block / zone file rendering
# ----------------------------------------------------------------------


def _render_zone_block(
    *,
    name: str,
    spec: MacosDnsZoneSpec,
    zone_file_path: str,
) -> str:
    """
        Render the ``zone "<name>" {}`` declaration for
        ``named.conf``.
    """
    type_token = _map_zone_type(zone_type=spec.zone_type)

    body_lines: list = []
    body_lines.append("zone \"{}\" {{".format(name))
    body_lines.append("    type {};".format(type_token))
    body_lines.append("    file \"{}\";".format(zone_file_path))
    if spec.allow_update:
        body_lines.append("    allow-update { localhost; };")
    body_lines.append("};")
    rtnval = "\n".join(body_lines) + "\n"
    return rtnval


def _map_zone_type(*, zone_type: str) -> str:
    """
        Map the abstract zone type to the BIND token.
    """
    lowered = zone_type.lower()
    if lowered == "primary":
        rtnval = "master"
        return rtnval
    if lowered == "secondary":
        rtnval = "slave"
        return rtnval
    if lowered in ("forward", "stub", "master", "slave"):
        rtnval = lowered
        return rtnval
    rtnval = "master"
    return rtnval


def _find_name_server_address_problem(
    *,
    address: Optional[str],
) -> Optional[str]:
    """
        Check :attr:`MacosDnsZoneSpec.name_server_address` before it is
        rendered into the zone file.

        :param address: The caller-supplied address, or ``None``.

        :returns: ``None`` when valid (or absent); an error message
                  otherwise.
    """
    if address is None:
        rtnval: Optional[str] = None
        return rtnval
    if not isinstance(address, str):
        rtnval = "spec.name_server_address must be a string"
        return rtnval
    if _ADDRESS_PATTERN.match(address) is None:
        rtnval = "spec.name_server_address must be an IP address"
        return rtnval
    rtnval = None
    return rtnval


def _render_initial_zone_file(
    *,
    name: str,
    name_server_address: Optional[str] = None,
) -> str:
    """
        Render an empty zone-data file body for ``name``.

        The body holds a ``$TTL`` directive, a stub SOA record
        (``ns1.<name>.`` as the primary name server), a single ``NS``
        record pointing at ``ns1`` and the address record of ``ns1``
        (MYT-631, as the Ubuntu manager).  The address record is
        required: ``named-checkzone`` and ``named`` refuse a zone
        whose in-zone NS target has no A or AAAA record.

        :param name: The zone name.
        :param name_server_address: Address of ``ns1``; the loopback
                                    placeholder when ``None``.

        :returns: The zone-data file body.
    """
    today_serial = _today_serial()

    lines: list = []
    lines.append("; Generated by ccai MacosDnsServerManager")
    lines.append("$TTL    {}".format(_DEFAULT_TTL))
    lines.append(
        "@       IN      SOA     ns1.{name}. hostmaster.{name}. (".format(
            name=name,
        ),
    )
    lines.append("                {}        ; Serial".format(today_serial))
    lines.append(
        "                {}             ; Refresh".format(
            _DEFAULT_SOA_REFRESH,
        ),
    )
    lines.append(
        "                {}              ; Retry".format(
            _DEFAULT_SOA_RETRY,
        ),
    )
    lines.append(
        "                {}          ; Expire".format(
            _DEFAULT_SOA_EXPIRE,
        ),
    )
    lines.append(
        "                {} )           ; Minimum TTL".format(
            _DEFAULT_SOA_MINIMUM,
        ),
    )
    lines.append(";")
    lines.append("@       IN      NS      ns1.{}.".format(name))
    if name_server_address is None or len(name_server_address) == 0:
        address = _DEFAULT_NAME_SERVER_ADDRESS
    else:
        address = name_server_address
    if ":" in address:
        address_type = "AAAA"
    else:
        address_type = "A"
    lines.append(
        "ns1     IN      {}       {}".format(address_type, address),
    )
    rtnval = "\n".join(lines) + "\n"
    return rtnval


def _today_serial() -> int:
    """
        Return today's BIND-style YYYYMMDD00 serial.
    """
    today = datetime.date.today()
    rtnval = int("{:04d}{:02d}{:02d}00".format(
        today.year, today.month, today.day,
    ))
    return rtnval


def _bump_soa_serial(*, content: str) -> str:
    """
        Increment the SOA serial in ``content``.
    """
    target_serial = _today_serial()
    new_lines: list = []
    seen_serial = False
    for raw_line in content.splitlines():
        if seen_serial is True:
            new_lines.append(raw_line)
            continue
        stripped = raw_line.strip()
        if "Serial" not in stripped and "serial" not in stripped:
            new_lines.append(raw_line)
            continue
        candidate_lines = _replace_first_integer(
            line=raw_line, target=target_serial,
        )
        new_lines.append(candidate_lines)
        seen_serial = True
    rtnval = "\n".join(new_lines)
    if len(rtnval) > 0 and not rtnval.endswith("\n"):
        rtnval = rtnval + "\n"
    return rtnval


def _replace_first_integer(*, line: str, target: int) -> str:
    """
        Replace the first integer token in ``line``.
    """
    tokens: list = []
    replaced = False
    for token in line.split():
        if replaced:
            tokens.append(token)
            continue
        try:
            current_value = int(token)
        except ValueError:
            tokens.append(token)
            continue
        if current_value >= target:
            new_value = current_value + 1
        else:
            new_value = target
        tokens.append(str(new_value))
        replaced = True
    if not replaced:
        rtnval = line
        return rtnval
    rtnval = " ".join(tokens)
    return rtnval


# ----------------------------------------------------------------------
# Module-level helpers — record rendering and parsing
# ----------------------------------------------------------------------


def _validate_record(*, record: MacosDnsRecordSpec) -> Optional[str]:
    """
        Validate a record spec.
    """
    if record.name is None or len(record.name) == 0:
        rtnval: Optional[str] = "record.name is required"
        return rtnval
    if record.record_type is None or len(record.record_type) == 0:
        rtnval = "record.record_type is required"
        return rtnval
    if record.record_type not in _VALID_RECORD_TYPES:
        rtnval = "record.record_type must be one of {}".format(
            list(_VALID_RECORD_TYPES),
        )
        return rtnval
    if record.value is None or len(record.value) == 0:
        rtnval = "record.value is required"
        return rtnval
    rtnval = None
    return rtnval


def _render_record_line(*, record: MacosDnsRecordSpec) -> str:
    """
        Render a record into a zone-file line.
    """
    if record.ttl is not None:
        ttl_token = " {}".format(record.ttl)
    else:
        ttl_token = ""
    if record.priority is not None:
        rdata_text = "{} {}".format(record.priority, record.value)
    else:
        rdata_text = record.value
    rtnval = "{name}{ttl} IN {rtype} {rdata}".format(
        name=record.name,
        ttl=ttl_token,
        rtype=record.record_type,
        rdata=rdata_text,
    )
    return rtnval


def _append_record_line(
    *,
    content: str,
    record: MacosDnsRecordSpec,
) -> str:
    """
        Append a rendered record line to ``content``.
    """
    line = _render_record_line(record=record)
    if len(content) == 0:
        rtnval = line + "\n"
        return rtnval
    if not content.endswith("\n"):
        body = content + "\n"
    else:
        body = content
    rtnval = body + line + "\n"
    return rtnval


def _strip_record_line(
    *,
    content: str,
    record: MacosDnsRecordSpec,
) -> str:
    """
        Drop matching record lines from ``content``.
    """
    new_lines: list = []
    for raw_line in content.splitlines():
        parsed = _parse_record_line(line=raw_line)
        if parsed is None:
            new_lines.append(raw_line)
            continue
        if (
            parsed.name == record.name
            and parsed.record_type == record.record_type
            and _normalise_rdata(value=parsed.value)
            == _normalise_rdata(value=record.value)
        ):
            continue
        new_lines.append(raw_line)
    rtnval = "\n".join(new_lines)
    if len(rtnval) > 0 and not rtnval.endswith("\n"):
        rtnval = rtnval + "\n"
    return rtnval


def _normalise_rdata(*, value: str) -> str:
    """
        Collapse whitespace inside an rdata value.
    """
    parts = value.split()
    rtnval = " ".join(parts)
    return rtnval


def _record_already_present(
    *,
    records: list,
    record: MacosDnsRecordSpec,
) -> bool:
    """
        Probe whether ``records`` already contains ``record``.
    """
    target_value = _normalise_rdata(value=record.value)
    rtnval = False
    for existing in records:
        if existing.name != record.name:
            continue
        if existing.record_type != record.record_type:
            continue
        if _normalise_rdata(value=existing.value) != target_value:
            continue
        rtnval = True
        return rtnval
    return rtnval


def _parse_zone_records(*, content: str) -> list:
    """
        Parse a zone-data file body into a list of
        :class:`MacosDnsRecordInfo`.
    """
    rtnval: list = []
    serial_value: Optional[int] = None
    for raw_line in content.splitlines():
        stripped = raw_line.strip()
        if len(stripped) == 0:
            continue
        if stripped.startswith(";"):
            continue
        if stripped.startswith("$"):
            continue
        if "Serial" in raw_line or "serial" in raw_line:
            for token in stripped.split():
                try:
                    serial_value = int(token)
                    break
                except ValueError:
                    continue
            continue
        if "(" in stripped or ")" in stripped:
            continue

        parsed = _parse_record_line(line=raw_line)
        if parsed is None:
            continue
        if parsed.record_type == "SOA":
            parsed.serial = serial_value
        rtnval.append(parsed)
    return rtnval


def _parse_record_line(*, line: str) -> Optional[MacosDnsRecordInfo]:
    """
        Parse a single zone-data line.
    """
    stripped = line.strip()
    if len(stripped) == 0:
        rtnval: Optional[MacosDnsRecordInfo] = None
        return rtnval
    if stripped.startswith(";"):
        rtnval = None
        return rtnval

    tokens = stripped.split()
    if len(tokens) < 4:
        rtnval = None
        return rtnval

    name_token = tokens[0]
    cursor = 1
    ttl_value: Optional[int] = None
    try:
        ttl_value = int(tokens[cursor])
        cursor = cursor + 1
    except ValueError:
        ttl_value = None

    if cursor >= len(tokens):
        rtnval = None
        return rtnval

    class_token = tokens[cursor]
    if class_token.upper() != "IN":
        rtnval = None
        return rtnval
    cursor = cursor + 1

    if cursor >= len(tokens):
        rtnval = None
        return rtnval

    rtype_token = tokens[cursor].upper()
    cursor = cursor + 1
    if rtype_token not in _VALID_RECORD_TYPES:
        rtnval = None
        return rtnval

    rdata_tokens = tokens[cursor:]
    if len(rdata_tokens) == 0:
        rtnval = None
        return rtnval

    priority_value: Optional[int] = None
    if rtype_token in ("MX", "SRV"):
        try:
            priority_value = int(rdata_tokens[0])
            rdata_tokens = rdata_tokens[1:]
        except ValueError:
            priority_value = None

    rdata_text = " ".join(rdata_tokens)

    rtnval = MacosDnsRecordInfo(
        name=name_token,
        record_type=rtype_token,
        value=rdata_text,
        ttl=ttl_value,
        priority=priority_value,
        serial=None,
    )
    return rtnval


# ----------------------------------------------------------------------
# Module-level helpers — named.conf parsing
# ----------------------------------------------------------------------


def _parse_managed_zone_blocks(*, content: str) -> list:
    """
        Parse every sentinel-bracketed managed zone block.
    """
    rtnval: list = []
    open_marker = "# >>> codecraftai-zone:"
    close_marker = "# <<< codecraftai-zone:"

    current_name: Optional[str] = None
    current_lines: list = []
    for raw_line in content.splitlines():
        if raw_line.startswith(open_marker):
            after = raw_line[len(open_marker):]
            tokens = after.split()
            if len(tokens) > 0:
                current_name = tokens[0]
            current_lines = []
            continue
        if raw_line.startswith(close_marker):
            if current_name is not None:
                parsed_type, parsed_file = _parse_zone_block_body(
                    block_lines=current_lines,
                )
                rtnval.append({
                    "name": current_name,
                    "zone_type": parsed_type,
                    "zone_file": parsed_file,
                })
            current_name = None
            current_lines = []
            continue
        if current_name is not None:
            current_lines.append(raw_line)
    return rtnval


def _parse_zone_block_body(*, block_lines: list) -> tuple:
    """
        Parse a managed zone block's body for ``type`` and
        ``file``.
    """
    zone_type_token = "primary"
    zone_file_token: Optional[str] = None
    for raw in block_lines:
        stripped = raw.strip().rstrip(";")
        if stripped.startswith("type "):
            type_value = stripped[len("type "):].strip()
            if type_value == "master":
                zone_type_token = "primary"
            elif type_value == "slave":
                zone_type_token = "secondary"
            else:
                zone_type_token = type_value
            continue
        if stripped.startswith("file "):
            file_value = stripped[len("file "):].strip()
            zone_file_token = file_value.strip("\"")
            continue
    rtnval = (zone_type_token, zone_file_token)
    return rtnval


def _parse_named_checkconf_p(*, content: str) -> list:
    """
        Parse ``named-checkconf -p`` output for top-level zone
        declarations.
    """
    rtnval: list = []
    if content is None or len(content) == 0:
        return rtnval

    inside_zone = False
    current_name: Optional[str] = None
    current_lines: list = []
    for raw_line in content.splitlines():
        stripped = raw_line.strip()
        if not inside_zone:
            if stripped.startswith("zone ") and stripped.endswith("{"):
                middle = stripped[len("zone "):-len("{")].strip()
                name_token = middle.strip().rstrip().split()[0]
                current_name = name_token.strip("\"")
                current_lines = []
                inside_zone = True
                continue
        else:
            if stripped == "};":
                if current_name is not None:
                    parsed_type, parsed_file = _parse_zone_block_body(
                        block_lines=current_lines,
                    )
                    rtnval.append({
                        "name": current_name,
                        "zone_type": parsed_type,
                        "zone_file": parsed_file,
                    })
                inside_zone = False
                current_name = None
                current_lines = []
                continue
            current_lines.append(raw_line)
    return rtnval


def _parse_rndc_zonestatus(*, text: str) -> dict:
    """
        Parse ``rndc zonestatus`` output into a dict.
    """
    rtnval: dict = {
        "is_loaded": False,
        "serial": None,
        "last_loaded": None,
        "transferred_from": None,
    }
    if text is None or len(text) == 0:
        return rtnval

    saw_name = False
    for raw_line in text.splitlines():
        stripped = raw_line.strip()
        if len(stripped) == 0:
            continue
        if ":" not in stripped:
            continue
        key, _, value = stripped.partition(":")
        key_clean = key.strip().lower()
        value_clean = value.strip()
        if key_clean == "name":
            saw_name = True
            continue
        if key_clean == "serial":
            try:
                rtnval["serial"] = int(value_clean)
            except ValueError:
                rtnval["serial"] = None
            continue
        if key_clean == "loaded":
            rtnval["last_loaded"] = value_clean
            continue
        if key_clean in ("masters", "primaries"):
            rtnval["transferred_from"] = value_clean
            continue
    if saw_name:
        rtnval["is_loaded"] = True
    return rtnval

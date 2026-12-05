"""
    Tests for :class:`MacosStorageManager`.

    All tests use a ``_MockCommandRunner`` that records every ``run``
    call and returns pre-seeded :class:`RunResult` values keyed by argv
    tuple.  The ``diskutil ... -plist`` -> ``plutil -convert json``
    pipeline is mocked at the runner layer; tests pre-seed the JSON
    response that the manager would otherwise have built by piping the
    plist through ``plutil``.
"""

import json

from dataclasses import dataclass, field
from typing import Callable, Optional

from ccai import testbase

from ccai.interfaces.icommandrunner import RunResult

from ccai.sysman.macos.storagemanagement import (
    MacosPoolSpec,
    MacosStorageActionStatus,
    MacosStorageManager,
    MacosStorageManagerConfig,
    MacosVolumeSpec,
    _container_in_apfs_payload,
    _disk_in_apfs_container,
    _strip_partition_suffix,
)


_DISKUTIL_LIST_PHYS = ("diskutil", "list", "-plist", "physical")
_DISKUTIL_LIST = ("diskutil", "list", "-plist")
_DISKUTIL_APFS_LIST = ("diskutil", "apfs", "list", "-plist")
_PLUTIL_ARGV = ("plutil", "-convert", "json", "-o", "-", "-")


@dataclass
class _MockCommandRunner:
    """
        Minimal ``ICommandRunner`` stand-in that records every call and
        returns pre-seeded :class:`RunResult` values.

        The macOS manager pipes ``diskutil ... -plist`` through
        ``plutil -convert json`` via ``stdin``.  This mock matches both
        argv (when present in ``results``) and the plutil-with-stdin
        case (when ``stdin`` is non-empty and the argv is the plutil
        invocation): the returned response then carries the JSON the
        coordinator pre-seeded against ``plutil_responses[stdin]``.
    """

    results: dict = field(default_factory=dict)
    plutil_responses: dict = field(default_factory=dict)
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
        if key == _PLUTIL_ARGV and stdin is not None:
            if stdin in self.plutil_responses:
                rtnval = self.plutil_responses[stdin]
                return rtnval
            rtnval = RunResult(exit_code=0, stdout=stdin, stderr="")
            return rtnval

        if key in self.results:
            rtnval = self.results[key]
            return rtnval

        if self.default_result is not None:
            rtnval = self.default_result
            return rtnval

        rtnval = RunResult(exit_code=0, stdout="", stderr="")
        return rtnval


def _seed_apfs_list(
    *,
    runner: _MockCommandRunner,
    payload: dict,
) -> None:
    """
        Wire the ``diskutil apfs list -plist`` -> plutil pipeline so
        that the manager parses ``payload``.
    """
    sentinel = "<plist>{}</plist>".format(json.dumps(payload))
    runner.results[_DISKUTIL_APFS_LIST] = RunResult(
        exit_code=0, stdout=sentinel, stderr="",
    )
    runner.plutil_responses[sentinel] = RunResult(
        exit_code=0, stdout=json.dumps(payload), stderr="",
    )
    return


def _seed_diskutil_list(
    *,
    runner: _MockCommandRunner,
    payload: dict,
    physical: bool = False,
) -> None:
    """
        Wire the ``diskutil list -plist [physical]`` -> plutil pipeline.
    """
    sentinel = "<list-{}>{}</list>".format(
        "phys" if physical else "all", json.dumps(payload),
    )
    if physical:
        runner.results[_DISKUTIL_LIST_PHYS] = RunResult(
            exit_code=0, stdout=sentinel, stderr="",
        )
    else:
        runner.results[_DISKUTIL_LIST] = RunResult(
            exit_code=0, stdout=sentinel, stderr="",
        )
    runner.plutil_responses[sentinel] = RunResult(
        exit_code=0, stdout=json.dumps(payload), stderr="",
    )
    return


# ----------------------------------------------------------------------
# list_disks
# ----------------------------------------------------------------------


def test_list_disks_invokes_diskutil_and_parses():
    """
        list_disks invokes ``diskutil list -plist physical`` and
        returns one MacosDiskInfo per disk.
    """
    runner = _MockCommandRunner()
    _seed_diskutil_list(
        runner=runner,
        physical=True,
        payload={
            "AllDisks": ["disk0", "disk1"],
            "AllDisksAndPartitions": [
                {
                    "DeviceIdentifier": "disk0",
                    "Size": 500107862016,
                    "Content": "GUID_partition_scheme",
                    "Partitions": [
                        {
                            "DeviceIdentifier": "disk0s1",
                            "Content": "EFI",
                            "Size": 209715200,
                            "MountPoint": "/Volumes/EFI",
                        },
                        {
                            "DeviceIdentifier": "disk0s2",
                            "Content": "Apple_APFS",
                            "Size": 499898146816,
                        },
                    ],
                },
                {
                    "DeviceIdentifier": "disk1",
                    "Size": 1000204886016,
                    "Content": "GUID_partition_scheme",
                    "Partitions": [],
                },
            ],
        },
    )

    manager = MacosStorageManager(
        runner=runner, config=MacosStorageManagerConfig(),
    )
    disks = manager.list_disks()

    by_id = {d.id: d for d in disks}
    testbase.assert_true("disk0" in by_id)
    testbase.assert_true("disk1" in by_id)
    testbase.assert_equal(by_id["disk0"].size_bytes, 500107862016)
    testbase.assert_equal(
        by_id["disk0"].partition_style, "GUID_partition_scheme",
    )
    testbase.assert_equal(by_id["disk0"].is_pool_member, True)
    testbase.assert_equal(by_id["disk1"].is_pool_member, False)
    testbase.assert_true("/Volumes/EFI" in by_id["disk0"].mount_points)
    return


# ----------------------------------------------------------------------
# list_volumes
# ----------------------------------------------------------------------


def test_list_volumes_parses_output():
    """
        list_volumes merges APFS volumes with non-APFS partitions.
    """
    runner = _MockCommandRunner()
    _seed_apfs_list(
        runner=runner,
        payload={
            "Containers": [
                {
                    "ContainerReference": "disk1",
                    "Volumes": [
                        {
                            "DeviceIdentifier": "disk1s1",
                            "Name": "Macintosh HD",
                            "CapacityCeiling": 499898146816,
                            "CapacityInUse": 100000000000,
                            "MountPoint": "/",
                            "FilesystemType": "apfs",
                        },
                        {
                            "DeviceIdentifier": "disk1s2",
                            "Name": "Data",
                            "CapacityCeiling": 50000000000,
                            "CapacityInUse": 0,
                            "FilesystemType": "apfs",
                        },
                    ],
                    "PhysicalStores": [
                        {"DeviceIdentifier": "disk0s2"},
                    ],
                },
            ],
        },
    )
    _seed_diskutil_list(
        runner=runner,
        payload={
            "AllDisksAndPartitions": [
                {
                    "DeviceIdentifier": "disk0",
                    "Size": 500107862016,
                    "Content": "GUID_partition_scheme",
                    "Partitions": [
                        {
                            "DeviceIdentifier": "disk0s1",
                            "Content": "EFI",
                            "Size": 209715200,
                            "MountPoint": "/Volumes/EFI",
                        },
                        {
                            "DeviceIdentifier": "disk0s2",
                            "Content": "Apple_APFS",
                            "Size": 499898146816,
                        },
                    ],
                },
            ],
        },
    )

    manager = MacosStorageManager(
        runner=runner, config=MacosStorageManagerConfig(),
    )
    volumes = manager.list_volumes()

    by_id = {v.id: v for v in volumes}
    testbase.assert_true("disk1s1" in by_id)
    testbase.assert_true("disk1s2" in by_id)
    testbase.assert_true("disk0s1" in by_id)  # EFI partition surfaced
    testbase.assert_true("disk0s2" not in by_id)  # APFS container skipped
    testbase.assert_equal(by_id["disk1s1"].pool, "disk1")
    testbase.assert_equal(by_id["disk1s1"].mount_point, "/")
    testbase.assert_equal(by_id["disk1s1"].used_bytes, 100000000000)
    testbase.assert_equal(by_id["disk0s1"].pool, None)
    return


# ----------------------------------------------------------------------
# create_volume
# ----------------------------------------------------------------------


def test_create_volume_invokes_diskutil():
    """
        create_volume dispatches ``diskutil apfs addVolume <container>
        <fs> <name> -quota <bytes>B`` with elevation when configured
        (MYT-638: diskutil(8) addVolume has -quota / -reserve, no
        -size).
    """
    runner = _MockCommandRunner(
        default_result=RunResult(exit_code=0, stdout="", stderr=""),
    )
    _seed_apfs_list(runner=runner, payload={"Containers": []})
    _seed_diskutil_list(runner=runner, payload={"AllDisksAndPartitions": []})
    manager = MacosStorageManager(
        runner=runner,
        config=MacosStorageManagerConfig(elevated=True),
    )
    spec = MacosVolumeSpec(
        name="Data",
        pool="disk1",
        size_bytes=50_000_000_000,
        filesystem="apfs",
    )
    result = manager.create_volume(spec=spec)

    testbase.assert_equal(result.status, MacosStorageActionStatus.SUCCESS)
    write_calls = [
        c for c in runner.calls
        if c["args"][:3] == ["diskutil", "apfs", "addVolume"]
    ]
    testbase.assert_equal(len(write_calls), 1)
    testbase.assert_equal(
        write_calls[0]["args"],
        [
            "diskutil", "apfs", "addVolume",
            "disk1", "apfs", "Data",
            "-quota", "50000000000B",
        ],
    )
    testbase.assert_equal(write_calls[0]["elevated"], True)
    return


def test_create_volume_skipped_when_already_present():
    """
        create_volume returns SKIPPED when an APFS volume with the same
        name already exists in the same container.
    """
    runner = _MockCommandRunner()
    _seed_apfs_list(
        runner=runner,
        payload={
            "Containers": [
                {
                    "ContainerReference": "disk1",
                    "Volumes": [
                        {
                            "DeviceIdentifier": "disk1s2",
                            "Name": "Data",
                            "CapacityCeiling": 50_000_000_000,
                            "CapacityInUse": 0,
                            "FilesystemType": "apfs",
                        },
                    ],
                    "PhysicalStores": [],
                },
            ],
        },
    )
    _seed_diskutil_list(runner=runner, payload={"AllDisksAndPartitions": []})
    manager = MacosStorageManager(
        runner=runner,
        config=MacosStorageManagerConfig(elevated=True),
    )
    spec = MacosVolumeSpec(
        name="Data", pool="disk1", size_bytes=50_000_000_000,
    )
    result = manager.create_volume(spec=spec)

    testbase.assert_equal(result.status, MacosStorageActionStatus.SKIPPED)
    write_calls = [
        c for c in runner.calls
        if c["args"][:3] == ["diskutil", "apfs", "addVolume"]
    ]
    testbase.assert_equal(write_calls, [])
    return


def test_create_volume_dry_run_short_circuits():
    """
        Dry-run records the would-have-been argv without invoking the
        runner.
    """
    runner = _MockCommandRunner()
    manager = MacosStorageManager(
        runner=runner,
        config=MacosStorageManagerConfig(dry_run=True),
    )
    spec = MacosVolumeSpec(
        name="Data", pool="disk1", size_bytes=50_000_000_000,
    )
    result = manager.create_volume(spec=spec)

    testbase.assert_equal(result.status, MacosStorageActionStatus.DRY_RUN)
    testbase.assert_equal(len(runner.calls), 0)
    return


# ----------------------------------------------------------------------
# delete_volume
# ----------------------------------------------------------------------


def test_delete_volume_invokes_diskutil():
    """
        delete_volume dispatches ``diskutil apfs deleteVolume
        <volume_id>`` with a data-loss advisory on success.
    """
    runner = _MockCommandRunner(
        default_result=RunResult(exit_code=0, stdout="", stderr=""),
    )
    _seed_apfs_list(
        runner=runner,
        payload={
            "Containers": [
                {
                    "ContainerReference": "disk1",
                    "Volumes": [
                        {
                            "DeviceIdentifier": "disk1s2",
                            "Name": "Data",
                            "CapacityCeiling": 50_000_000_000,
                            "FilesystemType": "apfs",
                        },
                    ],
                    "PhysicalStores": [],
                },
            ],
        },
    )
    _seed_diskutil_list(runner=runner, payload={"AllDisksAndPartitions": []})
    manager = MacosStorageManager(
        runner=runner,
        config=MacosStorageManagerConfig(elevated=True),
    )
    result = manager.delete_volume(volume_id="disk1s2")

    testbase.assert_equal(result.status, MacosStorageActionStatus.SUCCESS)
    write_calls = [
        c for c in runner.calls
        if c["args"][:3] == ["diskutil", "apfs", "deleteVolume"]
    ]
    testbase.assert_equal(len(write_calls), 1)
    testbase.assert_equal(
        write_calls[0]["args"],
        ["diskutil", "apfs", "deleteVolume", "disk1s2"],
    )
    testbase.assert_true(result.message is not None)
    testbase.assert_true("destroyed" in result.message)
    return


def test_delete_volume_skipped_when_absent():
    """
        delete_volume returns SKIPPED when the volume is unknown.
    """
    runner = _MockCommandRunner()
    _seed_apfs_list(runner=runner, payload={"Containers": []})
    _seed_diskutil_list(runner=runner, payload={"AllDisksAndPartitions": []})
    manager = MacosStorageManager(
        runner=runner,
        config=MacosStorageManagerConfig(elevated=True),
    )
    result = manager.delete_volume(volume_id="disk1s2")

    testbase.assert_equal(result.status, MacosStorageActionStatus.SKIPPED)
    write_calls = [
        c for c in runner.calls
        if c["args"][:3] == ["diskutil", "apfs", "deleteVolume"]
    ]
    testbase.assert_equal(write_calls, [])
    return


# ----------------------------------------------------------------------
# resize_volume
# ----------------------------------------------------------------------


def test_resize_volume_invokes_resizecontainer():
    """
        MYT-192: resize_volume on an APFS volume no longer dispatches
        ``diskutil apfs resizeContainer`` (that resizes the whole
        container, every sibling volume included); it returns FAILED
        naming resize_container and runs no write.
    """
    runner = _MockCommandRunner(
        default_result=RunResult(exit_code=0, stdout="", stderr=""),
    )
    _seed_apfs_list(
        runner=runner,
        payload={
            "Containers": [
                {
                    "ContainerReference": "disk1",
                    "Volumes": [
                        {
                            "DeviceIdentifier": "disk1s2",
                            "Name": "Data",
                            "CapacityCeiling": 50_000_000_000,
                            "FilesystemType": "apfs",
                        },
                    ],
                    "PhysicalStores": [],
                },
            ],
        },
    )
    _seed_diskutil_list(runner=runner, payload={"AllDisksAndPartitions": []})
    manager = MacosStorageManager(
        runner=runner,
        config=MacosStorageManagerConfig(elevated=True),
    )
    result = manager.resize_volume(
        volume_id="disk1s2", size_bytes=100_000_000_000,
    )

    testbase.assert_equal(result.status, MacosStorageActionStatus.FAILED)
    testbase.assert_true("resize_container" in result.message)
    testbase.assert_equal(result.pool, "disk1")
    write_calls = [
        c for c in runner.calls
        if c["args"][:3] == ["diskutil", "apfs", "resizeContainer"]
        or c["args"][:2] == ["diskutil", "resizeVolume"]
    ]
    testbase.assert_equal(write_calls, [])
    return


def test_resize_volume_skipped_when_size_matches():
    """
        resize_volume on an HFS+ volume returns SKIPPED when the
        current size matches (MYT-192: only non-APFS volumes are
        resized by this verb).
    """
    runner = _MockCommandRunner()
    _seed_apfs_list(runner=runner, payload={"Containers": []})
    _seed_diskutil_list(
        runner=runner,
        payload={
            "AllDisksAndPartitions": [
                {
                    "DeviceIdentifier": "disk4",
                    "Partitions": [
                        {
                            "DeviceIdentifier": "disk4s2",
                            "Content": "Apple_HFS",
                            "Size": 50_000_000_000,
                            "VolumeName": "Legacy",
                        },
                    ],
                },
            ],
        },
    )
    manager = MacosStorageManager(
        runner=runner,
        config=MacosStorageManagerConfig(elevated=True),
    )
    result = manager.resize_volume(
        volume_id="disk4s2", size_bytes=50_000_000_000,
    )

    testbase.assert_equal(result.status, MacosStorageActionStatus.SKIPPED)
    write_calls = [
        c for c in runner.calls
        if c["args"][:2] == ["diskutil", "resizeVolume"]
        or c["args"][:3] == ["diskutil", "apfs", "resizeContainer"]
    ]
    testbase.assert_equal(write_calls, [])
    return


# ----------------------------------------------------------------------
# create_pool / delete_pool / add_to_pool / remove_from_pool
# ----------------------------------------------------------------------


def test_create_pool_invokes_diskutil_createcontainer():
    """
        create_pool dispatches ``diskutil apfs createContainer
        <disk>`` (MYT-638: one device, diskutil(8)).
    """
    runner = _MockCommandRunner(
        default_result=RunResult(exit_code=0, stdout="", stderr=""),
    )
    _seed_apfs_list(runner=runner, payload={"Containers": []})
    spec = MacosPoolSpec(name="primary-data", disks=["disk2"])
    manager = MacosStorageManager(
        runner=runner,
        config=MacosStorageManagerConfig(elevated=True),
    )
    result = manager.create_pool(spec=spec)

    testbase.assert_equal(result.status, MacosStorageActionStatus.SUCCESS)
    write_calls = [
        c for c in runner.calls
        if c["args"][:3] == ["diskutil", "apfs", "createContainer"]
    ]
    testbase.assert_equal(len(write_calls), 1)
    testbase.assert_equal(
        write_calls[0]["args"],
        ["diskutil", "apfs", "createContainer", "disk2"],
    )
    testbase.assert_equal(write_calls[0]["elevated"], True)
    return


def test_delete_pool_invokes_diskutil_deletecontainer():
    """
        delete_pool dispatches ``diskutil apfs deleteContainer
        <pool>``.
    """
    runner = _MockCommandRunner(
        default_result=RunResult(exit_code=0, stdout="", stderr=""),
    )
    _seed_apfs_list(
        runner=runner,
        payload={
            "Containers": [{"ContainerReference": "disk1", "Volumes": []}],
        },
    )
    manager = MacosStorageManager(
        runner=runner,
        config=MacosStorageManagerConfig(elevated=True),
    )
    result = manager.delete_pool(pool_name="disk1")

    testbase.assert_equal(result.status, MacosStorageActionStatus.SUCCESS)
    write_calls = [
        c for c in runner.calls
        if c["args"][:3] == ["diskutil", "apfs", "deleteContainer"]
    ]
    testbase.assert_equal(len(write_calls), 1)
    testbase.assert_equal(
        write_calls[0]["args"],
        ["diskutil", "apfs", "deleteContainer", "disk1"],
    )
    testbase.assert_true(result.message is not None)
    testbase.assert_true("destroyed" in result.message)
    return


def test_add_to_pool_invokes_resizecontainer_with_zero():
    """
        MYT-638: add_to_pool returns FAILED "not supported on APFS"
        and runs nothing (the tokens after the resizeContainer size
        are partition triplets, not a store to add; diskutil(8)).
    """
    runner = _MockCommandRunner(
        default_result=RunResult(exit_code=0, stdout="", stderr=""),
    )
    manager = MacosStorageManager(
        runner=runner,
        config=MacosStorageManagerConfig(elevated=True),
    )
    result = manager.add_to_pool(pool_name="disk1", disk_id="disk3")

    testbase.assert_equal(result.status, MacosStorageActionStatus.FAILED)
    testbase.assert_true("not supported on APFS" in result.message)
    testbase.assert_equal(result.pool, "disk1")
    testbase.assert_equal(result.target, "disk3")
    testbase.assert_equal(runner.calls, [])
    return


def test_remove_from_pool_invokes_resizecontainer_with_none():
    """
        MYT-638: remove_from_pool returns FAILED "not supported on
        APFS" and runs nothing (no ``resizeContainer ... -none``).
    """
    runner = _MockCommandRunner(
        default_result=RunResult(exit_code=0, stdout="", stderr=""),
    )
    manager = MacosStorageManager(
        runner=runner,
        config=MacosStorageManagerConfig(elevated=True),
    )
    result = manager.remove_from_pool(pool_name="disk1", disk_id="disk2")

    testbase.assert_equal(result.status, MacosStorageActionStatus.FAILED)
    testbase.assert_true("not supported on APFS" in result.message)
    testbase.assert_equal(runner.calls, [])
    return


# ----------------------------------------------------------------------
# get_volume_info / get_disk_info
# ----------------------------------------------------------------------


def test_get_volume_info_parses_output():
    """
        get_volume_info returns the volume matching the id.
    """
    runner = _MockCommandRunner()
    _seed_apfs_list(
        runner=runner,
        payload={
            "Containers": [
                {
                    "ContainerReference": "disk1",
                    "Volumes": [
                        {
                            "DeviceIdentifier": "disk1s2",
                            "Name": "Data",
                            "CapacityCeiling": 50_000_000_000,
                            "CapacityInUse": 12_500_000_000,
                            "FilesystemType": "apfs",
                        },
                    ],
                    "PhysicalStores": [],
                },
            ],
        },
    )
    _seed_diskutil_list(runner=runner, payload={"AllDisksAndPartitions": []})
    manager = MacosStorageManager(
        runner=runner, config=MacosStorageManagerConfig(),
    )
    info = manager.get_volume_info(volume_id="disk1s2")

    testbase.assert_true(info is not None)
    testbase.assert_equal(info.size_bytes, 50_000_000_000)
    testbase.assert_equal(info.used_bytes, 12_500_000_000)
    testbase.assert_equal(info.pool, "disk1")
    return


def test_get_disk_info_parses_output():
    """
        get_disk_info returns the disk matching the id.
    """
    runner = _MockCommandRunner()
    _seed_diskutil_list(
        runner=runner,
        physical=True,
        payload={
            "AllDisksAndPartitions": [
                {
                    "DeviceIdentifier": "disk0",
                    "Size": 500107862016,
                    "Content": "GUID_partition_scheme",
                    "Partitions": [],
                },
            ],
        },
    )
    manager = MacosStorageManager(
        runner=runner, config=MacosStorageManagerConfig(),
    )
    info = manager.get_disk_info(disk_id="disk0")

    testbase.assert_true(info is not None)
    testbase.assert_equal(info.size_bytes, 500107862016)
    testbase.assert_equal(info.partition_style, "GUID_partition_scheme")
    return


# ----------------------------------------------------------------------
# Elevation contract
# ----------------------------------------------------------------------


def test_writes_elevate():
    """
        Write verbs pass ``elevated=True`` when configured.
    """
    runner = _MockCommandRunner(
        default_result=RunResult(exit_code=0, stdout="", stderr=""),
    )
    _seed_apfs_list(runner=runner, payload={"Containers": []})
    _seed_diskutil_list(runner=runner, payload={"AllDisksAndPartitions": []})
    manager = MacosStorageManager(
        runner=runner,
        config=MacosStorageManagerConfig(elevated=True),
    )
    spec = MacosVolumeSpec(
        name="Data", pool="disk1", size_bytes=10_000_000_000,
    )
    manager.create_volume(spec=spec)
    write_calls = [
        c for c in runner.calls
        if c["args"][:3] == ["diskutil", "apfs", "addVolume"]
    ]
    testbase.assert_equal(len(write_calls), 1)
    testbase.assert_equal(write_calls[0]["elevated"], True)
    return


def test_reads_never_elevate():
    """
        Read verbs never pass ``elevated=True`` even when the config
        sets elevated for writes.
    """
    runner = _MockCommandRunner()
    _seed_diskutil_list(
        runner=runner,
        physical=True,
        payload={"AllDisksAndPartitions": []},
    )
    _seed_apfs_list(runner=runner, payload={"Containers": []})
    _seed_diskutil_list(runner=runner, payload={"AllDisksAndPartitions": []})
    manager = MacosStorageManager(
        runner=runner,
        config=MacosStorageManagerConfig(elevated=True),
    )
    manager.list_disks()
    manager.list_volumes()

    for call in runner.calls:
        testbase.assert_equal(call["elevated"], False)
    return


# ----------------------------------------------------------------------
# Error surface
# ----------------------------------------------------------------------


def test_failed_command_surfaces_stderr():
    """
        FAILED writes carry the runner's exit code and stderr.
    """
    runner = _MockCommandRunner()
    _seed_apfs_list(runner=runner, payload={"Containers": []})
    _seed_diskutil_list(runner=runner, payload={"AllDisksAndPartitions": []})
    runner.default_result = RunResult(
        exit_code=2, stdout="", stderr="addVolume failed",
    )
    manager = MacosStorageManager(
        runner=runner,
        config=MacosStorageManagerConfig(elevated=True),
    )
    spec = MacosVolumeSpec(
        name="Data", pool="disk1", size_bytes=1_000_000,
    )
    result = manager.create_volume(spec=spec)

    testbase.assert_equal(result.status, MacosStorageActionStatus.FAILED)
    testbase.assert_equal(result.exit_code, 2)
    testbase.assert_equal(result.stderr, "addVolume failed")
    return


# ----------------------------------------------------------------------
# Module-level parser tests
# ----------------------------------------------------------------------


def test_strip_partition_suffix_removes_trailing_slot():
    """
        ``_strip_partition_suffix`` removes ``sN`` suffixes.
    """
    testbase.assert_equal(
        _strip_partition_suffix(text="disk2s2"), "disk2",
    )
    testbase.assert_equal(_strip_partition_suffix(text="disk0"), "disk0")
    testbase.assert_equal(_strip_partition_suffix(text=""), "")
    return


def test_container_in_apfs_payload_detects_match():
    """
        ``_container_in_apfs_payload`` finds the container by reference.
    """
    payload = {
        "Containers": [
            {"ContainerReference": "disk1"},
            {"ContainerReference": "disk2"},
        ],
    }
    testbase.assert_equal(
        _container_in_apfs_payload(payload=payload, container_id="disk2"),
        True,
    )
    testbase.assert_equal(
        _container_in_apfs_payload(payload=payload, container_id="disk5"),
        False,
    )
    return


def test_disk_in_apfs_container_matches_by_partition_root():
    """
        ``_disk_in_apfs_container`` matches both bare and suffixed
        physical-store ids.
    """
    payload = {
        "Containers": [
            {
                "ContainerReference": "disk1",
                "PhysicalStores": [{"DeviceIdentifier": "disk2s2"}],
            },
        ],
    }
    testbase.assert_equal(
        _disk_in_apfs_container(
            payload=payload, container_id="disk1", disk_id="disk2",
        ),
        True,
    )
    testbase.assert_equal(
        _disk_in_apfs_container(
            payload=payload, container_id="disk1", disk_id="disk3",
        ),
        False,
    )
    return


# ----------------------------------------------------------------------
# MYT-192 / MYT-638 (D38): resize_container, quota, single-device pools
# ----------------------------------------------------------------------


def _container_payload(*, ceiling: int) -> dict:
    rtnval = {
        "Containers": [
            {
                "ContainerReference": "disk1",
                "CapacityCeiling": ceiling,
                "CapacityFree": 10_000_000_000,
                "Volumes": [
                    {
                        "DeviceIdentifier": "disk1s1",
                        "Name": "Macintosh HD",
                        "CapacityInUse": 20_000_000_000,
                        "CapacityQuota": 0,
                        "CapacityReserve": 0,
                    },
                    {
                        "DeviceIdentifier": "disk1s2",
                        "Name": "Data",
                        "CapacityInUse": 1_000_000,
                        "CapacityQuota": 50_000_000_000,
                        "CapacityReserve": 0,
                    },
                ],
                "PhysicalStores": [{"DeviceIdentifier": "disk0s2"}],
            },
        ],
    }
    return rtnval


def test_resize_container_invokes_resizecontainer():
    """
        MYT-192: resize_container dispatches ``diskutil apfs
        resizeContainer <container> <bytes>B`` with elevation and a
        shared-space advisory.
    """
    runner = _MockCommandRunner(
        default_result=RunResult(exit_code=0, stdout="", stderr=""),
    )
    _seed_apfs_list(runner=runner, payload=_container_payload(
        ceiling=500_000_000_000,
    ))
    manager = MacosStorageManager(
        runner=runner, config=MacosStorageManagerConfig(elevated=True),
    )
    result = manager.resize_container(
        container_id="disk1", size_bytes=400_000_000_000,
    )

    testbase.assert_equal(result.status, MacosStorageActionStatus.SUCCESS)
    write_calls = [
        c for c in runner.calls
        if c["args"][:3] == ["diskutil", "apfs", "resizeContainer"]
    ]
    testbase.assert_equal(
        write_calls[0]["args"],
        ["diskutil", "apfs", "resizeContainer", "disk1", "400000000000B"],
    )
    testbase.assert_equal(write_calls[0]["elevated"], True)
    testbase.assert_true("every volume" in result.message)
    return


def test_resize_container_skips_matching_size_and_fails_unknown():
    """
        MYT-192: resize_container is SKIPPED when the container's
        CapacityCeiling already matches, and FAILED for an unknown
        container; ``0`` (grow to fill) is passed through as ``0``.
    """
    runner = _MockCommandRunner(
        default_result=RunResult(exit_code=0, stdout="", stderr=""),
    )
    _seed_apfs_list(runner=runner, payload=_container_payload(
        ceiling=500_000_000_000,
    ))
    manager = MacosStorageManager(
        runner=runner, config=MacosStorageManagerConfig(elevated=True),
    )
    skipped = manager.resize_container(
        container_id="disk1", size_bytes=500_000_000_000,
    )
    missing = manager.resize_container(
        container_id="disk9", size_bytes=500_000_000_000,
    )
    filled = manager.resize_container(container_id="disk1", size_bytes=0)

    testbase.assert_equal(skipped.status, MacosStorageActionStatus.SKIPPED)
    testbase.assert_equal(missing.status, MacosStorageActionStatus.FAILED)
    testbase.assert_equal(filled.status, MacosStorageActionStatus.SUCCESS)
    write_calls = [
        c["args"] for c in runner.calls
        if c["args"][:3] == ["diskutil", "apfs", "resizeContainer"]
    ]
    testbase.assert_equal(
        write_calls, [["diskutil", "apfs", "resizeContainer", "disk1", "0"]],
    )
    return


def test_volume_size_is_the_capacity_quota():
    """
        MYT-638: a volume's size comes from ``CapacityQuota`` (the
        container's ``CapacityCeiling`` is not a volume size), so a
        repeated create_volume with the same quota is SKIPPED.
    """
    runner = _MockCommandRunner(
        default_result=RunResult(exit_code=0, stdout="", stderr=""),
    )
    _seed_apfs_list(runner=runner, payload=_container_payload(
        ceiling=500_000_000_000,
    ))
    _seed_diskutil_list(runner=runner, payload={"AllDisksAndPartitions": []})
    manager = MacosStorageManager(
        runner=runner, config=MacosStorageManagerConfig(elevated=True),
    )
    volumes = manager.list_volumes()
    sizes = {volume.id: volume.size_bytes for volume in volumes}
    testbase.assert_equal(sizes, {"disk1s1": 0, "disk1s2": 50_000_000_000})

    result = manager.create_volume(spec=MacosVolumeSpec(
        name="Data", pool="disk1", size_bytes=50_000_000_000,
    ))
    testbase.assert_equal(result.status, MacosStorageActionStatus.SKIPPED)
    return


def test_create_volume_without_size_has_no_quota():
    """
        MYT-638: ``size_bytes=0`` creates the volume without
        ``-quota``.
    """
    runner = _MockCommandRunner(
        default_result=RunResult(exit_code=0, stdout="", stderr=""),
    )
    _seed_apfs_list(runner=runner, payload={"Containers": []})
    _seed_diskutil_list(runner=runner, payload={"AllDisksAndPartitions": []})
    manager = MacosStorageManager(
        runner=runner, config=MacosStorageManagerConfig(elevated=True),
    )
    manager.create_volume(spec=MacosVolumeSpec(
        name="Scratch", pool="disk1", size_bytes=0,
    ))
    write_calls = [
        c["args"] for c in runner.calls
        if c["args"][:3] == ["diskutil", "apfs", "addVolume"]
    ]
    testbase.assert_equal(
        write_calls,
        [["diskutil", "apfs", "addVolume", "disk1", "apfs", "Scratch"]],
    )
    return


def test_create_pool_refuses_more_than_one_disk():
    """
        MYT-638: diskutil(8) createContainer takes one device; a spec
        with two disks (or none) returns FAILED and runs nothing.
    """
    for disks in [["disk2", "disk3"], []]:
        runner = _MockCommandRunner(
            default_result=RunResult(exit_code=0, stdout="", stderr=""),
        )
        manager = MacosStorageManager(
            runner=runner, config=MacosStorageManagerConfig(elevated=True),
        )
        result = manager.create_pool(
            spec=MacosPoolSpec(name="data", disks=disks),
        )
        testbase.assert_equal(result.status, MacosStorageActionStatus.FAILED)
        testbase.assert_true("exactly one device" in result.message)
        testbase.assert_equal(runner.calls, [])
    return


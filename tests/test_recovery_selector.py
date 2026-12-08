"""恢复选源：mountinfo/sysfs 解析、整盘追溯与求解器单元测试。"""
import sys
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[1]
for p in (str(PROJECT_ROOT), str(PROJECT_ROOT / "examples")):
    if p not in sys.path:
        sys.path.insert(0, p)

from app.selector import (  # noqa: E402
    MAX_ARCHIVES,
    MAX_REPLICAS,
    build_response_payload,
    resolve_claims,
    solve,
)
from app.sysfs import SystemView  # noqa: E402
from recovery_fixture_builder import (  # noqa: E402
    ARCHIVE_MOUNTPOINTS,
    RECOVERY_PID,
    build_recovery_fixture,
)


@pytest.fixture
def rfx(tmp_path):
    return build_recovery_fixture(tmp_path / "rfx")


@pytest.fixture
def rview(rfx):
    return SystemView(rfx.sys_root, rfx.proc_root, rfx.dev_disk_root)


def test_resolve_simple_mountpoint_to_whole_disk(rview):
    res = rview.resolve_mountpoint("/restore/arc1/copy-a", RECOVERY_PID)
    assert res.complete is True
    assert res.whole_disks == frozenset({"sda"})
    assert res.matched_block == "dm-20"
    assert res.matched_major_minor == ["253:20"]
    # 完整设备链：dm-20 -> dm-10 -> sda1 -> sda
    assert set(res.chain) == {"dm-20", "dm-10", "sda1", "sda"}
    assert res.whole_disk_diskseq == 11


def test_resolve_cross_disk_lvm_collects_all_whole_disks(rview):
    res = rview.resolve_mountpoint("/restore/arc2/copy-b", RECOVERY_PID)
    assert res.complete is True
    assert res.whole_disks == frozenset({"sdc", "sdd"})
    assert {"dm-31", "dm-30", "sdc1", "sdd1", "sdc", "sdd"} <= set(res.chain)


def test_resolve_partition_on_shared_disk(rview):
    # arc4/copy-a 在 sdf 的第二个分区 sdf2 上，与 arc3/copy-b(sdf1) 同盘
    res = rview.resolve_mountpoint("/restore/arc4/copy-a", RECOVERY_PID)
    assert res.complete is True
    assert res.whole_disks == frozenset({"sdf"})
    assert "sdf2" in res.chain


def test_unresolvable_mountpoint_marked_incomplete(rview):
    res = rview.resolve_mountpoint("/restore/arc4/copy-b", RECOVERY_PID)
    assert res.complete is False
    assert res.reason == "mountpoint_not_in_mountinfo"
    assert res.whole_disks == frozenset()


def test_block_name_by_dev_id(rview):
    assert rview.block_name_by_dev_id(253, 31) == "dm-31"
    assert rview.block_name_by_dev_id(8, 16) == "sdb"
    assert rview.block_name_by_dev_id(99, 99) is None


def test_partition_parent_disk_fallback(rview, tmp_path):
    # 命名兜底规则（无符号链接时）
    assert rview.partition_parent_disk("nvme0n1p1") == "nvme0n1"
    assert rview.partition_parent_disk("mmcblk0p2") == "mmcblk0"
    assert rview.partition_parent_disk("sdb1") == "sdb"


def test_solver_full_batch_without_occupation(rview):
    archives = [{"archive_id": k, "mountpoints": v} for k, v in ARCHIVE_MOUNTPOINTS.items()]
    claims = resolve_claims(rview, archives, RECOVERY_PID)
    result = solve(claims, {})
    assert result.feasible is True
    assert len(result.chosen) == 4
    by_id = {o.archive_id: o for o in result.chosen}
    # 每归档取排序后第一个可选副本
    assert by_id["arc1"].mountpoint == "/restore/arc1/copy-a"
    assert by_id["arc2"].mountpoint == "/restore/arc2/copy-a"
    assert set(result.chosen_disks()) == {"sda", "sdb", "sde", "sdf"}


def test_solver_reselects_away_from_occupied_disk(rview):
    archives = [{"archive_id": k, "mountpoints": v} for k, v in ARCHIVE_MOUNTPOINTS.items()]
    claims = resolve_claims(rview, archives, RECOVERY_PID)
    result = solve(claims, {"sda": "rb-old"})
    assert result.feasible is True
    by_id = {o.archive_id: o for o in result.chosen}
    # arc1 改选 sdb；arc2 因此不能再选 sdb，回溯到跨盘 sdc/sdd
    assert by_id["arc1"].mountpoint == "/restore/arc1/copy-b"
    assert by_id["arc1"].disks == frozenset({"sdb"})
    assert by_id["arc2"].disks == frozenset({"sdc", "sdd"})
    assert set(result.chosen_disks()) == {"sdb", "sdc", "sdd", "sde", "sdf"}


def test_solver_infeasible_when_all_replica_disks_occupied(rview):
    archives = [
        {"archive_id": "arc1", "mountpoints": ARCHIVE_MOUNTPOINTS["arc1"]},
    ]
    claims = resolve_claims(rview, archives, RECOVERY_PID)
    result = solve(claims, {"sda": "b1", "sdb": "b2"})
    assert result.feasible is False
    assert result.chosen is None
    assert "arc1" in (result.reason_zh or "")
    assert {c["reason"] for c in result.conflicts} == {"disk_occupied_by_active_batch"}
    blocking = {b for c in result.conflicts for b in c["blocking_batches"]}
    assert blocking == {"b1", "b2"}


def test_solver_intra_batch_shared_disk_conflict(rview):
    # arc1/copy-b 与 arc2/copy-a 都在 sdb：同批只给这两个单副本归档时无解
    archives = [
        {"archive_id": "arc1", "mountpoints": ["/restore/arc1/copy-b"]},
        {"archive_id": "arc2", "mountpoints": ["/restore/arc2/copy-a"]},
    ]
    claims = resolve_claims(rview, archives, RECOVERY_PID)
    result = solve(claims, {})
    assert result.feasible is False
    assert "共盘" in (result.reason_zh or "")


def test_incomplete_replica_is_not_selectable(rview):
    archives = [
        {"archive_id": "arc4", "mountpoints": ["/restore/arc4/copy-b"]},
    ]
    claims = resolve_claims(rview, archives, RECOVERY_PID)
    assert claims[0].selectable_options() == []
    result = solve(claims, {})
    assert result.feasible is False
    payload = build_response_payload(result)
    assert payload["archives"][0]["selectable_replica_count"] == 0
    assert payload["archives"][0]["replicas"][0]["selectable"] is False


def test_limits_constants():
    assert MAX_ARCHIVES == 4
    assert MAX_REPLICAS == 3

"""恢复选源的解析与整批求解。

输入（代理提交）：最多 4 份归档，每份最多 3 处可读副本的挂载点。
处理：

1. 用 mountinfo + sysfs 把每个挂载点解析为它依赖的**全部整盘**
   （跨盘 md/LVM 一个挂载点可能对应多块整盘）；查不全的副本标记为不可选；
2. 每份归档各选一处副本，要求选中卷依赖的整盘：
   - 彼此不共盘（批内互斥）；
   - 不与任何在用批次的占用盘共盘（全局互斥）；
3. 全批选齐才算成功，返回每个归档的来源与所用整盘；无解返回结构化原因，
   由 API 层整批退回（不登记、不产生占用）。

求解用带回溯的 DFS（归档 ≤4、副本 ≤3，组合空间极小），并按“依赖整盘数
少优先、挂载点名字典序”确定次序，保证相同输入下选择结果确定。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from .sysfs import MountpointResolution, SystemView

MAX_ARCHIVES = 4
MAX_REPLICAS = 3


@dataclass
class ReplicaOption:
    archive_id: str
    replica_index: int
    mountpoint: str
    resolution: MountpointResolution

    @property
    def selectable(self) -> bool:
        return self.resolution.complete and bool(self.resolution.whole_disks)

    @property
    def disks(self) -> frozenset[str]:
        return self.resolution.whole_disks if self.selectable else frozenset()

    def to_detail(self) -> dict[str, Any]:
        data = self.resolution.to_dict()
        data["replica_index"] = self.replica_index
        data["selectable"] = self.selectable
        return data


@dataclass
class ArchiveClaim:
    archive_id: str
    replicas: list[ReplicaOption] = field(default_factory=list)

    def selectable_options(self) -> list[ReplicaOption]:
        return sorted(
            (opt for opt in self.replicas if opt.selectable),
            key=lambda opt: (len(opt.disks), opt.mountpoint, opt.replica_index),
        )


@dataclass
class SelectionResult:
    feasible: bool
    claims: list[ArchiveClaim]
    chosen: list[ReplicaOption] | None
    occupied_disks: dict[str, str]
    reason_zh: str | None = None
    conflicts: list[dict[str, Any]] = field(default_factory=list)

    def chosen_disks(self) -> list[str]:
        if not self.chosen:
            return []
        disks: set[str] = set()
        for opt in self.chosen:
            disks.update(opt.disks)
        return sorted(disks)


def resolve_claims(
    view: SystemView,
    archives: list[dict[str, Any]],
    pid: int,
) -> list[ArchiveClaim]:
    """对整批申请的全部副本挂载点做一次快照解析。"""
    claims: list[ArchiveClaim] = []
    for archive in archives:
        claim = ArchiveClaim(archive_id=archive["archive_id"])
        for index, mountpoint in enumerate(archive["mountpoints"]):
            resolution = view.resolve_mountpoint(mountpoint, pid)
            claim.replicas.append(
                ReplicaOption(
                    archive_id=claim.archive_id,
                    replica_index=index,
                    mountpoint=mountpoint,
                    resolution=resolution,
                )
            )
        claims.append(claim)
    return claims


def solve(
    claims: list[ArchiveClaim],
    occupied_disks: dict[str, str],
) -> SelectionResult:
    """在批内互斥 + 与在用批次互斥的约束下整批求解。"""
    conflicts: list[dict[str, Any]] = []

    # 先把“与在用批次共盘”的可选副本记录为冲突（它们即使回溯也不会变可行）
    for claim in claims:
        for opt in claim.selectable_options():
            hit = sorted(opt.disks & set(occupied_disks))
            if hit:
                conflicts.append(
                    {
                        "archive_id": claim.archive_id,
                        "replica_index": opt.replica_index,
                        "mountpoint": opt.mountpoint,
                        "disks": hit,
                        "blocking_batches": sorted({occupied_disks[d] for d in hit}),
                        "reason": "disk_occupied_by_active_batch",
                    }
                )

    # 按可选副本数升序排列（最受限的归档先选），提升剪枝效率与稳定性
    ordered = sorted(
        claims,
        key=lambda c: (len(c.selectable_options()), c.archive_id),
    )

    chosen: list[ReplicaOption] = []
    used: set[str] = set()

    def backtrack(pos: int) -> bool:
        if pos == len(ordered):
            return True
        claim = ordered[pos]
        for opt in claim.selectable_options():
            if opt.disks & used:
                continue
            if opt.disks & set(occupied_disks):
                continue
            chosen.append(opt)
            used.update(opt.disks)
            if backtrack(pos + 1):
                return True
            used.difference_update(opt.disks)
            chosen.pop()
        return False

    feasible = backtrack(0)
    if feasible:
        # 按请求中归档的原始顺序回传选择
        by_archive = {opt.archive_id: opt for opt in chosen}
        chosen_in_order = [by_archive[claim.archive_id] for claim in claims]
        return SelectionResult(
            feasible=True,
            claims=claims,
            chosen=chosen_in_order,
            occupied_disks=occupied_disks,
        )

    # 无解：给出每个归档的具体原因，便于代理改选或等待归还后重试
    reason_lines: list[str] = []
    for claim in claims:
        options = claim.selectable_options()
        if not options:
            bad = [opt for opt in claim.replicas if not opt.selectable]
            detail = "；".join(
                f"副本{opt.replica_index}（{opt.mountpoint}）查不全："
                f"{opt.resolution.reason_zh or opt.resolution.reason}"
                for opt in bad
            )
            reason_lines.append(f"归档 {claim.archive_id} 没有可选副本（{detail}）")
            continue
        blocked: list[str] = []
        for opt in options:
            reasons = []
            busy = opt.disks & set(occupied_disks)
            if busy:
                reasons.append(
                    "整盘 " + ",".join(sorted(busy)) + " 被在用批次 "
                    + ",".join(sorted({occupied_disks[d] for d in busy})) + " 占用"
                )
            if reasons:
                blocked.append(f"副本{opt.replica_index}（{opt.mountpoint}）" + "；".join(reasons))
        if blocked:
            reason_lines.append(
                f"归档 {claim.archive_id} 的全部可选副本均不满足约束：" + "；".join(blocked)
            )
        else:
            reason_lines.append(
                f"归档 {claim.archive_id} 与批内其他归档的副本共盘，无法同时选齐"
            )

    return SelectionResult(
        feasible=False,
        claims=claims,
        chosen=None,
        occupied_disks=occupied_disks,
        reason_zh="整批无可行选源：" + "。".join(reason_lines),
        conflicts=conflicts,
    )


def build_response_payload(result: SelectionResult) -> dict[str, Any]:
    """把求解结果（含每个副本的解析细节）转成 API 回包结构。"""
    archives_detail: list[dict[str, Any]] = []
    for claim in result.claims:
        archives_detail.append(
            {
                "archive_id": claim.archive_id,
                "replicas": [opt.to_detail() for opt in claim.replicas],
                "selectable_replica_count": len(claim.selectable_options()),
            }
        )
    return {
        "feasible": result.feasible,
        "archives": archives_detail,
        "conflicts": result.conflicts,
        "occupied_disks": [
            {"disk": disk, "batch_id": batch_id}
            for disk, batch_id in sorted(result.occupied_disks.items())
        ],
        "reason_zh": result.reason_zh,
    }

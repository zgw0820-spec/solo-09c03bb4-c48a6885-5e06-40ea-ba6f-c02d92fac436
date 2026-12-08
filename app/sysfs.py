"""对 sysfs、procfs 与 /dev/disk/by-path 的只读访问层。

所有路径都可通过构造参数重定向到合成夹具树，便于测试与离线样例；
生产环境使用默认的 /sys、/proc、/dev/disk。

本模块只做读取与路径解析，不执行任何特权操作，也不依赖 dmsetup/losetup
等外部命令——多层 holders 关系完全来自 sysfs。
"""
from __future__ import annotations

import hashlib
import json
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .errors import SlotInvalidError


@dataclass(frozen=True)
class SlotResolution:
    slot: str
    by_path_dir: str
    link_path: str
    link_target: str | None
    resolved_path: str
    block_name: str
    major: int | None
    minor: int | None
    major_minor: str | None
    sysfs_visible: bool


@dataclass(frozen=True)
class NamespaceIdentity:
    pid: int
    mnt_link: str | None
    st_dev: int | None
    st_ino: int | None

    @property
    def identity(self) -> str | None:
        # readlink 得到的 mnt:[inode] 是内核给出的挂载命名空间身份；
        # stat 得到的 st_ino 在某些挂载/沙箱环境下与 ns inode 不一致，
        # 因此比较时优先使用 mnt_link。
        return self.mnt_link


@dataclass(frozen=True)
class MountpointResolution:
    """恢复选源：一个副本挂载点 -> 整盘集合的解析结果。"""

    mountpoint: str
    complete: bool
    reason: str | None = None
    reason_zh: str | None = None
    matched_block: str | None = None
    matched_major_minor: list[str] | None = None
    whole_disk: str | None = None
    whole_disks: frozenset[str] = frozenset()
    whole_disk_major_minor: str | None = None
    whole_disk_diskseq: int | None = None
    chain: list[str] | None = None

    def to_dict(self) -> dict[str, Any]:
        data = {
            "mountpoint": self.mountpoint,
            "complete": self.complete,
            "reason": self.reason,
            "reason_zh": self.reason_zh,
            "matched_block": self.matched_block,
            "matched_major_minor": list(self.matched_major_minor or []),
            "whole_disks": sorted(self.whole_disks),
            "chain": list(self.chain or []),
        }
        if self.whole_disk:
            data["whole_disk"] = self.whole_disk
            data["whole_disk_major_minor"] = self.whole_disk_major_minor
            data["whole_disk_diskseq"] = self.whole_disk_diskseq
        return data


def block_name_from_link_target(target: str | None, link: Path) -> str:
    """从 by-path 符号链接目标推导内核块设备名（sdb / nvme0n1 / dm-0 ...）。"""
    candidate: str | None = None
    if target:
        # 典型目标：../../sdb、/dev/sdb、../../disk/by-id/xxx（by-path 一般不会）
        candidate = target.rstrip("/").split("/")[-1] or None
    if not candidate:
        candidate = link.resolve().name
    # 去掉可能的设备节点后缀（理论上不会有）
    return candidate


class SystemView:
    def __init__(
        self,
        sysfs_root: str | os.PathLike[str] = "/sys",
        proc_root: str | os.PathLike[str] = "/proc",
        dev_disk_root: str | os.PathLike[str] = "/dev/disk",
    ) -> None:
        self.sysfs_root = Path(sysfs_root)
        self.proc_root = Path(proc_root)
        self.dev_disk_root = Path(dev_disk_root)
        self.block_root = self.sysfs_root / "class" / "block"
        self.by_path_dir = self.dev_disk_root / "by-path"

    # ------------------------------------------------------------------ 基础读
    @staticmethod
    def _read_text(path: Path) -> str | None:
        try:
            with open(path, "r", encoding="utf-8") as fh:
                return fh.read().strip()
        except OSError:
            return None

    def read_block_file(self, name: str, rel: str) -> str | None:
        return self._read_text(self.block_root / name / rel)

    def block_exists(self, name: str) -> bool:
        return (self.block_root / name).exists()

    def dev_id(self, name: str) -> tuple[int, int] | None:
        value = self.read_block_file(name, "dev")
        if not value or ":" not in value:
            return None
        try:
            major, minor = value.split(":", 1)
            return int(major), int(minor)
        except ValueError:
            return None

    def major_minor(self, name: str) -> str | None:
        dev = self.dev_id(name)
        return f"{dev[0]}:{dev[1]}" if dev else None

    def diskseq(self, name: str) -> int | None:
        value = self.read_block_file(name, "diskseq")
        if value and value.isdigit():
            return int(value)
        return None

    def uevent(self, name: str) -> dict[str, str]:
        text = self.read_block_file(name, "uevent")
        result: dict[str, str] = {}
        if not text:
            return result
        for line in text.splitlines():
            if "=" in line:
                key, val = line.split("=", 1)
                result[key.strip()] = val.strip()
        return result

    def is_partition(self, name: str) -> bool:
        return self.read_block_file(name, "partition") is not None

    def dm_name(self, name: str) -> str | None:
        return self.read_block_file(name, "dm/name")

    def dm_uuid(self, name: str) -> str | None:
        return self.read_block_file(name, "dm/uuid")

    def model(self, name: str) -> str | None:
        return self.read_block_file(name, "device/model")

    # ------------------------------------------------------------- sysfs 关系
    @staticmethod
    def _list_dir_names(path: Path) -> list[str]:
        try:
            return sorted(entry.name for entry in path.iterdir() if not entry.name.startswith("."))
        except OSError:
            return []

    def holder_names(self, name: str) -> list[str]:
        """持有该块设备的上层设备名（dm-0、md0、loop0 等）。"""
        return self._list_dir_names(self.block_root / name / "holders")

    def slave_names(self, name: str) -> list[str]:
        """该设备映射所依赖的下层设备名。"""
        return self._list_dir_names(self.block_root / name / "slaves")

    def partition_names(self, disk_name: str) -> list[str]:
        """整盘目录下带 partition 属性的子目录，按分区号排序。"""
        disk_dir = self.block_root / disk_name
        numbered: list[tuple[int, str]] = []
        try:
            children = list(disk_dir.iterdir())
        except OSError:
            return []
        for child in children:
            part_file = child / "partition"
            if not part_file.exists():
                continue
            raw = self._read_text(part_file)
            try:
                index = int(raw) if raw and raw.isdigit() else 1 << 30
            except ValueError:
                index = 1 << 30
            numbered.append((index, child.name))
        return [name for _, name in sorted(numbered, key=lambda item: (item[0], item[1]))]

    # ------------------------------------------------------------- by-path 槽
    @staticmethod
    def validate_slot_name(slot: str) -> str:
        if not isinstance(slot, str) or not slot:
            raise SlotInvalidError("盘槽名不能为空")
        if (
            slot in (".", "..")
            or "/" in slot
            or "\\" in slot
            or "\x00" in slot
            or Path(slot).name != slot
        ):
            raise SlotInvalidError(
                f"非法盘槽名 {slot!r}：只允许 /dev/disk/by-path 下的单个条目名，"
                "不要包含路径分隔符或相对路径"
            )
        if len(slot) > 256:
            raise SlotInvalidError("盘槽名过长（>256）")
        return slot

    def by_path_map(self) -> dict[str, str | None]:
        """返回 by-path 目录下 槽名 -> 链接目标 的完整映射。"""
        if not self.by_path_dir.is_dir():
            return {}
        mapping: dict[str, str | None] = {}
        for entry in sorted(self.by_path_dir.iterdir(), key=lambda p: p.name):
            try:
                mapping[entry.name] = os.readlink(entry)
            except OSError:
                mapping[entry.name] = None
        return mapping

    def slot_map_digest(self) -> str:
        """整个盘槽映射表的稳定摘要，用于发现任意槽位映射变化。"""
        mapping = self.by_path_map()
        payload = json.dumps(mapping, ensure_ascii=False, sort_keys=True).encode("utf-8")
        return hashlib.sha256(payload).hexdigest()[:16]

    def resolve_slot(self, slot: str) -> SlotResolution:
        slot = self.validate_slot_name(slot)
        link = self.by_path_dir / slot
        is_link = link.is_symlink()
        if not link.exists() and not is_link:
            available = sorted(self.by_path_map())
            from .errors import SlotNotFoundError

            raise SlotNotFoundError(
                f"盘槽 {slot!r} 在 {self.by_path_dir} 下不存在；"
                "请先用 GET /api/v1/slots 查看当前可用盘槽",
                details={"by_path_dir": str(self.by_path_dir), "available_slots": available[:200]},
            )

        target = os.readlink(link) if is_link else None
        block_name = block_name_from_link_target(target, link)
        dev = self.dev_id(block_name)
        return SlotResolution(
            slot=slot,
            by_path_dir=str(self.by_path_dir),
            link_path=str(link),
            link_target=target,
            resolved_path=os.path.realpath(link),
            block_name=block_name,
            major=dev[0] if dev else None,
            minor=dev[1] if dev else None,
            major_minor=f"{dev[0]}:{dev[1]}" if dev else None,
            sysfs_visible=self.block_exists(block_name),
        )

    def list_slots(self) -> dict[str, Any]:
        mapping = self.by_path_map()
        slots: list[dict[str, Any]] = []
        part_suffix = re.compile(r"-part\d+$")
        for name, target in mapping.items():
            block_name = block_name_from_link_target(target, self.by_path_dir / name)
            visible = self.block_exists(block_name)
            dev = self.dev_id(block_name) if visible else None
            if part_suffix.search(name):
                entry_type = "partition_link"
            elif visible and self.is_partition(block_name):
                entry_type = "partition"
            else:
                entry_type = "disk"
            slots.append(
                {
                    "slot": name,
                    "entry_type": entry_type,
                    "link_target": target,
                    "link_path": str(self.by_path_dir / name),
                    "resolved_path": os.path.realpath(self.by_path_dir / name),
                    "block_name": block_name,
                    "major_minor": f"{dev[0]}:{dev[1]}" if dev else None,
                    "diskseq": self.diskseq(block_name) if visible else None,
                    "model": self.model(block_name) if visible else None,
                    "sysfs_visible": visible,
                }
            )
        return {
            "by_path_dir": str(self.by_path_dir),
            "available": self.by_path_dir.is_dir(),
            "count": len(slots),
            "slots": slots,
        }

    # ------------------------------------------------------------- 进程命名空间
    def namespace_identity(self, pid: int) -> NamespaceIdentity | None:
        ns_link = self.proc_root / str(pid) / "ns" / "mnt"
        try:
            link_value = os.readlink(ns_link)
        except OSError:
            return None
        try:
            stat_result = os.stat(ns_link)
            st_dev, st_ino = stat_result.st_dev, stat_result.st_ino
        except OSError:
            st_dev = st_ino = None
        return NamespaceIdentity(pid=pid, mnt_link=link_value, st_dev=st_dev, st_ino=st_ino)

    def read_mountinfo(self, pid: int) -> str:
        path = self.proc_root / str(pid) / "mountinfo"
        try:
            return path.read_text(encoding="utf-8")
        except FileNotFoundError as exc:
            from .errors import ProcessMountInfoUnavailable

            raise ProcessMountInfoUnavailable(
                f"目标进程 PID {pid} 的 mountinfo 不存在（{path}）："
                "进程可能已退出，或容器未挂载宿主 /proc；请确认 PID 与 PROC_ROOT",
                details={"path": str(path), "pid": pid},
            ) from exc
        except PermissionError as exc:
            from .errors import ProcessMountInfoUnavailable

            raise ProcessMountInfoUnavailable(
                f"无权读取 PID {pid} 的 mountinfo（{path}）：请以 root 运行或检查 /proc 挂载",
                details={"path": str(path), "pid": pid},
            ) from exc
        except OSError as exc:
            from .errors import ProcessMountInfoUnavailable

            raise ProcessMountInfoUnavailable(
                f"读取 PID {pid} 的 mountinfo 失败：{exc}",
                details={"path": str(path), "pid": pid},
            ) from exc

    def read_swaps(self) -> str | None:
        return self._read_text(self.proc_root / "swaps")

    # ----------------------------------------------------- 恢复选源：挂载点解析
    def resolve_mountpoint(self, mountpoint: str, pid: int) -> MountpointResolution:
        """把代理提交的挂载点解析为它依赖的全部整盘。

        步骤（全部基于 mountinfo + sysfs，不访问挂载点本身，避免对客户端
        提交路径产生 IO/副作用）：
          1. 在目标进程 mountinfo 中按挂载点（octal 转义还原后）精确匹配；
          2. 取挂载条目的 major:minor，在 sysfs class/block 中找到对应块设备；
          3. 沿 slaves/ 反向展开整棵下层树，收集全部整盘（跨盘 md/LVM 会有多个）。
        任一环节查不全都返回 ``complete=False`` 并附原因，调用方据此将该副本
        标记为不可选。
        """
        from .mountinfo import parse_mountinfo, unescape_octal

        target = unescape_octal(mountpoint)
        text = self.read_mountinfo(pid)
        entries = parse_mountinfo(text)
        matched = [entry for entry in entries if entry.mount_point == target]
        if not matched:
            return MountpointResolution(
                mountpoint=mountpoint,
                complete=False,
                reason="mountpoint_not_in_mountinfo",
                reason_zh=(
                    f"挂载点 {mountpoint!r} 未出现在 PID {pid} 的 mountinfo 中，"
                    "无法关联块设备"
                ),
            )

        block_candidates: list[str] = []
        dev_numbers: list[str] = []
        for entry in matched:
            dev_numbers.append(entry.major_minor)
            name = self.block_name_by_dev_id(entry.dev_major, entry.dev_minor)
            if name:
                block_candidates.append(name)
        if not block_candidates:
            return MountpointResolution(
                mountpoint=mountpoint,
                complete=False,
                reason="block_device_not_in_sysfs",
                reason_zh=(
                    f"挂载点 {mountpoint!r} 的设备号 {sorted(set(dev_numbers))} 在 "
                    f"{self.block_root} 下找不到对应块设备"
                ),
                matched_major_minor=sorted(set(dev_numbers)),
            )

        block_name = block_candidates[0]
        wholes, complete, chain = self.trace_all_whole_disks(block_name)
        if not complete or not wholes:
            return MountpointResolution(
                mountpoint=mountpoint,
                complete=False,
                reason="whole_disk_not_resolvable",
                reason_zh=(
                    f"块设备 {block_name} 无法沿 slaves 完整追溯到整盘（链路上有设备在 "
                    "sysfs 中缺失或分区找不到父整盘），该副本不可选"
                ),
                matched_block=block_name,
                matched_major_minor=sorted(set(dev_numbers)),
                whole_disks=frozenset(wholes),
                chain=chain,
            )

        first_whole = sorted(wholes)[0]
        whole_dev = self.dev_id(first_whole)
        return MountpointResolution(
            mountpoint=mountpoint,
            complete=True,
            matched_block=block_name,
            matched_major_minor=sorted(set(dev_numbers)),
            whole_disk=first_whole,
            whole_disks=frozenset(wholes),
            whole_disk_major_minor=f"{whole_dev[0]}:{whole_dev[1]}" if whole_dev else None,
            whole_disk_diskseq=self.diskseq(first_whole),
            chain=chain,
        )

    def block_name_by_dev_id(self, major: int, minor: int) -> str | None:
        """按 major:minor 在 sysfs class/block 中反查块设备名。"""
        wanted = f"{major}:{minor}"
        try:
            entries = list(self.block_root.iterdir())
        except OSError:
            return None
        for entry in entries:
            if self._read_text(entry / "dev") == wanted:
                return entry.name
        return None

    def partition_parent_disk(self, partition_name: str) -> str | None:
        """分区名 -> 所属整盘名。优先用 sysfs 真实父目录，再用命名规则兜底。"""
        # 真实 sysfs：class/block/<part> 是指向 .../block/<disk>/<part> 的符号链接
        link = self.block_root / partition_name
        try:
            target = os.readlink(link) if link.is_symlink() else None
        except OSError:
            target = None
        if target:
            resolved = (link.parent / target).resolve()
            # .../class/block/<disk>/<part> 的父目录名即整盘
            parent_name = resolved.parent.name
            if parent_name and parent_name != "block" and self.block_exists(parent_name):
                return parent_name
        # 兜底：sdb1 -> sdb、nvme0n1p1 -> nvme0n1、mmcblk0p1 -> mmcblk0
        stripped = re.sub(r"(p?\d+)$", "", partition_name)
        return stripped or None

    def trace_all_whole_disks(self, name: str) -> tuple[set[str], bool, list[str]]:
        """从任一映射层/分区展开 slaves 树，收集依赖到的全部整盘。

        返回 (整盘名集合, complete, 访问过的设备链)。任一节点查不全（sysfs
        缺失、分区找不到父整盘、关系成环触发保护）时 complete=False，
        调用方应把对应副本判为不可选。
        """
        visited: set[str] = set()
        wholes: set[str] = set()
        chain: list[str] = []
        complete = True
        stack = [name]
        guard = 0
        while stack:
            guard += 1
            if guard > 4096:  # 防御性：sysfs 关系异常成环时不死循环
                complete = False
                break
            current = stack.pop()
            if current in visited:
                continue
            if not self.block_exists(current):
                complete = False
                continue
            visited.add(current)
            chain.append(current)
            slaves = self.slave_names(current)
            if slaves:
                stack.extend(slaves)
                continue
            if self.is_partition(current):
                parent = self.partition_parent_disk(current)
                if parent and self.block_exists(parent):
                    if parent not in visited:
                        stack.append(parent)
                    continue
                complete = False
                continue
            wholes.add(current)
        return wholes, complete, chain

"""恢复选源的合成拓扑构造器（仅用标准库）。

构造 6 块整盘、分区、dm-crypt/LVM 多层 holders 与一份目标进程 mountinfo，
覆盖恢复选源需要的全部判定情形：

整盘与挂载点布局（mountinfo 中全部可读，除特别说明外）::

    sda(8:0,seq11)  sda1 -> dm-10(crypt-a) -> dm-20(lv-a1)  挂载 /restore/arc1/copy-a
    sdb(8:16,seq12) sdb1 -> dm-11(crypt-b) -> dm-21(lv-b1)  挂载 /restore/arc1/copy-b
                                                  lv-b2)    挂载 /restore/arc2/copy-a
    sdc(8:32,seq13) sdc1 ─┐
    sdd(8:48,seq14) sdd1 ─┴-> dm-30(cross-vg, 跨 sdc+sdd)
                            -> dm-31(lv-cross)              挂载 /restore/arc2/copy-b
    sde(8:64,seq15) sde1 -> dm-12(crypt-e) -> dm-22(lv-e1)  挂载 /restore/arc3/copy-a
    sdf(8:80,seq16) sdf1 -> dm-13(crypt-f) -> dm-23(lv-f1)  挂载 /restore/arc3/copy-b
    sdf 另有第二个分区 sdf2 -> dm-24(lv-f2)                   挂载 /restore/arc4/copy-a

关键演示点：

- 归档 arc1 的两份副本分别在 sda、sdb 上（可改选）；
- arc2/copy-a 落在 sdb，与 arc1/copy-b 共盘，同批不能同时选；
  arc2/copy-b 是跨 sdc+sdd 的 LVM，一个挂载点依赖两块整盘；
- arc4/copy-a 与 arc3/copy-b 同在 sdf（不同分区/逻辑卷），共盘冲突；
- /restore/arc4/copy-b 故意**不写进 mountinfo**，模拟查不全 → 不可选；
- 在用批次（由演示或测试预先登记）占用某块盘后，相关副本整批退回。
"""
from __future__ import annotations

import shutil
import sys
from dataclasses import dataclass
from pathlib import Path

RECOVERY_PID = 5510
RECOVERY_NS = "mnt:[4026538810]"

# 归档 -> 副本挂载点（arc4 的 copy-b 不在 mountinfo 中，用于“查不全不可选”）
ARCHIVE_MOUNTPOINTS: dict[str, list[str]] = {
    "arc1": ["/restore/arc1/copy-a", "/restore/arc1/copy-b"],
    "arc2": ["/restore/arc2/copy-a", "/restore/arc2/copy-b"],
    "arc3": ["/restore/arc3/copy-a", "/restore/arc3/copy-b"],
    "arc4": ["/restore/arc4/copy-a", "/restore/arc4/copy-b"],
}

# 挂载点 -> (挂载所在块设备, major:minor)
MOUNT_DEVICE: dict[str, tuple[str, str]] = {
    "/restore/arc1/copy-a": ("dm-20", "253:20"),
    "/restore/arc1/copy-b": ("dm-21", "253:21"),
    "/restore/arc2/copy-a": ("dm-21", "253:21"),
    "/restore/arc2/copy-b": ("dm-31", "253:31"),
    "/restore/arc3/copy-a": ("dm-22", "253:22"),
    "/restore/arc3/copy-b": ("dm-23", "253:23"),
    "/restore/arc4/copy-a": ("dm-24", "253:24"),
    # /restore/arc4/copy-b 有意缺失
}


@dataclass(frozen=True)
class RecoveryFixture:
    root: Path
    sys_root: Path
    proc_root: Path
    dev_disk_root: Path
    state_dir: Path
    pid: int = RECOVERY_PID


def _write(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


def _symlink(link: Path, target: Path) -> None:
    link.parent.mkdir(parents=True, exist_ok=True)
    if link.is_symlink() or link.exists():
        link.unlink()
    link.symlink_to(target)


def _block(sys_root: Path, path: str, major: int, minor: int, *, seq=None,
           devtype: str = "disk", partition: int | None = None,
           dm_name: str | None = None) -> Path:
    dev_dir = sys_root / "class" / "block" / path
    dev_dir.mkdir(parents=True, exist_ok=True)
    _write(dev_dir / "dev", f"{major}:{minor}\n")
    if seq is not None:
        _write(dev_dir / "diskseq", f"{seq}\n")
    lines = [f"MAJOR={major}", f"MINOR={minor}",
             f"DEVNAME={path.split('/')[-1]}", f"DEVTYPE={devtype}"]
    if seq is not None:
        lines.append(f"DISKSEQ={seq}")
    _write(dev_dir / "uevent", "\n".join(lines) + "\n")
    if partition is not None:
        _write(dev_dir / "partition", f"{partition}\n")
    if dm_name is not None:
        _write(dev_dir / "dm" / "name", f"{dm_name}\n")
        _write(dev_dir / "dm" / "uuid", f"DM-{dm_name}\n")
    (dev_dir / "holders").mkdir(parents=True, exist_ok=True)
    (dev_dir / "slaves").mkdir(parents=True, exist_ok=True)
    return dev_dir


def _holder(holder_dir: Path, holder: Path, name: str) -> None:
    _symlink(holder_dir / "holders" / name, holder)
    _symlink(holder / "slaves" / holder_dir.name, holder_dir)


def build_recovery_fixture(root: str | Path) -> RecoveryFixture:
    root = Path(root)
    root.mkdir(parents=True, exist_ok=True)
    for sub in ("sys", "proc", "dev"):
        shutil.rmtree(root / sub, ignore_errors=True)
    sys_root = root / "sys"
    proc_root = root / "proc"
    dev_disk_root = root / "dev" / "disk"
    state_dir = root / "state"
    block = sys_root / "class" / "block"

    # ---- 6 块整盘
    disks = {
        "sda": (8, 0, 11), "sdb": (8, 16, 12), "sdc": (8, 32, 13),
        "sdd": (8, 48, 14), "sde": (8, 64, 15), "sdf": (8, 80, 16),
    }
    for name, (maj, minr, seq) in disks.items():
        _block(sys_root, name, maj, minr, seq=seq)

    # ---- 分区（sdf 有两个分区）
    parts = {
        "sda/sda1": (8, 1, 1), "sdb/sdb1": (8, 17, 1),
        "sdc/sdc1": (8, 33, 1), "sdd/sdd1": (8, 49, 1),
        "sde/sde1": (8, 65, 1), "sdf/sdf1": (8, 81, 1),
        "sdf/sdf2": (8, 82, 2),
    }
    for path, (maj, minr, pidx) in parts.items():
        pdir = _block(sys_root, path, maj, minr, devtype="partition", partition=pidx)
        disk = path.split("/")[0]
        _symlink(block / path.split("/")[-1], pdir)

    # ---- dm 层
    dms = {
        "dm-10": (253, 10, "crypt-a"), "dm-11": (253, 11, "crypt-b"),
        "dm-12": (253, 12, "crypt-e"), "dm-13": (253, 13, "crypt-f"),
        "dm-20": (253, 20, "vg1-lv-a1"), "dm-21": (253, 21, "vg1-lv-b1"),
        "dm-22": (253, 22, "vg1-lv-e1"), "dm-23": (253, 23, "vg1-lv-f1"),
        "dm-24": (253, 24, "vg1-lv-f2"),
        "dm-30": (253, 30, "vgcross-lv0"), "dm-31": (253, 31, "vgcross-lv1"),
    }
    dm_dirs: dict[str, Path] = {}
    for name, (maj, minr, dmn) in dms.items():
        dm_dirs[name] = _block(sys_root, name, maj, minr, dm_name=dmn)

    # ---- holders/slaves 关系
    sda1 = block / "sda" / "sda1"
    sdb1 = block / "sdb" / "sdb1"
    sdc1 = block / "sdc" / "sdc1"
    sdd1 = block / "sdd" / "sdd1"
    sde1 = block / "sde" / "sde1"
    sdf1 = block / "sdf" / "sdf1"
    sdf2 = block / "sdf" / "sdf2"

    _holder(sda1, dm_dirs["dm-10"], "dm-10")
    _holder(dm_dirs["dm-10"], dm_dirs["dm-20"], "dm-20")
    _holder(sdb1, dm_dirs["dm-11"], "dm-11")
    _holder(dm_dirs["dm-11"], dm_dirs["dm-21"], "dm-21")
    _holder(sde1, dm_dirs["dm-12"], "dm-12")
    _holder(dm_dirs["dm-12"], dm_dirs["dm-22"], "dm-22")
    _holder(sdf1, dm_dirs["dm-13"], "dm-13")
    _holder(dm_dirs["dm-13"], dm_dirs["dm-23"], "dm-23")
    _holder(sdf2, dm_dirs["dm-24"], "dm-24")
    # 跨盘 LVM：dm-30 同时持有 sdc1 与 sdd1
    _holder(sdc1, dm_dirs["dm-30"], "dm-30")
    _holder(sdd1, dm_dirs["dm-30"], "dm-30")
    _holder(dm_dirs["dm-30"], dm_dirs["dm-31"], "dm-31")

    # ---- 进程 mountinfo（arc4/copy-b 故意缺失）
    lines = [
        "100 1 8:1 / /workspace rw,relatime - ext4 /dev/sda1 rw",  # 噪声
    ]
    mount_id = 9000
    for mountpoint, (dev_name, mm) in sorted(MOUNT_DEVICE.items()):
        lines.append(
            f"{mount_id} 1 {mm} / {mountpoint} rw,relatime shared:9 - xfs "
            f"/dev/mapper/{dms[dev_name][2]} rw"
        )
        mount_id += 1
    proc_pid = proc_root / str(RECOVERY_PID)
    _write(proc_pid / "mountinfo", "\n".join(lines) + "\n")
    ns_dir = proc_pid / "ns"
    ns_dir.mkdir(parents=True, exist_ok=True)
    _symlink(ns_dir / "mnt", Path(RECOVERY_NS))
    _write(proc_root / "swaps", "Filename\t\t\tType\t\tSize\t\tUsed\tPriority\n")

    # by-path 槽位（恢复选源主要靠 mountinfo，槽位仅为保持视图完整）
    by_path = dev_disk_root / "by-path"
    by_path.mkdir(parents=True, exist_ok=True)
    for idx, name in enumerate(disks, start=1):
        _symlink(by_path / f"pci-0000:05:00.0-ata-{idx}", Path(f"../../{name}"))

    return RecoveryFixture(
        root=root, sys_root=sys_root, proc_root=proc_root,
        dev_disk_root=dev_disk_root, state_dir=state_dir,
    )


def main(argv: list[str] | None = None) -> int:
    argv = argv if argv is not None else sys.argv[1:]
    target = Path(argv[0]) if argv else Path("./.recovery-fixture")
    fx = build_recovery_fixture(target)
    print(f"recovery fixture at {fx.root}")
    print(f"  SYSFS_ROOT={fx.sys_root}\n  PROC_ROOT={fx.proc_root}")
    print(f"  DEV_DISK_ROOT={fx.dev_disk_root}\n  pid={fx.pid}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

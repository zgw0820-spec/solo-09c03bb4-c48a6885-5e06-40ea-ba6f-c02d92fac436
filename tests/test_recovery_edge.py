"""恢复选源边界分支：sysfs 缺设备、坏 slaves 链、转义挂载点、状态目录不可写。"""
import sys
from pathlib import Path

from fastapi.testclient import TestClient

PROJECT_ROOT = Path(__file__).resolve().parents[1]
for p in (str(PROJECT_ROOT), str(PROJECT_ROOT / "examples")):
    if p not in sys.path:
        sys.path.insert(0, p)

from app.config import Settings  # noqa: E402
from app.main import create_app  # noqa: E402
from app.recovery import RecoveryBatchStore  # noqa: E402
from app.sysfs import SystemView  # noqa: E402

PID = 7788


def _write(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


def _block(root: Path, name: str, major: int, minor: int, *, partition: int | None = None) -> Path:
    d = root / "sys" / "class" / "block" / name
    d.mkdir(parents=True, exist_ok=True)
    _write(d / "dev", f"{major}:{minor}\n")
    _write(d / "uevent", f"MAJOR={major}\nMINOR={minor}\nDEVNAME={name.split('/')[-1]}\nDEVTYPE=disk\n")
    if partition is not None:
        _write(d / "partition", f"{partition}\n")
    (d / "holders").mkdir(parents=True, exist_ok=True)
    (d / "slaves").mkdir(parents=True, exist_ok=True)
    return d


def _minimal_view(tmp_path: Path, mountinfo: str) -> SystemView:
    root = tmp_path / "edge"
    proc_pid = root / "proc" / str(PID)
    _write(proc_pid / "mountinfo", mountinfo)
    ns = proc_pid / "ns"
    ns.mkdir(parents=True, exist_ok=True)
    (ns / "mnt").symlink_to("mnt:[4026531234]")
    (root / "dev" / "disk" / "by-path").mkdir(parents=True, exist_ok=True)
    return SystemView(root / "sys", root / "proc", root / "dev" / "disk")


def test_mountinfo_devid_missing_in_sysfs(tmp_path):
    view = _minimal_view(
        tmp_path,
        f"1 1 42:7 / /data/x rw - xfs /dev/mapper/ghost rw\n",
    )
    res = view.resolve_mountpoint("/data/x", PID)
    assert res.complete is False
    assert res.reason == "block_device_not_in_sysfs"
    assert res.matched_major_minor == ["42:7"]


def test_broken_slaves_chain_marks_incomplete(tmp_path):
    view = _minimal_view(
        tmp_path,
        f"1 1 253:8 / /data/y rw - xfs /dev/mapper/broken rw\n",
    )
    dm = _block(tmp_path / "edge", "dm-8", 253, 8)
    # slaves 指向一个 sysfs 中不存在的设备
    (dm / "slaves" / "ghost0").symlink_to(tmp_path / "edge" / "sys" / "class" / "block" / "ghost0")
    res = view.resolve_mountpoint("/data/y", PID)
    assert res.complete is False
    assert res.reason == "whole_disk_not_resolvable"
    assert res.matched_block == "dm-8"


def test_octal_escaped_mountpoint_matches(tmp_path):
    view = _minimal_view(
        tmp_path,
        f"1 1 8:32 / /backup/arc\\040copy rw - xfs /dev/sdc1 rw\n",
    )
    _block(tmp_path / "edge", "sdc", 8, 32)
    part = _block(tmp_path / "edge", "sdc/sdc1", 8, 33, partition=1)
    (tmp_path / "edge" / "sys" / "class" / "block" / "sdc1").symlink_to(part)
    res = view.resolve_mountpoint("/backup/arc copy", PID)
    assert res.complete is True
    assert res.whole_disks == frozenset({"sdc"})


def test_unwritable_state_dir_returns_503(tmp_path, monkeypatch):
    root = tmp_path / "ro"
    (root / "sys").mkdir(parents=True)
    (root / "proc" / str(PID)).mkdir(parents=True)
    _write(root / "proc" / str(PID) / "mountinfo",
           "1 1 8:0 / /d rw - xfs /dev/sda rw\n")
    (root / "dev" / "disk" / "by-path").mkdir(parents=True)
    _block(root, "sda", 8, 0)

    state_dir = tmp_path / "state"
    state_dir.mkdir()
    store = RecoveryBatchStore(state_dir)
    # 模拟不可写：os.access 与实际写入都拒绝
    monkeypatch.setattr(store, "_writable", False)
    settings = Settings(
        sysfs_root=str(root / "sys"),
        proc_root=str(root / "proc"),
        dev_disk_root=str(root / "dev" / "disk"),
        state_dir=str(state_dir),
    )
    app = create_app(settings, recovery_store=store)
    with TestClient(app) as client:
        r = client.post(
            "/api/v1/recovery/apply",
            json={"pid": PID, "archives": [{"archive_id": "a", "mountpoints": ["/d"]}]},
        )
        assert r.status_code == 503
        assert r.json()["error"]["code"] == "recovery_state_unavailable"
        # 只读视图仍可查询
        assert client.get("/api/v1/recovery/batches").status_code == 200

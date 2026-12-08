"""恢复选源批次的登记、并发互斥与持久化。

关键语义（对应需求）：

- 一次恢复申请是“整批”的：最多 4 份归档，每份最多 3 处可读副本；
- 每份归档各选一处副本，选中卷彼此、以及与所有在用批次都不能共盘；
- 全批选齐才一次登记；无解整批退回，不留下任何占用；
- 进程内用一把可重入锁串行化“解析 + 求解 + 登记”，因此并发申请不可能
  抢到同一块盘（FastAPI 同步路由在线程池中执行，锁是必须的）；
- 批次以 JSON 原子写持久化，服务重启后未归还的批次仍被加载并继续避让；
- 归还按批次号进行，重复归还幂等，不影响其他批次。

恢复期间挂载和设备关系固定：本模块只在申请瞬间读取一次 sysfs/mountinfo
快照并据此求解，批次存活期内不再重新解析（重新申请/改选会重新取数）。
"""
from __future__ import annotations

import json
import os
import tempfile
import threading
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .errors import RecoveryBatchNotFoundError, RecoveryStateUnavailableError


def _utc_now() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


class RecoveryBatchStore:
    """批次持久化 + 全局申请互斥锁。"""

    def __init__(self, state_dir: str | os.PathLike[str]):
        self.state_dir = Path(state_dir)
        self.path = self.state_dir / "recovery_batches.json"
        self._lock = threading.RLock()
        try:
            self.state_dir.mkdir(parents=True, exist_ok=True)
            self._writable = os.access(self.state_dir, os.W_OK)
        except OSError:
            self._writable = False
        self._batches: dict[str, dict[str, Any]] = self._load()

    # ------------------------------------------------------------------ 基础
    @property
    def lock(self) -> threading.RLock:
        """申请/归还临界区使用的可重入锁。"""
        return self._lock

    @property
    def writable(self) -> bool:
        return self._writable

    def _load(self) -> dict[str, dict[str, Any]]:
        try:
            with open(self.path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
        except (FileNotFoundError, json.JSONDecodeError, OSError):
            return {}
        if not isinstance(data, dict):
            return {}
        # 只接纳结构正确的记录，避免坏文件导致服务无法启动
        return {bid: rec for bid, rec in data.items() if isinstance(rec, dict) and "batch_id" in rec}

    def _persist_locked(self) -> None:
        """调用方必须持有 self._lock。"""
        if not self._writable:
            raise RecoveryStateUnavailableError(
                f"状态目录 {self.state_dir} 不可写，无法登记恢复批次；"
                "请检查 STATE_DIR 挂载与权限"
            )
        fd, tmp_name = tempfile.mkstemp(
            prefix=".recovery_batches.", suffix=".json", dir=self.state_dir
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(self._batches, fh, ensure_ascii=False, indent=2)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp_name, self.path)
        except OSError as exc:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise RecoveryStateUnavailableError(
                f"写入恢复批次文件失败：{exc}", details={"path": str(self.path)}
            ) from exc

    # ------------------------------------------------------------------ 查询
    def active_batches(self) -> list[dict[str, Any]]:
        """未归还的在用批次（按登记时间升序）。"""
        with self._lock:
            items = [rec for rec in self._batches.values() if rec.get("status") == "active"]
            return sorted(items, key=lambda rec: rec.get("registered_at", ""))

    def occupied_disks(self) -> dict[str, str]:
        """在用批次占用的整盘 -> 占用该盘的批次号（供冲突判定与提示）。"""
        occupied: dict[str, str] = {}
        with self._lock:
            for rec in self.active_batches():
                for disk in rec.get("disks", []):
                    occupied.setdefault(disk, rec["batch_id"])
        return occupied

    def get(self, batch_id: str) -> dict[str, Any] | None:
        with self._lock:
            rec = self._batches.get(batch_id)
            return json.loads(json.dumps(rec, ensure_ascii=False)) if rec else None

    def list_batches(self) -> list[dict[str, Any]]:
        with self._lock:
            return [
                json.loads(json.dumps(rec, ensure_ascii=False))
                for rec in sorted(
                    self._batches.values(),
                    # 时间相同（秒级时间戳）时以批次号兜底，保证顺序稳定
                    key=lambda r: (r.get("registered_at", ""), r.get("batch_id", "")),
                    reverse=True,
                )
            ]

    # ------------------------------------------------------------------ 登记
    def register_locked(
        self,
        *,
        archives: list[dict[str, Any]],
        selections: list[dict[str, Any]],
        disks: list[str],
        request_summary: dict[str, Any],
    ) -> dict[str, Any]:
        """全批选齐后一次登记。调用方必须持有 lock，且已自行完成冲突校验。"""
        batch_id = "rb-" + uuid.uuid4().hex[:16]
        now = _utc_now()
        record = {
            "batch_id": batch_id,
            "status": "active",
            "registered_at": now,
            "released_at": None,
            "release_count": 0,
            "disks": sorted(set(disks)),
            "request": request_summary,
            "archives": archives,
            "selections": selections,
        }
        self._batches[batch_id] = record
        self._persist_locked()
        return json.loads(json.dumps(record, ensure_ascii=False))

    # ------------------------------------------------------------------ 归还
    def release(self, batch_id: str) -> dict[str, Any]:
        """凭批次号归还；重复归还幂等，不影响其他批次。"""
        with self._lock:
            record = self._batches.get(batch_id)
            if record is None:
                raise RecoveryBatchNotFoundError(
                    f"批次号 {batch_id!r} 不存在（可能已被清理，或批次号有误）",
                    details={"batch_id": batch_id},
                )
            already_released = record.get("status") != "active"
            record["release_count"] = int(record.get("release_count", 0)) + 1
            if already_released:
                # 幂等：重复归还不改写占用状态，只累计次数并原样返回
                return json.loads(json.dumps(record, ensure_ascii=False))
            record["status"] = "released"
            record["released_at"] = _utc_now()
            self._persist_locked()
            return json.loads(json.dumps(record, ensure_ascii=False))

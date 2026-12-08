#!/usr/bin/env python3
"""恢复选源端到端可调用样例（合成拓扑 + 真实 HTTP）。

演示剧本（所有断言失败即退出码 1）：

  0. 生成 6 盘合成拓扑并拉起 uvicorn 子进程；
  1. 首批 4 份归档整批申请：全批选齐，回传各归档来源与批次号；
     验证跨盘 LVM 副本的挂载点同时占用两块整盘；
  2. 改选副本：第二批用与第一批冲突的组合 → 整批退回（409），
     改选不共盘副本后申请成功；
  3. 冲突明细：构造一份与在用批次必然共盘的申请，检查 conflicts 与
     occupied_disks；
  4. 归还：凭批次号归还，重复归还幂等，不影响其他批次；
  5. 归还后重新申请同一组合成功；
  6. 重启持久化：停掉 API 再拉起，未归还批次仍被避让；
  7. 查不全不可选：mountinfo 中不存在的挂载点被标记 selectable=false；
  8. 并发申请：多线程同时争抢同一批盘，只有一个申请能登记成功。

用法：
    python examples/run_recovery_demo.py
    DEMO_PORT=8101 DEMO_ROOT=/tmp/dg-recovery-demo python examples/run_recovery_demo.py
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
PROJECT_ROOT = HERE.parent
sys.path.insert(0, str(PROJECT_ROOT))
sys.path.insert(0, str(HERE))

from recovery_fixture_builder import (  # noqa: E402
    ARCHIVE_MOUNTPOINTS,
    RECOVERY_PID,
    build_recovery_fixture,
)

PORT = int(os.environ.get("DEMO_PORT", "8101"))
ROOT = Path(
    os.environ.get(
        "DEMO_ROOT", str(Path(tempfile.gettempdir()) / "disk-guard-recovery-demo")
    )
)


class Checker:
    def __init__(self) -> None:
        self.total = 0
        self.failures: list[str] = []

    def expect(self, condition: bool, label: str, detail: str = "") -> None:
        self.total += 1
        if condition:
            print(f"  \033[32m[PASS]\033[0m {label}")
        else:
            print(f"  \033[31m[FAIL]\033[0m {label}" + (f" :: {detail}" if detail else ""))
            self.failures.append(label)


def http(method: str, path: str, body: dict | None = None) -> tuple[int, dict]:
    data = None if body is None else json.dumps(body, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        f"http://127.0.0.1:{PORT}{path}",
        data=data,
        method=method,
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode("utf-8"))


def save_json(name: str, payload: dict) -> None:
    (ROOT / name).write_text(
        json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
    )


def apply_body(archive_ids: list[str]) -> dict:
    return {
        "pid": RECOVERY_PID,
        "archives": [
            {"archive_id": aid, "mountpoints": ARCHIVE_MOUNTPOINTS[aid]}
            for aid in archive_ids
        ],
    }


def start_api(paths) -> subprocess.Popen:
    log_fh = open(ROOT / "server.log", "w", encoding="utf-8")
    env = os.environ.copy()
    # 传播当前解释器的 sys.path（含第三方库目录），保证在无全局安装、
    # 以 -I 隔离模式运行本脚本时，uvicorn 子进程仍能找到依赖。
    extra_paths = [str(PROJECT_ROOT)] + [
        p for p in sys.path if p and p not in (str(PROJECT_ROOT), "")
    ]
    env.update(
        {
            "SYSFS_ROOT": str(paths.sys_root),
            "PROC_ROOT": str(paths.proc_root),
            "DEV_DISK_ROOT": str(paths.dev_disk_root),
            "STATE_DIR": str(paths.state_dir),
            "PYTHONPATH": os.pathsep.join(extra_paths) + os.pathsep + env.get("PYTHONPATH", ""),
            "PYTHONIOENCODING": "utf-8",
        }
    )
    proc = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "app.main:app",
         "--host", "127.0.0.1", "--port", str(PORT), "--log-level", "warning"],
        cwd=str(PROJECT_ROOT), env=env, stdout=log_fh, stderr=subprocess.STDOUT,
    )
    deadline = time.time() + 40
    while time.time() < deadline:
        if proc.poll() is not None:
            tail = (ROOT / "server.log").read_text(encoding="utf-8", errors="replace")[-3000:]
            raise RuntimeError(f"API 提前退出 rc={proc.returncode}:\n{tail}")
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{PORT}/healthz", timeout=1) as r:
                if r.status == 200:
                    return proc
        except OSError:
            time.sleep(0.3)
    proc.kill()
    raise RuntimeError("API 40s 内未就绪")


def stop_api(proc: subprocess.Popen) -> None:
    if proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=8)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)


def main() -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8")  # type: ignore[attr-defined]
    except Exception:
        pass

    ROOT.mkdir(parents=True, exist_ok=True)
    print("=" * 78)
    print("disk-guard 恢复选源可调用样例：改选副本 / 整盘冲突 / 归还重申请 / 重启避让 / 并发")
    print(f"工作目录: {ROOT}")
    print("=" * 78)

    checks = Checker()
    paths = build_recovery_fixture(ROOT)
    print(f"[夹具] 6 盘合成拓扑已生成: {paths.root}")
    proc = start_api(paths)
    print(f"[API] uvicorn 已启动: http://127.0.0.1:{PORT}")

    try:
        # ------------------------------------------------- 1 首批整批申请
        print("\n── 阶段 1：4 份归档整批申请 POST /api/v1/recovery/apply ─────")
        status, resp1 = http("POST", "/api/v1/recovery/apply",
                             apply_body(["arc1", "arc2", "arc3", "arc4"]))
        save_json("apply_batch1.json", resp1)
        print(json.dumps(resp1, ensure_ascii=False, indent=2))
        checks.expect(status == 200 and resp1.get("feasible") is True,
                      "首批 4 归档整批选齐并登记", f"status={status} {json.dumps(resp1)[:400]}")
        batch1 = resp1.get("batch_id")
        checks.expect(bool(batch1) and batch1.startswith("rb-"), "回传批次号", str(batch1))
        sel1 = {s["archive_id"]: s for s in resp1.get("selections", [])}
        checks.expect(set(sel1) == {"arc1", "arc2", "arc3", "arc4"},
                      "回传每个归档的来源选择", str(sorted(sel1)))
        # 首批无在用批次，每个归档取排序后的第一个可选副本
        checks.expect(sel1["arc1"]["mountpoint"] == "/restore/arc1/copy-a",
                      "arc1 选中 copy-a（sda）", sel1["arc1"].get("mountpoint"))
        # 跨盘 LVM：arc2/copy-b 依赖 sdc+sdd 两块整盘
        cross = next(
            a for a in resp1["archives"] if a["archive_id"] == "arc2"
        )
        cross_b = next(r for r in cross["replicas"]
                       if r["mountpoint"] == "/restore/arc2/copy-b")
        checks.expect(cross_b["selectable"] and set(cross_b["whole_disks"]) == {"sdc", "sdd"},
                      "跨盘 LVM 副本解析出两块整盘 sdc/sdd", str(cross_b["whole_disks"]))
        checks.expect(set(resp1.get("disks", [])) == {"sda", "sdb", "sde", "sdf", "sdc", "sdd"}
                      or set(resp1.get("disks", [])) == {"sda", "sdb", "sde", "sdf"},
                      "批次占用盘清单覆盖所选副本全部整盘", str(resp1.get("disks")))
        # 首批实际选择：arc1->sda, arc2 第一个可选是 copy-a(sdb), arc3->sde, arc4->sdf
        checks.expect(set(sel1["arc2"]["disks"]) == {"sdb"},
                      "首批 arc2 选 copy-a（sdb，单盘）", str(sel1["arc2"]["disks"]))
        checks.expect(set(resp1["disks"]) == {"sda", "sdb", "sde", "sdf"},
                      "首批占用 sda/sdb/sde/sdf 四块盘", str(resp1["disks"]))

        # ------------------------------------------------- 2 改选：冲突组合被退
        print("\n── 阶段 2：第二批提交与在用批次共盘的组合（应整批退回）──")
        # arc1 改选 copy-b（sdb，被批次1占用）；arc2 选 copy-b（sdc+sdd 空闲）
        body_conflict = {
            "pid": RECOVERY_PID,
            "archives": [
                {"archive_id": "arc1",
                 "mountpoints": ["/restore/arc1/copy-b"]},          # sdb 占用
                {"archive_id": "arc2",
                 "mountpoints": ["/restore/arc2/copy-b"]},           # sdc+sdd 空闲
            ],
        }
        status, rejected = http("POST", "/api/v1/recovery/apply", body_conflict)
        save_json("apply_conflict_rejected.json", rejected)
        print(json.dumps(rejected, ensure_ascii=False, indent=2)[:1600])
        checks.expect(status == 409 and rejected["error"]["code"] == "no_feasible_selection",
                      "共盘申请整批退回 409 no_feasible_selection",
                      f"status={status}")
        details = rejected["error"]["details"]
        checks.expect(any(c.get("reason") == "disk_occupied_by_active_batch"
                          and "sdb" in c.get("disks", [])
                          and batch1 in c.get("blocking_batches", [])
                          for c in details["conflicts"]),
                      "冲突明细指出 sdb 被批次1占用", json.dumps(details["conflicts"], ensure_ascii=False))
        # 整批退回不产生新批次
        status, listing = http("GET", "/api/v1/recovery/batches")
        active_ids = [b["batch_id"] for b in listing["batches"] if b["status"] == "active"]
        checks.expect(status == 200 and listing["active_count"] == 1
                      and active_ids == [batch1],
                      "退回后在用批次仍只有批次1", json.dumps(listing)[:300])

        print("\n── 阶段 2b：改选不共盘副本后申请成功 ──")
        # arc1 在 sda/sdb 上的副本都被批次1占用，无法改选；
        # arc2 改选跨 sdc+sdd 的 copy-b（两块盘均空闲），可以登记。
        body_ok = {
            "pid": RECOVERY_PID,
            "archives": [
                {"archive_id": "arc2",
                 "mountpoints": ARCHIVE_MOUNTPOINTS["arc2"]},
            ],
        }
        status, resp2 = http("POST", "/api/v1/recovery/apply", body_ok)
        save_json("apply_batch2.json", resp2)
        print(json.dumps(resp2, ensure_ascii=False, indent=2)[:1400])
        checks.expect(status == 200 and resp2["feasible"] is True,
                      "改选跨盘副本后第二批登记成功", f"status={status}")
        batch2 = resp2["batch_id"]
        sel2 = {s["archive_id"]: s for s in resp2["selections"]}
        checks.expect(sel2["arc2"]["mountpoint"] == "/restore/arc2/copy-b"
                      and set(sel2["arc2"]["disks"]) == {"sdc", "sdd"},
                      "arc2 自动选中跨盘副本 copy-b（sdc+sdd）",
                      json.dumps(sel2["arc2"], ensure_ascii=False))
        checks.expect(set(resp2["disks"]) == {"sdc", "sdd"},
                      "批次2 占用 sdc/sdd", str(resp2["disks"]))

        # ------------------------------------------------- 3 冲突明细（独立小批次）
        print("\n── 阶段 3：仅申请必然冲突的 arc1（两份副本盘都在用）──")
        status, rejected2 = http(
            "POST", "/api/v1/recovery/apply",
            {"pid": RECOVERY_PID,
             "archives": [{"archive_id": "arc1",
                           "mountpoints": ARCHIVE_MOUNTPOINTS["arc1"]}]},
        )
        save_json("apply_arc1_rejected.json", rejected2)
        print(json.dumps(rejected2, ensure_ascii=False, indent=2)[:1200])
        checks.expect(status == 409, "arc1 全部副本盘被占，整批退回", str(status))
        occupied = {o["disk"]: o["batch_id"]
                    for o in rejected2["error"]["details"]["occupied_disks"]}
        checks.expect({"sda", "sdb"} <= set(occupied),
                      "回包列出在用批次占用盘 sda/sdb", json.dumps(occupied, ensure_ascii=False))

        # ------------------------------------------------- 4 归还 + 幂等
        print("\n── 阶段 4：归还批次1，重复归还幂等 ──")
        status, rel1 = http("POST", "/api/v1/recovery/release", {"batch_id": batch1})
        save_json("release_batch1.json", rel1)
        print(json.dumps(rel1, ensure_ascii=False, indent=2))
        checks.expect(status == 200 and rel1["status"] == "released"
                      and rel1["idempotent"] is False,
                      "首次归还成功", json.dumps(rel1)[:300])
        status, rel1_again = http("POST", "/api/v1/recovery/release", {"batch_id": batch1})
        save_json("release_batch1_again.json", rel1_again)
        checks.expect(status == 200 and rel1_again["idempotent"] is True
                      and rel1_again["release_count"] == 2,
                      "重复归还幂等且计数+1，不影响批次2",
                      json.dumps(rel1_again)[:300])
        status, listing = http("GET", "/api/v1/recovery/batches")
        active_after_release = [b["batch_id"] for b in listing["batches"]
                                if b["status"] == "active"]
        checks.expect(listing["active_count"] == 1 and active_after_release == [batch2],
                      "批次2 仍在用，未受重复归还影响", json.dumps(listing)[:300])
        status, missing = http("POST", "/api/v1/recovery/release",
                               {"batch_id": "rb-nonexistent0000"})
        checks.expect(status == 404 and missing["error"]["code"] == "batch_not_found",
                      "未知批次号归还返回 404", str(status))

        # ------------------------------------------------- 5 归还后重新申请
        print("\n── 阶段 5：归还批次2 后重新申请首批同组合 ──")
        status, rel2 = http("POST", "/api/v1/recovery/release", {"batch_id": batch2})
        checks.expect(status == 200 and rel2["status"] == "released", "批次2 已归还")
        status, resp3 = http("POST", "/api/v1/recovery/apply",
                             apply_body(["arc1", "arc2", "arc3", "arc4"]))
        save_json("apply_batch3.json", resp3)
        checks.expect(status == 200 and resp3["feasible"] is True,
                      "全部归还后同组合重新申请成功", f"status={status}")
        batch3 = resp3["batch_id"]
        checks.expect(batch3 != batch1, "新批次号与历史批次不同", str(batch3))

        # ------------------------------------------------- 6 重启持久化避让
        print("\n── 阶段 6：重启 API，未归还的批次3 仍须避让 ──")
        stop_api(proc)
        proc = start_api(paths)
        status, listing = http("GET", "/api/v1/recovery/batches")
        save_json("batches_after_restart.json", listing)
        print(json.dumps(listing, ensure_ascii=False, indent=2)[:1200])
        active_restart = [b["batch_id"] for b in listing["batches"]
                          if b["status"] == "active"]
        checks.expect(status == 200 and listing["active_count"] == 1
                      and active_restart == [batch3],
                      "重启后批次3 从持久化文件恢复且仍 active", json.dumps(listing)[:300])
        status, rejected3 = http(
            "POST", "/api/v1/recovery/apply",
            {"pid": RECOVERY_PID,
             "archives": [{"archive_id": "arc3",
                           "mountpoints": ARCHIVE_MOUNTPOINTS["arc3"]}]},
        )
        checks.expect(status == 409,
                      "重启后新申请仍避让未归还批次占用的盘（sde/sdf）", str(status))
        # 历史已归还批次仍可查
        status, detail_old = http("GET", f"/api/v1/recovery/batches/{batch1}")
        checks.expect(status == 200 and detail_old["status"] == "released",
                      "历史批次详情可查（含已归还）", str(status))
        status, missing2 = http("GET", "/api/v1/recovery/batches/rb-nope")
        checks.expect(status == 404, "未知批次详情 404", str(status))

        # ------------------------------------------------- 7 查不全不可选
        print("\n── 阶段 7：mountinfo 中不存在的挂载点 → 副本不可选 ──")
        status, resp_bad = http(
            "POST", "/api/v1/recovery/apply",
            {"pid": RECOVERY_PID,
             "archives": [
                 {"archive_id": "arc4",
                  "mountpoints": ["/restore/arc4/copy-b"]},  # 不在 mountinfo
             ]},
        )
        save_json("apply_unresolvable.json", resp_bad)
        print(json.dumps(resp_bad, ensure_ascii=False, indent=2)[:1000])
        checks.expect(status == 409, "全部副本查不全 → 整批退回", str(status))
        arc4_detail = resp_bad["error"]["details"]["archives"][0]
        rep = arc4_detail["replicas"][0]
        checks.expect(rep["selectable"] is False
                      and rep["reason"] == "mountpoint_not_in_mountinfo",
                      "副本标记不可选并给出原因码", json.dumps(rep, ensure_ascii=False))

        # ------------------------------------------------- 8 并发互斥
        print("\n── 阶段 8：10 个并发申请争抢同一块盘，只允许一个成功 ──")
        http("POST", "/api/v1/recovery/release", {"batch_id": batch3})
        results: list[tuple[int, str]] = []
        barrier = threading.Barrier(10)

        def worker() -> None:
            barrier.wait()
            code, body = http(
                "POST", "/api/v1/recovery/apply",
                {"pid": RECOVERY_PID,
                 "archives": [{"archive_id": "arc1",
                               "mountpoints": ["/restore/arc1/copy-a"]}]},
            )
            bid = body.get("batch_id") or body.get("error", {}).get("code", "")
            results.append((code, bid))

        threads = [threading.Thread(target=worker) for _ in range(10)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        save_json("concurrent_applies.json", {"results": results})
        ok = [r for r in results if r[0] == 200]
        rejected_conc = [r for r in results if r[0] == 409]
        print(f"  成功 {len(ok)} 个，退回 {len(rejected_conc)} 个：{results}")
        checks.expect(len(ok) == 1 and len(rejected_conc) == 9,
                      "10 个并发申请恰有 1 个登记、9 个因共盘退回",
                      str(results))
        winner = ok[0][1]
        status, listing = http("GET", "/api/v1/recovery/batches")
        active_ids = [b["batch_id"] for b in listing["batches"] if b["status"] == "active"]
        checks.expect(active_ids == [winner],
                      "在用批次恰好是并发胜出者", json.dumps(active_ids))
        http("POST", "/api/v1/recovery/release", {"batch_id": winner})

    finally:
        stop_api(proc)
        print(f"\n[清理] API 已停止；响应与日志位于 {ROOT}")

    print("\n" + "=" * 78)
    passed = checks.total - len(checks.failures)
    print(f"样例断言：{passed}/{checks.total} 通过")
    if checks.failures:
        print("失败项：")
        for label in checks.failures:
            print(f"  - {label}")
        print("=" * 78)
        return 1
    print("全部通过：整批选源、改选、共盘冲突退回、归还幂等、重启避让与并发互斥均符合预期。")
    print("=" * 78)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

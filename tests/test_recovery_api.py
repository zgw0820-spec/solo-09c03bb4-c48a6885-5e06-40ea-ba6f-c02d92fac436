"""恢复选源 API 端到端测试：登记、冲突退回、归还幂等、重启持久化、并发互斥。"""
import sys
import threading
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

PROJECT_ROOT = Path(__file__).resolve().parents[1]
for p in (str(PROJECT_ROOT), str(PROJECT_ROOT / "examples")):
    if p not in sys.path:
        sys.path.insert(0, p)

from app.config import Settings  # noqa: E402
from app.main import create_app  # noqa: E402
from app.recovery import RecoveryBatchStore  # noqa: E402
from recovery_fixture_builder import (  # noqa: E402
    ARCHIVE_MOUNTPOINTS,
    RECOVERY_PID,
    build_recovery_fixture,
)


def _body(archive_ids):
    return {
        "pid": RECOVERY_PID,
        "archives": [
            {"archive_id": aid, "mountpoints": ARCHIVE_MOUNTPOINTS[aid]}
            for aid in archive_ids
        ],
    }


@pytest.fixture
def rclient(tmp_path):
    fx = build_recovery_fixture(tmp_path / "rfx")
    settings = Settings(
        sysfs_root=str(fx.sys_root),
        proc_root=str(fx.proc_root),
        dev_disk_root=str(fx.dev_disk_root),
        state_dir=str(tmp_path / "state"),
        default_pid=RECOVERY_PID,
    )
    store = RecoveryBatchStore(settings.state_dir)
    app = create_app(settings, recovery_store=store)
    with TestClient(app) as client:
        yield client, settings, store


def test_apply_full_batch_and_response_shape(rclient):
    client, _, _ = rclient
    r = client.post("/api/v1/recovery/apply", json=_body(["arc1", "arc2", "arc3", "arc4"]))
    assert r.status_code == 200, r.text
    data = r.json()
    assert data["feasible"] is True
    assert data["status"] == "active"
    assert data["batch_id"].startswith("rb-")
    assert len(data["selections"]) == 4
    assert set(data["disks"]) == {"sda", "sdb", "sde", "sdf"}
    # 每个归档的副本解析细节都回传，含不可选副本标记
    arc4 = next(a for a in data["archives"] if a["archive_id"] == "arc4")
    by_mp = {rep["mountpoint"]: rep for rep in arc4["replicas"]}
    assert by_mp["/restore/arc4/copy-a"]["selectable"] is True
    assert by_mp["/restore/arc4/copy-b"]["selectable"] is False
    assert by_mp["/restore/arc4/copy-b"]["reason"] == "mountpoint_not_in_mountinfo"


def test_conflicting_apply_is_whole_batch_rejected(rclient):
    client, _, store = rclient
    r1 = client.post("/api/v1/recovery/apply", json=_body(["arc1"]))
    assert r1.status_code == 200
    batch1 = r1.json()["batch_id"]  # 占用 sda

    # 再申请 arc1：仅剩 sdb 副本空闲，但接着申请同盘冲突的 arc2/copy-a
    r2 = client.post(
        "/api/v1/recovery/apply",
        json={
            "pid": RECOVERY_PID,
            "archives": [
                {"archive_id": "arc1", "mountpoints": ["/restore/arc1/copy-b"]},
                {"archive_id": "arc2", "mountpoints": ["/restore/arc2/copy-a"]},
            ],
        },
    )
    assert r2.status_code == 409
    err = r2.json()["error"]
    assert err["code"] == "no_feasible_selection"
    # 整批退回：没有新批次
    listing = client.get("/api/v1/recovery/batches").json()
    assert listing["active_count"] == 1
    assert listing["batches"][0]["batch_id"] == batch1
    assert len(store.list_batches()) == 1


def test_reselect_to_free_disks_succeeds(rclient):
    client, _, _ = rclient
    client.post("/api/v1/recovery/apply", json=_body(["arc1", "arc3", "arc4"]))
    # 已占 sda/sdb(arc1? no—arc1 选 sda)、sde、sdf；arc2 的 sdb 副本与 arc1 不冲突，
    # 但跨盘副本 sdc/sdd 必然空闲，求解器在 sdb 可用时优先单盘 copy-a
    r = client.post(
        "/api/v1/recovery/apply",
        json={"pid": RECOVERY_PID,
              "archives": [{"archive_id": "arc2", "mountpoints": ARCHIVE_MOUNTPOINTS["arc2"]}]},
    )
    assert r.status_code == 200
    sel = r.json()["selections"][0]
    assert sel["mountpoint"] == "/restore/arc2/copy-a"
    assert sel["disks"] == ["sdb"]


def test_release_idempotent_and_isolated(rclient):
    client, _, _ = rclient
    b1 = client.post("/api/v1/recovery/apply", json=_body(["arc1"])).json()["batch_id"]
    b2 = client.post(
        "/api/v1/recovery/apply",
        json={"pid": RECOVERY_PID,
              "archives": [{"archive_id": "arc2",
                            "mountpoints": ["/restore/arc2/copy-b"]}]},
    ).json()["batch_id"]

    rel = client.post("/api/v1/recovery/release", json={"batch_id": b1}).json()
    assert rel["status"] == "released" and rel["idempotent"] is False
    again = client.post("/api/v1/recovery/release", json={"batch_id": b1}).json()
    assert again["idempotent"] is True and again["release_count"] == 2

    listing = client.get("/api/v1/recovery/batches").json()
    active = [b["batch_id"] for b in listing["batches"] if b["status"] == "active"]
    assert active == [b2]  # 批次2 不受影响

    detail = client.get(f"/api/v1/recovery/batches/{b1}").json()
    assert detail["status"] == "released"
    assert client.post("/api/v1/recovery/release",
                       json={"batch_id": "rb-missing"}).status_code == 404
    assert client.get("/api/v1/recovery/batches/rb-missing").status_code == 404


def test_reapply_after_release(rclient):
    client, _, _ = rclient
    first = client.post("/api/v1/recovery/apply", json=_body(["arc1"])).json()
    client.post("/api/v1/recovery/release", json={"batch_id": first["batch_id"]})
    second = client.post("/api/v1/recovery/apply", json=_body(["arc1"]))
    assert second.status_code == 200
    assert second.json()["batch_id"] != first["batch_id"]


def test_persistence_survives_restart(rclient, tmp_path):
    client, settings, store = rclient
    resp = client.post("/api/v1/recovery/apply", json=_body(["arc3"])).json()
    batch_id = resp["batch_id"]
    assert set(resp["disks"]) == {"sde"}

    # 模拟服务重启：用同一 state_dir 新建 store 与 app
    store2 = RecoveryBatchStore(settings.state_dir)
    app2 = create_app(settings, recovery_store=store2)
    with TestClient(app2) as client2:
        listing = client2.get("/api/v1/recovery/batches").json()
        assert listing["active_count"] == 1
        assert listing["batches"][0]["batch_id"] == batch_id
        # 未归还批次继续避让 sde
        blocked = client2.post(
            "/api/v1/recovery/apply",
            json={"pid": RECOVERY_PID,
                  "archives": [{"archive_id": "arc3",
                                "mountpoints": ["/restore/arc3/copy-a"]}]},
        )
        assert blocked.status_code == 409
        # sdf 空闲，arc3 的另一份副本仍可成功（自动改选）
        ok = client2.post(
            "/api/v1/recovery/apply",
            json={"pid": RECOVERY_PID,
                  "archives": [{"archive_id": "arc3",
                                "mountpoints": ["/restore/arc3/copy-b"]}]},
        )
        assert ok.status_code == 200
        assert ok.json()["disks"] == ["sdf"]


def test_concurrent_applies_only_one_wins(rclient):
    client, _, _ = rclient
    barrier = threading.Barrier(8)
    outcomes: list[tuple[int, str]] = []
    lock = threading.Lock()

    def worker():
        barrier.wait()
        r = client.post(
            "/api/v1/recovery/apply",
            json={"pid": RECOVERY_PID,
                  "archives": [{"archive_id": "arc1",
                                "mountpoints": ["/restore/arc1/copy-a"]}]},
        )
        with lock:
            outcomes.append((r.status_code, r.json().get("batch_id") or
                             r.json()["error"]["code"]))

    threads = [threading.Thread(target=worker) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    wins = [o for o in outcomes if o[0] == 200]
    loses = [o for o in outcomes if o[0] == 409]
    assert len(wins) == 1 and len(loses) == 7
    assert len({bid for _, bid in wins}) == 1


def test_request_validation_limits(rclient):
    client, _, _ = rclient
    # 超过 4 份归档
    r = client.post(
        "/api/v1/recovery/apply",
        json={"pid": RECOVERY_PID,
              "archives": [{"archive_id": f"a{i}", "mountpoints": ["/x"]} for i in range(5)]},
    )
    assert r.status_code == 422
    # 每份超过 3 处副本
    r = client.post(
        "/api/v1/recovery/apply",
        json={"pid": RECOVERY_PID,
              "archives": [{"archive_id": "a", "mountpoints": ["/x", "/y", "/z", "/w"]}]},
    )
    assert r.status_code == 422
    # 相对路径挂载点
    r = client.post(
        "/api/v1/recovery/apply",
        json={"pid": RECOVERY_PID,
              "archives": [{"archive_id": "a", "mountpoints": ["relative/path"]}]},
    )
    assert r.status_code == 422
    # 批内归档标识重复
    r = client.post(
        "/api/v1/recovery/apply",
        json={"pid": RECOVERY_PID,
              "archives": [
                  {"archive_id": "a", "mountpoints": ["/x"]},
                  {"archive_id": "a", "mountpoints": ["/y"]},
              ]},
    )
    assert r.status_code == 422
    # 空归档列表
    r = client.post("/api/v1/recovery/apply", json={"pid": RECOVERY_PID, "archives": []})
    assert r.status_code == 422

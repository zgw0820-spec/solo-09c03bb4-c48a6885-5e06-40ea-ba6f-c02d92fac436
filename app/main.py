"""FastAPI 核对 API。

路由：
- GET  /healthz                        健康检查与当前根路径配置
- GET  /api/v1/slots                   列出 /dev/disk/by-path 盘槽及解析结果
- GET  /api/v1/targets/{pid}/mounts    查看指定进程的 mountinfo 解析结果与命名空间身份
- POST /api/v1/verify                  按盘槽做一次完整核对（采集前后指纹 + 阻塞项）
- POST /api/v1/recheck                 凭上次结果复核：永远重新取数并与上次基线对照
- GET  /api/v1/last                    已保存的上次结果索引（?slot= 取某盘槽完整记录）

恢复选源（整批申请、整盘互斥、登记/归还）：
- POST /api/v1/recovery/apply          提交一批归档副本挂载点，整批选源并登记批次
- POST /api/v1/recovery/release        凭批次号归还（重复归还幂等）
- GET  /api/v1/recovery/batches         查看全部恢复批次（含重启后仍避让的在用批次）
- GET  /api/v1/recovery/batches/{bid}   查看单个批次详情
"""
from __future__ import annotations

from typing import Any

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from fastapi.exceptions import RequestValidationError

from . import __version__
from .collector import build_review, collect_verification
from .config import Settings
from .errors import DiskGuardError, RecoveryBatchNotFoundError, RecoveryNoSolutionError
from .fingerprint import now_iso
from .models import (
    HealthResponse,
    RecheckRequest,
    RecoveryApplyRequest,
    RecoveryApplyResponse,
    RecoveryArchiveDetail,
    RecoveryBatchSummary,
    RecoveryReleaseRequest,
    RecoveryReleaseResponse,
    RecoverySelection,
    ReplicaDetail,
    SlotsResponse,
    VerifyRequest,
    VerifyResponse,
)
from .mountinfo import parse_mountinfo
from .recovery import RecoveryBatchStore
from .selector import build_response_payload, resolve_claims, solve
from .state import ResultStore
from .sysfs import SystemView


def create_app(
    settings: Settings | None = None,
    store: ResultStore | None = None,
    recovery_store: RecoveryBatchStore | None = None,
) -> FastAPI:
    settings = settings or Settings.from_env()
    store = store or ResultStore(settings.state_dir)
    recovery_store = recovery_store or RecoveryBatchStore(settings.state_dir)

    app = FastAPI(
        title="disk-guard 退盘占用核对 API",
        description=(
            "按 /dev/disk/by-path 盘槽选盘，从 sysfs 追查整盘/分区/多层 holders，"
            "并从指定进程的 mountinfo 关联每层挂载点；未挂载的设备映射同样计为阻塞。"
            "另提供恢复选源：整批归档副本按整盘互斥选源、登记批次、读完归还。"
        ),
        version=__version__,
    )
    app.state.settings = settings
    app.state.store = store
    app.state.recovery_store = recovery_store
    app.state.view = SystemView(
        sysfs_root=settings.sysfs_root,
        proc_root=settings.proc_root,
        dev_disk_root=settings.dev_disk_root,
    )

    # 内部运维 API；样例/前端可能跨源调用，放开 CORS 便于本地核对页面
    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_methods=["*"],
        allow_headers=["*"],
    )

    @app.exception_handler(DiskGuardError)
    async def _handle_disk_guard_error(_: Request, exc: DiskGuardError) -> JSONResponse:
        return JSONResponse(
            status_code=exc.status_code,
            content={"error": {"code": exc.code, "message": exc.message, "details": exc.details}},
        )

    @app.exception_handler(RequestValidationError)
    async def _handle_validation_error(_: Request, exc: RequestValidationError) -> JSONResponse:
        # Pydantic v2 的 errors() 可能在 ctx 里携带原始异常对象，需转成可 JSON 序列化内容
        safe_errors: list[dict[str, Any]] = []
        for err in exc.errors():
            item = {key: value for key, value in err.items() if key != "ctx"}
            if "ctx" in err:
                item["ctx"] = {key: str(value) for key, value in err["ctx"].items()}
            safe_errors.append(item)
        return JSONResponse(
            status_code=422,
            content={
                "error": {
                    "code": "validation_error",
                    "message": "请求参数校验失败",
                    "details": {"errors": safe_errors},
                }
            },
        )

    @app.get("/healthz", response_model=HealthResponse, tags=["meta"])
    def healthz(request: Request) -> HealthResponse:
        view: SystemView = request.app.state.view
        return HealthResponse(
            status="ok",
            service="disk-guard",
            version=__version__,
            time=now_iso(),
            roots={
                "sysfs": settings.sysfs_root,
                "proc": settings.proc_root,
                "dev_disk": settings.dev_disk_root,
                "by_path": str(view.by_path_dir),
            },
            state_dir=settings.state_dir,
            state_writable=store.writable,
        )

    @app.get("/", tags=["meta"])
    def root() -> dict[str, Any]:
        return {
            "service": "disk-guard",
            "version": __version__,
            "endpoints": [
                "GET /healthz",
                "GET /api/v1/slots",
                "GET /api/v1/targets/{pid}/mounts",
                "POST /api/v1/verify",
                "POST /api/v1/recheck",
                "GET /api/v1/last",
                "POST /api/v1/recovery/apply",
                "POST /api/v1/recovery/release",
                "GET /api/v1/recovery/batches",
                "GET /api/v1/recovery/batches/{batch_id}",
            ],
            "docs": "/docs",
        }

    @app.get("/api/v1/slots", response_model=SlotsResponse, tags=["disk"])
    def list_slots(request: Request) -> SlotsResponse:
        data = request.app.state.view.list_slots()
        return SlotsResponse(**data)

    @app.get("/api/v1/targets/{pid}/mounts", tags=["proc"])
    def target_mounts(pid: int, request: Request) -> dict[str, Any]:
        view: SystemView = request.app.state.view
        text = view.read_mountinfo(pid)
        entries = parse_mountinfo(text)
        ns = view.namespace_identity(pid)
        return {
            "pid": pid,
            "namespace": ns.__dict__ if ns else None,
            "mount_count": len(entries),
            "mounts": [entry.to_dict() for entry in entries],
        }

    @app.post("/api/v1/verify", response_model=VerifyResponse, tags=["verify"])
    def verify(payload: VerifyRequest, request: Request) -> VerifyResponse:
        view: SystemView = request.app.state.view
        store: ResultStore = request.app.state.store
        response = collect_verification(view, payload)
        if payload.save:
            store.save(
                payload.slot,
                response.model_dump(mode="json"),
                payload.model_dump(mode="json"),
            )
        return response

    @app.post("/api/v1/recheck", response_model=VerifyResponse, tags=["verify"])
    def recheck(payload: RecheckRequest, request: Request) -> VerifyResponse:
        view: SystemView = request.app.state.view
        store: ResultStore = request.app.state.store

        record = store.load(payload.slot) if payload.slot else store.latest()
        if record is None:
            from .errors import NoLastResultError

            raise NoLastResultError(
                "没有找到上次核对结果：请先对目标盘槽调用 POST /api/v1/verify 建立基线，"
                "或在请求中指定 slot",
                details={"slot": payload.slot},
            )

        slot = payload.slot or record.get("slot")
        saved_request = record.get("request") or {}
        pid = payload.pid if payload.pid is not None else saved_request.get("pid", settings.default_pid)

        # 关键：复核必须重新取数，绝不直接回放旧结果
        fresh_request = VerifyRequest(slot=slot, pid=pid, save=payload.save)
        fresh = collect_verification(view, fresh_request)

        review = build_review(fresh, record)
        fresh.review = review

        if review.recheck_required:
            fresh.recheck_required = True
            fresh.conclusion = "needs_recheck"
            prefix = "【复核待重查】" + "；".join(review.reasons_zh) + "。"
            if review.prompt_zh:
                prefix += review.prompt_zh
            fresh.message_zh = prefix + fresh.message_zh
            if review.disk_replaced and review.prompt_zh:
                fresh.warnings.append(review.prompt_zh)

        if payload.save:
            store.save(
                slot,
                fresh.model_dump(mode="json"),
                fresh_request.model_dump(mode="json"),
            )
        return fresh

    @app.get("/api/v1/last", tags=["state"])
    def last_results(request: Request, slot: str | None = None) -> dict[str, Any]:
        store: ResultStore = request.app.state.store
        if slot is not None:
            record = store.load(slot)
            if record is None:
                from .errors import NoLastResultError

                raise NoLastResultError(f"盘槽 {slot!r} 没有已保存的上次核对结果")
            return record
        return {"records": store.index(), "state_writable": store.writable}

    # ============================================================ 恢复选源
    def _selection_views(chosen: list[dict[str, Any]]) -> list[RecoverySelection]:
        return [
            RecoverySelection(
                archive_id=item["archive_id"],
                replica_index=item["replica_index"],
                mountpoint=item["mountpoint"],
                matched_block=item.get("matched_block"),
                disks=item.get("disks", []),
                chain=item.get("chain", []),
            )
            for item in chosen
        ]

    def _batch_selection_dicts(record: dict[str, Any]) -> list[dict[str, Any]]:
        return [
            {
                "archive_id": item["archive_id"],
                "replica_index": item["replica_index"],
                "mountpoint": item["mountpoint"],
                "matched_block": item.get("matched_block"),
                "disks": item.get("disks", []),
                "chain": item.get("chain", []),
            }
            for item in record.get("selections", [])
        ]

    @app.post("/api/v1/recovery/apply", response_model=RecoveryApplyResponse, tags=["recovery"])
    def recovery_apply(payload: RecoveryApplyRequest, request: Request) -> RecoveryApplyResponse:
        view: SystemView = request.app.state.view
        batch_store: RecoveryBatchStore = request.app.state.recovery_store

        request_payload = payload.model_dump(mode="json")
        archives_in = request_payload["archives"]

        # 全临界区：解析快照 -> 求解 -> 一次登记，串行化保证并发申请不共盘
        with batch_store.lock:
            occupied = batch_store.occupied_disks()
            claims = resolve_claims(view, archives_in, payload.pid)
            result = solve(claims, occupied)
            detail = build_response_payload(result)

            if not result.feasible or not result.chosen:
                # 整批退回：不登记、不产生任何占用
                raise RecoveryNoSolutionError(
                    result.reason_zh or "整批无可行选源",
                    details={
                        "archives": detail["archives"],
                        "conflicts": detail["conflicts"],
                        "occupied_disks": detail["occupied_disks"],
                    },
                )
            chosen_payload = [
                {
                    "archive_id": opt.archive_id,
                    "replica_index": opt.replica_index,
                    "mountpoint": opt.mountpoint,
                    "matched_block": opt.resolution.matched_block,
                    "disks": sorted(opt.disks),
                    "chain": list(opt.resolution.chain or []),
                }
                for opt in result.chosen
            ]
            archives_snapshot = [
                {
                    "archive_id": claim.archive_id,
                    "mountpoints": [opt.mountpoint for opt in claim.replicas],
                }
                for claim in claims
            ]
            record = batch_store.register_locked(
                archives=archives_snapshot,
                selections=chosen_payload,
                disks=result.chosen_disks(),
                request_summary={"pid": payload.pid, "archives": archives_snapshot},
            )

        archive_views = [
            RecoveryArchiveDetail(
                archive_id=item["archive_id"],
                selectable_replica_count=item["selectable_replica_count"],
                replicas=[ReplicaDetail(**rep) for rep in item["replicas"]],
            )
            for item in detail["archives"]
        ]
        message = (
            f"整批 {len(chosen_payload)} 份归档已选齐并登记为批次 {record['batch_id']}，"
            f"占用整盘 {', '.join(record['disks'])}；代理可按 selections 中的挂载点开读，"
            "读完或放弃后请凭批次号调用 POST /api/v1/recovery/release 归还。"
        )
        return RecoveryApplyResponse(
            decided_at=now_iso(),
            target_pid=payload.pid,
            feasible=True,
            batch_id=record["batch_id"],
            status="active",
            registered_at=record["registered_at"],
            selections=_selection_views(chosen_payload),
            disks=record["disks"],
            archives=archive_views,
            conflicts=detail["conflicts"],
            occupied_disks=detail["occupied_disks"],
            message_zh=message,
        )

    @app.post("/api/v1/recovery/release", response_model=RecoveryReleaseResponse, tags=["recovery"])
    def recovery_release(payload: RecoveryReleaseRequest, request: Request) -> RecoveryReleaseResponse:
        batch_store: RecoveryBatchStore = request.app.state.recovery_store
        before = batch_store.get(payload.batch_id)
        if before is None:
            raise RecoveryBatchNotFoundError(
                f"批次号 {payload.batch_id!r} 不存在",
                details={"batch_id": payload.batch_id},
            )
        was_active = before.get("status") == "active"
        record = batch_store.release(payload.batch_id)
        if was_active:
            message = (
                f"批次 {record['batch_id']} 已归还，释放整盘 {', '.join(record.get('disks', []))}；"
                "这些盘可被后续恢复申请重新选用。"
            )
        else:
            message = (
                f"批次 {record['batch_id']} 此前已归还，本次为重复归还（幂等），"
                "不影响其他批次。"
            )
        return RecoveryReleaseResponse(
            batch_id=record["batch_id"],
            status=record["status"],
            registered_at=record.get("registered_at"),
            released_at=record.get("released_at"),
            release_count=record.get("release_count", 1),
            idempotent=not was_active,
            disks=record.get("disks", []),
            selections=_selection_views(_batch_selection_dicts(record)),
            message_zh=message,
        )

    @app.get("/api/v1/recovery/batches", tags=["recovery"])
    def recovery_batches(request: Request) -> dict[str, Any]:
        batch_store: RecoveryBatchStore = request.app.state.recovery_store
        records = batch_store.list_batches()
        summaries = [
            RecoveryBatchSummary(
                batch_id=rec["batch_id"],
                status=rec.get("status", "active"),
                registered_at=rec.get("registered_at"),
                released_at=rec.get("released_at"),
                release_count=rec.get("release_count", 0),
                disks=rec.get("disks", []),
                archive_ids=[a.get("archive_id") for a in rec.get("archives", [])],
            )
            for rec in records
        ]
        active = [s for s in summaries if s.status == "active"]
        occupied: dict[str, str] = {}
        for rec in records:
            if rec.get("status") != "active":
                continue
            for disk in rec.get("disks", []):
                occupied.setdefault(disk, rec["batch_id"])
        return {
            "service": "disk-guard",
            "version": __version__,
            "state_writable": batch_store.writable,
            "total": len(summaries),
            "active_count": len(active),
            "occupied_disks": [
                {"disk": disk, "batch_id": batch_id}
                for disk, batch_id in sorted(occupied.items())
            ],
            "batches": [s.model_dump(mode="json") for s in summaries],
        }

    @app.get("/api/v1/recovery/batches/{batch_id}", tags=["recovery"])
    def recovery_batch_detail(batch_id: str, request: Request) -> dict[str, Any]:
        batch_store: RecoveryBatchStore = request.app.state.recovery_store
        record = batch_store.get(batch_id)
        if record is None:
            raise RecoveryBatchNotFoundError(
                f"批次号 {batch_id!r} 不存在", details={"batch_id": batch_id}
            )
        record["selections"] = _batch_selection_dicts(record)
        record["service"] = "disk-guard"
        record["version"] = __version__
        return record

    return app


# uvicorn app.main:app 使用的默认实例（读取环境变量）
app = create_app()

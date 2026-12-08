# disk-guard —— 备份机退盘前占用核对 + 恢复选源 API

值班员在备份机退盘前，需要找出**还占用该盘的挂载与设备映射**。本项目用 FastAPI
提供只读核对接口：

- 按 `/dev/disk/by-path/<槽位名>` 选盘槽（槽位与物理盘位/PCI 路径对应，比 `/dev/sdX` 稳定）；
- 从 **sysfs** 追查整盘 → 分区 → 多层 `holders`（dm-crypt / LVM / md / loop 等任意层数）；
- 从**指定进程**的 `/proc/<pid>/mountinfo` 按 `major:minor` 关联每一层的挂载点；
- 回包列出全部**阻塞项**与关联路径（sysfs、`/dev`、`/dev/mapper/<name>`、by-path、挂载点）；
  **未挂载的活动设备映射同样计为阻塞**，另附 `/proc/swaps` 交换占用；
- 每次采集前后比对 **diskseq、盘槽映射（所选槽位 + 整张 by-path 摘要）、目标挂载命名空间身份**，
  任一变化则本次结论标 `needs_recheck`（待重查）；
- `POST /api/v1/recheck` 凭上次结果复核时**始终重新取数**并与基线对照；若盘已更换
  （解析到的块设备/diskseq/链接目标变化），返回 `review.disk_replaced=true` 并提示
  **重新选盘**；
- **恢复选源 API**：代理把最多 4 份归档、每份最多 3 处可读副本的挂载点整批提交，
  服务用 mountinfo + sysfs 追到每个卷依赖的**全部整盘**，按整盘互斥为每份归档各选
  一处，全批选齐才登记批次、回传来源与批次号；读完/放弃凭批次号归还，服务重启后
  未归还批次仍被避让；
- 提供 Docker Compose 编排，以及自带**多层映射 + 换盘交错**与**恢复选源（改选/冲突/
  归还/重启/并发）**的可调用样例（合成 sysfs/proc 夹具 + 真实 HTTP 调用 + 66 条断言）。

> 本服务只做核对、报告与选源登记，不执行 `umount`、`dmsetup remove`、`losetup -d` 等变更操作。

---

## 1. 需求与实现对照

| 需求 | 实现 |
| --- | --- |
| FastAPI 核对 API | `app/main.py`（应用工厂 `create_app`，`uvicorn app.main:app`） |
| 按 `/dev/disk/by-path` 选盘槽 | `app/sysfs.py: SystemView.resolve_slot/list_slots`；槽名严格校验为单条目名，拒绝路径穿越；`GET /api/v1/slots` 列出槽位/分区链接、解析设备号、diskseq、型号 |
| sysfs 追查整盘、分区、多层 holders | `app/topology.py: trace_topology`：BFS 遍历整盘目录下带 `partition` 的子目录与每个节点的 `holders/`，递归到无新节点；同时记录 `slaves/`、`dm/name`、`dm/uuid`、UEVENT |
| 从指定进程 mountinfo 查每层挂载点 | `app/mountinfo.py`（解析 octal 转义、optional fields、`-` 分隔）；`app/collector.py` 以 `dev` 文件的 `major:minor` 与 mountinfo 第 3 字段关联（不依赖 source 字符串） |
| 列出阻塞项和关联路径 | `NodeView`（`app/models.py`）：`blockers`（过滤后的阻塞项）+ `topology`（全链路）+ `edges`；每项含 `associated_paths`、`mounts`、`swaps`、`blocking_reasons`、中文 `reason_texts` |
| 未挂载设备映射也算阻塞 | 凡 `kind ∈ {device_mapper, md_raid, loop}` 的活动 sysfs 层一律为阻塞项，原因码 `active_mapping_unmounted`；被上层 holder 持有的下层分区/盘以 `claimed_by_holder` 列出 |
| 采集前后三类身份变化 → 待重查 | `app/fingerprint.py: capture_fingerprint/compare_fingerprints`；`collect_verification` 在追查前后各采一次，响应 `conclusion=stable|needs_recheck` + `drift.fields/reasons_zh` |
| 凭上次结果复核须重新取数；盘换了提示重新选盘 | `app/state.py` 原子持久化每槽最近结果；`POST /api/v1/recheck` 永远调用 `collect_verification` 重新采集，再由 `build_review` 对照基线，盘更换时 `disk_replaced=true`、`prompt_zh` 要求重新选盘 |
| Docker Compose 启动 | `Dockerfile` + `docker-compose.yml`（主服务挂载宿主 `/sys`、`/dev/disk`、`/proc`；`demo` profile 跑核对样例，`recovery-demo` 跑恢复选源样例） |
| 多层映射 + 换盘交错可调用样例 | `examples/fixture_builder.py`（场景 A/B 合成树）、`examples/run_demo.py`（拉起真实 uvicorn 子进程并走 HTTP 全流程）、`examples/call_api.sh`（curl 示例） |
| 恢复选源：≤4 归档 × ≤3 副本挂载点 | `app/models.py: RecoveryApplyRequest`（Pydantic 校验数量、绝对路径、批内归档唯一）；`POST /api/v1/recovery/apply` |
| mountinfo+sysfs 追全部整盘，查不全不可选 | `app/sysfs.py: resolve_mountpoint/block_name_by_dev_id/trace_all_whole_disks/partition_parent_disk`；挂载点→major:minor→块设备→沿 `slaves/` 展开整树，跨盘 md/LVM 一个挂载点可对应多块整盘；缺挂载点/缺 sysfs 设备/断链均 `complete=false` |
| 每归档各选一处、批内及与在用批次不共盘 | `app/selector.py: solve`（回溯 DFS，先选最受限归档；副本按整盘数/挂载点排序保证确定性）；约束为整盘集合两两不相交且不碰在用批次占用盘 |
| 全批选齐才登记，无解整批退回 | `app/recovery.py: RecoveryBatchStore.register_locked`（仅在求解成功后原子写）；无解抛 `no_feasible_selection`(409)，不产生任何占用 |
| 并发申请不能抢到同一块盘 | 进程内可重入锁 `RecoveryBatchStore.lock` 串行化“解析→求解→登记”；`tests/test_recovery_api.py` 8 并发与样例 10 并发均恰有 1 个成功 |
| 凭批次号归还、重复归还幂等、不影响他批 | `POST /api/v1/recovery/release`；`release_count` 累计，已归还再归还返回 `idempotent=true`，其他批次状态不变 |
| 重启仍避让未归还批次 | 批次原子持久化到 `$STATE_DIR/recovery_batches.json`；应用启动即加载，`active` 批次占用盘继续进入互斥集合 |
| 恢复期间挂载/设备关系固定 | 选源只在申请瞬间读取一次 mountinfo/sysfs 快照并随批次落盘；批次存活期不重新解析，改选/重申请才重新取数 |
| 自测与交付说明 | `tests/`（48 个测试）、本 README“实测结果”与“未完成项” |

### 阻塞判定规则

一个链路节点进入 `blockers` 当且仅当满足任一：

1. 该层在目标进程 mountinfo 中有挂载（原因 `mounted`）；
2. 该层出现在 `/proc/swaps`（`swap_in_use`，按设备名 / `/dev/mapper/<dm-name>` 匹配）；
3. 该层本身是活动映射类型（dm/md/loop）——**无论是否挂载**
   （`active_mapping_mounted` / `active_mapping_unmounted`）；
4. 该层存在 `holders/` 上层设备（`claimed_by_holder`，例：分区被 dm 持有）。

裸整盘（无挂载、无 holders、仅含空分区表）不是阻塞项，此时 `verdict=clear`。

---

## 2. 架构与数据流

```
值班员/curl/样例
   │  POST /api/v1/verify {slot, pid}
   ▼
FastAPI (app/main.py)
   │
   ▼
collector.collect_verification
   ├─ fingerprint.capture ──► SystemView.resolve_slot("/dev/disk/by-path/<slot>")
   │                          ├─ 读 by-path 符号链接目标 → 块设备名 / major:minor
   │                          ├─ 读 <sys>/class/block/<disk>/diskseq
   │                          ├─ 计算整张 by-path 映射表 sha256 摘要
   │                          └─ 读 <proc>/<pid>/ns/mnt (readlink mnt:[inode])
   ├─ topology.trace_topology ─► <sys>/class/block/<disk>
   │                          ├─ <disk>/<part>/partition        （分区）
   │                          ├─ <node>/holders/* 递归          （多层映射）
   │                          ├─ <dm>/dm/name、dm/uuid、slaves/
   │                          └─ <node>/dev (major:minor)
   ├─ mountinfo.parse ────────► <proc>/<pid>/mountinfo
   ├─ swaps.parse ────────────► <proc>/swaps
   ├─ 按 major:minor 关联挂载点/swap，计算 blockers 与中文说明
   ├─ fingerprint.capture（第二次）→ compare_fingerprints → drift
   └─ state.ResultStore.save（原子写 last_results.json，按槽位）

POST /api/v1/recheck
   └─ 读取上次记录仅作对照基线 → 同样调用 collect_verification 重新取数
      → collector.build_review（盘更换/映射变化/ns 变化/节点与挂载点差异）
```

根路径均可通过环境变量重定向（`SYSFS_ROOT` / `PROC_ROOT` / `DEV_DISK_ROOT` /
`STATE_DIR`），生产默认 `/sys`、`/proc`、`/dev/disk`；测试与样例用它指向合成夹具，
因此在无特权块设备的容器里也能完整演练。

---

## 3. 目录结构

```
/workspace
├── app/                     # FastAPI 服务
│   ├── main.py              # 路由、异常处理、应用工厂（含恢复选源 4 个路由）
│   ├── config.py            # 环境变量配置
│   ├── models.py            # Pydantic v2 模型（核对 + 恢复选源）
│   ├── sysfs.py             # sysfs/proc/by-path 只读访问层 + 挂载点→整盘追溯
│   ├── topology.py          # 整盘/分区/多层 holders 追溯
│   ├── mountinfo.py         # mountinfo / swaps 解析
│   ├── fingerprint.py       # 前后指纹与漂移判定
│   ├── collector.py         # 编排、阻塞项构建、跨结果复核对照
│   ├── selector.py          # 恢复选源：副本解析结果与整盘互斥回溯求解
│   ├── recovery.py          # 恢复批次：互斥锁、原子持久化、登记/归还
│   ├── state.py             # 上次核对结果持久化
│   └── errors.py            # 业务异常 → HTTP 状态
├── examples/
│   ├── fixture_builder.py           # 合成多层映射(A)/换盘(B)夹具（标准库）
│   ├── run_demo.py                  # 核对端到端样例（真实 HTTP + 35 断言）
│   ├── recovery_fixture_builder.py  # 恢复选源 6 盘合成拓扑（含跨盘 LVM/断链副本）
│   ├── run_recovery_demo.py         # 恢复选源端到端样例（真实 HTTP + 31 断言）
│   └── call_api.sh                  # 对运行中服务的 curl 调用示例
├── tests/                   # pytest（48 个，含真实 /sys+/proc 冒烟与并发互斥）
├── Dockerfile
├── docker-compose.yml        # disk-guard 主服务 + demo/recovery-demo profile
├── requirements.txt / requirements-dev.txt
├── pytest.ini / Makefile / .dockerignore / .gitignore
└── README.md
```

---

## 4. 快速开始

### 4.1 Docker Compose（推荐，面向备份机）

```bash
# 构建并启动核对 API（宿主 8080 端口）
docker compose up --build -d disk-guard

# 查看可用盘槽（在备份机上应能看到真实 by-path，例如
# pci-0000:00:1f.2-ata-1 -> sda，以及 ...-part1 分区链接）
curl -s http://127.0.0.1:8080/api/v1/slots | python3 -m json.tool

# 对目标进程（例如备份守护进程 PID；宿主机 PID 1 也可）做核对
curl -s -X POST http://127.0.0.1:8080/api/v1/verify \
  -H 'Content-Type: application/json' \
  -d '{"slot":"pci-0000:00:1f.2-ata-1","pid":4242}' | python3 -m json.tool

# 稍后凭上次结果复核（永远重新取数；换盘会提示重新选盘）
curl -s -X POST http://127.0.0.1:8080/api/v1/recheck \
  -H 'Content-Type: application/json' \
  -d '{"slot":"pci-0000:00:1f.2-ata-1","pid":4242}' | python3 -m json.tool
```

Compose 主服务把宿主的 `/sys`（只读）、`/dev/disk`（只读，含 `by-path`/`by-id`）、
`/proc`（只读挂到容器内 `/host/proc`）接入，并通过 `SYSFS_ROOT=/sys`、
`PROC_ROOT=/host/proc`、`DEV_DISK_ROOT=/host/dev/disk` 指向它们；
上次结果保存在命名卷 `dg-state`。容器以 root 运行（`user: "0:0"`）以便读取
任意宿主进程的 mountinfo；若目标 mountinfo 对容器用户可读，也可删掉该覆盖、
使用镜像内置的非 root 用户 `diskguard`。

> 若希望直接共享宿主 PID 命名空间，也可在服务里加 `pid: host` 并把
> `PROC_ROOT` 改为 `/proc`（容器默认 /proc 即宿主进程视图）。

### 4.2 运行“多层映射 + 换盘交错”样例（无需任何特权设备）

```bash
# 方式一：Compose 的 demo profile（容器内自建夹具并跑完整 HTTP 剧本）
docker compose --profile demo run --rm demo
# 或：docker compose --profile demo up --build demo

# 方式二：本机 Python 环境
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements-dev.txt
python examples/run_demo.py          # 默认端口 8099，夹具在 /tmp/disk-guard-demo
```

### 4.2.1 运行“恢复选源”样例（改选/冲突/归还/重启/并发，无需特权设备）

```bash
# 方式一：Compose 的 demo profile
docker compose --profile demo run --rm recovery-demo

# 方式二：本机 Python（依赖已装时）
python examples/run_recovery_demo.py   # 默认端口 8101，夹具在 /tmp/disk-guard-recovery-demo
# 或：make recovery-demo
```

样例在 6 块整盘（sda..sdf）的合成拓扑上跑 8 个阶段、31 条断言：

1. 4 份归档整批申请选齐，回传各归档来源与批次号；验证跨盘 LVM 副本
   （`/restore/arc2/copy-b`）一次占用 sdc+sdd 两块整盘；
2. 与在用批次共盘的组合整批退回（`409`，`conflicts` 指出占用盘与阻塞批次），
   改选不共盘的跨盘副本后申请成功；
3. 归档全部副本盘都被占用时的退回明细；
4. 凭批次号归还、重复归还幂等且不影响其他批次、未知批次号 `404`；
5. 全部归还后用同一组合重新申请成功（新批次号）；
6. **停掉并重启 API**，未归还批次从 `recovery_batches.json` 恢复，新申请仍被避让；
7. mountinfo 中不存在的挂载点标记 `selectable=false`（查不全不可选）；
8. 10 个并发申请争抢同一块盘，**恰有 1 个登记、9 个共盘退回**。

JSON 产物保存在 `$DEMO_ROOT`（默认 `/tmp/disk-guard-recovery-demo/`）：
`apply_batch1.json`、`apply_conflict_rejected.json`、`apply_batch2.json`、
`release_batch1.json`、`batches_after_restart.json`、`apply_unresolvable.json`、
`concurrent_applies.json`、`server.log`。

样例剧本（输出为中文逐阶段断言，结尾 `样例断言：35/35 通过`）：

1. 场景 A：槽位 `pci-0000:02:00.0-ata-2` → `sdb`(8:16, diskseq=101)；
   - `sdb1` → holders `dm-0`(backup_crypt) → holders `dm-1`(vg_backup-lv_data)，
     `dm-1` 有 3 个挂载点：`/backup/data`、`/mnt/backup-data`、`/backup/archive dir`
     （含 `\040` 转义）；
   - `sdb2` → holders `dm-2`(backup_secret_crypt)：**未挂载**，但出现在 `/proc/swaps`；
2. `verify`：`verdict=blocked`，5 个阻塞项，`unmounted_mappings=2`；
3. `recheck`（环境未变）：与基线一致，`disk_replaced=false`；
4. **换盘交错**：同一 by-path 槽位改写为新盘 `sdc`(8:32, diskseq=301)，
   链路 `sdc1 → dm-9(new_backup_crypt) → /backup/new`；
5. `recheck`：重新取数得到 sdc 新数据，`review.disk_replaced=true`、
   `conclusion=needs_recheck`，提示“**请重新选盘**”，并给出节点增删与挂载点差异；
6. 对同槽位重新 `verify` 建立新基线，再 `recheck` 判定一致；
7. 注入 diskseq 采集前后翻转，直接调用核对器，演示漂移 → `needs_recheck`。

完整 JSON 产物保存在 `$DEMO_ROOT`（默认 `/tmp/disk-guard-demo/`）：
`verify_a.json`、`recheck_same.json`、`recheck_swapped.json`、
`verify_b_new_baseline.json`、`recheck_b_same.json`、`drift_diskseq.json`、
`server.log`。

### 4.3 curl 辅助脚本

```bash
SLOT=pci-0000:02:00.0-ata-2 PID=4242 ./examples/call_api.sh slots
SLOT=... PID=4242 ./examples/call_api.sh verify
SLOT=... PID=4242 ./examples/call_api.sh recheck
./examples/call_api.sh last
```

### 4.4 本地开发与测试

```bash
pip install -r requirements-dev.txt
pytest tests/ -q                 # 或 make test
make run                         # 本地以默认 /sys /proc /dev/disk 启动
```

---

## 5. API 参考（摘要）

交互式文档：服务启动后访问 `/docs`（OpenAPI：`/openapi.json`）。

### `GET /healthz`
返回状态、版本、当前四个根路径、状态目录是否可写。

### `GET /api/v1/slots`
列出 `by-path` 全部条目：`slot`、`entry_type`（`disk` / `partition_link`）、
`link_target`、解析 `block_name`、`major_minor`、`diskseq`、`model`、`sysfs_visible`。
`available=false` 表示 by-path 目录在当前视图不存在（容器未挂 `/dev/disk`）。

### `GET /api/v1/targets/{pid}/mounts`
返回该进程 `mountinfo` 的结构化解析与 `ns/mnt` 身份，便于排查 PID/命名空间。

### `POST /api/v1/verify`
```json
{ "slot": "pci-0000:00:1f.2-ata-1", "pid": 4242, "save": true, "include_swaps": true }
```
主要回包字段：

- `verdict`: `blocked` | `clear`；`conclusion`: `stable` | `needs_recheck`；
  `recheck_required`；中文 `message_zh`、`warnings`；
- `slot_resolution`：槽位链接、目标、块设备、设备号、diskseq；
- `namespace`：目标 PID 与 `mnt:[inode]` 身份；
- `summary`：`chain_layers / blocking_items / mount_points / mounted_layers /
  unmounted_mappings / swap_occupancies / max_depth`；
- `topology[]`：全链路节点（含非阻塞层），字段见下；`edges[]`：
  `contains_partition` / `holder` 关系；
- `blockers[]`：仅阻塞项。每个节点含：
  `name/kind/depth/major_minor/diskseq/dm_name/dm_uuid`、
  `sysfs_path`、`dev_path`、`mapper_path`、`by_path`、`associated_paths[]`、
  `is_blocking`、`blocking_reasons[]`（机器码）、`reason_texts[]`（中文）、
  `mounts[]`（完整 mountinfo 字段，含转义还原后的 `mount_point`）、`swaps[]`、
  `holder_names/slave_names/partition_names`；
- `drift`：`recheck_required` 与三个 `fields[]`（diskseq / selected_slot_mapping /
  by_path_map_digest / mnt_namespace 的 before/after/changed/中文原因）；
- `fingerprint_before/after`：两次完整指纹。

错误：`400 invalid_slot`（槽名非法）、`422 validation_error`（请求体校验）、
`404 slot_not_found`（附 `available_slots`）、
`404 mountinfo_unavailable`（PID 不存在/无权）、
`409 block_device_not_visible`（sysfs 中看不到解析出的盘）、
`409 no_last_result`（recheck 无基线）。错误体统一为
`{"error":{"code","message","details"}}`。

### `POST /api/v1/recheck`
```json
{ "slot": "可选；省略取最近一次", "pid": "可选；覆盖上次 PID", "save": true }
```
**每次都重新采集**；`review` 段给出：`disk_replaced`、`slot_mapping_changed`、
`namespace_changed`、`recheck_required`、`reasons_zh`、`added_node_ids`、
`removed_node_ids`、`mount_point_diff`、`prompt_zh`（换盘时明确要求重新选盘）、
`saved_at`（对照基线时间）。若身份级变化成立，响应顶层 `conclusion` 会被置为
`needs_recheck` 并在 `message_zh`/`warnings` 中给出提示。

### `GET /api/v1/last[?slot=...]`
不带参数返回已保存结果索引；带 `slot` 返回该槽最近一次完整记录（仅供查看；
复核不回放它）。

---

## 5.5 恢复选源 API

多份备份一起恢复时，分布在**不同卷上的副本也可能依赖同一块物理盘**（跨盘
LVM/md、同一整盘的不同分区等）。恢复选源 API 让代理把候选副本整批提交，服务
统一做整盘级互斥与批次登记。

### 选源规则

1. **整批提交**：一次申请包含 1..4 份归档（`archive_id` 批内唯一），每份附
   1..3 个**可读副本的挂载点**（必须是绝对路径，份内不重复）。
2. **挂载点 → 全部整盘**（`app/sysfs.py`）：
   - 在目标进程 `mountinfo` 中按挂载点精确匹配（支持 `\040` 八进制转义还原），
     取挂载超块的 `major:minor`；
   - 在 `sysfs/class/block` 反查块设备名，再沿每层 `slaves/` 自顶向下展开整棵
     下层树，经分区（`partition` 属性/父目录）收束到整盘；
   - 一个挂载点可能对应**多块整盘**（如跨盘 LVM/md），这些盘全部计入占用；
   - 挂载点不在 mountinfo、设备号在 sysfs 找不到、slaves 链断裂或分区找不到父盘
     → 该副本 `selectable=false` 并带原因码，**查不全的副本不可选**。
3. **整盘互斥求解**（`app/selector.py`，回溯 DFS）：每份归档各选一个可选副本，
   要求所有选中卷依赖的整盘两两不相交，并且不与任何**在用批次**的占用盘相交。
   求解次序确定（最受限归档优先、副本按整盘数与挂载点排序），相同输入结果稳定。
4. **全批选齐才一次登记**：成功才生成批次号 `rb-<16hex>` 并原子写入
   `recovery_batches.json`；无解则整批退回 `409 no_feasible_selection`，回包逐归档
   给出不可选/共盘原因与 `conflicts`（占用盘 → 阻塞批次号），**不留下任何占用**。
5. **并发安全**：申请临界区由进程内可重入锁保护，并发申请不可能抢到同一块盘。
6. **归还**：代理读完或放弃后凭批次号调用 release；重复归还幂等
   （`idempotent=true`、`release_count` 累计），不影响其他批次。
7. **重启持久化**：服务启动即加载批次文件，未归还（`status=active`）批次的占用盘
   继续参与互斥；已归还批次保留为历史记录可查询。
8. **关系固定假设**：选源只在申请瞬间取一次快照并随批次保存；批次存活期不重新
   解析。代理需要改选时重新提交申请即可（重新取数）。

### `POST /api/v1/recovery/apply`

请求体：

```json
{
  "pid": 5510,
  "archives": [
    {"archive_id": "arc1", "mountpoints": ["/restore/arc1/copy-a", "/restore/arc1/copy-b"]},
    {"archive_id": "arc2", "mountpoints": ["/restore/arc2/copy-a", "/restore/arc2/copy-b"]}
  ]
}
```

成功 `200`（关键字段）：

- `batch_id`：批次号，代理开读与归还都凭它；`status=active`、`registered_at`；
- `selections[]`：每份归档选中的来源——`archive_id`、`replica_index`、`mountpoint`、
  `matched_block`（挂载所在块设备）、`disks`（该来源依赖的全部整盘）、`chain`
  （从挂载层到整盘的完整设备链）；
- `disks`：整批占用的整盘并集；
- `archives[].replicas[]`：**每个**候选副本的解析细节（含 `selectable`、
  `whole_disks`、`chain`，不可选时含 `reason/reason_zh`）；
- `occupied_disks[]`：当前在用批次占用盘清单；`message_zh` 中文结论。

失败：`409 no_feasible_selection`（整批无解，`error.details` 结构同上，含
`conflicts` 与每个副本的不可选原因）；`422 validation_error`（超过 4 份/3 副本、
相对路径、归档 ID 重复等）；`503 recovery_state_unavailable`（状态目录不可写）。

### `POST /api/v1/recovery/release`

```json
{"batch_id": "rb-896768ad80f24b96"}
```

返回批次状态、释放的 `disks`、`selections`、`release_count` 与 `idempotent`；
未知批次号 `404 batch_not_found`。

### `GET /api/v1/recovery/batches[/{batch_id}]`

列出全部批次（`active`/`released`、登记/归还时间、占用盘、归档 ID）与当前
`occupied_disks`；带批次号返回含完整 `selections` 的详情。

curl 示例见 `examples/call_api.sh`（`recovery-apply` / `recovery-release` /
`recovery-batches` 子命令）。

---

## 6. 关键语义说明

- **为什么用 `major:minor` 关联挂载**：mountinfo 第 3 字段是挂载超块的内核设备号，
  与 sysfs 每个块设备目录的 `dev` 文件一致；无论 mount source 写作
  `/dev/mapper/vg-lv`、`UUID=...` 还是 `/dev/disk/by-id/...` 都能准确命中。
- **diskseq**：整盘 sysfs 的 `diskseq`（uevent 中 `DISKSEQ`）是盘序号；盘被更换或
  重枚举通常变化。旧内核/部分虚拟设备无该文件时指纹为 `null`，比较不会把
  “两端都读不到”误判为漂移。
- **盘槽映射双重信号**：所选槽的 `readlink` 目标 + 解析块名 + 设备号是主信号；
  整张 `by-path` 目录的名称→目标 SHA-256 摘要用于发现其他槽位变动。
- **命名空间身份**：优先用 `readlink(/proc/<pid>/ns/mnt)` 得到的 `mnt:[inode]`
  （在本沙箱中 `stat` 的 st_ino 与 ns inode 不一致，故不依赖 stat）。
- **采集前/后两次指纹**：追查过程本身是一批文件读取；若期间盘被拔插/换盘或
  目标进程进入新挂载命名空间，两次指纹不一致即标待重查，避免给出过期结论。
- **复核与基线**：`verify` 建立/刷新基线；`recheck` 只把旧记录当对照，结论数据
  全部来自当次重新采集。检测到换盘后，正确操作是按提示重新 `GET /slots` 选盘并
  对新槽位 `verify`，而不是继续信任旧槽结论。

---

## 7. 实测结果（本仓库交付前在开发环境真实执行）

开发环境为一个无 Docker CLI/daemon、非 root（uid 1000，`CapEff=0`）、
无 `/dev/loop-control` 与 `/dev/mapper/control` 的 Linux 容器（内核 7.0.0）；
宿主 `/sys`、`/proc` 只读可见。系统 Python 3.11 无 pip/ensurepip 且受 PEP 668
限制，本次用 `get-pip.py --target` 把 pip 引导到 `/tmp/dgtools/piphome`，再把
fastapi 0.165.2 / pydantic 2.14.4 / uvicorn / httpx / pytest 等依赖安装到
`/tmp/dgvenv/libs`（项目代码零侵入，未写入工作区），通过 `PYTHONPATH` 引入后执行：

1. **单元/集成测试**：`python -m pytest tests/ -q`
   → **48 passed**。在原有 24 个（mountinfo/swaps 解析、多层拓扑、阻塞项、
   换盘 recheck、漂移注入、真实 `/sys`+`/proc` 冒烟）之外，新增 24 个恢复选源测试：
   - `test_recovery_selector.py`（12）：挂载点→整盘追溯、跨盘 LVM 多整盘、
     共享整盘分区、查不全标记、设备号反查、无占用整批求解、占用后自动改选、
     全占用无解与冲突明细、批内共盘无解、不可选副本、限制常量；
   - `test_recovery_api.py`（8）：登记回包结构、整批冲突退回不留占用、改选成功、
     归还幂等与批次隔离、归还后重申请、**重启后持久化避让**、**8 并发恰 1 成功**、
     请求校验上限；
   - `test_recovery_edge.py`（4）：设备号在 sysfs 缺失、slaves 断链、`\040` 转义
     挂载点匹配、状态目录不可写返回 503 且只读视图仍可查询。
2. **端到端样例（真实 HTTP 子进程）**：
   - `examples/run_demo.py` → **样例断言：35/35 通过**（多层映射→复核→换盘→
     重新选盘→漂移全链路）；
   - `examples/run_recovery_demo.py` → **样例断言：31/31 通过**，8 个阶段覆盖
     整批选齐（含跨盘双整盘）、共盘整批退回与 `conflicts`、改选、全占用退回、
     归还/重复归还幂等/未知批次 404、归还后重申请、**重启 API 后未归还批次仍
     避让**、查不全副本不可选、**10 并发申请恰 1 个登记 9 个退回**。
3. **真实 uvicorn HTTP 冒烟（恢复接口）**：以 6 盘合成夹具启动 uvicorn 实测
   `apply`（200，回传批次号与整盘清单）→ 同参数二次 `apply`（409
   `no_feasible_selection`，`details` 含 `archives/conflicts/occupied_disks`）→
   `GET batches`（`active_count=1`、占用盘映射正确）→ `release`（200，
   `idempotent=false`）→ OpenAPI 含全部 4 个恢复路径 → 空归档列表 422；
   落盘的 `recovery_batches.json` 结构经人工核对完整。
4. **真实宿主数据 HTTP 冒烟（核对接口，回归）**：以 `SYSFS_ROOT=/sys PROC_ROOT=/proc`、
   `DEV_DISK_ROOT=/tmp/dg-real/dev/disk`（内放 `smoke-pci-ata-1 -> ../../sda`）
   启动 uvicorn，`POST /api/v1/verify {"slot":"smoke-pci-ata-1","pid":1}` 实测：
   - 解析到真实 `sda`（`8:0`，diskseq=10），命名空间 `mnt:[4026532593]`，前后指纹无漂移；
   - 追溯 `sda → sda1`；按 `8:1` 关联到 `/proc/1/mountinfo` 中 5 个挂载条目：
     `/workspace`、`/etc/resolv.conf`、`/etc/hostname`、`/etc/hosts`、
     `/home/node/.claude`（均为 `/dev/sda1` 上的 bind mount）；
   - 回包 `verdict=blocked`，阻塞项 `sda1 [mounted]`；`/proc/swaps` 的
     `nvme0n1p4` 因不在 sda 链路而正确地未计入。
5. **工程校验**：`python -m compileall app examples tests` 通过；
   `docker-compose.yml` 经 PyYAML 解析，含 `disk-guard`（4 个挂载、8080、
   `user: "0:0"`）、`demo` 与 `recovery-demo`（均属 profile `demo`）三个服务及
   `dg-state` 卷；`examples/call_api.sh` 通过 `bash -n` 语法检查；默认根路径启动
   `uvicorn app.main:app` 时 `/healthz`、`/api/v1/slots`、`/docs`、OpenAPI 均正常。

---

## 8. 未完成项与已知限制（如实说明）

1. **未在本机实际运行 `docker compose build/up`**：该沙箱没有 `docker`/`compose`
   CLI 与 Docker daemon，无法验证镜像构建与 Compose 运行时；已通过 YAML 解析、
   Dockerfile 逐行核对、以及在同版本 Python 依赖下直接运行 uvicorn + 全量测试/样例
   来覆盖应用行为。首次在有 Docker 的备份机上执行 `docker compose up --build`
   若遇基础镜像/依赖拉取问题，需按现场网络处理（Dockerfile 仅依赖官方
   `python:3.11-slim` 与 PyPI 包）。
2. **未构造真实特权多层 dm/loop 栈**：本沙箱 `CapEff=0` 且无
   `/dev/loop-control`、`/dev/mapper/control`，无法 `losetup`/`dmsetup` 建真实映射；
   多层 holders 逻辑用与真实 sysfs 布局一致的合成树验证（符号链接/`dev`/`diskseq`/
   `dm/name`/`holders`/`slaves` 齐全），并用真实宿主 `sda` 只读数据验证了
   整盘→分区→mountinfo 关联。建议在备份机上用真实 LUKS/LVM 栈再跑一次
   `examples/call_api.sh` 比对。
3. **只核对指定进程的挂载命名空间**：其他容器/命名空间里的挂载不会出现在
   `<pid>/mountinfo`；但 sysfs 的 holders/映射是全局的，因此这些映射仍会作为
   “未挂载映射”阻塞项列出。若目标 PID 选错（例如选了 API 容器自己的 PID 1），
   会只看到容器视图——Compose 已把宿主 `/proc` 挂到 `/host/proc`，应传**宿主
   进程 PID**（或用 `pid: host` 模式）。恢复选源同样依赖该 mountinfo：代理提交
   的挂载点必须在所选 PID 的命名空间里可见，否则按“查不全不可选”处理。
4. **`/dev/<name>` 等节点路径是规范路径字符串**：主服务只挂了 `/dev/disk`，
   容器内未必有 `/dev/sdb`、`/dev/mapper/*` 节点；匹配与追溯不依赖这些节点存在
   （靠 sysfs `dev` 号与 by-path 链接名），回包中的节点路径供值班员在宿主侧对照。
5. **未加认证/鉴权与 TLS**：定位为内网值班工具，当前 CORS 全开、无登录；
   生产暴露时应置于内网/反向代理之后并加访问控制。
6. **不执行处置动作**：按需求只做核对、提示与选源登记；卸载/拆映射仍由值班员
   按回包路径（建议顺序：先 umount 最上层挂载，再自上而下 `dmsetup remove`/
   关闭 crypt/停 md/detach loop）在授权流程中执行。
7. **恢复选源的并发边界**：互斥锁是**单进程内**锁，可保证同一服务实例上的并发
   申请不共盘；多副本水平部署时需要改用共享存储/数据库上的事务或分布式锁，
   当前定位为单机 Compose 服务。持久化用“临时文件 + `os.replace` + fsync”原子写，
   异常宕机时最坏丢失最后一个尚未落盘的登记（该申请本身也未向代理回传批次号，
   不会产生“代理在用但服务不避让”的不一致）。
8. **“关系固定”由调用约定保证**：服务在申请瞬间快照 mountinfo/sysfs 并随批次
   保存，批次存活期不重新解析；若恢复期间运维确实变更了挂载或设备映射，应先
   归还旧批次再重新申请，服务不会主动发现这类变化。
9. **批次历史不做自动清理**：已归还批次长期保留在 `recovery_batches.json` 中
   供审计；长时间运行后需要外部运维按 `released_at` 归档清理（当前未提供删除 API，
   避免误删未归还记录）。
10. 本次未创建 git 提交（任务未要求）；所有交付文件位于 `/workspace` 工作树。

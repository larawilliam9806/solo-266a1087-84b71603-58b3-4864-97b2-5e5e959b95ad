# Linux 已删日志磁盘回收评估 API

日志文件被 `rm` 后，只要还有进程持有它的 FD，内核就不会释放对应数据块。本服务通过只读扫描容器内的 `/proc/<pid>/fd`，评估值班员重启指定 PID 后能够回收多少磁盘空间。

- FastAPI + Uvicorn
- `docker compose up --build -d` 一键启动
- 同一容器内启动两个共用同一个“已删除日志”的演示进程
- 不发送信号、不停止进程；评估和复查均为只读 `/proc` 操作
- 按 `st_blocks × 512` 计算实际已分配磁盘块，不使用可能稀疏的逻辑大小
- 以 `(st_dev, st_ino)` 去重，同一文件即使有多个进程、多个 FD 也只计一次
- 只有全部持有者都在拟重启 PID 名单中，文件才计入预计释放量
- 名单外持有者会在文件和顶层 `outside_holders` 中列出
- 复查时检测目标 PID 退出、PID 复用、持有者变化、分配块/占用量变化，并把原评估标记为 `stale`
- 无法完整枚举持有者或进程身份时返回 `status="unable_to_confirm"` / `confirmable=false` / `unable_to_confirm=true`，消息包含“无法确认”
- 另提供日志卷应急预留 API：查询卷可用空间/已就绪预留，补足到目标容量，释放并返回实际释放字节；只管理专用目录中本服务创建的文件，支持并发释放与重启恢复

## 应急预留

日志卷写满时，值班员需要腾出一块可立即使用的空间，让日志继续写。服务提供应急预留 API：

- 只管理**指定日志卷的专用目录**中**本服务自己创建**的文件；不碰卷上其他文件，也不碰目录中非本服务命名的文件
- 可查询日志卷的**可用字节数**和**已就绪的预留字节数**
- 可把预留**补到指定容量**；补足只为当前缺口分配新空间
- 预留按 `st_blocks × 512`（实际分配的磁盘块）计量，而非逻辑大小
- 补足失败不改变已有预留
- 释放会清空已就绪的预留，并返回**实际释放**的预留字节
- 即使补足正阻塞在磁盘分配上，释放也能立即完成；释放前已开始的补足**不能再增加**预留，分配结束后新占的块会归还
- 服务重启后自动恢复盘上已就绪的预留，并清理未完成的补足（pending 文件）

专用目录默认为日志卷下的 `.emergency-reserve`（可用 `RESERVATION_VOLUME` / `RESERVATION_DIR` 配置，compose 已预置）。目录名必须是日志卷内的相对路径，不能是卷根目录，也不能用 `..` 逃出卷外。

### 查询

```bash
curl -sS 'http://127.0.0.1:8000/reservations?volume=/var/log/demo' | python -m json.tool
```

关键字段：

```json
{
  "volume": "/var/log/demo",
  "directory": "/var/log/demo/.emergency-reserve",
  "available_bytes": 1073741824,
  "free_bytes": 1073741824,
  "total_bytes": 4294967296,
  "ready_reserved_bytes": 1048576,
  "reserved_bytes": 1048576,
  "ready_reserved_blocks_512": 2048,
  "ready_file_count": 1,
  "files": [
    {
      "name": "gsb-reserve-ready-...-1.reserve",
      "allocated_bytes": 1048576,
      "allocated_blocks_512": 2048,
      "ready": true
    }
  ]
}
```

### 补足到指定容量

```bash
curl -sS -X POST http://127.0.0.1:8000/reservations/topup \
  -H 'Content-Type: application/json' \
  -d '{"volume":"/var/log/demo","target_bytes":104857600}' | python -m json.tool
```

- 只分配 `max(0, target_bytes - ready_reserved_bytes)` 的缺口；已达到目标时不会新分配
- 响应中的 `newly_allocated_bytes` 是本次新增的实际分配字节数，`ready_reserved_bytes` 是补足后的已就绪总量
- 分配失败返回 `507 reservation_allocation_failed`，已有预留保持不变
- 也支持 `delta_bytes` / `additional_bytes` 表示在现有预留上再增加多少字节

### 释放

```bash
curl -sS -X POST 'http://127.0.0.1:8000/reservations/release?volume=/var/log/demo' | python -m json.tool
```

响应中的 `released_bytes` 是**实际释放**的已就绪预留字节数（逐个文件按释放前的 `st_blocks × 512` 统计），`ready_reserved_bytes` 变为 `0`。专用目录本身保留。

### 并发与重启语义

- 补足在锁外执行实际磁盘分配，释放不等待分配；因此磁盘分配阻塞时释放仍可立即完成
- 每次释放都会递增 generation；释放前已开始的补足在分配完成后检测到 generation 变化，不再把新块标记为就绪，而是删除并归还
- 补足按“先全部落到 pending 文件，再统一改为 ready”的顺序执行；分配失败会删除本次所有 pending 文件，已有 ready 预留不受影响
- 启动时恢复 `gsb-reserve-ready-*` 文件、删除 `gsb-reserve-pending-*` 文件；同一个目录即使由新的进程实例接管也按此规则恢复

### 路径与别名

- 主路径：`GET/POST/PUT/DELETE /reservations`，动作也可放在请求体 `action`（`status` / `topup` / `release`）中
- 子路径：`/reservations/status`、`/reservations/topup`、`/reservations/release`
- 同时挂载 `/reservation`、`/emergency-reservations`、`/reserve` 等别名，以及 `/api`、`/api/v1` 前缀
- 请求体也接受 `mountpoint` / `path` 代替 `volume`，`target_mib` / `delta_mib` 代替字节数

## 快速开始

```bash
docker compose up -d --build
curl -sS http://127.0.0.1:8000/healthz
curl -sS http://127.0.0.1:8000/demo | python -m json.tool
```

`/demo` 会返回：

- 演示挂载点：`/var/log/demo`（compose 命名卷 `demo-logs`）
- 已删除日志路径：`/var/log/demo/shared-deleted.log`
- 两个当前持有者的容器内 PID
- 可直接复制的请求体和 curl 示例

也可以用容器内附带的 `lsof` 独立核对：

```bash
docker compose exec api lsof +L1 | grep -E 'shared-deleted|deleted'
```

## 评估

把 `/demo` 返回的两个 PID 都填入 `restart_pids`：

```bash
curl -sS -X POST http://127.0.0.1:8000/assessments \
  -H 'Content-Type: application/json' \
  -d '{
    "mountpoint": "/var/log/demo",
    "restart_pids": [12, 13]
  }' | python -m json.tool
```

常用别名字段也支持：`mount_point` / `mountPoint` / `path`，`pids` / `target_pids` / `restartPids`。

也可以用 query 参数发起便捷请求：

```bash
curl -sS 'http://127.0.0.1:8000/evaluate?mountpoint=/var/log/demo&restart_pids=12,13'
```

关键字段：

```json
{
  "id": "asmt_...",
  "status": "active",
  "confirmable": true,
  "valid": true,
  "estimated_reclaim_bytes": 67108864,
  "estimated_reclaim_blocks_512": 131072,
  "files": [
    {
      "file_key": "64768:12345",
      "display_path": "/var/log/demo/shared-deleted.log",
      "allocated_bytes": 67108864,
      "allocated_blocks_512": 131072,
      "holder_pids": [12, 13],
      "all_holders_in_restart_list": true,
      "outside_restart_pids": [],
      "counted_in_estimate": true
    }
  ]
}
```

### 只计划重启其中一个进程

```bash
curl -sS -X POST http://127.0.0.1:8000/assessments \
  -H 'Content-Type: application/json' \
  -d '{"mountpoint":"/var/log/demo","restart_pids":[12]}'
```

因为最后一个持有者关闭 FD 前空间不会释放，所以该文件本次计入金额为 `0`；响应中会包含：

- `files[].outside_restart_pids`
- `files[].outside_holders`
- 顶层 `outside_holders`

## 复查与失效

创建评估后，进程正常运行时可反复复查：

```bash
ASSESSMENT_ID=asmt_...
curl -sS -X POST \
  "http://127.0.0.1:8000/assessments/${ASSESSMENT_ID}/recheck" \
  | python -m json.tool
```

也支持 `GET /assessments/{id}/recheck`、`/review`、`/verify` 别名。直接请求 `GET /assessments/{id}` 默认也会做一次实时检查并更新状态；加 `?live=false` 只读取已存记录。Compose 还默认开启 2 秒一次的只读后台巡检（`ENABLE_BACKGROUND_WATCHER=true`），因此即使只轮询评估详情或列表，目标退出/持有者或块变化也会把记录置为 `stale`。

失效原因代码包括：

| 代码 | 含义 |
| --- | --- |
| `target_pid_exited` | 拟重启目标 PID 已退出 |
| `target_pid_reused` | PID 仍存在，但 `/proc/<pid>/stat` 启动时刻变化，说明 PID 已被复用 |
| `holder_added` | 相关文件出现新的持有者 |
| `holder_removed` | 原持有者关闭文件或退出 |
| `holder_pid_reused` | 持有者 PID 被不同启动时刻的进程复用 |
| `allocation_changed` | `st_blocks` / 实际分配磁盘块发生变化 |
| `logical_size_changed` | 逻辑文件大小发生变化 |
| `relevant_file_no_longer_open` | 原相关文件已无打开的 FD |
| `new_relevant_file` | 挂载范围内出现新的已删打开日志/文件 |

失效后记录会变为：

```json
{
  "status": "stale",
  "valid": false,
  "stale": true,
  "invalid": true,
  "invalidated_at": "...",
  "invalidation_reasons": [
    {"code": "target_pid_exited", "pid": 12, "message": "..."}
  ]
}
```

原始估计值保留在记录和复查响应的 `original_estimate` 中，不会被覆盖。

### PID 复用如何识别

仅比较 PID 数字不可靠。服务在创建评估时记录：

- PID
- `/proc/<pid>/stat` 第 22 字段：进程启动后的 clock ticks
- `/proc/sys/kernel/random/boot_id`

复查时 PID 相同但启动时刻或 boot ID 不同，即判定为 PID 复用并使原估计失效。

## 无法确认全部持有者

扫描过程中如果出现以下情况，服务不会给出“看起来精确”的释放量：

- 无法列出 `/proc`
- 某些 PID 在扫描期间消失，不能排除它曾持有相关 FD
- 无权读取某些 `/proc/<pid>/fd` 或对 FD 执行 `stat`
- 无法读取目标 PID 的启动时间，不能可靠识别 PID 复用
- 同一文件在一次扫描中读到不一致的分配块数

此时响应为：

```json
{
  "status": "unable_to_confirm",
  "confirmable": false,
  "unable_to_confirm": true,
  "valid": null,
  "estimated_reclaim_bytes": null,
  "message": "无法确认全部持有者或磁盘块占用……",
  "scan_completeness": {
    "complete": false,
    "errors": [{"scope": "fd_dir", "code": "permission_denied", "pid": 123}]
  }
}
```

容器以 root 运行并在 compose 中加入 `CAP_SYS_PTRACE`，正常演示中可以完整检查同容器进程。

## 手工失效演示

先创建一个包含两个演示 PID 的评估，然后在另一个终端终止其中一个：

```bash
docker compose exec api sh -c 'kill "$DEMO_HOLDER_1_PID"'
curl -sS -X POST \
  "http://127.0.0.1:8000/assessments/${ASSESSMENT_ID}/recheck"
```

响应应包含 `target_pid_exited` 和 `holder_removed`，状态为 `stale`。

## API 一览

交互式 OpenAPI 文档：`http://127.0.0.1:8000/docs`

无需外部依赖的值班员表单：`http://127.0.0.1:8000/ui`（可点击“从 /demo 填充”）。

| 方法和路径 | 说明 |
| --- | --- |
| `POST /assessments` | 创建评估 |
| `GET /assessments?mountpoint=...&restart_pids=1,2` | query 方式创建评估 |
| `GET /assessments` | 列出历史评估摘要 |
| `GET /assessments/{id}` | 获取记录；默认实时检查，`?live=false` 读取快照状态 |
| `POST/GET /assessments/{id}/recheck` | 复查并比较原快照 |
| `POST/GET /assessments/{id}/review` | recheck 别名 |
| `POST/GET /evaluate` | 创建评估的通用别名 |
| `GET /reservations?volume=...` | 查询卷可用字节数与已就绪预留 |
| `POST /reservations/topup` | 把预留补足到 `target_bytes` |
| `POST /reservations/release` | 释放全部已就绪预留并返回实际释放字节 |
| `DELETE /reservations` | 释放的别名 |
| `GET /demo` | 发现演示日志、挂载点和两个持有者 PID |
| `GET /healthz` | 健康检查 |

同时挂载了 `/api/...` 和 `/api/v1/...` 路径别名。

## 磁盘计算说明

Linux `stat.st_blocks` 以 512 字节块为单位，表示文件实际已分配的磁盘块：

```text
allocated_bytes = st_blocks × 512
```

服务不使用 `st_size` 作为回收估计，因为稀疏文件或预分配文件的逻辑大小与实际占用可能不同。设备号和 inode 组成 `file_key`，两个演示进程持有同一个 inode，因此 64 MiB 演示文件只会被计算一次。

默认评估所填挂载点/目录范围内所有“已删除但仍打开的常规文件”，并为每个文件返回 `log_like` 标记；如果值班员希望只保留文件名/路径像日志的结果，可在请求中加入 `"log_only": true`。套接字、管道、目录等非 `S_ISREG` 对象不会计入。

## 本地非 Docker 检查

核心扫描和状态逻辑只依赖 Python 标准库：

```bash
python -m py_compile app/*.py
```

安装 API 依赖后可运行测试：

```bash
pip install -r requirements.txt pytest httpx
pytest -q
```

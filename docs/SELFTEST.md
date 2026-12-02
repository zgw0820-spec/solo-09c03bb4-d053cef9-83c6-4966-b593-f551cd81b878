# 实现说明与自测记录（交付核对）

> 本文档记录交付内容、实现要点，以及在当前工作沙箱中**实际执行**的核对与试跑结果。
> 日期：2026-12-02。所有结论均可由仓库内脚本复现。

## 1. 需求与实现对应

| 需求 | 实现位置 | 实测方式 |
|---|---|---|
| 边缘网关 Debian 11/12 双环境 | `docker-compose.yml` 两个 worker 服务，分别 `FROM debian:11` / `debian:12`（同一 `worker/Dockerfile` + `BASE_IMAGE` 参数） | 本机用解包的真实 bullseye GCC10/glibc2.31 工具链代跑 Debian11 侧；Debian12 侧用宿主 GCC12.2 |
| FastAPI 网页 | `web/app/main.py` + `web/app/static/`（原生 JS，无 CDN） | uvicorn 实启动，TestClient + HTTP E2E |
| Compose 同时启动网页与两种工作器 | `docker-compose.yml`（web 8000 端口 + healthcheck + worker `depends_on: service_healthy`） | YAML 解析与服务/参数断言；沙箱无 Docker 守护进程，未实跑 compose（见第 5 节） |
| 内置 C 源码、两边各用 GCC 编译 | `candidates/` 三份单文件 C；`worker/runner.py` 统一编译（`-std=c11 -Wall -Wextra -O2`） | 同一 runner 引擎分别用 GCC10 包装器与 GCC12 执行 |
| 编译候选送到两环境实际跑巡检样例 | 工作器认领任务后 `execute_trial()` 逐样例 stdin 喂入、比对 rc/输出片段 | E2E 中两个真实 agent 进程各跑 3 候选 × 9 样例 |
| 任一侧失败即判不兼容 | `store.candidate_verdict()`：本轮两 Job 任一 `ok=false` → `incompatible`，汇总原因 | V2 单侧编译失败、V3 双侧样例失败均被判不兼容 |
| 网页显示各项状态与失败原因 | 矩阵单元格：任务状态 chip、GCC/样例计数/耗时、失败原因红框、可展开编译日志与逐条样例输出 | 静态资源 200；E2E 断言 API 结果含完整原因；页面由同一快照渲染 |
| 同一候选两边通过才可下载 | `GET /api/rounds/{rid}/candidates/{cid}/download` 门禁 + `artifacts.py` 打包 | E2E：V1 200（gzip tar，含 VERIFIED.txt）；V2/V3 409 |
| 另一份还在试跑不用等 | 判定/下载按 `(round,candidate)` 独立计算，任务并发（两 worker 各 FIFO） | pytest `test_per_candidate_independent_gating_while_other_running`：V1 兼容可下载时 V2 仍 `running` |
| 单独调慢一项试跑 | 卡片上每候选×每环境延迟输入（建轮次带入）+ 排队任务 `PATCH /api/jobs/{id}/delay`（0–120s） | E2E：V2@deb11 注入 3000ms 实测 `delay_applied_ms=3000`；V3@deb12 1000ms；R3 排队 PATCH 2s 成功并在日志 `delay=2.0s` 生效；终态 PATCH 409 |
| 另选源码重跑 | 卡片「试跑此源码（双端）」只建含该候选的新轮；「全部试跑」建全量轮；轮次下拉可看历史 | E2E R1=3 候选、R2=仅 V1、R3=仅 V3，三轮独立 |
| 旧轮结果不能给新轮放行 | 轮次唯一 id；结果校验 round/profile/job 一致；下载只认 URL 的 round_id；源码 SHA256 入任务 | E2E：R1 的 V1 已通过，R2 建后轮次完成前下载 R2/V1 → 409 `ROUND_NOT_VERIFIED`；R2 通过后才 200；R1 旧包始终可下。pytest 含串轮伪造结果 409 |
| 交付前核对改动并自测、说明实现/实测/未完成 | 本文件 + `README.md` + `scripts/selfcheck.sh` + `scripts/e2e_smoke.py` | 见下 |
| 工作器卡片显示试跑盘实际可用空间 | 工作器 `diskspace.measure_disk()`（statvfs）随 register/heartbeat/claim/commands 上报；`store.worker_snapshot()` 输出 `disk`；前端 `renderWorkerDiskCard()` 占用条+字节 | `e2e_disk_demo.py` 断言两工作器上报可读 `free_bytes`；HTTP 冒烟页面含面板 |
| 值班员设置最低余量门槛 | `PUT /api/workers/{id}/disk-threshold`（0–1TiB 校验）+ `store.disk_thresholds`；命令通道 `min_free_bytes/threshold_source` 下发，agent `DiskController` 采用 | pytest：抬门槛→暂停；越界 422、未知工作器 404；E2E 500MiB 门槛生效日志 |
| 余量低于门槛或读不到→暂停接单，未领试跑排队、尝试次数不变 | 工作器本机自门禁（`DiskController.gate_state`）+ 网页 `store._worker_pause_locked/claim_job` 双兜底；暂停直接返回不派发，`attempts` 不增加 | E2E：暂停后两个 deb12 任务持续 `queued/attempts=0`；读不到切换 `disk-unreadable`；pytest 同源断言 |
| 发起回收，只清本机已不用的试跑目录 | `POST /api/workers/{id}/reclaim` → 命令通道；agent 独立命令轮询线程（试跑期间可收）→ `diskspace.reclaim_workdir` 仅认 `.gsb-trial` 标记目录 | E2E：deb11/deb12 回收清理旧目录；pytest：无标记/符号链接/外部目录均跳过 |
| 在用目录即使租约过期也保留 | runner 建目录即写 `.gsb-trial`；回收用初始快照 + 删除前实时 `is_active` 复查；服务端 start/result 维护 `active_job_ids` | E2E：20s 长试跑期间回收，`kept-active` 保留该目录且试跑最终 succeeded；pytest 实时回调用例 |
| 回收结果（含未能清理项）网页展示 | `POST /api/worker/reclaim-result` 存 `reclaim_results`；前端逐项渲染 清理/保留/跳过/失败、字节、错误与前后余量 | E2E：报告含 items/before/after；pytest：failed 项进 errors 并在快照可见 |
| 腾空间后余量达标自动恢复接单 | 回收结果/心跳/认领均重算门禁；达标即 `accepting_jobs=true`，无需重启 | E2E：删除注入文件后自动恢复，排队任务被认领且 `attempts` 仅为 1 |

## 2. 系统架构与数据流

```
浏览器 (static/index.html + app.js, 2s 轮询 /api/state)
        │  HTTP
        ▼
FastAPI web 服务 (web/app/main.py, uvicorn:8000)
        │  Store（线程安全内存态：rounds/jobs/workers）
        │  POST /api/rounds 建轮次 → 每个 候选×profile 一个 queued Job（固化源码+SHA256+样例）
        ▲                                 ▲
        │ register/heartbeat             │ claim(profile) / start / result
        │                                 │
worker-deb11 容器 (debian:11, GCC 10.2)   worker-deb12 容器 (debian:12, GCC 12.2)
  agent.py（纯 stdlib 轮询）                agent.py
  └─ runner.py: gcc 编译 → 9 样例逐运行 → 结构化结果回传
```

- 工作器与网页之间只有 HTTP（compose 内部网络 `http://web:8000`），无需共享卷或 Docker socket；
- `worker/runner.py` 同时是容器内执行引擎和本机 CLI/自测引擎，保证“测的就是交付跑的”；
- 下载包 `artifacts.py` 在通过门禁后于内存生成 `tar.gz`：`gw_inspect.c`、`samples.json`、
  `Makefile`、`run_samples.py`、`README.md`、`VERIFIED.txt`（记录轮次、源码 SHA256、
  两环境 OS/GCC、编译与样例计数、失败原因、打包时间）。

## 3. 内置候选的预期矩阵（设计即测试预言）

共用 `candidates/samples.json`（9 条样例）。三份候选均为单文件 C11：

1. **`gw-inspect-v1-stable` v1.0.0**：仅用稳定 libc 接口；阈值边界统一 `>=`。
   预期两侧 GCC 均零警告通过、9/9。
2. **`gw-inspect-v2-pidfd` v2.1.0**：启动调用 glibc 2.36 才提供的 `pidfd_open()`
   （头文件 `<sys/pidfd.h>` 亦为 glibc 2.36 新增）。
   Debian 11（glibc 2.31/GCC10）预处理即 `fatal error: sys/pidfd.h: No such file or directory`；
   Debian 12（glibc 2.36/GCC12）通过并输出 `FEATURE pidfd_open=ok`。
3. **`gw-inspect-v3-boundary-bug` v0.9.3**：可移植，但磁盘告警边界误写为严格 `>`，
   `disk_pct=90.0` 时输出 OK 而非 WARN；`disk-boundary` 样例在两侧都失败（8/9）。

## 4. 实际自测结果

### 4.1 环境

- 沙箱本身是 Debian GNU/Linux 12 (bookworm) 容器，宿主 GCC `12.2.0-14+deb12u1`；
  **无 docker / docker-compose / podman / 套接字，无 sudo**；
- 网络：PyPI 与 `deb.debian.org` 可达但较慢（约数十 KB/s），`registry-1.docker.io` 超时；
- 已在 `/workspace/.venv` 安装 fastapi 0.115.6、uvicorn 0.34.0、pydantic 2.14.4、
  httpx 0.28.1、pytest 8.3.4（`web/requirements.txt` 钉版为 fastapi 0.115.6 / uvicorn 0.34.0 / pydantic 2.10.4）。

### 4.2 真实 Debian 11 GCC10 工具链（无 root/Docker）

`scripts/fetch_deb11_toolchain.py` 从 `deb.debian.org` 的 bullseye `Packages` 索引
（58653 个包）解析 `gcc-10 + libc6-dev + libc-dev-bin + linux-libc-dev` 依赖闭包（54 个 deb），
下载到独立目录 `/tmp/gsb-dl/deb11-debs`，用 `dpkg-deb -x` 解包到独立前缀
`/tmp/gsb-dl/deb11-root`，并修复 libc6 包中指向宿主绝对路径的
`/lib64/ld-linux-x86-64.so.2` 符号链接（改为前缀内相对链接），生成包装器
`/tmp/gsb-dl/deb11-root/deb11-gcc`（用 bullseye 自己的加载器启动 gcc-10 并传 `--sysroot`）。

包装器实测版本：

```
gcc-10 (Debian 10.2.1-6) 10.2.1 20210110
```

且前缀内 `usr/include/sys/pidfd.h` **不存在**（与 Debian 11 glibc 2.31 一致）。

### 4.3 候选矩阵（直接调用交付的 `worker/runner.py`，与工作器同一引擎）

Debian 11 真实 GCC10 侧（结果 JSON 存 `/tmp/gsb-results/*-deb11.json`）：

| 候选 | runner rc | 编译 | 样例 | 关键结果 |
|---|---|---|---|---|
| v1-stable | 0 | 成功（`-Wall -Wextra` 无警告） | **9/9 通过** | 正常样例输出 `VERDICT=PASS`，退出 0 |
| v2-pidfd | 1 | **失败** | 9 条 skipped | `gw_inspect.c:26:10: fatal error: sys/pidfd.h: No such file or directory` |
| v3-boundary-bug | 1 | 成功 | 8/9 | `disk-boundary`：`标准输出缺少期望片段：'CHECK disk_pct 90.00 WARN'`（实际输出 `CHECK disk_pct 90.00 OK`） |

Debian 12 宿主 GCC12 侧（`/tmp/gsb-results/*-deb12.json`）：

| 候选 | runner rc | 编译 | 样例 | 关键结果 |
|---|---|---|---|---|
| v1-stable | 0 | 成功 | **9/9 通过** | gcc 12.2.0 |
| v2-pidfd | 0 | 成功 | **9/9 通过** | 每条样例输出含 `FEATURE pidfd_open=ok` |
| v3-boundary-bug | 1 | 成功 | 8/9 | 同一 `disk-boundary` 边界不符 |

### 4.4 API 测试

`cd web && .venv/bin/python -m pytest tests/ -q` → **16 passed**
（`test_api.py` 7 个 + `test_disk.py` 9 个）。
`test_api.py` 覆盖：健康/目录/源码哈希；建轮参数校验；完整轮次下载包内容（gzip/tar/VERIFIED）；
**轮次隔离（R-A 通过不解锁新建 R-B 的下载，R-B 完成后才 200，R-A 旧包仍 200）**；
同轮 V1 已兼容而 V2 仍 running 时 V1 可下载；单侧失败 409；
延迟建轮带入/排队 PATCH/越界 422/终态 PATCH 409；串轮伪造结果 409、未知任务 404；
工作器注册在线与非法 profile 400。

`test_disk.py` 新增覆盖（磁盘门禁与回收）：

- 健康工作器快照含可读 `disk` 与门槛、默认接单；
- 抬门槛后服务端 `paused/below-threshold`，认领被拦截且任务保持 `queued/attempts=0`；
- `disk-unreadable` 暂停；门槛越界 422、未知工作器 404；
- 回收 202 → 重复发起 409 → 心跳命令通道带 `reclaim/min_free_bytes` →
  结果回传（清理/保留/失败逐项 + errors）→ 余量达标后自动恢复并成功认领；
- `diskspace` 本机语义：只清带 `.gsb-trial` 标记目录、在用目录保留、
  无标记外部目录与越界符号链接跳过、故障注入开关、只读目录清理失败入账、
  实时 `is_active` 回调保护回收期间新认领的试跑。

### 4.5 全链路 E2E（真实进程，26 项断言全过）

`.venv/bin/python scripts/e2e_smoke.py` → 退出码 0，
结构化报告 `docs/e2e-report.json`（`"ok": true`，26/26），
进程日志 `docs/e2e-logs/worker-deb11.log`、`worker-deb12.log`。

该脚本真实启动 uvicorn（127.0.0.1:8000）与两个 `worker/agent.py` 进程：
deb12 agent 用宿主 `gcc`（上报 `gcc (Debian 12.2.0-14+deb12u1) 12.2.0`）；
deb11 agent 的 `CC` 指向 Debian11 包装器（上报 `gcc-10 (Debian 10.2.1-6) 10.2.1`）。
关键日志（`docs/e2e-logs/worker-deb11.log`，最终一次 13:21 运行）：

```
[agent e2e-deb11] 启动 ... profile=debian11 cc=/tmp/gsb-dl/deb11-root/deb11-gcc
[agent e2e-deb11] 环境: Debian GNU/Linux 12 (bookworm) | gcc-10 (Debian 10.2.1-6) 10.2.1 ...
[agent e2e-deb11] 认领 J-38c669cbcb candidate=gw-inspect-v2-pidfd ... delay=3.0s
[agent e2e-deb11] 任务 J-38c669cbcb 完成 ok=False samples={total:9, passed:0, skipped:9} 耗时=3147ms
[agent e2e-deb11] 认领 J-97776a2c32 candidate=gw-inspect-v1-stable ...
[agent e2e-deb11] 任务 J-97776a2c32 完成 ok=True samples={total:9, passed:9} 耗时=141ms
[agent e2e-deb11] 认领 J-fd43303b71 candidate=gw-inspect-v3-boundary-bug ...
[agent e2e-deb11] 任务 J-fd43303b71 完成 ok=False samples={passed:8, failed:1}
... R3 排队 PATCH 2s 后：认领 J-d117a42c08 candidate=...v3... delay=2.0s → 耗时 2229ms
```

E2E 断言要点（全部 PASS）：

- 两个工作器注册在线且 GCC 版本正确；R1 六任务全部终态（3 成功 Job = V1 双侧 + V2@deb12；
  3 失败 Job = V2@deb11 编译失败 + V3 双侧样例失败）；
- 延迟注入实测 `delay_applied_ms=3000 / 1000`；
- V1 双侧 9/9；V2@deb12 输出 `pidfd_open=ok`；V2@deb11 失败原因含
  `fatal error: sys/pidfd.h: No such file or directory`；
- V3 双侧 `disk-boundary` 失败原因精确到缺少 `'CHECK disk_pct 90.00 WARN'`；
- R1/V1 下载 200（最终运行 5805 字节 gzip），R1/V2、R1/V3 下载 409 且体含 `ROUND_NOT_VERIFIED`；
- R2（仅 V1 新轮）完成前下载 409；R1 旧包仍 200；R2 完成后 200；
- R3 排队中 PATCH 延迟 2s 成功，终态后 PATCH 返回 409；状态快照含三轮历史。

页面资源另用 TestClient 核对：`/` 200（含标题与 app.js 引用）、
`/static/app.js` 200（20425 B）、`/static/style.css` 200（15978 B）、
`/api/health`、`/api/state` 均 200。

交付的无 Docker 交互演示脚本 `scripts/run_local_demo.sh` 也做了冒烟
（`bash scripts/run_local_demo.sh 8011`）：约 14s 后 `GET :8011/api/health`
返回 `candidates_loaded=3`，`/api/state` 中两个工作器均在线，
GCC 分别为 `gcc-10 (Debian 10.2.1-6) 10.2.1`（自动发现工具链包装器）与
`gcc (Debian 12.2.0-14+deb12u1) 12.2.0`；停止脚本后进程与端口均已清理。

### 4.6 Python 3.9（Debian 11 自带）兼容性核对

工作器代码刻意只用标准库并按 Python 3.9 语法编写（`from __future__ import annotations`、
`typing.Optional/List/Dict`，无 3.10+ 语法）。利用同一套 bullseye 解包前缀中的
Python 3.9.2（`python3.9` 闭包 10 个 deb 一并解包），经 bullseye 自己的
动态加载器运行（沙箱无 chroot/用户命名空间权限）：

```
Python 3.9.2
$ python3.9 -m py_compile worker/agent.py worker/runner.py   → PY39_COMPILE_OK
$ python3.9 -c "import runner, agent"                          → imports ok under 3.9.2
```

进一步用 **Python 3.9.2 运行交付的 `worker/runner.py` CLI**，`--cc` 指向真实 GCC10 包装器：

| 候选 | 退出码 | 结果 |
|---|---|---|
| v1-stable | 0 | `ok=True`，GCC `10.2.1 20210110`，9/9 通过 |
| v2-pidfd | 1 | 编译失败，`gw_inspect.c:26:10: fatal error: sys/pidfd.h: No such file or directory` |

即 worker-deb11 容器内“Python 3.9 + GCC 10 + glibc 2.31”的执行栈在本机以前缀方式
得到了等价验证（容器内另有真实 `/etc/os-release` 与原生路径）。前端 `app.js` 另用
本机 Node v22 `node --check` 通过语法校验。

### 4.7 下载包内容核对

用 Store + 真实 runner 结果调用 `artifacts.build_verified_tarball()` 生成 V1 包，
包内顶层目录与文件为：

```
gw-inspect-v1-stable/gw_inspect.c
gw-inspect-v1-stable/samples.json
gw-inspect-v1-stable/Makefile
gw-inspect-v1-stable/run_samples.py
gw-inspect-v1-stable/README.md
gw-inspect-v1-stable/VERIFIED.txt
文件名: gw-inspect-v1-stable-verified-R-<时间>-<随机>.tar.gz
```

`VERIFIED.txt` 含轮次 id、源码 SHA256、编译参数、两环境 OS/GCC/编译 rc/样例计数/耗时，
以及“本记录仅对该轮有效，新轮次需重新试跑”的声明（E2E 中由真实 agent 回传的
`os` 字段会把环境渲染为 `Debian GNU/Linux 11 (bullseye) (11/bullseye)` 等）。
一次用“真实 GCC10 前缀 + 宿主 GCC12”双结果生成的样例包保存在
`docs/sample-verified-bundle.tar.gz`（仅作包格式样例；正式下载始终由
`/api/rounds/{rid}/candidates/{cid}/download` 按轮次门禁实时生成）。

## 5. 磁盘余量/回收专项 E2E（真实进程，19 项断言全过）

`.venv/bin/python scripts/e2e_disk_demo.py` → 退出码 0，
结构化报告 `docs/disk-demo-report.json`（`"ok": true`，19/19），
进程日志 `docs/e2e-logs/disk-demo-{web,worker-deb11,worker-deb12}.log`。

该脚本与生产同链路（真实 uvicorn + 两个真实 agent + 真实 GCC），通过
`GSB_DISK_FAULTS=1` 的控制文件注入磁盘故障，完整演练：

1. 开局两工作器上报真实 `statvfs` 读数并正常接单，跑通一轮双端试跑（真实 GCC，
   本机留下带 `.gsb-trial` 标记的工作目录）；
2. 把 deb12 门槛抬到 500 MiB，并把上报可用量压到 10 MiB → 该工作器
   `below-threshold` 暂停，deb11 不受影响；新轮次两个 deb12 任务持续
   `queued` 且 `attempts=0`（断言暂停不消耗重试次数）；
3. 置入 `.gsb-force-disk-error` → 暂停原因切换为 `disk-unreadable`，页面可见；
4. deb11 发起 20s 长试跑（工作目录在延迟前已建好），**试跑期间**发起回收：
   独立命令轮询线程秒级收到命令，长试跑目录判 `kept-active` 保留，
   旧目录被清理；长试跑随后正常 `succeeded` 且目录仍在；
5. deb12 低余量下回收，报告含逐项 `action` 与回收前后余量；注入未解除时仍暂停
   （证明“光回收不足以恢复，必须余量达标”）；
6. 删除注入文件模拟腾出空间 → 工作器自动恢复接单，原排队任务被认领执行，
   `attempts` 恰为 1，并重新生成带标记工作目录。

关键工作器日志（一次真实运行）：

```
[agent disk-deb12] 采用网页下发的磁盘余量门槛: 524288000 B（500.0 MiB）
[agent disk-deb12] 暂停接单：可用余量 10485760 B 低于门槛 524288000 B（差 513802240 B）（未认领试跑继续排队，尝试次数不变）
[agent disk-deb12] 暂停接单：试跑盘余量读不到：注入故障：磁盘余量读取被模拟为不可用（...）
[agent disk-deb11] 开始回收 RC-...（原因=disk-pressure-demo，保留在用目录 ['J-1520074206']）
[agent disk-deb11] 回收 RC-... 完成：回收 3 个目录/75166 B，保留在用 1 个，失败 0 项，可用余量 ... → ...
[agent disk-deb11] 任务 J-1520074206 完成 ok=True samples={'total': 9, 'passed': 9 ...} 耗时=20160ms
```

设计上的两条安全不变量（均有自动化断言）：

- **回收只认标记目录**：`WORK_ROOT` 下无 `.gsb-trial` 的文件/目录、符号链接一律跳过，
  且对每个条目做 `realpath` 越界校验，删除动作不可能逃出工作目录；
- **在用目录双保险**：回收开始快照 + `shutil.rmtree` 前的实时 `is_active` 复查，
  覆盖“回收开始后才认领”的时间窗；是否保留只看本机实时在用清单，与网页租约过期无关。

## 6. 未能在本沙箱完成的事项（如实说明）

1. **没有实际执行 `docker compose up --build`**：本沙箱无 Docker CLI、无 `/var/run/docker.sock`、
   无 root/sudo，且 Docker Hub  registry 连接超时。交付的 Compose/Dockerfile 已通过：
   YAML 解析与服务/构建参数断言（`scripts/selfcheck.sh` 第 3 步）、
   Dockerfile 指令与上下文路径人工核对、worker 依赖安装逻辑用等价 apt 包索引验证
   （bullseye 源中 `gcc-10 10.2.1-6`、`libc6-dev 2.31-13+deb11u11`、
   `linux-libc-dev 5.10.223-1` 均存在；并为 bullseye 2026 归档准备了 archive.debian.org 兜底）。
   系统的**应用层全链路**已用真实 uvicorn + 真实 agent + 真实 Debian11 GCC10 工具链
   在本机跑通（4.5），与容器内差异仅在于：容器内 agent 的 Python/OS 是 debian:11 原生、
   `gcc` 即 GCC10；本机 E2E 的 deb11 agent 进程跑在宿主 Python3.11/Debian12 上，
   仅编译器通过包装器换成真实 bullseye GCC10/glibc2.31。
   磁盘告急/回收/恢复流程同理已由 `e2e_disk_demo.py` 用同一套 agent/runner/diskspace 代码
   真实跑通（第 5 节）；Compose 中每个工作器的 `WORK_ROOT` 独立 256 MiB tmpfs 挂载、
   `MIN_FREE_BYTES`/`GSB_DISK_FAULTS` 环境变量均通过 YAML 断言，tmpfs 长语法需
   Compose v2.10+（在有 Docker 的环境首次 `up --build` 是交付后最后一次确认）。
2. 状态为内存态，web 重启丢失轮次与门槛/回收记录（README“已知限制”已说明，
   存储接口集中在 `store.py` 可扩展持久化；门槛当前也只保存在内存，重启后回到工作器内置默认）。
3. 未做浏览器手工点击（无浏览器环境）；前端逻辑通过静态资源可达性（`node --check` 通过、
   `/` 与 `/static/*` 200）+ 其调用的全部 API 由 E2E/pytest 覆盖，DOM 渲染函数经代码审查。
4. 故障注入控制文件（`.gsb-free-bytes`/`.gsb-force-disk-error`）仅在 `GSB_DISK_FAULTS=1`
   时生效；生产 Compose 默认 `0`，此时控制文件不参与任何逻辑，零副作用。

## 7. 复现实验命令

```bash
# 一次性自测（pytest + 双侧矩阵；自动发现 /tmp/gsb-dl/deb11-root/deb11-gcc）
bash /workspace/scripts/selfcheck.sh

# 若尚无 Debian11 工具链（bullseye 已归档，脚本自动回退 archive.debian.org）：
python3 /workspace/scripts/fetch_deb11_toolchain.py

# 全链路 E2E（约 1–2 分钟，自动起停服务/工作器）
/workspace/.venv/bin/python /workspace/scripts/e2e_smoke.py

# 磁盘余量/暂停/回收/恢复专项 E2E（约 1 分钟，19 项断言）
/workspace/.venv/bin/python /workspace/scripts/e2e_disk_demo.py

# Docker 交付路径（在有 Docker 的环境）
cd /workspace && docker compose up --build   # 然后访问 http://localhost:8000
```

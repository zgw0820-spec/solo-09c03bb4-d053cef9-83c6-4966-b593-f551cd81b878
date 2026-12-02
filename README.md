# 边缘网关双 Debian 巡检程序兼容性试跑平台

值班员需要一份能同时在 **Debian 11 (bullseye)** 与 **Debian 12 (bookworm)** 边缘网关上运行的
C 巡检程序。本仓库交付一个 **FastAPI 网页 + 两个 Debian 工作器** 的 Docker Compose 系统：

- 仓库内置 3 份 C 巡检候选源码与同一套 9 条巡检样例；
- Compose 一键启动 `web`（FastAPI）、`worker-deb11`（debian:11 + GCC 10）、
  `worker-deb12`（debian:12 + GCC 12）；
- 网页发起试跑轮次后，两个工作器分别用本机 GCC 编译同一份候选，
  并把编译日志、逐条样例结果、失败原因回传网页；
- **同一候选在同一轮中两侧都通过**才点亮下载，打包自包含源码包
  （C 源码 + 样例 + Makefile + 自测脚本 + 双端验证记录）；
- 支持对单个 `候选 × 环境` 试跑注入额外延迟（单独调慢一项）、
  选择任意源码另开新轮重跑、历史轮次查看；
- **轮次严格隔离**：下载门禁按 `round_id × candidate_id` 判定，
  旧轮通过记录不能为新轮放行。

## 快速开始（Docker Compose，交付主路径）

```bash
# 仓库根目录
docker compose up --build
# 首次构建会拉取 python:3.11-slim、debian:11、debian:12 并在工作器内 apt 安装 gcc/python3
```

打开 <http://localhost:8000>：

1. 顶部两个工作器状态卡应显示 `Debian 11 · GCC 10.2` 与 `Debian 12 · GCC 12.2` 在线；
2. 在候选卡片上可设置每个环境的“延迟(秒)”（可选，用于观察慢项与并发）；
3. 点某张卡片的 **「▶ 试跑此源码（双端）」**，或点右上角 **「▶ 全部候选试跑（双端）」**；
4. 在“本轮试跑明细”矩阵中查看每个环境的编译状态、9 条样例逐条结果与失败原因，
   展开“编译与样例明细”可看完整 GCC 日志和程序输出；
5. 候选列出现 **「✓ 同一候选双端均通过 · 判定兼容」** 后，点
   **「⬇ 下载验证通过源码包」** 取得 `gw-inspect-<候选>-verified-<轮次>.tar.gz`；
   未双端通过的候选显示锁定按钮，接口直接访问也返回 `409 ROUND_NOT_VERIFIED`；
6. 用轮次下拉查看历史轮次；每次发起试跑都是独立新轮，新轮下载按钮默认锁定，
   必须等新轮自身双端跑完。

停止：`docker compose down`（加 `-v` 不影响，状态默认存内存，见“限制”）。

> 2026 年 Debian 11 已进入归档：`worker/Dockerfile` 内置兜底逻辑——
> 若默认 apt 源更新失败，自动切换 `archive.debian.org` 并关闭 Release 有效期校验。

## 不使用 Docker 的本机演示/自测

本交付仓库在一个没有 Docker CLI/套接字的 Debian 12 沙箱中完成了全部自测，
因此提供两条本机路径：

```bash
# 一次性自测：语法检查 + pytest API 测试 + 宿主 GCC12 矩阵
# + 若存在真实 Debian11 GCC10 工具链则额外跑 Debian11 矩阵
bash scripts/selfcheck.sh

# 完整端到端：启动真实 uvicorn + 两个真实 agent 进程（HTTP 全链路，26 项断言）
.venv/bin/python scripts/e2e_smoke.py        # 依赖见 web/requirements.txt + pytest/httpx

# 交互式本地演示（网页 + 两个工作器，Ctrl-C 停止）
bash scripts/run_local_demo.sh 8000
```

可选：在本机解包一套**真实的 Debian 11 bullseye GCC 10.2 + glibc 2.31** 工具链前缀
（无需 root/Docker，只下载 deb 并用 `dpkg-deb -x` 解包）：

```bash
python3 scripts/fetch_deb11_toolchain.py
# 生成 /tmp/gsb-dl/deb11-root/deb11-gcc 包装器；e2e_smoke.py / run_local_demo.sh
# / selfcheck.sh 会自动发现并让 debian11 工作器使用它
```

实测结果与证据见 **[`docs/SELFTEST.md`](docs/SELFTEST.md)**。

## 目录结构

```
docker-compose.yml            # web + worker-deb11 + worker-deb12
.dockerignore / .gitignore
web/
  Dockerfile                  # python:3.11-slim + FastAPI/uvicorn
  requirements.txt
  app/
    main.py                   # FastAPI 路由：页面/候选/轮次/下载/工作器 API
    store.py                  # 线程安全内存状态、轮次与任务编排、双端判定、轮次隔离门禁
    artifacts.py               # 双端通过后生成自包含验证源码包 tar.gz
    schemas.py                # 请求模型
    static/                   # index.html + app.js + style.css（原生 JS，无 CDN 依赖）
  tests/test_api.py           # 7 个 TestClient 用例（门禁/轮次隔离/延迟/串轮防护）
worker/
  Dockerfile                  # ARG BASE_IMAGE=debian:11|debian:12，装 gcc/libc6-dev/python3
  agent.py                    # 工作器代理：注册/心跳/认领/开工/回传（纯标准库，Py3.9+）
  runner.py                   # 编译 + 逐样例运行 + 判定引擎（agent 与本地 CLI 共用）
candidates/
  samples.json                # 三候选共用的 9 条巡检样例（输入 + 期望）
  gw-inspect-v1-stable/       # 候选1：稳定 C11，预期双端 9/9 通过（放行下载）
  gw-inspect-v2-pidfd/        # 候选2：使用 glibc≥2.36 的 pidfd_open，Debian11 编译失败
  gw-inspect-v3-boundary-bug/ # 候选3：磁盘 90% 边界判断 bug，两侧样例均失败
scripts/
  fetch_deb11_toolchain.py     # 本机真实 Debian11 GCC10 工具链解包辅助
  selfcheck.sh                 # 交付前一键自测
  e2e_smoke.py                 # 真实进程全链路 E2E（26 项断言，产出 docs/e2e-report.json）
  run_local_demo.sh            # 无 Docker 本地起整套演示
docs/SELFTEST.md               # 实现说明、实测记录与未完成项
```

## 候选与样例协议

每个候选是**单文件 C 程序** `gw_inspect.c`，协议 `gw-inspect/1`：

- 样例输入经 stdin 传入，每行 `key=value`（`#` 注释、空行忽略）：
  `node / cpu_pct / mem_pct / disk_pct / temp_c / agent_running`；
- 输出逐项 `CHECK <key> <值> <OK|WARN|FAIL> ...` 与
  `SUMMARY ... ok=.. warn=.. fail=.. VERDICT=PASS|FAIL`；
- 退出码：`0` 无 FAIL（WARN 不阻断）、`1` 存在 FAIL/代理未运行/指标缺失、
  `2` 输入格式错误（原因写 stderr）。

共用样例集 `candidates/samples.json` 共 9 条：健康、磁盘 WARN(92)、
**磁盘恰好 90 边界**、磁盘临界(97.5)、温度临界(86.2)、内存 85 边界、
代理停机、缺温度指标、非数值输入。

三份候选的设计与实测结论（详见 SELFTEST）：

| 候选 | Debian 11 GCC 10 / glibc 2.31 | Debian 12 GCC 12 / glibc 2.36 | 本轮判定 | 下载 |
|---|---|---|---|---|
| `gw-inspect-v1-stable` v1.0.0 | 编译零警告，9/9 通过 | 编译零警告，9/9 通过 | **兼容** | ✅ 放行 |
| `gw-inspect-v2-pidfd` v2.1.0 | `fatal error: sys/pidfd.h: No such file or directory` | 9/9 通过，输出 `FEATURE pidfd_open=ok` | 不兼容（单侧失败） | 🔒 锁定 |
| `gw-inspect-v3-boundary-bug` v0.9.3 | 编译通过，8/9（`disk-boundary` 失败） | 同左 | 不兼容（候选自身缺陷） | 🔒 锁定 |

## HTTP 接口概要

值班员：

- `GET /` 网页；`GET /api/health`；`GET /api/state` 全量快照（候选/工作器/轮次/当前轮明细）
- `GET /api/candidates`、`GET /api/candidates/{id}/source`
- `POST /api/rounds` `{"candidate_ids":[...], "delays":{cid:{"debian11":s,"debian12":s}}}`
- `GET /api/rounds`、`GET /api/rounds/{rid}`
- `PATCH /api/jobs/{jid}/delay` `{"delay_seconds":n}`（仅排队中可改，0–120s）
- `GET /api/rounds/{rid}/candidates/{cid}/download`（门禁；未通过返回 409）

工作器（`worker/agent.py` 调用）：

- `POST /api/worker/register`、`POST /api/worker/heartbeat`
- `POST /api/worker/claim` `{"profile":"debian11|debian12","worker_id":...}` → 任务载荷或 `{job:null}`
- `POST /api/worker/start`、`POST /api/worker/result`（完整编译/样例结构化结果）

## 轮次与放行语义

- 每次 `POST /api/rounds` 生成唯一 `R-<时间>-<随机>` 轮次，并为
  `候选 × {debian11,debian12}` 各建一个 Job；任务载荷在创建时固化源码内容与 SHA256；
- 工作器结果必须带匹配的 `round_id/profile/job_id`，串轮结果返回 409 拒绝入库；
- 候选结论只由**该轮两个 Job** 计算：两 Job 终态且 `ok=true` → `compatible`；
  任一失败 → `incompatible` 并汇总失败原因；未终态 → `running`；
- 下载端点只认 URL 中的 `round_id`：旧轮通过、其它候选通过都不能让新轮/未通过候选放行；
- 工作器认领有租约超时（240s，重试 3 次）与 FIFO 队列；工作器 45s 无心跳判定离线。

## 已知限制 / 未完成项

1. 状态保存在 FastAPI 进程内存（线程安全），`web` 重启后轮次历史清空；
   Compose 中 `web` 无重启时不影响演示。如需持久化可加卷 + JSON/SQLite（接口已隔离在 `store.py`）。
2. 本交付沙箱**没有 Docker 守护进程/套接字**，因此未能在本机实际执行
   `docker compose up --build`；Compose 文件与两个 Dockerfile 已做 YAML/语法/逻辑核对，
   并在本机用“真实 Debian 11 GCC10 工具链前缀 + 真实 agent/uvicorn 进程”
   走通了与容器内完全相同的 `runner.py` 执行链路（见 SELFTEST 的环境说明）。
   在有 Docker 的环境首次 `up --build` 是交付后应做的最后一次确认。
3. 工作器目前每容器单并发、轮询间隔 2s（可由 `POLL_INTERVAL` 调）；
   大规模候选/多网关场景可横向加同 profile worker（认领队列天然支持）。
4. 下载包内附带的 `run_samples.py` 用于网关上复验样例；平台本身只交付源码验证包，
   不直接分发各环境二进制（网关现场按 README `make` 编译，符合“两边各用 GCC 编译”的要求）。

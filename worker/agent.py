#!/usr/bin/env python3
"""
agent.py — Debian 工作器代理（运行在 debian:11 / debian:12 容器内）。

职责：
  - 启动时向 FastAPI 网页注册本工作器（profile=debian11|debian12、OS、GCC 版本）；
  - 周期性心跳，供网页显示工作器在线状态、GCC 版本与试跑盘实际可用空间；
  - 按自己的 profile 轮询认领试跑任务；
  - 调用同目录 runner.execute_trial() 用本机 GCC 编译内置 C 候选并跑巡检样例；
  - 把结构化结果（编译日志、逐样例状态、失败原因）回传网页；
  - 磁盘余量门槛：余量低于门槛或读数不可用时本机自行暂停接单（网页侧同样兜底），
    未认领的试跑继续排队、尝试次数保持原值；余量恢复到门槛以上自动恢复；
  - 回收：随时接受网页下发的回收命令（含试跑期间），只清理本机已不再使用的
    试跑目录；仍在试跑中的目录即使租约过期也保留，并在回收报告中列明。

仅依赖 Python 标准库；Debian 11 自带 Python 3.9 即可运行。
环境变量:
  WEB_BASE_URL   网页地址，默认 http://web:8000
  PROFILE        debian11 或 debian12（必填语义，默认 debian12）
  WORKER_ID      工作器唯一标识（默认 <profile>-<hostname>）
  CC             编译器（默认 gcc；本地自测可指向 Debian11 包装器）
  POLL_INTERVAL  空闲轮询秒数（默认 2）
  WORK_ROOT      编译工作目录（默认 /tmp/gsb-runs）
  MIN_FREE_BYTES 本机默认磁盘余量门槛（字节，默认 64 MiB）；网页可逐工作器覆盖
  GSB_DISK_FAULTS 设为 1 时启用演示用磁盘故障注入控制文件（见 diskspace.py）
"""
from __future__ import annotations

import json
import os
import platform
import socket
import sys
import threading
import time
import traceback
import urllib.error
import urllib.request
from typing import Any, Dict, Optional, Set

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import diskspace  # noqa: E402
import runner  # noqa: E402

WEB_BASE_URL = os.environ.get("WEB_BASE_URL", "http://web:8000").rstrip("/")
PROFILE = os.environ.get("PROFILE", "debian12").strip()
WORKER_ID = os.environ.get("WORKER_ID", f"{PROFILE}-{socket.gethostname()}").strip()
CC = os.environ.get("CC", "gcc").strip() or "gcc"
POLL_INTERVAL = float(os.environ.get("POLL_INTERVAL", "2"))
WORK_ROOT = os.environ.get("WORK_ROOT", "/tmp/gsb-runs")
# 本机兜底门槛；正常情况下以网页为每个工作器设置的门槛（心跳/认领响应下发）为准
DEFAULT_MIN_FREE_BYTES = int(os.environ.get("MIN_FREE_BYTES", str(64 * 1024 * 1024)))
HTTP_TIMEOUT = 30
HEARTBEAT_INTERVAL = 15.0


def log(msg: str) -> None:
    print(f"[agent {WORKER_ID}] {time.strftime('%H:%M:%S')} {msg}", flush=True)


def http_request(method: str, path: str, payload: Optional[Dict[str, Any]] = None,
                 retries: int = 5) -> Optional[Dict[str, Any]]:
    url = WEB_BASE_URL + path
    data = None
    headers = {"Accept": "application/json"}
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json; charset=utf-8"
    last_exc = None
    for attempt in range(1, retries + 1):
        try:
            req = urllib.request.Request(url, data=data, headers=headers, method=method)
            with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT) as resp:
                body = resp.read().decode("utf-8")
                if not body:
                    return {}
                return json.loads(body)
        except (urllib.error.URLError, urllib.error.HTTPError, OSError, json.JSONDecodeError) as exc:
            last_exc = exc
            # HTTP 4xx（除 408/429/5xx）重试无意义
            if isinstance(exc, urllib.error.HTTPError) and exc.code not in (408, 429, 500, 502, 503, 504):
                log(f"HTTP {method} {path} 被拒绝: {exc.code} {exc.reason}")
                return None
            wait = min(2 ** attempt, 15)
            log(f"HTTP {method} {path} 失败(第{attempt}次): {exc}；{wait}s 后重试")
            time.sleep(wait)
    log(f"HTTP {method} {path} 最终失败: {last_exc}")
    return None


def os_release_info() -> Dict[str, str]:
    info = {"pretty_name": platform.platform(), "os_id": "", "version_id": "", "codename": ""}
    try:
        with open("/etc/os-release", "r", encoding="utf-8") as fh:
            for line in fh:
                if "=" not in line:
                    continue
                k, v = line.strip().split("=", 1)
                v = v.strip('"')
                if k == "PRETTY_NAME":
                    info["pretty_name"] = v
                elif k == "ID":
                    info["os_id"] = v
                elif k == "VERSION_ID":
                    info["version_id"] = v
                elif k == "VERSION_CODENAME":
                    info["codename"] = v
    except OSError:
        pass
    info["python"] = platform.python_version()
    info["machine"] = platform.machine()
    return info


def worker_info() -> Dict[str, Any]:
    return {
        "worker_id": WORKER_ID,
        "profile": PROFILE,
        "cc": CC,
        "gcc": runner.gcc_info(CC),
        "os": os_release_info(),
        "work_root": WORK_ROOT,
        "started_at": runner.now_iso(),
    }


# ---------------- 磁盘余量门槛与回收（线程安全） ----------------

class DiskController:
    """集中管理磁盘探测、门槛、暂停原因与回收状态。"""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self.min_free_bytes = DEFAULT_MIN_FREE_BYTES
        self.min_free_source = "worker-default"     # worker-default | web-config
        # 正在本机执行的试跑 job_id：回收时这些目录一律保留
        self.active_job_ids: Set[str] = set()
        self.reclaim_running = False
        self.last_reclaim: Optional[Dict[str, Any]] = None
        self.last_disk: Optional[Dict[str, Any]] = None
        self.last_paused = False
        self.last_reason = ""

    def update_threshold(self, value: Any) -> None:
        try:
            v = int(value)
        except (TypeError, ValueError):
            return
        if v < 0:
            return
        with self._lock:
            if v != self.min_free_bytes or self.min_free_source != "web-config":
                self.min_free_bytes = v
                self.min_free_source = "web-config"
                log(f"采用网页下发的磁盘余量门槛: {v} B（{v / 1024 / 1024:.1f} MiB）")

    def measure(self) -> Dict[str, Any]:
        disk = diskspace.measure_disk(WORK_ROOT)
        with self._lock:
            self.last_disk = disk
        return disk

    def gate_state(self, disk: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """返回本机视角的接单门禁状态。"""
        disk = disk or self.measure()
        with self._lock:
            threshold = self.min_free_bytes
        if not disk.get("readable"):
            return {
                "paused": True,
                "reason": "disk-unreadable",
                "reason_text": f"试跑盘余量读不到：{disk.get('error') or 'statvfs 失败'}",
            }
        free = int(disk.get("free_bytes", 0))
        if free < threshold:
            return {
                "paused": True,
                "reason": "below-threshold",
                "reason_text": (f"可用余量 {free} B 低于门槛 {threshold} B"
                                f"（差 {threshold - free} B）"),
            }
        return {
            "paused": False,
            "reason": "ok",
            "reason_text": f"可用余量 {free} B ≥ 门槛 {threshold} B，允许接单",
        }

    def mark_active(self, job_id: str) -> None:
        with self._lock:
            self.active_job_ids.add(job_id)

    def mark_inactive(self, job_id: str) -> None:
        with self._lock:
            self.active_job_ids.discard(job_id)

    def handle_command(self, cmd: Optional[Dict[str, Any]]) -> None:
        """处理网页在心跳/认领响应里下发的命令（门槛更新/回收）。"""
        if not cmd:
            return
        if "min_free_bytes" in cmd and cmd.get("threshold_source") == "web-config":
            # 只有值班员在网页显式配置的门槛才覆盖本机默认；普通回显不改来源
            self.update_threshold(cmd.get("min_free_bytes"))
        rec = cmd.get("reclaim")
        if rec and rec.get("reclaim_id"):
            self.start_reclaim(rec["reclaim_id"], rec.get("reason", "operator-reclaim"))

    def start_reclaim(self, reclaim_id: str, reason: str) -> None:
        with self._lock:
            # 去重：同一条回收命令不重复执行；回收进行中则忽略新请求（网页侧可再发起）
            if self.reclaim_running:
                log(f"回收 {reclaim_id} 到达时上一轮回收仍在进行，本次忽略（可稍后重新发起）")
                return
            if self.last_reclaim and self.last_reclaim.get("reclaim_id") == reclaim_id:
                return
            self.reclaim_running = True
        # 守护线程：试跑期间也能回收（只清理非在用目录），不阻塞主认领循环。
        # 注意：不在此时快照 active 集合——回收执行时刻才读取实时在用清单，
        # 避免“命令下发后新认领的试跑”被误清理。
        t = threading.Thread(target=self._run_reclaim,
                             args=(reclaim_id, reason),
                             name=f"reclaim-{reclaim_id}", daemon=True)
        t.start()

    def _run_reclaim(self, reclaim_id: str, reason: str) -> None:
        with self._lock:
            active = set(self.active_job_ids)

        def is_active_now(name: str) -> bool:
            with self._lock:
                return name in self.active_job_ids

        log(f"开始回收 {reclaim_id}（原因={reason}，保留在用目录 {sorted(active)}）")
        try:
            report = diskspace.reclaim_workdir(
                WORK_ROOT, active, reason=reason, is_active=is_active_now)
            report["reclaim_id"] = reclaim_id
            report["worker_id"] = WORKER_ID
            with self._lock:
                self.last_reclaim = report
            log(f"回收 {reclaim_id} 完成：{diskspace.summarize_reclaim(report)}")
            # 回传回收结果（失败也只告警，网页可从心跳拿到最近一次报告）
            resp = http_request("POST", "/api/worker/reclaim-result", report, retries=6)
            if resp is None:
                log(f"警告: 回收 {reclaim_id} 结果回传失败，将随下次心跳补报")
        except Exception as exc:  # noqa: BLE001
            traceback.print_exc()
            with self._lock:
                self.last_reclaim = {
                    "reclaim_id": reclaim_id,
                    "worker_id": WORKER_ID,
                    "errors": [f"回收线程异常: {exc}"],
                    "reclaimed_count": 0,
                    "reclaimed_bytes": 0,
                    "kept_active_count": 0,
                    "kept_active_bytes": 0,
                    "items": [],
                    "finished_at": runner.now_iso(),
                }
        finally:
            with self._lock:
                self.reclaim_running = False

    def heartbeat_payload(self, info: Dict[str, Any]) -> Dict[str, Any]:
        disk = self.measure()
        gate = self.gate_state(disk)
        with self._lock:
            self.last_paused = gate["paused"]
            self.last_reason = gate["reason_text"]
            payload = dict(info)
            payload.update({
                "disk": disk,
                "min_free_bytes": self.min_free_bytes,
                "min_free_source": self.min_free_source,
                "accepting_jobs": not gate["paused"],
                "pause_reason": gate["reason"],
                "pause_reason_text": gate["reason_text"],
                "active_job_ids": sorted(self.active_job_ids),
                "reclaim_running": self.reclaim_running,
                "last_reclaim": self.last_reclaim,
            })
            return payload


CONTROLLER = DiskController()
COMMAND_POLL_INTERVAL = 1.0


def command_poller(info: Dict[str, Any]) -> None:
    """独立守护线程：即使主循环正在执行长试跑，也能及时拉到回收/门槛命令。"""
    while True:
        try:
            disk = CONTROLLER.measure()
            resp = http_request("POST", "/api/worker/commands", {
                "worker_id": WORKER_ID,
                "profile": PROFILE,
                "disk": disk,
                "min_free_bytes": CONTROLLER.min_free_bytes,
                "accepting_jobs": not CONTROLLER.gate_state(disk)["paused"],
            }, retries=2)
            if resp:
                CONTROLLER.handle_command(resp.get("command"))
        except Exception as exc:  # noqa: BLE001
            log(f"命令轮询异常: {exc}")
        time.sleep(COMMAND_POLL_INTERVAL)


def send_heartbeat(info: Dict[str, Any]) -> None:
    payload = CONTROLLER.heartbeat_payload(info)
    resp = http_request("POST", "/api/worker/heartbeat", payload, retries=2)
    if resp:
        CONTROLLER.handle_command(resp.get("command"))


def handle_job(job: Dict[str, Any], info: Dict[str, Any]) -> None:
    job_id = job.get("job_id", "?")
    cid = (job.get("candidate") or {}).get("id", "?")
    # 工作器自身的 CC 环境变量决定本机实际编译器（Compose 两个容器里都是 gcc，
    # 分别解析为 Debian 11 GCC10 / Debian 12 GCC12；本地自测可指向
    # 解包的 Debian11 GCC10 包装器）。任务载荷里的 cc 仅为清单默认值。
    if isinstance(job.get("candidate"), dict):
        job["candidate"]["cc"] = CC
    log(f"认领任务 {job_id} candidate={cid} profile={PROFILE} cc={CC} "
        f"delay={job.get('delay_seconds', 0)}s")
    http_request("POST", "/api/worker/start",
                 {"job_id": job_id, "worker_id": WORKER_ID}, retries=3)
    CONTROLLER.mark_active(job_id)
    # 立即心跳：把“本机在用试跑”秒级同步到网页，确保此时发起的回收会保留该目录
    send_heartbeat(info)
    try:
        result = runner.execute_trial(job, work_root=WORK_ROOT)
    except Exception as exc:  # noqa: BLE001 — 任何执行异常都要回传为失败结果
        traceback.print_exc()
        result = {
            "job_id": job_id,
            "round_id": job.get("round_id", ""),
            "candidate_id": cid,
            "candidate_name": (job.get("candidate") or {}).get("name", ""),
            "profile": PROFILE,
            "worker_id": WORKER_ID,
            "ok": False,
            "started_at": runner.now_iso(),
            "finished_at": runner.now_iso(),
            "duration_ms": 0,
            "delay_seconds": job.get("delay_seconds", 0),
            "delay_applied_ms": 0,
            "delay_note": "",
            "gcc": info.get("gcc", {}),
            "compile": {"ok": False, "rc": -1, "stdout": "", "stderr": f"agent 执行异常: {exc}"},
            "samples": [],
            "counts": {"total": 0, "passed": 0, "failed": 0, "skipped": 0},
            "failure_reasons": [f"[{PROFILE}] 工作器执行异常: {exc}"],
        }
    finally:
        CONTROLLER.mark_inactive(job_id)
    result["worker_id"] = WORKER_ID
    # 附带工作器原生 OS 信息（容器内即 Debian 11/12 镜像本身；
    # 本地用外部 GCC 包装器代跑时，OS 仍为 agent 进程所在系统，GCC 以结果为准）
    result["os"] = info.get("os", {})
    ok = result.get("ok")
    log(f"任务 {job_id} 完成 ok={ok} "
        f"samples={result.get('counts')} 耗时={result.get('duration_ms')}ms")
    resp = http_request("POST", "/api/worker/result", result, retries=8)
    if resp is None:
        log(f"警告: 任务 {job_id} 结果回传失败，将依赖网页侧租约超时处理（结果仅在本容器日志中）")
        log("结果摘要: " + json.dumps(result.get("failure_reasons", []), ensure_ascii=False))


def main() -> int:
    log(f"启动 agent web={WEB_BASE_URL} profile={PROFILE} worker_id={WORKER_ID} cc={CC}")
    if PROFILE not in ("debian11", "debian12"):
        log(f"警告: PROFILE={PROFILE} 不是标准 debian11/debian12，网页仍会按该 profile 展示")

    info = worker_info()
    log(f"环境: {info['os'].get('pretty_name')} | {info['gcc'].get('version')} | python {info['os'].get('python')}")
    os.makedirs(WORK_ROOT, exist_ok=True)
    first_disk = CONTROLLER.measure()
    log(f"试跑盘: {WORK_ROOT} 可读={first_disk.get('readable')} "
        f"总量={first_disk.get('total_bytes')} B 可用={first_disk.get('free_bytes')} B "
        f"门槛={CONTROLLER.min_free_bytes} B")

    # 注册（带重试，等网页起来）
    while True:
        resp = http_request("POST", "/api/worker/register",
                            CONTROLLER.heartbeat_payload(info), retries=3)
        if resp is not None:
            CONTROLLER.handle_command(resp.get("command"))
            log("已注册到网页")
            break
        log("网页尚未就绪，3s 后重试注册…")
        time.sleep(3)

    # 命令轮询线程：试跑期间也能秒级收到回收/门槛命令
    threading.Thread(target=command_poller, args=(info,),
                     name="command-poller", daemon=True).start()

    last_hb = 0.0
    while True:
        try:
            now = time.monotonic()
            if now - last_hb >= HEARTBEAT_INTERVAL:
                send_heartbeat(info)
                last_hb = now

            # 本机自门禁：余量不足/读不到时不发起认领，任务继续排队、attempts 不增加
            disk = CONTROLLER.measure()
            gate = CONTROLLER.gate_state(disk)
            if gate["paused"]:
                if not CONTROLLER.last_paused or CONTROLLER.last_reason != gate["reason_text"]:
                    log(f"暂停接单：{gate['reason_text']}（未认领试跑继续排队，尝试次数不变）")
                CONTROLLER.last_paused = True
                CONTROLLER.last_reason = gate["reason_text"]
                time.sleep(POLL_INTERVAL)
                continue
            if CONTROLLER.last_paused:
                log(f"恢复接单：{gate['reason_text']}")
            CONTROLLER.last_paused = False
            CONTROLLER.last_reason = gate["reason_text"]

            claimed = http_request("POST", "/api/worker/claim",
                                   {"profile": PROFILE, "worker_id": WORKER_ID,
                                    "disk": disk,
                                    "min_free_bytes": CONTROLLER.min_free_bytes,
                                    "accepting_jobs": True}, retries=3)
            if claimed is None:
                time.sleep(POLL_INTERVAL)
                continue
            # 网页侧同样可能下发命令（门槛更新/回收）
            CONTROLLER.handle_command(claimed.get("command"))
            if claimed.get("paused"):
                # 网页兜底拦截：本机尚未感知门槛时由服务端拒绝派发，同样不计尝试次数
                log(f"网页指示暂停接单：{claimed.get('pause_reason_text', '')}")
                time.sleep(POLL_INTERVAL)
                continue
            if claimed.get("job"):
                handle_job(claimed["job"], info)
                # 完成后立即心跳刷新 worker 状态（含回收后新余量）
                send_heartbeat(info)
                last_hb = time.monotonic()
            else:
                time.sleep(POLL_INTERVAL)
        except KeyboardInterrupt:
            log("收到中断，退出")
            return 0
        except Exception as exc:  # noqa: BLE001
            log(f"主循环异常: {exc}；{POLL_INTERVAL}s 后继续")
            traceback.print_exc()
            time.sleep(POLL_INTERVAL)


if __name__ == "__main__":
    raise SystemExit(main())

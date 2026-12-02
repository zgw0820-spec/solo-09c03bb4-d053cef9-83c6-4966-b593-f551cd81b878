#!/usr/bin/env python3
"""
agent.py — Debian 工作器代理（运行在 debian:11 / debian:12 容器内）。

职责：
  - 启动时向 FastAPI 网页注册本工作器（profile=debian11|debian12、OS、GCC 版本）；
  - 周期性心跳，供网页显示工作器在线状态与 GCC 版本；
  - 按自己的 profile 轮询认领试跑任务；
  - 调用同目录 runner.execute_trial() 用本机 GCC 编译内置 C 候选并跑巡检样例；
  - 把结构化结果（编译日志、逐样例状态、失败原因）回传网页。

仅依赖 Python 标准库；Debian 11 自带 Python 3.9 即可运行。
环境变量:
  WEB_BASE_URL   网页地址，默认 http://web:8000
  PROFILE        debian11 或 debian12（必填语义，默认 debian12）
  WORKER_ID      工作器唯一标识（默认 <profile>-<hostname>）
  CC             编译器（默认 gcc；本地自测可指向 Debian11 包装器）
  POLL_INTERVAL  空闲轮询秒数（默认 2）
  WORK_ROOT      编译工作目录（默认 /tmp/gsb-runs）
"""
from __future__ import annotations

import json
import os
import platform
import socket
import sys
import time
import traceback
import urllib.error
import urllib.request
from typing import Any, Dict, Optional

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import runner  # noqa: E402

WEB_BASE_URL = os.environ.get("WEB_BASE_URL", "http://web:8000").rstrip("/")
PROFILE = os.environ.get("PROFILE", "debian12").strip()
WORKER_ID = os.environ.get("WORKER_ID", f"{PROFILE}-{socket.gethostname()}").strip()
CC = os.environ.get("CC", "gcc").strip() or "gcc"
POLL_INTERVAL = float(os.environ.get("POLL_INTERVAL", "2"))
WORK_ROOT = os.environ.get("WORK_ROOT", "/tmp/gsb-runs")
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
        "started_at": runner.now_iso(),
    }


def send_heartbeat(info: Dict[str, Any]) -> None:
    http_request("POST", "/api/worker/heartbeat", info, retries=2)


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

    # 注册（带重试，等网页起来）
    while True:
        resp = http_request("POST", "/api/worker/register", info, retries=3)
        if resp is not None:
            log("已注册到网页")
            break
        log("网页尚未就绪，3s 后重试注册…")
        time.sleep(3)

    last_hb = 0.0
    while True:
        try:
            now = time.monotonic()
            if now - last_hb >= HEARTBEAT_INTERVAL:
                send_heartbeat(info)
                last_hb = now

            claimed = http_request("POST", "/api/worker/claim",
                                   {"profile": PROFILE, "worker_id": WORKER_ID}, retries=3)
            if claimed and claimed.get("job"):
                handle_job(claimed["job"], info)
                # 完成后立即心跳刷新 worker 状态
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

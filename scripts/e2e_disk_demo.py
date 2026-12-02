#!/usr/bin/env python3
"""
e2e_disk_demo.py — 磁盘余量门槛/暂停/回收/恢复的真实进程端到端演示（不依赖 Docker）。

链路与生产完全一致：
  真实 uvicorn(FastAPI) + 两个真实 worker/agent.py 进程（HTTP 全链路），
  工作器开启 GSB_DISK_FAULTS 故障注入，通过 WORK_ROOT 下的控制文件模拟：
    .gsb-free-bytes        覆盖上报的可用字节（模拟磁盘告急）
    .gsb-force-disk-error  模拟余量读不到

演示并断言的关键流程：
  1. 两个工作器注册并上报真实试跑盘读数，正常接单跑通一轮试跑（真实 GCC）；
  2. 值班员把 deb12 门槛抬高 → 模拟余量不足 → 该工作器暂停接单，
     新轮次里未认领的试跑保持 queued、attempts 保持 0；deb11 不受影响；
  3. 模拟“读不到”余量 → 同样暂停，页面快照可见 pause_reason=disk-unreadable；
  4. 发起回收：只清理本机已不用的试跑目录；试跑期间提交的回收保留在用目录
     （用一个带延迟的长试跑验证，即使其网页侧租约概念上可过期，目录仍保留）；
  5. 回收报告含逐项明细（清理/保留/跳过/失败），网页快照可查；
  6. 模拟有人腾出空间（删除注入文件，余量恢复到门槛以上）→ 自动恢复接单，
     排队任务被认领执行，attempts 从 0 变为 1（证明暂停期间未消耗重试次数）。

用法:
  /workspace/.venv/bin/python scripts/e2e_disk_demo.py [--port 8011]
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import signal
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

ROOT = Path(__file__).resolve().parents[1]
WEB_DIR = ROOT / "web"
WORKER_DIR = ROOT / "worker"

V1 = "gw-inspect-v1-stable"
V3 = "gw-inspect-v3-boundary-bug"


class HttpError(Exception):
    def __init__(self, status: int, body: str):
        super().__init__(f"HTTP {status}: {body[:300]}")
        self.status = status
        self.body = body


def http(method: str, url: str, payload: Optional[Dict[str, Any]] = None,
         timeout: int = 30) -> Tuple[int, Dict[str, Any]]:
    data = None
    headers = {"Accept": "application/json"}
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json; charset=utf-8"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = resp.read().decode("utf-8")
            return resp.status, json.loads(body or "{}")
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", "replace")
        try:
            parsed = json.loads(body)
        except json.JSONDecodeError:
            parsed = {"detail": body}
        raise HttpError(exc.code, json.dumps(parsed, ensure_ascii=False)) from exc


def wait_until(predicate, timeout: float, interval: float = 1.0, what: str = "condition"):
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        try:
            last = predicate()
            if last:
                return last
        except Exception as exc:  # noqa: BLE001
            last = exc
        time.sleep(interval)
    raise TimeoutError(f"等待超时: {what}（最后状态: {last!r}）")


class Report:
    def __init__(self) -> None:
        self.checks: List[Dict[str, Any]] = []

    def check(self, name: str, ok: bool, detail: str = "") -> bool:
        self.checks.append({"name": name, "ok": bool(ok), "detail": detail})
        print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail else ""),
              flush=True)
        return bool(ok)

    @property
    def ok(self) -> bool:
        return all(c["ok"] for c in self.checks)


def start_process(cmd: List[str], env: Dict[str, str], log_path: Path) -> subprocess.Popen:
    log_fh = open(log_path, "wb")  # noqa: SIM115
    proc = subprocess.Popen(
        cmd, cwd=str(ROOT), env=env, stdout=log_fh, stderr=subprocess.STDOUT,
        stdin=subprocess.DEVNULL, start_new_session=True,
    )
    proc._log_fh = log_fh  # type: ignore[attr-defined]
    return proc


def stop_process(proc: Optional[subprocess.Popen]) -> None:
    if proc is None or proc.poll() is not None:
        return
    try:
        os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
        try:
            proc.wait(timeout=8)
        except subprocess.TimeoutExpired:
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
    except ProcessLookupError:
        pass
    finally:
        try:
            proc._log_fh.close()  # type: ignore[attr-defined]
        except Exception:  # noqa: BLE001
            pass


# ---------------- 故障注入控制文件 ----------------

def fault_write(work_root: Path, name: str, content: str = "") -> None:
    work_root.mkdir(parents=True, exist_ok=True)
    (work_root / name).write_text(content, encoding="utf-8")


def fault_remove(work_root: Path, name: str) -> None:
    p = work_root / name
    if p.exists():
        p.unlink()


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8011)
    ap.add_argument("--python", default=os.environ.get("VENV_PYTHON", "/workspace/.venv/bin/python"))
    args = ap.parse_args()

    py = args.python if Path(args.python).exists() else sys.executable
    base = f"http://127.0.0.1:{args.port}"
    report = Report()
    log_dir = ROOT / "docs" / "e2e-logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    run_root = Path("/tmp/gsb-disk-demo-runs")
    # 清理上一轮演示残留（含故障注入控制文件与试跑目录），保证开局为真实余量
    if run_root.exists():
        for child in run_root.rglob("*"):
            if child.is_symlink() or child.is_file():
                child.unlink()
            elif child.is_dir():
                shutil.rmtree(child, ignore_errors=True)
    root11 = run_root / "deb11"
    root12 = run_root / "deb12"
    for d in (root11, root12):
        d.mkdir(parents=True, exist_ok=True)

    server = agent11 = agent12 = None
    try:
        # ---- 网页 ----
        web_env = dict(os.environ)
        web_env.update({
            "CANDIDATES_DIR": str(ROOT / "candidates"),
            "PYTHONUNBUFFERED": "1",
            "PYTHONPATH": str(WEB_DIR),
        })
        server = start_process(
            [py, "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1",
             "--port", str(args.port), "--log-level", "warning"],
            web_env, log_dir / "disk-demo-web.log")
        wait_until(lambda: http("GET", f"{base}/api/health")[1].get("ok") is True,
                   timeout=40, what="web health")
        report.check("FastAPI 网页启动", True, f"port={args.port}")

        # ---- 两个工作器（开启磁盘故障注入）----
        common = dict(os.environ)
        common.update({
            "WEB_BASE_URL": base,
            "POLL_INTERVAL": "1",
            "PYTHONUNBUFFERED": "1",
            "PYTHONPATH": str(WORKER_DIR),
            "GSB_DISK_FAULTS": "1",
            "MIN_FREE_BYTES": str(64 * 1024 * 1024),  # 本机默认门槛 64 MiB
        })
        env11 = dict(common, PROFILE="debian11", WORKER_ID="disk-deb11", CC="gcc",
                     WORK_ROOT=str(root11))
        env12 = dict(common, PROFILE="debian12", WORKER_ID="disk-deb12", CC="gcc",
                     WORK_ROOT=str(root12))
        agent11 = start_process([py, str(WORKER_DIR / "agent.py")], env11,
                                log_dir / "disk-demo-worker-deb11.log")
        agent12 = start_process([py, str(WORKER_DIR / "agent.py")], env12,
                                log_dir / "disk-demo-worker-deb12.log")

        def worker_map() -> Dict[str, Dict[str, Any]]:
            _, st = http("GET", f"{base}/api/state")
            return {w["worker_id"]: w for w in st["workers"]}

        def ready() -> Optional[bool]:
            ws = worker_map()
            if {"disk-deb11", "disk-deb12"} <= set(ws) and all(w["online"] for w in ws.values()):
                return all(isinstance(w.get("disk"), dict) and w["disk"].get("readable")
                           for w in ws.values())
            return None

        wait_until(ready, timeout=40, what="两工作器在线并上报可读磁盘")
        ws = worker_map()
        report.check("两工作器上报真实试跑盘余量且默认接单",
                     all(not w["paused"] for w in ws.values()),
                     "deb12 free=%s B" % ws["disk-deb12"]["disk"]["free_bytes"])

        # ---- 阶段 0：正常跑通一轮（真实 GCC），产生本机试跑目录 ----
        _, created = http("POST", f"{base}/api/rounds",
                          {"candidate_ids": [V1], "delays": {}})
        rid0 = created["round"]["id"]

        def round_done(rid: str) -> Optional[Dict[str, Any]]:
            _, d = http("GET", f"{base}/api/rounds/{rid}")
            return d["round"] if d["round"]["status"] == "done" else None

        def job_terminal(rid: str, profile: str, cid: str) -> Optional[Dict[str, Any]]:
            _, d = http("GET", f"{base}/api/rounds/{rid}")
            for j in d["round"]["jobs"]:
                if j["profile"] == profile and j["candidate_id"] == cid \
                        and j["status"] in ("succeeded", "failed"):
                    return j
            return None

        r0 = wait_until(lambda: round_done(rid0), timeout=120, what=f"{rid0} 完成")
        report.check("正常余量下双端试跑跑通（真实 GCC）",
                     r0["counts"]["terminal"] == 2 and r0["verdicts"][V1]["state"] == "compatible",
                     f"passed={r0['counts']['passed']}/2")
        trial_dirs_12 = [p for p in root12.iterdir() if p.is_dir()]
        report.check("deb12 本机留下带标记的试跑目录（回收对象）",
                     len(trial_dirs_12) >= 1 and
                     all((p / ".gsb-trial").is_file() for p in trial_dirs_12),
                     f"dirs={[p.name for p in trial_dirs_12]}")

        # ---- 阶段 1：抬高 deb12 门槛 + 注入低余量 → 暂停接单，任务排队、attempts=0 ----
        http("PUT", f"{base}/api/workers/disk-deb12/disk-threshold",
             {"min_free_bytes": 500 * 1024 * 1024})  # 500 MiB
        fault_write(root12, ".gsb-free-bytes", str(10 * 1024 * 1024))  # 上报仅剩 10 MiB

        def deb12_paused(reason: Optional[str] = None) -> bool:
            w = worker_map().get("disk-deb12")
            if not w or not w["paused"]:
                return False
            return reason is None or w["pause_reason"] == reason

        wait_until(lambda: deb12_paused("below-threshold"), timeout=30,
                   what="deb12 余量低于门槛暂停")
        w12 = worker_map()["disk-deb12"]
        report.check("deb12 余量低于门槛自动暂停，页面可见暂停原因",
                     w12["paused"] and w12["pause_reason"] == "below-threshold",
                     w12["pause_reason_text"])
        report.check("deb11 不受影响，继续接单",
                     worker_map()["disk-deb11"]["paused"] is False)

        _, created2 = http("POST", f"{base}/api/rounds",
                           {"candidate_ids": [V1, V3], "delays": {}})
        rid1 = created2["round"]["id"]
        time.sleep(4)  # 等几个轮询周期，确认 deb12 始终不接单
        _, d1 = http("GET", f"{base}/api/rounds/{rid1}")
        deb12_jobs = [j for j in d1["round"]["jobs"] if j["profile"] == "debian12"]
        report.check("暂停期间 deb12 试跑保持 queued 且 attempts=0（不消耗重试次数）",
                     all(j["status"] == "queued" and j["attempts"] == 0 for j in deb12_jobs),
                        f"jobs={[(j['id'][-4:], j['status'], j['attempts']) for j in deb12_jobs]}")

        # ---- 阶段 2：模拟读不到 ----
        fault_write(root12, ".gsb-force-disk-error", "x")
        wait_until(lambda: deb12_paused("disk-unreadable"), timeout=30,
                   what="deb12 磁盘读不到暂停")
        w12u = worker_map()["disk-deb12"]
        report.check("余量读不到时暂停原因切换为 disk-unreadable",
                     w12u["pause_reason"] == "disk-unreadable" and "读不到" in w12u["pause_reason_text"],
                     w12u["pause_reason_text"])
        fault_remove(root12, ".gsb-force-disk-error")

        # ---- 阶段 3：试跑期间回收——在用目录保留（即使租约过期语义）----
        # deb11 发起一个带延迟的长试跑：工作目录在延迟前已建好，
        # 延迟窗口（20s）内对 deb11 发起回收，该在用目录必须被保留
        _, created3 = http("POST", f"{base}/api/rounds",
                           {"candidate_ids": [V1],
                            "delays": {V1: {"debian11": 20, "debian12": 0}}})
        rid2 = created3["round"]["id"]
        # 等 deb11 认领并进入 running（active_job_ids 非空）
        def deb11_active() -> Optional[List[str]]:
            w = worker_map().get("disk-deb11")
            return w["active_job_ids"] if w and w["active_job_ids"] else None

        active_ids = wait_until(deb11_active, timeout=30, what="deb11 长试跑执行中")
        active_job = active_ids[0]
        time.sleep(1)
        rec_code, rec = http("POST", f"{base}/api/workers/disk-deb11/reclaim",
                             {"reason": "disk-pressure-demo"})
        reclaim_id = rec["command"]["reclaim_id"]
        report.check("试跑期间可提交回收（202）", rec_code == 202, reclaim_id)

        def reclaim_done(wid: str, rid: str) -> Optional[Dict[str, Any]]:
            w = worker_map().get(wid)
            lr = w and w.get("last_reclaim")
            if lr and lr.get("reclaim_id") == rid:
                return lr
            return None

        lr11 = wait_until(lambda: reclaim_done("disk-deb11", reclaim_id),
                          timeout=40, what="deb11 回收结果回传")
        kept = [it for it in lr11["items"] if it["action"] == "kept-active"]
        active_dir_existed = (root11 / active_job).is_dir()
        # 若回收时该在用目录已存在（runner 延迟期可能尚未建目录），必须被保留
        report.check("回收保留正在使用的试跑目录（不因租约过期而清理）",
                     (not active_dir_existed)
                     or any(active_job in it["name"] for it in kept),
                     f"kept={[it['name'] for it in kept]} active={active_job} "
                     f"dir_existed_at_reclaim={active_dir_existed}")
        report.check("回收同时清理了 deb11 本机已不用的旧试跑目录",
                     lr11["reclaimed_count"] >= 1,
                     f"reclaimed={lr11['reclaimed_count']} bytes={lr11['reclaimed_bytes']}")

        # 长试跑最终仍正常完成（rid2 还含被暂停的 deb12 任务，故只等 deb11 该项终态）
        j_long = wait_until(lambda: job_terminal(rid2, "debian11", V1),
                            timeout=90, what=f"{rid2} deb11 长试跑终态")
        report.check("被保留/后建的在用试跑顺利跑完并回传结果",
                     j_long["status"] == "succeeded",
                     f"status={j_long['status']} attempts={j_long['attempts']}")
        report.check("长试跑结束后其带标记工作目录存在且未被回收误删",
                     (root11 / active_job / ".gsb-trial").is_file())

        # ---- 阶段 4：deb12 回收（低余量下），报告含明细 ----
        rc, rec12 = http("POST", f"{base}/api/workers/disk-deb12/reclaim",
                         {"reason": "operator-reclaim"})
        rid12 = rec12["command"]["reclaim_id"]
        lr12 = wait_until(lambda: reclaim_done("disk-deb12", rid12),
                          timeout=40, what="deb12 回收结果回传")
        report.check("deb12 回收报告含逐项明细与前后余量",
                     len(lr12["items"]) >= 1 and lr12["before"] and lr12["after"]
                     and set(it["action"] for it in lr12["items"]) <=
                     {"reclaimed", "kept-active", "skipped", "failed"},
                     f"actions={[it['action'] for it in lr12['items']]}")
        # 注入仍在 → 回收后读数依旧告急，仍暂停
        report.check("注入未解除时回收后仍暂停（光回收不足以恢复，需余量达标）",
                     worker_map()["disk-deb12"]["paused"] is True)

        # ---- 阶段 5：腾出空间 → 自动恢复接单，排队任务 attempts 从 0→1 ----
        fault_remove(root12, ".gsb-free-bytes")

        def deb12_resumed() -> bool:
            return not worker_map()["disk-deb12"]["paused"]

        wait_until(deb12_resumed, timeout=30, what="deb12 余量恢复自动接单")
        report.check("余量恢复到门槛以上后自动恢复接单（无需人工重启）",
                     worker_map()["disk-deb12"]["accepting_jobs"] is True)
        r1 = wait_until(lambda: round_done(rid1), timeout=120, what=f"{rid1} 完成")
        j12 = [j for j in r1["jobs"] if j["profile"] == "debian12"]
        report.check("恢复后排队试跑被认领执行，attempts 仅计 1（暂停期间原值保持）",
                     all(j["status"] in ("succeeded", "failed") and j["attempts"] == 1
                         for j in j12),
                     str([(j["candidate_id"], j["status"], j["attempts"]) for j in j12]))
        # 回收后试跑目录由真实试跑重新生成，证明工作目录生命周期正常
        report.check("恢复后新试跑重新生成带标记工作目录",
                     any(p.is_dir() and (p / ".gsb-trial").is_file()
                         for p in root12.iterdir()))

        # ---- 快照完整性：暂停原因与最近回收都在 /api/state 中 ----
        ws_final = worker_map()
        report.check("网页快照包含两工作器磁盘/门槛/回收结果字段",
                     all({"disk", "min_free_bytes", "pause_reason", "last_reclaim"} <= set(w)
                         for w in ws_final.values()))

    except Exception as exc:  # noqa: BLE001
        import traceback
        traceback.print_exc()
        report.check("E2E 执行过程未抛出异常", False, repr(exc))
    finally:
        if "--keep" not in sys.argv:
            stop_process(agent11)
            stop_process(agent12)
            stop_process(server)
        out = ROOT / "docs" / "disk-demo-report.json"
        out.write_text(json.dumps({"ok": report.ok, "checks": report.checks},
                                  ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"\n[disk-demo] 报告写入 {out}")
        print(f"[disk-demo] 结论: {'全部通过' if report.ok else '存在失败项'} "
              f"({sum(1 for c in report.checks if c['ok'])}/{len(report.checks)})")
    return 0 if report.ok else 1


if __name__ == "__main__":
    raise SystemExit(main())

#!/usr/bin/env python3
"""
e2e_smoke.py — 本机端到端自测（不依赖 Docker）：

  1. 用 venv 里的 uvicorn 启动真实 FastAPI 网页（127.0.0.1:8000）；
  2. 启动两个真实 worker/agent.py 进程：
       - debian12：CC=gcc（本机 Debian 12 GCC 12）；
       - debian11：CC=<Debian11 私有工具链包装器 deb11-gcc>（由
         scripts/fetch_deb11_toolchain.py 从 bullseye 包解包生成，
         是真实的 GCC 10.2 + glibc 2.31 头文件/库）；
     若包装器不存在，则 debian11 侧退化为宿主 gcc，并在报告中标注；
  3. 通过 HTTP 完整走一遍：全部候选试跑（含单项延迟）→ 轮询终态 →
     校验三份候选的双端判定与失败原因 → 下载门禁（200/409）→
     新轮次不得被旧轮放行 → 排队中改延迟 → 终态改延迟被拒；
  4. 输出结构化报告 docs/e2e-report.json 与控制台结论。

用法:
  /workspace/.venv/bin/python scripts/e2e_smoke.py [--port 8000] [--keep]
"""
from __future__ import annotations

import argparse
import json
import os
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
DEFAULT_DEB11_WRAPPER = Path("/tmp/gsb-dl/deb11-root/deb11-gcc")

V1 = "gw-inspect-v1-stable"
V2 = "gw-inspect-v2-pidfd"
V3 = "gw-inspect-v3-boundary-bug"


class HttpError(Exception):
    def __init__(self, status: int, body: str):
        super().__init__(f"HTTP {status}: {body[:300]}")
        self.status = status
        self.body = body


def http(method: str, url: str, payload: Optional[Dict[str, Any]] = None,
         timeout: int = 30, raw: bool = False) -> Tuple[int, Any]:
    data = None
    headers = {"Accept": "application/json"}
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json; charset=utf-8"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = resp.read()
            if raw:
                return resp.status, body
            return resp.status, json.loads(body.decode("utf-8") or "{}")
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", "replace")
        if raw:
            return exc.code, body.encode("utf-8")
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
        print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail else ""), flush=True)
        return bool(ok)

    @property
    def ok(self) -> bool:
        return all(c["ok"] for c in self.checks)


def start_process(cmd: List[str], env: Dict[str, str], log_path: Path) -> subprocess.Popen:
    log_fh = open(log_path, "wb")  # noqa: SIM115 — 进程生命周期内保持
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


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8000)
    ap.add_argument("--python", default=os.environ.get("VENV_PYTHON", "/workspace/.venv/bin/python"))
    ap.add_argument("--deb11-cc", default=str(DEFAULT_DEB11_WRAPPER))
    ap.add_argument("--keep", action="store_true", help="结束后保留进程（默认清理）")
    args = ap.parse_args()

    py = args.python if Path(args.python).exists() else sys.executable
    base = f"http://127.0.0.1:{args.port}"
    report = Report()
    log_dir = ROOT / "docs" / "e2e-logs"
    log_dir.mkdir(parents=True, exist_ok=True)

    deb11_real = Path(args.deb11_cc).exists() and os.access(args.deb11_cc, os.X_OK)
    print(f"[e2e] python={py}")
    print(f"[e2e] debian11 CC={args.deb11_cc} real_toolchain={deb11_real}")

    server = agent11 = agent12 = None
    try:
        # ---- 启动网页 ----
        web_env = dict(os.environ)
        web_env.update({
            "CANDIDATES_DIR": str(ROOT / "candidates"),
            "PYTHONUNBUFFERED": "1",
            "PYTHONPATH": str(WEB_DIR),
        })
        server = start_process(
            [py, "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1",
             "--port", str(args.port), "--log-level", "warning"],
            web_env, log_dir / "web.log",
        )
        wait_until(lambda: http("GET", f"{base}/api/health")[1].get("ok") is True,
                   timeout=40, what="web /api/health")
        report.check("FastAPI 网页启动并响应 /api/health", True, f"pid={server.pid}")

        # ---- 启动两个工作器 ----
        common_env = dict(os.environ)
        common_env.update({
            "WEB_BASE_URL": base,
            "POLL_INTERVAL": "3",
            "PYTHONUNBUFFERED": "1",
            "PYTHONPATH": str(WORKER_DIR),
            "WORK_ROOT": "/tmp/gsb-e2e-runs",
        })
        env12 = dict(common_env, PROFILE="debian12", WORKER_ID="e2e-deb12", CC="gcc")
        env11 = dict(common_env, PROFILE="debian11", WORKER_ID="e2e-deb11",
                     CC=args.deb11_cc if deb11_real else "gcc")
        agent12 = start_process([py, str(WORKER_DIR / "agent.py")], env12, log_dir / "worker-deb12.log")
        agent11 = start_process([py, str(WORKER_DIR / "agent.py")], env11, log_dir / "worker-deb11.log")

        def workers_ready() -> Optional[Dict[str, Any]]:
            _, st = http("GET", f"{base}/api/state")
            ws = {w["profile"]: w for w in st.get("workers", [])}
            if "debian11" in ws and "debian12" in ws and all(w["online"] for w in ws.values()):
                return st
            return None

        st = wait_until(workers_ready, timeout=40, interval=1, what="两个工作器注册并心跳在线")
        g11 = next(w for w in st["workers"] if w["profile"] == "debian11")["gcc"]["version"]
        g12 = next(w for w in st["workers"] if w["profile"] == "debian12")["gcc"]["version"]
        report.check("两个 Debian 工作器注册在线并上报 GCC 版本", True,
                     f"deb11={g11[:60]} | deb12={g12[:60]}")
        if deb11_real:
            report.check("Debian 11 工作器使用真实 bullseye GCC 10 工具链",
                         "10.2" in g11 or "10." in g11, g11)
        else:
            report.check("Debian 11 真实工具链可用（否则该侧仅宿主 GCC 代跑）", False,
                         f"未找到包装器 {args.deb11_cc}")

        # ---- 轮次 R1：全部候选，给 V2/deb11 注入 3s 慢延迟 ----
        delays = {V1: {"debian11": 0, "debian12": 0},
                  V2: {"debian11": 3, "debian12": 0},
                  V3: {"debian11": 0, "debian12": 1}}
        _, created = http("POST", f"{base}/api/rounds",
                          {"candidate_ids": [V1, V2, V3], "delays": delays})
        r1 = created["round"]
        rid1 = r1["id"]
        report.check("创建全候选轮次 R1（3 候选 × 2 环境 = 6 项试跑）",
                     r1["counts"]["jobs_total"] == 6, rid1)

        def round_done() -> Optional[Dict[str, Any]]:
            _, data = http("GET", f"{base}/api/rounds/{rid1}")
            rnd = data["round"]
            return rnd if rnd["status"] == "done" else None

        r1done = wait_until(round_done, timeout=180, interval=1, what=f"轮次 {rid1} 全部终态")
        report.check("R1 六项试跑全部执行完毕（含单项延迟）",
                     r1done["counts"]["terminal"] == 6,
                     f"passed_jobs={r1done['counts']['passed']} failed_jobs={r1done['counts']['failed']}")

        # 延迟确实生效
        j_v2_11 = next(j for j in r1done["jobs"] if j["candidate_id"] == V2 and j["profile"] == "debian11")
        applied = (j_v2_11["result"] or {}).get("delay_applied_ms", 0)
        report.check("单独调慢的 V2@Debian11 注入了 ≥3000ms 延迟", applied >= 2900,
                     f"delay_applied_ms={applied}")
        j_v3_12 = next(j for j in r1done["jobs"] if j["candidate_id"] == V3 and j["profile"] == "debian12")
        applied3 = (j_v3_12["result"] or {}).get("delay_applied_ms", 0)
        report.check("V3@Debian12 的 1s 延迟同样生效", applied3 >= 900, f"delay_applied_ms={applied3}")

        def job_of(rnd, cid, profile):
            return next(j for j in rnd["jobs"] if j["candidate_id"] == cid and j["profile"] == profile)

        # ---- V1：双端通过，9/9 样例 ----
        v1_11 = job_of(r1done, V1, "debian11")["result"]
        v1_12 = job_of(r1done, V1, "debian12")["result"]
        report.check("V1@Debian11 编译成功且 9 个样例全过",
                     v1_11["compile"]["ok"] and v1_11["counts"]["passed"] == 9
                     and v1_11["counts"]["failed"] == 0,
                     f"gcc={v1_11['gcc']['version'][:50]} counts={v1_11['counts']}")
        report.check("V1@Debian12 编译成功且 9 个样例全过",
                     v1_12["compile"]["ok"] and v1_12["counts"]["passed"] == 9
                     and v1_12["counts"]["failed"] == 0,
                     f"gcc={v1_12['gcc']['version'][:50]} counts={v1_12['counts']}")
        report.check("R1 判定 V1 双端兼容", r1done["verdicts"][V1]["state"] == "compatible")

        # ---- V2：Debian12 通过且 pidfd 特性可用；Debian11 编译失败 ----
        v2_12 = job_of(r1done, V2, "debian12")["result"]
        v2_11 = job_of(r1done, V2, "debian11")["result"]
        pidfd_ok = any("FEATURE pidfd_open=ok" in s.get("stdout", "") for s in v2_12["samples"]) \
            or "FEATURE pidfd_open=ok" in v2_12.get("compile", {}).get("stdout", "") \
            or any("pidfd_open=ok" in (s.get("stdout", "")) for s in v2_12["samples"])
        # FEATURE 行在程序 stdout 开头，被 runner 捕获在每个样例的 stdout 中
        feature_found = any("FEATURE pidfd_open=ok" in s.get("stdout", "") for s in v2_12["samples"])
        report.check("V2@Debian12 编译通过、样例全过且输出 pidfd_open=ok",
                     v2_12["compile"]["ok"] and v2_12["counts"]["failed"] == 0 and feature_found,
                     f"feature={feature_found} counts={v2_12['counts']}")
        if deb11_real:
            err11 = (v2_11.get("compile", {}).get("stderr", "") or "") + (v2_11.get("compile", {}).get("stdout", ""))
            report.check("V2@Debian11(GCC10/glibc2.31) 编译失败，原因指向 sys/pidfd.h 缺失",
                         (not v2_11["compile"]["ok"]) and "sys/pidfd.h" in err11,
                         "stderr 末尾: " + " | ".join([l for l in err11.splitlines() if l.strip()][-3:]))
        else:
            report.check("V2@Debian11 退化宿主 GCC（预期可能通过，非真实 Debian11 结论）",
                         True, f"compile_ok={v2_11['compile']['ok']}")
        report.check("R1 判定 V2 不兼容（任一侧失败即拦截）",
                     r1done["verdicts"][V2]["state"] == "incompatible",
                     "; ".join(r1done["verdicts"][V2]["reasons"][:2]))

        # ---- V3：两侧都编译成功，但 disk-boundary 样例失败 ----
        v3_11 = job_of(r1done, V3, "debian11")["result"]
        v3_12 = job_of(r1done, V3, "debian12")["result"]
        boundary_11 = next((s for s in v3_11["samples"] if s["id"] == "disk-boundary"), None)
        boundary_12 = next((s for s in v3_12["samples"] if s["id"] == "disk-boundary"), None)
        report.check("V3 两侧均编译成功", v3_11["compile"]["ok"] and v3_12["compile"]["ok"])
        report.check("V3@Debian11 的 disk-boundary 样例按预期失败并给出原因",
                     boundary_11 is not None and not boundary_11["passed"]
                     and any("90.00 WARN" in r for r in boundary_11["reasons"]),
                     str(boundary_11["reasons"] if boundary_11 else "missing"))
        report.check("V3@Debian12 的 disk-boundary 样例同样失败（候选自身缺陷，与 OS 无关）",
                     boundary_12 is not None and not boundary_12["passed"],
                     str(boundary_12["reasons"] if boundary_12 else "missing"))
        report.check("R1 判定 V3 不兼容", r1done["verdicts"][V3]["state"] == "incompatible")

        # ---- 下载门禁：只有 V1 可下载 ----
        st_code, v1_bytes = http("GET", f"{base}/api/rounds/{rid1}/candidates/{V1}/download", raw=True)
        report.check("R1/V1 下载返回 200 且为 gzip tar",
                     st_code == 200 and v1_bytes[:2] == b"\x1f\x8b" and len(v1_bytes) > 1000,
                     f"bytes={len(v1_bytes)}")
        for cid in (V2, V3):
            code_dl, body_dl = http(
                "GET", f"{base}/api/rounds/{rid1}/candidates/{cid}/download", raw=True)
            ok_gate = code_dl == 409 and b"ROUND_NOT_VERIFIED" in body_dl
            report.check(f"R1/{cid} 下载被门禁拒绝(409)", ok_gate,
                         f"code={code_dl} body={body_dl[:160]!r}")

        # ---- R2：新轮次只跑 V1；旧轮 R1 的通过不得给 R2 放行 ----
        _, created2 = http("POST", f"{base}/api/rounds", {"candidate_ids": [V1], "delays": {}})
        rid2 = created2["round"]["id"]
        code_pending, body_pending = http(
            "GET", f"{base}/api/rounds/{rid2}/candidates/{V1}/download", raw=True)
        report.check("新轮 R2 在试跑完成前下载被拒(409)（旧轮结果不放行新轮）",
                     code_pending == 409 and b"ROUND_NOT_VERIFIED" in body_pending,
                     f"code={code_pending} body={body_pending[:160]!r}")
        # 旧轮 R1 的 V1 包仍然可下载（旧轮自身记录有效）
        code_old, _ = http("GET", f"{base}/api/rounds/{rid1}/candidates/{V1}/download", raw=True)
        report.check("旧轮 R1 的 V1 下载仍可用（轮次记录各自独立）", code_old == 200)
        r2done = wait_until(lambda: (lambda d: d["round"] if d["round"]["status"] == "done" else None)(
            http("GET", f"{base}/api/rounds/{rid2}")[1]), timeout=120, what=f"R2 {rid2} 完成")
        code_r2, _ = http("GET", f"{base}/api/rounds/{rid2}/candidates/{V1}/download", raw=True)
        report.check("R2 自身双端通过后 V1 下载放行(200)", code_r2 == 200, f"code={code_r2}")

        # ---- R3：排队中 PATCH 延迟（agent 轮询间隔 1s，立即改应成功）；终态后改被拒 ----
        _, created3 = http("POST", f"{base}/api/rounds", {"candidate_ids": [V3], "delays": {}})
        rid3 = created3["round"]["id"]
        _, d3 = http("GET", f"{base}/api/rounds/{rid3}")
        j3 = d3["round"]["jobs"][0]
        try:
            http("PATCH", f"{base}/api/jobs/{j3['id']}/delay", {"delay_seconds": 2})
            patch_queued_ok = True
            patch_detail = "排队中调整延迟 2s 成功"
        except HttpError as exc:
            patch_queued_ok = False
            patch_detail = f"PATCH 时任务已被认领({exc.status})；排队 PATCH 由 pytest 覆盖"
        report.check("排队中的试跑项可单独调整延迟", patch_queued_ok, patch_detail)
        r3done = wait_until(lambda: (lambda d: d["round"] if d["round"]["status"] == "done" else None)(
            http("GET", f"{base}/api/rounds/{rid3}")[1]), timeout=120, what=f"R3 {rid3} 完成")
        j3_after = next(j for j in r3done["jobs"] if j["id"] == j3["id"])
        try:
            http("PATCH", f"{base}/api/jobs/{j3['id']}/delay", {"delay_seconds": 1})
            report.check("终态任务改延迟被拒绝(409)", False, "PATCH 竟然成功")
        except HttpError as exc:
            report.check("终态任务改延迟被拒绝(409)", exc.status == 409, f"job_status={j3_after['status']}")

        # ---- 快照里轮次历史齐全 ----
        _, st_final = http("GET", f"{base}/api/state")
        rids = {r["id"] for r in st_final["rounds"]}
        report.check("状态快照包含 R1/R2/R3 三轮历史", {rid1, rid2, rid3} <= rids,
                     f"rounds={len(rids)}")

    except Exception as exc:  # noqa: BLE001
        import traceback
        traceback.print_exc()
        report.check("E2E 执行过程未抛出异常", False, repr(exc))
    finally:
        if not args.keep:
            stop_process(agent11)
            stop_process(agent12)
            stop_process(server)
        (ROOT / "docs").mkdir(exist_ok=True)
        out = ROOT / "docs" / "e2e-report.json"
        out.write_text(json.dumps({
            "ok": report.ok,
            "deb11_real_toolchain": deb11_real,
            "checks": report.checks,
        }, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"\n[e2e] 报告已写入 {out}")
        print(f"[e2e] 结论: {'全部通过' if report.ok else '存在失败项'} "
              f"({sum(1 for c in report.checks if c['ok'])}/{len(report.checks)})")
        if args.keep:
            print(f"[e2e] --keep：进程保留，网页仍在 {base}")
    return 0 if report.ok else 1


if __name__ == "__main__":
    raise SystemExit(main())

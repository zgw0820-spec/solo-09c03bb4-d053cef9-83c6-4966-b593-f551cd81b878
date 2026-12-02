#!/usr/bin/env python3
"""
runner.py — 候选 C 巡检程序的“编译 + 巡检样例试跑”引擎。

同一份逻辑被两处复用：
  1. worker/agent.py 在 Debian 11 / Debian 12 工作器容器内调用 execute_trial()，
     把结构化结果回传给 FastAPI 网页；
  2. scripts/selfcheck.sh / e2e_smoke.py 在本机直接调用，或通过 CLI 对
     解压出来的真实 Debian 11 GCC 工具链（CC=.../deb11-gcc）跑同一套流程。

只依赖 Python 标准库，兼容 Debian 11 的 Python 3.9 与 Debian 12 的 3.11。
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import time
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

import diskspace  # 同目录模块：试跑目录标记由其常量定义（同目录无包名也可导入）

LOG_CAP = 12000          # 单路输出保留上限，避免状态膨胀
DEFAULT_COMPILE_TIMEOUT = 180
DEFAULT_SAMPLE_TIMEOUT = 30


def now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def truncate(text: str, cap: int = LOG_CAP) -> str:
    if text is None:
        return ""
    if len(text) <= cap:
        return text
    head = text[: cap // 2]
    tail = text[-cap // 2:]
    return head + f"\n...[输出过长，已截断 {len(text) - cap} 字符]...\n" + tail


def run_argv(argv: List[str], stdin_text: Optional[str] = None,
            timeout: int = DEFAULT_SAMPLE_TIMEOUT,
            cwd: Optional[str] = None) -> Dict[str, Any]:
    """执行一条命令，返回 rc/stdout/stderr/耗时/超时标记。"""
    started = time.monotonic()
    timed_out = False
    try:
        proc = subprocess.run(
            argv,
            input=stdin_text,
            capture_output=True,
            text=True,
            timeout=timeout,
            cwd=cwd,
        )
        rc = proc.returncode
        out = proc.stdout or ""
        err = proc.stderr or ""
    except subprocess.TimeoutExpired as exc:
        timed_out = True
        rc = -1
        out = exc.stdout or "" if isinstance(exc.stdout, str) else ""
        err = exc.stderr or "" if isinstance(exc.stderr, str) else ""
        err = err + f"\n[runner] 命令超过 {timeout}s 被终止: {' '.join(argv)}"
    except FileNotFoundError as exc:
        rc = 127
        out = ""
        err = f"[runner] 找不到可执行程序: {argv[0]} ({exc})"
    duration_ms = int((time.monotonic() - started) * 1000)
    return {
        "rc": rc,
        "stdout": truncate(out),
        "stderr": truncate(err),
        "duration_ms": duration_ms,
        "timed_out": timed_out,
    }


def gcc_info(cc: str) -> Dict[str, Any]:
    info = {"cc": cc, "version": "", "major": None, "ok": False}
    r = run_argv([cc, "--version"], timeout=30)
    first = (r["stdout"] or r["stderr"] or "").strip().splitlines()
    info["version"] = first[0] if first else f"<{cc} 不可用>"
    info["ok"] = r["rc"] == 0
    # 形如 "gcc (Debian 12.2.0-14+deb12u1) 12.2.0" 或
    # "gcc (GCC) 10.2.1 20210110"
    for token in info["version"].replace(")", " ").split():
        if token and token[0].isdigit() and "." in token:
            try:
                info["major"] = int(token.split(".", 1)[0])
                break
            except ValueError:
                continue
    return info


def _compare_case(case: Dict[str, Any], run: Dict[str, Any]) -> Dict[str, Any]:
    expect = case.get("expect", {}) or {}
    reasons: List[str] = []

    expected_rc = expect.get("rc", 0)
    if run["timed_out"]:
        reasons.append(f"样例执行超时（>{expect.get('timeout', DEFAULT_SAMPLE_TIMEOUT)}s），进程被终止")
    elif run["rc"] != expected_rc:
        reasons.append(f"退出码不符：期望 {expected_rc}，实际 {run['rc']}")

    stdout = run["stdout"] or ""
    stderr = run["stderr"] or ""
    for needle in expect.get("stdout_contains", []) or []:
        if needle not in stdout:
            reasons.append(f"标准输出缺少期望片段：{needle!r}")
    for needle in expect.get("stderr_contains", []) or []:
        if needle not in stderr:
            reasons.append(f"标准错误缺少期望片段：{needle!r}")

    return {
        "id": case.get("id", "?"),
        "name": case.get("name", case.get("id", "?")),
        "passed": len(reasons) == 0,
        "skipped": False,
        "reasons": reasons,
        "expected_rc": expected_rc,
        "actual_rc": run["rc"],
        "timed_out": run["timed_out"],
        "duration_ms": run["duration_ms"],
        "stdout": stdout,
        "stderr": stderr,
    }


def execute_trial(job: Dict[str, Any], work_root: str = "/tmp/gsb-runs") -> Dict[str, Any]:
    """
    执行一个试跑任务。job 字段见 web/app/store.py 的 build_job_payload。
    返回完整结果字典（可直接 POST 回网页 / 写入 JSON）。
    """
    started_at = now_iso()
    t0 = time.monotonic()

    job_id = str(job.get("job_id", "job-unknown"))
    round_id = str(job.get("round_id", "round-unknown"))
    candidate = job.get("candidate", {}) or {}
    cases: List[Dict[str, Any]] = job.get("samples", []) or []
    profile = str(job.get("profile", "unknown"))

    cc = str(candidate.get("cc", "gcc") or "gcc")
    cflags = list(candidate.get("cflags", []) or [])
    ldflags = list(candidate.get("ldflags", []) or [])
    source_name = str(candidate.get("source_file", "gw_inspect.c") or "gw_inspect.c")
    source_code = candidate.get("source_code", "") or ""

    gcc = gcc_info(cc)

    safe_id = "".join(ch if ch.isalnum() or ch in "._-" else "_" for ch in job_id)
    workdir = os.path.join(work_root, safe_id)
    if os.path.exists(workdir):
        # 同一 job 重跑：先清掉上次残留（正常路径下目录在试跑结束后保留，
        # 由值班员触发的回收统一清理，见 diskspace.reclaim_workdir）
        shutil.rmtree(workdir, ignore_errors=True)
    os.makedirs(workdir, exist_ok=True)

    # 平台标记：diskspace 回收只清理带该标记的目录，绝不触碰 WORK_ROOT 下其它内容
    try:
        with open(os.path.join(workdir, diskspace.GSB_TRIAL_MARKER), "w", encoding="utf-8") as fh:
            json.dump({
                "job_id": job_id,
                "round_id": round_id,
                "candidate_id": candidate.get("id", job.get("candidate_id", "?")),
                "profile": profile,
                "created_at": started_at,
            }, fh, ensure_ascii=False)
    except OSError:
        pass  # 标记写不进不影响试跑本身，只是该目录不会被回收器识别

    # 注入延迟放在工作目录建立之后：延迟期间该试跑目录已带标记存在，
    # 此时发起回收必须把它当作“在用目录”保留（真实试跑的编译/样例阶段同理）
    delay_seconds = float(job.get("delay_seconds", 0) or 0)
    delay_applied_ms = 0
    delay_note = ""
    if delay_seconds > 0:
        # 单独调慢某一项试跑：在真正编译前注入等待，页面可观察到该项长时间处于运行态。
        time.sleep(delay_seconds)
        delay_applied_ms = int(delay_seconds * 1000)
        delay_note = f"已按设置注入 {delay_seconds:g}s 额外延迟"

    src_path = os.path.join(workdir, os.path.basename(source_name))
    bin_path = os.path.join(workdir, "gw_inspect_bin")
    with open(src_path, "w", encoding="utf-8") as fh:
        fh.write(source_code)

    compile_cmd = [cc] + cflags + [src_path, "-o", bin_path] + ldflags
    compile_run = run_argv(compile_cmd, timeout=DEFAULT_COMPILE_TIMEOUT, cwd=workdir)

    compile_ok = compile_run["rc"] == 0 and os.path.exists(bin_path)

    sample_results: List[Dict[str, Any]] = []
    failure_reasons: List[str] = []

    if not compile_ok:
        err_tail = (compile_run["stderr"] or compile_run["stdout"]).strip()
        # 取最有信息量的末尾若干行作为失败原因
        reason_lines = [ln for ln in err_tail.splitlines() if ln.strip()]
        reason_summary = " / ".join(reason_lines[-4:]) if reason_lines else f"gcc 退出码 {compile_run['rc']}"
        failure_reasons.append(f"[{profile}] 编译/链接失败（{gcc['version'] or cc}）：{reason_summary}")
        for case in cases:
            sample_results.append({
                "id": case.get("id", "?"),
                "name": case.get("name", case.get("id", "?")),
                "passed": False,
                "skipped": True,
                "reasons": ["编译/链接失败，巡检样例未执行"],
                "expected_rc": case.get("expect", {}).get("rc", 0),
                "actual_rc": None,
                "timed_out": False,
                "duration_ms": 0,
                "stdout": "",
                "stderr": "",
            })
    else:
        for case in cases:
            run = run_argv([bin_path], stdin_text=case.get("input", ""),
                           timeout=int(case.get("timeout", DEFAULT_SAMPLE_TIMEOUT)))
            verdict = _compare_case(case, run)
            sample_results.append(verdict)
            if not verdict["passed"]:
                detail = "；".join(verdict["reasons"])
                failure_reasons.append(
                    f"[{profile}] 样例 {verdict['id']}（{verdict['name']}）未通过：{detail}"
                )

    samples_passed = sum(1 for s in sample_results if s["passed"])
    samples_failed = sum(1 for s in sample_results if not s["passed"] and not s.get("skipped"))
    samples_skipped = sum(1 for s in sample_results if s.get("skipped"))
    ok = compile_ok and samples_failed == 0 and samples_skipped == 0

    finished_at = now_iso()
    return {
        "job_id": job_id,
        "round_id": round_id,
        "candidate_id": candidate.get("id", job.get("candidate_id", "?")),
        "candidate_name": candidate.get("name", ""),
        "profile": profile,
        "worker_id": job.get("worker_id", ""),
        "ok": ok,
        "started_at": started_at,
        "finished_at": finished_at,
        "duration_ms": int((time.monotonic() - t0) * 1000),
        "delay_seconds": delay_seconds,
        "delay_applied_ms": delay_applied_ms,
        "delay_note": delay_note,
        "gcc": gcc,
        "compile": {
            "ok": compile_ok,
            "argv": compile_cmd,
            "rc": compile_run["rc"],
            "timed_out": compile_run["timed_out"],
            "duration_ms": compile_run["duration_ms"],
            "stdout": compile_run["stdout"],
            "stderr": compile_run["stderr"],
            "source_path": src_path,
            "binary_path": bin_path,
        },
        "samples": sample_results,
        "counts": {
            "total": len(sample_results),
            "passed": samples_passed,
            "failed": samples_failed,
            "skipped": samples_skipped,
        },
        "failure_reasons": failure_reasons,
    }


# ---------------- CLI：本地直接对候选目录跑同一引擎 ----------------

def _load_json(path: str) -> Any:
    with open(path, "r", encoding="utf-8") as fh:
        return json.load(fh)


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="直接试跑一个内置 C 候选（自测/排障用）")
    ap.add_argument("--candidate-dir", required=True, help="候选目录（含 candidate.json 与 .c）")
    ap.add_argument("--samples", required=True, help="共享 samples.json 路径")
    ap.add_argument("--profile", default="local", help="环境标记，如 debian11 / debian12")
    ap.add_argument("--cc", default=os.environ.get("CC", "gcc"), help="C 编译器（可用 Debian11 包装器）")
    ap.add_argument("--delay", type=float, default=0.0, help="注入延迟秒数（演示慢项）")
    ap.add_argument("--out", default="", help="把结果 JSON 写到该文件")
    ap.add_argument("--work-root", default="/tmp/gsb-runs")
    args = ap.parse_args(argv)

    manifest = _load_json(os.path.join(args.candidate_dir, "candidate.json"))
    samples_doc = _load_json(args.samples)
    source_path = os.path.join(args.candidate_dir, manifest["source_file"])
    with open(source_path, "r", encoding="utf-8") as fh:
        source_code = fh.read()

    job = {
        "job_id": f"cli-{manifest['id']}-{args.profile}",
        "round_id": "cli-local",
        "profile": args.profile,
        "delay_seconds": args.delay,
        "candidate": {
            "id": manifest["id"],
            "name": manifest["name"],
            "version": manifest.get("version", ""),
            "source_file": manifest["source_file"],
            "source_code": source_code,
            "cc": manifest.get("compile", {}).get("cc", "gcc"),
            "cflags": manifest.get("compile", {}).get("cflags", ["-std=c11", "-Wall", "-Wextra", "-O2"]),
            "ldflags": manifest.get("compile", {}).get("ldflags", []),
        },
        "samples": samples_doc["cases"],
    }
    if args.cc != "gcc":
        job["candidate"]["cc"] = args.cc

    result = execute_trial(job, work_root=args.work_root)
    text = json.dumps(result, ensure_ascii=False, indent=2)
    if args.out:
        with open(args.out, "w", encoding="utf-8") as fh:
            fh.write(text)
    print(text)
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())

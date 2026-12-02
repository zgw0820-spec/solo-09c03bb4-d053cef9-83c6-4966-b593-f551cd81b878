#!/usr/bin/env python3
"""
diskspace.py — 工作器试跑磁盘探测与本机回收（纯标准库，Python 3.9+）。

设计要点（对应值班员磁盘余量门槛/回收需求）：

  * measure_disk(path)            测量试跑盘的总量/已用/实际可用字节，读不到时返回
                                  readable=False，由调用方据此暂停接单；
  * reclaim_workdir(...)          只清理 WORK_ROOT 下“本工作器自己产生、当前已不再使用”
                                  的试跑目录；仍在试跑中的目录（active_job_ids）即使
                                  网页侧租约已过期也一律保留；
  * 控制文件故障注入（仅当环境变量 GSB_DISK_FAULTS=1 时生效）：
        <WORK_ROOT>/.gsb-force-disk-error   存在 → 模拟磁盘读数读不到
        <WORK_ROOT>/.gsb-free-bytes         内容为整数 → 覆盖上报的可用字节数
    生产容器不设置该环境变量，控制文件完全不参与逻辑，零副作用。

安全约定：
  * 试跑目录由 runner.py 在创建时写入标记文件 GSB_TRIAL_MARKER，回收只认带标记的目录，
    绝不碰 WORK_ROOT 下的其它内容；
  * 删除前对每个条目做 realpath 越界校验，防止符号链接把删除动作带到工作目录之外。
"""
from __future__ import annotations

import json
import os
import shutil
import time
from typing import Any, Callable, Dict, Optional, Set

# 试跑目录标记文件名（runner 创建工作目录时写入）
GSB_TRIAL_MARKER = ".gsb-trial"
# 故障注入开关环境变量
FAULT_ENV = "GSB_DISK_FAULTS"
FORCE_ERROR_FILE = ".gsb-force-disk-error"
FREE_BYTES_FILE = ".gsb-free-bytes"


def _faults_enabled() -> bool:
    return os.environ.get(FAULT_ENV, "") not in ("", "0", "false", "False")


def _read_free_override(work_root: str) -> Optional[int]:
    """演示用：读取可用字节覆盖值；非法/缺失返回 None。"""
    if not _faults_enabled():
        return None
    try:
        with open(os.path.join(work_root, FREE_BYTES_FILE), "r", encoding="utf-8") as fh:
            text = fh.read().strip()
        if not text:
            return None
        value = int(float(text))  # 允许写 "1024.0" 这类形式
        return max(0, value)
    except (OSError, ValueError):
        return None


def measure_disk(path: str) -> Dict[str, Any]:
    """测量试跑盘空间。

    返回:
      {
        "path": str, "readable": bool,
        "total_bytes": int, "used_bytes": int, "free_bytes": int,
        "free_override": bool, "error": str, "measured_at": iso8601,
      }
    """
    from runner import now_iso  # 与 agent/runner 共用时间戳格式

    result: Dict[str, Any] = {
        "path": path,
        "readable": False,
        "total_bytes": 0,
        "used_bytes": 0,
        "free_bytes": 0,
        "free_override": False,
        "error": "",
        "measured_at": now_iso(),
    }
    # 故障注入 1：模拟“读不到磁盘余量”（statvfs 失败/盘被拔出等现场情况）
    if _faults_enabled() and os.path.exists(os.path.join(path, FORCE_ERROR_FILE)):
        result["error"] = "注入故障：磁盘余量读取被模拟为不可用（GSB_DISK_FAULTS）"
        return result
    try:
        st = os.statvfs(path)
    except OSError as exc:
        result["error"] = f"statvfs({path}) 失败: {exc}"
        return result
    total = st.f_blocks * st.f_frsize
    free = st.f_bavail * st.f_frsize
    used = total - st.f_bfree * st.f_frsize
    if total <= 0:
        result["error"] = f"statvfs 返回异常容量: blocks={st.f_blocks} frsize={st.f_frsize}"
        return result
    result.update({
        "readable": True,
        "total_bytes": int(total),
        "used_bytes": int(max(0, used)),
        "free_bytes": int(free),
    })
    override = _read_free_override(path)
    if override is not None:
        # 故障注入 2：只覆盖“可用量”读数，总量仍为真实值（页面可看到余量人为告急）
        result["free_bytes"] = min(override, total)
        result["free_override"] = True
    return result


def _is_within(root_real: str, target_real: str) -> bool:
    if root_real == target_real:
        return True
    prefix = root_real.rstrip(os.sep) + os.sep
    return target_real.startswith(prefix)


def _dir_size_bytes(path: str) -> int:
    total = 0
    for dirpath, dirnames, filenames in os.walk(path, onerror=lambda e: None):
        for name in filenames:
            fp = os.path.join(dirpath, name)
            try:
                total += os.lstat(fp).st_size
            except OSError:
                pass
    return total


def reclaim_workdir(work_root: str, active_job_ids: Optional[Set[str]] = None,
                    reason: str = "operator-reclaim",
                    is_active: Optional[Callable[[str], bool]] = None) -> Dict[str, Any]:
    """回收 WORK_ROOT 下本机已不再使用的试跑目录。

    active_job_ids: 回收开始时的在用任务 id 集合（快照）；
    is_active:      实时查询函数，删除前对每个目录再确认一次，覆盖“回收开始后
                    新认领试跑”的时间窗；仍在试跑中的任务即使租约过期也保留。
    返回结构化回收报告（直接回传网页并在页面展示，含未能清理的项）。
    """
    from runner import now_iso

    active = set(active_job_ids or set())
    started_at = now_iso()
    t0 = time.monotonic()
    report: Dict[str, Any] = {
        "started_at": started_at,
        "finished_at": started_at,
        "reason": reason,
        "work_root": work_root,
        "active_job_ids": sorted(active),
        "before": measure_disk(work_root),
        "after": None,
        "reclaimed_count": 0,
        "reclaimed_bytes": 0,
        "kept_active_count": 0,
        "kept_active_bytes": 0,
        "items": [],          # 每个候选目录的处置明细（含未能清理项）
        "errors": [],
    }

    try:
        root_real = os.path.realpath(work_root)
        if not os.path.isdir(work_root):
            os.makedirs(work_root, exist_ok=True)
            root_real = os.path.realpath(work_root)
        entries = sorted(os.listdir(work_root))
    except OSError as exc:
        report["errors"].append(f"无法列举工作目录 {work_root}: {exc}")
        report["after"] = measure_disk(work_root)
        report["finished_at"] = _now()
        return report

    for name in entries:
        # 控制文件/标记文件本身不是试跑目录
        if name in (FORCE_ERROR_FILE, FREE_BYTES_FILE):
            continue
        full = os.path.join(work_root, name)
        item: Dict[str, Any] = {
            "name": name,
            "path": full,
            "action": "",       # reclaimed | kept-active | skipped | failed
            "bytes": 0,
            "reason": "",
        }
        try:
            if os.path.islink(full) or not os.path.isdir(full):
                item["action"] = "skipped"
                item["reason"] = "非试跑目录（文件/符号链接），跳过"
                report["items"].append(item)
                continue
            real = os.path.realpath(full)
            if not _is_within(root_real, real):
                item["action"] = "skipped"
                item["reason"] = "realpath 越出 WORK_ROOT，跳过"
                report["items"].append(item)
                continue
            # 只回收带本平台标记的试跑目录
            if not os.path.isfile(os.path.join(real, GSB_TRIAL_MARKER)):
                item["action"] = "skipped"
                item["reason"] = "缺少试跑目录标记，非本平台试跑目录，跳过"
                report["items"].append(item)
                continue
            size = _dir_size_bytes(real)
            item["bytes"] = size
            # 仍在使用的目录：租约过期也保留。
            # 快照集合 + 删除前实时查询双保险，覆盖回收期间新认领的试跑。
            if name in active or (is_active is not None and is_active(name)):
                item["action"] = "kept-active"
                item["reason"] = "试跑仍在本机执行中，保留（不因租约过期而清理）"
                report["kept_active_count"] += 1
                report["kept_active_bytes"] += size
                report["items"].append(item)
                continue
            shutil.rmtree(real, ignore_errors=False)
            item["action"] = "reclaimed"
            item["reason"] = "本机已不再使用的试跑目录，已清理"
            report["reclaimed_count"] += 1
            report["reclaimed_bytes"] += size
            report["items"].append(item)
        except OSError as exc:
            item["action"] = "failed"
            item["reason"] = f"清理失败: {exc}"
            report["errors"].append(f"{name}: {exc}")
            report["items"].append(item)

    report["after"] = measure_disk(work_root)
    report["duration_ms"] = int((time.monotonic() - t0) * 1000)
    report["finished_at"] = _now()
    return report


def _now() -> str:
    from runner import now_iso
    return now_iso()


def summarize_reclaim(report: Dict[str, Any]) -> str:
    """生成给日志/页面用的一行摘要。"""
    before = report.get("before") or {}
    after = report.get("after") or {}
    fb0 = before.get("free_bytes", 0)
    fb1 = after.get("free_bytes", 0) if after else 0
    return (
        f"回收 {report.get('reclaimed_count', 0)} 个目录/"
        f"{report.get('reclaimed_bytes', 0)} B，"
        f"保留在用 {report.get('kept_active_count', 0)} 个，"
        f"失败 {len(report.get('errors', []))} 项，"
        f"可用余量 {fb0} → {fb1} B"
    )


def load_marker_job_id(workdir: str) -> Optional[str]:
    """读取试跑目录标记中的 job_id（runner 写入）。"""
    try:
        with open(os.path.join(workdir, GSB_TRIAL_MARKER), "r", encoding="utf-8") as fh:
            doc = json.load(fh)
        return doc.get("job_id")
    except (OSError, json.JSONDecodeError):
        return None

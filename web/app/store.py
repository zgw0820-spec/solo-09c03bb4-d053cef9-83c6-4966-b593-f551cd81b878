"""
store.py — 试跑平台的内存状态与编排逻辑（线程安全）。

核心不变量（对应需求“旧轮结果不能给新轮放行”）:
  * 每次“开始试跑”都创建一个全新的 Round（含唯一 round_id）；
  * 每个 (round, candidate, profile) 对应一个 Job，任务载荷在创建时
    固化候选源码内容与 sha256；
  * 双端兼容性结论与下载放行只依据“该 round 内”的两个 Job 结果计算；
  * 下载接口以 URL 中的 round_id 为准，绝不参考其它轮次的通过记录。
"""
from __future__ import annotations

import hashlib
import json
import os
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

PROFILES: Dict[str, Dict[str, str]] = {
    "debian11": {
        "id": "debian11",
        "label": "Debian 11",
        "codename": "bullseye",
        "gcc_hint": "GCC 10.2",
        "glibc_hint": "glibc 2.31",
        "docker_image": "debian:11",
    },
    "debian12": {
        "id": "debian12",
        "label": "Debian 12",
        "codename": "bookworm",
        "gcc_hint": "GCC 12.2",
        "glibc_hint": "glibc 2.36",
        "docker_image": "debian:12",
    },
}
PROFILE_ORDER = ["debian11", "debian12"]

JOB_STATUSES = {"queued", "claimed", "running", "succeeded", "failed"}
# 工作器认领后超过该秒数没有终态，视为租约过期（可重新排队）
LEASE_TIMEOUT_SECONDS = 240
WORKER_ONLINE_SECONDS = 45
MAX_DELAY_SECONDS = 120
# 磁盘余量门槛上下限（字节），防止值班员误填把工作器永久挂起
MIN_FREE_LIMITS = (0, 1024 * 1024 * 1024 * 1024)  # 0 ~ 1 TiB
DEFAULT_MIN_FREE_BYTES = 64 * 1024 * 1024          # 与工作器内置默认一致：64 MiB
# 回收命令下发后多久未被工作器取走则自动撤销（离线保护），单位秒
RECLAIM_COMMAND_TTL = 120

_REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_CANDIDATES_DIR = _REPO_ROOT / "candidates"


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def short_id(prefix: str, n: int = 4) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:n]}"


def round_id_now() -> str:
    return "R-" + datetime.now().strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:4]


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def load_catalog(candidates_dir: Path) -> List[Dict[str, Any]]:
    """扫描 candidates/<id>/candidate.json，装载源码与共享样例。"""
    catalog: List[Dict[str, Any]] = []
    if not candidates_dir.exists():
        return catalog
    for manifest_path in sorted(candidates_dir.glob("*/candidate.json")):
        cdir = manifest_path.parent
        with open(manifest_path, "r", encoding="utf-8") as fh:
            manifest = json.load(fh)
        source_file = manifest["source_file"]
        source_path = cdir / source_file
        source_code = source_path.read_text(encoding="utf-8")
        samples_rel = manifest.get("samples_file", "../samples.json")
        samples_path = (cdir / samples_rel).resolve()
        with open(samples_path, "r", encoding="utf-8") as fh:
            samples_doc = json.load(fh)
        compile_cfg = manifest.get("compile", {})
        catalog.append({
            "id": manifest["id"],
            "name": manifest.get("name", manifest["id"]),
            "version": manifest.get("version", ""),
            "kind": manifest.get("kind", ""),
            "summary": manifest.get("summary", ""),
            "description": manifest.get("description", ""),
            "notes": manifest.get("notes", ""),
            "expectation": manifest.get("expectation", ""),
            "source_file": source_file,
            "source_code": source_code,
            "source_sha256": sha256_text(source_code),
            "source_bytes": len(source_code.encode("utf-8")),
            "compile": {
                "cc": compile_cfg.get("cc", "gcc"),
                "cflags": compile_cfg.get("cflags", ["-std=c11", "-Wall", "-Wextra", "-O2"]),
                "ldflags": compile_cfg.get("ldflags", []),
            },
            "samples": samples_doc.get("cases", []),
            "samples_schema": samples_doc.get("schema", ""),
            "sample_count": len(samples_doc.get("cases", [])),
            "candidate_dir": str(cdir),
        })
    return catalog


class Store:
    def __init__(self, candidates_dir: Optional[str] = None) -> None:
        self.candidates_dir = Path(candidates_dir or os.environ.get("CANDIDATES_DIR")
                                    or DEFAULT_CANDIDATES_DIR)
        self.candidates: Dict[str, Dict[str, Any]] = {
            c["id"]: c for c in load_catalog(self.candidates_dir)
        }
        self._lock = threading.RLock()
        self.workers: Dict[str, Dict[str, Any]] = {}
        self.rounds: Dict[str, Dict[str, Any]] = {}
        self.current_round_id: Optional[str] = None
        # 值班员为每个工作器设置的磁盘余量门槛（worker_id -> 字节）；
        # 未设置时工作器以自身内置默认值为准，网页快照仍展示其实际上报门槛。
        self.disk_thresholds: Dict[str, int] = {}
        # 回收编排：worker_id -> 待下发命令；worker_id -> 最近一次回收报告
        self.reclaim_pending: Dict[str, Dict[str, Any]] = {}
        self.reclaim_results: Dict[str, Dict[str, Any]] = {}

    # ---------- 候选目录 ----------

    def list_candidates(self) -> List[Dict[str, Any]]:
        with self._lock:
            out = []
            for cid, c in self.candidates.items():
                out.append({k: v for k, v in c.items()
                            if k not in ("source_code", "samples", "candidate_dir")})
            return out

    def get_candidate(self, cid: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            return self.candidates.get(cid)

    def source_view(self, cid: str) -> Optional[Dict[str, Any]]:
        c = self.get_candidate(cid)
        if c is None:
            return None
        return {
            "id": c["id"], "name": c["name"], "version": c["version"],
            "source_file": c["source_file"], "source_code": c["source_code"],
            "source_sha256": c["source_sha256"],
        }

    # ---------- 工作器 ----------

    def _upsert_worker(self, info: Dict[str, Any]) -> Dict[str, Any]:
        wid = info.get("worker_id") or f"{info.get('profile', '?')}-unknown"
        now = time.time()
        prev = self.workers.get(wid, {})
        disk = info.get("disk") if isinstance(info.get("disk"), dict) else None
        rec = {
            "worker_id": wid,
            "profile": info.get("profile", prev.get("profile", "")),
            "info": info,
            "registered_at": prev.get("registered_at", now),
            "last_seen": now,
            "jobs_done": prev.get("jobs_done", 0),
            # 试跑盘状态（由工作器实测后随心跳/认领上报）
            "disk": disk if disk is not None else prev.get("disk"),
            "disk_updated_at": now if disk is not None else prev.get("disk_updated_at"),
            "min_free_bytes": self._effective_threshold_locked(wid, info),
            "accepting_jobs": bool(info.get("accepting_jobs", True)),
            "pause_reason": info.get("pause_reason", "") or prev.get("pause_reason", ""),
            "pause_reason_text": info.get("pause_reason_text", "") or prev.get("pause_reason_text", ""),
            "active_job_ids": list(info.get("active_job_ids") or prev.get("active_job_ids") or []),
            "reclaim_running": bool(info.get("reclaim_running", False)),
            "last_reclaim_id": (info.get("last_reclaim") or {}).get("reclaim_id")
                               if isinstance(info.get("last_reclaim"), dict)
                               else prev.get("last_reclaim_id"),
        }
        self.workers[wid] = rec
        return rec

    def _effective_threshold_locked(self, wid: str, info: Optional[Dict[str, Any]] = None) -> int:
        """网页显式配置优先；否则采用工作器上报值；再否则用内置默认。"""
        if wid in self.disk_thresholds:
            return self.disk_thresholds[wid]
        if info and isinstance(info.get("min_free_bytes"), int):
            return max(0, int(info["min_free_bytes"]))
        prev = self.workers.get(wid, {})
        return int(prev.get("min_free_bytes", DEFAULT_MIN_FREE_BYTES))

    def _worker_pause_locked(self, rec: Dict[str, Any]) -> Dict[str, Any]:
        """服务端视角的暂停判定（与工作器本机自门禁同一规则，双重保险）。"""
        disk = rec.get("disk")
        threshold = int(rec.get("min_free_bytes", DEFAULT_MIN_FREE_BYTES))
        if not isinstance(disk, dict):
            return {"paused": True, "reason": "disk-unreadable",
                    "reason_text": "尚未收到工作器的磁盘余量上报"}
        if not disk.get("readable"):
            return {"paused": True, "reason": "disk-unreadable",
                    "reason_text": f"试跑盘余量读不到：{disk.get('error') or 'statvfs 失败'}"}
        free = int(disk.get("free_bytes", 0))
        if free < threshold:
            return {"paused": True, "reason": "below-threshold",
                    "reason_text": (f"可用余量 {free} B 低于门槛 {threshold} B"
                                    f"（差 {threshold - free} B）")}
        return {"paused": False, "reason": "ok",
                "reason_text": f"可用余量 {free} B ≥ 门槛 {threshold} B"}

    def register_worker(self, info: Dict[str, Any]) -> Dict[str, Any]:
        with self._lock:
            return self._upsert_worker(info)

    def heartbeat(self, info: Dict[str, Any]) -> Dict[str, Any]:
        with self._lock:
            rec = self._upsert_worker(info)
            # 工作器可能在注册后首次完成回收并补报 last_reclaim
            lr = info.get("last_reclaim") if isinstance(info, dict) else None
            if isinstance(lr, dict) and lr.get("reclaim_id"):
                rid = lr["reclaim_id"]
                if not self.reclaim_results.get(rec["worker_id"], {}).get("reclaim_id") == rid:
                    self._store_reclaim_result_locked(rec["worker_id"], lr)
            return rec

    def set_disk_threshold(self, worker_id: str, min_free_bytes: int) -> tuple[bool, str]:
        lo, hi = MIN_FREE_LIMITS
        if not (lo <= min_free_bytes <= hi):
            return False, f"门槛需在 {lo}–{hi} 字节之间"
        with self._lock:
            if worker_id not in self.workers:
                return False, "未知工作器"
            self.disk_thresholds[worker_id] = int(min_free_bytes)
            # 立即刷新该工作器快照中的生效门槛与暂停状态
            rec = self.workers[worker_id]
            rec["min_free_bytes"] = int(min_free_bytes)
            gate = self._worker_pause_locked(rec)
            rec["accepting_jobs"] = not gate["paused"]
            rec["pause_reason"] = gate["reason"] if gate["paused"] else ""
            rec["pause_reason_text"] = gate["reason_text"] if gate["paused"] else ""
            # 下次心跳/认领即随命令通道下发给工作器
            return True, "ok"

    def request_reclaim(self, worker_id: str,
                        reason: str = "operator-reclaim") -> tuple[Optional[Dict[str, Any]], str]:
        with self._lock:
            if worker_id not in self.workers:
                return None, "未知工作器"
            rec = self.workers[worker_id]
            if rec.get("reclaim_running"):
                return None, "该工作器已有回收任务在执行，请等待其完成"
            reclaim_id = short_id("RC", 10)
            cmd = {
                "reclaim_id": reclaim_id,
                "worker_id": worker_id,
                "reason": reason or "operator-reclaim",
                "requested_at": utc_now_iso(),
                "requested_ts": time.time(),
                "status": "pending",
            }
            self.reclaim_pending[worker_id] = cmd
            rec["reclaim_running"] = True
            return cmd, "ok"

    def submit_reclaim_result(self, report: Dict[str, Any]) -> tuple[bool, str]:
        with self._lock:
            wid = report.get("worker_id", "")
            if wid not in self.workers:
                return False, f"未知工作器: {wid}"
            self._store_reclaim_result_locked(wid, report)
            # 回收后工作器会立刻心跳；这里依据其最新上报重算暂停状态，
            # 若余量已达门槛则自动恢复接单（无需人工干预）。
            rec = self.workers[wid]
            gate = self._worker_pause_locked(rec)
            rec["accepting_jobs"] = not gate["paused"]
            rec["pause_reason"] = gate["reason"] if gate["paused"] else ""
            rec["pause_reason_text"] = gate["reason_text"] if gate["paused"] else ""
            rec["reclaim_running"] = False
            return True, "ok"

    def _store_reclaim_result_locked(self, wid: str, report: Dict[str, Any]) -> None:
        stored = dict(report)
        stored["received_at"] = utc_now_iso()
        # 与待下发命令对账（可能工作器在补报心跳里带过来，pending 已被取走也无妨）
        pending = self.reclaim_pending.get(wid)
        if pending and pending.get("reclaim_id") == stored.get("reclaim_id"):
            self.reclaim_pending.pop(wid, None)
        self.reclaim_results[wid] = stored
        if wid in self.workers:
            self.workers[wid]["last_reclaim_id"] = stored.get("reclaim_id")
            self.workers[wid]["reclaim_running"] = False

    def _worker_command_locked(self, wid: str) -> Optional[Dict[str, Any]]:
        """构造随心跳/认领响应下发的命令（门槛同步 + 回收）。"""
        # 回收命令超时保护：工作器离线等原因长时间未取走，则撤销并允许重新发起
        pending = self.reclaim_pending.get(wid)
        if pending and (time.time() - float(pending.get("requested_ts", 0))) > RECLAIM_COMMAND_TTL:
            self.reclaim_pending.pop(wid, None)
            if self.workers.get(wid):
                self.workers[wid]["reclaim_running"] = False
            pending = None
        cmd: Dict[str, Any] = {}
        # 始终回传当前生效门槛（网页显式配置优先，否则为工作器上报/内置默认），
        # 保证两侧门禁判定口径一致
        if wid in self.workers:
            cmd["min_free_bytes"] = int(self.workers[wid].get(
                "min_free_bytes", DEFAULT_MIN_FREE_BYTES))
            cmd["threshold_source"] = ("web-config" if wid in self.disk_thresholds
                                       else "worker-reported")
        if pending:
            # 标记为已下发但保留到结果回传，防止命令丢失（HTTP 下心跳会重复带）
            cmd["reclaim"] = {"reclaim_id": pending["reclaim_id"],
                              "reason": pending["reason"]}
            if self.workers.get(wid):
                self.workers[wid]["reclaim_running"] = True
        return cmd or None

    def worker_command_for(self, wid: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            return self._worker_command_locked(wid)

    def merge_worker_disk(self, worker_id: str, profile: str, body: Dict[str, Any]) -> None:
        """把认领请求中携带的磁盘读数/门槛合并进工作器记录（心跳之外的最新数据点）。"""
        with self._lock:
            if worker_id not in self.workers:
                # 尚未注册就来认领：建一条最小记录，等注册/心跳补齐环境信息
                self._upsert_worker({
                    "worker_id": worker_id, "profile": profile,
                    "disk": body.get("disk"),
                    "min_free_bytes": body.get("min_free_bytes"),
                    "accepting_jobs": body.get("accepting_jobs", True),
                })
                return
            rec = self.workers[worker_id]
            disk = body.get("disk")
            if isinstance(disk, dict):
                rec["disk"] = disk
                rec["disk_updated_at"] = time.time()
            if isinstance(body.get("min_free_bytes"), int) and worker_id not in self.disk_thresholds:
                rec["min_free_bytes"] = max(0, int(body["min_free_bytes"]))
            gate = self._worker_pause_locked(rec)
            rec["accepting_jobs"] = not gate["paused"]
            rec["pause_reason"] = gate["reason"] if gate["paused"] else ""
            rec["pause_reason_text"] = gate["reason_text"] if gate["paused"] else ""
            # info 字典同步一份，供 _upsert_worker 下次心跳延续字段
            rec.setdefault("info", {}).update({
                "disk": rec["disk"],
                "min_free_bytes": rec["min_free_bytes"],
                "accepting_jobs": rec["accepting_jobs"],
                "pause_reason": rec["pause_reason"],
                "pause_reason_text": rec["pause_reason_text"],
            })

    def worker_snapshot(self) -> List[Dict[str, Any]]:
        now = time.time()
        with self._lock:
            result = []
            for rec in self.workers.values():
                age = now - rec["last_seen"]
                info = rec.get("info", {})
                gate = self._worker_pause_locked(rec)
                disk = rec.get("disk")
                threshold = int(rec.get("min_free_bytes", DEFAULT_MIN_FREE_BYTES))
                result.append({
                    "worker_id": rec["worker_id"],
                    "profile": rec["profile"],
                    "online": age <= WORKER_ONLINE_SECONDS,
                    "last_seen_seconds": int(age),
                    "registered_at": rec["registered_at"],
                    "jobs_done": rec["jobs_done"],
                    "os": info.get("os", {}),
                    "gcc": info.get("gcc", {}),
                    "cc": info.get("cc", "gcc"),
                    "work_root": info.get("work_root", ""),
                    # ---- 磁盘余量与接单门禁 ----
                    "disk": disk,
                    "disk_updated_at": rec.get("disk_updated_at"),
                    "min_free_bytes": threshold,
                    "threshold_configured": rec["worker_id"] in self.disk_thresholds,
                    "accepting_jobs": (not gate["paused"]) and (age <= WORKER_ONLINE_SECONDS),
                    "paused": gate["paused"],
                    "pause_reason": gate["reason"],
                    "pause_reason_text": gate["reason_text"],
                    "active_job_ids": rec.get("active_job_ids", []),
                    "reclaim_running": rec.get("reclaim_running", False),
                    "reclaim_pending": rec["worker_id"] in self.reclaim_pending,
                    "last_reclaim": self.reclaim_results.get(rec["worker_id"]),
                })
            result.sort(key=lambda w: (w["profile"], w["worker_id"]))
            return result

    # ---------- 轮次与任务 ----------

    def create_round(self, candidate_ids: List[str],
                     delays: Optional[Dict[str, Dict[str, float]]] = None) -> Dict[str, Any]:
        delays = delays or {}
        with self._lock:
            missing = [cid for cid in candidate_ids if cid not in self.candidates]
            if missing:
                raise KeyError(f"未知候选: {', '.join(missing)}")
            # 去重并保持顺序
            seen = set()
            ordered_ids: List[str] = []
            for cid in candidate_ids:
                if cid not in seen:
                    seen.add(cid)
                    ordered_ids.append(cid)
            rid = round_id_now()
            now_ts = time.time()
            round_delays: Dict[str, Dict[str, float]] = {}
            jobs: Dict[str, Dict[str, Any]] = {}
            for cid in ordered_ids:
                cdelays = delays.get(cid, {}) or {}
                round_delays[cid] = {}
                for profile in PROFILE_ORDER:
                    try:
                        d = float(cdelays.get(profile, 0) or 0)
                    except (TypeError, ValueError):
                        d = 0.0
                    d = max(0.0, min(MAX_DELAY_SECONDS, d))
                    round_delays[cid][profile] = d
                    jid = short_id("J", 10)
                    job = {
                        "id": jid,
                        "round_id": rid,
                        "candidate_id": cid,
                        "profile": profile,
                        "source_sha256": self.candidates[cid]["source_sha256"],
                        "delay_seconds": d,
                        "status": "queued",
                        "attempts": 0,
                        "created_ts": now_ts,
                        "created_at": utc_now_iso(),
                        "updated_at": utc_now_iso(),
                        "claimed_by": None,
                        "claimed_at": None,
                        "started_at": None,
                        "finished_at": None,
                        "result": None,
                    }
                    jobs[jid] = job
            rnd = {
                "id": rid,
                "created_at": utc_now_iso(),
                "created_ts": now_ts,
                "status": "running",
                "candidate_ids": ordered_ids,
                "delays": round_delays,
                "jobs": jobs,
            }
            self.rounds[rid] = rnd
            self.current_round_id = rid
            return self.round_public(rnd)

    def _reap_leases_locked(self, now: float) -> None:
        for rnd in self.rounds.values():
            for job in rnd["jobs"].values():
                if job["status"] not in ("claimed", "running"):
                    continue
                age = now - job["created_ts"]  # 近似；updated_at 更准但字符串比较不便
                # 用 updated 时间戳：维护 updated_ts
                age = now - job.get("updated_ts", job["created_ts"])
                if age <= LEASE_TIMEOUT_SECONDS:
                    continue
                if job["attempts"] >= 3:
                    job["status"] = "failed"
                    job["finished_at"] = utc_now_iso()
                    job["result"] = {
                        "ok": False,
                        "job_id": job["id"],
                        "round_id": job["round_id"],
                        "candidate_id": job["candidate_id"],
                        "profile": job["profile"],
                        "failure_reasons": ["工作器租约超时且重试次数用尽，任务判定失败"],
                        "compile": {"ok": False, "stderr": "lease timeout"},
                        "samples": [], "counts": {"total": 0, "passed": 0, "failed": 0, "skipped": 0},
                    }
                else:
                    job["status"] = "queued"
                    job["claimed_by"] = None
                    job["claimed_at"] = None
                    job["updated_at"] = utc_now_iso()
                    job["updated_ts"] = now

    def claim_job(self, profile: str, worker_id: str) -> Dict[str, Any]:
        """认领任务。

        返回字典（而非 Optional），可能形态：
          {"job": None}                         无排队任务；
          {"job": None, "paused": True, ...}    磁盘门槛拦截，任务保持 queued、
                                                attempts 不增加；
          {"job": payload}                      正常派发。
        所有形态都可能附带 "command"（门槛更新/回收命令）。
        """
        with self._lock:
            now = time.time()
            self._reap_leases_locked(now)
            self._touch_worker_locked(worker_id, profile)
            command = self._worker_command_locked(worker_id)
            rec = self.workers.get(worker_id)
            if rec is not None:
                # 认领 body 里的磁盘字段已在 main.py 经 merge_worker_disk 并入 rec，
                # 这里直接用刷新后的数据重算门禁。
                gate = self._worker_pause_locked(rec)
                if gate["paused"]:
                    rec["accepting_jobs"] = False
                    rec["pause_reason"] = gate["reason"]
                    rec["pause_reason_text"] = gate["reason_text"]
                    return {
                        "job": None,
                        "paused": True,
                        "pause_reason": gate["reason"],
                        "pause_reason_text": gate["reason_text"],
                        "min_free_bytes": rec.get("min_free_bytes", DEFAULT_MIN_FREE_BYTES),
                        "command": command,
                    }
                rec["accepting_jobs"] = True
                rec["pause_reason"] = ""
                rec["pause_reason_text"] = ""
            # FIFO：按创建时间，其次 id
            candidates_jobs = []
            for rnd in self.rounds.values():
                for job in rnd["jobs"].values():
                    if job["profile"] == profile and job["status"] == "queued":
                        candidates_jobs.append(job)
            if not candidates_jobs:
                return {"job": None, "command": command}
            job = sorted(candidates_jobs, key=lambda j: (j["created_ts"], j["id"]))[0]
            job["status"] = "claimed"
            job["attempts"] += 1
            job["claimed_by"] = worker_id
            job["claimed_at"] = utc_now_iso()
            job["updated_at"] = job["claimed_at"]
            job["updated_ts"] = now
            c = self.candidates[job["candidate_id"]]
            payload = {
                "job_id": job["id"],
                "round_id": job["round_id"],
                "candidate_id": job["candidate_id"],
                "profile": job["profile"],
                "delay_seconds": job["delay_seconds"],
                "worker_id": worker_id,
                "candidate": {
                    "id": c["id"],
                    "name": c["name"],
                    "version": c["version"],
                    "source_file": c["source_file"],
                    "source_code": c["source_code"],
                    "cc": c["compile"]["cc"],
                    "cflags": c["compile"]["cflags"],
                    "ldflags": c["compile"]["ldflags"],
                },
                "samples": c["samples"],
            }
            return {"job": payload, "command": command}

    def start_job(self, job_id: str, worker_id: str) -> bool:
        with self._lock:
            job = self._find_job_locked(job_id)
            if job is None:
                return False
            if job["status"] in ("claimed", "queued"):
                job["status"] = "running"
                job["started_at"] = utc_now_iso()
                job["updated_at"] = job["started_at"]
                job["updated_ts"] = time.time()
            self._touch_worker_locked(worker_id, job["profile"])
            # 服务端权威维护“本机在用试跑”清单（心跳也会用工作器视角对账覆盖）
            rec = self.workers.get(worker_id)
            if rec is not None:
                active = list(rec.get("active_job_ids") or [])
                if job_id not in active:
                    active.append(job_id)
                rec["active_job_ids"] = active
                rec.setdefault("info", {})["active_job_ids"] = active
            return True

    def submit_result(self, result: Dict[str, Any]) -> tuple[bool, str]:
        with self._lock:
            job_id = result.get("job_id", "")
            job = self._find_job_locked(job_id)
            if job is None:
                return False, f"未知 job_id: {job_id}"
            if result.get("round_id") and result["round_id"] != job["round_id"]:
                return False, "结果 round_id 与任务所属轮次不一致，已拒绝（防止旧轮/串轮结果写入）"
            if result.get("profile") and result["profile"] != job["profile"]:
                return False, "结果 profile 与任务目标环境不一致，已拒绝"
            job["result"] = result
            job["status"] = "succeeded" if result.get("ok") else "failed"
            job["finished_at"] = result.get("finished_at") or utc_now_iso()
            job["updated_at"] = job["finished_at"]
            job["updated_ts"] = time.time()
            worker_id = result.get("worker_id") or job.get("claimed_by")
            if worker_id and worker_id in self.workers:
                self.workers[worker_id]["jobs_done"] += 1
                self.workers[worker_id]["last_seen"] = time.time()
                # 试跑终态：从本机在用清单移除
                rec = self.workers[worker_id]
                active = [j for j in (rec.get("active_job_ids") or []) if j != job_id]
                rec["active_job_ids"] = active
                rec.setdefault("info", {})["active_job_ids"] = active
            self._refresh_round_status_locked(job["round_id"])
            return True, "ok"

    def update_delay(self, job_id: str, delay: float) -> tuple[bool, str]:
        with self._lock:
            job = self._find_job_locked(job_id)
            if job is None:
                return False, "未知任务"
            if job["status"] != "queued":
                return False, f"该项已处于 {job['status']} 状态，延迟只能在排队未认领时调整"
            delay = max(0.0, min(MAX_DELAY_SECONDS, float(delay)))
            job["delay_seconds"] = delay
            job["updated_at"] = utc_now_iso()
            job["updated_ts"] = time.time()
            return True, "ok"

    def _touch_worker_locked(self, worker_id: str, profile: str) -> None:
        if worker_id and worker_id in self.workers:
            self.workers[worker_id]["last_seen"] = time.time()
            if profile:
                self.workers[worker_id]["profile"] = profile

    def _find_job_locked(self, job_id: str) -> Optional[Dict[str, Any]]:
        for rnd in self.rounds.values():
            job = rnd["jobs"].get(job_id)
            if job is not None:
                return job
        return None

    def _refresh_round_status_locked(self, rid: str) -> None:
        rnd = self.rounds.get(rid)
        if rnd is None:
            return
        if all(j["status"] in ("succeeded", "failed") for j in rnd["jobs"].values()):
            rnd["status"] = "done"

    # ---------- 序列化与判定 ----------

    def _job_public(self, job: Dict[str, Any]) -> Dict[str, Any]:
        return {
            "id": job["id"],
            "round_id": job["round_id"],
            "candidate_id": job["candidate_id"],
            "profile": job["profile"],
            "source_sha256": job["source_sha256"],
            "delay_seconds": job["delay_seconds"],
            "status": job["status"],
            "attempts": job["attempts"],
            "created_at": job["created_at"],
            "updated_at": job["updated_at"],
            "claimed_by": job["claimed_by"],
            "started_at": job["started_at"],
            "finished_at": job["finished_at"],
            "result": job["result"],
        }

    def candidate_verdict(self, rid: str, cid: str) -> Dict[str, Any]:
        """计算某一轮内某候选在双端的结论（只看本轮 job）。"""
        rnd = self.rounds.get(rid)
        if rnd is None:
            raise KeyError(rid)
        jobs = [j for j in rnd["jobs"].values() if j["candidate_id"] == cid]
        by_profile = {j["profile"]: j for j in jobs}
        reasons: List[str] = []
        downloadable = False
        both_done = len(jobs) == len(PROFILE_ORDER)
        for profile in PROFILE_ORDER:
            job = by_profile.get(profile)
            label = PROFILES[profile]["label"]
            if job is None:
                both_done = False
                reasons.append(f"{label}: 本轮缺少该环境的试跑任务")
                continue
            if job["status"] not in ("succeeded", "failed"):
                both_done = False
                continue
            res = job.get("result") or {}
            if job["status"] == "succeeded" and res.get("ok"):
                continue
            fr = res.get("failure_reasons") or [f"{label}: 试跑未通过"]
            reasons.extend(fr)
        if both_done and not reasons:
            state = "compatible"
            downloadable = True
        elif both_done:
            state = "incompatible"
        else:
            state = "running"
        return {
            "candidate_id": cid,
            "state": state,
            "downloadable": downloadable,
            "reasons": reasons,
            "profiles": {p: self._job_public(by_profile[p]) for p in PROFILE_ORDER if p in by_profile},
        }

    def round_public(self, rnd: Dict[str, Any]) -> Dict[str, Any]:
        jobs_pub = [self._job_public(j) for j in rnd["jobs"].values()]
        # 按候选顺序 + profile 顺序排列
        corder = {cid: i for i, cid in enumerate(rnd["candidate_ids"])}
        jobs_pub.sort(key=lambda j: (corder.get(j["candidate_id"], 99),
                                    PROFILE_ORDER.index(j["profile"])))
        verdicts = {cid: self.candidate_verdict(rnd["id"], cid) for cid in rnd["candidate_ids"]}
        terminal = sum(1 for j in rnd["jobs"].values() if j["status"] in ("succeeded", "failed"))
        passed = sum(1 for j in rnd["jobs"].values() if j["status"] == "succeeded")
        return {
            "id": rnd["id"],
            "created_at": rnd["created_at"],
            "status": rnd["status"],
            "candidate_ids": list(rnd["candidate_ids"]),
            "delays": rnd["delays"],
            "jobs": jobs_pub,
            "verdicts": verdicts,
            "counts": {
                "jobs_total": len(rnd["jobs"]),
                "terminal": terminal,
                "passed": passed,
                "failed": terminal - passed,
            },
        }

    def get_round(self, rid: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            rnd = self.rounds.get(rid)
            return self.round_public(rnd) if rnd else None

    def list_rounds(self) -> List[Dict[str, Any]]:
        with self._lock:
            out = []
            for rnd in sorted(self.rounds.values(), key=lambda r: r["created_ts"], reverse=True):
                pub = self.round_public(rnd)
                out.append({
                    "id": pub["id"],
                    "created_at": pub["created_at"],
                    "status": pub["status"],
                    "candidate_ids": pub["candidate_ids"],
                    "counts": pub["counts"],
                    "verdicts": {cid: v["state"] for cid, v in pub["verdicts"].items()},
                })
            return out

    def state_snapshot(self) -> Dict[str, Any]:
        with self._lock:
            current = None
            if self.current_round_id and self.current_round_id in self.rounds:
                current = self.round_public(self.rounds[self.current_round_id])
            return {
                "server_time": utc_now_iso(),
                "profiles": PROFILES,
                "candidates": self.list_candidates(),
                "workers": self.worker_snapshot(),
                "rounds": self.list_rounds(),
                "current_round_id": self.current_round_id,
                "current_round": current,
            }

    # ---------- 下载放行 ----------

    def verified_bundle(self, rid: str, cid: str) -> Dict[str, Any]:
        """仅当该 round×candidate 双端通过时返回打包所需材料，否则抛 PermissionError。"""
        with self._lock:
            if rid not in self.rounds:
                raise KeyError(rid)
            if cid not in self.candidates:
                raise KeyError(cid)
            verdict = self.candidate_verdict(rid, cid)
            if not verdict["downloadable"]:
                raise PermissionError(
                    f"候选 {cid} 在轮次 {rid} 中尚未同时通过 Debian 11 与 Debian 12 试跑"
                )
            c = self.candidates[cid]
            rnd = self.rounds[rid]
            jobs = {j["profile"]: j for j in rnd["jobs"].values() if j["candidate_id"] == cid}
            return {"candidate": c, "round": self.round_public(rnd), "jobs": jobs,
                    "verdict": verdict}


# 模块级单例（FastAPI 依赖中引用）
store = Store()

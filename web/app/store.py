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
        rec = {
            "worker_id": wid,
            "profile": info.get("profile", prev.get("profile", "")),
            "info": info,
            "registered_at": prev.get("registered_at", now),
            "last_seen": now,
            "jobs_done": prev.get("jobs_done", 0),
        }
        self.workers[wid] = rec
        return rec

    def register_worker(self, info: Dict[str, Any]) -> Dict[str, Any]:
        with self._lock:
            return self._upsert_worker(info)

    def heartbeat(self, info: Dict[str, Any]) -> Dict[str, Any]:
        with self._lock:
            return self._upsert_worker(info)

    def worker_snapshot(self) -> List[Dict[str, Any]]:
        now = time.time()
        with self._lock:
            result = []
            for rec in self.workers.values():
                age = now - rec["last_seen"]
                info = rec.get("info", {})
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

    def claim_job(self, profile: str, worker_id: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            now = time.time()
            self._reap_leases_locked(now)
            self._touch_worker_locked(worker_id, profile)
            # FIFO：按创建时间，其次 id
            candidates_jobs = []
            for rnd in self.rounds.values():
                for job in rnd["jobs"].values():
                    if job["profile"] == profile and job["status"] == "queued":
                        candidates_jobs.append(job)
            if not candidates_jobs:
                return None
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
            return {"job": payload}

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

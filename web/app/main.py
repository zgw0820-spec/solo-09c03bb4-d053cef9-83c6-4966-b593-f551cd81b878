"""
main.py — FastAPI 网页与工作器 API。

路由分两组：
  * 页面/值班员 API：候选目录、状态快照、创建轮次、调整延迟、下载验证包；
  * 工作器 API：注册、心跳、认领、开工、回传结果（供 worker/agent.py 调用）。

启动（本地自测）:
  cd /workspace/web && python -m uvicorn app.main:app --host 127.0.0.1 --port 8000
容器内由 docker-compose 以 uvicorn app.main:app 启动。
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles

from .artifacts import build_verified_tarball
from .schemas import (
    CreateRoundRequest, JobDelayRequest,
    ReclaimRequest, ThresholdRequest,
)
from .store import MAX_DELAY_SECONDS, PROFILES, store

STATIC_DIR = Path(__file__).resolve().parent / "static"

app = FastAPI(
    title="边缘网关双 Debian 巡检程序兼容性试跑平台",
    version="1.0.0",
    summary="FastAPI 网页 + Debian 11/12 双 GCC 工作器的候选 C 巡检程序试跑与放行平台",
)

if STATIC_DIR.exists():
    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


@app.get("/", include_in_schema=False)
def index() -> FileResponse:
    idx = STATIC_DIR / "index.html"
    if not idx.exists():
        raise HTTPException(500, "前端页面缺失: web/app/static/index.html")
    return FileResponse(str(idx))


@app.get("/api/health")
def health() -> Dict[str, Any]:
    return {
        "ok": True,
        "service": "gsb-inspect-lab",
        "candidates_loaded": len(store.candidates),
        "profiles": list(PROFILES.keys()),
        "max_delay_seconds": MAX_DELAY_SECONDS,
    }


# ---------------- 值班员：候选与状态 ----------------

@app.get("/api/candidates")
def api_candidates() -> Dict[str, Any]:
    return {"candidates": store.list_candidates()}


@app.get("/api/candidates/{cid}/source")
def api_candidate_source(cid: str) -> Dict[str, Any]:
    view = store.source_view(cid)
    if view is None:
        raise HTTPException(404, f"候选不存在: {cid}")
    return view


@app.get("/api/state")
def api_state() -> Dict[str, Any]:
    return store.state_snapshot()


@app.get("/api/rounds")
def api_list_rounds() -> Dict[str, Any]:
    return {"rounds": store.list_rounds(), "current_round_id": store.current_round_id}


@app.post("/api/rounds", status_code=201)
def api_create_round(req: CreateRoundRequest) -> Dict[str, Any]:
    try:
        rnd = store.create_round(req.candidate_ids, req.delays)
    except KeyError as exc:
        raise HTTPException(404, str(exc).strip("'"))
    return {"round": rnd, "current_round_id": store.current_round_id}


@app.get("/api/rounds/{rid}")
def api_get_round(rid: str) -> Dict[str, Any]:
    rnd = store.get_round(rid)
    if rnd is None:
        raise HTTPException(404, f"轮次不存在: {rid}")
    return {"round": rnd}


@app.patch("/api/jobs/{job_id}/delay")
@app.post("/api/jobs/{job_id}/delay")
def api_set_delay(job_id: str, req: JobDelayRequest) -> Dict[str, Any]:
    ok, msg = store.update_delay(job_id, req.delay_seconds)
    if not ok:
        status = 404 if msg == "未知任务" else 409
        raise HTTPException(status, msg)
    return {"ok": True, "job_id": job_id, "delay_seconds": req.delay_seconds}


@app.get("/api/rounds/{rid}/candidates/{cid}/download")
def api_download(rid: str, cid: str) -> Response:
    try:
        bundle = store.verified_bundle(rid, cid)
    except KeyError as exc:
        raise HTTPException(404, f"资源不存在: {exc.args[0]}")
    except PermissionError as exc:
        # 关键门禁：本轮双端未全部通过，拒绝下载（旧轮结果不能放行新轮）
        return JSONResponse(
            status_code=409,
            content={
                "detail": str(exc),
                "code": "ROUND_NOT_VERIFIED",
                "round_id": rid,
                "candidate_id": cid,
            },
        )
    data, filename = build_verified_tarball(bundle)
    return Response(
        content=data,
        media_type="application/gzip",
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "X-Round-Id": rid,
            "X-Candidate-Id": cid,
            "X-Verified-Sha256": bundle["candidate"]["source_sha256"],
        },
    )


# ---------------- 值班员：磁盘余量门槛与回收 ----------------

@app.put("/api/workers/{worker_id}/disk-threshold")
@app.post("/api/workers/{worker_id}/disk-threshold")
def api_set_threshold(worker_id: str, req: ThresholdRequest) -> Dict[str, Any]:
    ok, msg = store.set_disk_threshold(worker_id, int(req.min_free_bytes))
    if not ok:
        status = 404 if msg == "未知工作器" else 422
        raise HTTPException(status, msg)
    return {"ok": True, "worker_id": worker_id, "min_free_bytes": req.min_free_bytes}


@app.post("/api/workers/{worker_id}/reclaim", status_code=202)
def api_request_reclaim(worker_id: str, req: ReclaimRequest) -> Dict[str, Any]:
    cmd, msg = store.request_reclaim(worker_id, req.reason or "operator-reclaim")
    if cmd is None:
        status = 404 if msg == "未知工作器" else 409
        raise HTTPException(status, msg)
    return {"ok": True, "command": cmd}


# ---------------- 工作器 API ----------------

@app.post("/api/worker/register")
async def worker_register(request: Request) -> Dict[str, Any]:
    info = await request.json()
    rec = store.register_worker(info or {})
    return {
        "ok": True,
        "worker_id": rec["worker_id"],
        "server_time": store.state_snapshot()["server_time"],
        "command": store.worker_command_for(rec["worker_id"]),
    }


@app.post("/api/worker/heartbeat")
async def worker_heartbeat(request: Request) -> Dict[str, Any]:
    info = await request.json()
    rec = store.heartbeat(info or {})
    return {
        "ok": True,
        "worker_id": rec["worker_id"],
        "command": store.worker_command_for(rec["worker_id"]),
    }


@app.post("/api/worker/claim")
async def worker_claim(request: Request) -> Dict[str, Any]:
    body = await request.json()
    profile = (body or {}).get("profile", "")
    worker_id = (body or {}).get("worker_id", "unknown-worker")
    if profile not in PROFILES:
        raise HTTPException(400, f"未知 profile: {profile}（应为 debian11/debian12）")
    # 认领请求携带的最新磁盘读数并入工作器信息，保证服务端门禁用的是最新值
    disk = (body or {}).get("disk")
    if isinstance(disk, dict):
        store.merge_worker_disk(worker_id, profile, body)
    return store.claim_job(profile, worker_id)


@app.post("/api/worker/commands")
async def worker_commands(request: Request) -> Dict[str, Any]:
    """工作器在试跑期间由独立轮询线程拉取命令（门槛更新/回收），
    使回收不必等待当前试跑结束。"""
    body = await request.json() or {}
    worker_id = body.get("worker_id", "unknown-worker")
    disk = body.get("disk")
    if isinstance(disk, dict):
        store.merge_worker_disk(worker_id, body.get("profile", ""), body)
    return {"ok": True, "command": store.worker_command_for(worker_id)}


@app.post("/api/worker/start")
async def worker_start(request: Request) -> Dict[str, Any]:
    body = await request.json()
    ok = store.start_job(body.get("job_id", ""), body.get("worker_id", "unknown-worker"))
    if not ok:
        raise HTTPException(404, f"任务不存在: {body.get('job_id')}")
    return {"ok": True}


@app.post("/api/worker/result")
async def worker_result(request: Request) -> Dict[str, Any]:
    raw = await request.body()
    try:
        result = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise HTTPException(400, f"结果不是合法 JSON: {exc}")
    ok, msg = store.submit_result(result)
    if not ok:
        raise HTTPException(409 if "不一致" in msg or "拒绝" in msg else 404, msg)
    return {"ok": True}


@app.post("/api/worker/reclaim-result")
async def worker_reclaim_result(request: Request) -> Dict[str, Any]:
    body = await request.json()
    ok, msg = store.submit_reclaim_result(body or {})
    if not ok:
        raise HTTPException(404, msg)
    return {"ok": True, "reclaim_id": (body or {}).get("reclaim_id")}


@app.get("/api/openapi.json", include_in_schema=False)
def openapi_custom() -> Dict[str, Any]:
    return app.openapi()

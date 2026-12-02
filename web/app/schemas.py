"""请求体模型。"""
from __future__ import annotations

from typing import Dict, List, Optional

from pydantic import BaseModel, Field


class CreateRoundRequest(BaseModel):
    candidate_ids: List[str] = Field(default_factory=list, min_length=1)
    # {candidate_id: {"debian11": 延迟秒, "debian12": 延迟秒}}
    delays: Dict[str, Dict[str, float]] = Field(default_factory=dict)


class ClaimRequest(BaseModel):
    profile: str
    worker_id: str = "unknown-worker"


class JobDelayRequest(BaseModel):
    delay_seconds: float = Field(ge=0, le=120)


class StartRequest(BaseModel):
    job_id: str
    worker_id: str = "unknown-worker"


class ThresholdRequest(BaseModel):
    # 试跑盘最低可用余量（字节）；0–1 TiB，服务端再次校验
    min_free_bytes: int = Field(ge=0, le=1024 * 1024 * 1024 * 1024)


class ReclaimRequest(BaseModel):
    reason: Optional[str] = Field(default="operator-reclaim", max_length=200)


class WorkerInfo(BaseModel):
    # 工作器上报的环境信息结构较自由，整体接收为字典
    model_config = {"extra": "allow"}
    worker_id: Optional[str] = None
    profile: Optional[str] = None

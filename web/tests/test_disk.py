"""
磁盘余量门槛 / 暂停接单 / 回收链路测试。

覆盖：
  * 工作器上报磁盘读数后网页快照的展示字段；
  * 门槛设置 → 余量不足/读不到 → 认领被兜底拦截，任务保持 queued、attempts 不变；
  * 回收命令经心跳命令通道下发、结果回传（含逐项明细/失败项）；
  * 回收后余量达标自动恢复接单；
  * worker/diskspace.py 的本机回收安全语义：只清带标记目录、在用目录保留
    （即使租约过期）、越界符号链接跳过、故障注入控制文件。
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

WEB_DIR = Path(__file__).resolve().parents[1]
ROOT = WEB_DIR.parent
sys.path.insert(0, str(WEB_DIR))
sys.path.insert(0, str(ROOT / "worker"))

from app.main import app, store  # noqa: E402
import diskspace  # noqa: E402

V1 = "gw-inspect-v1-stable"
WID = "w-disk-test"


@pytest.fixture(scope="module")
def client():
    with TestClient(app) as c:
        yield c


@pytest.fixture(autouse=True)
def reset_store():
    store.rounds.clear()
    store.workers.clear()
    store.current_round_id = None
    store.disk_thresholds.clear()
    store.reclaim_pending.clear()
    store.reclaim_results.clear()
    yield


def _register(client: TestClient, disk: dict, min_free: int = 64 * 1024 * 1024,
              accepting: bool = True, reason: str = "") -> dict:
    payload = {
        "worker_id": WID,
        "profile": "debian12",
        "cc": "gcc",
        "gcc": {"version": "gcc (test) 12.2", "ok": True},
        "os": {"pretty_name": "Debian GNU/Linux 12 (bookworm)"},
        "work_root": "/tmp/gsb-runs",
        "disk": disk,
        "min_free_bytes": min_free,
        "accepting_jobs": accepting,
        "pause_reason": reason,
        "pause_reason_text": reason,
        "active_job_ids": [],
    }
    resp = client.post("/api/worker/register", json=payload)
    assert resp.status_code == 200, resp.text
    return resp.json()


def _disk(free: int, total: int = 1024 * 1024 * 1024, readable: bool = True,
          error: str = "") -> dict:
    if not readable:
        return {"path": "/tmp/gsb-runs", "readable": False, "total_bytes": 0,
                "used_bytes": 0, "free_bytes": 0, "error": error or "boom",
                "measured_at": "2026-12-02T00:00:00.000Z"}
    return {"path": "/tmp/gsb-runs", "readable": True, "total_bytes": total,
            "used_bytes": total - free, "free_bytes": free,
            "free_override": False, "error": "",
            "measured_at": "2026-12-02T00:00:00.000Z"}


def _get_worker(client: TestClient) -> dict:
    st = client.get("/api/state").json()
    return next(w for w in st["workers"] if w["worker_id"] == WID)


# ---------------- 网页侧门槛与暂停 ----------------

def test_disk_snapshot_and_healthy_worker_accepts(client: TestClient):
    _register(client, _disk(500 * 1024 * 1024), min_free=64 * 1024 * 1024)
    w = _get_worker(client)
    assert w["disk"]["readable"] is True
    assert w["disk"]["free_bytes"] == 500 * 1024 * 1024
    assert w["min_free_bytes"] == 64 * 1024 * 1024
    assert w["paused"] is False and w["accepting_jobs"] is True
    assert w["last_reclaim"] is None


def test_threshold_pauses_worker_and_claim_is_blocked_without_attempts(client: TestClient):
    _register(client, _disk(10 * 1024 * 1024))  # 10 MiB 可用
    rnd = client.post("/api/rounds", json={"candidate_ids": [V1]}).json()["round"]
    job_before = rnd["jobs"][0]
    assert job_before["status"] == "queued" and job_before["attempts"] == 0

    # 门槛抬到 100 MiB → 服务端判定暂停
    resp = client.put(f"/api/workers/{WID}/disk-threshold",
                      json={"min_free_bytes": 100 * 1024 * 1024})
    assert resp.status_code == 200
    w = _get_worker(client)
    assert w["paused"] is True and w["accepting_jobs"] is False
    assert w["pause_reason"] == "below-threshold"
    assert "低于门槛" in w["pause_reason_text"]

    # 认领被兜底拦截：不派发、attempts 不增加
    claimed = client.post("/api/worker/claim",
                          json={"profile": "debian12", "worker_id": WID,
                                "disk": _disk(10 * 1024 * 1024),
                                "min_free_bytes": 100 * 1024 * 1024,
                                "accepting_jobs": False}).json()
    assert claimed["paused"] is True and claimed["job"] is None
    detail = client.get(f"/api/rounds/{rnd['id']}").json()["round"]
    job_after = next(j for j in detail["jobs"] if j["id"] == job_before["id"])
    assert job_after["status"] == "queued" and job_after["attempts"] == 0


def test_unreadable_disk_pauses(client: TestClient):
    _register(client, _disk(0, readable=False, error="statvfs EIO"),
              accepting=False, reason="disk-unreadable")
    w = _get_worker(client)
    assert w["paused"] is True
    assert w["pause_reason"] == "disk-unreadable"
    claimed = client.post("/api/worker/claim",
                          json={"profile": "debian12", "worker_id": WID,
                                "disk": _disk(500 * 1024 * 1024),
                                "min_free_bytes": 64 * 1024 * 1024,
                                "accepting_jobs": True}).json()
    # 认领请求带了可读的新读数 → 恢复派发路径（此处无排队任务，job=None 且不 paused）
    assert claimed.get("paused") is not True


def test_threshold_validation_and_unknown_worker(client: TestClient):
    _register(client, _disk(10 * 1024 * 1024))
    bad = client.put(f"/api/workers/{WID}/disk-threshold",
                     json={"min_free_bytes": 2 * 1024 * 1024 * 1024 * 1024})
    assert bad.status_code == 422
    miss = client.put("/api/workers/nope/disk-threshold",
                      json={"min_free_bytes": 1024})
    assert miss.status_code == 404
    rec = client.post("/api/workers/nope/reclaim", json={"reason": "x"})
    assert rec.status_code == 404


# ---------------- 回收命令通道与结果 ----------------

def test_reclaim_command_delivery_result_and_auto_resume(client: TestClient):
    # 初始：余量 10 MiB、门槛 100 MiB → 暂停
    _register(client, _disk(10 * 1024 * 1024), min_free=100 * 1024 * 1024,
              accepting=False, reason="below-threshold")
    client.post("/api/rounds", json={"candidate_ids": [V1]})

    # 发起回收
    rec = client.post(f"/api/workers/{WID}/reclaim", json={"reason": "operator-reclaim"})
    assert rec.status_code == 202
    reclaim_id = rec.json()["command"]["reclaim_id"]

    # 回收进行中重复发起 → 409
    again = client.post(f"/api/workers/{WID}/reclaim", json={})
    assert again.status_code == 409

    # 心跳响应里应携带回收命令与门槛
    hb = client.post("/api/worker/heartbeat", json={
        "worker_id": WID, "profile": "debian12",
        "disk": _disk(10 * 1024 * 1024),
        "min_free_bytes": 100 * 1024 * 1024,
        "accepting_jobs": False, "reclaim_running": True,
    }).json()
    assert hb["command"]["reclaim"]["reclaim_id"] == reclaim_id
    assert hb["command"]["min_free_bytes"] == 100 * 1024 * 1024

    # 工作器回传回收结果：清理 2 个、保留 1 个在用、1 个失败；回收后余量 200 MiB
    report = {
        "reclaim_id": reclaim_id,
        "worker_id": WID,
        "reason": "operator-reclaim",
        "work_root": "/tmp/gsb-runs",
        "reclaimed_count": 2,
        "reclaimed_bytes": 20 * 1024 * 1024,
        "kept_active_count": 1,
        "kept_active_bytes": 4096,
        "duration_ms": 123,
        "before": _disk(10 * 1024 * 1024),
        "after": _disk(200 * 1024 * 1024),
        "items": [
            {"name": "J-aaaa", "action": "reclaimed", "bytes": 10 * 1024 * 1024,
             "reason": "本机已不再使用的试跑目录，已清理"},
            {"name": "J-bbbb", "action": "reclaimed", "bytes": 10 * 1024 * 1024,
             "reason": "本机已不再使用的试跑目录，已清理"},
            {"name": "J-cccc", "action": "kept-active", "bytes": 4096,
             "reason": "试跑仍在本机执行中，保留（不因租约过期而清理）"},
            {"name": "J-dddd", "action": "failed", "bytes": 0,
             "reason": "清理失败: Permission denied"},
        ],
        "errors": ["J-dddd: Permission denied"],
        "finished_at": "2026-12-02T00:01:00.000Z",
    }
    rr = client.post("/api/worker/reclaim-result", json=report)
    assert rr.status_code == 200 and rr.json()["reclaim_id"] == reclaim_id

    w = _get_worker(client)
    assert w["reclaim_running"] is False and w["reclaim_pending"] is False
    last = w["last_reclaim"]
    assert last["reclaim_id"] == reclaim_id
    assert last["reclaimed_count"] == 2
    assert {it["action"] for it in last["items"]} == {"reclaimed", "kept-active", "failed"}
    assert any("Permission denied" in e for e in last["errors"])

    # 余量恢复到门槛以上 → 自动恢复接单，排队任务可被认领且 attempts 计为 1
    claimed = client.post("/api/worker/claim",
                          json={"profile": "debian12", "worker_id": WID,
                                "disk": _disk(200 * 1024 * 1024),
                                "min_free_bytes": 100 * 1024 * 1024,
                                "accepting_jobs": True}).json()
    assert claimed.get("paused") is not True and claimed["job"] is not None
    assert claimed["job"]["candidate_id"] == V1


def test_reclaim_command_ttl_expires_for_offline_worker(client: TestClient):
    from app import store as store_mod
    _register(client, _disk(10 * 1024 * 1024))
    rec = client.post(f"/api/workers/{WID}/reclaim", json={}).json()["command"]
    # 模拟命令滞留超过 TTL（工作器离线未取走）
    pending = store_mod.store.reclaim_pending[WID]
    pending["requested_ts"] = pending["requested_ts"] - (store_mod.RECLAIM_COMMAND_TTL + 5)
    # 命令通道刷新后应自动撤销，允许重新发起
    assert store_mod.store.worker_command_for(WID) is None or \
        "reclaim" not in (store_mod.store.worker_command_for(WID) or {})
    again = client.post(f"/api/workers/{WID}/reclaim", json={})
    assert again.status_code == 202
    assert again.json()["command"]["reclaim_id"] != rec["reclaim_id"]


# ---------------- 工作器本机回收语义（diskspace.py） ----------------

def _make_trial_dir(root: str, name: str, job_id: str, payload: bytes = b"x") -> str:
    d = os.path.join(root, name)
    os.makedirs(d, exist_ok=True)
    with open(os.path.join(d, diskspace.GSB_TRIAL_MARKER), "w", encoding="utf-8") as fh:
        json.dump({"job_id": job_id, "round_id": "R-x", "candidate_id": V1,
                   "profile": "debian12"}, fh)
    with open(os.path.join(d, "artifact.bin"), "wb") as fh:
        fh.write(payload)
    return d


def test_reclaim_keeps_active_even_with_expired_lease_and_skips_foreign(monkeypatch):
    with tempfile.TemporaryDirectory() as root:
        monkeypatch.setenv("GSB_DISK_FAULTS", "1")
        _make_trial_dir(root, "J-old1", "J-old1", b"a" * 3000)
        _make_trial_dir(root, "J-old2", "J-old2", b"b" * 2000)
        active = _make_trial_dir(root, "J-run", "J-run", b"c" * 1000)
        # 非平台目录：无标记，必须跳过
        foreign = os.path.join(root, "important-notes")
        os.makedirs(foreign)
        with open(os.path.join(foreign, "keep.txt"), "w") as fh:
            fh.write("do not touch")
        # 越界符号链接：必须跳过且不删除链接目标
        outside = tempfile.mkdtemp()
        with open(os.path.join(outside, "secret"), "w") as fh:
            fh.write("secret")
        os.symlink(outside, os.path.join(root, "evil-link"))

        report = diskspace.reclaim_workdir(root, active_job_ids={"J-run"},
                                           reason="unit-test")
        actions = {it["name"]: it["action"] for it in report["items"]}
        assert actions["J-old1"] == "reclaimed"
        assert actions["J-old2"] == "reclaimed"
        # 租约过期与否无关：只要本机仍标记在用就保留
        assert actions["J-run"] == "kept-active"
        assert os.path.isdir(active)
        assert actions["important-notes"] == "skipped"
        assert os.path.isdir(foreign)
        assert actions["evil-link"] == "skipped"
        assert os.path.isfile(os.path.join(outside, "secret"))
        assert report["reclaimed_count"] == 2
        assert report["reclaimed_bytes"] >= 5000
        assert report["kept_active_count"] == 1
        assert report["errors"] == []


def test_disk_measure_fault_injection(monkeypatch):
    with tempfile.TemporaryDirectory() as root:
        monkeypatch.setenv("GSB_DISK_FAULTS", "1")
        # 默认真实读数
        d0 = diskspace.measure_disk(root)
        assert d0["readable"] is True and d0["free_bytes"] > 0

        # 覆盖可用量
        with open(os.path.join(root, diskspace.FREE_BYTES_FILE), "w") as fh:
            fh.write("1048576")
        d1 = diskspace.measure_disk(root)
        assert d1["readable"] is True and d1["free_bytes"] == 1048576
        assert d1["free_override"] is True

        # 模拟读不到
        with open(os.path.join(root, diskspace.FORCE_ERROR_FILE), "w") as fh:
            fh.write("x")
        d2 = diskspace.measure_disk(root)
        assert d2["readable"] is False and d2["error"]

    # 关闭故障注入后控制文件完全不参与逻辑
    with tempfile.TemporaryDirectory() as root:
        monkeypatch.delenv("GSB_DISK_FAULTS", raising=False)
        with open(os.path.join(root, diskspace.FORCE_ERROR_FILE), "w") as fh:
            fh.write("x")
        d3 = diskspace.measure_disk(root)
        assert d3["readable"] is True


def test_reclaim_realtime_callback_protects_newly_claimed_job():
    """回收开始后新认领的试跑（不在初始快照里）也要靠实时回调保留。"""
    with tempfile.TemporaryDirectory() as root:
        _make_trial_dir(root, "J-old", "J-old", b"x" * 100)
        _make_trial_dir(root, "J-new", "J-new", b"y" * 100)
        # 初始快照为空（J-new 在回收扫描期间才认领），实时回调判定其在用
        report = diskspace.reclaim_workdir(
            root, active_job_ids=set(),
            is_active=lambda name: name == "J-new")
        actions = {it["name"]: it["action"] for it in report["items"]}
        assert actions["J-old"] == "reclaimed"
        assert actions["J-new"] == "kept-active"
        assert os.path.isdir(os.path.join(root, "J-new"))


def test_reclaim_reports_failed_item(monkeypatch):
    with tempfile.TemporaryDirectory() as root:
        monkeypatch.setenv("GSB_DISK_FAULTS", "1")
        target = _make_trial_dir(root, "J-locked", "J-locked")
        os.chmod(target, 0o500)  # 只读目录，rmtree 在非 root 下应失败
        try:
            report = diskspace.reclaim_workdir(root, active_job_ids=set())
        finally:
            os.chmod(target, 0o700)
        actions = {it["name"]: it["action"] for it in report["items"]}
        if os.geteuid() != 0:
            assert actions.get("J-locked") == "failed"
            assert report["errors"]
        else:
            # root 下权限位拦不住，至少保证流程不报错
            assert actions.get("J-locked") == "reclaimed"

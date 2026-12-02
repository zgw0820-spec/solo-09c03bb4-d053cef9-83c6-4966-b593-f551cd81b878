"""
API 级自测：用 FastAPI TestClient 驱动完整的“建轮次 → 工作器认领 → 回传结果
→ 双端判定 → 下载门禁”链路。工作器结果为合成的结构化结果（不依赖编译器），
真实 GCC 编译/样例执行由 scripts/e2e_smoke.py 与 scripts/selfcheck.sh 覆盖。

运行：
  cd /workspace/web && /workspace/.venv/bin/python -m pytest tests/ -q
"""
from __future__ import annotations

import gzip
import hashlib
import io
import sys
import tarfile
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

WEB_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(WEB_DIR))

from app.main import app, store  # noqa: E402

V1 = "gw-inspect-v1-stable"
V2 = "gw-inspect-v2-pidfd"
V3 = "gw-inspect-v3-boundary-bug"
PROFILES = ("debian11", "debian12")


@pytest.fixture(scope="module")
def client():
    with TestClient(app) as c:
        yield c


@pytest.fixture(autouse=True)
def reset_store():
    # 每个用例独立的内存状态，避免轮次/任务跨用例污染全局认领队列
    store.rounds.clear()
    store.workers.clear()
    store.current_round_id = None
    yield


def _pass_result(job: dict) -> dict:
    return {
        "job_id": job["job_id"],
        "round_id": job["round_id"],
        "candidate_id": job["candidate"]["id"],
        "profile": job["profile"],
        "worker_id": f"worker-{job['profile']}",
        "ok": True,
        "started_at": "2026-12-02T00:00:00.000Z",
        "finished_at": "2026-12-02T00:00:01.000Z",
        "duration_ms": 1200,
        "delay_seconds": job.get("delay_seconds", 0),
        "delay_applied_ms": int(job.get("delay_seconds", 0) * 1000),
        "gcc": {"cc": "gcc", "version": f"gcc ({job['profile']}-test) 10.0", "major": 10},
        "compile": {"ok": True, "rc": 0, "stderr": "", "stdout": "", "duration_ms": 800},
        "samples": [{"id": "normal", "passed": True, "skipped": False, "reasons": []}],
        "counts": {"total": 9, "passed": 9, "failed": 0, "skipped": 0},
        "failure_reasons": [],
    }


def _fail_result(job: dict, reason: str) -> dict:
    r = _pass_result(job)
    r["ok"] = False
    r["counts"] = {"total": 9, "passed": 8, "failed": 1, "skipped": 0}
    r["failure_reasons"] = [f"[{job['profile']}] {reason}"]
    r["compile"] = {"ok": False, "rc": 1, "stderr": reason, "stdout": "", "duration_ms": 100}
    return r


def _create_round(client: TestClient, cids, delays=None) -> dict:
    resp = client.post("/api/rounds", json={"candidate_ids": cids, "delays": delays or {}})
    assert resp.status_code == 201, resp.text
    return resp.json()["round"]


def _drive_round_full(client: TestClient, rid: str, outcomes: dict) -> None:
    """认领该轮在两个 profile 上的全部任务，按候选×环境决定回传通过/失败。

    outcomes: {candidate_id: {"debian11": "pass"|"fail", "debian12": ...}}
    """
    for profile in PROFILES:
        for _ in range(50):  # 安全上限
            claimed = client.post("/api/worker/claim",
                                  json={"profile": profile, "worker_id": f"w-{profile}"}).json()
            job = claimed.get("job")
            if job is None:
                break
            assert job["round_id"] == rid
            client.post("/api/worker/start",
                        json={"job_id": job["job_id"], "worker_id": f"w-{profile}"})
            cid = job["candidate"]["id"]
            oc = outcomes[cid][profile]
            result = _pass_result(job) if oc == "pass" else _fail_result(job, f"合成失败：{cid}@{profile}")
            resp = client.post("/api/worker/result", json=result)
            assert resp.status_code == 200, resp.text


def test_health_and_catalog(client: TestClient):
    h = client.get("/api/health")
    assert h.status_code == 200 and h.json()["ok"] is True
    cats = client.get("/api/candidates").json()["candidates"]
    ids = {c["id"] for c in cats}
    assert {V1, V2, V3} <= ids
    for c in cats:
        assert c["sample_count"] >= 9
        assert len(c["source_sha256"]) == 64
    src = client.get(f"/api/candidates/{V1}/source").json()
    assert "int main" in src["source_code"]
    assert src["source_sha256"] == hashlib.sha256(src["source_code"].encode()).hexdigest()
    assert client.get("/api/candidates/nope/source").status_code == 404


def test_create_round_validation(client: TestClient):
    assert client.post("/api/rounds", json={"candidate_ids": []}).status_code == 422
    r = client.post("/api/rounds", json={"candidate_ids": ["does-not-exist"]})
    assert r.status_code == 404


def test_round_isolation_and_download_gate(client: TestClient):
    # 轮次 A：V1 双端通过 → 可下载，包内容完整
    ra = _create_round(client, [V1])
    rid_a = ra["id"]
    _drive_round_full(client, rid_a, {V1: {"debian11": "pass", "debian12": "pass"}})
    dl_a = client.get(f"/api/rounds/{rid_a}/candidates/{V1}/download")
    assert dl_a.status_code == 200, dl_a.text
    assert dl_a.headers["content-type"] == "application/gzip"
    assert dl_a.content[:2] == b"\x1f\x8b"
    assert dl_a.headers["x-round-id"] == rid_a
    tf = tarfile.open(fileobj=io.BytesIO(gzip.decompress(dl_a.content)), mode="r:")
    names = tf.getnames()
    assert any(n.endswith("gw_inspect.c") for n in names)
    assert any(n.endswith("VERIFIED.txt") for n in names)
    assert any(n.endswith("samples.json") for n in names)
    verified = tf.extractfile([n for n in names if n.endswith("VERIFIED.txt")][0]).read().decode()
    assert rid_a in verified and "Debian 11" in verified and "Debian 12" in verified

    # 轮次 B：同一候选新建、尚未试跑 → 即使 A 已通过，B 的下载必须 409
    rb = _create_round(client, [V1])
    rid_b = rb["id"]
    dl_b_pending = client.get(f"/api/rounds/{rid_b}/candidates/{V1}/download")
    assert dl_b_pending.status_code == 409
    body = dl_b_pending.json()
    assert body["code"] == "ROUND_NOT_VERIFIED" and body["round_id"] == rid_b

    # 历史轮 A 的下载仍有效（旧轮自身记录），但不能替新轮 B 放行
    assert client.get(f"/api/rounds/{rid_a}/candidates/{V1}/download").status_code == 200

    # B 完成双端通过后才放行
    _drive_round_full(client, rid_b, {V1: {"debian11": "pass", "debian12": "pass"}})
    assert client.get(f"/api/rounds/{rid_b}/candidates/{V1}/download").status_code == 200


def test_per_candidate_independent_gating_while_other_running(client: TestClient):
    # 同一轮含 V1/V2；只把 V1 的两个任务结果写入存储，V2 保持排队
    r = _create_round(client, [V1, V2])
    rid = r["id"]
    rnd = store.rounds[rid]
    for job in list(rnd["jobs"].values()):
        if job["candidate_id"] == V1:
            payload = {
                "job_id": job["id"], "round_id": rid, "candidate_id": V1,
                "profile": job["profile"],
                "candidate": {"id": V1, "name": "x"},
                "delay_seconds": 0,
            }
            ok, msg = store.submit_result(_pass_result(payload))
            assert ok, msg
    detail = client.get(f"/api/rounds/{rid}").json()["round"]
    assert detail["verdicts"][V1]["state"] == "compatible"
    assert detail["verdicts"][V2]["state"] == "running"  # 另一份还在试跑/排队
    # V1 立即可以下载，不必等 V2
    assert client.get(f"/api/rounds/{rid}/candidates/{V1}/download").status_code == 200
    # V2 仍锁定
    assert client.get(f"/api/rounds/{rid}/candidates/{V2}/download").status_code == 409

    # V2 双端失败后判定不兼容，依然锁定，且原因可见
    _drive_round_full(client, rid, {
        V1: {"debian11": "pass", "debian12": "pass"},
        V2: {"debian11": "fail", "debian12": "pass"},
    })
    detail2 = client.get(f"/api/rounds/{rid}").json()["round"]
    assert detail2["verdicts"][V2]["state"] == "incompatible"
    assert client.get(f"/api/rounds/{rid}/candidates/{V2}/download").status_code == 409
    reasons = " ".join(detail2["verdicts"][V2]["reasons"])
    assert "合成失败" in reasons


def test_one_side_failure_makes_incompatible(client: TestClient):
    r = _create_round(client, [V2])
    rid = r["id"]
    _drive_round_full(client, rid, {
        V2: {"debian11": "fail", "debian12": "pass"},
    })
    verdict = client.get(f"/api/rounds/{rid}").json()["round"]["verdicts"][V2]
    assert verdict["state"] == "incompatible" and verdict["downloadable"] is False
    assert any("合成失败" in x for x in verdict["reasons"])
    assert client.get(f"/api/rounds/{rid}/candidates/{V2}/download").status_code == 409


def test_delay_control_and_result_round_guard(client: TestClient):
    r = _create_round(client, [V3], delays={V3: {"debian11": 3, "debian12": 0}})
    rid = r["id"]
    detail = client.get(f"/api/rounds/{rid}").json()["round"]
    j11 = next(j for j in detail["jobs"] if j["profile"] == "debian11")
    assert j11["delay_seconds"] == 3
    # 排队中可改
    resp = client.patch(f"/api/jobs/{j11['id']}/delay", json={"delay_seconds": 7})
    assert resp.status_code == 200
    detail2 = client.get(f"/api/rounds/{rid}").json()["round"]
    assert next(j for j in detail2["jobs"] if j["id"] == j11["id"])["delay_seconds"] == 7
    # 越界 → 422
    assert client.patch(f"/api/jobs/{j11['id']}/delay", json={"delay_seconds": 999}).status_code == 422

    # 认领并完成后，再改延迟应被拒绝（409）
    claimed = client.post("/api/worker/claim", json={"profile": "debian11", "worker_id": "w-delay"}).json()["job"]
    assert claimed["job_id"] == j11["id"]
    client.post("/api/worker/result", json=_fail_result(claimed, "边界样例不符"))
    patch_after = client.patch(f"/api/jobs/{j11['id']}/delay", json={"delay_seconds": 1})
    assert patch_after.status_code == 409

    # 串轮结果必须被拒绝：拿另一个轮次的任务 id，却谎报 round_id
    other = _create_round(client, [V1])
    other_detail = client.get(f"/api/rounds/{other['id']}").json()["round"]
    target_job = next(j for j in other_detail["jobs"] if j["profile"] == "debian12")
    forged = {
        "job_id": target_job["id"],
        "round_id": "R-FORGED-ROUND",
        "candidate_id": V1,
        "profile": "debian12",
        "ok": True,
        "counts": {"total": 9, "passed": 9, "failed": 0, "skipped": 0},
        "failure_reasons": [],
    }
    resp = client.post("/api/worker/result", json=forged)
    assert resp.status_code == 409

    # 未知任务结果 → 404
    resp = client.post("/api/worker/result", json={"job_id": "J-NOPE", "round_id": rid, "ok": True})
    assert resp.status_code == 404


def test_worker_registration_and_bad_profile(client: TestClient):
    resp = client.post("/api/worker/register", json={
        "worker_id": "w-test-11", "profile": "debian11",
        "gcc": {"version": "gcc (Debian 10.2.1-6) 10.2.1"},
        "os": {"pretty_name": "Debian GNU/Linux 11 (bullseye)"},
    })
    assert resp.status_code == 200
    st = client.get("/api/state").json()
    w = next(w for w in st["workers"] if w["worker_id"] == "w-test-11")
    assert w["online"] is True and "10.2.1" in w["gcc"]["version"]
    assert client.post("/api/worker/claim", json={"profile": "freebsd", "worker_id": "x"}).status_code == 400

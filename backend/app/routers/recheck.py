"""批量续查 / 异常告警续办接口。

主契约（前端控制台与验收脚本使用）：

- GET  /api/recheck/scenario                 场景全量快照（批次/受理单/取证事实/更正/告警/事件/校验项）
- GET  /api/recheck/targets                  可多选凭证（V1/V2 纳入 14:00 本轮，V3 16:00 排除）
- POST /api/recheck/reset                    重置场景
- POST /api/recheck/batches                  一次提交多条批量续查 {"cert_keys": ["V1","V2"]}
- POST /api/recheck/issuer/late-response     模拟颁发方晚到可用结论
- POST /api/recheck/issuer/recover           模拟颁发方回执链路恢复
- POST /api/recheck/corrections/deliver      向 V1 送达颁发方更正
- POST /api/recheck/alerts/{ref}/accept       告警受理（提供原证明与历史证明有效期）
- POST /api/recheck/alerts/{ref}/handle      按受理单回查并以原受理号续办（核心办结）
- POST /api/recheck/run-script               一键按叙事顺序回放完整场景

同时提供贴近既有资源路由命名的别名，便于从 ocsp / alert 模块侧驱动同一工作流。
"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Body, HTTPException

from app.services.recheck import recheck_workflow

router = APIRouter(prefix="/api", tags=["在线验证批量续查"])


def _payload(body: Any) -> dict[str, Any]:
    return body if isinstance(body, dict) else {}


def _result(snapshot: dict[str, Any] | None, message: str) -> dict[str, Any]:
    if snapshot is None:
        return {"ok": False, "message": message}
    return {"ok": True, "message": message, "snapshot": snapshot}


@router.get("/recheck/scenario")
def get_scenario() -> dict[str, Any]:
    return recheck_workflow.snapshot()


@router.get("/recheck/targets")
def get_targets() -> dict[str, Any]:
    return {"ok": True, "items": recheck_workflow.targets()}


@router.post("/recheck/reset")
def reset_scenario() -> dict[str, Any]:
    return {"ok": True, "message": "批量续查场景已重置为初始状态", "snapshot": recheck_workflow.reset()}


@router.post("/recheck/batches")
def submit_batch(body: dict[str, Any] = Body(default_factory=dict)) -> dict[str, Any]:
    payload = _payload(body)
    keys = payload.get("cert_keys") or payload.get("certKeys") or payload.get("certs") \
        or payload.get("certificates") or payload.get("keys") or payload.get("证书")
    snapshot, message = recheck_workflow.submit_batch(
        keys,
        operator=payload.get("operator") or payload.get("提交人"),
        note=payload.get("note") or payload.get("备注"),
        strict_round=bool(payload.get("strict_round", True)),
    )
    return _result(snapshot, message)


@router.post("/recheck/issuer/late-response")
def issuer_late_response(body: dict[str, Any] = Body(default_factory=dict)) -> dict[str, Any]:
    payload = _payload(body)
    cert_key = payload.get("cert_key") or payload.get("certKey") or payload.get("证书标签") or "V2"
    snapshot, message = recheck_workflow.simulate_late_proof(str(cert_key))
    return _result(snapshot, message)


@router.post("/recheck/issuer/recover")
def issuer_recover(body: dict[str, Any] = Body(default_factory=dict)) -> dict[str, Any]:
    payload = _payload(body)
    cert_key = payload.get("cert_key") or payload.get("certKey") or payload.get("证书标签") or "V2"
    snapshot, message = recheck_workflow.recover_issuer_channel(str(cert_key))
    return _result(snapshot, message)


@router.post("/recheck/corrections/deliver")
def deliver_correction(body: dict[str, Any] = Body(default_factory=dict)) -> dict[str, Any]:
    payload = _payload(body)
    cert_key = payload.get("cert_key") or payload.get("certKey") or payload.get("证书标签") or "V1"
    snapshot, message = recheck_workflow.deliver_correction(
        str(cert_key), operator=payload.get("operator") or payload.get("送达人")
    )
    return _result(snapshot, message)


@router.post("/recheck/alerts/{alert_ref}/accept")
def accept_alert(alert_ref: str, body: dict[str, Any] = Body(default_factory=dict)) -> dict[str, Any]:
    payload = _payload(body)
    ref = payload.get("alert_no") or payload.get("alert_id") or alert_ref
    snapshot, message = recheck_workflow.accept_alert(ref, operator=payload.get("operator"))
    return _result(snapshot, message)


@router.post("/recheck/alerts/{alert_ref}/handle")
def handle_alert(alert_ref: str, body: dict[str, Any] = Body(default_factory=dict)) -> dict[str, Any]:
    payload = _payload(body)
    ref = payload.get("alert_no") or payload.get("alert_id") or alert_ref
    snapshot, message = recheck_workflow.handle_alert(ref, operator=payload.get("operator"))
    return _result(snapshot, message)


@router.post("/recheck/run-script")
def run_script() -> dict[str, Any]:
    snapshot = recheck_workflow.run_script()
    return {"ok": True, "message": "已按验收叙事完成完整场景回放", "snapshot": snapshot}


# ----------------------------------------------------------------- 兼容别名
@router.get("/ocsp/recheck-scenario")
@router.get("/ocsp/recheck")
def ocsp_recheck_scenario() -> dict[str, Any]:
    return recheck_workflow.snapshot()


@router.post("/ocsp/batch-recheck")
@router.post("/ocsp/recheck")
@router.post("/recheck/batch")
def ocsp_batch_recheck(body: dict[str, Any] = Body(default_factory=dict)) -> dict[str, Any]:
    return submit_batch(body)


@router.post("/alert/{alert_id:int}/accept")
def alert_accept_alias(alert_id: int, body: dict[str, Any] = Body(default_factory=dict)) -> dict[str, Any]:
    snapshot, message = recheck_workflow.accept_alert(alert_id)
    return _result(snapshot, message)


@router.post("/alert/{alert_id:int}/retry")
@router.post("/alert/{alert_id:int}/continue")
@router.post("/alert/{alert_id:int}/recheck")
def alert_retry_alias(alert_id: int, body: dict[str, Any] = Body(default_factory=dict)) -> dict[str, Any]:
    snapshot, message = recheck_workflow.handle_alert(alert_id)
    if snapshot is None:
        raise HTTPException(status_code=404, detail=message)
    return {"ok": True, "message": message, "snapshot": snapshot}

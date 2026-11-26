"""交付工作流接口：解析产物登记、实际列校验回执、投递申请、写入与查收。

所有接口都围绕「实际解析产物 + 轮次 + 回执」展开，修复把契约约定列
当作实际解析产物、只含 id 候选被误判通过并送出的缺陷。
"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter
from pydantic import BaseModel, Field

from app.services.delivery_workflow import delivery_workflow as workflow

router = APIRouter(prefix="/api/delivery-workflow", tags=["交付工作流"])


class ArtifactPayload(BaseModel):
    contract_no: str
    columns: list[str] = Field(default_factory=list)
    rows: list[dict[str, Any]] = Field(default_factory=list)
    created_at: str
    artifact_id: str = ""
    intake_batch: str = ""


class ValidatePayload(BaseModel):
    artifact_id: str
    check_time: str


class DeliveryRequestPayload(BaseModel):
    contract_no: str
    target_path: str
    output_format: str
    created_at: str
    artifact_id: str = ""
    receipt_id: str = ""
    request_id: str = ""


class SendPayload(BaseModel):
    request_id: str
    deliver_time: str
    simulate_interrupt: bool = False


class ReconcilePayload(BaseModel):
    request_id: str
    actually_written: bool
    reconcile_time: str


def _wrap(ok: bool, message: str, data: Any = None) -> dict[str, Any]:
    return {"ok": ok, "message": message, "data": data}


@router.post("/artifacts")
def register_artifact(payload: ArtifactPayload) -> dict[str, Any]:
    ok, msg, artifact = workflow.register_artifact(
        payload.contract_no, payload.columns, payload.rows, payload.created_at,
        artifact_id=payload.artifact_id, intake_batch=payload.intake_batch)
    return _wrap(ok, msg, artifact.to_dict() if artifact else None)


@router.get("/artifacts")
def list_artifacts(contract_no: str = "") -> dict[str, Any]:
    artifacts = workflow.list_artifacts(contract_no)
    return _wrap(True, "ok", [a.to_dict() for a in artifacts])


@router.post("/validate")
def validate_artifact(payload: ValidatePayload) -> dict[str, Any]:
    ok, msg, receipt = workflow.validate_artifact(
        payload.artifact_id, payload.check_time)
    return _wrap(ok, msg, receipt.to_dict() if receipt else None)


@router.get("/receipts/{receipt_id}")
def get_receipt(receipt_id: str) -> dict[str, Any]:
    receipt = workflow.get_receipt(receipt_id)
    if receipt is None:
        return _wrap(False, f"回执 {receipt_id} 不存在")
    return _wrap(True, "ok", receipt.to_dict())


@router.post("/requests")
def request_delivery(payload: DeliveryRequestPayload) -> dict[str, Any]:
    ok, msg, req = workflow.request_delivery(
        payload.contract_no, payload.target_path, payload.output_format,
        payload.created_at, artifact_id=payload.artifact_id,
        receipt_id=payload.receipt_id, request_id=payload.request_id)
    return _wrap(ok, msg, req.to_dict() if req else None)


@router.get("/requests")
def list_requests(contract_no: str = "") -> dict[str, Any]:
    reqs = workflow.list_requests(contract_no)
    return _wrap(True, "ok", [r.to_dict() for r in reqs])


@router.post("/send")
def send_delivery(payload: SendPayload) -> dict[str, Any]:
    ok, msg, req = workflow.send_delivery(
        payload.request_id, payload.deliver_time,
        simulate_interrupt=payload.simulate_interrupt)
    return _wrap(ok, msg, req.to_dict() if req else None)


@router.post("/reconcile")
def reconcile_delivery(payload: ReconcilePayload) -> dict[str, Any]:
    ok, msg, req = workflow.reconcile_delivery(
        payload.request_id, payload.actually_written, payload.reconcile_time)
    return _wrap(ok, msg, req.to_dict() if req else None)


@router.get("/requests/{request_id}/resume")
def resume_request(request_id: str) -> dict[str, Any]:
    ok, msg, detail = workflow.resume_request(request_id)
    return _wrap(ok, msg, detail)


@router.get("/snapshot")
def snapshot() -> dict[str, Any]:
    return _wrap(True, "ok", workflow.snapshot())

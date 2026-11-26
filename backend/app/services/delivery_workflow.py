"""交付工作流服务：解析产物轮次→实际列校验回执→投递申请→目标写入回执。

修复要点（对应集成流程缺陷）：
- 服务端只对「实际解析产物」签发实际列校验回执，不再把契约约定列当成解析产物；
  只含 id 的候选按实际内容判定缺 country 并拒发，不会显示通过。
- 每次解析产物带轮次号（round），历史拒发与实际解析产物按原轮次保留缺列依据。
- 投递申请记录所依据的校验回执与产物轮次；同一次投递的验证依据与实际送达内容
  必须属于同一份解析产物；两个出件请求并发时只确认一次送达。
- 接班人凭原回执续做时，先核对原申请仍可发送还是已失去资格（被更新轮次取代）。
- 目标写入结果未知（响应中断 / 回执延迟）时提供查收入口，禁止从失效预览直接重发；
  重发前必须核对是否已有实际送达。
- 列、必填字段、最小行数按交付候选的实际内容校验，未完成复核的隔离行仍阻断输出。
- 校验结论同步到投递台账，回执可核对实际送达的列与行数。
"""
from __future__ import annotations

import threading
from dataclasses import dataclass, field
from typing import Any

from app.store import store


# ---------------------------------------------------------------------------
# 领域对象
# ---------------------------------------------------------------------------

@dataclass
class ParseArtifact:
    """一份实际解析产物（交付候选），带轮次号。"""
    artifact_id: str
    contract_no: str
    intake_batch: str
    round_no: int
    columns: list[str]
    rows: list[dict[str, Any]]
    created_at: str
    has_unreviewed_quarantine: bool = False
    superseded: bool = False  # 被更新轮次取代（更新轮次到达即标记）

    @property
    def row_count(self) -> int:
        return len(self.rows)

    def to_dict(self) -> dict[str, Any]:
        return {
            "artifact_id": self.artifact_id,
            "contract_no": self.contract_no,
            "intake_batch": self.intake_batch,
            "round_no": self.round_no,
            "columns": list(self.columns),
            "row_count": self.row_count,
            "created_at": self.created_at,
            "has_unreviewed_quarantine": self.has_unreviewed_quarantine,
            "superseded": self.superseded,
        }


@dataclass
class ValidationReceipt:
    """服务端对实际产物签发的实际列校验回执。"""
    receipt_id: str
    contract_no: str
    artifact_id: str
    round_no: int
    passed: bool
    actual_columns: list[str]
    actual_rows: int
    missing_columns: list[str]
    extra_columns: list[str]
    missing_mandatory: list[str]
    min_rows: int
    failures: list[str]
    check_time: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "receipt_id": self.receipt_id,
            "contract_no": self.contract_no,
            "artifact_id": self.artifact_id,
            "round_no": self.round_no,
            "passed": self.passed,
            "actual_columns": list(self.actual_columns),
            "actual_rows": self.actual_rows,
            "missing_columns": list(self.missing_columns),
            "extra_columns": list(self.extra_columns),
            "missing_mandatory": list(self.missing_mandatory),
            "min_rows": self.min_rows,
            "failures": list(self.failures),
            "check_time": self.check_time,
        }


@dataclass
class DeliverRequest:
    """一次出件申请：绑定校验回执与产物轮次。"""
    request_id: str
    contract_no: str
    target_path: str
    output_format: str
    receipt_id: str
    artifact_id: str
    round_no: int
    actual_columns: list[str]
    row_count: int
    created_at: str
    # 状态机：待发送 → 写入中 → 已送达 / 拒发 / 写入未知
    status: str = "待发送"
    reject_reason: str = ""
    # 目标写入回执
    written_columns: list[str] = field(default_factory=list)
    written_rows: int = 0
    deliver_time: str = ""
    write_unknown: bool = False  # 响应中断 / 回执延迟，写入结果未知
    # 并发去重：同一次投递只确认一次送达
    confirmation_token: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "request_id": self.request_id,
            "contract_no": self.contract_no,
            "target_path": self.target_path,
            "output_format": self.output_format,
            "receipt_id": self.receipt_id,
            "artifact_id": self.artifact_id,
            "round_no": self.round_no,
            "actual_columns": list(self.actual_columns),
            "row_count": self.row_count,
            "created_at": self.created_at,
            "status": self.status,
            "reject_reason": self.reject_reason,
            "written_columns": list(self.written_columns),
            "written_rows": self.written_rows,
            "deliver_time": self.deliver_time,
            "write_unknown": self.write_unknown,
            "confirmation_token": self.confirmation_token,
        }


# ---------------------------------------------------------------------------
# 工作流服务
# ---------------------------------------------------------------------------

class DeliveryWorkflowService:
    """管理解析产物轮次、实际列校验回执、投递申请与目标写入回执。"""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._artifacts: dict[str, ParseArtifact] = {}
        # contract_no -> 按轮次排列的产物
        self._artifacts_by_contract: dict[str, list[ParseArtifact]] = {}
        self._receipts: dict[str, ValidationReceipt] = {}
        self._requests: dict[str, DeliverRequest] = {}
        # 目标位置 -> 已确认送达的申请（送达核对 / 覆盖保护）
        self._delivered_by_target: dict[str, DeliverRequest] = {}
        # 目标位置 -> 写入结果未知的申请（回执延迟，等待查收）
        self._unknown_by_target: dict[str, DeliverRequest] = {}
        # 目标位置 -> 正在写入的申请（并发窗口）
        self._inflight_by_target: dict[str, DeliverRequest] = {}
        self._seq = 0

    # -- 工具 -------------------------------------------------------------

    def _next_seq(self) -> int:
        self._seq += 1
        return self._seq

    @staticmethod
    def _split(text: Any) -> list[str]:
        return [p.strip() for p in str(text or "").split(",") if p.strip()]

    def _contract_row(self, contract_no: str) -> dict[str, Any] | None:
        return next(
            (r for r in store.rows("output_contract")
             if r.get("契约编号") == contract_no),
            None,
        )

    def _intake_batch_of_contract(self, contract_no: str) -> str:
        contract = self._contract_row(contract_no)
        if contract is None:
            return ""
        batch_ref = str(contract.get("关联批次") or "")
        # 契约关联的是批次记录编号 PB-xxx，隔离行按投递批次编号 FI-xxx 存储
        for batch in store.rows("parse_batch"):
            if batch.get("批次记录编号") == batch_ref:
                return str(batch.get("关联投递批次") or batch_ref)
        return batch_ref

    def _has_unreviewed_quarantine(self, intake_batch: str) -> bool:
        """未完成复核的隔离行仍阻断输出。"""
        for row in store.rows("row_quarantine"):
            if row.get("关联批次") != intake_batch:
                continue
            if row.get("status") in ("已隔离", "复核中"):
                return True
        return False

    # -- 1. 登记实际解析产物（交付候选） -----------------------------------

    def register_artifact(
        self, contract_no: str, columns: list[str],
        rows: list[dict[str, Any]], created_at: str,
        *, artifact_id: str = "", intake_batch: str = "",
    ) -> tuple[bool, str, ParseArtifact | None]:
        """登记一份实际解析产物并分配轮次。

        新候选到达时，同一契约的旧产物轮次标记为被取代（superseded），
        但旧轮次的产物与拒发依据仍按原轮次保留可查。
        """
        contract = self._contract_row(contract_no)
        if contract is None:
            return False, f"契约 {contract_no} 不存在，无法登记解析产物", None

        with self._lock:
            history = self._artifacts_by_contract.setdefault(contract_no, [])
            round_no = len(history) + 1
            aid = artifact_id or f"AR-{contract_no}-R{round_no}"
            if aid in self._artifacts:
                return False, f"解析产物 {aid} 已存在，不得重复登记", None
            batch = intake_batch or self._intake_batch_of_contract(contract_no)
            blocked = self._has_unreviewed_quarantine(batch)
            artifact = ParseArtifact(
                artifact_id=aid, contract_no=contract_no, intake_batch=batch,
                round_no=round_no, columns=list(columns), rows=list(rows),
                created_at=created_at, has_unreviewed_quarantine=blocked,
            )
            # 新轮次到达：旧轮次标记被取代，但不删除（按原轮次保留缺列依据）
            for old in history:
                old.superseded = True
            history.append(artifact)
            self._artifacts[aid] = artifact
            return True, (
                f"解析产物 {aid} 已登记为第 {round_no} 轮"
                + ("，存在未复核隔离行" if blocked else "")
            ), artifact

    def get_artifact(self, artifact_id: str) -> ParseArtifact | None:
        return self._artifacts.get(artifact_id)

    def latest_artifact(self, contract_no: str) -> ParseArtifact | None:
        history = self._artifacts_by_contract.get(contract_no)
        return history[-1] if history else None

    def list_artifacts(self, contract_no: str) -> list[ParseArtifact]:
        return list(self._artifacts_by_contract.get(contract_no, []))

    # -- 2. 对实际产物签发实际列校验回执 -----------------------------------

    def validate_artifact(
        self, artifact_id: str, check_time: str,
    ) -> tuple[bool, str, ValidationReceipt | None]:
        """按交付候选的实际内容校验列、必填字段、最小行数并签发回执。

        校验依据是产物的实际列与实际行数，而非契约约定列；
        未复核隔离行仍直接阻断。
        """
        with self._lock:
            artifact = self._artifacts.get(artifact_id)
            if artifact is None:
                return False, f"解析产物 {artifact_id} 不存在，无法校验", None
            contract = self._contract_row(artifact.contract_no)
            if contract is None:
                return False, f"契约 {artifact.contract_no} 不存在", None

            expected = self._split(contract.get("输出列集合"))
            mandatory = self._split(contract.get("必填列"))
            min_rows_text = str(contract.get("行数下限") or "").strip()
            min_rows = int(min_rows_text) if min_rows_text.isdigit() else 0

            actual_columns = list(artifact.columns)
            actual_col_set = set(actual_columns)
            actual_rows = artifact.row_count

            failures: list[str] = []
            if artifact.has_unreviewed_quarantine:
                failures.append("存在未复核隔离行，阻断契约通过")

            missing_columns = [c for c in expected if c not in actual_col_set]
            extra_columns = [c for c in actual_columns if c not in set(expected)]
            missing_mandatory = [c for c in mandatory if c not in actual_col_set]

            if missing_columns:
                failures.append(f"缺少约定列: {missing_columns}")
            if extra_columns:
                failures.append(f"多出未约定列: {extra_columns}")
            if missing_mandatory:
                failures.append(f"必填列缺失: {missing_mandatory}")
            if actual_rows < min_rows:
                failures.append(
                    f"实际行数 {actual_rows} 低于下限 {min_rows}")

            passed = not failures
            receipt_id = f"VR-{artifact.artifact_id}"
            receipt = ValidationReceipt(
                receipt_id=receipt_id,
                contract_no=artifact.contract_no,
                artifact_id=artifact.artifact_id,
                round_no=artifact.round_no,
                passed=passed,
                actual_columns=actual_columns,
                actual_rows=actual_rows,
                missing_columns=missing_columns,
                extra_columns=extra_columns,
                missing_mandatory=missing_mandatory,
                min_rows=min_rows,
                failures=failures,
                check_time=check_time,
            )
            self._receipts[receipt_id] = receipt

            # 校验结论同步到输出契约与投递台账：记录被校验的产物轮次、缺列与实际行数
            contract["契约校验结论"] = (
                "通过" if passed else ";".join(failures)
            )
            contract["校验时间"] = check_time
            contract["校验产物轮次"] = str(artifact.round_no)
            contract["校验产物编号"] = artifact.artifact_id
            contract["实际列集合"] = ",".join(actual_columns)
            contract["缺少列"] = ",".join(missing_columns)
            contract["实际行数"] = str(actual_rows)
            contract["status"] = "已通过" if passed else "未通过"
            contract["pending"] = not passed
            contract["abnormal"] = not passed
            return passed, (
                f"回执 {receipt_id} 签发：{'通过' if passed else '未通过'}"
            ), receipt

    def get_receipt(self, receipt_id: str) -> ValidationReceipt | None:
        return self._receipts.get(receipt_id)

    def receipt_for_artifact(self, artifact_id: str) -> ValidationReceipt | None:
        return self._receipts.get(f"VR-{artifact_id}")

    # -- 3. 申请投递（先过回执，再建申请） ---------------------------------

    def request_delivery(
        self, contract_no: str, target_path: str, output_format: str,
        created_at: str, *, artifact_id: str = "", receipt_id: str = "",
        request_id: str = "",
    ) -> tuple[bool, str, DeliverRequest | None]:
        """创建出件申请。

        - 必须凭针对实际产物签发的、通过的校验回执；只含 id 的候选回执未通过，拒发。
        - 申请绑定回执与产物轮次，保证验证依据与实际送达内容属于同一份解析产物。
        - 同一目标已有已确认送达时拒绝重复出件。
        """
        with self._lock:
            contract = self._contract_row(contract_no)
            if contract is None:
                return False, f"契约 {contract_no} 不存在，不得投递", None

            artifact: ParseArtifact | None = (
                self._artifacts.get(artifact_id) if artifact_id
                else self.latest_artifact(contract_no)
            )
            if artifact is None:
                return False, (
                    f"契约 {contract_no} 尚无实际解析产物，不得投递"), None
            if artifact.contract_no != contract_no:
                return False, (
                    f"产物 {artifact.artifact_id} 不属于契约 {contract_no}"), None

            receipt = (
                self._receipts.get(receipt_id) if receipt_id
                else self.receipt_for_artifact(artifact.artifact_id)
            )
            if receipt is None:
                return False, (
                    f"产物 {artifact.artifact_id} 尚未取得实际列校验回执，不得投递"
                ), None
            if receipt.artifact_id != artifact.artifact_id:
                return False, (
                    f"回执 {receipt.receipt_id} 与产物 {artifact.artifact_id} 不匹配，"
                    "验证依据与投递产物必须属于同一份解析产物"
                ), None
            if not receipt.passed:
                return False, (
                    f"产物轮次 R{artifact.round_no} 校验未通过："
                    + ";".join(receipt.failures)
                    + "，拒发且不产生收件"
                ), None

            # 同目标已确认送达：不得覆盖
            existing = self._delivered_by_target.get(target_path)
            if existing is not None:
                return False, (
                    f"目标位置 {target_path} 已有送达记录 "
                    f"{existing.request_id}（轮次 R{existing.round_no}），"
                    "已确认投递不得被覆盖"
                ), None

            rid = request_id or f"DR-{contract_no}-{self._next_seq()}"
            if rid in self._requests:
                return False, f"投递申请 {rid} 已存在", None
            req = DeliverRequest(
                request_id=rid, contract_no=contract_no,
                target_path=target_path, output_format=output_format,
                receipt_id=receipt.receipt_id, artifact_id=artifact.artifact_id,
                round_no=artifact.round_no,
                actual_columns=list(receipt.actual_columns),
                row_count=receipt.actual_rows, created_at=created_at,
                confirmation_token=f"TOK-{rid}",
            )
            self._requests[rid] = req
            self._sync_ledger(req)
            return True, f"投递申请 {rid} 已创建，待发送", req

    def get_request(self, request_id: str) -> DeliverRequest | None:
        return self._requests.get(request_id)

    def list_requests(self, contract_no: str = "") -> list[DeliverRequest]:
        items = self._requests.values()
        if contract_no:
            items = [r for r in items if r.contract_no == contract_no]
        return sorted(items, key=lambda r: r.created_at)

    # -- 4. 目标写入（含响应中断 / 回执延迟 / 并发去重） -------------------

    def send_delivery(
        self, request_id: str, deliver_time: str,
        *, simulate_interrupt: bool = False,
    ) -> tuple[bool, str, DeliverRequest | None]:
        """执行目标写入。

        simulate_interrupt=True 模拟「在目标写入之前 / 写入后响应中断、回执延迟」：
        申请进入写入未知状态，提供查收入口，禁止从失效预览直接重发。
        并发：同目标两个出件请求只有一个能进入写入，只确认一次送达。
        """
        with self._lock:
            req = self._requests.get(request_id)
            if req is None:
                return False, f"投递申请 {request_id} 不存在", None

            if req.status == "已送达":
                return False, (
                    f"投递申请 {request_id} 已确认送达，不得重复确认"), req

            # 写入结果未知的申请不允许直接重发，必须先走查收入口。
            # 该拦截优先于轮次资格判断：即使期间到达了缺列更新轮次，
            # 也要先通过查收核对目标到底有没有实际送达。
            if req.write_unknown:
                return False, (
                    f"申请 {request_id} 目标写入结果未知，请先查收核对是否已实际送达，"
                    "禁止从失效预览直接重发"
                ), req

            # 模拟发送响应中断：在目标写入完成前连接断开、回执延迟，
            # 直接进入写入未知状态，轮次资格留给接班人核对（resume）处理。
            if simulate_interrupt:
                self._inflight_by_target[req.target_path] = req
                req.status = "写入中"
                req.write_unknown = True
                req.status = "写入未知"
                req.deliver_time = deliver_time
                self._unknown_by_target[req.target_path] = req
                self._inflight_by_target.pop(req.target_path, None)
                self._sync_ledger(req)
                return False, (
                    f"申请 {request_id} 发送响应中断，目标写入结果未知，"
                    "请通过查收入口核对实际送达"
                ), req

            # 接班人续做前先核对资格：原申请依据的产物轮次是否已被取代
            artifact = self._artifacts.get(req.artifact_id)
            if artifact is not None and artifact.superseded:
                latest = self.latest_artifact(req.contract_no)
                latest_receipt = (
                    self.receipt_for_artifact(latest.artifact_id)
                    if latest is not None else None
                )
                if latest_receipt is None or not latest_receipt.passed:
                    return False, (
                        f"原申请依据的轮次 R{req.round_no} 已被更新轮次取代，"
                        "且最新产物未取得合格回执，原申请已失去发送资格"
                    ), req
                # 最新轮次合格：旧申请仍可按原回执续做（合格产物仍有效）
                req.status = "待发送"

            # 同目标已确认送达：幂等返回，不二次写入
            delivered = self._delivered_by_target.get(req.target_path)
            if delivered is not None and delivered is not req:
                req.status = "已送达"
                req.reject_reason = (
                    f"目标已由 {delivered.request_id} 确认送达，"
                    "同一次投递只确认一次送达，本次跳过不重复写入"
                )
                self._sync_ledger(req)
                return True, req.reject_reason, req

            # 并发窗口：同目标已有写入中的申请，只确认一次送达。
            # 后到的请求不重复写入，复用先到申请的确认结论（幂等）。
            inflight = self._inflight_by_target.get(req.target_path)
            if inflight is not None and inflight is not req:
                if inflight.status == "已送达":
                    req.status = "已送达"
                    req.written_columns = list(inflight.written_columns)
                    req.written_rows = inflight.written_rows
                    req.deliver_time = inflight.deliver_time
                    req.reject_reason = (
                        f"目标已由 {inflight.request_id} 确认送达，"
                        "同一次投递只确认一次送达，本次不重复写入"
                    )
                    self._sync_ledger(req)
                    return True, req.reject_reason, req
                return False, (
                    f"目标 {req.target_path} 正在由 {inflight.request_id} 写入，"
                    "同一次投递只确认一次送达"
                ), req

            self._inflight_by_target[req.target_path] = req
            req.status = "写入中"

            # 正常写入：实际送达内容必须与回执所属产物一致
            req.written_columns = list(req.actual_columns)
            req.written_rows = req.row_count
            req.deliver_time = deliver_time
            req.status = "已送达"
            req.write_unknown = False
            self._delivered_by_target[req.target_path] = req
            self._inflight_by_target.pop(req.target_path, None)
            self._unknown_by_target.pop(req.target_path, None)
            self._sync_ledger(req)
            return True, (
                f"申请 {request_id} 已确认送达：{req.written_rows} 行、"
                f"列 {req.written_columns}"
            ), req

    # -- 5. 查收入口：写入结果未知时核对实际送达 ---------------------------

    def reconcile_delivery(
        self, request_id: str, actually_written: bool,
        reconcile_time: str,
    ) -> tuple[bool, str, DeliverRequest | None]:
        """查收核对：目标写入结果未知时确认到底送达没有。

        - actually_written=True：确认已实际写入 → 补登送达回执（只确认一次）。
        - actually_written=False：确认未写入 → 解除未知，允许凭原回执重新发送。
        重发前的核对结论按原申请与原轮次保留。
        """
        with self._lock:
            req = self._requests.get(request_id)
            if req is None:
                return False, f"投递申请 {request_id} 不存在", None
            if not req.write_unknown and req.status != "写入未知":
                return False, (
                    f"申请 {request_id} 当前状态 {req.status}，无需查收核对"), req

            if actually_written:
                # 同目标若已有别的申请确认送达，不能重复登记
                delivered = self._delivered_by_target.get(req.target_path)
                if delivered is not None and delivered is not req:
                    req.status = "已送达"
                    req.reject_reason = (
                        f"查收发现目标已由 {delivered.request_id} 确认送达"
                    )
                    self._sync_ledger(req)
                    return True, req.reject_reason, req
                req.written_columns = list(req.actual_columns)
                req.written_rows = req.row_count
                req.deliver_time = reconcile_time
                req.status = "已送达"
                req.write_unknown = False
                self._delivered_by_target[req.target_path] = req
                self._unknown_by_target.pop(req.target_path, None)
                self._sync_ledger(req)
                return True, (
                    f"查收确认 {request_id} 已实际送达，补登送达回执"
                ), req

            req.write_unknown = False
            req.status = "待发送"
            req.deliver_time = ""
            self._unknown_by_target.pop(req.target_path, None)
            self._sync_ledger(req)
            return True, (
                f"查收确认 {request_id} 未实际写入，可凭原回执 {req.receipt_id} 重新发送"
            ), req

    # -- 6. 接班人续做：凭原回执核对原申请资格 -----------------------------

    def resume_request(
        self, request_id: str,
    ) -> tuple[bool, str, dict[str, Any] | None]:
        """接班人凭原回执续做：核对原申请仍可发送还是已失去资格。"""
        with self._lock:
            req = self._requests.get(request_id)
            if req is None:
                return False, f"投递申请 {request_id} 不存在", None
            artifact = self._artifacts.get(req.artifact_id)
            receipt = self._receipts.get(req.receipt_id)
            latest = self.latest_artifact(req.contract_no)
            latest_receipt = (
                self.receipt_for_artifact(latest.artifact_id)
                if latest is not None else None
            )

            eligible = True
            reason = "原申请仍可发送"
            if receipt is None or not receipt.passed:
                eligible = False
                reason = "原回执不存在或未通过，原申请已失去资格"
            elif artifact is not None and artifact.superseded:
                if latest_receipt is None or not latest_receipt.passed:
                    eligible = False
                    reason = (
                        f"原轮次 R{req.round_no} 已被 R{latest.round_no if latest else '?'} "
                        "取代且新产物缺列未取得回执，原申请失去资格；"
                        "旧拒发可按原轮次回查"
                    )
                else:
                    reason = (
                        f"原轮次 R{req.round_no} 已被合格轮次 R{latest.round_no} 取代，"
                        "合格产物仍有效，可续用此前合格产物发送"
                    )
            if req.status == "已送达":
                eligible = False
                reason = "原申请已确认送达，无需续做"

            return eligible, reason, {
                "request": req.to_dict(),
                "receipt": receipt.to_dict() if receipt else None,
                "artifact": artifact.to_dict() if artifact else None,
                "latest_artifact": latest.to_dict() if latest else None,
                "latest_receipt": (
                    latest_receipt.to_dict() if latest_receipt else None
                ),
                "eligible": eligible,
                "target_already_delivered": (
                    self._delivered_by_target.get(req.target_path) is not None
                ),
            }

    # -- 台账同步 ----------------------------------------------------------

    def _sync_ledger(self, req: DeliverRequest) -> None:
        """校验 / 投递结论同步到投递台账（result_deliver 数据集）。"""
        rows = store.rows("result_deliver")
        entry = next(
            (r for r in rows if r.get("投递记录编号") == req.request_id), None
        )
        status_map = {
            "待发送": "待投递",
            "写入中": "投递中",
            "已送达": "已送达",
            "拒发": "未通过",
            "写入未知": "部分送达",
        }
        ledger_status = status_map.get(req.status, req.status)
        conclusion = req.reject_reason or (
            f"送达 {req.written_rows} 行，列 {','.join(req.written_columns)}"
            if req.status == "已送达" else f"状态：{req.status}"
        )
        if entry is None:
            entry = {
                "id": max((int(r.get("id", 0)) for r in rows), default=0) + 1,
                "status": ledger_status,
                "pending": req.status != "已送达",
                "abnormal": req.status in ("写入未知", "拒发"),
                "投递记录编号": req.request_id,
                "关联契约": req.contract_no,
                "目标位置": req.target_path,
                "投递行数": str(req.written_rows or req.row_count),
                "投递格式": req.output_format,
                "重试次数": "0",
                "投递结论": conclusion,
                "投递时间": req.deliver_time,
                "校验回执编号": req.receipt_id,
                "产物轮次": str(req.round_no),
                "实际列集合": ",".join(req.actual_columns),
                "写入结果未知": "是" if req.write_unknown else "否",
            }
            rows.append(entry)
        else:
            entry["status"] = ledger_status
            entry["pending"] = req.status != "已送达"
            entry["abnormal"] = req.status in ("写入未知", "拒发")
            entry["投递结论"] = conclusion
            entry["投递时间"] = req.deliver_time
            entry["校验回执编号"] = req.receipt_id
            entry["产物轮次"] = str(req.round_no)
            entry["实际列集合"] = ",".join(req.actual_columns)
            entry["写入结果未知"] = "是" if req.write_unknown else "否"
            if req.written_rows:
                entry["投递行数"] = str(req.written_rows)

    # -- 快照 --------------------------------------------------------------

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return {
                "artifacts": [a.to_dict() for a in self._artifacts.values()],
                "receipts": [r.to_dict() for r in self._receipts.values()],
                "requests": [r.to_dict() for r in self._requests.values()],
                "delivered_targets": sorted(self._delivered_by_target),
                "unknown_targets": sorted(self._unknown_by_target),
            }

    def reset(self) -> None:
        """测试隔离：清空全部工作流状态。"""
        with self._lock:
            self._artifacts.clear()
            self._artifacts_by_contract.clear()
            self._receipts.clear()
            self._requests.clear()
            self._delivered_by_target.clear()
            self._unknown_by_target.clear()
            self._inflight_by_target.clear()
            self._seq = 0


# 单例：与 SERVICES 中的模块服务同级，供路由与测试使用。
delivery_workflow = DeliveryWorkflowService()

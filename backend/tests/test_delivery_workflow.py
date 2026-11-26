"""交付工作流测试：实际产物轮次→实际列校验回执→投递申请→写入/查收。

覆盖题述场景：
- 只含 id 的候选按实际内容判缺 country 拒发且无收件；
- 补 country=CN 的产物取得合格回执；
- 更新轮次缺列且在实际写入前到达、发送响应中断（回执延迟）；
- 接班人凭原回执续做，核对原申请仍可发送还是已失去资格；
- 同一份解析产物的验证依据与送达内容一致，并发只确认一次送达；
- 历史拒发按原轮次保留缺列依据，重发前先核对是否已有实际送达。
"""
from __future__ import annotations

import threading

import pytest

from app.services.delivery_workflow import (
    DeliveryWorkflowService, delivery_workflow,
)
from app.store import store


CONTRACT_NO = "OC-WF1"
TARGET = "/data/cooked/wf1/"


@pytest.fixture
def fresh_store():
    """每个用例从 seed 初始状态开始，避免跨测试污染。"""
    store.reload_seed()
    yield store
    store.reload_seed()


@pytest.fixture
def wf(fresh_store):
    """每个用例独立工作流 + seed 隔离环境。"""
    service = DeliveryWorkflowService()
    # 准备一个契约：约定列含 country，country 必填，最少 2 行
    store.rows("output_contract").append({
        "id": 910, "status": "待校验", "pending": True, "abnormal": False,
        "契约编号": CONTRACT_NO, "关联批次": "PB-WF1",
        "输出列集合": "id,country", "列顺序约定": "id,country",
        "必填列": "id,country", "行数下限": "2",
        "契约校验结论": "", "校验时间": "",
    })
    store.rows("parse_batch").append({
        "id": 910, "status": "已闭合", "pending": False, "abnormal": False,
        "批次记录编号": "PB-WF1", "关联投递批次": "FI-WF1",
        "解析器标识": "csv_parser_v2", "总行数": "3", "成功行数": "3",
        "隔离行数": "0", "批次状态": "已闭合", "完成时间": "t0",
    })
    yield service
    service.reset()


class TestIdOnlyCandidateRejected:
    def test_id_only_artifact_gets_failing_receipt_and_no_delivery(self, wf):
        # 1. 登记只含 id 的实际解析产物
        ok, msg, artifact = wf.register_artifact(
            CONTRACT_NO, ["id"], [{"id": "1"}, {"id": "2"}], "t1")
        assert ok is True
        assert artifact.round_no == 1
        assert artifact.columns == ["id"]

        # 2. 服务端按实际内容签发回执：缺 country
        passed, _msg, receipt = wf.validate_artifact(artifact.artifact_id, "t2")
        assert passed is False
        assert receipt.actual_columns == ["id"]
        assert receipt.actual_rows == 2
        assert "country" in receipt.missing_columns
        assert "country" in receipt.missing_mandatory
        assert any("缺少约定列" in f for f in receipt.failures)

        # 3. 申请投递：拒发且不产生收件
        ok, msg, req = wf.request_delivery(
            CONTRACT_NO, TARGET, "parquet", "t3")
        assert ok is False
        assert "拒发" in msg
        assert req is None
        # 投递台账没有该目标的已送达记录
        ledger = [r for r in store.rows("result_deliver")
                  if r.get("目标位置") == TARGET and r.get("status") == "已送达"]
        assert ledger == []

    def test_contract_ledger_records_round_missing_cols_and_rows(self, wf):
        ok, _m, artifact = wf.register_artifact(
            CONTRACT_NO, ["id"], [{"id": "1"}, {"id": "2"}], "t1")
        wf.validate_artifact(artifact.artifact_id, "t2")
        contract = next(r for r in store.rows("output_contract")
                        if r["契约编号"] == CONTRACT_NO)
        assert contract["status"] == "未通过"
        assert contract["校验产物轮次"] == "1"
        assert contract["缺少列"] == "country"
        assert contract["实际行数"] == "2"
        assert contract["实际列集合"] == "id"


class TestQualifiedArtifactDelivers:
    def test_country_added_passes_and_delivers(self, wf):
        # 第一轮：只含 id，拒发依据保留
        ok, _m, first = wf.register_artifact(
            CONTRACT_NO, ["id"], [{"id": "1"}], "t1")
        wf.validate_artifact(first.artifact_id, "t2")
        rejected, _msg, _r = wf.request_delivery(CONTRACT_NO, TARGET, "parquet", "t3")
        assert rejected is False

        # 第二轮：补 country=CN
        ok, _m, second = wf.register_artifact(
            CONTRACT_NO, ["id", "country"],
            [{"id": "1", "country": "CN"}, {"id": "2", "country": "CN"}], "t4")
        assert second.round_no == 2
        assert first.superseded is True  # 旧轮次标记被取代但保留
        passed, _msg, receipt = wf.validate_artifact(second.artifact_id, "t5")
        assert passed is True
        assert receipt.missing_columns == []

        ok, _msg, req = wf.request_delivery(
            CONTRACT_NO, TARGET, "parquet", "t6")
        assert ok is True
        assert req.round_no == 2
        ok, _msg, sent = wf.send_delivery(req.request_id, "t7")
        assert ok is True
        assert sent.status == "已送达"
        # 送达内容与回执所属产物一致
        assert sent.written_columns == ["id", "country"]
        assert sent.written_rows == 2
        # 台账同步回执编号、轮次、列与行数
        ledger = next(r for r in store.rows("result_deliver")
                      if r["投递记录编号"] == req.request_id)
        assert ledger["status"] == "已送达"
        assert ledger["校验回执编号"] == receipt.receipt_id
        assert ledger["产物轮次"] == "2"
        assert ledger["实际列集合"] == "id,country"
        assert ledger["投递行数"] == "2"


class TestRoundConflictAndInterruptedWrite:
    def _qualified_round(self, wf, round_cols, rows, time_base):
        ok, _m, art = wf.register_artifact(
            CONTRACT_NO, round_cols, rows, f"{time_base}-1")
        passed, _m, receipt = wf.validate_artifact(art.artifact_id, f"{time_base}-2")
        assert passed
        ok, _m, req = wf.request_delivery(
            CONTRACT_NO, TARGET, "parquet", f"{time_base}-3")
        assert ok
        return art, receipt, req

    def test_new_missing_column_round_before_write_keeps_old_receipt_traceable(
            self, wf):
        # R1：只含 id，拒发依据按原轮次保留
        ok, _m, art_r1 = wf.register_artifact(
            CONTRACT_NO, ["id"], [{"id": "1"}], "t0-1")
        wf.validate_artifact(art_r1.artifact_id, "t0-2")
        # R2：合格产物（含 country）取得回执并建申请
        ok, _m, art_ok = wf.register_artifact(
            CONTRACT_NO, ["id", "country"],
            [{"id": "1", "country": "CN"}, {"id": "2", "country": "CN"}], "t1")
        receipt_ok = wf.validate_artifact(art_ok.artifact_id, "t1-2")[2]
        assert receipt_ok.passed
        ok, _m, req_ok = wf.request_delivery(
            CONTRACT_NO, TARGET, "parquet", "t1-3")
        assert ok

        # 在目标写入之前，新的缺 country 轮次 R3 到达（模拟更新轮次）
        ok, _m, art_bad = wf.register_artifact(
            CONTRACT_NO, ["id"], [{"id": "9"}], "t2-1")
        assert art_bad.round_no == 3  # 轮次：只含id(R1) → 合格(R2) → 缺列(R3)
        passed_bad, _m, receipt_bad = wf.validate_artifact(
            art_bad.artifact_id, "t2-2")
        assert passed_bad is False
        assert "country" in receipt_bad.missing_columns
        # 新产物缺列未写：不会产生任何送达
        ok, _m, bad_req = wf.request_delivery(
            CONTRACT_NO, "/data/cooked/other/", "parquet", "t2-3",
            artifact_id=art_bad.artifact_id)
        assert ok is False
        assert bad_req is None

        # 接班人打开原申请续做：核对资格
        eligible, reason, detail = wf.resume_request(req_ok.request_id)
        # 最新轮次缺列未取得合格回执 → 原申请失去资格；旧拒发按轮次可回查
        assert eligible is False
        assert "失去资格" in reason
        assert detail["latest_receipt"] is not None
        assert detail["latest_receipt"]["passed"] is False
        # 历史第一轮的拒发回执仍按原轮次保留
        first = wf.list_artifacts(CONTRACT_NO)[0]
        old_receipt = wf.receipt_for_artifact(first.artifact_id)
        assert old_receipt.round_no == first.round_no
        assert old_receipt.passed is False
        assert "country" in old_receipt.missing_columns

    def test_qualified_new_round_allows_resume_with_qualified_artifact(self, wf):
        _art, _r, req_ok = self._qualified_round(
            wf, ["id", "country"],
            [{"id": "1", "country": "CN"}, {"id": "2", "country": "CN"}], "t1")
        # 又一个合格轮次到达
        ok, _m, art_new = wf.register_artifact(
            CONTRACT_NO, ["id", "country"],
            [{"id": "1", "country": "CN"},
             {"id": "2", "country": "CN"},
             {"id": "3", "country": "CN"}], "t2-1")
        wf.validate_artifact(art_new.artifact_id, "t2-2")
        eligible, reason, detail = wf.resume_request(req_ok.request_id)
        assert eligible is True
        assert "合格产物" in reason
        # 续做发送成功
        ok, _m, sent = wf.send_delivery(req_ok.request_id, "t3")
        assert ok is True
        assert sent.status == "已送达"

    def test_interrupted_write_requires_reconcile_before_resend(self, wf):
        _art, _r, req = self._qualified_round(
            wf, ["id", "country"],
            [{"id": "1", "country": "CN"}, {"id": "2", "country": "CN"}], "t1")
        # 发送响应中断：写入结果未知
        ok, msg, interrupted = wf.send_delivery(
            req.request_id, "t2", simulate_interrupt=True)
        assert ok is False
        assert interrupted.status == "写入未知"
        assert interrupted.write_unknown is True
        # 台账标记写入未知，提供查收入口
        ledger = next(r for r in store.rows("result_deliver")
                      if r["投递记录编号"] == req.request_id)
        assert ledger["写入结果未知"] == "是"

        # 直接重发被拒绝：必须先查收
        ok, msg, _r = wf.send_delivery(req.request_id, "t3")
        assert ok is False
        assert "查收" in msg

        # 查收确认实际未写入 → 可凭原回执重发
        ok, _m, rec = wf.reconcile_delivery(req.request_id, False, "t4")
        assert ok is True
        assert rec.status == "待发送"
        ok, _m, sent = wf.send_delivery(req.request_id, "t5")
        assert ok is True
        assert sent.status == "已送达"

    def test_reconcile_confirms_actual_write_without_double_delivery(self, wf):
        _art, _r, req = self._qualified_round(
            wf, ["id", "country"],
            [{"id": "1", "country": "CN"}, {"id": "2", "country": "CN"}], "t1")
        wf.send_delivery(req.request_id, "t2", simulate_interrupt=True)
        # 查收确认其实已经写入 → 补登回执，不二次写入
        ok, _m, rec = wf.reconcile_delivery(req.request_id, True, "t3")
        assert ok is True
        assert rec.status == "已送达"
        assert rec.written_rows == 2
        # 再次发送不会重复确认
        ok, msg, again = wf.send_delivery(req.request_id, "t4")
        assert ok is False
        assert "不得重复确认" in msg


class TestConcurrencyAndSameArtifactBinding:
    def test_two_concurrent_requests_confirm_delivery_once(self, wf):
        ok, _m, art = wf.register_artifact(
            CONTRACT_NO, ["id", "country"],
            [{"id": "1", "country": "CN"}, {"id": "2", "country": "CN"}], "t1")
        wf.validate_artifact(art.artifact_id, "t2")
        ok, _m, req1 = wf.request_delivery(
            CONTRACT_NO, TARGET, "parquet", "t3", request_id="DR-C1")
        ok, _m, req2 = wf.request_delivery(
            CONTRACT_NO, TARGET, "parquet", "t3", request_id="DR-C2")
        assert ok is True

        def send(req_id: str) -> None:
            wf.send_delivery(req_id, "t4")

        t1 = threading.Thread(target=send, args=("DR-C1",))
        t2 = threading.Thread(target=send, args=("DR-C2",))
        t1.start(); t2.start(); t1.join(); t2.join()
        # 两个申请都收敛到已送达结论，但只有一个真正执行写入，
        # 另一个幂等复用先到申请的确认，不重复写入。
        delivered = [r for r in (req1, req2) if r.status == "已送达"]
        assert len(delivered) == 2
        actual_writes = [r for r in (req1, req2) if r.reject_reason == ""]
        assert len(actual_writes) == 1
        skipped = [r for r in (req1, req2) if r.reject_reason]
        assert len(skipped) == 1
        assert "只确认一次送达" in skipped[0].reject_reason
        # 目标位置在送达索引里只登记一次
        assert wf.snapshot()["delivered_targets"].count(TARGET) == 1

    def test_receipt_artifact_mismatch_rejected(self, wf):
        ok, _m, art1 = wf.register_artifact(
            CONTRACT_NO, ["id", "country"],
            [{"id": "1", "country": "CN"}], "t1")
        ok, _m, art2 = wf.register_artifact(
            CONTRACT_NO, ["id", "country"],
            [{"id": "1", "country": "CN"}, {"id": "2", "country": "CN"}], "t2")
        wf.validate_artifact(art1.artifact_id, "t3")
        wf.validate_artifact(art2.artifact_id, "t4")
        # 用 art1 的回执去申请 art2 的投递 → 拒绝
        ok, msg, req = wf.request_delivery(
            CONTRACT_NO, TARGET, "parquet", "t5",
            artifact_id=art2.artifact_id,
            receipt_id=f"VR-{art1.artifact_id}")
        assert ok is False
        assert "同一份解析产物" in msg

    def test_delivered_target_not_overwritten(self, wf):
        ok, _m, art = wf.register_artifact(
            CONTRACT_NO, ["id", "country"],
            [{"id": "1", "country": "CN"}, {"id": "2", "country": "CN"}], "t1")
        wf.validate_artifact(art.artifact_id, "t2")
        ok, _m, req1 = wf.request_delivery(
            CONTRACT_NO, TARGET, "parquet", "t3", request_id="DR-D1")
        wf.send_delivery("DR-D1", "t4")
        ok, msg, req2 = wf.request_delivery(
            CONTRACT_NO, TARGET, "parquet", "t5", request_id="DR-D2")
        assert ok is False
        assert "不得被覆盖" in msg


class TestQuarantineStillBlocks:
    def test_unreviewed_quarantine_blocks_receipt(self, wf):
        store.rows("row_quarantine").append({
            "id": 920, "status": "已隔离", "pending": True, "abnormal": False,
            "隔离编号": "RQ-WF1", "关联批次": "FI-WF1", "原始行号": "3",
            "失败字段": "country", "失败原因": "缺失", "原始行文本": "x",
            "复核结论": "", "隔离时间": "t0",
        })
        ok, _m, art = wf.register_artifact(
            CONTRACT_NO, ["id", "country"],
            [{"id": "1", "country": "CN"}, {"id": "2", "country": "CN"}], "t1")
        assert art.has_unreviewed_quarantine is True
        passed, _m, receipt = wf.validate_artifact(art.artifact_id, "t2")
        assert passed is False
        assert any("未复核隔离行" in f for f in receipt.failures)
        ok, _m, req = wf.request_delivery(CONTRACT_NO, TARGET, "parquet", "t3")
        assert ok is False


def test_workflow_singleton_importable():
    assert delivery_workflow is not None
    assert hasattr(delivery_workflow, "register_artifact")


class TestPageActionsCannotBypassReceipt:
    """页面动作走 SERVICES 单例，工作流也必须用同一个 delivery_workflow 单例。"""

    def test_contract_confirm_pass_requires_passing_receipt(self, fresh_store):
        from app.services import SERVICES
        from app.services.delivery_workflow import delivery_workflow as singleton
        singleton.reset()
        contract_svc = SERVICES["output_contract"]
        store.rows("parse_batch").append({
            "id": 911, "status": "已闭合", "pending": False, "abnormal": False,
            "批次记录编号": "PB-WF2", "关联投递批次": "FI-WF2",
            "解析器标识": "p", "总行数": "2", "成功行数": "2",
            "隔离行数": "0", "批次状态": "已闭合", "完成时间": "t0"})
        store.rows("output_contract").append({
            "id": 911, "status": "待校验", "pending": True, "abnormal": False,
            "契约编号": "OC-WF2", "关联批次": "PB-WF2",
            "输出列集合": "id,country", "列顺序约定": "id,country",
            "必填列": "id,country", "行数下限": "2",
            "契约校验结论": "", "校验时间": ""})
        contract_row = next(r for r in store.rows("output_contract")
                            if r["契约编号"] == "OC-WF2")
        # id-only 产物，回执未通过
        ok, _m, art = singleton.register_artifact(
            "OC-WF2", ["id"], [{"id": "1"}, {"id": "2"}], "t1")
        singleton.validate_artifact(art.artifact_id, "t2")
        entry, message = contract_svc.run_action(contract_row["id"], "确认通过")
        assert entry is None
        assert "回执未通过" in message

        # 补 country 后重新校验通过，页面动作才放行
        ok, _m, art2 = singleton.register_artifact(
            "OC-WF2", ["id", "country"],
            [{"id": "1", "country": "CN"}, {"id": "2", "country": "CN"}], "t3")
        entry, message = contract_svc.run_action(contract_row["id"], "启动校验")
        assert entry is not None
        assert "VR-" in message
        entry, message = contract_svc.run_action(contract_row["id"], "确认通过")
        assert entry is not None
        assert entry["status"] == "已通过"
        singleton.reset()

    def test_deliver_confirm_blocked_while_write_unknown(self, fresh_store):
        from app.services import SERVICES
        from app.services.delivery_workflow import delivery_workflow as singleton
        singleton.reset()
        deliver_svc = SERVICES["result_deliver"]
        store.rows("parse_batch").append({
            "id": 912, "status": "已闭合", "pending": False, "abnormal": False,
            "批次记录编号": "PB-WF3", "关联投递批次": "FI-WF3",
            "解析器标识": "p", "总行数": "2", "成功行数": "2",
            "隔离行数": "0", "批次状态": "已闭合", "完成时间": "t0"})
        store.rows("output_contract").append({
            "id": 912, "status": "待校验", "pending": True, "abnormal": False,
            "契约编号": "OC-WF3", "关联批次": "PB-WF3",
            "输出列集合": "id,country", "列顺序约定": "id,country",
            "必填列": "id,country", "行数下限": "2",
            "契约校验结论": "", "校验时间": ""})
        ok, _m, art = singleton.register_artifact(
            "OC-WF3", ["id", "country"],
            [{"id": "1", "country": "CN"}, {"id": "2", "country": "CN"}], "t1")
        singleton.validate_artifact(art.artifact_id, "t2")
        ok, _m, req = singleton.request_delivery(
            "OC-WF3", TARGET, "parquet", "t3", request_id="DR-WF-LEDGER")
        singleton.send_delivery(req.request_id, "t4", simulate_interrupt=True)
        ledger_row = next(r for r in store.rows("result_deliver")
                          if r["投递记录编号"] == "DR-WF-LEDGER")
        # 页面直接点确认送达被拦截
        entry, message = deliver_svc.run_action(ledger_row["id"], "确认送达")
        assert entry is None
        assert "查收" in message
        # 查收确认未写入后，页面动作可正常送达
        singleton.reconcile_delivery(req.request_id, False, "t5")
        entry, message = deliver_svc.run_action(ledger_row["id"], "确认送达")
        assert entry is not None
        assert entry["status"] == "已送达"
        singleton.reset()


class TestOrchestratorUsesActualColumns:
    def test_link1_id_only_candidate_rejected_by_actual_columns(self, fresh_store):
        """端到端链路1：约定列含 country，但实际产物只解析出 id 时必须拒发。"""
        from app.pipeline.integration import ParsePipelineOrchestrator

        orch = ParsePipelineOrchestrator()
        field_defs = [
            {"name": "id", "type": "str", "nullable": False},
            {"name": "country", "type": "str", "nullable": False},
        ]
        result = orch.link1_intake_to_deliver(
            batch_id="FI-IDONLY", channel="sftp-node-03",
            filename="FI-IDONLY.csv", magic_hex="EFBBBF2C",
            declared_format="csv", size_bytes=2048,
            arrive_time="2026-09-05T08:00:00",
            parser_chain=["csv_parser_v2", "csv_parser_v1"],
            template_id="ET-IDONLY", field_defs=field_defs,
            raw_lines=[{"id": "1"}, {"id": "2"}, {"id": "3"}],
            contract_columns=["id", "country"], mandatory=["id", "country"],
            min_rows=2, target_path="/data/cooked/idonly/",
            output_format="parquet", deliver_time="2026-09-05T08:30:00")
        assert result["ok"] is False
        assert result["stage"] == "output_contract"
        assert any("缺少约定列" in f for f in result["message"].split(";"))
        assert "country" in result["message"]
        # 没有任何投递记录
        assert [r for r in store.rows("result_deliver")
                if r.get("目标位置") == "/data/cooked/idonly/"] == []
        # 契约台账记录实际列、缺列与实际行数
        contract = next(r for r in store.rows("output_contract")
                        if r["契约编号"] == "OC-FI-IDONLY")
        assert contract["status"] == "未通过"
        assert contract["实际列集合"] == "id"
        assert contract["缺少列"] == "country"
        assert contract["实际行数"] == "3"


class TestFullNarrativeScenario:
    """题述最后一段的完整叙事：拒发→补 country→新缺列轮次→回执延迟→回查。"""

    def test_rejection_then_qualified_then_conflict_rounds(self, wf):
        # 1. 先申请投递只有 id 的产物：缺 country 拒发且无收件
        ok, _m, r1 = wf.register_artifact(
            CONTRACT_NO, ["id"], [{"id": "1"}, {"id": "2"}], "t1")
        wf.validate_artifact(r1.artifact_id, "t2")
        ok, msg, _req = wf.request_delivery(CONTRACT_NO, TARGET, "parquet", "t3")
        assert ok is False and "拒发" in msg
        assert not [r for r in store.rows("result_deliver")
                    if r.get("目标位置") == TARGET and r.get("status") == "已送达"]

        # 2. 补 country=CN 后提交，取得合格回执并创建申请
        ok, _m, r2 = wf.register_artifact(
            CONTRACT_NO, ["id", "country"],
            [{"id": "1", "country": "CN"}, {"id": "2", "country": "CN"}], "t4")
        wf.validate_artifact(r2.artifact_id, "t5")
        ok, _m, req = wf.request_delivery(CONTRACT_NO, TARGET, "parquet", "t6")
        assert ok is True

        # 3. 目标写入之前产出新的缺列轮次，并让回执延迟（发送响应中断）
        ok, _m, r3 = wf.register_artifact(
            CONTRACT_NO, ["id"], [{"id": "8"}, {"id": "9"}], "t7")
        wf.validate_artifact(r3.artifact_id, "t8")
        ok, _m, interrupted = wf.send_delivery(
            req.request_id, "t9", simulate_interrupt=True)
        assert ok is False and interrupted.write_unknown is True

        # 4. 打开原申请核对：续用合格产物还是因新产物缺列失去资格
        eligible, reason, detail = wf.resume_request(req.request_id)
        assert eligible is False
        assert "失去资格" in reason
        assert detail["latest_receipt"]["round_no"] == 3
        assert "country" in detail["latest_receipt"]["missing_columns"]

        # 5. 旧拒发仍可按轮次回查
        old_receipt = wf.receipt_for_artifact(r1.artifact_id)
        assert old_receipt.round_no == 1 and old_receipt.passed is False
        assert "country" in old_receipt.missing_columns

        # 6. 回执没到不重发：查收确认未写入；合格轮次恢复后才能续做
        ok, _m, rec = wf.reconcile_delivery(req.request_id, False, "t10")
        assert rec.status == "待发送"
        # 新轮次补回 country 并取得回执
        ok, _m, r4 = wf.register_artifact(
            CONTRACT_NO, ["id", "country"],
            [{"id": "1", "country": "CN"}, {"id": "2", "country": "CN"}], "t11")
        wf.validate_artifact(r4.artifact_id, "t12")
        eligible, _reason, _detail = wf.resume_request(req.request_id)
        assert eligible is True
        ok, _m, sent = wf.send_delivery(req.request_id, "t13")
        assert ok is True and sent.status == "已送达"
        # 送达内容与回执所属产物一致
        assert sent.written_columns == ["id", "country"]
        assert sent.written_rows == 2


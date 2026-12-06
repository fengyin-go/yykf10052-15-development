"""批量续查 + 异常告警续办 验收场景测试。

按任务叙事逐步回放并核对不变量：
- V1/V2（14:00 到期）纳入本轮，V3（16:00 到期）不在本轮；
- 批次一次提交多条复查，V1 取得「证书仍有效」证明，V2 证明被截住并产生缺回复告警；
- 告警受理提供原证明与历史证明有效期，同时向 V1 送达更正并核对挂接与生效轮次；
- 以 V2 原受理号回查 + 续办后只保留一个取证事实，同次请求至多办结一次；
- V2 中断不作废 V1 证明，告警托管重试不替换 V1 取证事实；
- 晚到可用结论与续办回执归并为同一事实，重复处置幂等。
"""
from __future__ import annotations

import pytest

from app.routers import recheck as recheck_router
from app.services import SERVICES
from app.services.recheck import recheck_workflow as wf
from app.store import store


@pytest.fixture(autouse=True)
def reset_scenario():
    wf.reset()
    yield
    wf.reset()


def _ocsp_rows() -> list[dict]:
    return store.rows("ocsp")


def _alert_rows() -> list[dict]:
    return store.rows("alert")


def _v2_alert_no(snap: dict) -> str:
    return next(a["告警编号"] for a in snap["alerts"] if a["证书标签"] == "V2")


class TestScenarioSeed:
    def test_v1_v2_v3_master_data_and_deadlines(self):
        ocsp = {r.get("场景标签"): r for r in _ocsp_rows() if r.get("场景标签") in ("V1", "V2", "V3")}
        assert set(ocsp) == {"V1", "V2", "V3"}
        assert ocsp["V1"]["验证编号"] == "OCSP-20261206-V1"
        assert ocsp["V1"]["颁发方"] == "云枢证书颁发中心"
        assert ocsp["V1"]["有效期至"] == "2026-12-06 14:00"
        assert ocsp["V2"]["有效期至"] == "2026-12-06 14:00"
        assert ocsp["V3"]["有效期至"] == "2026-12-06 16:00"
        assert ocsp["V3"]["本轮纳入"] == "否"
        assert ocsp["V1"]["本轮纳入"] == "是"

        certs = {r.get("场景标签"): r for r in store.rows("certificate") if r.get("场景标签")}
        assert certs["V3"]["有效期至"] == "2026-12-06 16:00"

    def test_targets_marks_v3_out_of_round(self):
        targets = {t["key"]: t for t in wf.targets()}
        assert targets["V1"]["纳入本轮"] is True
        assert targets["V2"]["纳入本轮"] is True
        assert targets["V3"]["纳入本轮"] is False
        assert "16:00" in targets["V3"]["不可选原因"]


class TestBatchSubmit:
    def test_batch_selects_only_v1_v2_and_submits_multiple(self):
        snap, msg = wf.submit_batch(["V1", "V2"], operator="验证员·林岚")
        assert snap is not None, msg
        assert "一次提交 2 条续查" in msg
        batch = snap["batches"][-1]
        assert batch["证书标签"] == ["V1", "V2"]
        assert batch["证书数"] == 2
        assert len(batch["受理单数"]) == 2
        # 受理号即后续复用的原受理号，且每张单标明原验证编号与颁发方。
        for ticket in snap["tickets"]:
            assert ticket["受理号"].startswith("RC-ACPT-")
            assert ticket["原验证编号"].startswith("OCSP-20261206-")
            assert ticket["颁发方"]
            assert ticket["有效期至"] == "2026-12-06 14:00"

    def test_v3_rejected_from_14_00_round(self):
        snap, msg = wf.submit_batch(["V3"])
        assert snap is None
        assert "V3" in msg and "16:00" in msg and "不在本轮" in msg
        assert wf.snapshot()["batches"] == []

    def test_empty_selection_rejected(self):
        snap, msg = wf.submit_batch([])
        assert snap is None and "至少选择" in msg

    def test_router_endpoint_shape(self):
        result = recheck_router.submit_batch({"cert_keys": ["V1", "V2"], "operator": "验证员·林岚"})
        assert result["ok"] is True
        assert result["snapshot"]["assertions"]["round_scope"] is True
        # 别名路径同一工作流
        alias = recheck_router.ocsp_batch_recheck({"certificates": ["CERT-V1", "CERT-V2"]})
        assert alias["ok"] is True


class TestFirstRoundResults:
    def test_v1_valid_proof_fully_labeled(self):
        snap, _ = wf.submit_batch(["V1", "V2"])
        v1 = [e for e in snap["evidences"] if e["证书标签"] == "V1"]
        assert len(v1) == 1
        ev = v1[0]
        assert ev["验证结果"] == "证书仍有效"
        assert ev["结论状态"] == "有效"
        assert ev["颁发方"] == "云枢证书颁发中心"
        assert ev["原验证编号"] == "OCSP-20261206-V1"
        assert ev["生效时刻"].startswith("2026-12-06 10:")
        assert ev["有效期至"] == "2026-12-06 14:00"
        assert ev["办结方"] == "批量续查批次"
        assert ev["请求键"] == next(t["受理号"] for t in snap["tickets"] if t["证书标签"] == "V1")

    def test_v2_withheld_creates_missing_reply_alert(self):
        snap, _ = wf.submit_batch(["V1", "V2"])
        assert not [e for e in snap["evidences"] if e["证书标签"] == "V2"]
        alerts = [a for a in snap["alerts"] if a["证书标签"] == "V2"]
        assert len(alerts) == 1
        alert = alerts[0]
        assert alert["告警类型"] == "在线验证缺回复告警"
        assert alert["等待回应证书"] == "V2（CERT-V2）"
        assert alert["续查受理号"] == next(t["受理号"] for t in snap["tickets"] if t["证书标签"] == "V2")
        assert alert["abnormal"] is True and alert["pending"] is True
        # 待办记录此前已收到的证明：V2 原证明（14:00 有效）+ 同批次 V1 新证明（14:00 有效）
        proofs = alert["之前已收到的证明"]
        assert len(proofs) == 2
        v2_original = next(p for p in proofs if p["原验证编号"] == "OCSP-20261206-V2")
        assert v2_original["有效期至"] == "2026-12-06 14:00"
        v1_proof = next(p for p in proofs if p["原验证编号"] == "OCSP-20261206-V1")
        assert v1_proof["有效期至"] == "2026-12-06 14:00"
        # 告警已镜像到通用 alert 模块，工作台 / 概览可见
        mirrored = next(r for r in _alert_rows() if r["告警编号"] == alert["告警编号"])
        assert mirrored["来源"] == "ocsp_recheck"
        assert mirrored["续查受理号"] == alert["续查受理号"]
        assert mirrored["abnormal"] is True
        assert mirrored["status"] == "待确认"


class TestAlertAcceptAndCorrection:
    def test_accept_provides_original_proof(self):
        snap, _ = wf.submit_batch(["V1", "V2"])
        no = _v2_alert_no(snap)
        accepted, msg = wf.accept_alert(no)
        assert accepted is not None
        assert "原证明" in msg
        alert = next(a for a in accepted["alerts"] if a["告警编号"] == no)
        assert alert["处置状态"] == "已受理·值班员接办"
        assert alert["原证明"]["原验证编号"] == "OCSP-20261206-V2"
        ticket = next(t for t in accepted["tickets"] if t["证书标签"] == "V2")
        assert any(c["轮次"] == 2 and c["动作"] == "异常告警受理" for c in ticket["请求链"])

    def test_v1_correction_links_original_request_and_round(self):
        snap, _ = wf.submit_batch(["V1", "V2"])
        v1_ticket = next(t for t in snap["tickets"] if t["证书标签"] == "V1")
        v1_before = next(e for e in snap["evidences"] if e["证书标签"] == "V1")
        fingerprint_before = {k: v1_before[k] for k in ("取证事实编号", "生效时刻", "验证结果", "请求键")}

        wf.accept_alert(_v2_alert_no(snap))
        corrected, msg = wf.deliver_correction("V1")
        assert corrected is not None, msg
        corr = corrected["corrections"][-1]
        assert corr["证书标签"] == "V1"
        # 原颁发请求接上：更正挂的就是 V1 首轮续查原受理号
        assert corr["请求键"] == v1_ticket["受理号"]
        assert corr["续查受理号"] == v1_ticket["受理号"]
        assert corr["原验证编号"] == "OCSP-20261206-V1"
        assert corr["原请求已接上"] is True
        # 受理 V2 告警后流程进入第 2 轮，更正记在第 2 轮生效
        assert corr["生效轮次"] == 2
        # V1 原取证事实不被更正替换
        v1_after = next(e for e in corrected["evidences"] if e["证书标签"] == "V1")
        assert {k: v1_after[k] for k in ("取证事实编号", "生效时刻", "验证结果", "请求键")} == fingerprint_before
        assert corr["更正编号"] in v1_after["更正引用"]
        assert len([e for e in corrected["evidences"] if e["证书标签"] == "V1"]) == 1


class TestHandleContinuation:
    def test_handle_continues_with_original_accept_and_keeps_one_fact(self):
        snap, _ = wf.submit_batch(["V1", "V2"])
        v2_no = _v2_alert_no(snap)
        wf.accept_alert(v2_no)
        wf.deliver_correction("V1")
        final, msg = wf.handle_alert(v2_no)
        assert final is not None, msg
        assert final["all_passed"] is True
        assert all(c["pass"] for c in final["checks"]), [c for c in final["checks"] if not c["pass"]]

        v2_evs = [e for e in final["evidences"] if e["证书标签"] == "V2"]
        assert len(v2_evs) == 1  # 只保留一个取证事实
        ev = v2_evs[0]
        v2_ticket = next(t for t in final["tickets"] if t["证书标签"] == "V2")
        assert ev["请求键"] == v2_ticket["受理号"] == next(
            t["受理号"] for t in snap["tickets"] if t["证书标签"] == "V2"
        )  # 仍是原受理号
        assert ev["原验证编号"] == "OCSP-20261206-V2"
        assert ev["颁发方"] == "云枢证书颁发中心"
        assert ev["生效时刻"] and ev["有效期至"] == "2026-12-06 14:00"
        assert ev["取证轮次"] == 2

        # 同次请求办结记录唯一
        v2_conclusions = [c for c in final["conclusions"] if c["证书标签"] == "V2"]
        assert len(v2_conclusions) == 1
        assert v2_conclusions[0]["办结方"] == "异常告警续办"

        # 告警待办与通用 alert 记录同步为已办结 / 已确认
        alert = next(a for a in final["alerts"] if a["告警编号"] == v2_no)
        assert alert["closed"] is True
        assert alert["generic_status"] == "已确认"
        mirrored = next(r for r in _alert_rows() if r["告警编号"] == v2_no)
        assert mirrored["status"] == "已确认"
        assert "已办结" in mirrored["处置状态"]

        # 批次整体闭合且只闭合一次
        batch = final["batches"][-1]
        assert batch["状态"] == "已办结" and batch["closed"] is True
        assert batch["办结数"] == 2

        # V1 证明未被托管重试替换 / 作废
        v1_evs = [e for e in final["evidences"] if e["证书标签"] == "V1"]
        assert len(v1_evs) == 1
        assert v1_evs[0]["办结方"] == "批量续查批次"
        assert not any(e["证书标签"] == "V1" and e["办结方"].startswith("异常告警") for e in final["evidences"])

    def test_repeat_handle_is_idempotent_once_only(self):
        snap, _ = wf.submit_batch(["V1", "V2"])
        no = _v2_alert_no(snap)
        first, m1 = wf.handle_alert(no)
        assert first["assertions"]["v2_single_evidence"] is True
        second, m2 = wf.handle_alert(no)
        assert "已办结" in m2 and "不重复续办" in m2
        assert len([e for e in second["evidences"] if e["证书标签"] == "V2"]) == 1
        assert len([c for c in second["conclusions"] if c["证书标签"] == "V2"]) == 1

    def test_late_issuer_proof_merges_into_single_fact(self):
        snap, _ = wf.submit_batch(["V1", "V2"])
        no = _v2_alert_no(snap)
        late, msg = wf.simulate_late_proof("V2")
        assert late is not None and "晚到" in msg
        final, msg = wf.handle_alert(no)
        assert final is not None, msg
        v2_evs = [e for e in final["evidences"] if e["证书标签"] == "V2"]
        assert len(v2_evs) == 1  # 晚到结论与续办回执归并，不产生第二个取证事实
        assert set(v2_evs[0]["取证轮次列表"]) == {1, 2}
        assert len([c for c in final["conclusions"] if c["证书标签"] == "V2"]) == 1
        assert final["assertions"]["v2_single_evidence"] is True

    def test_generic_alert_action_dispatches_workflow(self):
        snap, _ = wf.submit_batch(["V1", "V2"])
        no = _v2_alert_no(snap)
        row = next(r for r in _alert_rows() if r["告警编号"] == no)
        alert_svc = SERVICES["alert"]
        updated, message = alert_svc.run_action(row["id"], "回查并续办")
        assert updated is not None
        assert updated["status"] == "已确认"
        assert "续办办结" in message or "已办结" in message
        final = wf.snapshot()
        assert len([e for e in final["evidences"] if e["证书标签"] == "V2"]) == 1

    def test_generic_alert_action_on_unlinked_row_is_friendly(self):
        wf.submit_batch(["V1", "V2"])
        seed_alert = next(r for r in _alert_rows() if r["告警编号"] == "ALER-0001")
        updated, message = SERVICES["alert"].run_action(seed_alert["id"], "回查并续办")
        assert updated is not None
        assert "未关联在线验证续查受理单" in message


class TestRunScript:
    def test_one_click_script_full_narrative(self):
        snap = wf.run_script()
        assert snap["all_passed"] is True
        failed = [c["key"] for c in snap["checks"] if not c["pass"]]
        assert failed == []
        # 终态：2 个取证事实（V1、V2 各一）、1 条更正、1 张办结告警、1 个批次
        assert {e["证书标签"] for e in snap["evidences"]} == {"V1", "V2"}
        assert len(snap["corrections"]) == 1
        assert snap["alerts"][0]["closed"] is True
        assert snap["batches"][0]["closed"] is True

    def test_http_run_script_router(self):
        result = recheck_router.run_script()
        assert result["ok"] is True
        assert result["snapshot"]["all_passed"] is True

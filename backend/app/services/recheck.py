"""在线验证「批量续查 + 异常告警续办」跨模块领域工作流。

业务主线（与验收场景一一对应）：

1. 验证员多选 14:00 到期的 V1、V2 一次提交批量续查；16:00 到期的 V3 不在本轮。
2. 批次为每张证书生成一张续查受理单（含原受理号 / 同次请求键），并向颁发方发起首轮请求：
   - V1 返回「证书仍有效」，采纳为取证事实（标明颁发方、原验证编号、生效时刻、有效期）；
   - V2 回执中断、证明被暂时截住，不产生取证事实，自动向 ``alert`` 模块移交一张
     「缺回复」异常告警，告警待办记录等待哪张证书、此前已收到的证明及其有效期。
3. 值班员在异常告警上受理并按续查受理单回查颁发方请求，再以 **V2 原受理号** 触发续办；
   即使颁发方可能已在回查前返回可用结论，取证事实也按（证书 + 同次请求）幂等归并，
   最终 V2 只保留一个取证事实。
4. 处置结果同步回告警待办与通用 alert 记录；批次与告警对同一证书的同次请求至多办结一次。
5. 向 V1 送达的颁发方更正挂接其首轮原受理请求（原颁发请求接上），并记录生效轮次；
   告警托管重试只作用于 V2，绝不会替换已经取得的 V1 证明；V2 中断也不作废 V1 证明。

状态整体存放在 sqlite ``modules`` 表的 ``ocsp_recheck`` 键下（单文档聚合），
告警同时镜像为通用 ``alert`` 模块记录，便于既有工作台 / 概览 / 导出复用。
"""
from __future__ import annotations

import json
import threading
from contextlib import contextmanager
from copy import deepcopy
from typing import Any, Iterator

from app.scenario import (
    ALERT_OWNER,
    CERT_BY_KEY,
    CERT_DEFS,
    CLOCK_START_MINUTE,
    DUTY_OFFICER,
    ROUND_CUTOFF,
    SCENARIO_DATE,
    scenario_certificate_rows,
    scenario_ocsp_rows,
)
from app.seed import SEED_ROWS
from app.store import store

STATE_MODULE = "ocsp_recheck"
ALERT_MODULE = "alert"
OCSP_MODULE = "ocsp"
CERT_MODULE = "certificate"

DATE_COMPACT = SCENARIO_DATE.replace("-", "")


def _initial_state() -> dict[str, Any]:
    return {
        "schema": "ocsp-batch-recheck/v1",
        "clock": CLOCK_START_MINUTE,
        "active_round": 1,
        "seq": {"batch": 0, "ticket": 0, "evidence": 0, "correction": 0, "alert": 0, "event": 0},
        # 颁发方脚本：首轮 V2 证明被截住；可通过控制接口模拟恢复 / 晚到结论。
        "script": {
            "v2_withheld_round1": True,
            "v2_channel_recovered": False,
            "v2_late_proof": False,
            "v2_continue_blocked": False,
        },
        "batches": [],
        "tickets": [],
        "evidences": [],
        "corrections": [],
        "alerts": [],
        "events": [],
        "conclusions": [],
        # 颁发方侧请求登记簿：请求键（=续查原受理号） -> 请求链与在途结论。
        "issuer_requests": {},
        "issuer_inbox": {},
    }


class RecheckWorkflow:
    """批量续查与告警续办的状态机；写操作在一个 sqlite 事务内完成多模块镜像。"""

    def __init__(self) -> None:
        self._lock = threading.RLock()

    # ------------------------------------------------------------------ 持久化
    @contextmanager
    def _transaction(self) -> Iterator[tuple[list[dict[str, Any]], Any]]:
        """打开 STATE_MODULE 写事务，yield 状态记录列表与同一连接；退出时统一提交。"""
        with store.edit(STATE_MODULE):
            _db, _module, state_rows = store.active.get()
            yield state_rows, _db

    @staticmethod
    def _ensure_doc(state_rows: list[dict[str, Any]]) -> dict[str, Any]:
        if state_rows:
            return state_rows[0]
        doc = _initial_state()
        state_rows.append(doc)
        return doc

    def _load_state(self) -> dict[str, Any]:
        rows = store.rows(STATE_MODULE)
        return rows[0] if rows else _initial_state()

    def bootstrap(self) -> None:
        """确保场景文档与 V1/V2/V3 主数据就位（幂等，不重置既有流程）。"""
        with self._lock, self._transaction() as (state_rows, db):
            self._ensure_doc(state_rows)
            self._upsert_master_rows(db, OCSP_MODULE, scenario_ocsp_rows(), "验证编号")
            self._upsert_master_rows(db, CERT_MODULE, scenario_certificate_rows(), "证书编号")

    @staticmethod
    def _upsert_master_rows(db: Any, module: str, scenario_rows: list[dict[str, Any]], key_field: str) -> None:
        rows = store.read(db, module)
        index = {str(row.get(key_field)): row for row in rows}
        for item in scenario_rows:
            existing = index.get(str(item[key_field]))
            if existing is None:
                rows.append(deepcopy(item))
            else:
                existing.update(deepcopy(item))
        db.execute(
            "UPDATE modules SET records=? WHERE name=?",
            (json.dumps(rows, ensure_ascii=False), module),
        )

    def reset(self) -> dict[str, Any]:
        """把场景恢复到脚本开始前：清空工作流聚合，并还原 ocsp/certificate/alert 种子。"""
        with self._lock, self._transaction() as (state_rows, db):
            state_rows.clear()
            state_rows.append(_initial_state())
            for module in (OCSP_MODULE, CERT_MODULE, ALERT_MODULE):
                baseline = deepcopy(SEED_ROWS.get(module, []))
                db.execute(
                    "UPDATE modules SET records=? WHERE name=?",
                    (json.dumps(baseline, ensure_ascii=False), module),
                )
        return self.snapshot()

    # ------------------------------------------------------------------ 工具
    @staticmethod
    def _tick(state: dict[str, Any], step: int = 1) -> str:
        state["clock"] += step
        total = state["clock"]
        return f"{SCENARIO_DATE} {total // 60:02d}:{total % 60:02d}"

    @staticmethod
    def _next(state: dict[str, Any], kind: str) -> int:
        state["seq"][kind] += 1
        return state["seq"][kind]

    def _event(
        self,
        state: dict[str, Any],
        *,
        phase: str,
        kind: str,
        summary: str,
        cert_key: str | None = None,
        accept_no: str | None = None,
        detail: dict[str, Any] | None = None,
        at: str | None = None,
    ) -> dict[str, Any]:
        seq = self._next(state, "event")
        event = {
            "id": seq,
            "事件编号": f"EVT-{seq:04d}",
            "时刻": at or self._tick(state),
            "阶段": phase,
            "类型": kind,
            "摘要": summary,
            "证书标签": cert_key,
            "续查受理号": accept_no,
            "详情": detail or {},
        }
        state["events"].append(event)
        return event

    @staticmethod
    def targets() -> list[dict[str, Any]]:
        """可多选的快失效凭证；V1/V2 在 14:00 本轮内，V3（16:00）明确不在本轮。"""
        result = []
        for item in CERT_DEFS:
            in_round = item["expires_at"] <= ROUND_CUTOFF
            result.append(
                {
                    "key": item["key"],
                    "证书标签": item["key"],
                    "cert_key": item["key"],
                    "证书编号": item["cert_no"],
                    "验证编号": item["verify_no"],
                    "原验证编号": item["verify_no"],
                    "颁发方": item["issuer"],
                    "有效期至": item["expires_at"],
                    "结论生效时刻": item["original_effective_at"],
                    "原颁发请求号": item["original_request_no"],
                    "负责人": item["owner"],
                    "本轮截点": ROUND_CUTOFF,
                    "纳入本轮": bool(in_round),
                    "in_round": bool(in_round),
                    "默认勾选": bool(in_round),
                    "不可选原因": None if in_round else f"有效期至 {item['expires_at']}，晚于本轮截点 {ROUND_CUTOFF[11:]}，不在本轮",
                }
            )
        return result

    @staticmethod
    def _normalize_keys(raw: Any) -> list[str]:
        if raw is None:
            return []
        if isinstance(raw, str):
            candidates: list[Any] = [raw]
        elif isinstance(raw, list):
            candidates = raw
        elif isinstance(raw, dict):
            candidates = [raw]
        else:
            candidates = []
        keys: list[str] = []
        for candidate in candidates:
            if isinstance(candidate, dict):
                value = candidate.get("cert_key") or candidate.get("key") or candidate.get("证书标签") or candidate.get("证书编号") or candidate.get("验证编号")
            else:
                value = candidate
            if not value:
                continue
            text = str(value).strip()
            upper = text.upper()
            mapped = None
            for key, defn in CERT_BY_KEY.items():
                if upper == key or text == defn["cert_no"] or text == defn["verify_no"]:
                    mapped = key
                    break
            if mapped and mapped not in keys:
                keys.append(mapped)
        return keys

    # ------------------------------------------------------------ 通用告警镜像
    @staticmethod
    def _sync_alert_rows(db: Any, state: dict[str, Any]) -> None:
        """把工作流告警待办 upsert 到通用 alert 模块（同一事务）。"""
        rows = store.read(db, ALERT_MODULE)
        by_no = {str(row.get("告警编号")): row for row in rows}
        for alert in state["alerts"]:
            row = by_no.get(alert["告警编号"])
            payload = {
                "告警编号": alert["告警编号"],
                "告警类型": alert["告警类型"],
                "告警时间": alert["告警时间"],
                "处置状态": alert["处置状态"],
                "负责人": alert["负责人"],
                "附注": alert["附注"],
                "来源": "ocsp_recheck",
                "关联模块": "ocsp",
                "关联批次编号": alert.get("关联批次编号"),
                "续查受理号": alert.get("续查受理号"),
                "请求键": alert.get("请求键"),
                "证书标签": alert.get("证书标签"),
                "等待回应证书": alert.get("等待回应证书"),
                "待办事项": alert.get("待办事项"),
                "已收证明": json.dumps(alert.get("之前已收到的证明", []), ensure_ascii=False),
                "生效轮次": alert.get("生效轮次"),
            }
            if row is None:
                numeric_ids = [int(r["id"]) for r in rows if str(r.get("id", "")).isdigit()]
                row = {"id": max(numeric_ids, default=0) + 1}
                rows.append(row)
                by_no[alert["告警编号"]] = row
            row.update(payload)
            row["status"] = alert["generic_status"]
            row["pending"] = alert["pending"]
            row["abnormal"] = alert["abnormal"]
            alert["alert_id"] = row["id"]
        db.execute(
            "UPDATE modules SET records=? WHERE name=?",
            (json.dumps(rows, ensure_ascii=False), ALERT_MODULE),
        )

    # ------------------------------------------------------------------ 提交批次
    def submit_batch(
        self,
        cert_keys: Any,
        *,
        operator: str | None = None,
        note: str | None = None,
        strict_round: bool = True,
    ) -> tuple[dict[str, Any] | None, str]:
        keys = self._normalize_keys(cert_keys)
        if not keys:
            return None, "请至少选择一张快失效凭证（V1 / V2）后再提交批量续查"
        out_of_round = [k for k in keys if not CERT_BY_KEY[k]["expires_at"] <= ROUND_CUTOFF]
        if out_of_round and strict_round:
            labels = "、".join(f"{k}（有效期至 {CERT_BY_KEY[k]['expires_at']}）" for k in out_of_round)
            return None, f"{labels} 晚于本轮截点 {ROUND_CUTOFF[11:]}，不在本轮批量续查范围；本轮仅受理 14:00 到期的 V1、V2"

        operator = operator or DUTY_OFFICER
        with self._lock, self._transaction() as (state_rows, db):
            state = self._ensure_doc(state_rows)
            batch_seq = self._next(state, "batch")
            batch_no = f"RC-BATCH-{DATE_COMPACT}-{batch_seq:03d}"
            submitted_at = self._tick(state)
            batch = {
                "id": batch_seq,
                "批次编号": batch_no,
                "batch_no": batch_no,
                "提交时刻": submitted_at,
                "提交人": operator,
                "备注": note or "验证员多选快失效凭证，一次提交多条在线验证续查",
                "证书标签": keys,
                "证书数": len(keys),
                "受理单数": [],
                "状态": "续查已提交",
                "closed": False,
                "closed_at": None,
                "办结数": 0,
                "缺回复数": 0,
            }
            state["batches"].append(batch)
            self._event(
                state, phase="第一轮·批量续查", kind="批次提交",
                summary=f"提交批量续查批次 {batch_no}，包含 {len(keys)} 张凭证：{'、'.join(keys)}（V3 不在本轮）",
                accept_no=batch_no, detail={"cert_keys": keys, "operator": operator}, at=submitted_at,
            )

            for key in keys:
                ticket = self._create_ticket(state, batch, key, submitted_at)
                batch["受理单数"].append(ticket["受理号"])
                self._dispatch_round1(state, ticket)

            batch["办结数"] = sum(
                1 for t in state["tickets"]
                if t["批次编号"] == batch_no and t.get("取证事实编号")
            )
            batch["缺回复数"] = sum(
                1 for t in state["tickets"]
                if t["批次编号"] == batch_no and t["状态"] == "缺回复待告警"
            )
            if batch["缺回复数"] == 0:
                batch["状态"] = "已办结"
                batch["closed"] = True
                batch["closed_at"] = self._tick(state)
            else:
                batch["状态"] = "部分取证·缺回复已转异常告警"

            self._sync_alert_rows(db, state)
            snapshot = self._snapshot_state(state)
            msg = (
                f"批次 {batch_no} 已一次提交 {len(keys)} 条续查："
                f"{batch['办结数']} 条已取得有效证明，{batch['缺回复数']} 条回执中断已转异常告警"
            )
            return snapshot, msg

    def _create_ticket(self, state: dict[str, Any], batch: dict[str, Any], key: str, at: str) -> dict[str, Any]:
        defn = CERT_BY_KEY[key]
        seq = self._next(state, "ticket")
        accept_no = f"RC-ACPT-{key}-{DATE_COMPACT}-{seq:03d}"
        original_proof = {
            "证明名称": defn["verify_no"],
            "原验证编号": defn["verify_no"],
            "颁发方": defn["issuer"],
            "验证结果": "证书仍有效",
            "结论状态": "有效",
            "生效时刻": defn["original_effective_at"],
            "有效期至": defn["expires_at"],
            "来源": "单笔在线验证确认",
        }
        ticket = {
            "id": seq,
            "受理号": accept_no,
            "accept_no": accept_no,
            "请求键": accept_no,
            "批次编号": batch["批次编号"],
            "证书标签": key,
            "cert_key": key,
            "证书编号": defn["cert_no"],
            "颁发方": defn["issuer"],
            "原验证编号": defn["verify_no"],
            "原颁发请求号": defn["original_request_no"],
            "有效期至": defn["expires_at"],
            "首轮时刻": at,
            "当前轮次": 1,
            "状态": "已受理·等待颁发方回执",
            "等待回应": True,
            "原证明": original_proof,
            "请求链": [
                {"轮次": 1, "动作": "批量续查受理", "时刻": at, "受理号": accept_no, "渠道": "批量续查批次"}
            ],
            "响应记录": [],
            "取证事实编号": None,
            "evidence_id": None,
            "告警编号": None,
            "办结方": None,
        }
        state["tickets"].append(ticket)
        # 颁发方请求登记簿：续办必须挂在同一请求（原受理号）下。
        state["issuer_requests"][accept_no] = {
            "请求键": accept_no,
            "受理号": accept_no,
            "证书标签": key,
            "原验证编号": defn["verify_no"],
            "原颁发请求号": defn["original_request_no"],
            "创建轮次": 1,
            "创建时刻": at,
            "请求链": [{"轮次": 1, "动作": "首轮批量续查请求", "时刻": at, "受理号": accept_no}],
            "查询记录": [],
        }
        self._event(
            state, phase="第一轮·批量续查", kind="续查受理",
            summary=f"为 {key}（{defn['cert_no']}）生成续查受理单 {accept_no}，原验证编号 {defn['verify_no']}",
            cert_key=key, accept_no=accept_no,
            detail={"颁发方": defn["issuer"], "有效期至": defn["expires_at"], "原证明": original_proof},
            at=at,
        )
        return ticket

    def _adopt_evidence(
        self,
        state: dict[str, Any],
        ticket: dict[str, Any],
        proof: dict[str, Any],
        *,
        round_: int,
        source: str,
        by: str,
        at: str,
    ) -> tuple[dict[str, Any], bool]:
        """按（证书 + 同次请求键）幂等采纳取证事实；重复回执归并到同一事实。"""
        existing = next(
            (e for e in state["evidences"]
             if e["证书标签"] == ticket["证书标签"] and e["请求键"] == ticket["请求键"]),
            None,
        )
        receipt = {
            "轮次": round_,
            "来源": source,
            "时刻": at,
            "回执编号": proof.get("回执编号"),
            "生效时刻": proof.get("生效时刻"),
        }
        if existing is not None:
            existing["回执链"].append(receipt)
            if round_ not in existing["取证轮次列表"]:
                existing["取证轮次列表"].append(round_)
            return existing, False

        seq = self._next(state, "evidence")
        fact_no = f"RC-EVID-{ticket['证书标签']}-{seq:03d}"
        evidence = {
            "id": seq,
            "取证事实编号": fact_no,
            "证书标签": ticket["证书标签"],
            "证书编号": ticket["证书编号"],
            "颁发方": ticket["颁发方"],
            "原验证编号": ticket["原验证编号"],
            "原颁发请求号": ticket["原颁发请求号"],
            "续查受理号": ticket["受理号"],
            "请求键": ticket["请求键"],
            "验证结果": proof.get("验证结果", "证书仍有效"),
            "结论状态": proof.get("结论状态", "有效"),
            "生效时刻": proof.get("生效时刻", at),
            "有效期至": ticket["有效期至"],
            "回执编号": proof.get("回执编号"),
            "取证轮次": round_,
            "取证轮次列表": [round_],
            "来源": source,
            "办结方": by,
            "采纳时刻": at,
            "回执链": [receipt],
            "更正引用": [],
        }
        state["evidences"].append(evidence)
        ticket["evidence_id"] = seq
        ticket["取证事实编号"] = fact_no
        ticket["等待回应"] = False
        return evidence, True

    def _conclude_once(
        self,
        state: dict[str, Any],
        ticket: dict[str, Any],
        evidence: dict[str, Any],
        *,
        by: str,
        at: str,
    ) -> tuple[dict[str, Any], bool]:
        """同一证书的同次请求至多办结一次；返回（办结记录, 是否本次新办结）。"""
        existing = next((c for c in state["conclusions"] if c["请求键"] == ticket["请求键"]), None)
        if existing is not None:
            ticket["状态"] = "已取证办结"
            ticket["办结方"] = existing["办结方"]
            return existing, False
        record = {
            "请求键": ticket["请求键"],
            "续查受理号": ticket["受理号"],
            "证书标签": ticket["证书标签"],
            "办结方": by,
            "取证事实编号": evidence["取证事实编号"],
            "时刻": at,
        }
        state["conclusions"].append(record)
        ticket["状态"] = "已取证办结"
        ticket["办结方"] = by
        ticket["当前轮次"] = max(ticket["当前轮次"], evidence.get("取证轮次", 1))
        return record, True

    @staticmethod
    def _proof_payload(ticket: dict[str, Any], *, round_: int, receipt_no: str, at: str) -> dict[str, Any]:
        return {
            "验证结果": "证书仍有效",
            "结论状态": "有效",
            "颁发方": ticket["颁发方"],
            "原验证编号": ticket["原验证编号"],
            "生效时刻": at,
            "有效期至": ticket["有效期至"],
            "回执编号": receipt_no,
            "轮次": round_,
        }

    def _dispatch_round1(self, state: dict[str, Any], ticket: dict[str, Any]) -> None:
        key = ticket["证书标签"]
        at = self._tick(state, 2)
        if key == "V1":
            # 脚本：V1 首轮即返回「证书仍有效」可用证明。
            proof = self._proof_payload(ticket, round_=1, receipt_no=f"ISSUER-RCP-{key}-R1", at=at)
            ticket["响应记录"].append({"轮次": 1, "时刻": at, "结果": "已返回可用证明", "回执编号": proof["回执编号"]})
            evidence, _created = self._adopt_evidence(
                state, ticket, proof, round_=1, source="首轮批量续查·颁发方回执", by="批量续查批次", at=at,
            )
            self._conclude_once(state, ticket, evidence, by="批量续查批次", at=at)
            self._event(
                state, phase="第一轮·批量续查", kind="颁发方回执",
                summary=f"V1 收到颁发方回执：证书仍有效，证明 {evidence['取证事实编号']} 已采纳（有效至 {ticket['有效期至']}）",
                cert_key=key, accept_no=ticket["受理号"],
                detail={"取证事实编号": evidence["取证事实编号"], "颁发方": ticket["颁发方"],
                        "原验证编号": ticket["原验证编号"], "生效时刻": proof["生效时刻"]}, at=at,
            )
            return

        if key == "V2":
            if state["script"].get("v2_withheld_round1", True):
                # 脚本：暂时截住 V2 的证明，回执中断 → 无有效结论 → 缺回复告警。
                ticket["响应记录"].append({
                    "轮次": 1, "时刻": at, "结果": "回执中断",
                    "原因": "颁发方响应链路中断，V2 证明被暂时截住，未取得可用结论",
                })
                ticket["状态"] = "缺回复待告警"
                ticket["等待回应"] = True
                self._event(
                    state, phase="第一轮·批量续查", kind="回执中断",
                    summary="V2 续查回执中断：颁发方证明被暂时截住，本轮无有效结论，移交异常告警",
                    cert_key=key, accept_no=ticket["受理号"],
                    detail={"原因": "回执中断/证明截住"}, at=at,
                )
                self._create_missing_reply_alert(state, ticket, at)
                return
            # 若脚本已恢复，首轮即可取到证明（正常分支）。
            proof = self._proof_payload(ticket, round_=1, receipt_no=f"ISSUER-RCP-{key}-R1", at=at)
            ticket["响应记录"].append({"轮次": 1, "时刻": at, "结果": "已返回可用证明", "回执编号": proof["回执编号"]})
            evidence, _ = self._adopt_evidence(
                state, ticket, proof, round_=1, source="首轮批量续查·颁发方回执", by="批量续查批次", at=at,
            )
            self._conclude_once(state, ticket, evidence, by="批量续查批次", at=at)

    def _prior_proofs_for_alert(self, state: dict[str, Any], ticket: dict[str, Any]) -> list[dict[str, Any]]:
        """告警待办中记录的「之前已收到的证明及其有效期」（含 V2 原证明与同批次 V1 新证明）。"""
        proofs: list[dict[str, Any]] = [deepcopy(ticket["原证明"])]
        batch_accepts = {
            t["受理号"] for t in state["tickets"] if t["批次编号"] == ticket["批次编号"]
        }
        for ev in state["evidences"]:
            if ev["续查受理号"] not in batch_accepts or ev["证书标签"] == ticket["证书标签"]:
                continue
            proofs.append({
                "证明名称": ev["取证事实编号"],
                "原验证编号": ev["原验证编号"],
                "颁发方": ev["颁发方"],
                "验证结果": ev["验证结果"],
                "生效时刻": ev["生效时刻"],
                "有效期至": ev["有效期至"],
                "来源": f"同批次已采纳取证事实（{ev['来源']}）",
            })
        return proofs

    def _create_missing_reply_alert(self, state: dict[str, Any], ticket: dict[str, Any], at: str) -> dict[str, Any]:
        existing = next((a for a in state["alerts"] if a["请求键"] == ticket["请求键"]), None)
        if existing is not None:
            ticket["告警编号"] = existing["告警编号"]
            return existing
        seq = self._next(state, "alert")
        alert_no = f"ALER-RC-{ticket['证书标签']}-{DATE_COMPACT}-{seq:03d}"
        prior = self._prior_proofs_for_alert(state, ticket)
        alert = {
            "id": seq,
            "alert_id": None,
            "告警编号": alert_no,
            "告警类型": "在线验证缺回复告警",
            "告警时间": at,
            "处置状态": "待受理·缺回复",
            "负责人": ALERT_OWNER,
            "附注": (
                f"续查受理单 {ticket['受理号']}（{ticket['证书标签']} {ticket['证书编号']}）"
                "首轮回执中断、无有效结论，按规则交异常告警接办；须按受理单回查颁发方并以原受理号续办。"
            ),
            "来源": "ocsp_recheck",
            "关联模块": "ocsp",
            "关联批次编号": ticket["批次编号"],
            "续查受理号": ticket["受理号"],
            "请求键": ticket["请求键"],
            "证书标签": ticket["证书标签"],
            "证书编号": ticket["证书编号"],
            "颁发方": ticket["颁发方"],
            "等待回应证书": f"{ticket['证书标签']}（{ticket['证书编号']}）",
            "待办事项": "按续查受理单回查颁发方请求，并以 V2 原受理号触发在线验证续办",
            "原证明": deepcopy(ticket["原证明"]),
            "之前已收到的证明": prior,
            "处置记录": [],
            "generic_status": "待确认",
            "pending": True,
            "abnormal": True,
            "closed": False,
            "生效轮次": 1,
        }
        state["alerts"].append(alert)
        ticket["告警编号"] = alert_no
        self._event(
            state, phase="第二轮·异常告警", kind="告警接办",
            summary=f"生成缺回复告警 {alert_no}：等待 {ticket['证书标签']} 对受理号 {ticket['受理号']} 的回应；已登记 {len(prior)} 份此前证明及有效期",
            cert_key=ticket["证书标签"], accept_no=ticket["受理号"],
            detail={"告警编号": alert_no, "等待回应证书": alert["等待回应证书"], "已收证明": prior}, at=at,
        )
        return alert

    # ------------------------------------------------------------- 颁发方控制
    def simulate_late_proof(self, cert_key: str = "V2") -> tuple[dict[str, Any] | None, str]:
        """模拟「颁发方可能已返回可用结论」：一份晚到的 V2 可用结论进入颁发方收件箱。"""
        key = cert_key.upper()
        if key not in CERT_BY_KEY:
            return None, f"未知凭证：{cert_key}"
        with self._lock, self._transaction() as (state_rows, db):
            state = self._ensure_doc(state_rows)
            ticket = self._latest_ticket(state, key)
            if ticket is None:
                return None, f"{key} 尚未提交批量续查，没有可回查的受理单"
            at = self._tick(state)
            proof = self._proof_payload(ticket, round_=1, receipt_no=f"ISSUER-RCP-{key}-LATE", at=at)
            state["issuer_inbox"][ticket["请求键"]] = proof
            state["script"]["v2_late_proof"] = True
            req = state["issuer_requests"].get(ticket["请求键"])
            if req is not None:
                req["晚到结论"] = proof
            self._event(
                state, phase="第二轮·异常告警", kind="颁发方晚到回执",
                summary=f"颁发方在告警准备续查前已返回 {key} 可用结论（回执 {proof['回执编号']}），等待告警回查归并",
                cert_key=key, accept_no=ticket["受理号"], detail={"proof": proof}, at=at,
            )
            self._sync_alert_rows(db, state)
            return self._snapshot_state(state), f"颁发方已就 {ticket['受理号']} 返回晚到可用结论"

    def recover_issuer_channel(self, cert_key: str = "V2") -> tuple[dict[str, Any] | None, str]:
        key = cert_key.upper()
        if key not in CERT_BY_KEY:
            return None, f"未知凭证：{cert_key}"
        with self._lock, self._transaction() as (state_rows, db):
            state = self._ensure_doc(state_rows)
            state["script"]["v2_withheld_round1"] = False
            state["script"]["v2_channel_recovered"] = True
            at = self._tick(state)
            self._event(
                state, phase="第二轮·异常告警", kind="颁发方链路恢复",
                summary=f"颁发方 {key} 回执链路恢复，截住的证明可在回查 / 续办时取得",
                cert_key=key, at=at,
            )
            self._sync_alert_rows(db, state)
            return self._snapshot_state(state), f"颁发方 {key} 链路已恢复"

    # ------------------------------------------------------------- 告警受理
    @staticmethod
    def _find_alert(state: dict[str, Any], ref: Any) -> dict[str, Any] | None:
        if ref is None:
            return None
        text = str(ref).strip()
        for alert in state["alerts"]:
            if text in (
                str(alert.get("id")),
                str(alert.get("alert_id")),
                alert.get("告警编号"),
            ):
                return alert
        try:
            numeric = int(text)
        except (TypeError, ValueError):
            return None
        return next((a for a in state["alerts"] if a.get("alert_id") == numeric), None)

    @staticmethod
    def _latest_ticket(state: dict[str, Any], key: str) -> dict[str, Any] | None:
        tickets = [t for t in state["tickets"] if t["证书标签"] == key]
        return tickets[-1] if tickets else None

    def accept_alert(self, ref: Any, *, operator: str | None = None) -> tuple[dict[str, Any] | None, str]:
        with self._lock, self._transaction() as (state_rows, db):
            state = self._ensure_doc(state_rows)
            alert = self._find_alert(state, ref)
            if alert is None:
                return None, f"未找到关联续查的异常告警：{ref}"
            if alert["closed"]:
                return self._snapshot_state(state), f"告警 {alert['告警编号']} 已办结，无需重复受理"
            at = self._tick(state)
            alert["处置状态"] = "已受理·值班员接办"
            alert["generic_status"] = "待确认"
            alert["pending"] = True
            alert["受理人"] = operator or DUTY_OFFICER
            alert["受理时刻"] = at
            alert["处置记录"].append({"时刻": at, "动作": "告警受理", "处理人": alert["受理人"],
                                      "说明": "受理缺回复告警，调阅续查受理单与原证明"})
            # 进入第二轮（告警续办轮）；V1 更正随后在该轮送达并记录生效轮次。
            state["active_round"] = 2
            ticket = self._latest_ticket(state, alert["证书标签"])
            if ticket is not None:
                ticket["当前轮次"] = max(ticket["当前轮次"], 2)
                ticket["状态"] = "告警已受理·准备回查续办"
                ticket["请求链"].append({"轮次": 2, "动作": "异常告警受理", "时刻": at,
                                         "受理号": ticket["受理号"], "渠道": "异常告警"})
            self._event(
                state, phase="第二轮·异常告警", kind="告警受理",
                summary=(f"值班员受理 {alert['告警编号']}（{alert['等待回应证书']}）；"
                         f"调阅原证明 {alert['原证明']['原验证编号']}（有效期至 {alert['原证明']['有效期至']}），"
                         f"待办：按 {alert['续查受理号']} 回查并续办"),
                cert_key=alert["证书标签"], accept_no=alert["续查受理号"],
                detail={"原证明": alert["原证明"], "之前已收到的证明": alert["之前已收到的证明"]}, at=at,
            )
            self._sync_alert_rows(db, state)
            return self._snapshot_state(state), (
                f"告警 {alert['告警编号']} 已受理，已提供 {alert['证书标签']} 原证明及历史证明有效期"
            )

    # ------------------------------------------------------------- V1 更正送达
    def deliver_correction(self, cert_key: str = "V1", *, operator: str | None = None) -> tuple[dict[str, Any] | None, str]:
        key = cert_key.upper()
        if key not in CERT_BY_KEY:
            return None, f"未知凭证：{cert_key}"
        with self._lock, self._transaction() as (state_rows, db):
            state = self._ensure_doc(state_rows)
            ticket = self._latest_ticket(state, key)
            if ticket is None:
                return None, f"{key} 尚未提交批量续查，更正无处挂接原颁发请求"
            existing = next((c for c in state["corrections"]
                             if c["证书标签"] == key and c["请求键"] == ticket["请求键"]), None)
            if existing is not None:
                return self._snapshot_state(state), (
                    f"{key} 的颁发方更正已送达（{existing['更正编号']}，生效轮次第 {existing['生效轮次']} 轮）"
                )
            at = self._tick(state)
            seq = self._next(state, "correction")
            evidence = next((e for e in state["evidences"] if e["请求键"] == ticket["请求键"]), None)
            effective_round = int(state.get("active_round", 1))
            correction = {
                "id": seq,
                "更正编号": f"RC-CORR-{key}-{seq:03d}",
                "证书标签": key,
                "证书编号": ticket["证书编号"],
                "颁发方": ticket["颁发方"],
                # 关键：更正挂接首轮续查的原受理请求，证明原颁发请求链接上。
                "请求键": ticket["请求键"],
                "续查受理号": ticket["受理号"],
                "原验证编号": ticket["原验证编号"],
                "原颁发请求号": ticket["原颁发请求号"],
                "送达时刻": at,
                "送达人": operator or DUTY_OFFICER,
                "标题": f"颁发方更正：{key} 在线验证结论要素更正",
                "更正内容": [
                    {"字段": "颁发方署名", "更正前": ticket["颁发方"], "更正后": f"{ticket['颁发方']}（可信根标识 CA-ROOT-2026）"},
                    {"字段": "结论备注", "更正前": "证书仍有效", "更正后": "证书仍有效（颁发方更正要素已核对）"},
                ],
                "生效轮次": effective_round,
                "生效时刻": at,
                "状态": "已送达并核对",
                "原请求已接上": True,
                "不替换原取证事实": True,
                "关联取证事实编号": evidence["取证事实编号"] if evidence else None,
                "说明": (
                    f"更正沿首轮续查原受理号 {ticket['受理号']} 回挂颁发方原请求；"
                    f"在第 {effective_round} 轮（{'告警续办轮' if effective_round >= 2 else '首轮'}）送达核对后生效，"
                    "仅作更正背书，不替换首轮已采纳的取证事实。"
                ),
            }
            state["corrections"].append(correction)
            if evidence is not None:
                evidence["更正引用"].append(correction["更正编号"])
            self._event(
                state, phase=f"第{effective_round}轮·更正送达", kind="颁发方更正",
                summary=(f"向 {key} 送达颁发方更正 {correction['更正编号']}：挂接原受理号 {ticket['受理号']}（原颁发请求已接上），"
                         f"在第 {effective_round} 轮算生效；{key} 原证明保持不变"),
                cert_key=key, accept_no=ticket["受理号"], detail=correction, at=at,
            )
            self._sync_alert_rows(db, state)
            return self._snapshot_state(state), (
                f"已向 {key} 送达颁发方更正，挂接原请求 {ticket['受理号']}，第 {effective_round} 轮生效"
            )

    # ------------------------------------------------- 告警回查 + 续办（核心）
    def handle_alert(self, ref: Any, *, operator: str | None = None) -> tuple[dict[str, Any] | None, str]:
        with self._lock, self._transaction() as (state_rows, db):
            state = self._ensure_doc(state_rows)
            alert = self._find_alert(state, ref)
            if alert is None:
                return None, f"未找到关联续查的异常告警：{ref}"
            ticket = self._latest_ticket(state, alert["证书标签"])
            if ticket is None or ticket["请求键"] != alert["请求键"]:
                return None, f"告警 {alert['告警编号']} 关联的续查受理单缺失"

            # 幂等 / 至多办结一次：已办结的同次请求直接回放结果。
            conclusion = next((c for c in state["conclusions"] if c["请求键"] == ticket["请求键"]), None)
            if alert["closed"] or conclusion is not None:
                self._sync_alert_rows(db, state)
                snap = self._snapshot_state(state)
                who = conclusion["办结方"] if conclusion else "已办结"
                return snap, f"告警 {alert['告警编号']} 对应同次请求已办结（{who}），不重复续办"

            at0 = self._tick(state)
            if not alert.get("受理时刻"):
                alert["处置状态"] = "已受理·值班员接办"
                alert["受理人"] = operator or DUTY_OFFICER
                alert["受理时刻"] = at0
                state["active_round"] = 2
                ticket["当前轮次"] = 2
                ticket["请求链"].append({"轮次": 2, "动作": "异常告警受理", "时刻": at0,
                                         "受理号": ticket["受理号"], "渠道": "异常告警"})
            alert["处置状态"] = "回查颁发方请求中"
            alert["处置记录"].append({"时刻": at0, "动作": "回查", "说明": f"按续查受理单 {ticket['受理号']} 回查颁发方请求"})
            self._event(
                state, phase="第二轮·异常告警", kind="回查颁发方请求",
                summary=f"异常告警 {alert['告警编号']} 按续查受理单 {ticket['受理号']} 回查颁发方请求（同一原受理号）",
                cert_key=ticket["证书标签"], accept_no=ticket["受理号"], at=at0,
            )

            # 1) 回查：颁发方请求登记簿按原受理号查询，可能已有晚到可用结论。
            registry = state["issuer_requests"].get(ticket["请求键"])
            query_at = self._tick(state)
            late_proof = state["issuer_inbox"].pop(ticket["请求键"], None)
            query_record = {
                "时刻": query_at,
                "受理号": ticket["受理号"],
                "请求键": ticket["请求键"],
                "颁发方请求已接上": bool(registry is not None and registry["请求链"][0].get("受理号") == ticket["受理号"]),
                "是否已有可用结论": late_proof is not None,
                "晚到结论": late_proof,
            }
            if registry is not None:
                registry["查询记录"].append(query_record)
            ticket["响应记录"].append({"轮次": 2, "时刻": query_at, "结果": "告警回查",
                                        "说明": "按原受理号回查颁发方请求", "已有晚到结论": late_proof is not None})
            self._event(
                state, phase="第二轮·异常告警", kind="回查结果",
                summary=("回查 " + ticket["受理号"] + "：原颁发请求链已接上；"
                         + ("颁发方已返回可用结论，直接归并取证" if late_proof else "颁发方暂无在途结论，准备以原受理号续办")),
                cert_key=ticket["证书标签"], accept_no=ticket["受理号"], detail=query_record, at=query_at,
            )

            adopted_via_query = None
            if late_proof is not None:
                evidence, _created = self._adopt_evidence(
                    state, ticket, late_proof, round_=late_proof.get("轮次", 1),
                    source="告警回查·颁发方已返回可用结论", by="异常告警回查", at=query_at,
                )
                adopted_via_query = evidence
                self._conclude_once(state, ticket, evidence, by="异常告警", at=query_at)

            # 2) 触发在线验证续办：严格使用 V2 原受理号，不另开新请求。
            cont_at = self._tick(state, 2)
            ticket["当前轮次"] = 2
            ticket["请求链"].append({"轮次": 2, "动作": "在线验证续办", "时刻": cont_at,
                                     "受理号": ticket["受理号"], "渠道": "异常告警待办"})
            if registry is not None:
                registry["请求链"].append({"轮次": 2, "动作": "告警续办请求（原受理号）", "时刻": cont_at,
                                            "受理号": ticket["受理号"]})
            self._event(
                state, phase="第二轮·异常告警", kind="触发在线验证续办",
                summary=f"以 {alert['证书标签']} 原受理号 {ticket['受理号']} 再发续办（不新开请求）",
                cert_key=ticket["证书标签"], accept_no=ticket["受理号"], at=cont_at,
            )

            if state["script"].get("v2_continue_blocked"):
                proof = None
            else:
                # 默认脚本：中断为回执链路瞬时故障，值班员重试续办时链路恢复并返回证明；
                # 若回查已归并晚到结论，同一请求的续办回执仍归并到同一取证事实。
                proof_at = self._tick(state, 2)
                proof = self._proof_payload(
                    ticket, round_=2,
                    receipt_no=f"ISSUER-RCP-{ticket['证书标签']}-R2", at=proof_at,
                )
                if adopted_via_query is not None:
                    proof["回执编号"] = f"ISSUER-RCP-{ticket['证书标签']}-R2-MERGED"

            if proof is None:
                ticket["状态"] = "告警续办中·仍等待回应"
                alert["处置状态"] = "续办已发·等待颁发方回应"
                alert["处置记录"].append({"时刻": self._tick(state), "动作": "续办",
                                           "说明": "续办已按原受理号发出，颁发方仍未回执"})
                self._sync_alert_rows(db, state)
                return self._snapshot_state(state), f"已按原受理号 {ticket['受理号']} 发出续办，仍在等待 {alert['证书标签']} 的回应"

            ticket["响应记录"].append({"轮次": 2, "时刻": proof["生效时刻"], "结果": "续办返回可用证明",
                                      "回执编号": proof["回执编号"]})
            evidence, created = self._adopt_evidence(
                state, ticket, proof, round_=2,
                source="告警续办回执·原受理号", by="异常告警续办", at=proof["生效时刻"],
            )
            conclusion, _is_new = self._conclude_once(
                state, ticket, evidence, by="异常告警续办", at=proof["生效时刻"],
            )

            # 3) 处置结果同步到告警待办与通用 alert 记录。
            alert["处置状态"] = "已办结·续办取证成功"
            alert["generic_status"] = "已确认"
            alert["pending"] = False
            alert["abnormal"] = False
            alert["closed"] = True
            alert["closed_at"] = proof["生效时刻"]
            alert["办结方"] = "异常告警续办"
            alert["取证事实编号"] = evidence["取证事实编号"]
            alert["处置记录"].append({
                "时刻": proof["生效时刻"], "动作": "续办办结",
                "说明": f"以原受理号 {ticket['受理号']} 续办取得 {evidence['取证事实编号']}，"
                        f"颁发方 {evidence['颁发方']}、原验证编号 {evidence['原验证编号']}、生效时刻 {evidence['生效时刻']}",
            })
            self._event(
                state, phase="第二轮·异常告警", kind="告警办结",
                summary=(f"告警 {alert['告警编号']} 办结：{alert['证书标签']} 续办取证 {evidence['取证事实编号']}；"
                         f"该同次请求仅保留一个取证事实（本次{'新建' if created else '归并'}），处置结果已同步告警待办"),
                cert_key=alert["证书标签"], accept_no=ticket["受理号"],
                detail={"取证事实编号": evidence["取证事实编号"], "新事实": created, "办结记录": conclusion},
                at=proof["生效时刻"],
            )

            # 批次整体重算：所有受理单都有取证事实后批次只闭合一次。
            batch = next((b for b in state["batches"] if b["批次编号"] == ticket["批次编号"]), None)
            if batch is not None:
                batch["办结数"] = sum(1 for t in state["tickets"]
                                      if t["批次编号"] == batch["批次编号"] and t.get("取证事实编号"))
                batch["缺回复数"] = sum(1 for t in state["tickets"]
                                        if t["批次编号"] == batch["批次编号"] and t["状态"] == "缺回复待告警")
                if batch["办结数"] >= batch["证书数"] and not batch["closed"]:
                    batch["状态"] = "已办结"
                    batch["closed"] = True
                    batch["closed_at"] = proof["生效时刻"]
                    self._event(
                        state, phase="第一轮·批量续查", kind="批次办结",
                        summary=f"批次 {batch['批次编号']} 全部凭证均已取得有效结论，批次办结（仅闭合一次）",
                        accept_no=batch["批次编号"], at=proof["生效时刻"],
                    )

            self._sync_alert_rows(db, state)
            snap = self._snapshot_state(state)
            return snap, (
                f"告警 {alert['告警编号']} 已回查并以原受理号 {ticket['受理号']} 续办办结："
                f"{alert['证书标签']} 取证事实 {evidence['取证事实编号']}（颁发方 {evidence['颁发方']}，"
                f"原验证编号 {evidence['原验证编号']}，生效时刻 {evidence['生效时刻']}），同次请求仅一个取证事实"
            )

    # ------------------------------------------------------------- 一键演练
    def run_script(self, *, operator: str = "验收演练") -> dict[str, Any]:
        """按验收叙事顺序完整回放：重置 → 批量提交 V1/V2 → 受理 V2 告警 →
        向 V1 送达更正 → 回查并以 V2 原受理号续办 → 返回最终快照。"""
        self.reset()
        snap, msg = self.submit_batch(["V1", "V2"], operator=operator)
        if snap is None:
            raise RuntimeError(msg)
        v2_alert = next((a for a in snap["alerts"] if a["证书标签"] == "V2"), None)
        if v2_alert is None:
            raise RuntimeError("批量提交后未生成 V2 缺回复告警")
        self.accept_alert(v2_alert["告警编号"], operator=DUTY_OFFICER)
        self.deliver_correction("V1", operator=DUTY_OFFICER)
        snap, msg = self.handle_alert(v2_alert["告警编号"], operator=DUTY_OFFICER)
        if snap is None:
            raise RuntimeError(msg)
        return snap

    # ------------------------------------------------------------- 快照与校验
    def _checks(self, state: dict[str, Any]) -> list[dict[str, Any]]:
        targets = {t["key"]: t for t in self.targets()}
        latest_batch = state["batches"][-1] if state["batches"] else None
        selected = list(latest_batch["证书标签"]) if latest_batch else []
        v1_ticket = self._latest_ticket(state, "V1")
        v2_ticket = self._latest_ticket(state, "V2")
        v1_evs = [e for e in state["evidences"] if e["证书标签"] == "V1"]
        v2_evs = [e for e in state["evidences"] if e["证书标签"] == "V2"]
        v2_alerts = [a for a in state["alerts"] if a["证书标签"] == "V2"]
        v1_corr = [c for c in state["corrections"] if c["证书标签"] == "V1"]
        v2_request = v2_ticket["请求键"] if v2_ticket else None
        v2_conclusions = [c for c in state["conclusions"] if c["请求键"] == v2_request]
        v1_conclusion = next(
            (c for c in state["conclusions"] if v1_ticket and c["请求键"] == v1_ticket["请求键"]), None
        )

        v1_ev = v1_evs[0] if v1_evs else None
        v1_fingerprint = None
        if v1_ev is not None:
            v1_fingerprint = {k: v1_ev.get(k) for k in (
                "取证事实编号", "颁发方", "原验证编号", "生效时刻", "验证结果", "有效期至", "请求键", "办结方")}

        checks = [
            {"key": "round_scope", "label": "本轮只选 14:00 到期的 V1、V2，16:00 到期的 V3 不在本轮",
             "pass": selected == ["V1", "V2"] and targets["V3"]["纳入本轮"] is False},
            {"key": "v1_valid_proof", "label": "V1 返回证书仍有效并已采纳证明",
             "pass": bool(v1_ev and "有效" in str(v1_ev.get("结论状态", "")) and v1_ev.get("验证结果") == "证书仍有效")},
            {"key": "evidence_labels", "label": "采用的验证结果标明颁发方、原验证编号和生效时刻",
             "pass": bool(v1_ev and v1_ev.get("颁发方") and v1_ev.get("原验证编号") and v1_ev.get("生效时刻"))},
            {"key": "v2_missing_alert", "label": "暂时截住 V2 证明后出现 V2 缺回复告警并移交异常告警",
             "pass": len(v2_alerts) == 1 and v2_alerts[0]["告警类型"] == "在线验证缺回复告警"},
            {"key": "alert_todo_record", "label": "告警待办记录等待证书与此前已收到证明及有效期",
             "pass": bool(v2_alerts and v2_alerts[0].get("等待回应证书") and v2_alerts[0].get("之前已收到的证明"))},
            {"key": "correction_connected", "label": "V1 更正挂接原颁发请求（原受理号接上）",
             "pass": bool(v1_corr and v1_ticket and v1_corr[0]["请求键"] == v1_ticket["请求键"]
                          and v1_corr[0].get("原请求已接上") is True)},
            {"key": "correction_round", "label": "记录 V1 更正在哪一轮算生效",
             "pass": bool(v1_corr and v1_corr[0].get("生效轮次") in (1, 2)),
             "detail": (f"第 {v1_corr[0]['生效轮次']} 轮生效" if v1_corr else "尚未送达更正")},
            {"key": "continuation_original_accept", "label": "V2 续办以原受理号再发，未新开请求",
             "pass": bool(v2_ticket and any(chain.get("动作") == "在线验证续办" and chain.get("受理号") == v2_ticket["受理号"]
                                           for chain in v2_ticket["请求链"]))},
            {"key": "v2_single_evidence", "label": "V2 同次请求续办后只保留一个取证事实",
             "pass": len(v2_evs) == 1, "detail": f"V2 取证事实 {len(v2_evs)} 条"},
            {"key": "once_per_request", "label": "批次和告警针对同一证书的同次请求至多办结一次",
             "pass": len(v2_conclusions) == 1
                      and len(state["conclusions"]) == len({c["请求键"] for c in state["conclusions"]})},
            {"key": "v1_proof_not_replaced", "label": "V2 中断不作废 V1 证明，托管重试不替换 V1 取证事实",
             "pass": bool(v1_ev and v1_ev.get("办结方") == "批量续查批次"
                          and v1_ev.get("请求键") == (v1_ticket["请求键"] if v1_ticket else None)
                          and not any(e.get("办结方", "").startswith("异常告警") and e["证书标签"] == "V1"
                                      for e in state["evidences"])
                          and v1_conclusion is not None and v1_conclusion["办结方"] == "批量续查批次"),
             "detail": json.dumps(v1_fingerprint, ensure_ascii=False) if v1_fingerprint else ""},
            {"key": "alert_synced", "label": "处置结果同步到告警待办与异常告警记录",
             "pass": bool(v2_alerts and v2_alerts[0].get("closed") and v2_alerts[0].get("generic_status") == "已确认"
                          and "已办结" in v2_alerts[0].get("处置状态", ""))},
        ]
        return checks

    def snapshot(self) -> dict[str, Any]:
        return self._snapshot_state(self._load_state())

    def _snapshot_state(self, state: dict[str, Any]) -> dict[str, Any]:
        checks = self._checks(state)
        assertions = {item["key"]: bool(item["pass"]) for item in checks}
        return {
            "ok": True,
            "场景": "在线验证批量续查 · 多证书复查与异常告警续办",
            "场景日期": SCENARIO_DATE,
            "本轮截点": ROUND_CUTOFF,
            "钟面时刻": f"{SCENARIO_DATE} {state['clock'] // 60:02d}:{state['clock'] % 60:02d}",
            "active_round": state.get("active_round", 1),
            "targets": self.targets(),
            "batches": deepcopy(state["batches"]),
            "tickets": deepcopy(state["tickets"]),
            "evidences": deepcopy(state["evidences"]),
            "corrections": deepcopy(state["corrections"]),
            "alerts": deepcopy(state["alerts"]),
            "events": deepcopy(state["events"]),
            "conclusions": deepcopy(state["conclusions"]),
            "issuer_requests": deepcopy(state["issuer_requests"]),
            "script": deepcopy(state["script"]),
            "checks": checks,
            "assertions": assertions,
            "all_passed": all(item["pass"] for item in checks),
        }


recheck_workflow = RecheckWorkflow()

# 导入即确保场景主数据与状态文档就位（幂等），方便直接以服务层 / TestClient 验收。
recheck_workflow.bootstrap()

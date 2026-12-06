"""批量续查验收场景的固定主数据。

场景时间锚定在 2026-12-06：
- V1 / V2 的既有在线验证结论有效至 14:00，属于本轮（14:00 截点）批量续查对象；
- V3 有效期至 16:00，不在本轮，用于核对多选范围的边界。

这些数据同时写入 ``ocsp``（原在线验证结论 / 原验证编号）与
``certificate``（凭证 / 证书）两个通用模块，工作流只读取、不改写原始证明。
"""
from __future__ import annotations

from typing import Any

SCENARIO_DATE = "2026-12-06"
ROUND_CUTOFF = "2026-12-06 14:00"
V3_EXPIRES_AT = "2026-12-06 16:00"
ISSUER_NAME = "云枢证书颁发中心"
VERIFIER = "验证员·林岚"
DUTY_OFFICER = "值班员·周值"
ALERT_OWNER = "异常告警值班台"

#: 场景开始时的业务时钟（分钟，从 00:00 起算），后续事件按步推进，保证回放确定。
CLOCK_START_MINUTE = 10 * 60  # 10:00


CERT_DEFS: list[dict[str, str]] = [
    {
        "key": "V1",
        "cert_no": "CERT-V1",
        "verify_no": "OCSP-20261206-V1",
        "issuer": ISSUER_NAME,
        "expires_at": ROUND_CUTOFF,
        "verify_time": f"{SCENARIO_DATE} 09:00",
        "original_effective_at": f"{SCENARIO_DATE} 09:05",
        "original_request_no": "ISSUER-REQ-OCSP-V1-0905",
        "owner": VERIFIER,
        "summary": "证书仍有效，原验证结论有效至 14:00",
        "note": "快失效凭证 V1：14:00 到期，纳入本轮批量续查",
    },
    {
        "key": "V2",
        "cert_no": "CERT-V2",
        "verify_no": "OCSP-20261206-V2",
        "issuer": ISSUER_NAME,
        "expires_at": ROUND_CUTOFF,
        "verify_time": f"{SCENARIO_DATE} 09:02",
        "original_effective_at": f"{SCENARIO_DATE} 09:07",
        "original_request_no": "ISSUER-REQ-OCSP-V2-0907",
        "owner": VERIFIER,
        "summary": "证书仍有效，原验证结论有效至 14:00",
        "note": "快失效凭证 V2：14:00 到期，纳入本轮批量续查；首轮回执中断转异常告警",
    },
    {
        "key": "V3",
        "cert_no": "CERT-V3",
        "verify_no": "OCSP-20261206-V3",
        "issuer": ISSUER_NAME,
        "expires_at": V3_EXPIRES_AT,
        "verify_time": f"{SCENARIO_DATE} 09:10",
        "original_effective_at": f"{SCENARIO_DATE} 09:15",
        "original_request_no": "ISSUER-REQ-OCSP-V3-0915",
        "owner": VERIFIER,
        "summary": "证书仍有效，原验证结论有效至 16:00",
        "note": "V3：16:00 到期，不在 14:00 本轮批量续查范围",
    },
]

CERT_BY_KEY: dict[str, dict[str, str]] = {item["key"]: item for item in CERT_DEFS}


def scenario_ocsp_rows() -> list[dict[str, Any]]:
    """追加到通用 ``ocsp`` 模块的三条原在线验证记录（单笔确认结论）。"""
    rows: list[dict[str, Any]] = []
    for index, item in enumerate(CERT_DEFS, start=4):
        in_round = item["expires_at"] <= ROUND_CUTOFF
        rows.append(
            {
                "id": index,
                "status": "已确认",
                "pending": False,
                "abnormal": False,
                # —— 通用工作台字段 ——
                "验证编号": item["verify_no"],
                "证书编号": item["cert_no"],
                "验证时间": item["verify_time"],
                "验证结果": f"{item['summary']}（有效期至 {item['expires_at']}）",
                "负责人": item["owner"],
                "附注": item["note"],
                # —— 批量续查场景结构化字段 ——
                "场景标签": item["key"],
                "凭证标签": item["key"],
                "颁发方": item["issuer"],
                "有效期至": item["expires_at"],
                "结论生效时刻": item["original_effective_at"],
                "原颁发请求号": item["original_request_no"],
                "本轮截点": ROUND_CUTOFF,
                "本轮纳入": "是" if in_round else "否",
            }
        )
    return rows


def scenario_certificate_rows() -> list[dict[str, Any]]:
    """追加到通用 ``certificate`` 模块的 V1/V2/V3 凭证记录。"""
    rows: list[dict[str, Any]] = []
    for index, item in enumerate(CERT_DEFS, start=4):
        in_round = item["expires_at"] <= ROUND_CUTOFF
        rows.append(
            {
                "id": index,
                "status": "已确认",
                "pending": False,
                "abnormal": False,
                "证书编号": item["cert_no"],
                "证书类型": "在线验证快失效凭证",
                "颁发机构": item["issuer"],
                "有效期至": item["expires_at"],
                "负责人": item["owner"],
                "附注": item["note"],
                "场景标签": item["key"],
                "本轮纳入": "是" if in_round else "否",
                "本轮截点": ROUND_CUTOFF,
            }
        )
    return rows

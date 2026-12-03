"""标准双 Sheet Excel 变更单导出 + 课题一 ↔ 课题二双向契约读写器。"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

import pandas as pd

from src.models import (
    AliasRule,
    AliasRulesContract,
    AliasRuleType,
    ChangeType,
    EntityActionType,
    UnknownAdminSignal,
)
from src.settings import get_settings
from src.storage.db import ChangeEventRecord, RawDocumentRecord


def _next_version_path(directory: Path, prefix: str, suffix: str) -> tuple[Path, int]:
    v = 1
    while True:
        candidate = directory / f"{prefix}_v{v}{suffix}"
        if not candidate.exists():
            return candidate, v
        v += 1


def export_dual_sheet_excel(
    events: list[ChangeEventRecord],
    doc_map: dict[str, Optional[RawDocumentRecord]],
    exports_dir: Optional[Path] = None,
) -> tuple[Path, str]:
    """
    导出双 Sheet 生产变更单：
    - Sheet 1（极简变更台账）：严格对齐导师 4 核心列（日期、城市、变更摘要、网址）+ 阶段/边界标签
    - Sheet 2（完整结构化明细）：供地图入库、GIS 作业与审计追踪
    """
    cfg = get_settings()
    out_dir = exports_dir or cfg.exports_abs_dir
    day_str = datetime.now().strftime("%Y%m%d")
    xlsx_path, ver = _next_version_path(out_dir, f"admin_change_order_{day_str}", ".xlsx")
    batch_id = f"BATCH-{day_str}-V{ver}"

    simple_rows: list[dict] = []
    detail_rows: list[dict] = []

    for ev in events:
        city_label = "".join(p for p in [ev.province or "", ev.city or ""] if p) or (ev.county or "")
        simple_rows.append(
            {
                "日期": ev.publish_date or "",
                "城市": city_label,
                "变更摘要": ev.change_summary or "",
                "网址": ev.source_url or "",
                "公告阶段": ev.document_stage,
                "是否涉边界切分": "是" if ev.involves_boundary_split else "否",
            }
        )

        doc = doc_map.get(ev.doc_id)
        detail_rows.append(
            {
                "事件ID": ev.event_id,
                "状态": ev.status,
                "公告阶段": ev.document_stage,
                "变更类型": ev.change_type,
                "省": ev.province or "",
                "市": ev.city or "",
                "区县": ev.county or "",
                "变更摘要": ev.change_summary or "",
                "实体动作明细JSON": ev.entity_actions_json or "[]",
                "是否县级级联": "是" if ev.cascade_children else "否",
                "是否涉边界切分": "是" if ev.involves_boundary_split else "否",
                "四至边界描述": ev.boundary_description or "",
                "批复机关": ev.approval_authority or "",
                "发文字号": ev.document_number or "",
                "公告发布日": ev.publish_date or "",
                "正式生效日": ev.effective_date or "",
                "证据匹配分": ev.evidence_score,
                "原文证据句": ev.evidence_quote or "",
                "网址": ev.source_url or "",
                "本地快照路径": (doc.snapshot_html_path if doc else "") or "",
            }
        )

    with pd.ExcelWriter(xlsx_path, engine="openpyxl") as writer:
        pd.DataFrame(simple_rows).to_excel(writer, sheet_name="极简变更台账", index=False)
        pd.DataFrame(detail_rows).to_excel(writer, sheet_name="完整结构化明细", index=False)

    return xlsx_path, batch_id


def export_alias_rules_contract(
    events: list[ChangeEventRecord],
    contracts_dir: Optional[Path] = None,
) -> Path:
    """将审核通过的事件转换为课题二可消费的带作用域映射契约 admin_alias_rules_v{N}.json。"""
    cfg = get_settings()
    out_dir = contracts_dir or cfg.contracts_abs_dir
    json_path, ver = _next_version_path(out_dir, "admin_alias_rules", ".json")

    rules: list[AliasRule] = []
    idx = 0

    for ev in events:
        actions = json.loads(ev.entity_actions_json or "[]")
        revoked = [a for a in actions if a.get("action") in (EntityActionType.REVOKE.value, EntityActionType.RENAME.value)]
        created = [a for a in actions if a.get("action") == EntityActionType.CREATE.value]

        # 1) 析置（1 拆多） -> SPLIT_AMBIGUOUS（禁止课题二 Stage 1 盲改，透传 villages_included）
        if ev.change_type == ChangeType.SPLIT_SUBDISTRICT.value or (len(revoked) == 1 and len(created) > 1):
            for old_ent in revoked:
                idx += 1
                rules.append(
                    AliasRule(
                        rule_id=f"RULE-{datetime.now().strftime('%Y%m')}-{idx:03d}",
                        event_id=ev.event_id,
                        rule_type=AliasRuleType.SPLIT_AMBIGUOUS,
                        level=old_ent.get("level", "township"),
                        parent_adcode=old_ent.get("matched_code"),
                        parent_name=old_ent.get("parent_name") or ev.county,
                        old_name=old_ent.get("name", ""),
                        candidates=[
                            {
                                "new_name": c.get("name", ""),
                                "villages_included": c.get("villages_included", []),
                            }
                            for c in created
                        ],
                        effective_date=ev.effective_date or ev.publish_date,
                    )
                )
        # 2) 一对一确定性更名/撤镇设街/合并 -> DIRECT_RENAME
        elif len(revoked) >= 1 and len(created) == 1:
            new_name = created[0].get("name", "")
            for old_ent in revoked:
                idx += 1
                rules.append(
                    AliasRule(
                        rule_id=f"RULE-{datetime.now().strftime('%Y%m')}-{idx:03d}",
                        event_id=ev.event_id,
                        rule_type=AliasRuleType.DIRECT_RENAME,
                        level=old_ent.get("level", "township"),
                        parent_adcode=old_ent.get("matched_code"),
                        parent_name=old_ent.get("parent_name") or ev.county,
                        old_name=old_ent.get("name", ""),
                        new_name=new_name,
                        effective_date=ev.effective_date or ev.publish_date,
                    )
                )

    contract = AliasRulesContract(
        schema_version="1.0",
        rules_version=f"v{ver}",
        generated_at=datetime.now(timezone.utc).isoformat(),
        rules=rules,
    )
    json_path.write_text(contract.model_dump_json(indent=2), encoding="utf-8")
    return json_path


def load_open_reverse_signals(contracts_dir: Optional[Path] = None) -> list[UnknownAdminSignal]:
    """读取课题二反推的未知新街道突增线索 unknown_admin_signals.jsonl。"""
    cfg = get_settings()
    path = (contracts_dir or cfg.contracts_abs_dir) / "unknown_admin_signals.jsonl"
    if not path.exists():
        return []
    signals: list[UnknownAdminSignal] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            sig = UnknownAdminSignal.model_validate_json(line)
            if sig.status.upper() == "OPEN":
                signals.append(sig)
        except Exception:
            continue
    return signals

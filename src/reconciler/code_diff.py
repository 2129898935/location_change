"""轨道 B：L1 国家基准代码表结构化 Tree-Diff 对账引擎（零 LLM 成本发现静默变更 & 回填正式国标码）。"""

from __future__ import annotations

import csv
import json
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

from loguru import logger
from sqlalchemy import desc, select

from src.models import ChangeType, DocumentStage, EntityActionType, RawDocStatus, TrustLevel
from src.storage import ChangeEventRecord, MonitorRepository, SourceRecord, get_session
from src.storage.db import utc_now


@dataclass
class AdminNode:
    code: str
    name: str
    parent_code: str
    level: str = "township"
    province: str = ""
    city: str = ""
    county: str = ""


@dataclass
class CodeDiffItem:
    diff_type: str  # CODE_ADDED | CODE_REMOVED | NAME_CHANGED_SAME_CODE | PARENT_CHANGED
    code: str
    old_name: Optional[str]
    new_name: Optional[str]
    old_parent_code: Optional[str]
    new_parent_code: Optional[str]
    province: str
    city: str
    county: str
    level: str


def load_admin_csv(csv_path: Path) -> dict[str, AdminNode]:
    """加载现网底表或民政国标 CSV（兼容中英文常见表头）。"""
    nodes: dict[str, AdminNode] = {}
    with csv_path.open("r", encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        for row in reader:
            code = (row.get("code") or row.get("adcode") or row.get("现网主键ID") or "").strip()
            name = (row.get("name") or row.get("标准名称") or "").strip()
            if not code or not name:
                continue
            parent_code = (row.get("parent_code") or row.get("父级ID") or "").strip()
            level = (row.get("level") or row.get("层级") or "township").strip()
            province = (row.get("province") or row.get("省") or "").strip()
            city = (row.get("city") or row.get("市") or "").strip()
            county = (row.get("county") or row.get("区县") or "").strip()
            nodes[code] = AdminNode(
                code=code,
                name=name,
                parent_code=parent_code,
                level=level,
                province=province,
                city=city,
                county=county,
            )
    return nodes


class TreeDiffReconciler:
    """对比公司现网底表与最新 L1 国家基准代码表，输出四类结构化差异并同步数据库。"""

    def diff_trees(
        self,
        prod_nodes: dict[str, AdminNode],
        l1_nodes: dict[str, AdminNode],
    ) -> list[CodeDiffItem]:
        diffs: list[CodeDiffItem] = []

        # 1) 新增代码
        for code, node in l1_nodes.items():
            if code not in prod_nodes:
                diffs.append(
                    CodeDiffItem(
                        diff_type="CODE_ADDED",
                        code=code,
                        old_name=None,
                        new_name=node.name,
                        old_parent_code=None,
                        new_parent_code=node.parent_code,
                        province=node.province,
                        city=node.city,
                        county=node.county,
                        level=node.level,
                    )
                )

        # 2) 撤销代码
        for code, node in prod_nodes.items():
            if code not in l1_nodes:
                diffs.append(
                    CodeDiffItem(
                        diff_type="CODE_REMOVED",
                        code=code,
                        old_name=node.name,
                        new_name=None,
                        old_parent_code=node.parent_code,
                        new_parent_code=None,
                        province=node.province,
                        city=node.city,
                        county=node.county,
                        level=node.level,
                    )
                )

        # 3) 同码更名 & 4) 隶属父级划转
        for code, l1_node in l1_nodes.items():
            prod_node = prod_nodes.get(code)
            if prod_node is None:
                continue
            if prod_node.name != l1_node.name:
                diffs.append(
                    CodeDiffItem(
                        diff_type="NAME_CHANGED_SAME_CODE",
                        code=code,
                        old_name=prod_node.name,
                        new_name=l1_node.name,
                        old_parent_code=prod_node.parent_code,
                        new_parent_code=l1_node.parent_code,
                        province=l1_node.province or prod_node.province,
                        city=l1_node.city or prod_node.city,
                        county=l1_node.county or prod_node.county,
                        level=l1_node.level,
                    )
                )
            if prod_node.parent_code and l1_node.parent_code and prod_node.parent_code != l1_node.parent_code:
                diffs.append(
                    CodeDiffItem(
                        diff_type="PARENT_CHANGED",
                        code=code,
                        old_name=prod_node.name,
                        new_name=l1_node.name,
                        old_parent_code=prod_node.parent_code,
                        new_parent_code=l1_node.parent_code,
                        province=l1_node.province or prod_node.province,
                        city=l1_node.city or prod_node.city,
                        county=l1_node.county or prod_node.county,
                        level=l1_node.level,
                    )
                )

        return diffs

    def reconcile_to_db(
        self,
        prod_csv: Path,
        l1_csv: Path,
        db_url: Optional[str] = None,
    ) -> dict:
        """执行对账：命中近 365 天已有事件则回填 official_new_code；未命中则生成 L1 兜底待审工单。"""
        prod_nodes = load_admin_csv(prod_csv)
        l1_nodes = load_admin_csv(l1_csv)
        diffs = self.diff_trees(prod_nodes, l1_nodes)

        stats = {
            "prod_count": len(prod_nodes),
            "l1_count": len(l1_nodes),
            "diffs_total": len(diffs),
            "backfilled": 0,
            "created_fallback": 0,
        }
        if not diffs:
            return stats

        with get_session(db_url) as session:
            repo = MonitorRepository(session)
            # 确保 L1 对账信源存在
            if session.get(SourceRecord, "L1_CN_MCA_CODE") is None:
                session.add(
                    SourceRecord(
                        source_id="L1_CN_MCA_CODE",
                        name="L1国家基准代码表Tree-Diff对账",
                        level="L1",
                        province="全国",
                        pipeline_track="L1_CODE_DIFF",
                        trust_level=TrustLevel.AUTHORITATIVE_NATIONAL.value,
                        fetch_mode="diff",
                        list_url="https://dmfw.mca.gov.cn/",
                        status="ACTIVE",
                    )
                )
                session.commit()

            cutoff = utc_now() - timedelta(days=365)
            recent_events = list(
                session.execute(
                    select(ChangeEventRecord)
                    .where(ChangeEventRecord.created_at >= cutoff)
                    .order_by(desc(ChangeEventRecord.created_at))
                )
                .scalars()
                .all()
            )

            # 创建一条 L1 对账批次 RawDocument
            batch_url = f"l1://reconcile/{datetime.now().strftime('%Y%m%d_%H%M%S')}"
            doc = repo.save_raw_document(
                source_id="L1_CN_MCA_CODE",
                url=batch_url,
                url_sha256=f"{hash(batch_url) & ((1 << 64) - 1):016x}" + "0" * 48,
                content_sha256=None,
                title=f"L1 国家代码表对账批次 ({l1_csv.name})",
                publish_date=datetime.now().strftime("%Y-%m-%d"),
                snapshot_html_path=str(l1_csv),
                attachment_paths=[],
                parsed_text_path=None,
                status=RawDocStatus.EXTRACTED,
            )

            for item in diffs:
                target_name = item.new_name or item.old_name or ""
                matched_evt = None
                for ev in recent_events:
                    if target_name and (
                        target_name in (ev.entity_actions_json or "") or target_name in (ev.change_summary or "")
                    ):
                        if not item.province or not ev.province or item.province == ev.province:
                            matched_evt = ev
                            break

                if matched_evt is not None:
                    before_code = matched_evt.official_new_code
                    matched_evt.official_new_code = item.code
                    matched_evt.version += 1
                    repo._add_audit(
                        matched_evt.event_id,
                        "system",
                        "L1_BACKFILL",
                        {"official_new_code": before_code},
                        {"official_new_code": item.code, "diff_type": item.diff_type},
                    )
                    session.commit()
                    stats["backfilled"] += 1
                else:
                    change_type, actions, summary = self._diff_to_event_payload(item)
                    dedup_key = f"{item.province or 'UNKNOWN'}_{item.county or item.city or 'UNKNOWN'}_{target_name}_{change_type}"
                    repo.upsert_change_event(
                        dedup_key=dedup_key,
                        doc_id=doc.doc_id,
                        document_stage=DocumentStage.FORMAL_APPROVAL.value,
                        trust_level=TrustLevel.AUTHORITATIVE_NATIONAL.value,
                        verification_flag="EVIDENCE_VERIFIED",
                        province=item.province or None,
                        city=item.city or None,
                        county=item.county or None,
                        change_type=change_type,
                        change_summary=summary,
                        entity_actions=actions,
                        cascade_children=(item.level == "county"),
                        involves_boundary_split=(item.diff_type in ("CODE_ADDED", "CODE_REMOVED")),
                        boundary_description=None,
                        approval_authority="民政部/国家基准代码表对账",
                        document_number=None,
                        publish_date=datetime.now().strftime("%Y-%m-%d"),
                        effective_date=None,
                        evidence_quote=f"[L1 Tree-Diff] {item.diff_type}: code={item.code}, old={item.old_name}, new={item.new_name}",
                        evidence_score=100.0,
                        source_url="https://dmfw.mca.gov.cn/",
                        source_id="L1_CN_MCA_CODE",
                    )
                    stats["created_fallback"] += 1

        logger.info(f"L1 Tree-Diff 对账完成: {stats}")
        return stats

    @staticmethod
    def _diff_to_event_payload(item: CodeDiffItem) -> tuple[str, list[dict], str]:
        loc = f"{item.province}{item.city}{item.county}"
        if item.diff_type == "NAME_CHANGED_SAME_CODE":
            return (
                ChangeType.RENAME.value,
                [
                    {"action": EntityActionType.RENAME.value, "name": item.old_name, "level": item.level, "matched_code": item.code},
                    {"action": EntityActionType.CREATE.value, "name": item.new_name, "level": item.level, "matched_code": item.code},
                ],
                f"L1 国标码对账发现同码更名：{loc} {item.old_name} 更名为 {item.new_name}（代码 {item.code}）。",
            )
        if item.diff_type == "PARENT_CHANGED":
            return (
                ChangeType.REASSIGN_JURISDICTION.value,
                [
                    {"action": EntityActionType.TRANSFER_PARENT.value, "name": item.new_name, "level": item.level, "matched_code": item.code},
                ],
                f"L1 国标码对账发现隶属划转：{loc} {item.new_name}（代码 {item.code}）上级码由 {item.old_parent_code} 变更为 {item.new_parent_code}。",
            )
        if item.diff_type == "CODE_ADDED":
            return (
                ChangeType.OTHER.value,
                [{"action": EntityActionType.CREATE.value, "name": item.new_name, "level": item.level, "matched_code": item.code}],
                f"L1 国标码对账发现新增区划：{loc} 新增 {item.new_name}（代码 {item.code}），请核查对应正式批复。",
            )
        return (
            ChangeType.OTHER.value,
            [{"action": EntityActionType.REVOKE.value, "name": item.old_name, "level": item.level, "matched_code": item.code}],
            f"L1 国标码对账发现撤销区划：{loc} 原 {item.old_name}（代码 {item.code}）已从最新国标表移除，请核查。",
        )

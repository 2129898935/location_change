"""离线全链路单元测试：验证五表 SQLite WAL、乐观锁、双窗去重升级、规则漏斗、证据校验与双 Sheet/契约导出。"""

from __future__ import annotations

import json
from pathlib import Path

import openpyxl
import pytest

from src.crawler.loader import load_sources
from src.extractor.llm_extractor import split_long_document
from src.extractor.rule_filter import RuleFilter
from src.models import (
    AdminChangeEventExtract,
    ChangeType,
    DocumentStage,
    EntityAction,
    EntityActionType,
    EventStatus,
    RawDocStatus,
    TrustLevel,
)
from src.storage import MonitorRepository, OptimisticLockError, get_session, init_db
from src.validator.exporter import export_alias_rules_contract, export_dual_sheet_excel
from src.validator.verifier import EventVerifier


def test_sources_registry_loaded():
    all_sources = load_sources(enabled_only=False)
    enabled_sources = load_sources(enabled_only=True)
    assert len(all_sources) >= 35
    assert len(enabled_sources) >= 7


def test_rule_filter_precision_and_recall():
    rf = RuleFilter()
    assert rf.check_document(
        "浙江省人民政府关于撤销萧山区新街镇设立新街街道的批复",
        "经研究，同意撤销萧山区新街镇，设立新街街道。",
    ).passed
    assert not rf.check_document(
        "关于2026年公开招聘事业单位工作人员的公告",
        "本次招聘共设岗位12个。",
    ).passed
    assert not rf.check_document(
        "关于市区三条城市道路命名及更名的公告",
        "经批准，将原建设路更名为科创大道。",
    ).passed


def test_long_document_chunking():
    text = "一、关于甲镇撤镇设街道的批复\n" + ("内容" * 1500) + "\n二、关于乙镇析置的批复\n" + ("详情" * 1500)
    chunks = split_long_document(text, max_chars=4000, overlap=200)
    assert len(chunks) >= 2


def test_storage_lifecycle_lock_and_export(tmp_path: Path):
    db_file = tmp_path / "test_monitor.db"
    db_url = f"sqlite:///{db_file.as_posix()}"
    init_db(db_url)

    with get_session(db_url) as session:
        repo = MonitorRepository(session)
        repo.ensure_manual_source()

        doc = repo.save_raw_document(
            source_id="MANUAL_UPLOAD",
            url="https://example.gov.cn/notice/1",
            url_sha256="a" * 64,
            content_sha256="b" * 64,
            title="关于撤销新街镇设立新街街道的批复",
            publish_date="2026-12-01",
            snapshot_html_path=str(tmp_path / "snap.html"),
            attachment_paths=[],
            parsed_text_path=None,
            status=RawDocStatus.EXTRACTED,
        )

        # 1) 先建 PRE_WARNING
        ev_model = AdminChangeEventExtract(
            change_type=ChangeType.TOWN_TO_SUBDISTRICT,
            province="浙江省",
            city="杭州市",
            county="萧山区",
            change_summary="浙江省政府批复同意撤销杭州市萧山区新街镇，设立新街街道。",
            entity_actions=[
                EntityAction(action=EntityActionType.RENAME, name="新街镇", parent_name="萧山区"),
                EntityAction(action=EntityActionType.CREATE, name="新街街道", parent_name="萧山区"),
            ],
            evidence_quote="同意撤销萧山区新街镇，设立新街街道。",
        )
        ver = EventVerifier().verify_event(ev_model, "经省政府批准，同意撤销萧山区新街镇，设立新街街道。特此批复。")
        assert ver.verification_flag == "EVIDENCE_VERIFIED"
        assert ver.evidence_score >= 95.0

        evt1, act1 = repo.upsert_change_event(
            dedup_key=ver.dedup_key,
            doc_id=doc.doc_id,
            document_stage=DocumentStage.PRE_WARNING.value,
            trust_level=TrustLevel.MEDIA_CLUE.value,
            verification_flag=ver.verification_flag,
            province="浙江省",
            city="杭州市",
            county="萧山区",
            change_type=ev_model.change_type.value,
            change_summary=ev_model.change_summary,
            entity_actions=[a.model_dump(mode="json") for a in ev_model.entity_actions],
            cascade_children=False,
            involves_boundary_split=False,
            boundary_description=None,
            approval_authority="浙江省人民政府",
            document_number="浙政函〔2026〕105号",
            publish_date="2026-11-01",
            effective_date=None,
            evidence_quote=ev_model.evidence_quote,
            evidence_score=ver.evidence_score,
            source_url="https://example.gov.cn/pre",
            source_id="MANUAL_UPLOAD",
        )
        assert act1 == "CREATED"
        assert evt1.status == EventStatus.PRE_WARNING.value

        # 2) 收到正式批复 -> 自动跨阶段升级为 PENDING_REVIEW
        evt2, act2 = repo.upsert_change_event(
            dedup_key=ver.dedup_key,
            doc_id=doc.doc_id,
            document_stage=DocumentStage.FORMAL_APPROVAL.value,
            trust_level=TrustLevel.AUTHORITATIVE_PROVINCIAL.value,
            verification_flag=ver.verification_flag,
            province="浙江省",
            city="杭州市",
            county="萧山区",
            change_type=ev_model.change_type.value,
            change_summary=ev_model.change_summary,
            entity_actions=[a.model_dump(mode="json") for a in ev_model.entity_actions],
            cascade_children=False,
            involves_boundary_split=False,
            boundary_description=None,
            approval_authority="浙江省人民政府",
            document_number="浙政函〔2026〕105号",
            publish_date="2026-12-01",
            effective_date="2026-12-15",
            evidence_quote=ev_model.evidence_quote,
            evidence_score=ver.evidence_score,
            source_url="https://example.gov.cn/formal",
            source_id="MANUAL_UPLOAD",
        )
        assert act2 == "UPGRADED_STAGE"
        assert evt2.event_id == evt1.event_id
        assert evt2.status == EventStatus.PENDING_REVIEW.value

        # 3) 乐观锁校验：旧版本号写入必须报错
        with pytest.raises(OptimisticLockError):
            repo.review_event_with_lock(
                event_id=evt2.event_id,
                expected_version=1,
                new_status=EventStatus.APPROVED,
                reviewer="tester",
            )

        approved = repo.review_event_with_lock(
            event_id=evt2.event_id,
            expected_version=evt2.version,
            new_status=EventStatus.APPROVED,
            reviewer="tester",
        )
        assert approved.status == EventStatus.APPROVED.value

        # 4) 导出双 Sheet Excel（验证导师 4 列）与课题二契约 JSON
        xlsx_path, batch_id = export_dual_sheet_excel([approved], {doc.doc_id: doc}, exports_dir=tmp_path)
        wb = openpyxl.load_workbook(xlsx_path)
        assert wb.sheetnames == ["极简变更台账", "完整结构化明细"]
        headers = [cell.value for cell in wb["极简变更台账"][1]]
        assert headers[:4] == ["日期", "城市", "变更摘要", "网址"]

        contract_path = export_alias_rules_contract([approved], contracts_dir=tmp_path)
        contract_data = json.loads(contract_path.read_text(encoding="utf-8"))
        assert len(contract_data["rules"]) == 1
        assert contract_data["rules"][0]["rule_type"] == "DIRECT_RENAME"
        assert contract_data["rules"][0]["old_name"] == "新街镇"
        assert contract_data["rules"][0]["new_name"] == "新街街道"

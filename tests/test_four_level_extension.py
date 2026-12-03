"""四级精细化搜索路由、证据链聚合、任务台账与无损迁移单元测试。"""

from __future__ import annotations

from pathlib import Path

from src.crawler.hierarchical_search import (
    FourLevelQuery,
    quick_match_regions,
    select_sources_for_four_level_query,
)
from src.models import DocumentStage, RawDocStatus, SourceConfig, TrustLevel
from src.storage import MonitorRepository, get_session, init_db


def test_quick_match_and_four_level_source_routing():
    hits = quick_match_regions("仁和")
    assert any(h["county"] == "余杭区" and h["town"] == "仁和街道" for h in hits)

    q_yh = FourLevelQuery(
        province="浙江省",
        city="杭州市",
        county="余杭区",
        town="仁和街道",
        admin_levels=[1, 2, 3, 4],
    )
    srcs = select_sources_for_four_level_query(q_yh)
    ids = {s.source_id for s in srcs}
    # 应路由到 1级浙江省 + 2级杭州市 + 3级余杭区（不含萧山/临平）
    assert "L2_ZJ_GOV_HOME" in ids
    assert "L2_HZ_GOV_HOME" in ids
    assert "L3_HZ_YUHANG_GOV" in ids
    assert "L3_HZ_XIAOSHAN_GOV" not in ids


def test_four_level_evidence_chain_and_search_tasks(tmp_path: Path):
    db_url = f"sqlite:///{(tmp_path / 'test_4lvl.db').as_posix()}"
    init_db(db_url)

    with get_session(db_url) as s:
        repo = MonitorRepository(s)
        repo.sync_source(
            SourceConfig(
                source_id="TEST_ZJ_L1",
                name="浙江省政府",
                level="L2",
                admin_level=1,
                province="浙江省",
                trust_level=TrustLevel.AUTHORITATIVE_PROVINCIAL,
                list_url="https://www.zj.gov.cn/",
                enabled=True,
            )
        )
        doc = repo.save_raw_document(
            source_id="TEST_ZJ_L1",
            url="https://www.zj.gov.cn/art/1",
            url_sha256="h1",
            content_sha256="c1",
            title="浙江省政府批复同意析置杭州市余杭区仁和街道",
            publish_date="2026-11-28",
            snapshot_html_path=None,
            attachment_paths=[],
            parsed_text_path=None,
            status=RawDocStatus.EXTRACTED,
        )
        ev, _ = repo.upsert_change_event(
            dedup_key="zj:hz:yuhang:renhe",
            doc_id=doc.doc_id,
            document_stage=DocumentStage.FORMAL_APPROVAL.value,
            trust_level=TrustLevel.AUTHORITATIVE_PROVINCIAL.value,
            verification_flag="EVIDENCE_VERIFIED",
            province="浙江省",
            city="杭州市",
            county="余杭区",
            change_type="SPLIT_SUBDISTRICT",
            change_summary="析置仁和街道，设立仁和街道和启航街道",
            entity_actions=[{"action": "CREATE", "name": "启航街道", "level": "township"}],
            cascade_children=True,
            involves_boundary_split=True,
            boundary_description="以仁河大道中心线为界",
            approval_authority="浙江省人民政府",
            document_number="浙政函〔2026〕108号",
            publish_date="2026-11-28",
            effective_date="2026-12-15",
            evidence_quote="同意析置杭州市余杭区仁和街道",
            evidence_score=98.0,
            source_url="https://www.zj.gov.cn/art/1",
            source_id="TEST_ZJ_L1",
        )
        repo.update_event_four_level_fields(ev.event_id, town="仁和街道")

        # 依次挂载 1/2/3/4 级证据链
        for lvl, role, url in [
            (1, "L1_APPROVAL", "https://www.zj.gov.cn/art/1"),
            (2, "L2_FORWARD", "https://www.hangzhou.gov.cn/art/2"),
            (3, "L3_BOUNDARY_PLAN", "https://www.yuhang.gov.cn/art/3"),
            (4, "L4_IMPLEMENT_NOTICE", "https://www.yuhang.gov.cn/renhe/art/4"),
        ]:
            repo.add_event_evidence(
                event_id=ev.event_id,
                doc_id=doc.doc_id if lvl == 1 else None,
                source_id=f"SRC_L{lvl}",
                admin_level=lvl,
                region_label=f"L{lvl}",
                evidence_role=role,
                title=f"L{lvl} 文件",
                source_url=url,
                is_primary=(lvl == 1),
            )

        ev_reloaded = repo.get_event(ev.event_id)
        assert ev_reloaded is not None
        assert ev_reloaded.corroboration_status == "FOUR_LEVEL_COMPLETE"
        assert len(repo.list_event_evidences(ev.event_id)) == 4

        matched = repo.find_matching_event_for_corroboration(
            province="浙江省",
            city="杭州市",
            county="余杭区",
            town_keywords=["仁和街道"],
        )
        assert matched is not None and matched.event_id == ev.event_id

        # 持久化检索任务台账
        task = repo.create_search_task(
            trigger_mode="MANUAL_WEB",
            admin_levels=[1, 2, 3, 4],
            region_scope={"province": "浙江省", "city": "杭州市", "county": "余杭区", "town": "仁和街道"},
            keywords_info={"keywords": "仁和", "within_days": 30},
            funnel_stats={"sources_total": 5, "sources_ok": 5},
            site_logs=["ok"],
            elapsed_sec=3.2,
        )
        assert task.task_id.startswith("TASK-")
        assert len(repo.list_search_tasks()) == 1

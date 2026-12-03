"""轨道 B L1 Tree-Diff 对账、Phase 3 双层回放评测与每日早报模块的单元测试。"""

from __future__ import annotations

import json
from pathlib import Path

from scripts.eval_replay import evaluate_dataset, match_events_1_to_n
from src.models import ChangeType, DocumentStage, TrustLevel
from src.notifier.webhook import build_daily_digest_markdown, send_webhook_markdown
from src.reconciler.code_diff import TreeDiffReconciler
from src.storage import MonitorRepository, get_session, init_db


def test_reconciler_four_diffs_and_db_backfill(tmp_path: Path):
    prod_csv = tmp_path / "prod_admin.csv"
    l1_csv = tmp_path / "l1_mca.csv"

    prod_csv.write_text(
        "code,name,parent_code,level,province,city,county\n"
        "330109105000,新街镇,330109,township,浙江省,杭州市,萧山区\n"
        "330109109000,前进街道,330109,township,浙江省,杭州市,萧山区\n"
        "330110101000,旧撤镇,330110,township,浙江省,杭州市,余杭区\n",
        encoding="utf-8",
    )
    l1_csv.write_text(
        "code,name,parent_code,level,province,city,county\n"
        "330109105000,新街街道,330109,township,浙江省,杭州市,萧山区\n"
        "330109109000,前进街道,330114,township,浙江省,杭州市,钱塘区\n"
        "330110199000,启航街道,330110,township,浙江省,杭州市,余杭区\n",
        encoding="utf-8",
    )

    db_url = f"sqlite:///{(tmp_path / 'rec.db').as_posix()}"
    init_db(db_url)

    # 先预置一条“新街街道”已抽取事件，验证 L1 回填 official_new_code
    with get_session(db_url) as s:
        repo = MonitorRepository(s)
        repo.ensure_manual_source()
        doc = repo.save_raw_document(
            source_id="MANUAL_UPLOAD",
            url="https://example.gov.cn/1",
            url_sha256="1" * 64,
            content_sha256="2" * 64,
            title="新街镇改街道",
            publish_date="2026-11-28",
            snapshot_html_path=None,
            attachment_paths=[],
            parsed_text_path=None,
        )
        evt, _ = repo.upsert_change_event(
            dedup_key="浙江省_萧山区_新街街道+新街镇_TOWN_TO_SUBDISTRICT",
            doc_id=doc.doc_id,
            document_stage=DocumentStage.FORMAL_APPROVAL.value,
            trust_level=TrustLevel.AUTHORITATIVE_PROVINCIAL.value,
            verification_flag="EVIDENCE_VERIFIED",
            province="浙江省",
            city="杭州市",
            county="萧山区",
            change_type=ChangeType.TOWN_TO_SUBDISTRICT.value,
            change_summary="撤销萧山区新街镇，设立新街街道。",
            entity_actions=[{"action": "CREATE", "name": "新街街道"}],
            cascade_children=False,
            involves_boundary_split=False,
            boundary_description=None,
            approval_authority="浙江省政府",
            document_number=None,
            publish_date="2026-11-28",
            effective_date=None,
            evidence_quote="撤销萧山区新街镇，设立新街街道。",
            evidence_score=100.0,
            source_url="https://example.gov.cn/1",
            source_id="MANUAL_UPLOAD",
        )
        target_eid = evt.event_id

    stats = TreeDiffReconciler().reconcile_to_db(prod_csv, l1_csv, db_url=db_url)
    assert stats["diffs_total"] == 4  # ADDED(启航), REMOVED(旧撤镇), RENAME(新街), PARENT_CHANGED(前进)
    assert stats["backfilled"] == 1
    assert stats["created_fallback"] == 3

    with get_session(db_url) as s:
        events = MonitorRepository(s).list_events(limit=20)
        matched = [e for e in events if e.event_id == target_eid][0]
        assert matched.official_new_code == "330109105000"


def test_eval_replay_rule_only_and_1_to_n_matcher():
    tp, fp, fn, fh, ft = match_events_1_to_n(
        gold_events=[
            {"county": "萧山区", "change_type": "TOWN_TO_SUBDISTRICT", "involves_boundary_split": False, "entity_actions": [{"name": "新街镇"}]},
            {"county": "余杭区", "change_type": "SPLIT_SUBDISTRICT", "involves_boundary_split": True, "entity_actions": [{"name": "启航街道"}]},
        ],
        pred_events=[
            {"county": "萧山区", "change_type": "TOWN_TO_SUBDISTRICT", "involves_boundary_split": False, "entity_actions": [{"name": "新街镇"}]},
            {"county": "余杭区", "change_type": "SPLIT_SUBDISTRICT", "involves_boundary_split": True, "entity_actions": [{"name": "启航街道"}]},
        ],
    )
    assert (tp, fp, fn) == (2, 0, 0)
    assert fh == ft == 4

    dataset_path = Path("data/eval/eval_gov_notices_120.jsonl")
    samples = [json.loads(line) for line in dataset_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    report = evaluate_dataset(samples, rule_only=True)
    assert report["document_level"]["recall"] == 1.0
    assert report["document_level"]["precision"] == 1.0
    assert report["document_level"]["stage_accuracy"] == 1.0


def test_daily_digest_dry_run():
    md, meta = build_daily_digest_markdown(hours=24)
    assert "行政区划变更监控早报" in md
    assert "total_sources" in meta
    assert send_webhook_markdown(md, dry_run=True) is True

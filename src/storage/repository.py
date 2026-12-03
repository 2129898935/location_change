"""五表仓储层：信源健康度、文档去重、双窗事件归并升级、乐观锁审核与审计日志。"""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from sqlalchemy import desc, select, update
from sqlalchemy.orm import Session

from src.models import DocumentStage, EventStatus, RawDocStatus, SourceConfig, TrustLevel
from src.storage.db import (
    AuditLogRecord,
    ChangeEventRecord,
    EventEvidenceRecord,
    ExportBatchRecord,
    ExtractionRunRecord,
    RawDocumentRecord,
    SearchTaskRecord,
    SourceRecord,
    utc_now,
)

TRUST_RANK = {
    TrustLevel.MEDIA_CLUE.value: 1,
    TrustLevel.AUTHORITATIVE_TOWNSHIP.value: 2,
    TrustLevel.AUTHORITATIVE_COUNTY.value: 3,
    TrustLevel.AUTHORITATIVE_MUNICIPAL.value: 4,
    TrustLevel.AUTHORITATIVE_PROVINCIAL.value: 5,
    TrustLevel.AUTHORITATIVE_NATIONAL.value: 6,
}


class OptimisticLockError(RuntimeError):
    """事件已被后台任务或其他审核员更新，需刷新后重试。"""


def _make_id(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:12].upper()}"


class MonitorRepository:
    def __init__(self, session: Session) -> None:
        self.session = session

    # ---------------- 1. 信源健康度 ----------------
    def sync_source(self, cfg: SourceConfig) -> SourceRecord:
        rec = self.session.get(SourceRecord, cfg.source_id)
        if rec is None:
            rec = SourceRecord(
                source_id=cfg.source_id,
                name=cfg.name,
                level=cfg.level,
                admin_level=int(cfg.admin_level),
                province=cfg.province,
                city=cfg.city,
                county=cfg.county,
                town=cfg.town,
                search_adapter=cfg.search_adapter,
                pipeline_track=cfg.pipeline_track,
                trust_level=cfg.trust_level.value,
                fetch_mode=cfg.fetch_mode,
                list_url=cfg.list_url,
                status="ACTIVE" if cfg.enabled else "DISABLED",
            )
            self.session.add(rec)
        else:
            rec.name = cfg.name
            rec.level = cfg.level
            rec.admin_level = int(cfg.admin_level)
            rec.province = cfg.province
            rec.city = cfg.city
            rec.county = cfg.county
            rec.town = cfg.town
            rec.search_adapter = cfg.search_adapter
            rec.list_url = cfg.list_url
            rec.fetch_mode = cfg.fetch_mode
            rec.trust_level = cfg.trust_level.value
            rec.status = "ACTIVE" if cfg.enabled else "DISABLED"
        self.session.commit()
        return rec

    def ensure_manual_source(self) -> SourceRecord:
        rec = self.session.get(SourceRecord, "MANUAL_UPLOAD")
        if rec is None:
            rec = SourceRecord(
                source_id="MANUAL_UPLOAD",
                name="人工审核台手动上传补录",
                level="L2",
                province="全国",
                pipeline_track="UNSTRUCTURED_NOTICE",
                trust_level=TrustLevel.AUTHORITATIVE_PROVINCIAL.value,
                fetch_mode="manual",
                list_url="manual://upload",
                status="ACTIVE",
            )
            self.session.add(rec)
            self.session.commit()
        return rec

    def record_source_run(
        self,
        source_id: str,
        success: bool,
        fetched_count: int = 0,
        error_msg: Optional[str] = None,
    ) -> SourceRecord:
        rec = self.session.get(SourceRecord, source_id)
        if rec is None:
            raise ValueError(f"Unknown source_id: {source_id}")
        if success and fetched_count > 0:
            rec.last_success_at = utc_now()
            rec.last_fetched_count = fetched_count
            rec.consecutive_fail_cnt = 0
            rec.last_error = None
        else:
            rec.last_fetched_count = fetched_count
            rec.consecutive_fail_cnt += 1
            rec.last_error = error_msg or ("EMPTY_LIST" if success else "UNKNOWN_ERROR")
        self.session.commit()
        return rec

    # ---------------- 2. 原始文档去重与落库 ----------------
    def doc_exists_by_url_hash(self, url_sha256: str) -> bool:
        stmt = select(RawDocumentRecord.doc_id).where(RawDocumentRecord.url_sha256 == url_sha256)
        return self.session.execute(stmt).first() is not None

    def doc_exists_by_content_hash(self, content_sha256: str) -> bool:
        stmt = select(RawDocumentRecord.doc_id).where(RawDocumentRecord.content_sha256 == content_sha256)
        return self.session.execute(stmt).first() is not None

    def save_raw_document(
        self,
        *,
        source_id: str,
        url: str,
        url_sha256: str,
        content_sha256: Optional[str],
        title: str,
        publish_date: Optional[str],
        snapshot_html_path: Optional[str],
        attachment_paths: list[str],
        parsed_text_path: Optional[str],
        status: RawDocStatus = RawDocStatus.RAW,
        filter_reason: Optional[str] = None,
    ) -> RawDocumentRecord:
        doc = RawDocumentRecord(
            doc_id=_make_id("DOC"),
            source_id=source_id,
            url=url,
            url_sha256=url_sha256,
            content_sha256=content_sha256,
            title=title[:500],
            publish_date=publish_date,
            snapshot_html_path=snapshot_html_path,
            attachment_paths_json=json.dumps(attachment_paths, ensure_ascii=False),
            parsed_text_path=parsed_text_path,
            status=status.value,
            filter_reason=filter_reason,
        )
        self.session.add(doc)
        self.session.commit()
        return doc

    def update_raw_doc_status(
        self,
        doc_id: str,
        status: RawDocStatus,
        filter_reason: Optional[str] = None,
    ) -> None:
        doc = self.session.get(RawDocumentRecord, doc_id)
        if doc:
            doc.status = status.value
            if filter_reason is not None:
                doc.filter_reason = filter_reason
            self.session.commit()

    # ---------------- 3. 抽取运行记录 ----------------
    def log_extraction_run(
        self,
        *,
        doc_id: str,
        model_name: str,
        raw_llm_json: str,
        evidence_score: Optional[float],
        latency_ms: int,
        success: bool = True,
        error_msg: Optional[str] = None,
        parser_version: str = "v1",
        prompt_version: str = "v1",
    ) -> ExtractionRunRecord:
        run = ExtractionRunRecord(
            run_id=_make_id("RUN"),
            doc_id=doc_id,
            parser_version=parser_version,
            prompt_version=prompt_version,
            model_name=model_name,
            raw_llm_json=raw_llm_json,
            evidence_score=evidence_score,
            latency_ms=latency_ms,
            success=success,
            error_msg=error_msg,
        )
        self.session.add(run)
        self.session.commit()
        return run

    # ---------------- 4. 双时间窗事件归并升级 ----------------
    def upsert_change_event(
        self,
        *,
        dedup_key: str,
        doc_id: str,
        document_stage: str,
        trust_level: str,
        verification_flag: str,
        province: Optional[str],
        city: Optional[str],
        county: Optional[str],
        change_type: str,
        change_summary: str,
        entity_actions: list[dict[str, Any]],
        cascade_children: bool,
        involves_boundary_split: bool,
        boundary_description: Optional[str],
        approval_authority: Optional[str],
        document_number: Optional[str],
        publish_date: Optional[str],
        effective_date: Optional[str],
        evidence_quote: Optional[str],
        evidence_score: float,
        source_url: str,
        source_id: str,
    ) -> tuple[ChangeEventRecord, str]:
        """
        返回 (event_record, action_taken)，action_taken 为:
        - CREATED: 新建事件
        - MERGED_SOURCE: 45天同阶段去重，仅追加 supporting_sources
        - UPGRADED_STAGE: 365天内由 PRE_WARNING 升级为 PENDING_REVIEW (FORMAL_APPROVAL)
        - SUPERSEDED_REVISION: 已导出事件在 365 天内补充生效日期等新信息，旧事件置 SUPERSEDED 并新建修订事件
        """
        now = utc_now()
        cutoff_365 = now - timedelta(days=365)
        cutoff_45 = now - timedelta(days=45)

        stmt = (
            select(ChangeEventRecord)
            .where(
                ChangeEventRecord.dedup_key == dedup_key,
                ChangeEventRecord.created_at >= cutoff_365,
                ChangeEventRecord.status != EventStatus.SUPERSEDED.value,
            )
            .order_by(desc(ChangeEventRecord.created_at))
        )
        existing = self.session.execute(stmt).scalars().first()
        source_entry = {
            "source_id": source_id,
            "url": source_url,
            "trust_level": trust_level,
            "document_stage": document_stage,
            "captured_at": now.isoformat(),
        }

        if existing is not None:
            existing_created = existing.created_at
            if existing_created.tzinfo is None:
                existing_created = existing_created.replace(tzinfo=timezone.utc)

            # 情况 A：跨阶段升级（PRE_WARNING -> FORMAL_APPROVAL）
            if (
                existing.status == EventStatus.PRE_WARNING.value
                and document_stage == DocumentStage.FORMAL_APPROVAL.value
            ):
                before_snap = {"status": existing.status, "document_stage": existing.document_stage}
                sources = json.loads(existing.supporting_sources_json or "[]")
                sources.append(source_entry)
                existing.supporting_sources_json = json.dumps(sources, ensure_ascii=False)
                existing.document_stage = document_stage
                existing.status = EventStatus.PENDING_REVIEW.value
                existing.doc_id = doc_id
                existing.source_url = source_url
                existing.trust_level = trust_level
                existing.change_summary = change_summary or existing.change_summary
                existing.document_number = document_number or existing.document_number
                existing.approval_authority = approval_authority or existing.approval_authority
                existing.publish_date = publish_date or existing.publish_date
                existing.effective_date = effective_date or existing.effective_date
                existing.evidence_quote = evidence_quote or existing.evidence_quote
                existing.evidence_score = evidence_score
                existing.version += 1
                self._add_audit(
                    existing.event_id,
                    "system",
                    "UPGRADE_STAGE",
                    before_snap,
                    {"status": existing.status, "document_stage": existing.document_stage},
                )
                self.session.commit()
                return existing, "UPGRADED_STAGE"

            # 情况 B：同阶段 45 天内去重（合并 supporting_sources，高权重信源置顶）
            if existing.document_stage == document_stage and existing_created >= cutoff_45:
                sources = json.loads(existing.supporting_sources_json or "[]")
                if not any(s.get("url") == source_url for s in sources):
                    sources.append(source_entry)
                    existing.supporting_sources_json = json.dumps(sources, ensure_ascii=False)
                if TRUST_RANK.get(trust_level, 0) > TRUST_RANK.get(existing.trust_level, 0):
                    existing.trust_level = trust_level
                    existing.source_url = source_url
                    existing.doc_id = doc_id
                    if document_number:
                        existing.document_number = document_number
                existing.version += 1
                self.session.commit()
                return existing, "MERGED_SOURCE"

            # 情况 C：已导出事件补充了新的生效日期 -> 旧记录置 SUPERSEDED，新建修订事件
            if existing.status == EventStatus.EXPORTED.value and effective_date and not existing.effective_date:
                existing.status = EventStatus.SUPERSEDED.value
                existing.version += 1
                self._add_audit(
                    existing.event_id,
                    "system",
                    "SUPERSEDE",
                    {"status": "EXPORTED"},
                    {"status": "SUPERSEDED", "reason": "new_effective_date"},
                )
                new_evt = self._create_event_record(
                    dedup_key=dedup_key,
                    doc_id=doc_id,
                    parent_event_id=existing.event_id,
                    document_stage=document_stage,
                    trust_level=trust_level,
                    verification_flag=verification_flag,
                    province=province,
                    city=city,
                    county=county,
                    change_type=change_type,
                    change_summary=change_summary,
                    entity_actions=entity_actions,
                    cascade_children=cascade_children,
                    involves_boundary_split=involves_boundary_split,
                    boundary_description=boundary_description,
                    approval_authority=approval_authority,
                    document_number=document_number,
                    publish_date=publish_date,
                    effective_date=effective_date,
                    evidence_quote=evidence_quote,
                    evidence_score=evidence_score,
                    source_url=source_url,
                    supporting_sources=[source_entry],
                )
                self.session.commit()
                return new_evt, "SUPERSEDED_REVISION"

        # 默认：新建事件
        evt = self._create_event_record(
            dedup_key=dedup_key,
            doc_id=doc_id,
            parent_event_id=None,
            document_stage=document_stage,
            trust_level=trust_level,
            verification_flag=verification_flag,
            province=province,
            city=city,
            county=county,
            change_type=change_type,
            change_summary=change_summary,
            entity_actions=entity_actions,
            cascade_children=cascade_children,
            involves_boundary_split=involves_boundary_split,
            boundary_description=boundary_description,
            approval_authority=approval_authority,
            document_number=document_number,
            publish_date=publish_date,
            effective_date=effective_date,
            evidence_quote=evidence_quote,
            evidence_score=evidence_score,
            source_url=source_url,
            supporting_sources=[source_entry],
        )
        self.session.commit()
        return evt, "CREATED"

    def _create_event_record(
        self,
        *,
        dedup_key: str,
        doc_id: str,
        parent_event_id: Optional[str],
        document_stage: str,
        trust_level: str,
        verification_flag: str,
        province: Optional[str],
        city: Optional[str],
        county: Optional[str],
        change_type: str,
        change_summary: str,
        entity_actions: list[dict[str, Any]],
        cascade_children: bool,
        involves_boundary_split: bool,
        boundary_description: Optional[str],
        approval_authority: Optional[str],
        document_number: Optional[str],
        publish_date: Optional[str],
        effective_date: Optional[str],
        evidence_quote: Optional[str],
        evidence_score: float,
        source_url: str,
        supporting_sources: list[dict[str, Any]],
    ) -> ChangeEventRecord:
        ym = datetime.now().strftime("%Y%m")
        event_id = f"EVT-{ym}-{uuid.uuid4().hex[:6].upper()}"
        init_status = (
            EventStatus.PRE_WARNING.value
            if document_stage == DocumentStage.PRE_WARNING.value
            else EventStatus.PENDING_REVIEW.value
        )
        evt = ChangeEventRecord(
            event_id=event_id,
            dedup_key=dedup_key,
            doc_id=doc_id,
            parent_event_id=parent_event_id,
            document_stage=document_stage,
            status=init_status,
            trust_level=trust_level,
            verification_flag=verification_flag,
            province=province,
            city=city,
            county=county,
            change_type=change_type,
            change_summary=change_summary,
            entity_actions_json=json.dumps(entity_actions, ensure_ascii=False),
            cascade_children=cascade_children,
            involves_boundary_split=involves_boundary_split,
            boundary_description=boundary_description,
            approval_authority=approval_authority,
            document_number=document_number,
            publish_date=publish_date,
            effective_date=effective_date,
            evidence_quote=evidence_quote,
            evidence_score=evidence_score,
            source_url=source_url,
            supporting_sources_json=json.dumps(supporting_sources, ensure_ascii=False),
            version=1,
        )
        self.session.add(evt)
        self.session.flush()
        self._add_audit(event_id, "system", "CREATE", None, {"status": init_status, "dedup_key": dedup_key})
        return evt

    # ---------------- 5. 乐观锁审核更新与查询 ----------------
    def review_event_with_lock(
        self,
        *,
        event_id: str,
        expected_version: int,
        new_status: EventStatus,
        reviewer: str,
        updates: Optional[dict[str, Any]] = None,
        review_note: Optional[str] = None,
    ) -> ChangeEventRecord:
        existing = self.session.get(ChangeEventRecord, event_id)
        if existing is None:
            raise ValueError(f"Event not found: {event_id}")

        before_snap = {
            "status": existing.status,
            "change_summary": existing.change_summary,
            "document_number": existing.document_number,
            "effective_date": existing.effective_date,
            "version": existing.version,
        }

        values: dict[str, Any] = {
            "status": new_status.value,
            "reviewer": reviewer,
            "review_note": review_note,
            "version": expected_version + 1,
            "updated_at": utc_now(),
        }
        allowed_fields = {
            "province",
            "city",
            "county",
            "document_stage",
            "change_type",
            "change_summary",
            "entity_actions_json",
            "document_number",
            "approval_authority",
            "publish_date",
            "effective_date",
            "involves_boundary_split",
            "boundary_description",
            "cascade_children",
            "evidence_quote",
            "evidence_score",
        }
        if updates:
            for k, v in updates.items():
                if k in allowed_fields:
                    values[k] = v

        stmt = (
            update(ChangeEventRecord)
            .where(
                ChangeEventRecord.event_id == event_id,
                ChangeEventRecord.version == expected_version,
            )
            .values(**values)
        )
        result = self.session.execute(stmt)
        if result.rowcount == 0:
            self.session.rollback()
            raise OptimisticLockError(
                f"事件 {event_id} 已被其他进程修改（期望版本 {expected_version}），请刷新页面后重试。"
            )

        self._add_audit(event_id, reviewer, new_status.value, before_snap, values)
        self.session.commit()
        self.session.expire_all()
        return self.session.get(ChangeEventRecord, event_id)  # type: ignore[return-value]

    def mark_events_exported(self, event_ids: list[str], export_batch_id: str, actor: str = "reviewer") -> int:
        if not event_ids:
            return 0
        count = 0
        for eid in event_ids:
            evt = self.session.get(ChangeEventRecord, eid)
            if evt and evt.status == EventStatus.APPROVED.value:
                evt.status = EventStatus.EXPORTED.value
                evt.version += 1
                self._add_audit(
                    eid,
                    actor,
                    "EXPORT",
                    {"status": "APPROVED"},
                    {"status": "EXPORTED", "export_batch_id": export_batch_id},
                    export_batch_id=export_batch_id,
                )
                count += 1
        self.session.commit()
        return count

    def list_events(
        self,
        statuses: Optional[list[str]] = None,
        province: Optional[str] = None,
        limit: int = 200,
    ) -> list[ChangeEventRecord]:
        stmt = select(ChangeEventRecord).order_by(desc(ChangeEventRecord.created_at)).limit(limit)
        if statuses:
            stmt = stmt.where(ChangeEventRecord.status.in_(statuses))
        if province and province != "全部":
            stmt = stmt.where(ChangeEventRecord.province == province)
        return list(self.session.execute(stmt).scalars().all())

    def get_raw_document(self, doc_id: str) -> Optional[RawDocumentRecord]:
        return self.session.get(RawDocumentRecord, doc_id)

    def list_raw_documents(
        self,
        source_id: Optional[str] = None,
        statuses: Optional[list[str]] = None,
        limit: int = 300,
    ) -> list[RawDocumentRecord]:
        stmt = select(RawDocumentRecord).order_by(desc(RawDocumentRecord.created_at)).limit(limit)
        if source_id and source_id != "全部":
            stmt = stmt.where(RawDocumentRecord.source_id == source_id)
        if statuses:
            stmt = stmt.where(RawDocumentRecord.status.in_(statuses))
        return list(self.session.execute(stmt).scalars().all())

    def list_sources(self) -> list[SourceRecord]:
        stmt = (
            select(SourceRecord)
            .where(SourceRecord.status != "DELETED")
            .order_by(SourceRecord.level, SourceRecord.source_id)
        )
        return list(self.session.execute(stmt).scalars().all())

    def delete_source(self, source_id: str) -> str:
        """删除信源：无历史文档关联则物理删除，有关联文档则软删为 DELETED 保护外键审计链。"""
        rec = self.session.get(SourceRecord, source_id)
        if rec is None:
            return "NOT_FOUND"
        has_docs = (
            self.session.execute(
                select(RawDocumentRecord.doc_id).where(RawDocumentRecord.source_id == source_id).limit(1)
            ).first()
            is not None
        )
        if has_docs:
            rec.status = "DELETED"
            self.session.commit()
            return "SOFT_DELETED"
        self.session.delete(rec)
        self.session.commit()
        return "HARD_DELETED"

    def merge_event_into(self, source_event_id: str, target_event_id: str, actor: str = "reviewer") -> bool:
        """将当前事件作为支撑信源合并至目标已有事件，并将当前事件标记为 SUPERSEDED。"""
        if source_event_id == target_event_id:
            return False
        src = self.session.get(ChangeEventRecord, source_event_id)
        tgt = self.session.get(ChangeEventRecord, target_event_id)
        if src is None or tgt is None:
            return False

        tgt_sources = json.loads(tgt.supporting_sources_json or "[]")
        src_sources = json.loads(src.supporting_sources_json or "[]")
        existing_urls = {s.get("url") for s in tgt_sources}
        for s_item in src_sources:
            if s_item.get("url") not in existing_urls:
                tgt_sources.append(s_item)
                existing_urls.add(s_item.get("url"))
        if src.source_url and src.source_url not in existing_urls:
            tgt_sources.append(
                {
                    "source_id": "MERGED",
                    "url": src.source_url,
                    "trust_level": src.trust_level,
                    "document_stage": src.document_stage,
                    "captured_at": utc_now().isoformat(),
                }
            )
        tgt.supporting_sources_json = json.dumps(tgt_sources, ensure_ascii=False)
        tgt.version += 1

        src.status = EventStatus.SUPERSEDED.value
        src.parent_event_id = target_event_id
        src.review_note = f"已人工合并至 {target_event_id}"
        src.version += 1
        self._add_audit(
            source_event_id,
            actor,
            "MERGE_INTO",
            {"status": "PENDING_REVIEW"},
            {"status": "SUPERSEDED", "target_event_id": target_event_id},
        )
        self.session.commit()
        return True

    def create_export_batch(
        self,
        *,
        batch_id: str,
        file_name: str,
        file_path: str,
        contract_json_path: Optional[str],
        events: list[ChangeEventRecord],
        operator: str = "reviewer",
    ) -> ExportBatchRecord:
        gis_cnt = sum(1 for e in events if e.involves_boundary_split)
        attr_cnt = len(events) - gis_cnt
        rec = ExportBatchRecord(
            batch_id=batch_id,
            file_name=file_name,
            file_path=file_path,
            contract_json_path=contract_json_path,
            total_count=len(events),
            attr_only_count=attr_cnt,
            gis_boundary_count=gis_cnt,
            event_ids_json=json.dumps([e.event_id for e in events], ensure_ascii=False),
            operator=operator,
            status="EXPORTED",
        )
        self.session.add(rec)
        self.session.commit()
        return rec

    def list_export_batches(self, limit: int = 100) -> list[ExportBatchRecord]:
        stmt = select(ExportBatchRecord).order_by(desc(ExportBatchRecord.created_at)).limit(limit)
        return list(self.session.execute(stmt).scalars().all())

    def revoke_export_batch(self, batch_id: str, actor: str = "reviewer") -> int:
        """撤销某导出批次：将该批次内已导出事件回退为 APPROVED 待导出状态。"""
        batch = self.session.get(ExportBatchRecord, batch_id)
        if batch is None or batch.status == "REVOKED":
            return 0
        eids = json.loads(batch.event_ids_json or "[]")
        reverted = 0
        for eid in eids:
            ev = self.session.get(ChangeEventRecord, eid)
            if ev and ev.status == EventStatus.EXPORTED.value:
                ev.status = EventStatus.APPROVED.value
                ev.version += 1
                self._add_audit(
                    eid,
                    actor,
                    "REVOKE_EXPORT",
                    {"status": "EXPORTED", "batch_id": batch_id},
                    {"status": "APPROVED"},
                    export_batch_id=batch_id,
                )
                reverted += 1
        batch.status = "REVOKED"
        self.session.commit()
        return reverted

    # ---------------- 7. 四级检索任务台账 ----------------
    def create_search_task(
        self,
        *,
        trigger_mode: str,
        admin_levels: list[int],
        region_scope: dict[str, Any],
        keywords_info: dict[str, Any],
        funnel_stats: dict[str, Any],
        site_logs: list[str],
        elapsed_sec: float,
    ) -> SearchTaskRecord:
        rec = SearchTaskRecord(
            task_id=_make_id("TASK"),
            trigger_mode=trigger_mode,
            admin_levels_json=json.dumps(admin_levels, ensure_ascii=False),
            region_scope_json=json.dumps(region_scope, ensure_ascii=False),
            keywords_json=json.dumps(keywords_info, ensure_ascii=False),
            funnel_stats_json=json.dumps(funnel_stats, ensure_ascii=False),
            site_logs_json=json.dumps(site_logs, ensure_ascii=False),
            elapsed_sec=round(float(elapsed_sec), 2),
        )
        self.session.add(rec)
        self.session.commit()
        return rec

    def list_search_tasks(self, limit: int = 30) -> list[SearchTaskRecord]:
        stmt = select(SearchTaskRecord).order_by(desc(SearchTaskRecord.created_at)).limit(limit)
        return list(self.session.execute(stmt).scalars().all())

    # ---------------- 8. 四级证据链与精细化审查 ----------------
    def add_event_evidence(
        self,
        *,
        event_id: str,
        doc_id: Optional[str],
        source_id: str,
        admin_level: int,
        region_label: str,
        evidence_role: str,
        title: str,
        source_url: str,
        publish_date: Optional[str] = None,
        document_number: Optional[str] = None,
        evidence_quote: Optional[str] = None,
        extracted_patch: Optional[dict[str, Any]] = None,
        is_primary: bool = False,
    ) -> EventEvidenceRecord:
        # 防止同事件 + 同 URL 重复写入
        existing = self.session.execute(
            select(EventEvidenceRecord).where(
                EventEvidenceRecord.event_id == event_id,
                EventEvidenceRecord.source_url == source_url,
            )
        ).scalar_one_or_none()
        if existing is not None:
            return existing

        rec = EventEvidenceRecord(
            evidence_id=_make_id("EVI"),
            event_id=event_id,
            doc_id=doc_id,
            source_id=source_id,
            admin_level=int(admin_level),
            region_label=region_label,
            evidence_role=evidence_role,
            title=title[:500],
            source_url=source_url,
            publish_date=publish_date,
            document_number=document_number,
            evidence_quote=evidence_quote,
            extracted_patch_json=json.dumps(extracted_patch or {}, ensure_ascii=False),
            is_primary=is_primary,
        )
        self.session.add(rec)

        # 自动同步更新主事件的最高权威层级与交叉印证状态
        ev = self.session.get(ChangeEventRecord, event_id)
        if ev is not None:
            all_levels = {int(admin_level)}
            for old_e in self.list_event_evidences(event_id):
                all_levels.add(int(old_e.admin_level))
            ev.highest_admin_level = min(all_levels)
            if {1, 2, 3, 4}.issubset(all_levels):
                ev.corroboration_status = "FOUR_LEVEL_COMPLETE"
            elif len(all_levels) >= 2 and min(all_levels) <= 2:
                ev.corroboration_status = "CROSS_VERIFIED"
            elif min(all_levels) >= 3:
                ev.corroboration_status = "NEEDS_HIGHER_APPROVAL"
            else:
                ev.corroboration_status = "SINGLE_SOURCE"

        self.session.commit()
        return rec

    def list_event_evidences(self, event_id: str) -> list[EventEvidenceRecord]:
        stmt = (
            select(EventEvidenceRecord)
            .where(EventEvidenceRecord.event_id == event_id)
            .order_by(EventEvidenceRecord.admin_level.asc(), desc(EventEvidenceRecord.created_at))
        )
        return list(self.session.execute(stmt).scalars().all())

    def find_matching_event_for_corroboration(
        self,
        *,
        province: Optional[str],
        city: Optional[str],
        county: Optional[str],
        town_keywords: list[str],
        within_days: int = 90,
    ) -> Optional[ChangeEventRecord]:
        """为 2/3/4 级采集到的落地/预告文件，查找 90 天内同区县同镇街的已有主事件用于自动挂载证据链。"""
        cutoff = utc_now() - timedelta(days=within_days)
        stmt = (
            select(ChangeEventRecord)
            .where(ChangeEventRecord.created_at >= cutoff)
            .order_by(ChangeEventRecord.highest_admin_level.asc(), desc(ChangeEventRecord.created_at))
            .limit(100)
        )
        candidates = list(self.session.execute(stmt).scalars().all())
        kws = [k.strip() for k in town_keywords if k and len(k.strip()) >= 2]
        for ev in candidates:
            if province and ev.province and ev.province != province:
                continue
            if county and ev.county and ev.county != county:
                continue
            if city and ev.city and ev.city != city:
                continue
            blob = f"{ev.town or ''} {ev.change_summary or ''} {ev.entity_actions_json or ''}"
            if kws and any(k in blob for k in kws):
                return ev
        return None

    def get_event(self, event_id: str) -> Optional[ChangeEventRecord]:
        return self.session.get(ChangeEventRecord, event_id)

    def update_event_four_level_fields(
        self,
        event_id: str,
        *,
        town: Optional[str] = None,
        office_address: Optional[str] = None,
        village_transfer: Optional[list[str]] = None,
        review_checklist: Optional[dict[str, bool]] = None,
        highest_admin_level: Optional[int] = None,
        corroboration_status: Optional[str] = None,
    ) -> Optional[ChangeEventRecord]:
        ev = self.session.get(ChangeEventRecord, event_id)
        if ev is None:
            return None
        if town is not None:
            ev.town = town
        if office_address is not None:
            ev.office_address = office_address
        if village_transfer is not None:
            ev.village_transfer_json = json.dumps(village_transfer, ensure_ascii=False)
        if review_checklist is not None:
            ev.review_checklist_json = json.dumps(review_checklist, ensure_ascii=False)
        if highest_admin_level is not None:
            ev.highest_admin_level = int(highest_admin_level)
        if corroboration_status is not None:
            ev.corroboration_status = corroboration_status
        self.session.commit()
        return ev

    def _add_audit(
        self,
        event_id: str,
        actor: str,
        action: str,
        before_obj: Optional[dict[str, Any]],
        after_obj: Optional[dict[str, Any]],
        export_batch_id: Optional[str] = None,
    ) -> None:
        log = AuditLogRecord(
            log_id=_make_id("AUD"),
            event_id=event_id,
            actor=actor,
            action=action,
            before_json=json.dumps(before_obj, ensure_ascii=False, default=str) if before_obj else None,
            after_json=json.dumps(after_obj, ensure_ascii=False, default=str) if after_obj else None,
            export_batch_id=export_batch_id,
        )
        self.session.add(log)

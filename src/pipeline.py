"""端到端核心业务流水线：支持定时巡检（轨道 A）与审核台人工上传补录复用同一套解析/抽取/校验逻辑。"""

from __future__ import annotations

import json
import time
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Callable, Optional

from loguru import logger

from src.crawler.fetcher import PoliteCrawler, sha256_text
from src.crawler.gov_search import search_gov_admin_approvals
from src.crawler.hierarchical_search import (
    EVIDENCE_ROLE_BY_LEVEL,
    FourLevelQuery,
    select_sources_for_four_level_query,
)
from src.crawler.loader import load_sources
from src.extractor.llm_extractor import PROMPT_VERSION, LLMExtractor
from src.extractor.rule_filter import RuleFilter
from src.models import DocumentStage, RawDocStatus, SourceConfig, TrustLevel
from src.parser.document_parser import DocumentParser
from src.settings import get_settings
from src.storage import MonitorRepository, SourceRecord, get_session, init_db
from src.validator.exporter import load_open_reverse_signals
from src.validator.verifier import EventVerifier


class PipelineRunner:
    def __init__(self) -> None:
        self.cfg = get_settings()
        init_db()
        self.crawler = PoliteCrawler()
        self.parser = DocumentParser()
        self.rule_filter = RuleFilter()
        self.extractor = LLMExtractor()
        self.verifier = EventVerifier()

    def _cleanup_filtered_files(self, *paths: Optional[Path]) -> None:
        """过滤为无关/超期的文档自动清理磁盘临时快照（数据库仍保留哈希去重）。"""
        if not self.cfg.clean_filtered_snapshots:
            return
        for p in paths:
            if p is not None and isinstance(p, Path) and p.exists():
                try:
                    p.unlink()
                except Exception:
                    pass

    def _process_parsed_document(
        self,
        *,
        repo: MonitorRepository,
        doc_id: str,
        source_id: str,
        source_url: str,
        trust_level: str,
        province_hint: Optional[str],
        title: str,
        publish_date: Optional[str],
        full_text: str,
        skip_rule_filter: bool = False,
        admin_level: int = 1,
        region_label: Optional[str] = None,
    ) -> dict:
        stats = {"filtered": 0, "extracted_events": 0, "created": 0, "merged": 0, "upgraded": 0, "failed": 0}

        if not skip_rule_filter:
            decision = self.rule_filter.check_document(title, full_text)
            if not decision.passed:
                repo.update_raw_doc_status(doc_id, RawDocStatus.FILTERED, filter_reason=decision.reason)
                stats["filtered"] += 1
                return stats

        try:
            extraction, raw_json, latency_ms = self.extractor.extract_document(
                title=title,
                full_text=full_text,
                publish_date_hint=publish_date,
                province_hint=province_hint,
            )
        except Exception as exc:
            logger.error(f"[{source_id}] LLM 抽取失败 (doc={doc_id}): {exc}")
            repo.update_raw_doc_status(doc_id, RawDocStatus.EXTRACTION_FAILED, filter_reason=str(exc)[:200])
            repo.log_extraction_run(
                doc_id=doc_id,
                model_name=self.cfg.llm_model,
                raw_llm_json="{}",
                evidence_score=0.0,
                latency_ms=0,
                success=False,
                error_msg=str(exc),
                parser_version=self.parser.PARSER_VERSION,
                prompt_version=PROMPT_VERSION,
            )
            stats["failed"] += 1
            return stats

        if not extraction.is_admin_change or extraction.document_stage == DocumentStage.IRRELEVANT:
            repo.update_raw_doc_status(doc_id, RawDocStatus.FILTERED, filter_reason="llm_irrelevant")
            repo.log_extraction_run(
                doc_id=doc_id,
                model_name=self.cfg.llm_model,
                raw_llm_json=raw_json,
                evidence_score=None,
                latency_ms=latency_ms,
                success=True,
                parser_version=self.parser.PARSER_VERSION,
                prompt_version=PROMPT_VERSION,
            )
            stats["filtered"] += 1
            return stats

        scores: list[float] = []
        for ev in extraction.events:
            ver = self.verifier.verify_event(ev, full_text)
            # 证据分 < 75 触发单次自我纠正重抽
            if ver.verification_flag == "LOW_EVIDENCE_RETRY":
                retry_quote = self.extractor.retry_evidence_quote(full_text, ev.change_summary or title)
                if retry_quote:
                    ev.evidence_quote = retry_quote
                    ver = self.verifier.verify_event(ev, full_text)
                if ver.verification_flag == "LOW_EVIDENCE_RETRY":
                    ver.verification_flag = "NEEDS_MANUAL_VERIFY"

            scores.append(ver.evidence_score)
            ev_province = ev.province or (None if province_hint == "全国" else province_hint)
            town_names = [a.name for a in ev.entity_actions if a.level == "township" and a.name]
            primary_town = town_names[0] if town_names else None
            seat_addrs = [a.seat_address for a in ev.entity_actions if a.seat_address]
            primary_addr = seat_addrs[0] if seat_addrs else None
            villages: list[str] = []
            for a in ev.entity_actions:
                villages.extend(a.villages_included or [])

            # 3/4 级基层公告先尝试挂靠 90 天内已有的 1/2 级上级主事件（自动交叉印证，不重复建卡）
            parent_ev = None
            if admin_level >= 3 and (town_names or ev.county):
                parent_ev = repo.find_matching_event_for_corroboration(
                    province=ev_province,
                    city=ev.city,
                    county=ev.county,
                    town_keywords=town_names or ([ev.county] if ev.county else []),
                )

            if parent_ev is not None:
                ev_rec = parent_ev
                action = "MERGED_SOURCE"
                # 用 3/4 级落地细则补全驻地地址和村社划转清单
                patch_kwargs: dict = {}
                if primary_addr and not parent_ev.office_address:
                    patch_kwargs["office_address"] = primary_addr
                if villages:
                    existing_v = json.loads(parent_ev.village_transfer_json or "[]")
                    merged_v = list(dict.fromkeys(existing_v + villages))
                    patch_kwargs["village_transfer"] = merged_v
                if primary_town and not parent_ev.town:
                    patch_kwargs["town"] = primary_town
                if patch_kwargs:
                    repo.update_event_four_level_fields(parent_ev.event_id, **patch_kwargs)
            else:
                # 仅有 3/4 级基层公告且无上级批复文号时，强制标为 PRE_WARNING 防止误导出
                effective_stage = extraction.document_stage.value
                if admin_level >= 3 and not extraction.document_number:
                    effective_stage = DocumentStage.PRE_WARNING.value

                ev_rec, action = repo.upsert_change_event(
                    dedup_key=ver.dedup_key,
                    doc_id=doc_id,
                    document_stage=effective_stage,
                    trust_level=trust_level,
                    verification_flag=ver.verification_flag,
                    province=ev_province,
                    city=ev.city,
                    county=ev.county,
                    change_type=ev.change_type.value,
                    change_summary=ev.change_summary or title,
                    entity_actions=[a.model_dump(mode="json") for a in ev.entity_actions],
                    cascade_children=ev.cascade_children,
                    involves_boundary_split=ev.involves_boundary_split,
                    boundary_description=ev.boundary_description,
                    approval_authority=extraction.approval_authority,
                    document_number=extraction.document_number,
                    publish_date=extraction.publish_date or publish_date,
                    effective_date=ev.effective_date,
                    evidence_quote=ev.evidence_quote,
                    evidence_score=ver.evidence_score,
                    source_url=source_url,
                    source_id=source_id,
                )
                repo.update_event_four_level_fields(
                    ev_rec.event_id,
                    town=primary_town,
                    office_address=primary_addr,
                    village_transfer=villages or None,
                    highest_admin_level=admin_level,
                    corroboration_status="NEEDS_HIGHER_APPROVAL" if admin_level >= 3 else "SINGLE_SOURCE",
                )

            # 统一写入表 8：四级证据链 event_evidences
            repo.add_event_evidence(
                event_id=ev_rec.event_id,
                doc_id=doc_id,
                source_id=source_id,
                admin_level=admin_level,
                region_label=region_label or (ev_province or "全国"),
                evidence_role=EVIDENCE_ROLE_BY_LEVEL.get(admin_level, "L1_APPROVAL"),
                title=title,
                source_url=source_url,
                publish_date=extraction.publish_date or publish_date,
                document_number=extraction.document_number,
                evidence_quote=ev.evidence_quote,
                extracted_patch={
                    "town": primary_town,
                    "office_address": primary_addr,
                    "villages_count": len(villages),
                },
                is_primary=(admin_level <= 1),
            )
            stats["extracted_events"] += 1
            if action == "CREATED":
                stats["created"] += 1
            elif action == "MERGED_SOURCE":
                stats["merged"] += 1
            elif action in ("UPGRADED_STAGE", "SUPERSEDED_REVISION"):
                stats["upgraded"] += 1

        avg_score = round(sum(scores) / len(scores), 2) if scores else 0.0
        repo.update_raw_doc_status(doc_id, RawDocStatus.EXTRACTED)
        repo.log_extraction_run(
            doc_id=doc_id,
            model_name=self.cfg.llm_model,
            raw_llm_json=raw_json,
            evidence_score=avg_score,
            latency_ms=latency_ms,
            success=True,
            parser_version=self.parser.PARSER_VERSION,
            prompt_version=PROMPT_VERSION,
        )
        return stats

    @staticmethod
    def _is_within_days(pub_date_str: Optional[str], within_days: int) -> bool:
        """若能解析出发布日期，严格判断是否在最近 within_days 天（默认 30 天）内。"""
        if within_days <= 0 or not pub_date_str:
            return True
        try:
            d_val = date.fromisoformat(pub_date_str[:10])
            return d_val >= (date.today() - timedelta(days=within_days))
        except ValueError:
            return True

    def close(self) -> None:
        """释放复用的采集器资源（如 Playwright 浏览器进程）。"""
        self.crawler.close()

    def run_scheduled_crawl(
        self,
        *,
        enabled_only: bool = True,
        source_ids: Optional[list[str]] = None,
        max_items_per_source: int = 15,
        within_days: int = 30,
        polite_wait: bool = True,
        keep_browser_open: bool = False,
    ) -> dict:
        """执行一次完整的巡检周期。"""
        # 1) 先消费课题二反推线索，将有未知新街道的省份优先前置
        open_signals = load_open_reverse_signals()
        priority_provinces = {s.province for s in open_signals}
        if priority_provinces:
            logger.info(f"检测到课题二反推高优省份线索: {sorted(priority_provinces)}")

        sources = load_sources(enabled_only=enabled_only, source_ids=source_ids)
        # 仅跑轨道 A 非结构化公告流
        track_a_sources = [s for s in sources if s.pipeline_track == "UNSTRUCTURED_NOTICE"]
        track_a_sources.sort(key=lambda s: (0 if s.province in priority_provinces else 1, s.level, s.source_id))

        summary = {
            "sources_total": len(track_a_sources),
            "sources_ok": 0,
            "sources_failed": 0,
            "docs_listed": 0,
            "docs_fetched": 0,
            "docs_skipped_dup": 0,
            "docs_filtered": 0,
            "events_created": 0,
            "events_merged": 0,
            "events_upgraded": 0,
            "llm_failed": 0,
        }

        with get_session() as session:
            repo = MonitorRepository(session)
            for sc in track_a_sources:
                repo.sync_source(sc)
                try:
                    items = self.crawler.fetch_list(sc, max_items=max_items_per_source)
                    repo.record_source_run(sc.source_id, success=True, fetched_count=len(items))
                    summary["sources_ok"] += 1
                    summary["docs_listed"] += len(items)
                except Exception as exc:
                    logger.error(f"[{sc.source_id}] 列表页采集失败: {exc}")
                    repo.record_source_run(sc.source_id, success=False, fetched_count=0, error_msg=str(exc))
                    summary["sources_failed"] += 1
                    continue

                for item in items:
                    if not self._is_within_days(item.publish_date, within_days):
                        summary["docs_filtered"] += 1
                        continue
                    if repo.doc_exists_by_url_hash(item.url_sha256):
                        summary["docs_skipped_dup"] += 1
                        continue
                    # 列表标题预筛（只拦截明显强负向词）
                    title_dec = self.rule_filter.check_title(item.title)
                    if not title_dec.passed:
                        repo.save_raw_document(
                            source_id=sc.source_id,
                            url=item.url,
                            url_sha256=item.url_sha256,
                            content_sha256=None,
                            title=item.title,
                            publish_date=item.publish_date,
                            snapshot_html_path=None,
                            attachment_paths=[],
                            parsed_text_path=None,
                            status=RawDocStatus.FILTERED,
                            filter_reason=title_dec.reason,
                        )
                        summary["docs_filtered"] += 1
                        continue

                    try:
                        # 阶段 1：先只抓 HTML 正文（暂不下载 PDF/DOCX 附件），零成本预筛防无关大 PDF 卡死 OCR
                        detail = self.crawler.fetch_detail_and_snapshot(
                            sc, item, download_attachments=False, polite_wait=polite_wait
                        )
                        # 阶段 1.5：详情页解析出真实发布日期后，二次守门近 within_days 天时效性（拦截超期旧文）
                        if not self._is_within_days(detail.publish_date, within_days):
                            summary["docs_fetched"] += 1
                            summary["docs_filtered"] += 1
                            repo.save_raw_document(
                                source_id=sc.source_id,
                                url=detail.url,
                                url_sha256=detail.url_sha256,
                                content_sha256=None,
                                title=detail.title,
                                publish_date=detail.publish_date,
                                snapshot_html_path=str(detail.snapshot_html_path),
                                attachment_paths=[],
                                parsed_text_path=None,
                                status=RawDocStatus.FILTERED,
                                filter_reason=f"out_of_date_window:{detail.publish_date}",
                            )
                            self._cleanup_filtered_files(detail.snapshot_html_path)
                            continue

                        body_text = self.parser.extract_html_body(detail.html)
                        body_dec = self.rule_filter.check_document(detail.title, body_text)
                        need_attachments = body_dec.passed or len(body_text.strip()) < 150

                        if need_attachments:
                            detail.attachment_paths = self.crawler.download_detail_attachments(
                                source=sc,
                                page_url=detail.url,
                                html=detail.html,
                                snapshot_html_path=detail.snapshot_html_path,
                            )

                        parsed_path = detail.snapshot_html_path.with_name(
                            detail.snapshot_html_path.stem + "_parsed.txt"
                        )
                        parsed = self.parser.parse(
                            plain_text=body_text,
                            attachment_paths=detail.attachment_paths if need_attachments else [],
                            save_to=parsed_path,
                        )
                        summary["docs_fetched"] += 1

                        if repo.doc_exists_by_content_hash(parsed.content_sha256):
                            summary["docs_skipped_dup"] += 1
                            continue

                        doc = repo.save_raw_document(
                            source_id=sc.source_id,
                            url=detail.url,
                            url_sha256=detail.url_sha256,
                            content_sha256=parsed.content_sha256,
                            title=detail.title,
                            publish_date=detail.publish_date,
                            snapshot_html_path=str(detail.snapshot_html_path),
                            attachment_paths=[str(p) for p in detail.attachment_paths],
                            parsed_text_path=str(parsed.parsed_text_path) if parsed.parsed_text_path else None,
                            status=RawDocStatus.RAW,
                        )

                        res = self._process_parsed_document(
                            repo=repo,
                            doc_id=doc.doc_id,
                            source_id=sc.source_id,
                            source_url=detail.url,
                            trust_level=sc.trust_level.value,
                            province_hint=sc.province,
                            title=detail.title,
                            publish_date=detail.publish_date,
                            full_text=parsed.merged_text,
                            admin_level=int(getattr(sc, "admin_level", 1)),
                            region_label=" · ".join(
                                p for p in (sc.province, sc.city, sc.county, sc.town) if p
                            ) or sc.province,
                        )
                        if res["filtered"] > 0 and res["extracted_events"] == 0:
                            self._cleanup_filtered_files(detail.snapshot_html_path, parsed.parsed_text_path)
                        summary["docs_filtered"] += res["filtered"]
                        summary["events_created"] += res["created"]
                        summary["events_merged"] += res["merged"]
                        summary["events_upgraded"] += res["upgraded"]
                        summary["llm_failed"] += res["failed"]
                    except Exception as exc:
                        logger.error(f"[{sc.source_id}] 详情处理失败 ({item.url}): {exc}")

        if not keep_browser_open:
            self.crawler.close()
        logger.info(f"巡检完成汇总: {summary}")
        return summary

    def run_targeted_gov_search(
        self,
        *,
        query: str = "行政区划调整",
        max_results: int = 6,
        within_days: int = 30,
    ) -> dict:
        """
        精准定向采集：直接调用中国政府网官方标题检索接口召回最近 within_days 天（默认 30 天 / 1 个月内）的真实行政区划批复，
        抓原文 -> trafilatura 解析 -> 大模型 1:N 抽取 -> 证据句校验入库（零杂务噪音）。
        """
        hits = search_gov_admin_approvals(
            query=query,
            max_results=max_results,
            title_only=True,
            within_days=within_days,
        )
        stats = {
            "query": query,
            "hits": len(hits),
            "skipped_dup": 0,
            "created": 0,
            "merged": 0,
            "upgraded": 0,
            "filtered": 0,
            "failed": 0,
        }
        if not hits:
            return stats

        source_cfg = SourceConfig(
            source_id="L1_CN_GOV_SEARCH",
            name="中国政府网-政策文件库精准检索",
            level="L1",
            province="全国",
            trust_level=TrustLevel.AUTHORITATIVE_NATIONAL,
            pipeline_track="UNSTRUCTURED_NOTICE",
            fetch_mode="playwright",
            list_url="https://sousuo.www.gov.cn/",
            verify_ssl=False,
            enabled=True,
        )

        from src.crawler.fetcher import ListItem

        with get_session() as session:
            repo = MonitorRepository(session)
            if session.get(SourceRecord, source_cfg.source_id) is None:
                repo.sync_source(source_cfg)

            for hit in hits:
                if repo.doc_exists_by_url_hash(hit.url_sha256):
                    stats["skipped_dup"] += 1
                    continue
                try:
                    item = ListItem(
                        title=hit.title,
                        url=hit.url,
                        url_sha256=hit.url_sha256,
                        publish_date=hit.publish_date,
                    )
                    detail = self.crawler.fetch_detail_and_snapshot(
                        source_cfg,
                        item,
                        download_attachments=False,
                        polite_wait=False,
                    )
                    parsed_path = detail.snapshot_html_path.with_name(
                        detail.snapshot_html_path.stem + "_parsed.txt"
                    )
                    parsed = self.parser.parse(html=detail.html, save_to=parsed_path)
                    # 若详情页提取文本偏短，补充官方检索接口返回的摘要和文号
                    merged_text = parsed.merged_text
                    if len(merged_text.strip()) < 100 and hit.summary:
                        merged_text = f"{hit.title}\n发文字号：{hit.document_number or ''}\n{hit.summary}\n{merged_text}".strip()
                        parsed_path.write_text(merged_text, encoding="utf-8")
                        parsed = self.parser.parse(plain_text=merged_text, save_to=parsed_path)
                    if repo.doc_exists_by_content_hash(parsed.content_sha256):
                        stats["skipped_dup"] += 1
                        continue

                    doc = repo.save_raw_document(
                        source_id=source_cfg.source_id,
                        url=detail.url,
                        url_sha256=detail.url_sha256,
                        content_sha256=parsed.content_sha256,
                        title=hit.title,
                        publish_date=hit.publish_date or detail.publish_date,
                        snapshot_html_path=str(detail.snapshot_html_path),
                        attachment_paths=[],
                        parsed_text_path=str(parsed_path),
                        status=RawDocStatus.RAW,
                    )
                    res = self._process_parsed_document(
                        repo=repo,
                        doc_id=doc.doc_id,
                        source_id=source_cfg.source_id,
                        source_url=detail.url,
                        trust_level=TrustLevel.AUTHORITATIVE_NATIONAL.value,
                        province_hint=None,
                        title=hit.title,
                        publish_date=hit.publish_date or detail.publish_date,
                        full_text=parsed.merged_text,
                        skip_rule_filter=True,
                    )
                    stats["created"] += res["created"]
                    stats["merged"] += res["merged"]
                    stats["upgraded"] += res["upgraded"]
                    stats["filtered"] += res["filtered"]
                    stats["failed"] += res["failed"]
                except Exception as exc:
                    logger.error(f"[L1_CN_GOV_SEARCH] 抓取/抽取失败 ({hit.url}): {exc}")
                    stats["failed"] += 1

            repo.record_source_run(source_cfg.source_id, success=True, fetched_count=len(hits))

        logger.info(f"中国政府网精准检索完成: {stats}")
        return stats

    def ingest_manual_document(
        self,
        *,
        title: str,
        source_url: str = "",
        province_hint: Optional[str] = None,
        publish_date: Optional[str] = None,
        plain_text: Optional[str] = None,
        uploaded_file_path: Optional[Path] = None,
    ) -> dict:
        """审核台人工上传红头 PDF/图片或粘贴正文补录入口，复用同一套解析/抽取/校验流水线。"""
        day_dir = self.cfg.snapshots_abs_dir / datetime.now().strftime("%Y%m%d")
        day_dir.mkdir(parents=True, exist_ok=True)
        unique_key = source_url.strip() or f"manual://{datetime.now().timestamp()}_{title}"
        url_hash = sha256_text(unique_key)
        parsed_path = day_dir / f"manual_{url_hash[:10]}_parsed.txt"

        attachments = [uploaded_file_path] if uploaded_file_path else []
        parsed = self.parser.parse(
            plain_text=plain_text,
            attachment_paths=attachments,
            save_to=parsed_path,
        )

        with get_session() as session:
            repo = MonitorRepository(session)
            repo.ensure_manual_source()
            doc = repo.save_raw_document(
                source_id="MANUAL_UPLOAD",
                url=source_url.strip() or unique_key,
                url_sha256=url_hash,
                content_sha256=parsed.content_sha256,
                title=title.strip() or "人工上传红头批复",
                publish_date=publish_date,
                snapshot_html_path=str(uploaded_file_path) if uploaded_file_path else None,
                attachment_paths=[str(p) for p in attachments],
                parsed_text_path=str(parsed_path),
                status=RawDocStatus.RAW,
            )
            return self._process_parsed_document(
                repo=repo,
                doc_id=doc.doc_id,
                source_id="MANUAL_UPLOAD",
                source_url=source_url.strip() or unique_key,
                trust_level=TrustLevel.AUTHORITATIVE_PROVINCIAL.value,
                province_hint=province_hint,
                title=title.strip() or "人工上传红头批复",
                publish_date=publish_date,
                full_text=parsed.merged_text,
                skip_rule_filter=True,
                admin_level=1,
                region_label=province_hint or "人工补录",
            )

    def run_four_level_search(
        self,
        query: FourLevelQuery,
        *,
        trigger_mode: str = "MANUAL_WEB",
        progress_cb: Optional[Callable[[int, int, str], None]] = None,
    ) -> dict:
        """
        四级穿透精细化搜索（0国家 / 1省 / 2市 / 3区县 / 4乡镇街道）：
        1) 按地域与勾选层级自动路由对应信源（复用 Playwright 浏览器实例）；
        2) 全链路近 within_days 天守门 + 自动归并写入 event_evidences 四级证据链；
        3) 每次执行自动持久化到 search_tasks 台账表（刷新不丢）。
        """
        t0 = time.perf_counter()
        targets = select_sources_for_four_level_query(query)
        totals: dict = {
            "task_id": "",
            "scope_label": query.scope_label(),
            "sources_total": len(targets),
            "sources_ok": 0,
            "docs_listed": 0,
            "docs_fetched": 0,
            "docs_filtered": 0,
            "docs_skipped_dup": 0,
            "events_created": 0,
            "events_merged": 0,
            "events_upgraded": 0,
            "site_logs": [],
            "elapsed_sec": 0.0,
            "empty_reason": "",
        }

        try:
            # 0 级国家基准精准补漏（当勾选 0 级，或无省份限定且输了关键词时）
            if (0 in query.admin_levels) or (not query.province and query.keywords.strip()):
                kw = query.keywords.strip() or (query.town or query.county or query.city or "行政区划")
                t_gov = time.perf_counter()
                try:
                    gov_res = self.run_targeted_gov_search(
                        query=kw,
                        max_results=6,
                        within_days=query.within_days,
                    )
                    dt_gov = time.perf_counter() - t_gov
                    gh = int(gov_res.get("hits", 0))
                    gc = int(gov_res.get("created", 0))
                    gd = int(gov_res.get("skipped_dup", 0))
                    totals["docs_listed"] += gh
                    totals["docs_skipped_dup"] += gd
                    totals["events_created"] += gc
                    line = (
                        f"🔍 [0级·国家基准] 中国政府网检索「{kw}」：命中近 {query.within_days} 天 {gh} 篇"
                        f"（新入审 {gc} 条，去重 {gd} 篇，{dt_gov:.1f}s）"
                    )
                    totals["site_logs"].append(line)
                    if progress_cb:
                        progress_cb(0, max(1, len(targets)), line)
                except Exception as exc:
                    line = f"⚠️ [0级·国家基准] 中国政府网检索异常：{str(exc)[:80]}"
                    totals["site_logs"].append(line)
                    if progress_cb:
                        progress_cb(0, max(1, len(targets)), line)

            if not targets and not totals["site_logs"]:
                totals["empty_reason"] = (
                    f"所选范围（{query.scope_label()}）在当前勾选层级下暂无已启用的官方信源，"
                    f"请前往「配置与评测 → 信源管理」启用或录入信源。"
                )

            for idx, sc in enumerate(targets, start=1):
                t_one = time.perf_counter()
                lvl_tag = f"{int(getattr(sc, 'admin_level', 1))}级"
                res = self.run_scheduled_crawl(
                    enabled_only=False,
                    source_ids=[sc.source_id],
                    max_items_per_source=query.max_items_per_source,
                    within_days=query.within_days,
                    polite_wait=False,
                    keep_browser_open=True,
                )
                dt_one = time.perf_counter() - t_one
                ok = int(res.get("sources_ok", 0))
                listed = int(res.get("docs_listed", 0))
                fetched = int(res.get("docs_fetched", 0))
                dup = int(res.get("docs_skipped_dup", 0))
                filt = int(res.get("docs_filtered", 0))
                created = int(res.get("events_created", 0))
                merged = int(res.get("events_merged", 0))
                upgraded = int(res.get("events_upgraded", 0))

                totals["sources_ok"] += ok
                totals["docs_listed"] += listed
                totals["docs_fetched"] += fetched
                totals["docs_skipped_dup"] += dup
                totals["docs_filtered"] += filt
                totals["events_created"] += created
                totals["events_merged"] += merged
                totals["events_upgraded"] += upgraded

                if ok > 0:
                    if created > 0 or merged > 0 or upgraded > 0:
                        line = (
                            f"✅ [{idx}/{len(targets)}][{lvl_tag}] **{sc.name}**："
                            f"扫描列表 {listed} 篇（深抓 {fetched} 篇，过滤 {filt} 篇，重复 {dup} 篇）→ "
                            f"**新增 {created} / 印证归并 {merged} / 升级 {upgraded}**（{dt_one:.1f}s）"
                        )
                    else:
                        line = (
                            f"✓ [{idx}/{len(targets)}][{lvl_tag}] {sc.name}："
                            f"扫描列表 {listed} 篇（深抓 {fetched} 篇，过滤 {filt} 篇，重复 {dup} 篇），无新变更（{dt_one:.1f}s）"
                        )
                else:
                    line = f"⚠️ [{idx}/{len(targets)}][{lvl_tag}] {sc.name}：连接超时或无有效链接（{dt_one:.1f}s）"

                totals["site_logs"].append(line)
                if progress_cb:
                    progress_cb(idx, len(targets), line)
        finally:
            self.close()

        totals["elapsed_sec"] = round(time.perf_counter() - t0, 1)

        # 持久化到表 7：search_tasks
        with get_session() as session:
            repo = MonitorRepository(session)
            task = repo.create_search_task(
                trigger_mode=trigger_mode,
                admin_levels=list(query.admin_levels),
                region_scope=query.to_scope_dict(),
                keywords_info={"keywords": query.keywords, "within_days": query.within_days},
                funnel_stats={
                    "sources_total": totals["sources_total"],
                    "sources_ok": totals["sources_ok"],
                    "docs_listed": totals["docs_listed"],
                    "docs_fetched": totals["docs_fetched"],
                    "docs_filtered": totals["docs_filtered"],
                    "docs_skipped_dup": totals["docs_skipped_dup"],
                    "events_created": totals["events_created"],
                    "events_merged": totals["events_merged"],
                    "events_upgraded": totals["events_upgraded"],
                },
                site_logs=totals["site_logs"],
                elapsed_sec=totals["elapsed_sec"],
            )
            totals["task_id"] = task.task_id

        return totals

    def drill_down_event_l4(self, event_id: str, within_days: int = 30) -> dict:
        """事件驱动 4 级钻取：针对已捕获的变更事件，自动触发所属区县/乡镇街道的 3/4 级落地明细检索。"""
        with get_session() as session:
            repo = MonitorRepository(session)
            ev = repo.get_event(event_id)
            if ev is None:
                return {"empty_reason": f"未找到事件 {event_id}"}
            q = FourLevelQuery(
                province=ev.province,
                city=ev.city,
                county=ev.county,
                town=ev.town,
                keywords=ev.town or ev.county or "",
                admin_levels=[3, 4],
                within_days=within_days,
                max_items_per_source=6,
            )
        return self.run_four_level_search(q, trigger_mode="EVENT_DRILLDOWN")

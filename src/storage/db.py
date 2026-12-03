"""SQLAlchemy 2.0 五表 ORM 定义与引擎初始化（严格规避 SQLite 私有语法，预留 PG/MySQL 迁移）。"""

from __future__ import annotations

from datetime import datetime, timezone
from functools import lru_cache
from typing import Optional

from sqlalchemy import (
    Boolean,
    DateTime,
    Engine,
    Float,
    ForeignKey,
    Integer,
    String,
    Text,
    create_engine,
    event,
    inspect,
    text,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column, sessionmaker

from src.settings import get_settings


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


class Base(DeclarativeBase):
    pass


class SourceRecord(Base):
    """表 1：信源运行态与健康度监控表。"""

    __tablename__ = "sources"

    source_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    level: Mapped[str] = mapped_column(String(16), default="L2")
    admin_level: Mapped[int] = mapped_column(Integer, default=1)  # 0=国家, 1=省, 2=市, 3=区县, 4=乡镇/街道
    province: Mapped[str] = mapped_column(String(32), default="全国")
    city: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    county: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    town: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    search_adapter: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    pipeline_track: Mapped[str] = mapped_column(String(32), default="UNSTRUCTURED_NOTICE")
    trust_level: Mapped[str] = mapped_column(String(32), default="AUTHORITATIVE_PROVINCIAL")
    fetch_mode: Mapped[str] = mapped_column(String(16), default="httpx")
    list_url: Mapped[str] = mapped_column(String(512), nullable=False)
    last_success_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    last_fetched_count: Mapped[int] = mapped_column(Integer, default=0)
    consecutive_fail_cnt: Mapped[int] = mapped_column(Integer, default=0)
    last_error: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    status: Mapped[str] = mapped_column(String(32), default="ACTIVE")
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, onupdate=utc_now)


class RawDocumentRecord(Base):
    """表 2：原始抓取文档与不可变快照索引表。"""

    __tablename__ = "raw_documents"

    doc_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    source_id: Mapped[str] = mapped_column(String(64), ForeignKey("sources.source_id"), index=True)
    url: Mapped[str] = mapped_column(String(1024), nullable=False)
    url_sha256: Mapped[str] = mapped_column(String(64), unique=True, index=True, nullable=False)
    content_sha256: Mapped[Optional[str]] = mapped_column(String(64), index=True, nullable=True)
    title: Mapped[str] = mapped_column(String(512), default="")
    publish_date: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)
    snapshot_html_path: Mapped[Optional[str]] = mapped_column(String(512), nullable=True)
    attachment_paths_json: Mapped[str] = mapped_column(Text, default="[]")
    parsed_text_path: Mapped[Optional[str]] = mapped_column(String(512), nullable=True)
    status: Mapped[str] = mapped_column(String(32), default="RAW", index=True)
    filter_reason: Mapped[Optional[str]] = mapped_column(String(256), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, onupdate=utc_now)


class ExtractionRunRecord(Base):
    """表 3：大模型抽取运行记录表（支持 Prompt/Parser 版本化重跑，不覆盖已审事件）。"""

    __tablename__ = "extraction_runs"

    run_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    doc_id: Mapped[str] = mapped_column(String(64), ForeignKey("raw_documents.doc_id"), index=True)
    parser_version: Mapped[str] = mapped_column(String(32), default="v1")
    prompt_version: Mapped[str] = mapped_column(String(32), default="v1")
    model_name: Mapped[str] = mapped_column(String(128), default="")
    raw_llm_json: Mapped[str] = mapped_column(Text, default="{}")
    evidence_score: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    latency_ms: Mapped[int] = mapped_column(Integer, default=0)
    success: Mapped[bool] = mapped_column(Boolean, default=True)
    error_msg: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)


class ChangeEventRecord(Base):
    """表 4：核心行政区划变更事件表（含双窗归并键与乐观锁 version）。"""

    __tablename__ = "change_events"

    event_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    dedup_key: Mapped[str] = mapped_column(String(256), index=True, nullable=False)
    doc_id: Mapped[str] = mapped_column(String(64), ForeignKey("raw_documents.doc_id"), index=True)
    parent_event_id: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)

    document_stage: Mapped[str] = mapped_column(String(32), default="FORMAL_APPROVAL", index=True)
    status: Mapped[str] = mapped_column(String(32), default="PENDING_REVIEW", index=True)
    trust_level: Mapped[str] = mapped_column(String(32), default="AUTHORITATIVE_PROVINCIAL")
    verification_flag: Mapped[str] = mapped_column(String(32), default="EVIDENCE_VERIFIED")

    province: Mapped[Optional[str]] = mapped_column(String(64), nullable=True, index=True)
    city: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    county: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    town: Mapped[Optional[str]] = mapped_column(String(64), nullable=True, index=True)
    highest_admin_level: Mapped[int] = mapped_column(Integer, default=1)
    corroboration_status: Mapped[str] = mapped_column(String(32), default="SINGLE_SOURCE")
    office_address: Mapped[Optional[str]] = mapped_column(String(256), nullable=True)
    village_transfer_json: Mapped[str] = mapped_column(Text, default="[]")
    review_checklist_json: Mapped[str] = mapped_column(Text, default="{}")
    change_type: Mapped[str] = mapped_column(String(64), default="OTHER")
    change_summary: Mapped[str] = mapped_column(Text, default="")
    entity_actions_json: Mapped[str] = mapped_column(Text, default="[]")
    cascade_children: Mapped[bool] = mapped_column(Boolean, default=False)
    involves_boundary_split: Mapped[bool] = mapped_column(Boolean, default=False)
    boundary_description: Mapped[Optional[str]] = mapped_column(Text, nullable=True)

    approval_authority: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    document_number: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    publish_date: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)
    effective_date: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)
    official_new_code: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)
    evidence_quote: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    evidence_score: Mapped[float] = mapped_column(Float, default=0.0)
    source_url: Mapped[str] = mapped_column(String(1024), default="")
    supporting_sources_json: Mapped[str] = mapped_column(Text, default="[]")

    reviewer: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    review_note: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    version: Mapped[int] = mapped_column(Integer, default=1, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, onupdate=utc_now)


class AuditLogRecord(Base):
    """表 5：人工修改、状态流转与导出批次审计表。"""

    __tablename__ = "audit_logs"

    log_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    event_id: Mapped[str] = mapped_column(String(64), ForeignKey("change_events.event_id"), index=True)
    actor: Mapped[str] = mapped_column(String(64), default="system")
    action: Mapped[str] = mapped_column(String(32), nullable=False)
    before_json: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    after_json: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    export_batch_id: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)


class ExportBatchRecord(Base):
    """表 6：历史导出批次台账表（支持重新下载与撤销回到待导出队列）。"""

    __tablename__ = "export_batches"

    batch_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    file_name: Mapped[str] = mapped_column(String(256), nullable=False)
    file_path: Mapped[str] = mapped_column(String(512), nullable=False)
    contract_json_path: Mapped[Optional[str]] = mapped_column(String(512), nullable=True)
    total_count: Mapped[int] = mapped_column(Integer, default=0)
    attr_only_count: Mapped[int] = mapped_column(Integer, default=0)
    gis_boundary_count: Mapped[int] = mapped_column(Integer, default=0)
    event_ids_json: Mapped[str] = mapped_column(Text, default="[]")
    operator: Mapped[str] = mapped_column(String(64), default="reviewer")
    status: Mapped[str] = mapped_column(String(32), default="EXPORTED")  # EXPORTED | REVOKED
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)


class SearchTaskRecord(Base):
    """表 7：四级精细化检索任务执行台账表（持久化每次检索条件、漏斗统计与逐站明细）。"""

    __tablename__ = "search_tasks"

    task_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    trigger_mode: Mapped[str] = mapped_column(String(32), default="MANUAL_WEB")  # MANUAL_WEB | EVENT_DRILLDOWN | SCHEDULED
    admin_levels_json: Mapped[str] = mapped_column(String(64), default="[1,2,3,4]")
    region_scope_json: Mapped[str] = mapped_column(Text, default="{}")
    keywords_json: Mapped[str] = mapped_column(Text, default="{}")
    funnel_stats_json: Mapped[str] = mapped_column(Text, default="{}")
    site_logs_json: Mapped[str] = mapped_column(Text, default="[]")
    elapsed_sec: Mapped[float] = mapped_column(Float, default=0.0)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)


class EventEvidenceRecord(Base):
    """表 8：四级证据链 1:N 关联表（同一变更挂载 1省/2市/3区县/4镇街 多源官方文件）。"""

    __tablename__ = "event_evidences"

    evidence_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    event_id: Mapped[str] = mapped_column(String(64), ForeignKey("change_events.event_id"), index=True)
    doc_id: Mapped[Optional[str]] = mapped_column(String(64), ForeignKey("raw_documents.doc_id"), nullable=True, index=True)
    source_id: Mapped[str] = mapped_column(String(64), default="")
    admin_level: Mapped[int] = mapped_column(Integer, default=1)  # 0=国家, 1=省, 2=市, 3=区县, 4=乡镇/街道
    region_label: Mapped[str] = mapped_column(String(128), default="")
    evidence_role: Mapped[str] = mapped_column(String(32), default="L1_APPROVAL")
    title: Mapped[str] = mapped_column(String(512), default="")
    source_url: Mapped[str] = mapped_column(String(1024), default="")
    publish_date: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)
    document_number: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    evidence_quote: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    extracted_patch_json: Mapped[str] = mapped_column(Text, default="{}")
    is_primary: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)


def _run_incremental_migrations(engine: Engine) -> None:
    """幂等增量列迁移：无损兼容旧 SQLite / PG / MySQL 数据库，绝不删除或修改旧列。"""
    insp = inspect(engine)
    existing_tables = set(insp.get_table_names())
    migrations: dict[str, list[tuple[str, str]]] = {
        "sources": [
            ("admin_level", "INTEGER DEFAULT 1"),
            ("city", "VARCHAR(64)"),
            ("county", "VARCHAR(64)"),
            ("town", "VARCHAR(64)"),
            ("search_adapter", "VARCHAR(64)"),
        ],
        "change_events": [
            ("town", "VARCHAR(64)"),
            ("highest_admin_level", "INTEGER DEFAULT 1"),
            ("corroboration_status", "VARCHAR(32) DEFAULT 'SINGLE_SOURCE'"),
            ("office_address", "VARCHAR(256)"),
            ("village_transfer_json", "TEXT DEFAULT '[]'"),
            ("review_checklist_json", "TEXT DEFAULT '{}'"),
        ],
    }
    with engine.begin() as conn:
        for table_name, cols in migrations.items():
            if table_name not in existing_tables:
                continue
            current_cols = {c["name"] for c in insp.get_columns(table_name)}
            for col_name, col_ddl in cols:
                if col_name not in current_cols:
                    conn.execute(text(f"ALTER TABLE {table_name} ADD COLUMN {col_name} {col_ddl}"))


def _configure_sqlite_pragmas(dbapi_conn, _connection_record) -> None:
    cursor = dbapi_conn.cursor()
    cursor.execute("PRAGMA journal_mode=WAL;")
    cursor.execute("PRAGMA busy_timeout=5000;")
    cursor.execute("PRAGMA foreign_keys=ON;")
    cursor.close()


@lru_cache(maxsize=4)
def get_engine(db_url: Optional[str] = None) -> Engine:
    cfg = get_settings()
    url = db_url or cfg.effective_db_url
    connect_args = {"check_same_thread": False} if url.startswith("sqlite:") else {}
    engine = create_engine(url, future=True, pool_pre_ping=True, connect_args=connect_args)
    if url.startswith("sqlite:"):
        event.listen(engine, "connect", _configure_sqlite_pragmas)
    return engine


def init_db(db_url: Optional[str] = None) -> Engine:
    engine = get_engine(db_url)
    Base.metadata.create_all(engine)
    _run_incremental_migrations(engine)
    return engine


def get_session(db_url: Optional[str] = None) -> Session:
    engine = get_engine(db_url)
    factory = sessionmaker(bind=engine, expire_on_commit=False, future=True)
    return factory()

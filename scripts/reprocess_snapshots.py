"""基于本地不可变快照离线重跑抽取脚本（升级 Prompt 后重跑 EXTRACTION_FAILED 或指定文档，绝不覆盖已审事件）。"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from loguru import logger
from sqlalchemy import select

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.models import EventStatus, RawDocStatus
from src.pipeline import PipelineRunner
from src.storage import ChangeEventRecord, MonitorRepository, RawDocumentRecord, get_session


def main() -> None:
    parser = argparse.ArgumentParser(description="基于本地快照离线重跑抽取（安全不覆盖已审通过/已导出事件）")
    parser.add_argument(
        "--status",
        default=RawDocStatus.EXTRACTION_FAILED.value,
        help="要重跑的 raw_documents.status（默认 EXTRACTION_FAILED）",
    )
    parser.add_argument("--limit", type=int, default=20, help="单次最多重跑篇数")
    args = parser.parse_args()

    runner = PipelineRunner()
    retried = 0
    succeeded = 0

    with get_session() as session:
        repo = MonitorRepository(session)
        stmt = (
            select(RawDocumentRecord)
            .where(RawDocumentRecord.status == args.status)
            .limit(args.limit)
        )
        docs = list(session.execute(stmt).scalars().all())
        logger.info(f"找到 {len(docs)} 篇 status={args.status} 的历史快照待重跑")

        for doc in docs:
            # 防覆盖红线：若该文档已有人工已审通过/已导出事件，跳过！
            locked = session.execute(
                select(ChangeEventRecord.event_id).where(
                    ChangeEventRecord.doc_id == doc.doc_id,
                    ChangeEventRecord.status.in_([EventStatus.APPROVED.value, EventStatus.EXPORTED.value]),
                )
            ).first()
            if locked:
                logger.info(f"跳过已人工审核保护文档: {doc.doc_id}")
                continue

            if not doc.parsed_text_path or not Path(doc.parsed_text_path).exists():
                logger.warning(f"快照文本缺失，跳过: {doc.doc_id}")
                continue

            full_text = Path(doc.parsed_text_path).read_text(encoding="utf-8", errors="ignore")
            retried += 1
            res = runner._process_parsed_document(
                repo=repo,
                doc_id=doc.doc_id,
                source_id=doc.source_id,
                source_url=doc.url,
                trust_level="AUTHORITATIVE_PROVINCIAL",
                province_hint=None,
                title=doc.title,
                publish_date=doc.publish_date,
                full_text=full_text,
                skip_rule_filter=True,
            )
            if res["failed"] == 0:
                succeeded += 1
            logger.info(f"重跑完成 doc={doc.doc_id}: {res}")

    print(f"离线重跑结束：共重试 {retried} 篇，成功 {succeeded} 篇。")


if __name__ == "__main__":
    main()

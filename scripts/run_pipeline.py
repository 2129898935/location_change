"""单次全链路巡检 CLI 入口（供手动运行、cron 或 APScheduler 调度）。"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from loguru import logger

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.notifier.webhook import build_daily_digest_markdown, send_webhook_markdown
from src.pipeline import PipelineRunner
from src.settings import get_settings


def main() -> None:
    parser = argparse.ArgumentParser(description="行政区划变更监控 —— 全链路巡检入口")
    parser.add_argument(
        "--max-items",
        type=int,
        default=15,
        help="每个信源单次最多检查的列表条数（默认 15）",
    )
    parser.add_argument(
        "--sources",
        nargs="*",
        default=None,
        help="指定只跑某些 source_id（例如 --sources L2_GD_MZT_QHDM L2_YN_MZT_XZQH）",
    )
    parser.add_argument(
        "--all-sources",
        action="store_true",
        help="忽略 enabled 开关，全量跑所有轨道 A 信源（用于全量压测）",
    )
    parser.add_argument(
        "--no-wait",
        action="store_true",
        help="联调测试时关闭 3~8s 礼貌间隔（生产严禁开启）",
    )
    parser.add_argument(
        "--send-digest",
        action="store_true",
        help="巡检完成后生成并推送每日早报（未配 NOTIFY_WEBHOOK_URL 时自动控制台预览）",
    )
    args = parser.parse_args()

    cfg = get_settings()
    logger.add(
        cfg.logs_abs_dir / "crawler_health.log",
        rotation="10 MB",
        retention="30 days",
        encoding="utf-8",
        level=cfg.log_level,
    )

    runner = PipelineRunner()
    summary = runner.run_scheduled_crawl(
        enabled_only=not args.all_sources,
        source_ids=args.sources,
        max_items_per_source=args.max_items,
        polite_wait=not args.no_wait,
    )
    print(json.dumps(summary, ensure_ascii=False, indent=2))

    if args.send_digest:
        md, _ = build_daily_digest_markdown()
        send_webhook_markdown(md)


if __name__ == "__main__":
    main()

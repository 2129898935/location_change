"""企业微信 / 飞书群卡片推送模块：支持每日早报汇总与信源连续失败运维告警。"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Optional

import httpx
from loguru import logger

from src.models import EventStatus
from src.settings import get_settings
from src.storage import MonitorRepository, get_session


def build_daily_digest_markdown(
    *,
    hours: int = 24,
    dashboard_url: str = "http://localhost:8501",
) -> tuple[str, dict]:
    """生成每日早报 Markdown（默认汇总近 24 小时新发现事件 + 信源健康告警）。"""
    cutoff = datetime.now(timezone.utc) - timedelta(hours=hours)
    with get_session() as session:
        repo = MonitorRepository(session)
        all_events = repo.list_events(limit=200)
        all_sources = repo.list_sources()

    recent_events = []
    for ev in all_events:
        created = ev.created_at
        if created.tzinfo is None:
            created = created.replace(tzinfo=timezone.utc)
        if created >= cutoff and ev.status != EventStatus.REJECTED.value:
            recent_events.append(ev)

    failed_sources = [s for s in all_sources if s.consecutive_fail_cnt >= 3]
    today_str = datetime.now().strftime("%Y-%m-%d")

    lines = [
        f"## 行政区划变更监控早报（{today_str}）",
        f"- 近 {hours} 小时新捕获事件：**{len(recent_events)}** 条",
        f"- 监控信源总数：**{len(all_sources)}** 个（连续失败≥3次告警：**{len(failed_sources)}** 个）",
    ]

    if recent_events:
        lines.append("\n### 最新变更摘要")
        for idx, ev in enumerate(recent_events[:10], start=1):
            city = f"{ev.province or ''}{ev.city or ''}{ev.county or ''}" or "全国"
            stage_tag = "正式批复" if ev.document_stage == "FORMAL_APPROVAL" else "前期预警"
            link_part = f" [查看原文]({ev.source_url})" if ev.source_url.startswith("http") else ""
            lines.append(f"{idx}. **[{stage_tag}] {city}**（{ev.publish_date or '近期'}）：{ev.change_summary[:90]}{link_part}")
    else:
        lines.append("\n> 近 24 小时暂无新增行政区划变更批复。")

    if failed_sources:
        lines.append("\n### ⚠️ 信源异常告警（连续失败 ≥ 3 次）")
        for s in failed_sources[:8]:
            lines.append(f"- `{s.source_id}`（{s.province}-{s.name}）：连败 {s.consecutive_fail_cnt} 次，原因：{(s.last_error or '')[:60]}")

    lines.append(f"\n> 审核与 CSV/Excel 导出台：{dashboard_url}")
    md = "\n".join(lines)
    meta = {
        "recent_events": len(recent_events),
        "total_sources": len(all_sources),
        "failed_sources": len(failed_sources),
    }
    return md, meta


def send_webhook_markdown(
    markdown_text: str,
    webhook_url: Optional[str] = None,
    dry_run: bool = False,
) -> bool:
    """自动识别企业微信 / 飞书 Webhook 格式发送 Markdown 消息。"""
    cfg = get_settings()
    url = (webhook_url or cfg.notify_webhook_url or "").strip()

    if dry_run or not url:
        logger.info("Webhook 未配置或开启了 dry_run，改为控制台预览早报内容：\n" + markdown_text)
        return True

    if "feishu.cn" in url or "larksuite.com" in url:
        payload = {
            "msg_type": "interactive",
            "card": {
                "header": {"title": {"tag": "plain_text", "content": "行政区划变更监控早报"}},
                "elements": [{"tag": "markdown", "content": markdown_text}],
            },
        }
    else:
        # 默认企业微信 Markdown 格式
        payload = {
            "msg_type": "markdown",
            "msgtype": "markdown",
            "markdown": {"content": markdown_text},
        }

    try:
        resp = httpx.post(url, json=payload, timeout=10.0)
        resp.raise_for_status()
        logger.info(f"群早报推送成功 (HTTP {resp.status_code})")
        return True
    except Exception as exc:
        logger.error(f"群早报推送失败: {exc}")
        return False

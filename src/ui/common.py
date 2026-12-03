"""多页 Streamlit 应用共享常量、高亮工具、ECharts 渲染器与实时采集辅助函数。"""

from __future__ import annotations

import concurrent.futures
import re
import time
from datetime import datetime
from pathlib import Path
from typing import Optional

import pandas as pd
import streamlit as st

from src.crawler.fetcher import DEFAULT_HEADERS, PoliteCrawler
from src.crawler.loader import load_sources
from src.models import ChangeType, DocumentStage, EventStatus, SourceConfig, TrustLevel
from src.pipeline import PipelineRunner
from src.storage import MonitorRepository, get_session

PROVINCES_31 = [
    "北京市", "天津市", "河北省", "山西省", "内蒙古自治区",
    "辽宁省", "吉林省", "黑龙江省", "上海市", "江苏省",
    "浙江省", "安徽省", "福建省", "江西省", "山东省",
    "河南省", "湖北省", "湖南省", "广东省", "广西壮族自治区",
    "海南省", "重庆市", "四川省", "贵州省", "云南省",
    "西藏自治区", "陕西省", "甘肃省", "青海省", "宁夏回族自治区",
    "新疆维吾尔自治区",
]

CHANGE_TYPE_LABELS: dict[str, str] = {
    ChangeType.COUNTY_TO_DISTRICT.value: "撤县设区",
    ChangeType.COUNTY_TO_CITY.value: "撤县设市",
    ChangeType.TOWNSHIP_TO_TOWN.value: "撤乡设镇",
    ChangeType.TOWN_TO_SUBDISTRICT.value: "撤镇/乡设街道",
    ChangeType.SPLIT_SUBDISTRICT.value: "析置（一拆多）",
    ChangeType.MERGE_TOWNSHIP.value: "合并（多合一）",
    ChangeType.REASSIGN_JURISDICTION.value: "划转隶属关系",
    ChangeType.RENAME.value: "整体更名",
    ChangeType.SEAT_RELOCATION.value: "政府驻地迁移",
    ChangeType.OTHER.value: "其他",
}

STATUS_LABELS: dict[str, tuple[str, str]] = {
    EventStatus.PENDING_REVIEW.value: ("待审核", "orange"),
    EventStatus.PENDING_HOLD.value: ("已挂起", "violet"),
    EventStatus.PRE_WARNING.value: ("前期预警", "blue"),
    EventStatus.APPROVED.value: ("已通过", "green"),
    EventStatus.REJECTED.value: ("已驳回", "red"),
    EventStatus.EXPORTED.value: ("已导出", "gray"),
    EventStatus.SUPERSEDED.value: ("已合并/替代", "gray"),
}

STAGE_LABELS: dict[str, str] = {
    DocumentStage.FORMAL_APPROVAL.value: "正式批复",
    DocumentStage.PRE_WARNING.value: "前期预警",
    DocumentStage.IRRELEVANT.value: "无关归档",
}

TRUST_LABELS: dict[str, tuple[str, str]] = {
    TrustLevel.AUTHORITATIVE_NATIONAL.value: ("0级·国家基准", "green"),
    TrustLevel.AUTHORITATIVE_PROVINCIAL.value: ("1级·省级权威", "blue"),
    TrustLevel.AUTHORITATIVE_MUNICIPAL.value: ("2级·市级权威", "violet"),
    TrustLevel.AUTHORITATIVE_COUNTY.value: ("3级·区县官方", "orange"),
    TrustLevel.AUTHORITATIVE_TOWNSHIP.value: ("4级·乡镇街道", "orange"),
    TrustLevel.MEDIA_CLUE.value: ("媒体线索", "gray"),
}

REJECT_REASONS = [
    "非正式批复（征求意见/建议）",
    "道路/小区/公园更名噪音",
    "学区/网格/功能区非行政区划",
    "重复事件",
    "OCR/正文解析严重残缺",
    "其他原因",
]


def highlight_evidence_md(full_text: str, quote: Optional[str]) -> str:
    if not full_text:
        return "（暂无正文快照）"
    safe = full_text.replace("[", "［").replace("]", "］")
    if quote and len(quote.strip()) >= 6:
        q_safe = quote.strip().replace("[", "［").replace("]", "］")
        if q_safe in safe:
            safe = safe.replace(q_safe, f":orange-background[**{q_safe}**]", 1)
    return safe


def events_to_csv_bytes(events) -> bytes:
    rows = []
    for ev in events:
        city_label = "".join(p for p in [ev.province or "", ev.city or ""] if p) or (ev.county or "")
        rows.append(
            {
                "日期": ev.publish_date or "",
                "城市": city_label,
                "变更摘要": ev.change_summary or "",
                "网址": ev.source_url or "",
                "公告阶段": STAGE_LABELS.get(ev.document_stage, ev.document_stage),
                "变更类型": CHANGE_TYPE_LABELS.get(ev.change_type, ev.change_type),
                "是否涉边界切分": "是" if ev.involves_boundary_split else "否",
                "发文字号": ev.document_number or "",
            }
        )
    return pd.DataFrame(rows).to_csv(index=False).encode("utf-8-sig")


def render_echarts_bar(
    labels: list[str],
    values: list[int],
    series_name: str,
    alt_text: str,
    horizontal: Optional[bool] = None,
) -> None:
    if not labels or not values:
        st.info("暂无统计数据。")
        return
    use_h = horizontal if horizontal is not None else (len(labels) > 6)
    if use_h:
        pairs = sorted(zip(labels, values), key=lambda x: x[1])
        y_labels = [p[0] for p in pairs]
        x_vals = [int(p[1]) for p in pairs]
        option = {
            "tooltip": {"trigger": "axis", "axisPointer": {"type": "shadow"}},
            "grid": {"left": 12, "right": 42, "top": 12, "bottom": 20, "containLabel": True},
            "xAxis": {"type": "value", "minInterval": 1},
            "yAxis": {
                "type": "category",
                "data": y_labels,
                "axisLabel": {"interval": 0},
                "axisTick": {"alignWithLabel": True},
            },
            "series": [
                {
                    "type": "bar",
                    "name": series_name,
                    "data": x_vals,
                    "barMaxWidth": 22,
                    "label": {"show": True, "position": "right"},
                }
            ],
        }
        chart_h = max(280, 54 + 28 * len(y_labels))
    else:
        option = {
            "tooltip": {"trigger": "axis", "axisPointer": {"type": "shadow"}},
            "grid": {"left": 36, "right": 20, "top": 30, "bottom": 32, "containLabel": True},
            "xAxis": {
                "type": "category",
                "data": list(labels),
                "axisLabel": {"rotate": 0, "interval": 0},
                "axisTick": {"alignWithLabel": True},
            },
            "yAxis": {"type": "value", "minInterval": 1, "name": series_name},
            "series": [
                {
                    "type": "bar",
                    "name": series_name,
                    "data": [int(v) for v in values],
                    "barMaxWidth": 44,
                    "label": {"show": True, "position": "top"},
                }
            ],
        }
        chart_h = 280
    st.echarts_chart(option, height=chart_h, alt=alt_text)


def test_single_source_live(sc: SourceConfig, timeout_sec: float = 10.0) -> dict:
    t0 = time.perf_counter()
    try:
        with PoliteCrawler(timeout_sec=timeout_sec) as crawler:
            items = crawler.fetch_list(sc, max_items=8)
        ms = int((time.perf_counter() - t0) * 1000)
        return {
            "ok": True,
            "count": len(items),
            "ms": ms,
            "samples": [it.title[:45] for it in items[:5]],
            "error": "",
        }
    except Exception as exc:
        ms = int((time.perf_counter() - t0) * 1000)
        return {
            "ok": False,
            "count": 0,
            "ms": ms,
            "samples": [],
            "error": str(exc).splitlines()[0][:140],
        }


def run_web_crawl_with_progress(
    levels: list[str],
    provinces: list[str],
    max_items: int = 8,
    within_days: int = 30,
    polite_wait: bool = False,
) -> dict:
    all_enabled = [s for s in load_sources(enabled_only=True) if s.pipeline_track == "UNSTRUCTURED_NOTICE"]
    prov_clean = [p for p in provinces if p != "全国"]
    targets = [
        s
        for s in all_enabled
        if (not levels or s.level in levels) and (not prov_clean or s.province in prov_clean)
    ]
    if not targets:
        scope_text = "、".join(prov_clean) if prov_clean else "全部"
        return {
            "sources_total": 0,
            "sources_ok": 0,
            "docs_fetched": 0,
            "docs_filtered": 0,
            "events_created": 0,
            "site_logs": [],
            "elapsed_sec": 0.0,
            "empty_reason": f"所选范围（{scope_text}）暂无已启用的官方信源，请前往「配置与评测 → 信源管理」启用或录入信源。",
        }

    runner = PipelineRunner()
    t_all = time.perf_counter()
    totals: dict = {
        "sources_total": len(targets),
        "sources_ok": 0,
        "docs_listed": 0,
        "docs_fetched": 0,
        "docs_skipped_dup": 0,
        "docs_filtered": 0,
        "events_created": 0,
        "site_logs": [],
        "elapsed_sec": 0.0,
        "empty_reason": "",
    }

    with st.status(
        f"正在联网采集 {len(targets)} 个官方信源（限定近 {within_days} 天内 · 浏览器实例复用加速）...",
        expanded=True,
    ) as status_box:
        prog = st.progress(0.0, text=f"准备巡检 {len(targets)} 个官方信源...")
        summary_line = st.empty()

        try:
            # 全国全量巡检时，先补跑一次 L1 中国政府网精准检索（仅耗时 1~2 秒）
            if not prov_clean:
                t_gov = time.perf_counter()
                try:
                    gov_res = runner.run_targeted_gov_search(
                        query="行政区划",
                        max_results=6,
                        within_days=within_days,
                    )
                    dt_gov = time.perf_counter() - t_gov
                    gov_hits = int(gov_res.get("hits", 0))
                    gov_created = int(gov_res.get("created", 0))
                    gov_dup = int(gov_res.get("skipped_dup", 0))
                    totals["docs_listed"] += gov_hits
                    totals["docs_skipped_dup"] += gov_dup
                    totals["events_created"] += gov_created
                    gov_line = (
                        f"🔍 [L1 精准补漏] 中国政府网检索「行政区划」：命中近 {within_days} 天 {gov_hits} 篇"
                        f"（新入审 {gov_created} 条，去重 {gov_dup} 篇，{dt_gov:.1f}s）"
                    )
                    totals["site_logs"].append(gov_line)
                    st.markdown(gov_line)
                except Exception as exc:
                    warn_line = f"⚠️ [L1 精准补漏] 中国政府网检索异常：{str(exc)[:80]}"
                    totals["site_logs"].append(warn_line)
                    st.markdown(warn_line)

            for idx, sc in enumerate(targets, start=1):
                t_one = time.perf_counter()
                prog.progress(
                    (idx - 1) / len(targets),
                    text=f"正在采集 ({idx}/{len(targets)})：{sc.province} · {sc.name}（{sc.fetch_mode}）",
                )
                res = runner.run_scheduled_crawl(
                    enabled_only=False,
                    source_ids=[sc.source_id],
                    max_items_per_source=max_items,
                    within_days=within_days,
                    polite_wait=polite_wait,
                    keep_browser_open=True,
                )
                dt_one = time.perf_counter() - t_one
                ok = int(res.get("sources_ok", 0))
                listed = int(res.get("docs_listed", 0))
                fetched = int(res.get("docs_fetched", 0))
                dup = int(res.get("docs_skipped_dup", 0))
                filtered = int(res.get("docs_filtered", 0))
                created = int(res.get("events_created", 0))

                totals["sources_ok"] += ok
                totals["docs_listed"] += listed
                totals["docs_fetched"] += fetched
                totals["docs_skipped_dup"] += dup
                totals["docs_filtered"] += filtered
                totals["events_created"] += created

                if ok > 0:
                    if created > 0:
                        line = (
                            f"✅ [{idx}/{len(targets)}] **{sc.province} · {sc.name}**："
                            f"扫描列表 {listed} 篇（深抓正文 {fetched} 篇，过滤无关/超期 {filtered} 篇，重复 {dup} 篇）→ **新发现 {created} 条变更**（{dt_one:.1f}s）"
                        )
                    else:
                        line = (
                            f"✓ [{idx}/{len(targets)}] {sc.province} · {sc.name}："
                            f"扫描列表 {listed} 篇（深抓正文 {fetched} 篇，过滤无关/超期 {filtered} 篇，重复 {dup} 篇），无新变更（{dt_one:.1f}s）"
                        )
                else:
                    line = f"⚠️ [{idx}/{len(targets)}] {sc.province} · {sc.name}：连接超时或页面结构无有效链接（{dt_one:.1f}s）"

                totals["site_logs"].append(line)
                st.markdown(line)
                summary_line.caption(
                    f"累计进度 {idx}/{len(targets)} ｜ 连通 {totals['sources_ok']} 站 ｜ 扫描列表 {totals['docs_listed']} 篇 ｜ "
                    f"深抓正文 {totals['docs_fetched']} 篇 ｜ 过滤 {totals['docs_filtered']} 篇 ｜ 去重 {totals['docs_skipped_dup']} 篇 ｜ 新入审 {totals['events_created']} 条"
                )
        finally:
            runner.close()

        totals["elapsed_sec"] = round(time.perf_counter() - t_all, 1)
        prog.progress(1.0, text=f"联网采集结束（总耗时 {totals['elapsed_sec']}s）")
        if totals["events_created"] > 0:
            status_box.update(
                label=f"采集完成：新发现 {totals['events_created']} 条行政区划变更（耗时 {totals['elapsed_sec']}s）",
                state="complete",
                expanded=False,
            )
        else:
            status_box.update(
                label=f"采集完成：未发现新的行政区划变更（耗时 {totals['elapsed_sec']}s）",
                state="complete",
                expanded=False,
            )

    st.session_state["last_crawl_time"] = datetime.now().strftime("%Y-%m-%d %H:%M")
    return totals


def run_web_health_check_all() -> tuple[int, int, int]:
    sources = [s for s in load_sources(enabled_only=False) if s.pipeline_track == "UNSTRUCTURED_NOTICE"]
    httpx_srcs = [s for s in sources if s.fetch_mode != "playwright"]
    pw_srcs = [s for s in sources if s.fetch_mode == "playwright"]

    prog = st.progress(0.0, text=f"并发检测 {len(httpx_srcs)} 个 httpx 信源...")
    results: list[tuple] = []

    def _one_httpx(sc):
        try:
            items = PoliteCrawler(timeout_sec=8.0).fetch_list(sc, max_items=5)
            return sc, True, len(items), ""
        except Exception as exc:
            return sc, False, 0, str(exc)[:100]

    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as ex:
        for res in ex.map(_one_httpx, httpx_srcs):
            results.append(res)

    prog.progress(len(httpx_srcs) / max(1, len(sources)), text=f"检测 {len(pw_srcs)} 个 Playwright 信源...")
    try:
        from bs4 import BeautifulSoup
        from playwright.sync_api import sync_playwright

        with sync_playwright() as p:
            browser = None
            for channel in ("msedge", "chrome", None):
                try:
                    browser = p.chromium.launch(headless=True, **({"channel": channel} if channel else {}))
                    break
                except Exception:
                    continue
            if browser:
                context = browser.new_context(user_agent=DEFAULT_HEADERS["User-Agent"], ignore_https_errors=True)
                for i, sc in enumerate(pw_srcs, start=1):
                    prog.progress(
                        (len(httpx_srcs) + i) / max(1, len(sources)),
                        text=f"Playwright 测活 ({i}/{len(pw_srcs)})：{sc.province} - {sc.name}",
                    )
                    page = context.new_page()
                    page.route("**/*.{png,jpg,jpeg,gif,webp,mp4,woff,woff2,css}", lambda r: r.abort())
                    try:
                        page.goto(sc.list_url, wait_until="domcontentloaded", timeout=8000)
                        page.wait_for_timeout(700)
                        soup = BeautifulSoup(page.content(), "lxml")
                        anchors = soup.select(sc.list_selector) if sc.list_selector else soup.find_all("a", href=True)
                        cnt = sum(
                            1
                            for a in anchors
                            if a.get("href")
                            and not a["href"].startswith(("javascript:", "#"))
                            and len(a.get_text(strip=True)) >= 6
                            and "{" not in a.get_text(strip=True)
                        )
                        results.append((sc, True, cnt, ""))
                    except Exception as exc:
                        results.append((sc, False, 0, str(exc).splitlines()[0][:100]))
                    finally:
                        page.close()
                browser.close()
    except Exception as exc:
        st.warning(f"Playwright 测活异常：{exc}")

    with get_session() as s:
        repo = MonitorRepository(s)
        for sc, ok, cnt, err in results:
            repo.sync_source(sc)
            repo.record_source_run(sc.source_id, success=ok, fetched_count=cnt, error_msg=err or None)

    prog.progress(1.0, text="全量信源测活完成！")
    green = sum(1 for _, ok, cnt, _ in results if ok and cnt > 0)
    empty = sum(1 for _, ok, cnt, _ in results if ok and cnt == 0)
    failed = sum(1 for _, ok, _, _ in results if not ok)
    return green, empty, failed

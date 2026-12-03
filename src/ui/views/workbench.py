"""页面一：变更检索与审核台（95% 日常操作一页闭环：上 22%队列+78%宽屏原文 ｜ 下 100%全宽Diff与审核）。"""

from __future__ import annotations

import json
from datetime import date, datetime, timedelta
from pathlib import Path

import pandas as pd
import streamlit as st

from src.crawler.hierarchical_search import (
    ADMIN_LEVEL_LABELS,
    CORROBORATION_LABELS,
    REGION_TREE,
    FourLevelQuery,
    quick_match_regions,
)
from src.extractor.rule_filter import append_negative_keyword
from src.models import DocumentStage, EntityActionType, EventStatus
from src.pipeline import PipelineRunner
from src.settings import get_settings
from src.storage import MonitorRepository, OptimisticLockError, get_session
from src.ui.common import (
    CHANGE_TYPE_LABELS,
    PROVINCES_31,
    REJECT_REASONS,
    STAGE_LABELS,
    STATUS_LABELS,
    TRUST_LABELS,
    events_to_csv_bytes,
    highlight_evidence_md,
    run_web_crawl_with_progress,
)
from src.validator.exporter import export_alias_rules_contract, export_dual_sheet_excel
from src.validator.verifier import EventVerifier

PAGE_SIZE = 5  # 区块 3 分页硬约束：每页严格最多展示 5 条


@st.dialog("一键导出生产变更单", width="medium")
def _open_export_dialog(approved_events: list, reviewer_name: str) -> None:
    cfg = get_settings()
    st.caption(f"当前已审核通过待导出事件共 **{len(approved_events)}** 条，请选择分流与格式：")

    split_mode = st.segmented_control(
        "作业分流",
        options=["全部已通过", "仅纯属性更新单", "仅涉GIS改图单"],
        default="全部已通过",
        key="dlg_exp_split",
    ) or "全部已通过"

    fmt_mode = st.segmented_control(
        "导出格式",
        options=["生产端标准模板 (.xlsx)", "精简明细 (.csv)"],
        default="生产端标准模板 (.xlsx)",
        key="dlg_exp_fmt",
    ) or "生产端标准模板 (.xlsx)"

    sync_alias = st.checkbox("同步导出课题二「旧名→新名」映射 JSON", value=True, key="dlg_exp_alias")

    target_events = []
    for e in approved_events:
        if split_mode == "仅纯属性更新单" and e.involves_boundary_split:
            continue
        if split_mode == "仅涉GIS改图单" and not e.involves_boundary_split:
            continue
        target_events.append(e)

    st.info(f"本次将导出 **{len(target_events)}** 条记录。")

    if st.button(
        f"确认导出 ({len(target_events)} 条)",
        type="primary",
        icon=":material/download:",
        disabled=len(target_events) == 0,
        width="stretch",
    ):
        with get_session() as s:
            repo = MonitorRepository(s)
            doc_map = {e.doc_id: repo.get_raw_document(e.doc_id) for e in target_events}
            if fmt_mode.endswith("(.xlsx)"):
                out_path, batch_id = export_dual_sheet_excel(target_events, doc_map)
            else:
                day_str = datetime.now().strftime("%Y%m%d")
                v = 1
                while (cfg.exports_abs_dir / f"admin_change_order_{day_str}_v{v}.csv").exists():
                    v += 1
                out_path = cfg.exports_abs_dir / f"admin_change_order_{day_str}_v{v}.csv"
                out_path.write_bytes(events_to_csv_bytes(target_events))
                batch_id = f"BATCH-{day_str}-V{v}"

            json_path = export_alias_rules_contract(target_events) if sync_alias else None
            repo.mark_events_exported([e.event_id for e in target_events], batch_id, actor=reviewer_name)
            repo.create_export_batch(
                batch_id=batch_id,
                file_name=out_path.name,
                file_path=str(out_path),
                contract_json_path=str(json_path) if json_path else None,
                events=target_events,
                operator=reviewer_name,
            )

        st.session_state["last_dl_file"] = str(out_path)
        st.session_state["last_dl_json"] = str(json_path) if json_path else None
        st.success(f"导出成功！批次 `{batch_id}`")

    if st.session_state.get("last_dl_file") and Path(st.session_state["last_dl_file"]).exists():
        pf = Path(st.session_state["last_dl_file"])
        st.download_button("立即下载变更单", data=pf.read_bytes(), file_name=pf.name, type="primary", width="stretch")
    if st.session_state.get("last_dl_json") and Path(st.session_state["last_dl_json"]).exists():
        pj = Path(st.session_state["last_dl_json"])
        st.download_button("下载课题二映射 JSON", data=pj.read_bytes(), file_name=pj.name, width="stretch")


@st.dialog("历史导出批次（近 15 次）", width="large")
def _open_history_dialog(reviewer_name: str) -> None:
    with get_session() as s:
        batches = MonitorRepository(s).list_export_batches(limit=15)
    if not batches:
        st.info("暂无历史导出批次。")
        return
    for b in batches:
        with st.container(border=True):
            c1, c2, c3, c4 = st.columns([2.5, 1.1, 1.1, 1.1], vertical_alignment="center")
            with c1:
                st.markdown(f"**{b.file_name}** (`{b.batch_id}`)")
                st.caption(
                    f"共 {b.total_count} 条（纯属性 {b.attr_only_count} / GIS {b.gis_boundary_count}）｜ "
                    f"{b.created_at.strftime('%Y-%m-%d %H:%M')} ｜ 状态：{b.status}"
                )
            with c2:
                if Path(b.file_path).exists():
                    st.download_button(
                        "重新下载",
                        data=Path(b.file_path).read_bytes(),
                        file_name=b.file_name,
                        key=f"h_dl_{b.batch_id}",
                        width="stretch",
                    )
            with c3:
                if b.contract_json_path and Path(b.contract_json_path).exists():
                    pj = Path(b.contract_json_path)
                    st.download_button(
                        "课题二JSON",
                        data=pj.read_bytes(),
                        file_name=pj.name,
                        key=f"h_js_{b.batch_id}",
                        width="stretch",
                    )
            with c4:
                if b.status == "EXPORTED":
                    if st.button("撤销批次", key=f"h_rv_{b.batch_id}", icon=":material/undo:", width="stretch"):
                        with get_session() as s:
                            n = MonitorRepository(s).revoke_export_batch(b.batch_id, actor=reviewer_name)
                        st.warning(f"已撤销批次，{n} 条退回待导出。")
                        st.rerun()
                else:
                    st.badge("已撤销", color="gray")


@st.dialog("历史四级检索台账", width="large")
def _show_search_history_dialog() -> None:
    with get_session() as s:
        tasks = MonitorRepository(s).list_search_tasks(limit=25)
    if not tasks:
        st.info("暂无持久化检索记录。发起一次「联网实时采集」后将自动记录在此。")
        return
    rows = []
    for t in tasks:
        scope = json.loads(t.region_scope_json or "{}")
        funnel = json.loads(t.funnel_stats_json or "{}")
        scope_txt = " · ".join(
            p for p in (scope.get("province"), scope.get("city"), scope.get("county"), scope.get("town")) if p
        ) or "全国"
        rows.append(
            {
                "任务号": t.task_id,
                "时间": t.created_at.strftime("%m-%d %H:%M"),
                "模式": "4级钻取" if t.trigger_mode == "EVENT_DRILLDOWN" else "手动采集",
                "四级范围": scope_txt,
                "连通站点": f"{funnel.get('sources_ok', 0)}/{funnel.get('sources_total', 0)}",
                "扫描/深抓/过滤": f"{funnel.get('docs_listed', 0)}/{funnel.get('docs_fetched', 0)}/{funnel.get('docs_filtered', 0)}",
                "新增/归并": f"{funnel.get('events_created', 0)}/{funnel.get('events_merged', 0)}",
                "耗时(s)": t.elapsed_sec,
            }
        )
    st.dataframe(
        pd.DataFrame(rows),
        width="stretch",
        hide_index=True,
        alt="历史四级检索任务持久化台账表",
    )
    latest = tasks[0]
    logs = json.loads(latest.site_logs_json or "[]")
    if logs:
        with st.expander(f"查看最近一次（{latest.task_id}）逐站明细", expanded=False):
            for ln in logs:
                st.markdown(ln)


def render_workbench() -> None:
    cfg = get_settings()
    reviewer_name = st.session_state.get("reviewer_name", "reviewer")

    with get_session() as _s:
        _repo = MonitorRepository(_s)
        all_events = _repo.list_events(limit=500)
        all_sources = [x for x in _repo.list_sources() if x.source_id != "MANUAL_UPLOAD"]

    pending_cnt = sum(1 for e in all_events if e.status == EventStatus.PENDING_REVIEW.value)
    approved_list = [e for e in all_events if e.status == EventStatus.APPROVED.value]
    healthy_src_cnt = sum(1 for s in all_sources if s.last_fetched_count > 0 and s.consecutive_fail_cnt == 0)
    alert_src_cnt = sum(1 for s in all_sources if s.consecutive_fail_cnt >= 3)

    # ==================== 区块 1：顶部轻状态与一键导出栏（单行紧凑） ====================
    h1, h2, h3 = st.columns([2.1, 2.0, 2.1], vertical_alignment="center")
    with h1:
        with st.container(horizontal=True, vertical_alignment="center"):
            st.markdown("### 行政区划变更监控台")
            st.badge(cfg.llm_model, color="blue")
    with h2:
        with st.container(horizontal=True, vertical_alignment="center"):
            st.badge(f"待审 {pending_cnt}", color="orange" if pending_cnt > 0 else "gray")
            st.badge(f"待导出 {len(approved_list)}", color="green" if approved_list else "gray")
            if alert_src_cnt > 0:
                if st.button(f"信源 {healthy_src_cnt}/{len(all_sources)} 告警", icon=":material/warning:", type="secondary"):
                    st.session_state["top_page"] = "admin"
                    st.session_state["admin_tab"] = "sources"
                    st.rerun()
            else:
                st.badge(f"信源 {healthy_src_cnt}/{len(all_sources)}", color="green")
    with h3:
        b_exp, b_hist, b_cfg = st.columns([1.4, 0.9, 1.1])
        if b_exp.button("一键导出变更单", type="primary", icon=":material/download:", width="stretch"):
            st.session_state.pop("last_dl_file", None)
            st.session_state.pop("last_dl_json", None)
            _open_export_dialog(approved_list, reviewer_name)
        if b_hist.button("历史导出", icon=":material/history:", width="stretch"):
            _open_history_dialog(reviewer_name)
        if b_cfg.button("配置与评测", icon=":material/settings:", width="stretch"):
            st.session_state["top_page"] = "admin"
            st.rerun()

    # ==================== 区块 2：一键检索与采集命令栏（保持单行 6 列极简布局） ====================
    # 四级地域穿透状态（默认全国，0 额外占高）
    r_prov = st.session_state.get("wb_r_prov", "全国")
    r_city = st.session_state.get("wb_r_city", "")
    r_county = st.session_state.get("wb_r_county", "")
    r_town = st.session_state.get("wb_r_town", "")
    r_levels = st.session_state.get("wb_r_levels", [1, 2, 3, 4])

    scope_parts = [p for p in (r_prov, r_city, r_county, r_town) if p and p != "全国"]
    scope_btn_label = "📍 " + ("·".join(p.replace("省", "").replace("市", "").replace("自治区", "") for p in scope_parts) if scope_parts else "全国范围")

    with st.container(border=True):
        c_mode, c_prov, c_stage, c_time, c_kw, c_go = st.columns(
            [1.35, 1.55, 1.25, 0.95, 1.65, 1.15],
            vertical_alignment="bottom",
        )
        exec_mode = c_mode.segmented_control(
            "执行模式",
            options=["查本地库", "联网实时采集"],
            default="查本地库",
            key="wb_exec_mode",
        ) or "查本地库"

        with c_prov:
            st.caption("目标地域")
            with st.popover(scope_btn_label, width="stretch"):
                # 极简四级级联（省 → 市 → 区县 → 乡镇/街道，任意级均支持手输）
                rc1, rc2 = st.columns(2)
                prov_opts = ["全国"] + PROVINCES_31
                new_prov = rc1.selectbox(
                    "省",
                    options=prov_opts,
                    index=prov_opts.index(r_prov) if r_prov in prov_opts else 0,
                    key="wb_sel_prov",
                )
                city_dict = REGION_TREE.get(new_prov, {})
                city_opts = ["全部"] + list(city_dict.keys())
                if r_city and r_city not in city_opts:
                    city_opts.append(r_city)
                new_city_raw = rc2.selectbox(
                    "市",
                    options=city_opts,
                    index=city_opts.index(r_city) if r_city in city_opts else 0,
                    accept_new_options=True,
                    disabled=(new_prov == "全国"),
                    key="wb_sel_city",
                )
                new_city = "" if (not new_city_raw or new_city_raw == "全部" or new_prov == "全国") else str(new_city_raw).strip()

                rc3, rc4 = st.columns(2)
                county_dict = city_dict.get(new_city, {})
                county_opts = ["全部"] + list(county_dict.keys())
                if r_county and r_county not in county_opts:
                    county_opts.append(r_county)
                new_county_raw = rc3.selectbox(
                    "区/县",
                    options=county_opts,
                    index=county_opts.index(r_county) if r_county in county_opts else 0,
                    accept_new_options=True,
                    disabled=(not new_city),
                    key="wb_sel_county",
                )
                new_county = "" if (not new_county_raw or new_county_raw == "全部" or not new_city) else str(new_county_raw).strip()

                town_list = county_dict.get(new_county, [])
                town_opts = ["全部"] + list(town_list)
                if r_town and r_town not in town_opts:
                    town_opts.append(r_town)
                new_town_raw = rc4.selectbox(
                    "乡镇/街道",
                    options=town_opts,
                    index=town_opts.index(r_town) if r_town in town_opts else 0,
                    accept_new_options=True,
                    disabled=(not new_county),
                    key="wb_sel_town",
                )
                new_town = "" if (not new_town_raw or new_town_raw == "全部" or not new_county) else str(new_town_raw).strip()

                pb1, pb2, pb3 = st.columns([1.2, 1.0, 1.0])
                if pb1.button("确定", type="primary", width="stretch", key="wb_apply_region"):
                    st.session_state["wb_r_prov"] = new_prov
                    st.session_state["wb_r_city"] = new_city
                    st.session_state["wb_r_county"] = new_county
                    st.session_state["wb_r_town"] = new_town
                    st.session_state["wb_r_levels"] = [0, 1, 2, 3, 4] if new_prov == "全国" else [1, 2, 3, 4]
                    st.rerun()
                if pb2.button("重置", width="stretch", key="wb_qp_all"):
                    st.session_state.update(
                        {"wb_r_prov": "全国", "wb_r_city": "", "wb_r_county": "", "wb_r_town": "", "wb_r_levels": [0, 1, 2, 3, 4]}
                    )
                    st.rerun()
                if pb3.button("历史", icon=":material/history:", width="stretch", key="wb_open_search_hist"):
                    _show_search_history_dialog()

        sel_provs = [] if r_prov == "全国" else [r_prov]
        sel_stage_opt = c_stage.selectbox(
            "公告阶段",
            options=["仅正式批复", "正式批复 + 前期预警", "全部（含媒体线索）", "含已过滤噪音"],
            index=0,
            key="wb_stage_opt",
        )
        sel_time_opt = c_time.selectbox(
            "时间范围",
            options=["近 7 天", "近 30 天", "本季度", "全部时间"],
            index=1,
            key="wb_time_opt",
        )
        kw_query = c_kw.text_input(
            "关键词搜索",
            placeholder="搜区县/乡镇名、撤镇设街、文号…",
            key="wb_kw",
        )
        btn_label = "搜索" if exec_mode == "查本地库" else "一键采集并抽取"
        btn_icon = ":material/search:" if exec_mode == "查本地库" else ":material/rocket_launch:"
        trigger_clicked = c_go.button(btn_label, type="primary", icon=btn_icon, width="stretch")

        if trigger_clicked and exec_mode == "联网实时采集":
            days_map = {"近 7 天": 7, "近 30 天": 30, "本季度": 90, "全部时间": 30}
            within_d = days_map.get(sel_time_opt, 30)
            now_hm = datetime.now().strftime("%H:%M:%S")
            fl_query = FourLevelQuery(
                province=None if r_prov == "全国" else r_prov,
                city=r_city or None,
                county=r_county or None,
                town=r_town or None,
                keywords=kw_query.strip(),
                admin_levels=list(r_levels or [1, 2, 3, 4]),
                within_days=within_d,
                max_items_per_source=6,
            )

            with st.status(
                f"正在四级穿透联网采集（{fl_query.scope_label()} · 近 {within_d} 天内）...",
                expanded=True,
            ) as status_box:
                prog_bar = st.progress(0.0, text="正在路由对应层级官方信源...")

                def _on_step(done_i: int, total_i: int, line_md: str) -> None:
                    prog_bar.progress(min(1.0, done_i / max(1, total_i)), text=f"进度 {done_i}/{total_i} ...")
                    st.markdown(line_md)

                res_crawl = PipelineRunner().run_four_level_search(
                    fl_query,
                    trigger_mode="MANUAL_WEB",
                    progress_cb=_on_step,
                )
                prog_bar.progress(1.0, text=f"采集结束（耗时 {res_crawl.get('elapsed_sec', 0)}s）")
                status_box.update(
                    label=f"四级采集完成（任务 {res_crawl.get('task_id', '')} · 耗时 {res_crawl.get('elapsed_sec', 0)}s）",
                    state="complete",
                    expanded=False,
                )

            if res_crawl.get("empty_reason"):
                st.session_state["wb_last_crawl_notice"] = {
                    "level": "warning",
                    "message": f"[{now_hm}] {res_crawl['empty_reason']}",
                    "toast": "所选地域/层级暂无已启用的官方信源",
                    "toast_pending": True,
                    "site_logs": [],
                }
            else:
                ok_cnt = int(res_crawl.get("sources_ok", 0))
                tot_cnt = int(res_crawl.get("sources_total", 0))
                listed = int(res_crawl.get("docs_listed", 0))
                fetched = int(res_crawl.get("docs_fetched", 0))
                dup = int(res_crawl.get("docs_skipped_dup", 0))
                filt = int(res_crawl.get("docs_filtered", 0))
                created = int(res_crawl.get("events_created", 0))
                merged = int(res_crawl.get("events_merged", 0))
                elapsed = res_crawl.get("elapsed_sec", 0.0)
                task_id = res_crawl.get("task_id", "")
                if created > 0 or merged > 0:
                    st.session_state["wb_last_crawl_notice"] = {
                        "level": "success",
                        "message": (
                            f"[{now_hm}] 四级采集完成（{fl_query.scope_label()} · 近 {within_d} 天 · 耗时 {elapsed}s · 台账 `{task_id}`）："
                            f"连通 {ok_cnt}/{tot_cnt} 站，扫描列表 {listed} 篇（深抓 {fetched} 篇，过滤 {filt} 篇，重复 {dup} 篇）→ "
                            f"**新增 {created} 条 / 四级印证归并 {merged} 条！**"
                        ),
                        "toast": f"四级采集完成：新增 {created} 条，印证归并 {merged} 条！",
                        "toast_pending": True,
                        "site_logs": res_crawl.get("site_logs", []),
                    }
                elif ok_cnt == 0 and tot_cnt > 0:
                    st.session_state["wb_last_crawl_notice"] = {
                        "level": "error",
                        "message": (
                            f"[{now_hm}] 四级采集完成（{fl_query.scope_label()} · 耗时 {elapsed}s · 台账 `{task_id}`）："
                            f"**所选 {tot_cnt} 个站点均未连通**，请前往「配置与评测 → 信源管理」测活。"
                        ),
                        "toast": "联网采集异常：所选信源均未连通",
                        "toast_pending": True,
                        "site_logs": res_crawl.get("site_logs", []),
                    }
                else:
                    st.session_state["wb_last_crawl_notice"] = {
                        "level": "info",
                        "message": (
                            f"[{now_hm}] 四级采集完成（{fl_query.scope_label()} · 近 {within_d} 天 · 耗时 {elapsed}s · 台账 `{task_id}`）："
                            f"连通 {ok_cnt}/{tot_cnt} 站，扫描列表 {listed} 篇（深抓 {fetched} 篇，过滤 {filt} 篇，重复 {dup} 篇），**暂未发现新的行政区划变更批复**。"
                        ),
                        "toast": f"四级采集完成：已扫描 {ok_cnt}/{tot_cnt} 站，暂未发现新变更",
                        "toast_pending": True,
                        "site_logs": res_crawl.get("site_logs", []),
                    }
            st.rerun()

    # ==================== 联网采集结果持久反馈条 ====================
    crawl_notice = st.session_state.get("wb_last_crawl_notice")
    if crawl_notice:
        if crawl_notice.get("toast_pending"):
            st.toast(
                crawl_notice.get("toast", "联网采集已完成"),
                icon=":material/notifications_active:",
            )
            crawl_notice["toast_pending"] = False
            st.session_state["wb_last_crawl_notice"] = crawl_notice

        nc1, nc2 = st.columns([11, 1], vertical_alignment="center")
        with nc1:
            lvl = crawl_notice.get("level", "info")
            msg = crawl_notice.get("message", "")
            if lvl == "success":
                st.success(msg, icon=":material/check_circle:")
            elif lvl == "warning":
                st.warning(msg, icon=":material/info:")
            elif lvl == "error":
                st.error(msg, icon=":material/error:")
            else:
                st.info(msg, icon=":material/travel_explore:")
        with nc2:
            if st.button("关闭", key="wb_dismiss_crawl_notice", width="stretch"):
                st.session_state.pop("wb_last_crawl_notice", None)
                st.rerun()

        site_logs = crawl_notice.get("site_logs") or []
        if site_logs:
            with st.expander(f"查看本次逐站采集明细（共 {len(site_logs)} 站）", expanded=False):
                for line in site_logs:
                    st.markdown(line)

    # ==================== 过滤计算结果队列 ====================
    today = date.today()
    min_date_map = {
        "近 7 天": today - timedelta(days=7),
        "近 30 天": today - timedelta(days=30),
        "本季度": today - timedelta(days=90),
        "全部时间": None,
    }
    min_d = min_date_map.get(sel_time_opt)

    q_status = st.session_state.get("wb_queue_status", "待审")
    filtered: list = []
    for ev in all_events:
        # 队列状态切换
        if q_status == "待审" and ev.status != EventStatus.PENDING_REVIEW.value:
            continue
        if q_status == "已通过" and ev.status not in (EventStatus.APPROVED.value, EventStatus.EXPORTED.value):
            continue
        # 四级地域筛选（1省 / 2市 / 3区县 / 4镇街）
        if sel_provs and "全国" not in sel_provs and (ev.province or "") not in sel_provs:
            continue
        if r_city and r_city not in (ev.city or "") and r_city not in (ev.change_summary or ""):
            continue
        if r_county and r_county not in (ev.county or "") and r_county not in (ev.change_summary or ""):
            continue
        if r_town:
            t_blob = f"{getattr(ev, 'town', '') or ''} {ev.change_summary or ''} {ev.entity_actions_json or ''}"
            if r_town not in t_blob:
                continue
        # 阶段筛选
        if sel_stage_opt == "仅正式批复" and ev.document_stage != DocumentStage.FORMAL_APPROVAL.value:
            continue
        if sel_stage_opt == "正式批复 + 前期预警" and ev.document_stage not in (
            DocumentStage.FORMAL_APPROVAL.value,
            DocumentStage.PRE_WARNING.value,
        ):
            continue
        # 时间范围筛选
        if min_d is not None and ev.publish_date and len(ev.publish_date) >= 10:
            try:
                if date.fromisoformat(ev.publish_date[:10]) < min_d:
                    continue
            except ValueError:
                pass
        # 关键词筛选
        if kw_query.strip():
            kw = kw_query.strip().lower()
            blob = f"{ev.event_id} {ev.province or ''} {ev.city or ''} {ev.county or ''} {ev.document_number or ''} {ev.change_summary or ''} {ev.evidence_quote or ''}".lower()
            if kw not in blob:
                continue
        filtered.append(ev)

    if trigger_clicked and exec_mode == "查本地库":
        if filtered:
            st.toast(f"本地库检索完成：命中 {len(filtered)} 条记录", icon=":material/search:")
        else:
            st.toast("本地库未检索到匹配记录，可切换「联网实时采集」", icon=":material/info:")

    # ==================== 上层：左 22% 极简队列 + 右 78% 宽屏原文证据区 ====================
    col_left, col_right = st.columns([0.22, 0.78], gap="medium")

    with col_left:
        picked_qs = st.segmented_control(
            "队列状态",
            options=["待审", "已通过", "全部"],
            default=q_status,
            label_visibility="collapsed",
            key="wb_qs_seg",
        )
        if picked_qs and picked_qs != q_status:
            st.session_state["wb_queue_status"] = picked_qs
            st.session_state["wb_queue_page"] = 1
            st.session_state["wb_selected_id"] = None
            st.rerun()

        if not filtered:
            st.info("当前条件下暂无变更事件。可切换「全部」或在上方切至「联网实时采集」。")
            return

        total_items = len(filtered)
        total_pages = max(1, (total_items + PAGE_SIZE - 1) // PAGE_SIZE)

        # 维护当前选中项与页码强同步
        all_ids = [e.event_id for e in filtered]
        sel_id = st.session_state.get("wb_selected_id")
        if sel_id not in all_ids:
            cur_page = min(max(1, st.session_state.get("wb_queue_page", 1)), total_pages)
            sel_id = all_ids[(cur_page - 1) * PAGE_SIZE]
            st.session_state["wb_selected_id"] = sel_id
        global_idx = all_ids.index(sel_id)
        cur_page = (global_idx // PAGE_SIZE) + 1
        st.session_state["wb_queue_page"] = cur_page

        p_start = (cur_page - 1) * PAGE_SIZE
        page_slice = filtered[p_start : p_start + PAGE_SIZE]
        pos_in_page = global_idx - p_start + 1

        # 严格每页最多 5 张 3 行极简卡片
        for item in page_slice:
            is_cur = item.event_id == sel_id
            st_lbl, _ = STATUS_LABELS.get(item.status, (item.status, "gray"))
            loc = " · ".join(x for x in [item.province, item.city, item.county] if x) or "全国"
            short_sum = (item.change_summary or "无摘要")[:16]
            with st.container(border=True):
                st.caption(f"`{item.event_id}` · {st_lbl}")
                st.markdown(f"**{loc}** {short_sum}")
                with st.container(horizontal=True):
                    st.badge(
                        "批复" if item.document_stage == DocumentStage.FORMAL_APPROVAL.value else "预警",
                        color="blue" if item.document_stage == DocumentStage.FORMAL_APPROVAL.value else "gray",
                    )
                    st.badge(
                        "GIS" if item.involves_boundary_split else "属性",
                        color="red" if item.involves_boundary_split else "green",
                    )
                if st.button(
                    "正在审阅" if is_cur else "查看详情",
                    key=f"wb_pick_{item.event_id}",
                    type="primary" if is_cur else "secondary",
                    width="stretch",
                ):
                    st.session_state["wb_selected_id"] = item.event_id
                    st.rerun()

        # 底部分页器（每页最多 5 条）
        pg_l, pg_m, pg_r = st.columns([1, 1.6, 1], vertical_alignment="center")
        if pg_l.button("◀", key="wb_pg_prev", disabled=cur_page <= 1, width="stretch"):
            new_p = cur_page - 1
            st.session_state["wb_queue_page"] = new_p
            st.session_state["wb_selected_id"] = all_ids[(new_p - 1) * PAGE_SIZE]
            st.rerun()
        pg_m.caption(f"第 {cur_page}/{total_pages} 页（共{total_items}）")
        if pg_r.button("▶", key="wb_pg_next", disabled=cur_page >= total_pages, width="stretch"):
            new_p = cur_page + 1
            st.session_state["wb_queue_page"] = new_p
            st.session_state["wb_selected_id"] = all_ids[(new_p - 1) * PAGE_SIZE]
            st.rerun()

        if total_pages > 1:
            jump_p = st.selectbox(
                "快捷跳页",
                options=list(range(1, total_pages + 1)),
                index=cur_page - 1,
                format_func=lambda p: f"跳至第 {p} 页",
                label_visibility="collapsed",
                key="wb_jump_page",
            )
            if jump_p != cur_page:
                st.session_state["wb_queue_page"] = jump_p
                st.session_state["wb_selected_id"] = all_ids[(jump_p - 1) * PAGE_SIZE]
                st.rerun()

    ev = filtered[global_idx]

    # ==================== 区块 4：右侧 78% 宽屏原文与红头证据区 ====================
    with col_right:
        with get_session() as _s:
            _repo = MonitorRepository(_s)
            raw_doc = _repo.get_raw_document(ev.doc_id)
            ev_evidences = _repo.list_event_evidences(ev.event_id)

        trust_txt, trust_clr = TRUST_LABELS.get(ev.trust_level, (ev.trust_level, "blue"))
        corr_txt, corr_clr = CORROBORATION_LABELS.get(
            getattr(ev, "corroboration_status", "SINGLE_SOURCE") or "SINGLE_SOURCE",
            ("单源批复", "gray"),
        )
        with st.container(border=True):
            m_l, m_r = st.columns([4.2, 1.3], vertical_alignment="center")
            with m_l:
                with st.container(horizontal=True, vertical_alignment="center"):
                    st.badge(trust_txt, color=trust_clr)
                    st.badge(corr_txt, color=corr_clr)
                    if ev.document_number:
                        st.badge(ev.document_number, color="gray")
                    st.caption(f"发布日：{ev.publish_date or '未知'} ｜ 本页第 **{pos_in_page}/{len(page_slice)}** 条")
            with m_r:
                if ev.source_url and ev.source_url.startswith("http"):
                    st.link_button("打开官方原页", ev.source_url, icon=":material/open_in_new:", width="stretch")

            # 轻量一行：四级证据链状态条 + 一键钻取 4 级镇街明细
            ev_levels_present = {int(evi.admin_level) for evi in ev_evidences}
            if not ev_levels_present:
                ev_levels_present = {int(getattr(ev, "highest_admin_level", 1) or 1)}
            ec1, ec2 = st.columns([4.2, 1.3], vertical_alignment="center")
            with ec1:
                with st.container(horizontal=True, vertical_alignment="center"):
                    for lvl_n in (1, 2, 3, 4):
                        has_lvl = lvl_n in ev_levels_present
                        st.badge(
                            f"{'✓' if has_lvl else '○'} {ADMIN_LEVEL_LABELS[lvl_n]}",
                            color="green" if has_lvl else "gray",
                        )
            with ec2:
                if st.button(
                    "钻取4级镇街",
                    icon=":material/travel_explore:",
                    key=f"wb_drill_{ev.event_id}",
                    width="stretch",
                    help="针对本事件所属区县/街道，定向追搜 3/4 级挂牌驻地与村社明细",
                ):
                    with st.spinner("正在钻取 3/4 级区县与乡镇街道落地明细..."):
                        d_res = PipelineRunner().drill_down_event_l4(ev.event_id, within_days=30)
                    st.toast(
                        f"4级钻取完成（台账 {d_res.get('task_id', '')}）：印证归并 {d_res.get('events_merged', 0)} 条，新增 {d_res.get('events_created', 0)} 条",
                        icon=":material/travel_explore:",
                    )
                    st.rerun()

            if len(ev_evidences) > 1:
                evi_opts = [evi.evidence_id for evi in ev_evidences]
                sel_evi_id = st.segmented_control(
                    "切换多级证据原文",
                    options=evi_opts,
                    default=evi_opts[0],
                    format_func=lambda eid: next(
                        (
                            f"{ADMIN_LEVEL_LABELS.get(x.admin_level, '1级')} · {x.region_label[:8]} ({x.publish_date or '近期'})"
                            for x in ev_evidences
                            if x.evidence_id == eid
                        ),
                        eid,
                    ),
                    label_visibility="collapsed",
                    key=f"wb_evi_sw_{ev.event_id}",
                )
                picked_evi = next((x for x in ev_evidences if x.evidence_id == sel_evi_id), None)
                if picked_evi and picked_evi.doc_id:
                    with get_session() as _s2:
                        raw_doc = MonitorRepository(_s2).get_raw_document(picked_evi.doc_id) or raw_doc

            full_text = ""
            if raw_doc and raw_doc.parsed_text_path and Path(raw_doc.parsed_text_path).exists():
                full_text = Path(raw_doc.parsed_text_path).read_text(encoding="utf-8", errors="ignore")

            body_part, ocr_part = full_text, ""
            if "【附件内容】" in full_text:
                parts = full_text.split("【附件内容】", 1)
                body_part, ocr_part = parts[0].strip(), parts[1].strip()

            t_body, t_ocr = st.tabs(["网页正文（高亮证据）", "红头 PDF 附件 OCR"])
            with t_body:
                with st.container(height=420, border=True):
                    st.markdown(highlight_evidence_md(body_part, ev.evidence_quote))
            with t_ocr:
                if ocr_part:
                    with st.container(height=420, border=True):
                        st.markdown(highlight_evidence_md(ocr_part, ev.evidence_quote))
                else:
                    st.info("该公告无红头 PDF/扫描图附件。")

            # 跨源归并折叠条（仅多源时显示）
            sup_sources = json.loads(ev.supporting_sources_json or "[]")
            if len(sup_sources) > 1:
                with st.expander(f"已自动归并另外 {len(sup_sources) - 1} 个印证来源", expanded=False):
                    st.dataframe(
                        pd.DataFrame(sup_sources[:PAGE_SIZE]),
                        width="stretch",
                        hide_index=True,
                        column_config={"url": st.column_config.LinkColumn("印证链接", display_text="打开")},
                        alt="跨信源自动归并的印证链接列表",
                    )

            # 底部 2 个溯源下载按钮
            sb1, sb2, _ = st.columns([1.2, 1.2, 2.6])
            if raw_doc and raw_doc.snapshot_html_path and Path(raw_doc.snapshot_html_path).exists():
                p_html = Path(raw_doc.snapshot_html_path)
                sb1.download_button(
                    "下载原始 HTML 快照",
                    data=p_html.read_bytes(),
                    file_name=p_html.name,
                    icon=":material/code:",
                    width="stretch",
                )
            att_paths = json.loads(raw_doc.attachment_paths_json or "[]") if raw_doc else []
            if att_paths and Path(att_paths[0]).exists():
                p_att = Path(att_paths[0])
                sb2.download_button(
                    "下载红头 PDF 附件",
                    data=p_att.read_bytes(),
                    file_name=p_att.name,
                    icon=":material/picture_as_pdf:",
                    width="stretch",
                )

    # ==================== 区块 5：精简审核与裁决栏（只留核心导出字段 + 裁决动作，低频项折叠） ====================
    with st.container(border=True):
        live_score = EventVerifier.score_evidence(ev.evidence_quote, full_text) if full_text else ev.evidence_score
        actions_raw = json.loads(ev.entity_actions_json or "[]")
        old_names = [a.get("name", "") for a in actions_raw if a.get("action") in ("REVOKE", "RENAME", "MODIFY_BOUNDARY", "TRANSFER_PARENT") and a.get("name")]
        new_names = [a.get("name", "") for a in actions_raw if a.get("action") == "CREATE" and a.get("name")]

        # 1) 单行标题 + 状态徽章 + 极简一句话变更对照
        bh1, bh2 = st.columns([2.4, 3.6], vertical_alignment="center")
        with bh1:
            with st.container(horizontal=True, vertical_alignment="center"):
                st.markdown("**审核与裁决**")
                st.badge(f"溯源 {live_score:.0f}%", color="green" if live_score >= 90 else "red")
                st.badge("需GIS改图" if ev.involves_boundary_split else "纯属性变更", color="red" if ev.involves_boundary_split else "blue")
        with bh2:
            if old_names or new_names:
                diff_line = f"实体变化：{'、'.join(old_names) or '—'} → {'、'.join(new_names) or '—'}"
                st.caption(diff_line)

        # 2) 常驻核心字段（仅 1 行，直接对应导出台账）
        c_sum, c_ct, c_st, c_gis = st.columns([3.2, 1.1, 1.0, 0.8], vertical_alignment="bottom")
        f_summary = c_sum.text_input(
            "变更摘要（直出导出表）",
            value=ev.change_summary or "",
            key=f"wb_sm_{ev.event_id}",
        )
        ct_opts = list(CHANGE_TYPE_LABELS.keys())
        ct_idx = ct_opts.index(ev.change_type) if ev.change_type in ct_opts else len(ct_opts) - 1
        f_ctype = c_ct.selectbox(
            "变更类型",
            options=ct_opts,
            index=ct_idx,
            format_func=lambda k: CHANGE_TYPE_LABELS[k],
            key=f"wb_ct_{ev.event_id}",
        )
        st_opts = [DocumentStage.FORMAL_APPROVAL.value, DocumentStage.PRE_WARNING.value, DocumentStage.IRRELEVANT.value]
        st_idx = st_opts.index(ev.document_stage) if ev.document_stage in st_opts else 0
        f_stage = c_st.selectbox(
            "公告阶段",
            options=st_opts,
            index=st_idx,
            format_func=lambda k: STAGE_LABELS[k],
            key=f"wb_st_{ev.event_id}",
        )
        f_gis = c_gis.toggle("GIS改图", value=bool(ev.involves_boundary_split), key=f"wb_gis_{ev.event_id}")

        # 3) 低频详细字段全部折叠（需要微调省市区/文号/边界/实体表时再展开）
        with st.expander("展开详细字段与实体明细（省市区 / 文号 / 边界 / 证据句）", expanded=False):
            e1, e2, e3, e4, e5, e6 = st.columns([1.1, 1.0, 1.0, 1.1, 1.2, 1.0])
            prov_opts = [""] + PROVINCES_31
            pv_idx = prov_opts.index(ev.province) if (ev.province in prov_opts) else 0
            f_prov = e1.selectbox("省", options=prov_opts, index=pv_idx, key=f"wb_pv_{ev.event_id}")
            f_city = e2.text_input("市", value=ev.city or "", key=f"wb_ci_{ev.event_id}")
            f_county = e3.text_input("区/县", value=ev.county or "", key=f"wb_co_{ev.event_id}")
            f_auth = e4.text_input("批复机关", value=ev.approval_authority or "", key=f"wb_au_{ev.event_id}")
            f_docno = e5.text_input("发文字号", value=ev.document_number or "", key=f"wb_dn_{ev.event_id}")
            f_eff = e6.text_input("生效日期", value=ev.effective_date or "", key=f"wb_eff_{ev.event_id}")

            ed1, ed2 = st.columns(2)
            f_bdesc = ed1.text_area("四至边界 / 村居明细", value=ev.boundary_description or "", height=68, key=f"wb_bd_{ev.event_id}")
            f_quote = ed2.text_area("原文证据句", value=ev.evidence_quote or "", height=68, key=f"wb_qt_{ev.event_id}")

            ent_init = pd.DataFrame(
                [
                    {
                        "动作": a.get("action", "CREATE"),
                        "名称": a.get("name", ""),
                        "层级": a.get("level", "township"),
                        "现网12位码": a.get("matched_code") or "",
                        "驻地地址": a.get("seat_address") or "",
                        "划入村居(逗号隔开)": ",".join(a.get("villages_included") or []),
                    }
                    for a in actions_raw
                ]
                if actions_raw
                else [{"动作": "CREATE", "名称": "", "层级": "township", "现网12位码": "", "驻地地址": "", "划入村居(逗号隔开)": ""}]
            )
            edited_ents = st.data_editor(
                ent_init,
                num_rows="dynamic",
                width="stretch",
                hide_index=True,
                column_config={
                    "动作": st.column_config.SelectboxColumn("动作", options=[e.value for e in EntityActionType]),
                    "层级": st.column_config.SelectboxColumn("层级", options=["province", "city", "county", "township"]),
                },
                key=f"wb_ent_{ev.event_id}",
                alt="变更前后行政区划实体明细编辑表",
            )

        # 组装待保存字段
        new_actions = []
        for _, row in edited_ents.iterrows():
            nm = str(row.get("名称") or "").strip()
            if not nm:
                continue
            v_raw = str(row.get("划入村居(逗号隔开)") or "").strip()
            new_actions.append(
                {
                    "action": str(row.get("动作") or "CREATE"),
                    "name": nm,
                    "level": str(row.get("层级") or "township"),
                    "matched_code": str(row.get("现网12位码") or "").strip() or None,
                    "seat_address": str(row.get("驻地地址") or "").strip() or None,
                    "villages_included": [x.strip() for x in v_raw.replace("，", ",").split(",") if x.strip()],
                }
            )
        new_score = EventVerifier.score_evidence(f_quote, full_text) if full_text else ev.evidence_score
        updates = {
            "change_type": f_ctype,
            "document_stage": f_stage,
            "approval_authority": f_auth.strip() or None,
            "document_number": f_docno.strip() or None,
            "province": f_prov or None,
            "city": f_city.strip() or None,
            "county": f_county.strip() or None,
            "effective_date": f_eff.strip() or None,
            "involves_boundary_split": f_gis,
            "boundary_description": f_bdesc.strip() or None,
            "change_summary": f_summary.strip(),
            "evidence_quote": f_quote.strip() or None,
            "evidence_score": round(new_score, 2),
            "entity_actions_json": json.dumps(new_actions, ensure_ascii=False),
        }

        def _move_next() -> None:
            if global_idx + 1 < total_items:
                next_idx = global_idx + 1
                st.session_state["wb_selected_id"] = all_ids[next_idx]
                st.session_state["wb_queue_page"] = (next_idx // PAGE_SIZE) + 1
            elif global_idx > 0:
                prev_idx = global_idx - 1
                st.session_state["wb_selected_id"] = all_ids[prev_idx]
                st.session_state["wb_queue_page"] = (prev_idx // PAGE_SIZE) + 1
            else:
                st.session_state["wb_selected_id"] = None

        # 4) 底部裁决与分页联动栏
        fl1, fl2, fl3, sp, fr1, fr2, fr3 = st.columns([0.9, 1.4, 0.9, 0.5, 1.1, 0.9, 0.9], vertical_alignment="center")
        if fl1.button("上一条", icon=":material/chevron_left:", disabled=global_idx <= 0, width="stretch"):
            ni = global_idx - 1
            st.session_state["wb_selected_id"] = all_ids[ni]
            st.session_state["wb_queue_page"] = (ni // PAGE_SIZE) + 1
            st.rerun()
        fl2.caption(f"本页 **{pos_in_page}/{len(page_slice)}** · 第 **{cur_page}/{total_pages}** 页")
        if fl3.button("下一条", icon=":material/chevron_right:", disabled=global_idx >= total_items - 1, width="stretch"):
            ni = global_idx + 1
            st.session_state["wb_selected_id"] = all_ids[ni]
            st.session_state["wb_queue_page"] = (ni // PAGE_SIZE) + 1
            st.rerun()

        if fr1.button("审核通过", type="primary", icon=":material/check_circle:", width="stretch", key=f"wb_ok_{ev.event_id}"):
            if f_stage != DocumentStage.FORMAL_APPROVAL.value:
                st.error("仅「正式批复」允许审核通过并进入导出队列（3/4 级征求意见或基层预告请先等待上级批复升级）。")
            elif int(getattr(ev, "highest_admin_level", 1) or 1) >= 3 and not (ev.document_number or "").strip():
                st.error("当前仅有 3/4 级基层公告且缺少省/市正式批复文号，禁止直接导出；请先核实上级批复。")
            else:
                try:
                    with get_session() as s:
                        MonitorRepository(s).review_event_with_lock(
                            event_id=ev.event_id,
                            expected_version=ev.version,
                            new_status=EventStatus.APPROVED,
                            reviewer=reviewer_name,
                            updates=updates,
                        )
                    _move_next()
                    st.rerun()
                except OptimisticLockError as err:
                    st.error(str(err))

        with fr2.popover("驳回", icon=":material/cancel:", width="stretch"):
            rr = st.selectbox("驳回原因", options=REJECT_REASONS, key=f"wb_rr_{ev.event_id}")
            fb_on = st.checkbox("将关键词反哺至负向过滤词典", value=True, key=f"wb_fbo_{ev.event_id}")
            fb_kw = st.text_input("噪音触发词（可选）", placeholder="例如：道路更名", key=f"wb_fbk_{ev.event_id}")
            if st.button("确认驳回", type="primary", width="stretch", key=f"wb_rejc_{ev.event_id}"):
                if fb_on and fb_kw.strip():
                    append_negative_keyword(fb_kw.strip())
                try:
                    with get_session() as s:
                        MonitorRepository(s).review_event_with_lock(
                            event_id=ev.event_id,
                            expected_version=ev.version,
                            new_status=EventStatus.REJECTED,
                            reviewer=reviewer_name,
                            updates=updates,
                            review_note=rr,
                        )
                    _move_next()
                    st.rerun()
                except OptimisticLockError as err:
                    st.error(str(err))

        with fr3.popover("合并", icon=":material/merge:", width="stretch"):
            same_prov = [
                e
                for e in all_events
                if e.event_id != ev.event_id
                and e.status not in (EventStatus.REJECTED.value, EventStatus.SUPERSEDED.value)
                and (not ev.province or e.province == ev.province)
            ][:15]
            if not same_prov:
                st.caption("暂无可合并的同省事件。")
            else:
                tgt = st.selectbox(
                    "目标已有事件",
                    options=[e.event_id for e in same_prov],
                    format_func=lambda eid: next(
                        (f"{x.event_id} | {(x.change_summary or '')[:16]}" for x in same_prov if x.event_id == eid),
                        eid,
                    ),
                    key=f"wb_mrg_{ev.event_id}",
                )
                if st.button("确认合并", type="primary", width="stretch", key=f"wb_mrgc_{ev.event_id}"):
                    with get_session() as s:
                        MonitorRepository(s).merge_event_into(ev.event_id, tgt, actor=reviewer_name)
                    _move_next()
                    st.rerun()

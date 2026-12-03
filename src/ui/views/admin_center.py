"""页面二：配置与评测中心（顶部 3 Tab：信源管理 / 过滤规则与试跑 / 模型设置与回放评测）。"""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any, Optional

import pandas as pd
import streamlit as st
from openai import OpenAI

from scripts.eval_replay import evaluate_dataset
from src.crawler.loader import delete_source_in_yaml, load_sources, upsert_source_in_yaml
from src.extractor.rule_filter import (
    RuleFilter,
    load_filter_rules_dict,
    save_filter_rules_dict,
)
from src.models import SourceConfig, TrustLevel
from src.notifier.webhook import build_daily_digest_markdown, send_webhook_markdown
from src.settings import PROJECT_ROOT, get_settings, update_env_file
from src.storage import MonitorRepository, get_session
from src.ui.common import (
    PROVINCES_31,
    run_web_health_check_all,
    test_single_source_live,
)

PROVINCE_OPTIONS_32 = ["全国"] + PROVINCES_31

PROVIDER_PRESETS: dict[str, dict[str, Any]] = {
    "硅基流动 (SiliconFlow)": {
        "base_url": "https://api.siliconflow.cn/v1",
        "models": [
            "Qwen/Qwen3-8B",
            "Qwen/Qwen3-32B",
            "Qwen/Qwen2.5-7B-Instruct",
            "deepseek-ai/DeepSeek-V3",
        ],
    },
    "阿里云百炼 (DashScope)": {
        "base_url": "https://dashscope.aliyuncs.com/compatible-mode/v1",
        "models": [
            "qwen-plus",
            "qwen-turbo",
            "qwen3-32b",
            "qwen3-8b",
        ],
    },
    "公司内网 OpenAI 兼容 API": {
        "base_url": "http://127.0.0.1:8000/v1",
        "models": [
            "Qwen3-32B",
            "Qwen3-8B",
            "DeepSeek-R1-Distill-Qwen-32B",
        ],
    },
    "本地 Ollama": {
        "base_url": "http://127.0.0.1:11434/v1",
        "models": [
            "qwen3:8b",
            "qwen2.5:7b",
            "deepseek-r1:8b",
        ],
    },
}


def _level_to_trust(level: str) -> TrustLevel:
    if level == "L1":
        return TrustLevel.AUTHORITATIVE_NATIONAL
    if level == "L2":
        return TrustLevel.AUTHORITATIVE_PROVINCIAL
    return TrustLevel.MEDIA_CLUE


def _detect_provider_preset(base_url: str) -> str:
    url = (base_url or "").lower()
    if "siliconflow" in url:
        return "硅基流动 (SiliconFlow)"
    if "dashscope" in url or "aliyuncs" in url:
        return "阿里云百炼 (DashScope)"
    if "11434" in url:
        return "本地 Ollama"
    return "公司内网 OpenAI 兼容 API"


@st.dialog("新增 / 编辑官方信源", width="large")
def _open_source_form_dialog(existing: Optional[SourceConfig] = None) -> None:
    is_edit = existing is not None
    st.caption(
        "修改后直接写入 `config/sources_registry.yaml` 并同步本地数据库；保存前建议先点击「测试抓取前 5 条」验证连通性与选择器。"
    )

    c1, c2 = st.columns(2)
    source_id = c1.text_input(
        "信源 ID（唯一英文标识）",
        value=existing.source_id if is_edit else "",
        placeholder="例如：L2_GD_MZT_CUSTOM",
        disabled=is_edit,
        key="dlg_src_id",
    ).strip()
    name = c2.text_input(
        "信源名称",
        value=existing.name if is_edit else "",
        placeholder="例如：广东省民政厅-区划地名",
        key="dlg_src_name",
    ).strip()

    c3, c4, c5 = st.columns(3)
    default_prov = existing.province if (is_edit and existing.province in PROVINCE_OPTIONS_32) else "全国"
    province = c3.selectbox(
        "所属省份",
        options=PROVINCE_OPTIONS_32,
        index=PROVINCE_OPTIONS_32.index(default_prov),
        key="dlg_src_prov",
    )
    level_opts = ["L1", "L2", "L3"]
    level = c4.selectbox(
        "信源层级",
        options=level_opts,
        index=level_opts.index(existing.level) if (is_edit and existing.level in level_opts) else 1,
        key="dlg_src_level",
    )
    mode_opts = ["httpx", "playwright"]
    fetch_mode = c5.selectbox(
        "连接方式",
        options=mode_opts,
        index=mode_opts.index(existing.fetch_mode) if (is_edit and existing.fetch_mode in mode_opts) else 0,
        key="dlg_src_mode",
        help="静态网页优先用 httpx（速度快）；JS 动态渲染或防爬站点切换 playwright。",
    )

    a1, a2, a3, a4 = st.columns(4)
    admin_lvl_opts = [0, 1, 2, 3, 4]
    admin_lvl_labels = {0: "0级·国家", 1: "1级·省", 2: "2级·市", 3: "3级·区县", 4: "4级·乡镇街道"}
    default_al = int(getattr(existing, "admin_level", 1)) if is_edit else 1
    admin_level = a1.selectbox(
        "行政穿透层级",
        options=admin_lvl_opts,
        index=admin_lvl_opts.index(default_al) if default_al in admin_lvl_opts else 1,
        format_func=lambda x: admin_lvl_labels[x],
        key="dlg_src_admin_lvl",
    )
    city = a2.text_input(
        "市（可选）",
        value=(existing.city or "") if is_edit else "",
        placeholder="选填地级市",
        key="dlg_src_city",
    ).strip() or None
    county = a3.text_input(
        "区/县（可选）",
        value=(existing.county or "") if is_edit else "",
        placeholder="选填区县",
        key="dlg_src_county",
    ).strip() or None
    town = a4.text_input(
        "乡镇/街道（可选）",
        value=(existing.town or "") if is_edit else "",
        placeholder="选填镇街",
        key="dlg_src_town",
    ).strip() or None

    list_url = st.text_input(
        "目标列表页 URL",
        value=existing.list_url if is_edit else "",
        placeholder="https://...",
        key="dlg_src_url",
    ).strip()

    c6, c7, c8 = st.columns([3, 1, 1])
    list_selector = c6.text_input(
        "列表链接 CSS 选择器",
        value=existing.list_selector if is_edit else "a",
        placeholder="例如：ul.list li a",
        key="dlg_src_sel",
    ).strip() or "a"
    verify_ssl = c7.toggle(
        "校验证书 (SSL)",
        value=existing.verify_ssl if is_edit else True,
        key="dlg_src_ssl",
    )
    enabled = c8.toggle(
        "启用巡检",
        value=existing.enabled if is_edit else True,
        key="dlg_src_enabled",
    )

    probe_note = st.text_input(
        "备注说明（可选）",
        value=(existing.probe_note or "") if is_edit else "",
        placeholder="例如：需 Playwright 渲染 / 证书自签关闭 SSL",
        key="dlg_src_note",
    ).strip()

    def _build_candidate() -> Optional[SourceConfig]:
        if not source_id or not name or not list_url:
            st.error("请完整填写「信源 ID」「信源名称」「目标列表页 URL」。")
            return None
        trust_map = {
            0: TrustLevel.AUTHORITATIVE_NATIONAL,
            1: TrustLevel.AUTHORITATIVE_PROVINCIAL,
            2: TrustLevel.AUTHORITATIVE_MUNICIPAL,
            3: TrustLevel.AUTHORITATIVE_COUNTY,
            4: TrustLevel.AUTHORITATIVE_TOWNSHIP,
        }
        return SourceConfig(
            source_id=source_id,
            name=name,
            level=level,
            admin_level=int(admin_level),
            province=province,
            city=city,
            county=county,
            town=town,
            search_adapter=existing.search_adapter if is_edit else None,
            trust_level=trust_map.get(int(admin_level), _level_to_trust(level)),
            pipeline_track="UNSTRUCTURED_NOTICE",
            fetch_mode=fetch_mode,
            list_url=list_url,
            list_selector=list_selector,
            rate_limit_sec=existing.rate_limit_sec if is_edit else (1.5, 3.0),
            verify_ssl=verify_ssl,
            probe_note=probe_note or "网页端维护",
            enabled=enabled,
        )

    b1, b2 = st.columns(2)
    if b1.button("测试抓取前 5 条", icon=":material/network_check:", width="stretch", key="dlg_src_test"):
        cand = _build_candidate()
        if cand is not None:
            with st.spinner(f"正在使用 {cand.fetch_mode} 探测 {cand.list_url} ..."):
                res = test_single_source_live(cand, timeout_sec=12.0)
            if res["ok"] and res["count"] > 0:
                st.success(f"连通成功（耗时 {res['ms']} ms，抓取到 {res['count']} 条链接）")
                for idx, title in enumerate(res["samples"], start=1):
                    st.caption(f"{idx}. {title}")
            elif res["ok"]:
                st.warning(f"页面可访问（耗时 {res['ms']} ms），但当前选择器 `{cand.list_selector}` 未匹配到列表链接。")
            else:
                st.error(f"探测失败（{res['ms']} ms）：{res['error']}")

    if b2.button("保存信源", icon=":material/save:", type="primary", width="stretch", key="dlg_src_save"):
        cand = _build_candidate()
        if cand is not None:
            upsert_source_in_yaml(cand)
            with get_session() as session:
                MonitorRepository(session).sync_source(cand)
            st.toast(f"已保存信源 `{cand.source_id}`（{cand.name}）", icon=":material/check_circle:")
            st.rerun()


@st.dialog("确认删除信源")
def _open_delete_source_dialog(sc: SourceConfig) -> None:
    st.warning(f"确定要删除信源 **{sc.name}**（`{sc.source_id}`）吗？")
    st.caption("删除后将从 `config/sources_registry.yaml` 移除；若数据库已有历史抓取记录，数据库侧自动做停用保留以保证溯源不断链。")
    c1, c2 = st.columns(2)
    if c1.button("取消", width="stretch", key="dlg_del_cancel"):
        st.rerun()
    if c2.button("确认删除", type="primary", icon=":material/delete:", width="stretch", key="dlg_del_confirm"):
        delete_source_in_yaml(sc.source_id)
        with get_session() as session:
            MonitorRepository(session).delete_source(sc.source_id, hard_delete=False)
        st.toast(f"已删除信源 `{sc.source_id}`", icon=":material/delete:")
        st.rerun()


def _render_tab_sources() -> None:
    yaml_sources = [s for s in load_sources(enabled_only=False) if s.pipeline_track == "UNSTRUCTURED_NOTICE"]
    yaml_map = {s.source_id: s for s in yaml_sources}

    with get_session() as session:
        repo = MonitorRepository(session)
        for s in yaml_sources:
            repo.sync_source(s)
        db_sources = {d.source_id: d for d in repo.list_sources()}

    # 顶部过滤与操作条
    f1, f2, f3, f4 = st.columns([1.4, 1.6, 1.3, 1.5], vertical_alignment="bottom")
    level_filter = f1.selectbox("层级筛选", ["全部", "L1", "L2", "L3"], key="adm_src_lvl")
    health_filter = f2.selectbox("健康状态", ["全部", "正常", "故障告警", "已停用"], key="adm_src_health")
    if f3.button("新增信源", icon=":material/add:", type="primary", width="stretch", key="adm_src_add_btn"):
        _open_source_form_dialog(None)
    if f4.button("一键测活全部", icon=":material/health_and_safety:", width="stretch", key="adm_src_check_all"):
        ok_cnt, fail_cnt, total_cnt = run_web_health_check_all()
        st.toast(f"全部测活完成：正常 {ok_cnt} / 异常 {fail_cnt} / 总计 {total_cnt}", icon=":material/check_circle:")
        st.rerun()

    # 单源测活结果反馈条
    last_probe = st.session_state.get("adm_last_probe")
    if last_probe:
        if last_probe["ok"] and last_probe["count"] > 0:
            st.success(
                f"测活通过 `{last_probe['source_id']}`（{last_probe['name']}）：耗时 {last_probe['ms']} ms，"
                f"抓取 {last_probe['count']} 条 ｜ 示例：{' / '.join(last_probe['samples'][:3])}"
            )
        elif last_probe["ok"]:
            st.warning(
                f"页面可访问 `{last_probe['source_id']}`（{last_probe['ms']} ms），但列表匹配为 0，请点「编辑」调整选择器或连接方式。"
            )
        else:
            st.error(
                f"测活失败 `{last_probe['source_id']}`（{last_probe['ms']} ms）：{last_probe['error']}"
            )

    # 组装展示数据
    rows: list[dict[str, Any]] = []
    filtered_configs: list[SourceConfig] = []
    for sc in yaml_sources:
        db_row = db_sources.get(sc.source_id)
        fail_cnt = db_row.consecutive_fail_cnt if db_row else 0
        last_ok = db_row.last_success_at.strftime("%m-%d %H:%M") if (db_row and db_row.last_success_at) else "未测活"
        if not sc.enabled:
            status_label = "已停用"
        elif fail_cnt >= 3:
            status_label = "故障告警"
        elif fail_cnt > 0:
            status_label = f"偶发失败({fail_cnt})"
        else:
            status_label = "正常"

        if level_filter != "全部" and sc.level != level_filter:
            continue
        if health_filter == "正常" and status_label != "正常":
            continue
        if health_filter == "故障告警" and not (sc.enabled and fail_cnt > 0):
            continue
        if health_filter == "已停用" and sc.enabled:
            continue

        filtered_configs.append(sc)
        rows.append(
            {
                "信源 ID": sc.source_id,
                "信源名称": sc.name,
                "省份": sc.province,
                "层级": sc.level,
                "连接方式": sc.fetch_mode,
                "状态": status_label,
                "连败": fail_cnt,
                "最近成功": last_ok,
                "操作": [":material/network_check: 测活", ":material/edit: 编辑", ":material/delete: 删除"],
            }
        )

    st.caption(f"共展示 {len(rows)} / {len(yaml_sources)} 个官方信源（点击行末「测活 / 编辑 / 删除」即可即时运维）")

    if not rows:
        st.info("当前筛选条件下无匹配信源。")
        return

    df = pd.DataFrame(rows)
    st.dataframe(
        df,
        width="stretch",
        hide_index=True,
        height=460,
        key="adm_sources_table",
        alt="官方信源健康监控与维护表，支持单源测活、修改连接方式与删除",
        column_config={
            "信源 ID": st.column_config.TextColumn(width="medium"),
            "信源名称": st.column_config.TextColumn(width="large"),
            "省份": st.column_config.TextColumn(width="small"),
            "层级": st.column_config.TextColumn(width="small"),
            "连接方式": st.column_config.TextColumn(width="small"),
            "状态": st.column_config.TextColumn(width="small"),
            "连败": st.column_config.NumberColumn(width="small"),
            "最近成功": st.column_config.TextColumn(width="small"),
            "操作": st.column_config.ButtonColumn(
                "操作",
                width="medium",
                key="adm_src_action_click",
            ),
        },
    )

    click = st.session_state.get("adm_src_action_click")
    if click is not None:
        row_idx = int(click["row"])
        label = str(click["label"])
        if 0 <= row_idx < len(filtered_configs):
            target_sc = filtered_configs[row_idx]
            if "测活" in label:
                with st.spinner(f"正在测活 {target_sc.name} ({target_sc.fetch_mode}) ..."):
                    res = test_single_source_live(target_sc, timeout_sec=12.0)
                with get_session() as session:
                    MonitorRepository(session).record_source_run(
                        target_sc.source_id,
                        success=bool(res["ok"] and res["count"] > 0),
                        fetched_count=int(res["count"]),
                        error_msg=res["error"] or (None if res["count"] > 0 else "列表选择器匹配为 0"),
                    )
                st.session_state["adm_last_probe"] = {
                    "source_id": target_sc.source_id,
                    "name": target_sc.name,
                    **res,
                }
                st.rerun()
            elif "编辑" in label:
                _open_source_form_dialog(yaml_map.get(target_sc.source_id, target_sc))
            elif "删除" in label:
                _open_delete_source_dialog(target_sc)


def _render_tab_rules() -> None:
    rules = load_filter_rules_dict()
    st.caption(
        "编辑后写入 `config/filter_rules.yaml` 并实时生效；审核台点击「驳回并加入过滤词库」时也会自动追加到「负向排除词」。每行一个关键词。"
    )

    c1, c2, c3 = st.columns(3)
    pos_text = c1.text_area(
        f"正向高召回词（{len(rules['positive_keywords'])} 条）",
        value="\n".join(rules["positive_keywords"]),
        height=260,
        key="adm_rule_pos",
    )
    neg_text = c2.text_area(
        f"负向排除词（{len(rules['negative_title_keywords'])} 条）",
        value="\n".join(rules["negative_title_keywords"]),
        height=260,
        key="adm_rule_neg",
    )
    pre_text = c3.text_area(
        f"前期预警词（{len(rules['pre_warning_keywords'])} 条）",
        value="\n".join(rules["pre_warning_keywords"]),
        height=260,
        key="adm_rule_pre",
    )

    with st.expander(f"高级：正向正则规则（{len(rules['positive_regex'])} 条，非必要勿删）", expanded=False):
        regex_text = st.text_area(
            "正向正则（每行一条 Python 正则）",
            value="\n".join(rules["positive_regex"]),
            height=120,
            key="adm_rule_regex",
        )

    if st.button("保存规则并立即生效", icon=":material/save:", type="primary", key="adm_rule_save_btn"):
        updated = {
            "positive_keywords": [x.strip() for x in pos_text.splitlines() if x.strip()],
            "positive_regex": [x.strip() for x in regex_text.splitlines() if x.strip()],
            "negative_title_keywords": [x.strip() for x in neg_text.splitlines() if x.strip()],
            "pre_warning_keywords": [x.strip() for x in pre_text.splitlines() if x.strip()],
        }
        save_filter_rules_dict(updated)
        st.toast("已保存过滤词库到 `config/filter_rules.yaml`", icon=":material/check_circle:")
        st.rerun()

    st.divider()
    st.subheader("在线规则试跑沙盒")
    s1, s2, s3 = st.columns([2.5, 4.0, 1.3], vertical_alignment="bottom")
    sample_title = s1.text_input(
        "测试公告标题",
        placeholder="例如：关于同意撤销XX镇设立XX街道的批复",
        key="adm_sandbox_title",
    )
    sample_body = s2.text_input(
        "测试公告正文片段（可选）",
        placeholder="粘贴一段公告文本测试规则漏斗是否命中...",
        key="adm_sandbox_body",
    )
    if s3.button("测试命中", icon=":material/play_arrow:", width="stretch", key="adm_sandbox_run"):
        rf = RuleFilter()
        dec = rf.check_document(sample_title, sample_body)
        if dec.passed:
            tag = "前期预警线索" if dec.pre_warning_hint else "正式批复候选"
            st.success(f"命中通过（放行进入大模型抽取）｜ 预判：**{tag}** ｜ 命中原因：`{dec.reason}`")
        else:
            st.warning(f"规则拦截（不消耗大模型 Token）｜ 拦截原因：`{dec.reason}`")


def _render_tab_model_and_eval() -> None:
    cfg = get_settings()

    # ── 上半区：大模型与群通知设置 ──────────────────────────────────────────
    st.subheader("大模型与群推送设置")
    default_preset = _detect_provider_preset(cfg.llm_base_url)
    preset_names = list(PROVIDER_PRESETS.keys())

    p1, p2, p3 = st.columns([1.8, 2.6, 2.2])
    preset = p1.selectbox(
        "模型供应商预设",
        options=preset_names,
        index=preset_names.index(default_preset),
        key="adm_llm_preset",
    )
    preset_cfg = PROVIDER_PRESETS[preset]

    # 仅在用户主动切换预设时同步 Base URL 默认值
    if st.session_state.get("adm_llm_last_preset") != preset:
        st.session_state["adm_llm_last_preset"] = preset
        if preset != default_preset:
            st.session_state["adm_llm_base_url"] = preset_cfg["base_url"]

    base_url = p2.text_input(
        "API Base URL",
        value=st.session_state.get("adm_llm_base_url", cfg.llm_base_url),
        key="adm_llm_base_url",
    ).strip()

    model_options = list(dict.fromkeys([cfg.llm_model] + preset_cfg["models"] + ["自定义模型..."]))
    selected_model = p3.selectbox(
        "模型名称",
        options=model_options,
        index=0,
        key="adm_llm_model_sel",
    )
    if selected_model == "自定义模型...":
        model_name = st.text_input("输入自定义模型 ID", value=cfg.llm_model, key="adm_llm_model_custom").strip()
    else:
        model_name = selected_model

    k1, k2, k3, k4 = st.columns([2.6, 1.2, 1.4, 1.0], vertical_alignment="bottom")
    api_key = k1.text_input(
        "API Key（留空保持当前配置）",
        value=cfg.llm_api_key,
        type="password",
        key="adm_llm_api_key",
    ).strip()
    enable_thinking = k2.toggle(
        "深度思考 (thinking)",
        value=cfg.llm_enable_thinking,
        key="adm_llm_thinking",
        help="Qwen3 系列批量结构化抽取建议关闭（更快且稳 JSON）。",
    )
    temperature = k3.slider(
        "Temperature",
        min_value=0.0,
        max_value=1.0,
        value=float(cfg.llm_temperature),
        step=0.05,
        key="adm_llm_temp",
    )
    timeout_sec = k4.number_input(
        "超时(秒)",
        min_value=10,
        max_value=180,
        value=int(cfg.llm_timeout_sec),
        step=10,
        key="adm_llm_timeout",
    )

    b1, b2, _ = st.columns([1.4, 1.4, 3.2])
    if b1.button("保存模型配置到 .env", icon=":material/save:", type="primary", width="stretch", key="adm_llm_save"):
        updates = {
            "LLM_BASE_URL": base_url,
            "LLM_MODEL": model_name,
            "LLM_ENABLE_THINKING": "true" if enable_thinking else "false",
            "LLM_TEMPERATURE": f"{temperature:.2f}",
            "LLM_TIMEOUT_SEC": str(int(timeout_sec)),
        }
        if api_key:
            updates["LLM_API_KEY"] = api_key
        update_env_file(updates)
        st.toast("已热更新 `.env` 模型配置，立即生效", icon=":material/check_circle:")

    if b2.button("测试 API 连通性", icon=":material/bolt:", width="stretch", key="adm_llm_ping"):
        if not api_key:
            st.error("请先填写 API Key 再测试连通性。")
        else:
            with st.spinner(f"正在请求 {model_name} ..."):
                t0 = time.perf_counter()
                try:
                    client = OpenAI(base_url=base_url, api_key=api_key, timeout=min(30, int(timeout_sec)))
                    extra_body = {"enable_thinking": enable_thinking} if "qwen3" in model_name.lower() else None
                    resp = client.chat.completions.create(
                        model=model_name,
                        messages=[{"role": "user", "content": '请仅回复 JSON：{"status":"ok"}'}],
                        temperature=0.0,
                        max_tokens=32,
                        extra_body=extra_body,
                    )
                    ms = int((time.perf_counter() - t0) * 1000)
                    tokens = resp.usage.total_tokens if resp.usage else 0
                    reply = (resp.choices[0].message.content or "").strip()[:80]
                    st.success(f"API 连通成功！耗时 **{ms} ms**，消耗 **{tokens} tokens**，返回：`{reply}`")
                except Exception as exc:
                    st.error(f"API 连通失败：{str(exc).splitlines()[0][:180]}")

    # 群通知配置行
    st.markdown("##### 每日早报与异常告警群推送")
    n1, n2, n3, n4 = st.columns([1.4, 3.4, 1.1, 1.3], vertical_alignment="bottom")
    channel_opts = ["关闭", "企业微信", "飞书", "钉钉"]
    default_ch = "关闭"
    if "feishu" in cfg.notify_webhook_url or "lark" in cfg.notify_webhook_url:
        default_ch = "飞书"
    elif "qyapi.weixin" in cfg.notify_webhook_url:
        default_ch = "企业微信"
    elif "dingtalk" in cfg.notify_webhook_url:
        default_ch = "钉钉"
    notify_ch = n1.selectbox("通知渠道", channel_opts, index=channel_opts.index(default_ch), key="adm_notify_ch")
    webhook_url = n2.text_input(
        "群机器人 Webhook URL",
        value=cfg.notify_webhook_url,
        placeholder="https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=...",
        disabled=(notify_ch == "关闭"),
        key="adm_notify_url",
    ).strip()
    if n3.button("保存推送", icon=":material/save:", width="stretch", key="adm_notify_save"):
        update_env_file({"NOTIFY_WEBHOOK_URL": "" if notify_ch == "关闭" else webhook_url})
        st.toast("已保存群推送配置", icon=":material/check_circle:")
    if n4.button("发送测试卡片", icon=":material/send:", width="stretch", key="adm_notify_test"):
        md_text, _ = build_daily_digest_markdown(hours=24)
        dry = (notify_ch == "关闭") or (not webhook_url)
        ok = send_webhook_markdown(md_text, webhook_url=webhook_url, dry_run=dry)
        if dry:
            st.info("未开启 Webhook，以下为测试早报预览：")
            st.markdown(md_text)
        elif ok:
            st.success("测试早报卡片已发送到群机器人！")
        else:
            st.error("发送失败，请检查 Webhook URL 是否有效。")

    # ── 下半区：回放评测看板 ───────────────────────────────────────────────
    st.divider()
    st.subheader("回放评测与质量门禁")

    eval_dir = PROJECT_ROOT / "data" / "eval"
    dataset_files = sorted(eval_dir.glob("*.jsonl")) if eval_dir.exists() else []

    if not dataset_files:
        st.info("未检测到评测集文件（请将标准 `.jsonl` 评测集放到 `data/eval/` 目录）。")
        return

    e1, e2, e3, e4 = st.columns([2.4, 2.2, 1.1, 1.5], vertical_alignment="bottom")
    ds_labels = [f.name for f in dataset_files]
    sel_ds_name = e1.selectbox("评测数据集", ds_labels, key="adm_eval_ds")
    eval_mode = e2.selectbox(
        "评测模式",
        ["快速冒烟（仅规则·零成本）", "全链路大模型抽取（消耗 Token）"],
        key="adm_eval_mode",
    )
    max_samples = e3.number_input("抽样条数", min_value=5, max_value=300, value=30, step=5, key="adm_eval_limit")

    if e4.button("运行回放评测", icon=":material/science:", type="primary", width="stretch", key="adm_eval_run"):
        ds_path = eval_dir / sel_ds_name
        samples = [
            json.loads(line)
            for line in ds_path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ][: int(max_samples)]
        rule_only = "仅规则" in eval_mode
        with st.spinner(f"正在回放评测 {len(samples)} 篇样本（模式：{'规则漏斗' if rule_only else '全链路大模型'}）..."):
            report = evaluate_dataset(samples, rule_only=rule_only)
        st.session_state["adm_last_eval_report"] = report
        st.toast(f"回放评测完成（共 {len(samples)} 篇）", icon=":material/check_circle:")

    report = st.session_state.get("adm_last_eval_report")
    if not report:
        st.caption("点击「运行回放评测」即可对照验收门禁自动生成 6 项核心指标与 Bad Case 明细。")
        return

    doc_m = report["document_level"]
    ev_m = report["event_level_1_to_n"]
    is_rule_only = report["mode"] == "rule_only"

    m1, m2, m3, m4, m5, m6 = st.columns(6)
    m1.metric(
        "文档召回率",
        f"{doc_m['recall'] * 100:.1f}%",
        delta="达标 ≥95%" if doc_m["recall"] >= 0.95 else "未达标 <95%",
        delta_color="normal" if doc_m["recall"] >= 0.95 else "inverse",
    )
    m2.metric(
        "文档精确率",
        f"{doc_m['precision'] * 100:.1f}%",
        delta="达标 ≥85%" if doc_m["precision"] >= 0.85 else "未达标 <85%",
        delta_color="normal" if doc_m["precision"] >= 0.85 else "inverse",
    )
    m3.metric(
        "阶段分类准确",
        f"{doc_m['stage_accuracy'] * 100:.1f}%",
        delta="达标 ≥95%" if doc_m["stage_accuracy"] >= 0.95 else "未达标 <95%",
        delta_color="normal" if doc_m["stage_accuracy"] >= 0.95 else "inverse",
    )
    m4.metric(
        "1:N 事件召回",
        "—" if is_rule_only else f"{ev_m['recall'] * 100:.1f}%",
        delta="仅规则模式跳过" if is_rule_only else ("达标 ≥92%" if ev_m["recall"] >= 0.92 else "未达标 <92%"),
        delta_color="off" if is_rule_only else ("normal" if ev_m["recall"] >= 0.92 else "inverse"),
    )
    m5.metric(
        "关键字段准确",
        "—" if is_rule_only else f"{ev_m['field_accuracy'] * 100:.1f}%",
        delta="仅规则模式跳过" if is_rule_only else ("达标 ≥93%" if ev_m["field_accuracy"] >= 0.93 else "未达标 <93%"),
        delta_color="off" if is_rule_only else ("normal" if ev_m["field_accuracy"] >= 0.93 else "inverse"),
    )
    m6.metric(
        "证据可溯源率",
        "—" if is_rule_only else f"{ev_m['evidence_verifiable_rate'] * 100:.1f}%",
        delta="仅规则模式跳过" if is_rule_only else ("达标 100%" if ev_m["evidence_verifiable_rate"] >= 0.999 else "需排查"),
        delta_color="off" if is_rule_only else ("normal" if ev_m["evidence_verifiable_rate"] >= 0.999 else "inverse"),
    )

    details = report.get("details", [])
    bad_cases = [
        d
        for d in details
        if (d["gold_stage"] != d["pred_stage"]) or (not is_rule_only and d["gold_events_cnt"] != d["pred_events_cnt"])
    ]
    show_all = st.checkbox(f"展示全部 {len(details)} 条评测样本（默认仅看 {len(bad_cases)} 条 Bad Case）", value=False)
    table_rows = details if show_all else bad_cases
    if table_rows:
        st.dataframe(
            pd.DataFrame(table_rows),
            width="stretch",
            hide_index=True,
            alt="回放评测 Bad Case 与样本明细表",
        )
    else:
        st.success("当前回放样本全部命中，无 Bad Case！")


def render_admin_center() -> None:
    """渲染页面二：配置与评测中心。"""
    h1, h2 = st.columns([5.2, 1.5], vertical_alignment="center")
    with h1:
        st.markdown("### 配置与评测中心")
        st.caption("低频运维与系统调优：信源增删改查测活、过滤规则词库试跑、大模型与回放评测")
    with h2:
        if st.button(
            "返回变更检索与审核台",
            icon=":material/arrow_back:",
            type="primary",
            width="stretch",
            key="btn_back_workbench",
        ):
            st.session_state["top_page"] = "workbench"
            st.rerun()

    tab_sources, tab_rules, tab_eval = st.tabs(
        [
            ":material/hub: 信源管理",
            ":material/filter_alt: 过滤规则与试跑",
            ":material/tune: 模型设置与回放评测",
        ]
    )

    with tab_sources:
        _render_tab_sources()

    with tab_rules:
        _render_tab_rules()

    with tab_eval:
        _render_tab_model_and_eval()

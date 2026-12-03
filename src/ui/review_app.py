"""新版 2 页精简闭环主入口：无侧边栏占位，100% 横向宽屏。"""

from __future__ import annotations

import sys
from pathlib import Path

import streamlit as st

ROOT = Path(__file__).resolve().parent.parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.storage import init_db

st.set_page_config(
    page_title="行政区划变更监控台",
    layout="wide",
    initial_sidebar_state="collapsed",
)
init_db()

# 初始化全局会话状态
for k, v in {
    "top_page": "workbench",  # workbench | admin
    "admin_tab": "sources",   # sources | rules | eval
    "reviewer_name": "reviewer",
    "wb_selected_id": None,
    "wb_queue_page": 1,
    "wb_queue_status": "待审",
}.items():
    if k not in st.session_state:
        st.session_state[k] = v

if st.session_state["top_page"] == "admin":
    from src.ui.views.admin_center import render_admin_center

    render_admin_center()
else:
    from src.ui.views.workbench import render_workbench

    render_workbench()

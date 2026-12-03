"""四级精细化搜索路由与信源选择器（0国家 / 1省 / 2市 / 3区县 / 4乡镇街道）。"""

from __future__ import annotations

from src.crawler.hierarchical_search.schema import (
    ADMIN_LEVEL_LABELS,
    CORROBORATION_LABELS,
    EVIDENCE_ROLE_BY_LEVEL,
    REGION_TREE,
    FourLevelQuery,
    quick_match_regions,
)
from src.crawler.loader import load_sources
from src.models import SourceConfig


def select_sources_for_four_level_query(query: FourLevelQuery) -> list[SourceConfig]:
    """
    根据四级查询条件（省/市/区县/镇街 + 勾选的 admin_levels）智能匹配待巡检信源：
    - 1级（省）：匹配该省 admin_level == 1 的省级枢纽站；
    - 2级（市）：匹配该省/该市 admin_level == 2 的市级枢纽站；
    - 3级（区县）：匹配该区县 admin_level == 3 的区级站（若未指定区县则匹配该市所有已启用 3 级站）；
    - 4级（乡镇/街道）：优先匹配该镇街专属站，否则复用所属 3 级区县政务公开站做定向钻取。
    """
    all_enabled = [
        s
        for s in load_sources(enabled_only=True)
        if s.pipeline_track == "UNSTRUCTURED_NOTICE"
    ]
    levels_set = set(query.admin_levels or [1, 2, 3, 4])
    prov = query.province if (query.province and query.province != "全国") else None

    selected: list[SourceConfig] = []
    seen_ids: set[str] = set()

    def _add(sc: SourceConfig) -> None:
        if sc.source_id not in seen_ids:
            seen_ids.add(sc.source_id)
            selected.append(sc)

    for sc in all_enabled:
        al = int(getattr(sc, "admin_level", 1))
        # 国家级 0 级站（如民政部）
        if sc.province == "全国" and (0 in levels_set or not prov):
            _add(sc)
            continue

        if prov and sc.province != prov:
            continue

        if al == 1 and 1 in levels_set:
            _add(sc)
        elif al == 2 and 2 in levels_set:
            if not query.city or sc.city == query.city:
                _add(sc)
        elif al == 3 and (3 in levels_set or 4 in levels_set):
            # 4 级乡镇街道默认复用所属 3 级区县政务公开站进行定向钻取
            if query.county:
                if sc.county == query.county:
                    _add(sc)
            elif query.city:
                if sc.city == query.city:
                    _add(sc)
            else:
                _add(sc)
        elif al == 4 and 4 in levels_set:
            if not query.town or sc.town == query.town:
                _add(sc)

    # 按行政层级 0 -> 1 -> 2 -> 3 -> 4 排序，保证高层权威批复先入库
    selected.sort(key=lambda s: (int(getattr(s, "admin_level", 1)), s.source_id))
    return selected


__all__ = [
    "ADMIN_LEVEL_LABELS",
    "CORROBORATION_LABELS",
    "EVIDENCE_ROLE_BY_LEVEL",
    "REGION_TREE",
    "FourLevelQuery",
    "quick_match_regions",
    "select_sources_for_four_level_query",
]

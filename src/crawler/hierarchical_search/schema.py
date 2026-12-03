"""四级精细化行政区划穿透协议（1省 / 2市 / 3区县 / 4乡镇街道）与浙江杭州试点区划字典。"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Optional

ADMIN_LEVEL_LABELS: dict[int, str] = {
    0: "0级·国家",
    1: "1级·省",
    2: "2级·市",
    3: "3级·区县",
    4: "4级·乡镇街道",
}

EVIDENCE_ROLE_BY_LEVEL: dict[int, str] = {
    0: "L0_NATIONAL",
    1: "L1_APPROVAL",
    2: "L2_FORWARD",
    3: "L3_BOUNDARY_PLAN",
    4: "L4_IMPLEMENT_NOTICE",
}

CORROBORATION_LABELS: dict[str, tuple[str, str]] = {
    "FOUR_LEVEL_COMPLETE": ("四级证据链完整", "green"),
    "CROSS_VERIFIED": ("多级交叉印证", "blue"),
    "SINGLE_SOURCE": ("单源批复", "gray"),
    "NEEDS_HIGHER_APPROVAL": ("待核实上级批复", "orange"),
}

# 浙江省 → 杭州市（全部 13 个区县）→ 高频区代表性乡镇/街道（4级前端支持手输任意新设街道）
REGION_TREE: dict[str, dict[str, dict[str, list[str]]]] = {
    "浙江省": {
        "杭州市": {
            "余杭区": [
                "仁和街道", "启航街道", "良渚街道", "余杭街道", "仓前街道",
                "闲林街道", "五常街道", "中泰街道", "瓶窑镇", "径山镇",
                "黄湖镇", "鸬鸟镇", "百丈镇",
            ],
            "萧山区": [
                "新街街道", "北干街道", "城厢街道", "蜀山街道", "宁围街道",
                "靖江街道", "南阳街道", "盈丰街道", "闻堰街道", "瓜沥镇",
                "临浦镇", "义桥镇", "戴村镇", "所前镇", "浦阳镇",
            ],
            "临平区": [
                "临平街道", "南苑街道", "东湖街道", "星桥街道", "乔司街道",
                "运河街道", "崇贤街道", "塘栖镇",
            ],
            "上城区": ["清波街道", "湖滨街道", "小营街道", "南星街道", "紫阳街道", "望江街道", "凯旋街道", "采荷街道", "四季青街道", "彭埠街道", "笕桥街道", "丁兰街道", "九堡街道"],
            "拱墅区": ["米市巷街道", "湖墅街道", "小河街道", "和睦街道", "拱宸桥街道", "大关街道", "上塘街道", "祥符街道", "康桥街道", "半山街道"],
            "西湖区": ["北山街道", "西溪街道", "灵隐街道", "翠苑街道", "文新街道", "古荡街道", "转塘街道", "留下街道", "蒋村街道", "三墩镇", "双浦镇"],
            "滨江区": ["西兴街道", "长河街道", "浦沿街道"],
            "钱塘区": ["下沙街道", "白杨街道", "河庄街道", "义蓬街道", "新湾街道", "临江街道", "前进街道"],
            "富阳区": ["富春街道", "春江街道", "东洲街道", "鹿山街道", "银湖街道", "场口镇", "新登镇"],
            "临安区": ["锦城街道", "玲珑街道", "青山湖街道", "锦南街道", "锦北街道", "於潜镇", "昌化镇"],
            "建德市": ["新安江街道", "洋溪街道", "更楼街道", "梅城镇", "寿昌镇"],
            "桐庐县": ["城南街道", "桐君街道", "旧县街道", "凤川街道", "分水镇"],
            "淳安县": ["千岛湖镇", "文昌镇", "汾口镇", "姜家镇"],
        },
        "宁波市": {
            "海曙区": ["月湖街道", "南门街道", "江厦街道"],
            "鄞州区": ["首南街道", "钟公庙街道", "潘火街道"],
        },
        "温州市": {
            "鹿城区": ["五马街道", "松台街道", "滨江街道"],
        },
    },
}


@dataclass
class FourLevelQuery:
    """四级穿透检索统一查询对象（1省 / 2市 / 3区县 / 4乡镇街道）。"""

    province: Optional[str] = None
    city: Optional[str] = None
    county: Optional[str] = None
    town: Optional[str] = None
    keywords: str = ""
    admin_levels: list[int] = field(default_factory=lambda: [1, 2, 3, 4])
    within_days: int = 30
    max_items_per_source: int = 6

    def scope_label(self) -> str:
        parts = [p for p in (self.province, self.city, self.county, self.town) if p and p != "全国"]
        if not parts:
            return "全国范围"
        return " · ".join(parts)

    def to_scope_dict(self) -> dict[str, Optional[str]]:
        return {
            "province": self.province,
            "city": self.city,
            "county": self.county,
            "town": self.town,
        }


def quick_match_regions(keyword: str, limit: int = 8) -> list[dict[str, Optional[str]]]:
    """模糊快速定位（如输 '余杭' / '仁和' / '杭州' / '启航' 直接返回四级路径候选）。"""
    kw = (keyword or "").strip()
    if not kw:
        return []
    matches: list[dict[str, Optional[str]]] = []
    for prov, cities in REGION_TREE.items():
        if kw in prov:
            matches.append({"province": prov, "city": None, "county": None, "town": None, "label": prov})
        for city, counties in cities.items():
            if kw in city:
                matches.append({"province": prov, "city": city, "county": None, "town": None, "label": f"{prov} / {city}"})
            for county, towns in counties.items():
                if kw in county:
                    matches.append(
                        {"province": prov, "city": city, "county": county, "town": None, "label": f"{prov} / {city} / {county}"}
                    )
                for town in towns:
                    if kw in town:
                        matches.append(
                            {
                                "province": prov,
                                "city": city,
                                "county": county,
                                "town": town,
                                "label": f"{prov} / {city} / {county} / {town}",
                            }
                        )
    return matches[:limit]

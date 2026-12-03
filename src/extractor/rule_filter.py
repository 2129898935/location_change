"""第一级高召回规则漏斗：零成本过滤 98% 无关政务通知。"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

import yaml

from src.settings import get_settings


@dataclass
class FilterDecision:
    passed: bool
    reason: str
    pre_warning_hint: bool = False


class RuleFilter:
    def __init__(self, rules_path: Optional[Path] = None) -> None:
        cfg = get_settings()
        path = rules_path or (cfg.config_abs_dir / "filter_rules.yaml")
        raw = yaml.safe_load(path.read_text(encoding="utf-8")) if path.exists() else {}
        self.positive_keywords: list[str] = raw.get("positive_keywords", [])
        self.positive_regex: list[re.Pattern] = [
            re.compile(p) for p in raw.get("positive_regex", [])
        ]
        self.negative_title_keywords: list[str] = raw.get("negative_title_keywords", [])
        self.pre_warning_keywords: list[str] = raw.get("pre_warning_keywords", [])

    def check_title(self, title: str) -> FilterDecision:
        """列表页阶段按标题做快速预筛（只拦截明确强负向标题，保证高召回）。"""
        t = (title or "").strip()
        if "行政区划" not in t:
            for neg in self.negative_title_keywords:
                if neg in t:
                    return FilterDecision(passed=False, reason=f"title_negative:{neg}")
        return FilterDecision(passed=True, reason="title_ok")

    def check_document(self, title: str, text: str) -> FilterDecision:
        """详情页阶段结合标题与正文+附件文本做高召回筛选。"""
        t = (title or "").strip()
        full = f"{t}\n{text or ''}"

        # 1) 标题强负向且正文未出现“行政区划”直接过滤
        if "行政区划" not in t and "行政区划" not in full[:2000]:
            for neg in self.negative_title_keywords:
                if neg in t:
                    return FilterDecision(passed=False, reason=f"negative_title:{neg}")

        # 2) 必须命中正向词或正向正则
        matched_pos = None
        for kw in self.positive_keywords:
            if kw in full:
                matched_pos = f"kw:{kw}"
                break
        if matched_pos is None:
            for pat in self.positive_regex:
                m = pat.search(full)
                if m:
                    matched_pos = f"regex:{m.group(0)}"
                    break

        if matched_pos is None:
            return FilterDecision(passed=False, reason="no_positive_signal")

        # 3) 辅助判定是否为前置预警线索
        pre_warn = any(w in t for w in self.pre_warning_keywords)
        return FilterDecision(passed=True, reason=matched_pos, pre_warning_hint=pre_warn)


def load_filter_rules_dict(rules_path: Optional[Path] = None) -> dict[str, list[str]]:
    cfg = get_settings()
    path = rules_path or (cfg.config_abs_dir / "filter_rules.yaml")
    raw = yaml.safe_load(path.read_text(encoding="utf-8")) if path.exists() else {}
    return {
        "positive_keywords": list(raw.get("positive_keywords", [])),
        "positive_regex": list(raw.get("positive_regex", [])),
        "negative_title_keywords": list(raw.get("negative_title_keywords", [])),
        "pre_warning_keywords": list(raw.get("pre_warning_keywords", [])),
    }


def save_filter_rules_dict(data: dict[str, list[str]], rules_path: Optional[Path] = None) -> Path:
    cfg = get_settings()
    path = rules_path or (cfg.config_abs_dir / "filter_rules.yaml")
    clean = {
        "positive_keywords": [x.strip() for x in data.get("positive_keywords", []) if x and x.strip()],
        "positive_regex": [x.strip() for x in data.get("positive_regex", []) if x and x.strip()],
        "negative_title_keywords": [x.strip() for x in data.get("negative_title_keywords", []) if x and x.strip()],
        "pre_warning_keywords": [x.strip() for x in data.get("pre_warning_keywords", []) if x and x.strip()],
    }
    path.write_text(yaml.safe_dump(clean, allow_unicode=True, sort_keys=False), encoding="utf-8")
    return path


def append_negative_keyword(keyword: str, rules_path: Optional[Path] = None) -> bool:
    """将审核员驳回时反哺的噪音触发词写入 filter_rules.yaml。"""
    kw = (keyword or "").strip()
    if not kw:
        return False
    data = load_filter_rules_dict(rules_path)
    if kw in data["negative_title_keywords"]:
        return False
    data["negative_title_keywords"].append(kw)
    save_filter_rules_dict(data, rules_path)
    return True

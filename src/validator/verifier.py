"""三道防幻觉校验引擎：三级证据句溯源 + 限父级 12 位区划树对齐 + 跨源归并键生成。"""

from __future__ import annotations

import csv
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from loguru import logger
from rapidfuzz import fuzz

from src.models import AdminChangeEventExtract, EntityAction
from src.settings import get_settings


def _normalize_ws(text: str) -> str:
    return re.sub(r"\s+", "", text or "")


@dataclass
class VerificationResult:
    evidence_score: float
    verification_flag: str  # EVIDENCE_VERIFIED | NEEDS_MANUAL_VERIFY | LOW_EVIDENCE_RETRY
    dedup_key: str
    matched_codes_count: int


class AdminTreeMatcher:
    """限父级作用域的 12 位行政区划树挂载器（现网底表优先，公开国标表自动兜底）。"""

    def __init__(self, ref_dir: Optional[Path] = None) -> None:
        cfg = get_settings()
        self.ref_dir = ref_dir or cfg.reference_abs_dir
        # index: (parent_norm, name) -> code
        self._scoped_index: dict[tuple[str, str], str] = {}
        self._loaded_path: Optional[Path] = None
        self._load()

    def _load(self) -> None:
        candidates = [
            self.ref_dir / "prod_admin_tree_latest.csv",
            self.ref_dir / "mca_stats_code_12digit.csv",
        ]
        for path in candidates:
            if not path.exists():
                continue
            try:
                with path.open("r", encoding="utf-8-sig", newline="") as f:
                    reader = csv.DictReader(f)
                    for row in reader:
                        code = (row.get("code") or row.get("adcode") or row.get("现网主键ID") or "").strip()
                        name = (row.get("name") or row.get("标准名称") or "").strip()
                        parent = (
                            row.get("parent_name")
                            or row.get("county")
                            or row.get("上级名称")
                            or ""
                        ).strip()
                        if code and name:
                            self._scoped_index[(parent, name)] = code
                self._loaded_path = path
                logger.info(f"已加载行政区划底表 {path.name}（共 {len(self._scoped_index)} 条）")
                return
            except Exception as exc:
                logger.warning(f"加载区划底表失败 ({path.name}): {exc}")

        logger.info("未检测到现网/国标 CSV 底表，代码挂载暂以空值兜底（后续放入 data/reference/ 即自动生效）。")

    def match_entity(self, parent_name: Optional[str], entity_name: str) -> Optional[str]:
        if not self._scoped_index or not parent_name or not entity_name:
            return None
        exact = self._scoped_index.get((parent_name.strip(), entity_name.strip()))
        if exact:
            return exact
        # 同父级内高阈值模糊匹配（防一两字简称差异，绝不跨区县全局裸匹配）
        best_code = None
        best_score = 0.0
        for (p, n), code in self._scoped_index.items():
            if p != parent_name.strip():
                continue
            score = fuzz.ratio(entity_name.strip(), n)
            if score >= 88.0 and score > best_score:
                best_score = score
                best_code = code
        return best_code


class EventVerifier:
    def __init__(self, tree_matcher: Optional[AdminTreeMatcher] = None) -> None:
        self.tree = tree_matcher or AdminTreeMatcher()

    @staticmethod
    def score_evidence(evidence_quote: Optional[str], full_text: str) -> float:
        q = _normalize_ws(evidence_quote or "")
        src = _normalize_ws(full_text or "")
        if len(q) < 6 or not src:
            return 0.0
        return float(fuzz.partial_ratio(q, src))

    @staticmethod
    def build_dedup_key(event: AdminChangeEventExtract) -> str:
        prov = (event.province or "UNKNOWN").strip()
        county = (event.county or event.city or "UNKNOWN").strip()
        names = sorted({a.name.strip() for a in event.entity_actions if a.name.strip()})
        entities_part = "+".join(names) if names else "NONE"
        return f"{prov}_{county}_{entities_part}_{event.change_type.value}"

    def verify_event(
        self,
        event: AdminChangeEventExtract,
        full_text: str,
    ) -> VerificationResult:
        score = self.score_evidence(event.evidence_quote, full_text)
        if score >= 90.0:
            flag = "EVIDENCE_VERIFIED"
        elif score >= 75.0:
            flag = "NEEDS_MANUAL_VERIFY"
        else:
            flag = "LOW_EVIDENCE_RETRY"

        matched = 0
        for act in event.entity_actions:
            parent = act.parent_name or event.county or event.city
            code = self.tree.match_entity(parent, act.name)
            if code:
                act.matched_code = code
                matched += 1

        dedup_key = self.build_dedup_key(event)
        return VerificationResult(
            evidence_score=round(score, 2),
            verification_flag=flag,
            dedup_key=dedup_key,
            matched_codes_count=matched,
        )

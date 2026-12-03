"""Phase 3：120 篇历史政务文档双层（文档级 + 1:N 事件级）自动化回放评测脚本。"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.extractor.llm_extractor import LLMExtractor
from src.extractor.rule_filter import RuleFilter
from src.models import DocumentExtractionResult, DocumentStage
from src.settings import get_settings
from src.validator.verifier import EventVerifier


def _safe_div(num: float, den: float) -> float:
    return round(num / den, 4) if den > 0 else 0.0


def _event_signature(ev: dict[str, Any]) -> tuple[str, frozenset[str]]:
    county = (ev.get("county") or ev.get("city") or "").strip()
    names = {
        str(a.get("name") or "").strip()
        for a in (ev.get("entity_actions") or [])
        if str(a.get("name") or "").strip()
    }
    return county, frozenset(names)


def match_events_1_to_n(
    gold_events: list[dict[str, Any]],
    pred_events: list[dict[str, Any]],
) -> tuple[int, int, int, int, int]:
    """
    按 (county, entity_names) 交集对齐 1:N 原子事件，返回：
    (tp_events, fp_events, fn_events, field_hits, field_total)
    """
    used_pred: set[int] = set()
    tp = 0
    field_hits = 0
    field_total = 0

    for g in gold_events:
        g_county, g_names = _event_signature(g)
        best_idx = -1
        best_overlap = 0
        for idx, p in enumerate(pred_events):
            if idx in used_pred:
                continue
            p_county, p_names = _event_signature(p)
            if g_county and p_county and g_county != p_county:
                continue
            overlap = len(g_names & p_names)
            if overlap > best_overlap or (overlap == 0 and not g_names and g_county == p_county):
                best_overlap = overlap
                best_idx = idx

        if best_idx >= 0:
            used_pred.add(best_idx)
            tp += 1
            p = pred_events[best_idx]
            # 关键字段核验：change_type / involves_boundary_split
            for fld in ("change_type", "involves_boundary_split"):
                if fld in g and g[fld] is not None:
                    field_total += 1
                    if p.get(fld) == g[fld]:
                        field_hits += 1

    fp = len(pred_events) - len(used_pred)
    fn = len(gold_events) - tp
    return tp, fp, fn, field_hits, field_total


def evaluate_dataset(
    samples: list[dict[str, Any]],
    *,
    rule_only: bool = False,
) -> dict[str, Any]:
    rf = RuleFilter()
    verifier = EventVerifier()
    extractor = None if rule_only else LLMExtractor()

    doc_tp = doc_fp = doc_fn = doc_tn = 0
    stage_correct = 0
    ev_tp = ev_fp = ev_fn = 0
    field_hits = field_total = 0
    ev_total_checked = 0
    ev_evidence_ok = 0

    details: list[dict[str, Any]] = []

    for row in samples:
        sample_id = row.get("sample_id", "UNKNOWN")
        title = row.get("title", "")
        text = row.get("text", "")
        gold_is_change = bool(row.get("is_admin_change", False))
        gold_stage = row.get("document_stage", DocumentStage.IRRELEVANT.value)
        gold_events = row.get("events", [])

        rf_dec = rf.check_document(title, text)

        if rule_only:
            pred_is_change = rf_dec.passed
            pred_stage = (
                DocumentStage.PRE_WARNING.value
                if (rf_dec.passed and rf_dec.pre_warning_hint)
                else (DocumentStage.FORMAL_APPROVAL.value if rf_dec.passed else DocumentStage.IRRELEVANT.value)
            )
            pred_events: list[dict[str, Any]] = []
        else:
            if not rf_dec.passed:
                pred_is_change = False
                pred_stage = DocumentStage.IRRELEVANT.value
                pred_events = []
            else:
                res: DocumentExtractionResult
                res, _, _ = extractor.extract_document(  # type: ignore[union-attr]
                    title=title,
                    full_text=text,
                    province_hint=row.get("province"),
                    publish_date_hint=row.get("publish_date"),
                )
                pred_is_change = res.is_admin_change
                pred_stage = res.document_stage.value
                pred_events = [e.model_dump(mode="json") for e in res.events]
                for e_obj in res.events:
                    v = verifier.verify_event(e_obj, text)
                    ev_total_checked += 1
                    if v.evidence_score >= 75.0:
                        ev_evidence_ok += 1

        # 文档级混淆矩阵（以是否为行政区划变更判断；正式批复为正，无关与纯草案视口径统计）
        gold_pos = gold_is_change and gold_stage == DocumentStage.FORMAL_APPROVAL.value
        pred_pos = pred_is_change and pred_stage == DocumentStage.FORMAL_APPROVAL.value
        if gold_pos and pred_pos:
            doc_tp += 1
        elif not gold_pos and pred_pos:
            doc_fp += 1
        elif gold_pos and not pred_pos:
            doc_fn += 1
        else:
            doc_tn += 1

        if pred_stage == gold_stage:
            stage_correct += 1

        if not rule_only and (gold_events or pred_events):
            tp, fp, fn, fh, ft = match_events_1_to_n(gold_events, pred_events)
            ev_tp += tp
            ev_fp += fp
            ev_fn += fn
            field_hits += fh
            field_total += ft

        details.append(
            {
                "sample_id": sample_id,
                "gold_stage": gold_stage,
                "pred_stage": pred_stage,
                "rf_reason": rf_dec.reason,
                "gold_events_cnt": len(gold_events),
                "pred_events_cnt": len(pred_events),
            }
        )

    doc_recall = _safe_div(doc_tp, doc_tp + doc_fn)
    doc_precision = _safe_div(doc_tp, doc_tp + doc_fp)
    doc_f1 = _safe_div(2 * doc_precision * doc_recall, doc_precision + doc_recall)
    stage_acc = _safe_div(stage_correct, len(samples))

    ev_recall = _safe_div(ev_tp, ev_tp + ev_fn)
    ev_precision = _safe_div(ev_tp, ev_tp + ev_fp)
    ev_f1 = _safe_div(2 * ev_precision * ev_recall, ev_precision + ev_recall)
    field_acc = _safe_div(field_hits, field_total)
    evidence_rate = _safe_div(ev_evidence_ok, ev_total_checked) if ev_total_checked else 1.0

    report = {
        "mode": "rule_only" if rule_only else "full_pipeline_llm",
        "total_samples": len(samples),
        "document_level": {
            "tp": doc_tp,
            "fp": doc_fp,
            "fn": doc_fn,
            "tn": doc_tn,
            "recall": doc_recall,
            "precision": doc_precision,
            "f1": doc_f1,
            "stage_accuracy": stage_acc,
            "gates_passed": {
                "recall_ge_0.95": doc_recall >= 0.95,
                "precision_ge_0.85": doc_precision >= 0.85,
                "stage_acc_ge_0.95": stage_acc >= 0.95,
            },
        },
        "event_level_1_to_n": {
            "tp": ev_tp,
            "fp": ev_fp,
            "fn": ev_fn,
            "recall": ev_recall,
            "precision": ev_precision,
            "f1": ev_f1,
            "field_accuracy": field_acc,
            "evidence_verifiable_rate": evidence_rate,
            "gates_passed": {
                "event_recall_ge_0.92": ev_recall >= 0.92,
                "event_f1_ge_0.90": ev_f1 >= 0.90,
                "field_acc_ge_0.93": field_acc >= 0.93,
            },
        },
        "details": details,
    }
    return report


def main() -> None:
    cfg = get_settings()
    parser = argparse.ArgumentParser(description="120 篇历史政务文档双层自动化回放评测引擎")
    parser.add_argument(
        "--dataset",
        type=Path,
        default=cfg.data_abs_dir / "eval" / "eval_gov_notices_120.jsonl",
        help="JSONL 评测集路径",
    )
    parser.add_argument(
        "--rule-only",
        action="store_true",
        help="仅评测一级规则漏斗（零 LLM 成本，用于快速 CI 检查）",
    )
    parser.add_argument(
        "--out",
        type=Path,
        default=None,
        help="可选：保存 JSON 评测报告路径",
    )
    args = parser.parse_args()

    if not args.dataset.exists():
        print(f"[ERROR] 评测集不存在: {args.dataset}")
        sys.exit(1)

    samples = [
        json.loads(line)
        for line in args.dataset.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    report = evaluate_dataset(samples, rule_only=args.rule_only)
    print(json.dumps(report, ensure_ascii=False, indent=2))
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")


if __name__ == "__main__":
    main()

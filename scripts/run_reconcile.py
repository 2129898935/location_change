"""轨道 B：L1 国家基准代码表结构化 Tree-Diff 对账 CLI 入口。"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.reconciler.code_diff import TreeDiffReconciler
from src.settings import get_settings
from src.storage import init_db


def main() -> None:
    cfg = get_settings()
    parser = argparse.ArgumentParser(description="轨道 B：L1 国家基准代码表 Tree-Diff 对账引擎")
    parser.add_argument(
        "--prod-csv",
        type=Path,
        default=cfg.reference_abs_dir / "prod_admin_tree_latest.csv",
        help="公司现网区划底表 CSV 路径",
    )
    parser.add_argument(
        "--l1-csv",
        type=Path,
        default=cfg.reference_abs_dir / "mca_stats_code_12digit.csv",
        help="最新民政部/国标 12 位代码表 CSV 路径",
    )
    args = parser.parse_args()

    if not args.prod_csv.exists() or not args.l1_csv.exists():
        print(
            f"[INFO] 请先将两份 CSV 放入 {cfg.reference_abs_dir}：\n"
            f"  1) 现网底表: {args.prod_csv}\n"
            f"  2) L1国标表: {args.l1_csv}\n"
            "  必备表头: code,name,parent_code,level,province,city,county"
        )
        sys.exit(0)

    init_db()
    stats = TreeDiffReconciler().reconcile_to_db(args.prod_csv, args.l1_csv)
    print(json.dumps(stats, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()

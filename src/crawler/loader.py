"""加载 config/sources_registry.yaml 信源注册表。"""

from __future__ import annotations

from pathlib import Path
from typing import Optional

import yaml

from src.models import SourceConfig
from src.settings import get_settings


def load_sources(
    registry_path: Optional[Path] = None,
    enabled_only: bool = True,
    source_ids: Optional[list[str]] = None,
) -> list[SourceConfig]:
    cfg = get_settings()
    path = registry_path or (cfg.config_abs_dir / "sources_registry.yaml")
    if not path.exists():
        raise FileNotFoundError(f"信源配置文件不存在: {path}")

    raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    items = raw.get("sources", [])
    result: list[SourceConfig] = []
    id_set = set(source_ids) if source_ids else None

    for item in items:
        sc = SourceConfig.model_validate(item)
        if id_set is not None and sc.source_id not in id_set:
            continue
        if enabled_only and not sc.enabled:
            continue
        result.append(sc)
    return result


def upsert_source_in_yaml(source: SourceConfig, registry_path: Optional[Path] = None) -> Path:
    """将网页端手动录入的新信源写入（或更新）config/sources_registry.yaml。"""
    cfg = get_settings()
    path = registry_path or (cfg.config_abs_dir / "sources_registry.yaml")
    raw = yaml.safe_load(path.read_text(encoding="utf-8")) if path.exists() else {"schema_version": "1.0", "sources": []}
    items: list[dict] = raw.get("sources", [])

    entry = {
        "source_id": source.source_id,
        "name": source.name,
        "level": source.level,
        "admin_level": int(source.admin_level),
        "province": source.province,
        "city": source.city,
        "county": source.county,
        "town": source.town,
        "search_adapter": source.search_adapter,
        "trust_level": source.trust_level.value,
        "pipeline_track": source.pipeline_track,
        "fetch_mode": source.fetch_mode,
        "list_url": source.list_url,
        "list_selector": source.list_selector,
        "rate_limit_sec": [float(source.rate_limit_sec[0]), float(source.rate_limit_sec[1])],
        "verify_ssl": source.verify_ssl,
        "probe_note": source.probe_note or "网页端手动录入",
        "enabled": source.enabled,
    }

    replaced = False
    for idx, it in enumerate(items):
        if it.get("source_id") == source.source_id:
            items[idx] = entry
            replaced = True
            break
    if not replaced:
        items.append(entry)

    raw["sources"] = items
    path.write_text(yaml.safe_dump(raw, allow_unicode=True, sort_keys=False), encoding="utf-8")
    return path


def delete_source_in_yaml(source_id: str, registry_path: Optional[Path] = None) -> bool:
    """从 config/sources_registry.yaml 中删除指定 source_id。"""
    cfg = get_settings()
    path = registry_path or (cfg.config_abs_dir / "sources_registry.yaml")
    if not path.exists():
        return False
    raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    items: list[dict] = raw.get("sources", [])
    new_items = [it for it in items if it.get("source_id") != source_id]
    if len(new_items) == len(items):
        return False
    raw["sources"] = new_items
    path.write_text(yaml.safe_dump(raw, allow_unicode=True, sort_keys=False), encoding="utf-8")
    return True

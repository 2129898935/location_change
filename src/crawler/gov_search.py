"""中国政府网官方政策文件库 / 国务院公报标题定向检索器（零验证码，精准直出行政区划批复）。"""

from __future__ import annotations

import re
import urllib.parse
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Optional

import httpx
from loguru import logger

from src.crawler.fetcher import DEFAULT_HEADERS, sha256_text

GOV_SEARCH_API = "https://sousuo.www.gov.cn/search-gov/data"
TAG_CLEAN_RE = re.compile(r"<[^>]+>")


@dataclass
class GovSearchHit:
    title: str
    url: str
    url_sha256: str
    publish_date: Optional[str]
    document_number: Optional[str]
    category: str
    summary: str = ""


def _clean_html_tags(s: str) -> str:
    return " ".join(TAG_CLEAN_RE.sub(" ", s or "").split())


def _norm_date(s: Optional[str]) -> Optional[str]:
    if not s:
        return None
    m = re.search(r"(20\d{2})[.\-/](\d{1,2})[.\-/](\d{1,2})", s)
    if not m:
        return None
    return f"{int(m.group(1)):04d}-{int(m.group(2)):02d}-{int(m.group(3)):02d}"


def search_gov_admin_approvals(
    query: str = "行政区划",
    *,
    max_results: int = 15,
    title_only: bool = True,
    within_days: int = 30,
    timeout_sec: float = 12.0,
) -> list[GovSearchHit]:
    """
    调用中国政府网官方政策文件库检索接口，按标题精准召回近 within_days 天（默认 30 天 / 1 个月内）的行政区划批复。
    """
    today = date.today()
    min_date = today - timedelta(days=within_days) if within_days > 0 else None

    params = {
        "t": "zhengcelibrary",
        "q": query,
        "timetype": "timezd" if min_date else "timeqb",
        "mintime": min_date.strftime("%Y-%m-%d") if min_date else "",
        "maxtime": today.strftime("%Y-%m-%d") if min_date else "",
        "sort": "pubtime",
        "sortType": "1",
        "searchfield": "title" if title_only else "",
        "p": "1",
        "n": str(max(10, max_results)),
    }
    url = GOV_SEARCH_API + "?" + urllib.parse.urlencode(params)
    logger.info(f"[GOV_SEARCH] 检索中国政府网官方库: q='{query}', within_days={within_days}, title_only={title_only}")

    with httpx.Client(headers=DEFAULT_HEADERS, timeout=timeout_sec, verify=False, follow_redirects=True) as client:
        resp = client.get(url)
        resp.raise_for_status()
        payload = resp.json()

    vo = payload.get("searchVO") or {}
    cat_map = vo.get("catMap") or {}

    hits: list[GovSearchHit] = []
    seen_urls: set[str] = set()
    # 优先国务院公文(gongwen)、国务院公报(gongbao)、部门文件(bumenfile)
    for cat_key in ("gongwen", "gongbao", "bumenfile"):
        lst = (cat_map.get(cat_key) or {}).get("listVO") or []
        for item in lst:
            item_url = (item.get("url") or "").strip()
            if not item_url or item_url in seen_urls:
                continue
            title = _clean_html_tags(item.get("title") or "")
            if not title:
                continue
            pub_str = _norm_date(item.get("pubtimeStr"))
            # 后端硬校验发布时间：严禁混入超过 within_days 的历史旧文
            if min_date is not None:
                if not pub_str:
                    continue
                try:
                    pub_d = date.fromisoformat(pub_str)
                    if pub_d < min_date:
                        continue
                except ValueError:
                    continue
            seen_urls.add(item_url)
            hits.append(
                GovSearchHit(
                    title=title,
                    url=item_url,
                    url_sha256=sha256_text(item_url),
                    publish_date=pub_str,
                    document_number=(item.get("pcode") or "").strip() or None,
                    category=cat_key,
                    summary=_clean_html_tags(item.get("summary") or item.get("content") or ""),
                )
            )
            if len(hits) >= max_results:
                return hits

    return hits


if __name__ == "__main__":
    for kw in ("行政区划调整", "行政区划", "撤县设区"):
        res = search_gov_admin_approvals(kw, max_results=6)
        print(f"=== {kw} (hits={len(res)}) ===")
        for h in res:
            print(f"  [{h.category}] {h.publish_date} | {h.document_number or '-'} | {h.title[:55]} => {h.url}")

"""极速 31 省信源连通性体检脚本（30~45 秒测完全部 39 源：httpx 并发 + Playwright 单实例复用）。"""

from __future__ import annotations

import argparse
import concurrent.futures
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from bs4 import BeautifulSoup
from src.crawler.fetcher import DEFAULT_HEADERS, PoliteCrawler
from src.crawler.loader import load_sources
from src.models import SourceConfig
from src.storage import MonitorRepository, get_session, init_db


def _count_links(html: str, sc: SourceConfig) -> int:
    soup = BeautifulSoup(html, "lxml")
    anchors = soup.select(sc.list_selector) if sc.list_selector else soup.find_all("a", href=True)
    cnt = 0
    seen = set()
    for a in anchors:
        href = (a.get("href") or "").strip()
        title = " ".join((a.get("title") or a.get_text(" ", strip=True)).split())
        if not href or href.startswith(("javascript:", "#", "mailto:")):
            continue
        if "{" in href or "}" in href or "{" in title or "}" in title or len(title) < 6:
            continue
        if not sc.list_selector and not any(
            k in href.lower() for k in (".html", ".shtml", ".jhtml", "post_", "/art/", "/t20", "show-")
        ):
            continue
        if href not in seen:
            seen.add(href)
            cnt += 1
    return cnt


def _check_httpx_one(sc: SourceConfig, timeout_sec: float) -> tuple[SourceConfig, bool, int, str, int]:
    t0 = time.perf_counter()
    crawler = PoliteCrawler(timeout_sec=timeout_sec)
    try:
        items = crawler.fetch_list(sc, max_items=10)
        ms = int((time.perf_counter() - t0) * 1000)
        return sc, True, len(items), "", ms
    except Exception as exc:
        ms = int((time.perf_counter() - t0) * 1000)
        return sc, False, 0, str(exc)[:120], ms


def _check_playwright_batch(sources: list[SourceConfig], timeout_sec: float) -> list[tuple[SourceConfig, bool, int, str, int]]:
    results: list[tuple[SourceConfig, bool, int, str, int]] = []
    if not sources:
        return results

    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        return [(sc, False, 0, "未安装 playwright", 0) for sc in sources]

    with sync_playwright() as p:
        browser = None
        for channel in ("msedge", "chrome", None):
            try:
                kwargs = {"headless": True}
                if channel:
                    kwargs["channel"] = channel
                browser = p.chromium.launch(**kwargs)
                break
            except Exception:
                continue
        if browser is None:
            return [(sc, False, 0, "无法启动浏览器", 0) for sc in sources]

        context = browser.new_context(user_agent=DEFAULT_HEADERS["User-Agent"], ignore_https_errors=True)
        total = len(sources)

        for idx, sc in enumerate(sources, start=1):
            t0 = time.perf_counter()
            page = context.new_page()
            page.route("**/*.{png,jpg,jpeg,gif,webp,mp4,woff,woff2,css}", lambda route: route.abort())
            try:
                page.goto(sc.list_url, wait_until="domcontentloaded", timeout=int(timeout_sec * 1000))
                page.wait_for_timeout(800)
                html = page.content()
                cnt = _count_links(html, sc)
                ms = int((time.perf_counter() - t0) * 1000)
                tag = "[OK]   " if cnt > 0 else "[EMPTY]"
                print(f"  ({idx:2d}/{total}) {tag} {sc.source_id:20s} | {sc.province:8s} | {ms:5d}ms | links={cnt}", flush=True)
                results.append((sc, True, cnt, "", ms))
            except Exception as exc:
                ms = int((time.perf_counter() - t0) * 1000)
                err = str(exc).splitlines()[0][:100]
                print(f"  ({idx:2d}/{total}) [ERR]   {sc.source_id:20s} | {sc.province:8s} | {ms:5d}ms | {err}", flush=True)
                results.append((sc, False, 0, err, ms))
            finally:
                try:
                    page.close()
                except Exception:
                    pass

        browser.close()
    return results


def main() -> None:
    parser = argparse.ArgumentParser(description="极速 31 省信源连通性体检（仅测列表页，30~45 秒测完全量）")
    parser.add_argument("--timeout", type=float, default=10.0, help="单站超时秒数（默认 10s）")
    parser.add_argument("--workers", type=int, default=8, help="httpx 并发线程数（默认 8）")
    parser.add_argument("--no-db", action="store_true", help="仅终端打印，不回写 SQLite sources 表")
    args = parser.parse_args()

    t_start = time.perf_counter()
    sources = [s for s in load_sources(enabled_only=False) if s.pipeline_track == "UNSTRUCTURED_NOTICE"]
    httpx_sources = [s for s in sources if s.fetch_mode != "playwright"]
    pw_sources = [s for s in sources if s.fetch_mode == "playwright"]

    print(f"开始极速体检：共 {len(sources)} 个轨道 A 信源（httpx={len(httpx_sources)} 并发, playwright={len(pw_sources)} 复用单实例）...")

    all_res: list[tuple[SourceConfig, bool, int, str, int]] = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=args.workers) as ex:
        futs = [ex.submit(_check_httpx_one, sc, args.timeout) for sc in httpx_sources]
        for f in concurrent.futures.as_completed(futs):
            all_res.append(f.result())

    all_res.extend(_check_playwright_batch(pw_sources, args.timeout))
    all_res.sort(key=lambda x: (x[0].level, x[0].province, x[0].source_id))

    if not args.no_db:
        init_db()
        with get_session() as s:
            repo = MonitorRepository(s)
            for sc, ok, cnt, err, _ in all_res:
                repo.sync_source(sc)
                repo.record_source_run(sc.source_id, success=ok, fetched_count=cnt, error_msg=err or None)

    green = [r for r in all_res if r[1] and r[2] > 0]
    empty = [r for r in all_res if r[1] and r[2] == 0]
    failed = [r for r in all_res if not r[1]]

    print("\n" + "=" * 90)
    for sc, ok, cnt, err, ms in all_res:
        tag = "[OK]   " if (ok and cnt > 0) else ("[EMPTY]" if ok else "[ERR]  ")
        info = f"links={cnt:<3d}" if ok else err
        print(f"{tag} {sc.source_id:20s} | {sc.province:8s} | {sc.fetch_mode:10s} | {ms:5d}ms | {info}")
    print("=" * 90)
    print(
        f"体检完成（耗时 {time.perf_counter() - t_start:.1f}s）："
        f"绿灯有文章={len(green)} | 连通但0链接={len(empty)} | 失败/超时={len(failed)} | 总计={len(all_res)}"
    )


if __name__ == "__main__":
    main()

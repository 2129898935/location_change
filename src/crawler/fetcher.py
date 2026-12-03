"""轨道 A 礼貌采集器：httpx 主力 + Playwright 按需兜底 + 不可变快照落盘。"""

from __future__ import annotations

import hashlib
import random
import re
import time
import urllib.parse
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Optional

import httpx
from bs4 import BeautifulSoup
from loguru import logger

from src.models import SourceConfig
from src.settings import get_settings

DEFAULT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "zh-CN,zh;q=0.9",
}

DATE_PATTERN = re.compile(r"(20\d{2})[-/.年](\d{1,2})[-/.月](\d{1,2})")
ATTACHMENT_EXTS = (".pdf", ".docx", ".doc")

NAV_TITLE_BLACKLIST = (
    "登录",
    "个人中心",
    "政务服务",
    "新媒体矩阵",
    "网站地图",
    "联系我们",
    "工作机构",
    "机构职能",
    "领导之窗",
    "直属单位",
    "党中央国务院信息",
    "省委省政府信息",
    "学习贯彻",
    "无障碍",
    "办事指南",
    "互动交流",
    "信息公开指南",
    "返回顶部",
    "关于我们",
    "隐私声明",
    "网站声明",
    "版权声明",
    "双城经济圈",
    "政务公开目录",
)
NAV_URL_BLACKLIST = (
    "personalcenter",
    "/login",
    "article_list.shtml",
    "article_list.html",
    "list.shtml",
    "xxesdjszt",
    "/zwwb/",
    "wza.html",
    "sitemap",
)
ADMIN_TITLE_KEEP_HINTS = ("区划", "撤", "设", "更名", "批复", "街道", "镇", "乡", "公告", "公示", "公报", "通知")


def _is_likely_nav_link(title: str, full_url: str, generic_selector: bool = False) -> bool:
    """过滤官网首页的导航栏、登录入口、专题栏目页等明显非正文链接。"""
    t = (title or "").strip()
    u = (full_url or "").lower()

    if any(h in t for h in ADMIN_TITLE_KEEP_HINTS):
        return False
    if any(b in t for b in NAV_TITLE_BLACKLIST):
        return True
    if any(b in u for b in NAV_URL_BLACKLIST):
        return True
    if u.endswith(("/index.html", "/index.shtml", "/index.htm", "/")):
        return True
    if len(t) < 9:
        return True
    if generic_selector:
        has_article_pattern = any(
            k in u for k in (".html", ".shtml", ".jhtml", ".htm", "post_", "/art/", "/t20", "show-", "content_", "detail")
        )
        if not has_article_pattern:
            return True
    return False


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", errors="ignore")).hexdigest()


def extract_date_str(text: str) -> Optional[str]:
    m = DATE_PATTERN.search(text or "")
    if not m:
        return None
    y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
    if 1 <= mo <= 12 and 1 <= d <= 31:
        return f"{y:04d}-{mo:02d}-{d:02d}"
    return None


@dataclass
class ListItem:
    title: str
    url: str
    url_sha256: str
    publish_date: Optional[str] = None


@dataclass
class FetchedDetail:
    url: str
    url_sha256: str
    title: str
    publish_date: Optional[str]
    html: str
    snapshot_html_path: Path
    attachment_paths: list[Path] = field(default_factory=list)


class PoliteCrawler:
    """单域名限速、严禁绕过验证码/WAF 的礼貌采集器（支持 Playwright 浏览器实例复用）。"""

    def __init__(self, timeout_sec: float = 15.0) -> None:
        self.timeout_sec = timeout_sec
        self.settings = get_settings()
        self._pw = None
        self._browser = None
        self._pw_context = None

    def __enter__(self) -> "PoliteCrawler":
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        self.close()

    def close(self) -> None:
        """释放复用的 Playwright 浏览器与上下文。"""
        for obj in (self._pw_context, self._browser):
            if obj is not None:
                try:
                    obj.close()
                except Exception:
                    pass
        if self._pw is not None:
            try:
                self._pw.stop()
            except Exception:
                pass
        self._pw_context = None
        self._browser = None
        self._pw = None

    def _ensure_playwright_context(self):
        if self._pw_context is not None:
            return self._pw_context
        try:
            from playwright.sync_api import sync_playwright
        except ImportError as exc:
            raise RuntimeError(
                "当前站点需要 playwright 渲染，但未安装 playwright（请运行 `pip install playwright && playwright install chromium`）"
            ) from exc

        self._pw = sync_playwright().start()
        last_launch_err = None
        for channel in ("msedge", "chrome", None):
            try:
                kwargs = {"headless": True}
                if channel:
                    kwargs["channel"] = channel
                self._browser = self._pw.chromium.launch(**kwargs)
                break
            except Exception as exc:
                last_launch_err = exc
        if self._browser is None:
            self.close()
            raise RuntimeError(f"无法启动 Playwright 浏览器（已尝试 msedge/chrome/chromium）: {last_launch_err}")

        self._pw_context = self._browser.new_context(
            user_agent=DEFAULT_HEADERS["User-Agent"],
            ignore_https_errors=True,
        )
        return self._pw_context

    def _sleep_politely(self, source: SourceConfig) -> None:
        lo, hi = source.rate_limit_sec
        delay = random.uniform(max(0.5, lo), max(lo, hi))
        time.sleep(delay)

    def _http_get(self, url: str, verify_ssl: bool = True) -> httpx.Response:
        with httpx.Client(
            headers=DEFAULT_HEADERS,
            timeout=self.timeout_sec,
            follow_redirects=True,
            verify=verify_ssl,
        ) as client:
            resp = client.get(url)
            if resp.status_code in (403, 412, 429):
                raise RuntimeError(
                    f"BLOCKED_NEED_ALTERNATIVE: HTTP {resp.status_code} on {url}（遵循合规红线，不绕过 WAF）"
                )
            resp.raise_for_status()
            return resp

    def _fetch_html(self, url: str, source: SourceConfig) -> str:
        if source.fetch_mode == "playwright":
            return self._fetch_html_playwright(url)
        resp = self._http_get(url, verify_ssl=source.verify_ssl)
        resp.encoding = resp.encoding or resp.apparent_encoding or "utf-8"
        return resp.text

    def _fetch_html_playwright(self, url: str) -> str:
        context = self._ensure_playwright_context()
        page = context.new_page()
        try:
            page.route("**/*.{png,jpg,jpeg,gif,webp,mp4,woff,woff2}", lambda route: route.abort())
            page.goto(url, wait_until="domcontentloaded", timeout=int(self.timeout_sec * 1000))
            page.wait_for_timeout(900)
            return page.content()
        finally:
            try:
                page.close()
            except Exception:
                pass

    def fetch_list(self, source: SourceConfig, max_items: int = 30) -> list[ListItem]:
        """抓取信源列表页，提取待检文章链接（自动剔除导航栏/登录页/首页菜单）。"""
        logger.info(f"[{source.source_id}] 开始抓取列表页: {source.list_url} (mode={source.fetch_mode})")
        html = self._fetch_html(source.list_url, source)
        soup = BeautifulSoup(html, "lxml")

        raw_sel = (source.list_selector or "").strip()
        generic_selector = raw_sel.lower() in ("", "a")
        anchors = soup.select(raw_sel) if raw_sel else []
        if not anchors:
            anchors = soup.find_all("a", href=True)
            generic_selector = True

        items: list[ListItem] = []
        seen_urls: set[str] = set()

        for a in anchors:
            href = (a.get("href") or "").strip()
            title = " ".join((a.get("title") or a.get_text(" ", strip=True)).split())
            if not href or href.startswith(("javascript:", "#", "mailto:")):
                continue
            if "{" in href or "}" in href or "{" in title or "}" in title:
                continue
            if len(title) < 6:
                continue
            full_url = urllib.parse.urljoin(source.list_url, href)
            if full_url in seen_urls or full_url.rstrip("/") == source.list_url.rstrip("/"):
                continue
            if _is_likely_nav_link(title, full_url, generic_selector=generic_selector):
                continue

            seen_urls.add(full_url)
            # 尝试从父节点提取日期
            parent_text = a.parent.get_text(" ", strip=True) if a.parent else ""
            pub_date = extract_date_str(parent_text) or extract_date_str(full_url)
            items.append(
                ListItem(
                    title=title[:300],
                    url=full_url,
                    url_sha256=sha256_text(full_url),
                    publish_date=pub_date,
                )
            )
            if len(items) >= max_items:
                break

        logger.info(f"[{source.source_id}] 列表页解析到 {len(items)} 条候选链接")
        return items

    def fetch_detail_and_snapshot(
        self,
        source: SourceConfig,
        item: ListItem,
        download_attachments: bool = True,
        polite_wait: bool = True,
    ) -> FetchedDetail:
        """抓取详情页，保存不可变 HTML 与 PDF/DOCX 附件快照。"""
        if polite_wait:
            self._sleep_politely(source)

        html = self._fetch_html(item.url, source)
        day_dir = self.settings.snapshots_abs_dir / datetime.now().strftime("%Y%m%d")
        day_dir.mkdir(parents=True, exist_ok=True)
        short_hash = item.url_sha256[:10]
        prefix = f"{source.source_id.lower()}_{short_hash}"

        html_path = day_dir / f"{prefix}.html"
        html_path.write_text(html, encoding="utf-8", errors="ignore")

        soup = BeautifulSoup(html, "lxml")
        page_title = item.title
        if not page_title and soup.title and soup.title.string:
            page_title = " ".join(soup.title.string.split())
        pub_date = item.publish_date or extract_date_str(soup.get_text(" ", strip=True)[:1500])

        attachment_paths: list[Path] = []
        if download_attachments:
            attachment_paths = self.download_detail_attachments(
                source=source,
                page_url=item.url,
                html=html,
                snapshot_html_path=html_path,
            )

        return FetchedDetail(
            url=item.url,
            url_sha256=item.url_sha256,
            title=page_title,
            publish_date=pub_date,
            html=html,
            snapshot_html_path=html_path,
            attachment_paths=attachment_paths,
        )

    def download_detail_attachments(
        self,
        *,
        source: SourceConfig,
        page_url: str,
        html: str,
        snapshot_html_path: Path,
        max_attachments: int = 5,
    ) -> list[Path]:
        """按需下载详情页中的 PDF/DOCX 附件（仅在命中规则或短正文时触发）。"""
        soup = BeautifulSoup(html, "lxml")
        day_dir = snapshot_html_path.parent
        prefix = snapshot_html_path.stem
        attachment_paths: list[Path] = []
        att_idx = 0
        seen_att: set[str] = set()

        for a in soup.find_all("a", href=True):
            href = (a.get("href") or "").strip()
            lower = href.lower().split("?")[0]
            if not any(lower.endswith(ext) for ext in ATTACHMENT_EXTS):
                continue
            att_url = urllib.parse.urljoin(page_url, href)
            if att_url in seen_att:
                continue
            seen_att.add(att_url)
            att_idx += 1
            ext = Path(lower).suffix or ".pdf"
            try:
                resp = self._http_get(att_url, verify_ssl=source.verify_ssl)
                att_path = day_dir / f"{prefix}_att{att_idx}{ext}"
                att_path.write_bytes(resp.content)
                attachment_paths.append(att_path)
                logger.info(f"[{source.source_id}] 已下载附件快照: {att_path.name}")
            except Exception as exc:
                logger.warning(f"[{source.source_id}] 附件下载失败 ({att_url}): {exc}")
            if att_idx >= max_attachments:
                break
        return attachment_paths

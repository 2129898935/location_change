"""多模态政务文档解析器：trafilatura 正文 + pdfplumber 表格 + PyMuPDF + RapidOCR（含 HSV 自适应去红章）。"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

import pymupdf
import trafilatura
from bs4 import BeautifulSoup
from loguru import logger


@dataclass
class ParsedDocument:
    body_text: str
    attachments_text: str
    merged_text: str
    content_sha256: str
    parsed_text_path: Optional[Path] = None


class DocumentParser:
    PARSER_VERSION = "v1.1"

    def __init__(self) -> None:
        self._ocr_engine = None

    def _get_ocr(self):
        if self._ocr_engine is None:
            from rapidocr import RapidOCR

            self._ocr_engine = RapidOCR()
        return self._ocr_engine

    def extract_html_body(self, html: str) -> str:
        text = trafilatura.extract(
            html,
            include_tables=True,
            include_formatting=True,
            favor_recall=True,
        )
        if text and len(text.strip()) >= 30:
            return text.strip()

        # trafilatura 为空时的 BeautifulSoup 兜底
        soup = BeautifulSoup(html, "lxml")
        for tag in soup(["script", "style", "noscript", "header", "footer", "nav"]):
            tag.decompose()
        lines = [line.strip() for line in soup.get_text("\n").splitlines() if line.strip()]
        return "\n".join(lines)

    def _remove_red_stamp_if_available(self, img_bytes: bytes) -> Optional[bytes]:
        """若安装了 opencv-python-headless + numpy，执行 HSV 红色通道自适应去红章。"""
        try:
            import cv2
            import numpy as np
        except ImportError:
            return None

        arr = np.frombuffer(img_bytes, dtype=np.uint8)
        img = cv2.imdecode(arr, cv2.IMREAD_COLOR)
        if img is None:
            return None

        hsv = cv2.cvtColor(img, cv2.COLOR_BGR2HSV)
        mask1 = cv2.inRange(hsv, np.array([0, 70, 50]), np.array([12, 255, 255]))
        mask2 = cv2.inRange(hsv, np.array([165, 70, 50]), np.array([180, 255, 255]))
        red_mask = cv2.bitwise_or(mask1, mask2)
        cleaned = img.copy()
        cleaned[red_mask > 0] = (255, 255, 255)
        ok, buf = cv2.imencode(".png", cleaned)
        return buf.tobytes() if ok else None

    def ocr_image_bytes(self, img_bytes: bytes) -> str:
        ocr = self._get_ocr()
        result = ocr(img_bytes)
        texts, avg_score = self._parse_rapidocr_result(result)

        # 仅当首次 OCR 置信度偏低 (<0.80) 时触发 HSV 去红章二次比对
        if avg_score < 0.80:
            cleaned = self._remove_red_stamp_if_available(img_bytes)
            if cleaned is not None:
                res2 = ocr(cleaned)
                texts2, avg_score2 = self._parse_rapidocr_result(res2)
                if avg_score2 > avg_score and len("".join(texts2)) >= len("".join(texts)) * 0.8:
                    texts = texts2
        return "\n".join(texts)

    @staticmethod
    def _parse_rapidocr_result(result) -> tuple[list[str], float]:
        if result is None:
            return [], 0.0
        # RapidOCR v3 返回 RapidOCROutput(txts=..., scores=...)
        txts = getattr(result, "txts", None)
        scores = getattr(result, "scores", None)
        if txts is not None:
            txt_list = [str(t).strip() for t in txts if str(t).strip()]
            score_list = [float(s) for s in (scores or [])]
            avg = sum(score_list) / len(score_list) if score_list else 0.0
            return txt_list, avg
        # 兼容 tuple 格式
        if isinstance(result, tuple) and result[0]:
            txt_list = [str(row[1]).strip() for row in result[0] if len(row) >= 2]
            score_list = [float(row[2]) for row in result[0] if len(row) >= 3]
            avg = sum(score_list) / len(score_list) if score_list else 0.0
            return txt_list, avg
        return [], 0.0

    def extract_pdf(self, pdf_path: Path, max_ocr_pages: int = 8) -> str:
        parts: list[str] = []
        # 1) 优先 pdfplumber 提取 Markdown 表格
        try:
            import pdfplumber

            with pdfplumber.open(str(pdf_path)) as pdf:
                for idx, page in enumerate(pdf.pages[:20], start=1):
                    tables = page.extract_tables() or []
                    for tbl in tables:
                        rows = [
                            "| " + " | ".join((cell or "").replace("\n", " ").strip() for cell in row) + " |"
                            for row in tbl
                            if any(cell and str(cell).strip() for cell in row)
                        ]
                        if rows:
                            parts.append(f"[PDF第{idx}页表格]\n" + "\n".join(rows))
        except Exception as exc:
            logger.debug(f"pdfplumber 表格提取跳过 ({pdf_path.name}): {exc}")

        # 2) PyMuPDF 提取文本，若某页几乎无文本则转图走 RapidOCR（单文件上限 max_ocr_pages 页防卡死）
        doc = pymupdf.open(str(pdf_path))
        ocr_pages_done = 0
        try:
            for idx, page in enumerate(doc, start=1):
                txt = (page.get_text("text") or "").strip()
                if len(txt) >= 25:
                    parts.append(txt)
                elif ocr_pages_done < max_ocr_pages:
                    ocr_pages_done += 1
                    try:
                        pix = page.get_pixmap(dpi=180)
                        ocr_txt = self.ocr_image_bytes(pix.tobytes("png"))
                        if ocr_txt.strip():
                            parts.append(f"[PDF第{idx}页OCR]\n{ocr_txt.strip()}")
                    except Exception as exc:
                        logger.warning(f"PDF 第 {idx} 页 OCR 失败 ({pdf_path.name}): {exc}")
        finally:
            doc.close()

        return "\n\n".join(p for p in parts if p.strip())

    def extract_docx(self, docx_path: Path) -> str:
        import docx

        d = docx.Document(str(docx_path))
        lines = [p.text.strip() for p in d.paragraphs if p.text.strip()]
        for table in d.tables:
            for row in table.rows:
                cells = [c.text.strip().replace("\n", " ") for c in row.cells]
                if any(cells):
                    lines.append("| " + " | ".join(cells) + " |")
        return "\n".join(lines)

    def extract_attachment(self, path: Path) -> str:
        ext = path.suffix.lower()
        if ext == ".pdf":
            return self.extract_pdf(path)
        if ext == ".docx":
            return self.extract_docx(path)
        if ext in (".png", ".jpg", ".jpeg", ".bmp", ".webp"):
            return self.ocr_image_bytes(path.read_bytes())
        return ""

    def parse(
        self,
        *,
        html: Optional[str] = None,
        plain_text: Optional[str] = None,
        attachment_paths: Optional[list[Path]] = None,
        save_to: Optional[Path] = None,
    ) -> ParsedDocument:
        body = (plain_text or "").strip()
        if not body and html:
            body = self.extract_html_body(html)

        att_chunks: list[str] = []
        for p in attachment_paths or []:
            if not p.exists():
                continue
            try:
                txt = self.extract_attachment(p)
                if txt.strip():
                    att_chunks.append(f"【附件：{p.name}】\n{txt.strip()}")
            except Exception as exc:
                logger.warning(f"附件解析失败 ({p.name}): {exc}")

        attachments_text = "\n\n".join(att_chunks)
        merged = body
        if attachments_text:
            merged = f"{body}\n\n【附件内容】\n{attachments_text}".strip()

        content_hash = hashlib.sha256(merged.encode("utf-8", errors="ignore")).hexdigest()
        if save_to is not None:
            save_to.parent.mkdir(parents=True, exist_ok=True)
            save_to.write_text(merged, encoding="utf-8")

        return ParsedDocument(
            body_text=body,
            attachments_text=attachments_text,
            merged_text=merged,
            content_sha256=content_hash,
            parsed_text_path=save_to,
        )

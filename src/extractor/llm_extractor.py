"""第二级大模型 1:N 多事件结构化抽取器（长文分块 + 硅基流动/OpenAI 兼容 + 指数退避重试）。"""

from __future__ import annotations

import json
import re
import time
from typing import Optional

from loguru import logger
from openai import OpenAI

from src.models import (
    AdminChangeEventExtract,
    DocumentExtractionResult,
    DocumentStage,
)
from src.settings import get_settings

PROMPT_VERSION = "v1.1"

SYSTEM_PROMPT = """你是中国政务行政区划变更情报抽取专家。请阅读政务公告正文（及附件内容），严格输出 JSON 对象，不得包含任何 Markdown 代码块以外的多余解释。

【核心规则】
1. 仅监控“县级（区/县/县级市）”及“乡级（街道/镇/乡）”行政区划变更（撤县设区、撤县设市、撤乡设镇、撤镇设街、析置、合并、划转隶属、更名、政府驻地迁移）。道路/小区/桥梁更名、社区网格/学区划分、纯人事任免或财政通知一律判 is_admin_change=false, document_stage="IRRELEVANT", events=[]。
2. 严格区分公告阶段 document_stage：
   - "FORMAL_APPROVAL": 国务院/省政府/民政厅已正式批准的批复、决定、公告；
   - "PRE_WARNING": 征求意见稿、社会稳定风险评估公示、人大代表建议/政协提案答复、拟同意公示；
   - "IRRELEVANT": 非行政区划变更。
3. 支持一文多事件：若一份批复包含多项独立调整，必须在 events 数组中逐条拆出！
4. 严禁自行编造 12 位行政区划代码；原文未提及 effective_date 时填 null。
5. change_summary 必须为 50~120 字清晰可读的中文摘要，包含省市、变更对象和核心动作。
6. change_type 必须严格从以下 10 个枚举中选择：COUNTY_TO_DISTRICT | COUNTY_TO_CITY | TOWNSHIP_TO_TOWN | TOWN_TO_SUBDISTRICT | SPLIT_SUBDISTRICT | MERGE_TOWNSHIP | REASSIGN_JURISDICTION | RENAME | SEAT_RELOCATION | OTHER。
7. entity_actions 必须显式标出每个涉及区划的动作：CREATE | REVOKE | RENAME | MODIFY_BOUNDARY | TRANSFER_PARENT（部分村居划转时原乡镇保留，用 MODIFY_BOUNDARY 而非 REVOKE）。
8. evidence_quote 必须原封不动逐字摘录自原文关键句子，不得改写或总结。

【输出 JSON 结构】
{
  "is_admin_change": true,
  "document_stage": "FORMAL_APPROVAL",
  "approval_authority": "浙江省人民政府",
  "document_number": "浙政函〔2026〕105号",
  "publish_date": "2026-11-28",
  "events": [
    {
      "change_type": "TOWN_TO_SUBDISTRICT",
      "province": "浙江省",
      "city": "杭州市",
      "county": "萧山区",
      "change_summary": "浙江省政府批复同意撤销杭州市萧山区新街镇，设立新街街道，行政区域范围不变。",
      "cascade_children": false,
      "entity_actions": [
        {"action": "RENAME", "name": "新街镇", "level": "township", "parent_name": "萧山区"},
        {"action": "CREATE", "name": "新街街道", "level": "township", "parent_name": "萧山区", "seat_address": null, "villages_included": []}
      ],
      "involves_boundary_split": false,
      "boundary_description": null,
      "effective_date": null,
      "evidence_quote": "经省政府批准，同意撤销萧山区新街镇，设立新街街道……"
    }
  ]
}"""

SECTION_SPLIT_RE = re.compile(r"\n(?=(?:[一二三四五六七八九十]+、|关于同意|附件\s*\d))")


def split_long_document(text: str, max_chars: int = 4000, overlap: int = 200) -> list[str]:
    """超长政务公告按批复小节滑动分块，避免单次调用遗漏后半段事件。"""
    cleaned = (text or "").strip()
    if len(cleaned) <= max_chars:
        return [cleaned]

    sections = SECTION_SPLIT_RE.split(cleaned)
    chunks: list[str] = []
    buf = ""
    for sec in sections:
        if len(buf) + len(sec) + 1 <= max_chars:
            buf = f"{buf}\n{sec}".strip() if buf else sec
        else:
            if buf:
                chunks.append(buf)
                tail = buf[-overlap:] if overlap > 0 else ""
                buf = f"{tail}\n{sec}".strip()
            else:
                # 单节超长则硬切
                start = 0
                while start < len(sec):
                    end = min(len(sec), start + max_chars)
                    chunks.append(sec[start:end])
                    if end >= len(sec):
                        break
                    start = max(0, end - overlap)
                buf = ""
    if buf:
        chunks.append(buf)
    return chunks


def _extract_json_block(raw_text: str) -> str:
    txt = (raw_text or "").strip()
    if txt.startswith("```"):
        txt = re.sub(r"^```(?:json)?\s*", "", txt)
        txt = re.sub(r"\s*```$", "", txt)
    start = txt.find("{")
    end = txt.rfind("}")
    if start != -1 and end != -1 and end > start:
        return txt[start : end + 1]
    return txt


class LLMExtractor:
    def __init__(self) -> None:
        self.cfg = get_settings()
        self.client = OpenAI(
            api_key=self.cfg.llm_api_key,
            base_url=self.cfg.llm_base_url,
            timeout=self.cfg.llm_timeout_sec,
            max_retries=1,
        )

    def _call_once(self, messages: list[dict[str, str]]) -> tuple[dict, int]:
        t0 = time.perf_counter()
        extra_body = {}
        # 硅基流动/Qwen3 关闭思考模式，稳定输出 JSON
        if "siliconflow" in self.cfg.llm_base_url or "qwen3" in self.cfg.llm_model.lower():
            extra_body["enable_thinking"] = self.cfg.llm_enable_thinking

        kwargs = dict(
            model=self.cfg.llm_model,
            temperature=self.cfg.llm_temperature,
            response_format={"type": "json_object"},
            messages=messages,
        )
        if extra_body:
            kwargs["extra_body"] = extra_body

        resp = self.client.chat.completions.create(**kwargs)
        latency_ms = int((time.perf_counter() - t0) * 1000)
        content = resp.choices[0].message.content or "{}"
        parsed = json.loads(_extract_json_block(content))
        return parsed, latency_ms

    def _call_with_backoff(self, messages: list[dict[str, str]]) -> tuple[dict, int]:
        delays = [2, 6, 18]
        last_err: Optional[Exception] = None
        for attempt in range(max(1, self.cfg.llm_max_retries)):
            try:
                return self._call_once(messages)
            except Exception as exc:
                last_err = exc
                wait = delays[min(attempt, len(delays) - 1)]
                logger.warning(f"LLM 调用失败（第 {attempt + 1} 次）：{exc}，{wait}s 后重试...")
                if attempt + 1 < self.cfg.llm_max_retries:
                    time.sleep(wait)
        raise RuntimeError(f"LLM 重试 {self.cfg.llm_max_retries} 次后仍失败: {last_err}")

    def extract_document(
        self,
        *,
        title: str,
        full_text: str,
        publish_date_hint: Optional[str] = None,
        province_hint: Optional[str] = None,
    ) -> tuple[DocumentExtractionResult, str, int]:
        """抽取整篇文档，超长文档自动分块并合并去重。"""
        chunks = split_long_document(full_text)
        merged_events: list[AdminChangeEventExtract] = []
        seen_sigs: set[str] = set()
        total_latency = 0
        raw_jsons: list[dict] = []

        final_is_change = False
        final_stage = DocumentStage.IRRELEVANT
        approval_authority = None
        document_number = None
        publish_date = publish_date_hint

        for idx, chunk in enumerate(chunks, start=1):
            user_prompt = (
                f"【公告标题】{title}\n"
                f"【来源省份提示】{province_hint or '未知'}\n"
                f"【发布日期提示】{publish_date_hint or '未知'}\n"
                f"【分块】第 {idx}/{len(chunks)} 段\n"
                f"【正文与附件内容】\n{chunk}"
            )
            parsed_dict, latency = self._call_with_backoff(
                [
                    {"role": "system", "content": SYSTEM_PROMPT},
                    {"role": "user", "content": user_prompt},
                ]
            )
            total_latency += latency
            raw_jsons.append(parsed_dict)

            result = DocumentExtractionResult.model_validate(parsed_dict)
            if result.is_admin_change and result.document_stage != DocumentStage.IRRELEVANT:
                final_is_change = True
                if result.document_stage == DocumentStage.FORMAL_APPROVAL:
                    final_stage = DocumentStage.FORMAL_APPROVAL
                elif final_stage == DocumentStage.IRRELEVANT:
                    final_stage = result.document_stage

            approval_authority = approval_authority or result.approval_authority
            document_number = document_number or result.document_number
            publish_date = result.publish_date or publish_date

            for ev in result.events:
                if not ev.province and province_hint and province_hint != "全国":
                    ev.province = province_hint
                names = sorted({a.name for a in ev.entity_actions})
                sig = f"{ev.province}|{ev.county}|{ev.change_type.value}|{','.join(names)}"
                if sig not in seen_sigs:
                    seen_sigs.add(sig)
                    merged_events.append(ev)

        combined = DocumentExtractionResult(
            is_admin_change=final_is_change and len(merged_events) > 0,
            document_stage=final_stage if (final_is_change and merged_events) else DocumentStage.IRRELEVANT,
            approval_authority=approval_authority,
            document_number=document_number,
            publish_date=publish_date,
            events=merged_events,
        )
        return combined, json.dumps(raw_jsons, ensure_ascii=False), total_latency

    def retry_evidence_quote(self, full_text: str, summary: str) -> Optional[str]:
        """当首次抽取的 evidence_quote 匹配度 < 75 时，触发单次自我纠正重抽。"""
        user_prompt = (
            f"请从下面原文中**逐字原封不动**摘录一句最能证明该变更摘要的原文句子，只输出 JSON "
            f'{{"evidence_quote": "..."}}，严禁改写哪怕一个标点。\n'
            f"【变更摘要】{summary}\n"
            f"【原文】\n{full_text[:4000]}"
        )
        try:
            parsed, _ = self._call_once(
                [
                    {"role": "system", "content": "你是原文证据句精确定位助手，严格输出 JSON。"},
                    {"role": "user", "content": user_prompt},
                ]
            )
            quote = parsed.get("evidence_quote")
            return str(quote).strip() if quote else None
        except Exception as exc:
            logger.debug(f"证据句二次定位失败: {exc}")
            return None

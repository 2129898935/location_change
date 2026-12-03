"""全链路统一 Pydantic v2 数据模型契约（1:N 多事件建模 + 双向契约）。"""

from enum import StrEnum
from typing import Optional

from pydantic import BaseModel, Field, field_validator


class TrustLevel(StrEnum):
    AUTHORITATIVE_NATIONAL = "AUTHORITATIVE_NATIONAL"
    AUTHORITATIVE_PROVINCIAL = "AUTHORITATIVE_PROVINCIAL"
    AUTHORITATIVE_MUNICIPAL = "AUTHORITATIVE_MUNICIPAL"
    AUTHORITATIVE_COUNTY = "AUTHORITATIVE_COUNTY"
    AUTHORITATIVE_TOWNSHIP = "AUTHORITATIVE_TOWNSHIP"
    MEDIA_CLUE = "MEDIA_CLUE"


class DocumentStage(StrEnum):
    FORMAL_APPROVAL = "FORMAL_APPROVAL"  # 正式批复/公告
    PRE_WARNING = "PRE_WARNING"          # 征求意见/稳评/建议等前置线索
    IRRELEVANT = "IRRELEVANT"            # 与行政区划变更无关


# 兼容旧名称引用
NoticeStage = DocumentStage


class RawDocStatus(StrEnum):
    RAW = "RAW"
    FILTERED = "FILTERED"
    EXTRACTED = "EXTRACTED"
    EXTRACTION_FAILED = "EXTRACTION_FAILED"


class EventStatus(StrEnum):
    PRE_WARNING = "PRE_WARNING"
    PENDING_REVIEW = "PENDING_REVIEW"
    PENDING_HOLD = "PENDING_HOLD"
    APPROVED = "APPROVED"
    REJECTED = "REJECTED"
    EXPORTED = "EXPORTED"
    SUPERSEDED = "SUPERSEDED"


class ChangeType(StrEnum):
    COUNTY_TO_DISTRICT = "COUNTY_TO_DISTRICT"        # 撤县设区
    COUNTY_TO_CITY = "COUNTY_TO_CITY"                # 撤县设市
    TOWNSHIP_TO_TOWN = "TOWNSHIP_TO_TOWN"            # 撤乡设镇
    TOWN_TO_SUBDISTRICT = "TOWN_TO_SUBDISTRICT"      # 撤镇/乡设街道
    SPLIT_SUBDISTRICT = "SPLIT_SUBDISTRICT"          # 析置（一拆多）
    MERGE_TOWNSHIP = "MERGE_TOWNSHIP"                # 合并（多合一）
    REASSIGN_JURISDICTION = "REASSIGN_JURISDICTION"  # 划转隶属关系
    RENAME = "RENAME"                                # 整体更名
    SEAT_RELOCATION = "SEAT_RELOCATION"              # 政府驻地迁移
    OTHER = "OTHER"


class EntityActionType(StrEnum):
    CREATE = "CREATE"                    # 新设
    REVOKE = "REVOKE"                    # 撤销
    RENAME = "RENAME"                    # 整建制更名/撤镇设街
    MODIFY_BOUNDARY = "MODIFY_BOUNDARY"  # 保留原建制仅切出/划入部分村居
    TRANSFER_PARENT = "TRANSFER_PARENT"  # 隶属上级划转


class EntityAction(BaseModel):
    """单个行政区划实体的显式处置动作。"""

    action: EntityActionType = Field(..., description="实体动作枚举")
    name: str = Field(..., description="行政区划标准名称")
    level: str = Field(
        default="township",
        description="层级：province | city | county | township | village",
    )
    parent_name: Optional[str] = Field(default=None, description="所属上级区划名称")
    matched_code: Optional[str] = Field(
        default=None,
        description="后端字典树自动挂载的现网/国标12位代码（严禁模型自行编造）",
    )
    seat_address: Optional[str] = Field(default=None, description="政府/办事处驻地地址")
    villages_included: list[str] = Field(
        default_factory=list,
        description="涉及划入或管辖的村/社区居委会明细",
    )

    @field_validator("action", mode="before")
    @classmethod
    def _normalize_action(cls, v):
        if isinstance(v, EntityActionType):
            return v
        s = str(v or "").strip().upper()
        alias = {
            "ADD": "CREATE",
            "ESTABLISH": "CREATE",
            "NEW": "CREATE",
            "DELETE": "REVOKE",
            "ABOLISH": "REVOKE",
            "CANCEL": "REVOKE",
            "REMOVE": "REVOKE",
            "SPLIT": "MODIFY_BOUNDARY",
            "ADJUST_BOUNDARY": "MODIFY_BOUNDARY",
            "BOUNDARY_ADJUST": "MODIFY_BOUNDARY",
            "TRANSFER": "TRANSFER_PARENT",
            "REASSIGN": "TRANSFER_PARENT",
        }
        s = alias.get(s, s)
        valid = {e.value for e in EntityActionType}
        return s if s in valid else EntityActionType.MODIFY_BOUNDARY.value


class AdminChangeEventExtract(BaseModel):
    """单条原子行政区划变更事件（支持一文多事、部分划转与导师4列摘要）。"""

    change_type: ChangeType = Field(default=ChangeType.OTHER, description="变更动作枚举")
    province: Optional[str] = Field(default=None, description="省/自治区/直辖市")
    city: Optional[str] = Field(default=None, description="地级市/自治州")
    county: Optional[str] = Field(default=None, description="区/县/县级市")
    change_summary: str = Field(
        default="",
        description="50~120字高可读中文变更摘要（须包含省市、对象与核心变更动作）",
    )
    cascade_children: bool = Field(
        default=False,
        description="县级区划变更是否级联影响下属所有乡镇父级编码",
    )
    entity_actions: list[EntityAction] = Field(
        default_factory=list,
        description="显式实体动作列表",
    )
    involves_boundary_split: bool = Field(
        default=False,
        description="是否涉及空间边界切分/合并（需要GIS改图）",
    )
    boundary_description: Optional[str] = Field(
        default=None,
        description="四至边界或范围文字描述",
    )
    effective_date: Optional[str] = Field(
        default=None,
        description="正式生效/挂牌日期 YYYY-MM-DD，原文未提及则填 null",
    )
    evidence_quote: Optional[str] = Field(
        default=None,
        description="必须原封不动逐字摘录自原文的关键证据句，不得改写",
    )

    @field_validator("change_type", mode="before")
    @classmethod
    def _normalize_change_type(cls, v):
        if isinstance(v, ChangeType):
            return v
        s = str(v or "").strip().upper()
        alias = {
            "BOUNDARY_SPLIT": "SPLIT_SUBDISTRICT",
            "SPLIT": "SPLIT_SUBDISTRICT",
            "SPLIT_TOWNSHIP": "SPLIT_SUBDISTRICT",
            "MERGE": "MERGE_TOWNSHIP",
            "MERGE_SUBDISTRICT": "MERGE_TOWNSHIP",
            "TRANSFER": "REASSIGN_JURISDICTION",
            "REASSIGN": "REASSIGN_JURISDICTION",
            "RELOCATE": "SEAT_RELOCATION",
        }
        s = alias.get(s, s)
        valid = {e.value for e in ChangeType}
        return s if s in valid else ChangeType.OTHER.value


class DocumentExtractionResult(BaseModel):
    """单篇政务公告的大模型 1:N 结构化抽取输出 Schema。"""

    is_admin_change: bool = Field(..., description="是否属于县级或乡镇/街道级行政区划变更")
    document_stage: DocumentStage = Field(..., description="公告阶段")
    approval_authority: Optional[str] = Field(default=None, description="批复机关")
    document_number: Optional[str] = Field(default=None, description="发文字号，如 浙政函〔2026〕105号")
    publish_date: Optional[str] = Field(default=None, description="公告发布日期 YYYY-MM-DD")
    events: list[AdminChangeEventExtract] = Field(
        default_factory=list,
        description="文档包含的原子行政区划变更事件列表（可为多条）",
    )


class SourceConfig(BaseModel):
    """config/sources_registry.yaml 中单条信源配置契约（兼容四级行政穿透字段）。"""

    source_id: str
    name: str
    level: str = "L2"
    admin_level: int = 1  # 0=国家基准, 1=省, 2=市, 3=区县, 4=乡镇/街道
    province: str = "全国"
    city: Optional[str] = None
    county: Optional[str] = None
    town: Optional[str] = None
    search_adapter: Optional[str] = None
    trust_level: TrustLevel = TrustLevel.AUTHORITATIVE_PROVINCIAL
    pipeline_track: str = "UNSTRUCTURED_NOTICE"
    fetch_mode: str = "httpx"
    list_url: str
    list_selector: str = ""
    date_selector: str = ""
    rate_limit_sec: tuple[float, float] = (3.0, 8.0)
    verify_ssl: bool = True
    fallback_source_id: Optional[str] = None
    probe_note: str = ""
    enabled: bool = False


class AliasRuleType(StrEnum):
    DIRECT_RENAME = "DIRECT_RENAME"
    CONDITIONAL_BY_CHILD = "CONDITIONAL_BY_CHILD"
    SPLIT_AMBIGUOUS = "SPLIT_AMBIGUOUS"


class AliasRule(BaseModel):
    """课题一 -> 课题二 正向映射规则（强制绑定父级作用域）。"""

    rule_id: str
    event_id: str
    rule_type: AliasRuleType
    level: str = "township"
    parent_adcode: Optional[str] = None
    parent_name: Optional[str] = None
    old_name: str
    new_name: Optional[str] = None
    child_mapping: list[dict] = Field(default_factory=list)
    candidates: list[dict] = Field(default_factory=list)
    effective_date: Optional[str] = None


class AliasRulesContract(BaseModel):
    schema_version: str = "1.0"
    rules_version: str
    generated_at: str
    rules: list[AliasRule] = Field(default_factory=list)


class UnknownAdminSignal(BaseModel):
    """课题二 -> 课题一 反向未知街道突增线索。"""

    signal_id: str
    province: str
    city: str
    district: str
    unknown_township: str
    hit_count: int = 1
    first_seen_at: str
    masked_samples: list[str] = Field(default_factory=list)
    status: str = "OPEN"

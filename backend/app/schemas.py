import re
from typing import Annotated, Any, Literal

from pydantic import BaseModel, Field, StringConstraints, field_validator, model_validator

# Ceiling for one poster's reference images. The workbench itself does not cap the picker;
# this is only the server-side guard against runaway payloads.
MAX_REFERENCE_ASSETS = 15


def _normalize_unified_reference_ids(value: Any) -> Any:
    if value is None or not isinstance(value, (list, tuple)):
        return value
    ids = [str(item).strip() for item in value]
    if any(not item for item in ids):
        raise ValueError("参考图 ID 不能为空")
    if len(set(ids)) != len(ids):
        raise ValueError("参考图不能重复")
    return ids

ImageModel = Literal[
    "gpt-image-2.5-sunburst",
    "gemini-3-pro-image",
    "gemini-3.1-flash-image",
    "seedream-5-pro-image-to-image",
    "seedream-5.5-image-to-image",
    "minimax-h3-image-edit",
    # Legacy workbench id kept so tasks created before the gateway rollout still load.
    "minimax-h3-image",
]

# Legacy workbench id -> the model name the core-ai gateway publishes.
IMAGE_MODEL_ALIASES: dict[str, str] = {"minimax-h3-image": "minimax-h3-image-edit"}


def gateway_model_name(image_model: str | None) -> str:
    """Resolve a stored workbench id to the name sent to the gateway."""
    model = str(image_model or "").strip()
    return IMAGE_MODEL_ALIASES.get(model, model)


class BrandColor(BaseModel):
    hex: str = Field(pattern=r"^#[0-9A-Fa-f]{6}$")

    @field_validator("hex", mode="before")
    @classmethod
    def normalize_hex(cls, value: Any) -> str:
        text = str(value or "").strip().upper()
        if not re.fullmatch(r"#[0-9A-F]{6}", text):
            raise ValueError("颜色必须是六位 HEX")
        return text

class DuplicateBrandRequest(BaseModel):
    name: str = Field(default="", max_length=80)
    platform_id: str = Field(default="", max_length=64)
    placement_id: str = Field(default="", max_length=64)

    @field_validator("name", "platform_id", "placement_id", mode="before")
    @classmethod
    def strip_duplicate_text(cls, value: Any) -> str:
        return str(value or "").strip()


class StyleFields(BaseModel):
    palette_notes: str = Field(default="", max_length=4000)
    typography: str = Field(min_length=1, max_length=4000)
    subject_style: str = Field(min_length=1, max_length=4000)
    background: str = Field(min_length=1, max_length=4000)
    layout: str = Field(default="重点清晰、层级明确，正文不遮挡关键主体", max_length=4000)
    decoration: str = Field(default="", max_length=4000)
    identity: str = Field(default="", max_length=4000)
    restrictions: str = Field(default="", max_length=6000)

    @field_validator("*", mode="before")
    @classmethod
    def strip_style_text(cls, value: Any) -> str:
        return str(value or "").strip()


class BrandRulesUpdate(BaseModel):
    version: int = Field(ge=1)
    copy_accuracy: str = Field(min_length=1, max_length=4000)
    asset_usage: str = Field(min_length=1, max_length=4000)
    logo_usage: str = Field(min_length=1, max_length=4000)
    readability: str = Field(min_length=1, max_length=4000)

    @field_validator("copy_accuracy", "asset_usage", "logo_usage", "readability", mode="before")
    @classmethod
    def strip_rules_text(cls, value: Any) -> str:
        return str(value or "").strip()


class BrandUpdate(BaseModel):
    name: str = Field(min_length=1, max_length=80)
    short_name: str = Field(default="", max_length=40)
    summary: str = Field(default="", max_length=500)
    platform_id: str = Field(default="", max_length=64)
    placement_id: str = Field(default="", max_length=64)
    # Logos belong to the merchant (`/brand-logos`), so a style update no longer carries them.
    colors: list[BrandColor] = Field(default_factory=list, max_length=6)
    # Legacy fields remain accepted while existing records and clients migrate.
    platform: str = Field(default="", max_length=40)
    note: str = Field(default="", max_length=4000)
    layout_guide: str = Field(default="", max_length=20000)
    background_guide: str = Field(default="", max_length=20000)
    schema_version: Literal[1, 2] = 1
    style_fields: StyleFields | None = None
    logo_keywords: list[str] = Field(default_factory=list, max_length=20)
    is_default: bool = False
    cover_asset_id: str | None = Field(default=None, max_length=128)

    @model_validator(mode="after")
    def validate_guides(self):
        if self.schema_version == 2 or self.style_fields is not None:
            self.schema_version = 2
        elif not self.layout_guide or not self.background_guide:
            raise ValueError("品牌排版指南和背景指南不能为空")
        return self

    @field_validator(
        "name",
        "short_name",
        "summary",
        "platform_id",
        "placement_id",
        "platform",
        "note",
        "layout_guide",
        "background_guide",
        mode="before",
    )
    @classmethod
    def strip_text(cls, value: Any) -> str:
        if value is None:
            return ""
        return str(value).strip()

    @field_validator("logo_keywords")
    @classmethod
    def normalize_logo_keywords(cls, value: list[str]) -> list[str]:
        seen: set[str] = set()
        result: list[str] = []
        for item in value:
            text = str(item).strip().lower()
            if text and text not in seen:
                seen.add(text)
                result.append(text)
        return result


WorkspaceTitle = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]


class WholeImageWorkspaceTitle(BaseModel):
    title: WorkspaceTitle


class WholeImageTaskCreate(BaseModel):
    image_model: ImageModel = "gpt-image-2.5-sunburst"
    prompt: str = Field(min_length=1, max_length=5000)
    prompt_optimized: bool = False
    ratio: Literal["1:1", "9:16", "4:5", "16:9", "3:4", "4:3"] = "9:16"
    product_asset_ids: list[str] = Field(default_factory=list, max_length=MAX_REFERENCE_ASSETS)
    reference_asset_ids: list[str] | None = Field(default=None, max_length=MAX_REFERENCE_ASSETS)
    brand_id: str | None = Field(default=None, max_length=64)
    brand_mode: Literal["preset", "reference", "none"] | None = None
    logo_asset_id: str | None = Field(default=None, max_length=128)
    style_reference_asset_ids: list[str] = Field(default_factory=list, max_length=3)
    candidate_count: int = Field(default=3, ge=1, le=6)
    candidate_batch_id: str | None = Field(default=None, max_length=128)
    generation_workspace_id: str | None = Field(default=None, min_length=1, max_length=128)
    workspace_title: WorkspaceTitle | None = None
    candidate_index: int = Field(default=0, ge=0, le=5)
    platform_id: str | None = Field(default=None, max_length=64)
    placement_id: str | None = Field(default=None, max_length=64)
    include_store_address: bool = False
    include_store_phone: bool = False
    store_place_id: str | None = Field(default=None, max_length=128)

    @field_validator("brand_id", mode="before")
    @classmethod
    def normalize_whole_brand_id(cls, value: Any) -> str | None:
        if value is None:
            return None
        text = str(value).strip().lower()
        return text or None

    @field_validator("prompt", mode="before")
    @classmethod
    def normalize_whole_prompt(cls, value: Any) -> str:
        if value is None:
            return ""
        return str(value).strip()

    @field_validator("logo_asset_id", mode="before")
    @classmethod
    def normalize_logo_asset_id(cls, value: Any) -> str | None:
        text = str(value or "").strip()
        return text or None

    @field_validator("reference_asset_ids", mode="before")
    @classmethod
    def normalize_reference_assets(cls, value: Any) -> Any:
        return _normalize_unified_reference_ids(value)


class SeriesModelGroup(BaseModel):
    image_model: ImageModel = "gpt-image-2.5-sunburst"
    group_count: int = Field(default=1, ge=1, le=6)


class PosterSeriesRunCreate(BaseModel):
    """One submission of a poster-series round.

    ``image_groups`` selects one or more image models and how many independent groups
    each model should plan. The page count comes from the user requirement unless an
    operator passes ``pages_per_group`` explicitly in the workbench.
    """

    submit_id: str = Field(min_length=8, max_length=128)
    prompt: str = Field(min_length=1, max_length=5000)
    prompt_optimized: bool = False
    ratio: Literal["1:1", "9:16", "4:5", "16:9", "3:4", "4:3"] | None = None
    product_asset_ids: list[str] = Field(default_factory=list, max_length=MAX_REFERENCE_ASSETS)
    reference_asset_ids: list[str] | None = Field(default=None, max_length=MAX_REFERENCE_ASSETS)
    brand_id: str | None = Field(default=None, max_length=64)
    brand_mode: Literal["preset", "reference", "none"] | None = None
    logo_asset_id: str | None = Field(default=None, max_length=128)
    logo_position: Literal["top-left", "top-right", "bottom-left", "bottom-right"] | None = None
    style_reference_asset_ids: list[str] = Field(default_factory=list, max_length=3)
    image_groups: list[SeriesModelGroup] = Field(min_length=1, max_length=8)
    pages_per_group: int | None = Field(default=None, ge=2, le=12)
    auto_generate_interiors: bool = True
    workspace_title: WorkspaceTitle | None = None
    platform_id: str | None = Field(default=None, max_length=64)
    placement_id: str | None = Field(default=None, max_length=64)
    include_store_address: bool = False
    include_store_phone: bool = False
    store_place_id: str | None = Field(default=None, max_length=128)

    @field_validator("brand_id", mode="before")
    @classmethod
    def normalize_series_brand_id(cls, value: Any) -> str | None:
        if value is None:
            return None
        text = str(value).strip().lower()
        return text or None

    @field_validator("prompt", mode="before")
    @classmethod
    def normalize_series_prompt(cls, value: Any) -> str:
        return "" if value is None else str(value).strip()

    @field_validator("logo_asset_id", mode="before")
    @classmethod
    def normalize_series_logo_asset_id(cls, value: Any) -> str | None:
        text = str(value or "").strip()
        return text or None

    @field_validator("reference_asset_ids", mode="before")
    @classmethod
    def normalize_series_reference_assets(cls, value: Any) -> Any:
        return _normalize_unified_reference_ids(value)


class SeriesInteriorsRequest(BaseModel):
    cover_version_id: str = Field(min_length=1, max_length=128)
    cover_output_id: str | None = Field(default=None, max_length=128)


class SeriesContentRef(BaseModel):
    asset_id: str = Field(min_length=1, max_length=128)
    target: str = Field(default="", max_length=1000)


class SeriesHtmlSaveRequest(BaseModel):
    """One canvas exported by the isolated HTML editor and saved as a page version."""

    source_version_id: str = Field(min_length=1, max_length=128)
    # Both are required: the version/output pair is the compare-and-set guard and the
    # artifact proves the editor was opened from this page's replacement result.
    expected_output_id: str = Field(min_length=1, max_length=128)
    artifact_id: str = Field(min_length=1, max_length=128)
    session_id: str = Field(min_length=8, max_length=128)
    png_base64: str = Field(min_length=1, max_length=40_000_000)
    width: int = Field(ge=1, le=100_000)
    height: int = Field(ge=1, le=100_000)
    content_refs: list[SeriesContentRef] = Field(default_factory=list, max_length=50)


class OriginalReplacementItem(BaseModel):
    target: str = Field(default="", max_length=1000)
    asset_id: str = Field(min_length=1, max_length=128)

    @field_validator("target", "asset_id", mode="before")
    @classmethod
    def strip_text(cls, value: Any) -> str:
        return str(value or "").strip()


class OriginalReplacementInput(BaseModel):
    source_asset_id: str = Field(min_length=1, max_length=128)
    replacements: list[OriginalReplacementItem] = Field(default_factory=list, max_length=5)
    split_all_elements: bool = False

    @field_validator("source_asset_id", mode="before")
    @classmethod
    def strip_source(cls, value: Any) -> str:
        return str(value or "").strip()


class WholeImageOriginalReplacementRequest(BaseModel):
    source_version_id: str = Field(min_length=1, max_length=128)
    source_output_id: str = Field(min_length=1, max_length=128)
    replacements: list[OriginalReplacementItem] = Field(default_factory=list, max_length=5)
    split_all_elements: bool = False
    kind: Literal["agent", "model"] = "agent"
    # One click spends one model request; candidates not named here stay idle until asked for.
    candidate_model: ImageModel | None = None

    @field_validator("source_version_id", "source_output_id", mode="before")
    @classmethod
    def strip_source_ids(cls, value: Any) -> str:
        return str(value or "").strip()

    @model_validator(mode="after")
    def require_replacements_for_model(self) -> "WholeImageOriginalReplacementRequest":
        if self.kind == "model" and not self.replacements:
            raise ValueError("仅替换元素至少需要 1 项替换原照或 Logo")
        return self


class LogoBoxPayload(BaseModel):
    """Pixel box of the official Logo on the poster canvas, from the client overlay editor."""

    x: int
    y: int
    width: int
    height: int


class WholeImageOriginalReplacementApplyRequest(BaseModel):
    expected_current_version_id: str = Field(min_length=1, max_length=128)
    expected_current_output_id: str = Field(min_length=1, max_length=128)
    candidate_model: ImageModel | None = None
    # The client composites the official Logo onto the clean base and posts the result.
    composited_png_base64: str | None = Field(default=None, max_length=40_000_000)
    logo_box: LogoBoxPayload | None = None


class WholeImageOriginalReplacementFeedbackRequest(BaseModel):
    feedback: str = Field(min_length=1, max_length=1000)

    @field_validator("feedback", mode="before")
    @classmethod
    def strip_feedback(cls, value: str) -> str:
        return value.strip() if isinstance(value, str) else value


class PosterFinalizationRequest(BaseModel):
    version_id: str = Field(min_length=1, max_length=200)
    output_id: str = Field(min_length=1, max_length=200)
    expected_revision: str | None = Field(default=None, max_length=100)


class WholeImageEditRequest(BaseModel):
    instruction: str = Field(min_length=1, max_length=1000)
    image_model: ImageModel | None = None
    source_version_id: str = Field(min_length=1, max_length=128)
    source_output_id: str | None = Field(default=None, max_length=128)
    reference_asset_ids: list[str] = Field(default_factory=list, max_length=MAX_REFERENCE_ASSETS)
    reference_mode: Literal["legacy", "unified"] = "legacy"

    @model_validator(mode="before")
    @classmethod
    def validate_unified_reference_numbering(cls, value: Any) -> Any:
        if isinstance(value, dict) and value.get("reference_mode") == "unified":
            references = _normalize_unified_reference_ids(value.get("reference_asset_ids"))
            if references is not None and not isinstance(references, list):
                raise ValueError("参考图必须为图片 ID 列表")
            return {**value, "reference_asset_ids": references or []}
        return value

    @field_validator("instruction", "source_version_id", mode="before")
    @classmethod
    def normalize_whole_edit_text(cls, value: Any) -> str:
        if value is None:
            return ""
        return str(value).strip()

    @field_validator("source_output_id", mode="before")
    @classmethod
    def normalize_whole_output_id(cls, value: Any) -> str | None:
        text = str(value or "").strip()
        return text or None

    @field_validator("reference_asset_ids", mode="before")
    @classmethod
    def normalize_whole_reference_asset_ids(cls, value: Any) -> list[str]:
        if value is None:
            return []
        return list(dict.fromkeys(str(item).strip() for item in value if str(item).strip()))


class PosterEditRequest(BaseModel):
    prompt: str = Field(min_length=1, max_length=5000)
    asset_ids: list[str] = Field(default_factory=list, max_length=5)

    @field_validator("prompt", mode="before")
    @classmethod
    def normalize_poster_prompt(cls, value: Any) -> str:
        return str(value or "").strip()

    @field_validator("asset_ids")
    @classmethod
    def normalize_poster_asset_ids(cls, value: list[str]) -> list[str]:
        return list(dict.fromkeys(str(item).strip() for item in value if str(item).strip()))[:5]


class PosterEditBatchRequest(PosterEditRequest):
    candidate_count: int = Field(default=3, ge=1, le=6)


class PromptOptimizeRequest(BaseModel):
    workspace_id: str | None = Field(default=None, min_length=1, max_length=128)
    prompt: str = Field(default="", max_length=5000)
    brand_mode: Literal["preset", "reference", "none"] = "none"
    brand_id: str | None = Field(default=None, max_length=64)
    logo_asset_id: str | None = Field(default=None, max_length=128)
    style_reference_asset_ids: list[str] = Field(default_factory=list, max_length=3)
    product_asset_ids: list[str] = Field(default_factory=list, max_length=MAX_REFERENCE_ASSETS)
    reference_asset_ids: list[str] | None = Field(default=None, max_length=MAX_REFERENCE_ASSETS)
    platform_id: str | None = Field(default=None, max_length=64)
    placement_id: str | None = Field(default=None, max_length=64)
    include_store_address: bool = False
    include_store_phone: bool = False
    store_place_id: str | None = Field(default=None, max_length=128)

    @field_validator("prompt", mode="before")
    @classmethod
    def normalize_optimizer_prompt(cls, value: Any) -> str:
        if value is None:
            return ""
        return str(value).strip()

    @field_validator("brand_id", mode="before")
    @classmethod
    def normalize_optimizer_brand_id(cls, value: Any) -> str | None:
        if value is None:
            return None
        text = str(value).strip().lower()
        return text or None

    @field_validator("logo_asset_id", mode="before")
    @classmethod
    def normalize_optimizer_logo_id(cls, value: Any) -> str | None:
        text = str(value or "").strip()
        return text or None

    @field_validator("style_reference_asset_ids", "product_asset_ids")
    @classmethod
    def normalize_optimizer_asset_ids(cls, value: list[str]) -> list[str]:
        return [str(item).strip() for item in value if str(item).strip()]

    @field_validator("reference_asset_ids", mode="before")
    @classmethod
    def normalize_reference_assets(cls, value: Any) -> Any:
        return _normalize_unified_reference_ids(value)

from datetime import datetime
import sys
from typing import Literal

from pydantic import AliasChoices, BaseModel, ConfigDict, Field, HttpUrl, model_validator

from app.query_builder import build_expression, unique_terms

DRY_RUN_MAX_RESULTS = 5
DEFAULT_QUALIFIED_RESULTS = 50


class ReviewFilters(BaseModel):
    min_composite_impact_factor: float | None = Field(default=None, ge=0, allow_inf_nan=False)
    cssci_only: bool = False
    cssci_extended_accepted: bool = False
    pkucore_only: bool = False
    cscd_only: bool = False
    min_relevance_score: float = Field(default=70, ge=0, le=100, allow_inf_nan=False)
    min_citation_count: int = Field(default=0, ge=0)


class Settings(BaseModel):
    model_config = ConfigDict(extra="forbid")

    browser_mode: Literal["external_cdp", "playwright"] = Field(default_factory=lambda: "external_cdp" if sys.platform == "darwin" else "playwright")
    browser_engine: Literal["chromium", "chrome"] = Field(default="chromium", validation_alias=AliasChoices("browser_engine", "browser_channel"))
    search_url: HttpUrl = "https://kns.cnki.net/starter/advanced"
    timeout_ms: int = Field(default=30000, ge=1000, le=120000)
    request_delay_seconds: float = Field(default=3, ge=2)
    default_max_results: int = Field(default=100, ge=1)

    @property
    def active_browser_engine(self):
        return "chrome" if self.browser_mode == "external_cdp" else self.browser_engine


class SearchQuery(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    research_topic: str = Field(min_length=1, validation_alias=AliasChoices("research_topic", "topic"))
    user_keywords: list[str] = Field(default_factory=list, validation_alias=AliasChoices("user_keywords", "keywords"))
    generated_keywords: list[str] = Field(default_factory=list)
    keyword_mode: Literal["narrow", "synonyms"] = "narrow"
    year_start: int = Field(ge=1000)
    year_end: int = Field(ge=1000)
    max_results: int = Field(default=100, ge=1, exclude=True)  # Legacy input only.
    target_qualified_results: int = Field(default=DEFAULT_QUALIFIED_RESULTS, ge=1)
    source_type: Literal["academic_journals_only"] = "academic_journals_only"
    filters: ReviewFilters = Field(default_factory=ReviewFilters)
    dry_run: bool = False
    created_at: datetime = Field(default_factory=lambda: datetime.now().astimezone())

    @model_validator(mode="before")
    @classmethod
    def legacy_limit(cls, values):
        if isinstance(values, dict) and "max_results" in values and "target_qualified_results" not in values:
            values = dict(values, target_qualified_results=values["max_results"])
        return values

    @model_validator(mode="after")
    def validate_query(self):
        if self.year_start > self.year_end:
            raise ValueError("Start year must not exceed end year.")
        if self.year_end > datetime.now().year:
            raise ValueError("End year must not exceed the current year.")
        self.user_keywords = unique_terms(self.user_keywords)
        self.generated_keywords = unique_terms(self.generated_keywords)
        self.expression  # Validate CNKI's documented 120-character input limit.
        return self

    @property
    def expression(self) -> str:
        return build_expression(self.research_topic, self.user_keywords, self.generated_keywords, self.keyword_mode)[0]

    @property
    def readable_expression(self) -> str:
        return build_expression(self.research_topic, self.user_keywords, self.generated_keywords, self.keyword_mode)[1]

    # Keep phase-one callers and existing saved query files compatible.
    @property
    def topic(self) -> str:
        return self.research_topic

    @property
    def keywords(self) -> list[str]:
        return self.user_keywords

    @property
    def limit(self) -> int:
        return min(DRY_RUN_MAX_RESULTS, self.target_qualified_results) if self.dry_run else self.target_qualified_results

    @property
    def candidate_limit(self) -> int | None:
        return DRY_RUN_MAX_RESULTS if self.dry_run else None


class Paper(BaseModel):
    title: str | None = None
    authors: str | None = None
    first_author: str | None = None
    journal: str | None = None
    year: int | None = None
    keywords: str | None = None
    abstract: str | None = None
    citation_count: int | None = Field(default=None, ge=0)
    detail_url: str | None = None
    search_topic: str
    search_keywords: str
    retrieved_at: str = Field(default_factory=lambda: datetime.now().astimezone().isoformat(timespec="seconds"))
    volume: str | None = None
    issue: str | None = None
    pages: str | None = None
    doi: str | None = None
    issn: str | None = None
    cn_number: str | None = None
    download_count: int | None = Field(default=None, ge=0)
    paper_id: str | None = None
    author_affiliations: str | None = None
    user_keywords: str | None = None
    generated_keywords: str | None = None
    journal_source_url: str | None = None
    metadata_issues: str | None = None
    composite_impact_factor: float | None = Field(default=None, ge=0, allow_inf_nan=False)
    comprehensive_impact_factor: float | None = Field(default=None, ge=0, allow_inf_nan=False)
    impact_factor_year: int | None = None
    impact_factor_type: Literal["publication_year", "latest_available"] | None = None
    impact_factor_source: str | None = None
    is_cssci: bool | None = None
    is_cssci_extended: bool | None = None
    is_pkucore: bool | None = None
    is_cscd: bool | None = None
    journal_level: str | None = None
    classification_evidence: str | None = None
    journal_metric_match_status: str | None = None
    relevance_score: float | None = Field(default=None, ge=0, le=100)
    relevance_reason: str | None = None
    final_score: float | None = Field(default=None, ge=0, le=100)
    review_status: Literal["selected", "rejected", "unknown_if", "manual_review"] | None = None
    rejection_reason: str | None = None
    selected: bool = False
    source_type: str | None = None
    filter_status: Literal["qualified", "rejected", "uncertain"] | None = None
    cnki_cssci_filter_applied: bool = False
    cnki_pkucore_filter_applied: bool = False
    cnki_cscd_filter_applied: bool = False
    cnki_native_filter_evidence: str | None = None
    relevance_evidence_incomplete: bool = False

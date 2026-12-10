"""Core domain models shared across ingestion, parsing, export, and API layers."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field


class ExtractedFigure(BaseModel):
    fig_id: str
    mime_type: str = "image/png"
    b64_data: str = ""
    width: int = 0
    height: int = 0
    page: int | None = None
    source: Literal["docx_media", "pdf_embedded", "pdf_vector_crop", "image_crop"] = "pdf_embedded"
    kind: Literal["graph", "diagram", "chart", "table_image", "equation_image", "photo", "decorative", "unknown"] = "unknown"
    description: str = ""
    extracted_content: str = ""
    should_embed: bool = True


class ProcessedPage(BaseModel):
    index: int
    route: Literal["native_text", "hybrid_ocr", "full_ocr", "docx_native"]
    text: str = ""
    figures: list[ExtractedFigure] = Field(default_factory=list)
    notes: list[str] = Field(default_factory=list)


class ProcessedDocument(BaseModel):
    filename: str
    file_type: Literal["pdf", "docx", "image", "text"]
    pages: list[ProcessedPage] = Field(default_factory=list)
    figures: dict[str, ExtractedFigure] = Field(default_factory=dict)
    timings_ms: dict[str, float] = Field(default_factory=dict)

    @property
    def full_text(self) -> str:
        parts = []
        for p in self.pages:
            if len(self.pages) > 1:
                parts.append(f"<!-- PAGE {p.index} ({p.route}) -->\n{p.text}")
            else:
                parts.append(p.text)
        return "\n\n".join(parts)


QuestionType = Literal[
    "multichoice",
    "truefalse",
    "shortanswer",
    "numerical",
    "ddwtos",
    "match",
    "coderunner",
    "essay",
    "description",
]


class MCQOption(BaseModel):
    label: str = ""
    text: str
    is_correct: bool | None = None
    figure_ids: list[str] = Field(default_factory=list)


class CodeTestCase(BaseModel):
    stdin: str = ""
    expected: str = ""
    extra: str = ""
    use_as_example: bool = True


class MatchPair(BaseModel):
    prompt: str
    answer: str


class ExtractedQuestion(BaseModel):
    number: str = ""
    title: str = ""
    qtype: QuestionType
    stem: str
    default_grade: float = 1.0
    figure_ids: list[str] = Field(default_factory=list)

    single_answer: bool = True
    options: list[MCQOption] = Field(default_factory=list)
    truefalse_answer: bool | None = None
    accepted_answers: list[str] = Field(default_factory=list)
    numerical_tolerance: float = 0.0
    drag_choices: list[str] = Field(default_factory=list)
    match_pairs: list[MatchPair] = Field(default_factory=list)
    coderunner_type: str = "python3"
    testcases: list[CodeTestCase] = Field(default_factory=list)
    general_feedback: str = ""


class AnswerKeyEntry(BaseModel):
    number: str
    section: str = ""
    answer: str
    explanation: str = ""


class ExtractionBatch(BaseModel):
    questions: list[ExtractedQuestion] = Field(default_factory=list)
    answer_keys: list[AnswerKeyEntry] = Field(default_factory=list)


class ValidationIssue(BaseModel):
    severity: Literal["error", "warning"]
    question_index: int | None = None
    question_name: str = ""
    code: str
    message: str


class ValidationReport(BaseModel):
    valid: bool
    question_count: int = 0
    by_type: dict[str, int] = Field(default_factory=dict)
    embedded_figures: int = 0
    errors: list[ValidationIssue] = Field(default_factory=list)
    warnings: list[ValidationIssue] = Field(default_factory=list)


class PipelineResult(BaseModel):
    filename: str
    file_type: str
    xml: str
    questions: list[ExtractedQuestion]
    validation: ValidationReport
    figures_summary: list[dict] = Field(default_factory=list)
    timings_ms: dict[str, float] = Field(default_factory=dict)
    routes_used: list[str] = Field(default_factory=list)
    extraction_method: Literal["rule_based", "llm"] = "llm"
    vision_workers_used: list[str] = Field(default_factory=list)
    vision_retries: int = 0
    vision_probed_unhealthy: int = 0
    vision_fallback_used: bool = False
    llm_endpoint_used: str = ""
    locale: str = "en"

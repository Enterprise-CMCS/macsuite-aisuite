import re
from collections import Counter
from typing import List, Literal, Optional

from pydantic import BaseModel, Field, field_validator, model_validator

from common.utils.contract_config import validate_embeddings_table_name
from common.utils.helper import Helper

SUPPORTED_DOCUMENT_EXTENSIONS = (".pdf", ".docx")

MANIFEST_PREFIX = "manifests/"
RESULTS_PREFIX = "manifest-results/"


REQUEST_KEY_PATTERN = r"^[A-Za-z0-9_-]{1,80}$"

MAX_TABLE_NAME_LEN = 41

MAX_DOCUMENTS = Helper.get_int_property("manifest_max_documents")

Recommendation = Literal["MET", "UNCLEAR"]
Confidence = Literal["HIGH", "MEDIUM", "LOW"]


def _prefix(property_name: str, default: str) -> str:
    try:
        raw = Helper.get_property(property_name, default=default)
    except (KeyError, TypeError):
        raw = default
    cleaned = (raw if isinstance(raw, str) else default).strip().strip("/")
    return f"{cleaned}/" if cleaned else default


def manifest_object_key(request_key: str) -> str:
    return f"{_prefix('manifest_prefix', MANIFEST_PREFIX)}{request_key}/manifest.json"


def results_object_key(request_key: str) -> str:
    return f"{_prefix('results_prefix', RESULTS_PREFIX)}{request_key}/results.json"


def review_item_prefix(request_key: str) -> str:
    return f"{_prefix('results_prefix', RESULTS_PREFIX)}{request_key}/items/"


def manifest_embeddings_table_name(request_key: str, state: str) -> str:
    """<requestKey>_<state>: the request key in lower case with hyphens as underscores, then the state code.

    Index names built from the table name must fit in Postgres's 63 characters, so a request key that is too
    long is rejected. A name that starts with a digit (UUID keys) is fine: table names are quoted in SQL.
    """
    if not isinstance(request_key, str) or not re.fullmatch(REQUEST_KEY_PATTERN, request_key):
        raise ValueError(f"Invalid requestKey '{request_key}'.")
    code = (state or "").strip().lower()
    if len(code) != 2 or not code.isalpha():
        raise ValueError(f"Invalid state '{state}': expected a two-letter code.")

    name = f"{request_key.lower().replace('-', '_')}_{code}"
    if not name[0].isalnum():
        raise ValueError(f"requestKey '{request_key}' must start with a letter or digit: it names the embeddings table.")
    if len(name) > MAX_TABLE_NAME_LEN:
        raise ValueError(
            f"requestKey '{request_key}' is too long: embeddings table '{name}' would exceed "
            f"{MAX_TABLE_NAME_LEN} characters."
        )
    return validate_embeddings_table_name(name)


class LegalRequirement(BaseModel):
    id: str = Field(min_length=1, description="Requirement record identifier")
    itemNo: str = Field(default="", description="Requirement item number (optional; may be empty)")
    legalCite: str = Field(default="", description="Federal legal citation (optional; may be empty)")
    requirement: str = Field(min_length=1, description="Requirement text to review")

    @field_validator("itemNo", "legalCite", mode="before")
    @classmethod
    def _none_to_empty(cls, value):
        return "" if value is None else value


class DocumentLocation(BaseModel):
    bucket: str = Field(min_length=3, description="S3 bucket name")
    path: str = Field(min_length=1, description="S3 object key")


class ManifestDocument(BaseModel):
    documentId: str = Field(min_length=1)
    s3: DocumentLocation


class Manifest(BaseModel):
    """Inbound manifest.json sent by MuleSoft after it uploads the documents."""

    requestKey: str = Field(pattern=REQUEST_KEY_PATTERN)
    reviewType: str = Field(min_length=1)
    state: str = Field(pattern=r"^[A-Za-z]{2}$", description="Two-letter US state code")
    legalRequirements: List[LegalRequirement] = Field(min_length=1)
    documents: List[ManifestDocument] = Field(min_length=1, max_length=MAX_DOCUMENTS)

    @field_validator("state")
    @classmethod
    def _upper_state(cls, state):
        return state.upper()

    @model_validator(mode="after")
    def _ids_are_unique(self):
        for label, ids in (
            ("legalRequirements[].id", [item.id for item in self.legalRequirements]),
            ("documents[].documentId", [doc.documentId for doc in self.documents]),
            ("documents[].s3.path", [doc.s3.path for doc in self.documents]),
        ):
            duplicates = sorted(value for value, count in Counter(ids).items() if count > 1)
            if duplicates:
                raise ValueError(f"{label} must be unique; duplicated: {', '.join(duplicates)}")
        return self

    @model_validator(mode="after")
    def _names_an_embeddings_table(self):
        manifest_embeddings_table_name(self.requestKey, self.state)
        return self


class RequirementResult(LegalRequirement):
    siRecommendation: Recommendation
    confidence: Confidence
    foundIn: str
    citedText: str
    rationale: str
    reasoning: str
    error: Optional[str] = None


class ReviewResults(BaseModel):
    requestKey: str
    reviewType: str
    state: str
    legalRequirements: List[RequirementResult]


class ManifestAccepted(BaseModel):
    requestKey: str
    status: Literal["PROCESSING"] = "PROCESSING"
    executionArn: Optional[str] = None
    documentCount: int
    requirementCount: int
    message: str


class ManifestStatus(BaseModel):
    requestKey: str
    status: Literal["PROCESSING", "COMPLETED", "FAILED"]
    startedAt: Optional[str] = None
    stoppedAt: Optional[str] = None
    resultsPath: Optional[str] = None
    error: Optional[str] = None
    cause: Optional[str] = None


class ManifestError(BaseModel):

    requestKey: Optional[str] = None
    status: str
    errors: List[str]

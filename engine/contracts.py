from typing import Annotated

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    HttpUrl,
    StringConstraints,
    field_validator,
)

NonEmpty = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]


class Contract(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class Feed(Contract):
    name: NonEmpty
    url: NonEmpty
    full_text: bool = False

    @field_validator("url")
    @classmethod
    def http(cls, value):
        HttpUrl(value)
        return value


class Settings(Contract):
    feeds: list[Feed]
    trusted_sources: list[NonEmpty] = Field(default_factory=list)
    confirmed_urls: list[NonEmpty] = Field(default_factory=list)
    blocked_urls: list[NonEmpty] = Field(default_factory=list)
    max_age_days: int = Field(default=30, ge=0)
    interval_seconds: int = Field(default=600, gt=0)
    registry_auto_update: bool = False
    registry_check_seconds: int = Field(default=86400, gt=0)


class Publication(Contract):
    source: NonEmpty
    url: NonEmpty
    title: NonEmpty
    body: str = ""
    published: str | None = None
    case_ref: str = ""


class Fact(Contract):
    event_type: NonEmpty
    subject: str
    object: str
    quote: NonEmpty
    claimed_inn: str
    sector: str
    warning: str


class ModelResponse(Contract):
    events: list[Fact]

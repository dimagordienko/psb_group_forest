from typing import Annotated, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    HttpUrl,
    StringConstraints,
    field_validator,
    model_validator,
)

NonEmpty = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
Inn = Annotated[str, StringConstraints(pattern=r"^(?:\d{10}|\d{12})$")]


class Contract(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class Feed(Contract):
    name: NonEmpty
    adapter: Literal[
        "rss", "rbc", "ria", "regional", "vacancies", "eis", "eis_api", "fns", "arbitration", "fssp"
    ] | None = None
    url: NonEmpty | None = None
    directory: NonEmpty | None = None
    full_text: bool = False
    max_pages: int = Field(default=10, ge=1, le=100)
    lookback_hours: int = Field(default=24, ge=1, le=720)
    token_env: Annotated[str, StringConstraints(pattern=r"^[A-Za-z_][A-Za-z0-9_]*$")] | None = None
    region: Annotated[str, StringConstraints(pattern=r"^[0-9]{2}$")] | None = None
    inns: list[Inn] = Field(default_factory=list)

    @field_validator("url")
    @classmethod
    def http(cls, value):
        if value is not None:
            url = HttpUrl(value)
            if url.username is not None or url.password is not None:
                raise ValueError("Укажите адрес источника без реквизитов доступа")
        return value

    @model_validator(mode="after")
    def connection(self):
        if self.adapter in {"eis", "fns"}:
            if self.directory is None or self.url is not None:
                raise ValueError("Для выгрузки нужен параметр directory")
        elif self.adapter == "eis_api":
            endpoint = "https://v2.gosplan.info/fz44/contracts"
            if self.region is None or self.url not in (None, endpoint) or self.directory is not None:
                raise ValueError("eis_api requires a buyer region and the Gosplan endpoint")
            self.url = endpoint
        elif self.url is None or self.directory is not None:
            raise ValueError("Для сетевого источника нужен параметр url")
        if self.adapter in {"arbitration", "fssp"} and (
            not self.token_env or not self.inns or HttpUrl(self.url).scheme != "https"
        ):
            raise ValueError("Укажите HTTPS URL, token_env и список inns")
        return self


class ConfirmedFact(Contract):
    revision_sha256: Annotated[str, StringConstraints(pattern=r"^[a-f0-9]{64}$")]
    document_sha256: Annotated[str, StringConstraints(pattern=r"^[a-f0-9]{64}$")]
    document_url: NonEmpty
    archive: NonEmpty
    corpus: list[NonEmpty] = Field(default_factory=list)


class Settings(Contract):
    feeds: list[Feed]
    trusted_sources: list[NonEmpty] = Field(default_factory=list)
    confirmed_urls: list[NonEmpty] = Field(default_factory=list)
    confirmed_facts: list[ConfirmedFact] = Field(default_factory=list)
    blocked_urls: list[NonEmpty] = Field(default_factory=list)
    max_age_days: int = Field(default=30, ge=0)
    interval_seconds: int = Field(default=300, gt=0)
    registry_auto_update: bool = False
    registry_check_seconds: int = Field(default=86400, gt=0)

    @field_validator("feeds")
    @classmethod
    def unique_feed_names(cls, feeds):
        if len({feed.name for feed in feeds}) != len(feeds):
            raise ValueError("Имена источников должны быть уникальными")
        return feeds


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

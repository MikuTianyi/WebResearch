"""Public v1 contracts. Importing this module performs no I/O."""

import re
from dataclasses import dataclass, field, fields

MAX_BYTES = 2 * 1024 * 1024


class ResearchError(ValueError):
    def __init__(self, reason: str):
        self.reason = reason
        super().__init__(reason)


def validate_text(value, size=2000):
    if (
        not isinstance(value, str)
        or not value.strip()
        or len(value) > size
        or not value.isprintable()
    ):
        raise ResearchError("invalid_text")


def identifier(value):
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9][\w.-]{0,79}", value, re.ASCII):
        raise ResearchError("invalid_id")


@dataclass(frozen=True)
class Goal:
    anchors: tuple[str, ...] = ()
    required: tuple[str, ...] = ()
    profile: str = "generic"
    query: str = ""

    def __post_init__(self):
        identifier(self.profile)
        for group in (self.anchors, self.required):
            if not isinstance(group, tuple) or len(group) > 32:
                raise ResearchError("invalid_goal")
            for item in group:
                validate_text(item, 128)
            if len(group) != len(set(group)):
                raise ResearchError("invalid_goal")
        if self.query != "":
            validate_text(self.query)


@dataclass(frozen=True)
class Profile:
    columns: dict[str, str] = field(default_factory=dict)
    patterns: dict[str, str] = field(default_factory=dict)
    scope_keys: tuple[str, ...] = ()
    anchor_columns: tuple[str, ...] = ()
    labels: dict[str, str] = field(default_factory=dict)

    def __post_init__(self):
        for mapping in (self.columns, self.patterns, self.labels):
            if not isinstance(mapping, dict) or len(mapping) > 32:
                raise ResearchError("invalid_profile")
            for name, value in mapping.items():
                validate_text(name, 128)
                if not isinstance(value, str) or not 1 <= len(value) <= 2000:
                    raise ResearchError("invalid_profile")
        for labels in (self.scope_keys, self.anchor_columns):
            if not isinstance(labels, tuple) or len(labels) > 32:
                raise ResearchError("invalid_profile")
            for label in labels:
                validate_text(label, 128)
            if len(labels) != len(set(labels)):
                raise ResearchError("invalid_profile")
        for pattern in self.patterns.values():
            try:
                if "value" not in re.compile(pattern).groupindex:
                    raise ResearchError("invalid_profile")
            except (re.error, OverflowError, RecursionError):
                raise ResearchError("invalid_profile") from None


@dataclass(frozen=True)
class Candidate:
    id: str
    url: str
    title: str
    provider: str
    rank: int
    snippet: str = ""
    queries: tuple[int, ...] = ()


@dataclass(frozen=True)
class Page:
    text: str = ""
    content_type: str = "text/html"
    origin_status: int | None = None
    reason: str = ""
    redirect: str = ""
    extractor_version: str = "static-v1"
    render_omitted: bool = False
    policy_only: bool = False
    title: str = ""
    outline: tuple[tuple[int, str], ...] = ()


@dataclass(frozen=True)
class FetchResult:
    task_id: str
    url: str
    title: str
    content: str
    reader: str
    status: str
    stop_reason: str
    usage: dict

    def payload(self):
        """Fetch-compatible body, without local accounting metadata."""
        return {"title": self.title, "content": self.content}


@dataclass(frozen=True)
class Block:
    id: str
    kind: str
    text: str
    locator: str
    visibility: str = "visible"
    headings: tuple[str, ...] = ()
    headers: tuple[str, ...] = ()
    cells: tuple[str, ...] = ()


@dataclass(frozen=True)
class Observation:
    field: str
    value: str
    block_id: str
    quote: str
    basis: str = "excerpt"


@dataclass(frozen=True)
class Extraction:
    blocks: tuple[Block, ...]
    observations: tuple[Observation, ...]
    stop_reason: str = ""
    omitted: tuple[str, ...] = ()


@dataclass(frozen=True)
class Limits:
    deadline_ms: int = 60000
    url_ms: int = 30000
    network_calls: int = 20
    fetch_attempts: int = 12
    search_calls: int = 2
    urls: int = 6
    per_url: int = 3
    browser_navigations: int = 0

    def __post_init__(self):
        for f in fields(self):
            n = getattr(self, f.name)
            if type(n) is not int or not 0 <= n <= f.default:
                raise ResearchError("invalid_limits")

    def tighten(self, other):
        if not isinstance(other, Limits):
            raise ResearchError("invalid_limits")
        return Limits(
            **{f.name: min(getattr(self, f.name), getattr(other, f.name)) for f in fields(self)}
        )


@dataclass(frozen=True)
class ReadRequest:
    task_id: str
    request_id: str
    url: str
    goal: Goal = Goal()
    limits: Limits = Limits()
    policy: str = "public_read"
    schema_version: int = 1
    locale: str = "en-US"

    def __post_init__(self):
        identifier(self.task_id)
        identifier(self.request_id)
        if (
            self.policy != "public_read"
            or type(self.schema_version) is not int
            or self.schema_version != 1
        ):
            raise ResearchError("unsupported_protocol_or_policy")
        if not isinstance(self.goal, Goal) or not isinstance(self.limits, Limits):
            raise ResearchError("invalid_request")
        validate_text(self.url, 4096)
        validate_text(self.locale, 32)


@dataclass(frozen=True)
class Options:
    task_id: str = ""
    locale: str = "en-US"
    limits: Limits = Limits()
    limit: int = 5
    min_sources: int = 1

    def __post_init__(self):
        if self.task_id != "":
            identifier(self.task_id)
        validate_text(self.locale, 32)
        if (
            not isinstance(self.limits, Limits)
            or type(self.limit) is not int
            or not 1 <= self.limit <= 5
        ):
            raise ResearchError("invalid_options")
        if type(self.min_sources) is not int or not 1 <= self.min_sources <= 6:
            raise ResearchError("invalid_options")


@dataclass(frozen=True)
class Snapshot:
    id: str
    source_id: str
    task_id: str
    url: str
    visibility: str
    observed_at: float
    expires_at: float
    blocks: tuple[Block, ...]
    omitted: tuple[str, ...]
    digest: str
    extractor_version: str = "static-v1"


@dataclass(frozen=True)
class ReadResult:
    task_id: str
    request_id: str
    status: str
    stop_reason: str
    snapshot: Snapshot | None
    fields: tuple[dict, ...]
    attempts: tuple[dict, ...]
    usage: dict
    observations: tuple[Observation, ...] = ()
    redirect: str = ""
    target: str = ""
    schema_version: int = 1


@dataclass(frozen=True)
class Report:
    task_id: str
    status: str
    stop_reason: str
    candidates: tuple[Candidate, ...]
    sources: tuple[dict, ...]
    findings: tuple[dict, ...]
    gaps: tuple[str, ...]
    conflicts: tuple[dict, ...]
    usage: dict
    leads: tuple[dict, ...] = ()
    mode: str = "public"
    schema_version: int = 1
    labels: dict[str, str] = field(default_factory=dict)
    subject: str = ""

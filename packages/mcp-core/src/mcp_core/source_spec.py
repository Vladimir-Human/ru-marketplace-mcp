"""Immutable registry record for one shipped MCP server."""

# START_MODULE_CONTRACT
# PURPOSE: Define SourceSpec once as pure static metadata shared by sources.py and its split source-group modules.
# SCOPE: Frozen dataclass only; zero runtime I/O, environment reads, or connector imports.
# DEPENDS: stdlib dataclasses.
# LINKS: M-SOURCE-SPEC; M-SOURCES; M-SOURCES-CORE; R-SOURCE-REGISTRY; R-NAV-HOSTS.invariant.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# SourceSpec: One shipped server's identity, wiring, categories and access facts; page hosts default centrally to fetch hosts.
# END_MODULE_MAP

from __future__ import annotations

from dataclasses import dataclass

__all__ = ["SourceSpec"]


@dataclass(frozen=True)
class SourceSpec:
    """What the project knows about one shipped server.

    ``name`` is the canonical vocabulary: it is what ``MARKETPLACE_SOURCES``
    accepts (through ``aliases``), what compare reports as a source, what
    ``doctor`` prints and what ``UNBLOCK_PAGES`` is keyed by. The unified server
    mounts under ``mount`` instead, because its table predates that vocabulary
    (``yandex``, ``detmir``) and renaming it would rename mounted tools.

    Facts that only one caller needs still live here, because the point of the
    registry is that adding the seventeenth source is one record rather than
    seventeen edits: ``tools`` is the model-facing tool count the stdio check
    and the CI inventory assert, ``note`` is the one line the per-source client
    config prints, ``drift_probe`` says whether ``scripts/diagnose_drift.py``
    can probe it.
    """

    name: str
    package: str
    module: str
    console_script: str
    # The prefix every tool of this server carries. It is the name its tools
    # were named in, which for three sources is neither the canonical name nor
    # the mount name (wb_, detmir_, yandex_), so it is recorded, not derived.
    tool_prefix: str = ""
    # Every fetch host; only a leading dot admits subdomains (R-NAV-HOSTS.invariant).
    hosts: tuple[str, ...] = ()
    # User links, browser navigation and redirects; an unset policy equals hosts.
    page_hosts: tuple[str, ...] = ()
    aliases: tuple[str, ...] = ()
    kind: str = "marketplace"
    # Unified mount name; None means this server is not mounted as a source.
    mount: str | None = None
    # Per-source client config key (`marketplace-mcp install --per-source`).
    config_key: str | None = None
    selfcheck: str | None = None
    card_tool: str | None = None
    tools: int = 0
    # Error recovery reads these attributes of the already-loaded source module;
    # mcp_core never imports a connector or copies its configurable pacing value.
    pacing_floor_paths: tuple[str, ...] = ("_min_gap",)
    listing_tool: str | None = None
    auth_setting: str | None = None
    # False where a rate limit is the source's policy rather than a pause to wait
    # out (Citilink's 429, #249): the error's next step says not to retry.
    retry_rate_limit: bool = True
    # Access metadata, present for kind="marketplace" only.
    access: str = ""
    # The browser is unavoidable for this source: it cannot answer without it.
    requires_cdp: bool = False

    requires_login: bool = False
    currency: str = ""
    text_search: bool = False
    unblock_page: str | None = None
    login_wall: bool = False
    drift_probe: bool = False
    # Classifieds: a search row never states new or used, only the card does (R-COMPARE-CONDITION-ON-CARD).
    condition_on_card: bool = False
    # Category preset memberships (R-SOURCE-CATEGORY-PRESETS); empty for profile servers.
    categories: tuple[str, ...] = ()
    note: str = ""

    def __post_init__(self) -> None:
        if not self.page_hosts:
            object.__setattr__(self, "page_hosts", self.hosts)

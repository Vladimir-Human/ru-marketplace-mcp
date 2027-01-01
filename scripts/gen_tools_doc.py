#!/usr/bin/env python3
"""Generate docs/TOOLS.md and the README context-cost blocks from the tool schemas.

The published tables describe the default installation. This script imports
the three MCP profiles in-process without personal source or tool switches,
calls their public ``list_tools()`` (after output-schema compaction), and renders:

* every tool exactly once, grouped by its name prefix, with parameters taken from
  the input JSON schema and the first paragraph of the description;
* the measured ``tools/list`` payload size and an approximate token count per
  profile;
* the ``<!-- tools-cost:start -->`` block in ``README.md`` (Russian) and the one in
  ``README.en.md`` (English), so the published cost figures come from the same
  measurement;
* the default tool paragraph in each DSH activation section, synced to the standalone bundle.

The output is deterministic: sorted tools and groups, no timestamps, no paths, no
Python-version-specific text, and LF line endings. ``--check`` regenerates in
memory and fails when any file differs; CI runs that mode.

Run: uv run python scripts/gen_tools_doc.py [--check]
"""

# START_MODULE_CONTRACT
# PURPOSE: Generate docs/TOOLS.md, README cost blocks and skill activation text from the three MCP profiles.
# SCOPE: Offline in-process list_tools introspection; JSON-schema parameter rendering; deterministic output.
# DEPENDS: FastMCP servers; stdlib argparse, asyncio, importlib, json, os, re, subprocess; no network.
# LINKS: M-TOOLSDOC; M-MARKETPLACE; M-COMPARE; M-OUTPUT-SCHEMA; R-DOCS-TOOLS; R-SKILL-DSH-BLOCK.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# Profile: One documented MCP profile (display name, console script, import path).
# Measurement: Collected tools, resources and the measured tools/list payload for one profile.
# render_type: Render a JSON-schema type, including arrays, enums and nullable unions.
# render_parameters: Render a tool's input schema as "name: type = default" clauses.
# first_paragraph: Take the first description paragraph and make it table-safe.
# render_resources: Render a profile's served resource URIs for the generated docs.
# render_docs: Render the complete docs/TOOLS.md text.
# render_readme: Replace one README's summary and cost block with measured figures in its language.
# _render_activation / _skill_updates: Renew only the default tool paragraph and mirror standalone skills.
# render_outputs / check_outputs: Render and compare the docs, README blocks and changed skill files.
# END_MODULE_MAP

from __future__ import annotations

import argparse
import asyncio
import importlib
import json
import os
import re
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import mcp_wire

_SHIPPED_ROOT = Path(__file__).resolve().parents[1]
REPO_ROOT = _SHIPPED_ROOT
DOCS_PATH = Path("docs/TOOLS.md")
README_PATH = Path("README.md")
README_EN_PATH = Path("README.en.md")
DSH_README_PATH = Path("dsh") / "README.md"

STALE_DOCS = "docs/TOOLS.md is stale; run scripts/gen_tools_doc.py"
STALE_README = "README.md is stale (tools-cost block); run scripts/gen_tools_doc.py"
STALE_README_EN = "README.en.md is stale (tools-cost block); run scripts/gen_tools_doc.py"
STALE_DSH_README = "dsh/README.md is stale (tools-cost-dsh block); run scripts/gen_tools_doc.py"

COST_BLOCK = re.compile(r"<!-- tools-cost:start -->.*?<!-- tools-cost:end -->", re.DOTALL)
DSH_COST_BLOCK = re.compile(r"<!-- tools-cost-dsh:start -->.*?<!-- tools-cost-dsh:end -->", re.DOTALL)


@dataclass(frozen=True)
class Profile:
    """One documented MCP profile."""

    name: str
    script: str
    module: str


@dataclass(frozen=True)
class Measurement:
    """Collected tools, the MCP resources they point at, and the wire payload."""

    profile: Profile
    tools: tuple[dict[str, Any], ...]
    resources: tuple[str, ...]
    payload: bytes

    @property
    def tool_count(self) -> int:
        return len(self.tools)

    @property
    def resource_count(self) -> int:
        return len(self.resources)

    @property
    def token_estimate(self) -> int:
        # The one estimate the repo uses (mcp_wire.py and the dsh bundle gate):
        # a Cyrillic character is ~1/3 token, anything else ~1/4.
        return mcp_wire.wire_tokens([dict(tool) for tool in self.tools])


PROFILES = (
    Profile(name="compare", script="compare-mcp", module="compare_connector.server"),
    Profile(name="decision", script="decision-mcp", module="compare_connector.decision_server"),
    Profile(name="full", script="marketplace-mcp", module="marketplace_connector.server"),
)


# START_BLOCK_COLLECT
def collect_profile(profile: Profile) -> Measurement:
    """Import one profile and measure its public ``list_tools`` surface.

    ``to_mcp_tool`` converts the FastMCP object to the MCP wire schema, including
    the compacted output schema. The payload is the compact, key-sorted JSON the
    documentation reports; sorting makes the byte count stable across platforms.
    """
    module = importlib.import_module(profile.module)
    listed = asyncio.run(module.mcp.list_tools())
    tools = sorted(
        (tool.to_mcp_tool().model_dump(mode="json", by_alias=True, exclude_none=True) for tool in listed),
        key=lambda tool: str(tool["name"]),
    )
    # The resources are part of the published surface: each tool description now
    # names its guide, and the shared error reference lives at one URI. Sorted by
    # URI so the generated file is deterministic.
    resources = tuple(sorted(str(resource.uri) for resource in asyncio.run(module.mcp.list_resources())))
    return _measurement(profile, tools, resources)


def _measurement(profile: Profile, tools: list[dict[str, Any]], resources: tuple[str, ...]) -> Measurement:
    payload = json.dumps(
        {"tools": tools},
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return Measurement(profile=profile, tools=tuple(tools), resources=resources, payload=payload)


_PROFILE_OVERRIDES = {"MARKETPLACE_SOURCES", "MARKETPLACE_GROCERY_TOOLS", "MCP_FEEDBACK_DB"}


def collect_profiles() -> tuple[Measurement, ...]:
    """Measure the shipped defaults, not the profile of the person regenerating the docs."""
    if not _PROFILE_OVERRIDES.intersection(os.environ):
        return tuple(collect_profile(profile) for profile in PROFILES)

    # Servers register tools at import. Do not mutate os.environ or reload an active server.
    clean = {key: value for key, value in os.environ.items() if key not in _PROFILE_OVERRIDES}
    probe = subprocess.run(
        [sys.executable, "-c", "import gen_tools_doc as gen; gen._emit_profiles()"],
        cwd=Path(__file__).resolve().parent,
        env=clean,
        stdout=subprocess.PIPE,
        check=True,
        timeout=120,
    )
    profiles = json.loads(probe.stdout)
    return tuple(
        _measurement(profile, data["tools"], tuple(data["resources"]))
        for profile, data in zip(PROFILES, profiles, strict=True)
    )


def _emit_profiles() -> None:
    """Return public schemas and URIs only; no process settings or server objects."""
    rows = [{"tools": m.tools, "resources": m.resources} for m in map(collect_profile, PROFILES)]
    sys.stdout.buffer.write(json.dumps(rows, ensure_ascii=False).encode("utf-8"))


def format_tokens(tokens: int) -> str:
    return f"{tokens / 1000:.1f}k" if tokens >= 1000 else str(tokens)


# END_BLOCK_COLLECT


# START_BLOCK_RENDER
def format_default(value: object) -> str:
    """Render a JSON-schema default without Python reprs (single quotes)."""
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(", ", ": "))


def render_type(schema: dict[str, Any]) -> str:
    """Render a JSON-schema type, flattening nullable unions and arrays."""
    for union in ("anyOf", "oneOf"):
        variants = schema.get(union)
        if isinstance(variants, list):
            concrete = [
                variant for variant in variants if not (isinstance(variant, dict) and variant.get("type") == "null")
            ]
            if len(concrete) == 1:
                return render_type(concrete[0])
            return " | ".join(render_type(variant) for variant in concrete) or "null"

    enum = schema.get("enum")
    if isinstance(enum, list):
        values = ", ".join(format_default(value) for value in enum)
        kind = schema.get("type", "string")
        return f"{kind} (one of {values})"

    kind = schema.get("type")
    if kind == "array":
        items = schema.get("items")
        return f"array[{render_type(items)}]" if isinstance(items, dict) else "array"
    if isinstance(kind, str):
        return kind
    if "const" in schema:
        return format_default(schema["const"])
    return "any"


def render_parameters(schema: dict[str, Any]) -> str:
    """Render ``name: type`` with ``= default`` for every non-required input."""
    properties = schema.get("properties")
    if not isinstance(properties, dict) or not properties:
        return "—"
    required = schema.get("required")
    required_names = set(required) if isinstance(required, list) else set()

    parts: list[str] = []
    for name, definition in properties.items():
        if not isinstance(definition, dict):
            definition = {}
        rendered = f"{name}: {render_type(definition)}"
        if name not in required_names:
            if "default" in definition:
                rendered += f" = {format_default(definition['default'])}"
            else:
                rendered += " = null"
        parts.append(rendered)
    return ", ".join(parts).replace("|", "\\|")


def first_paragraph(description: object) -> str:
    """Return the first paragraph, collapsed to one line and safe inside a table."""
    if not isinstance(description, str) or not description.strip():
        return "—"
    paragraph = re.split(r"\n\s*\n", description.strip(), maxsplit=1)[0]
    line = re.sub(r"\s+", " ", " ".join(part.strip() for part in paragraph.splitlines())).strip()
    return line.replace("|", "\\|")


def source_prefix(tool_name: str) -> str:
    return tool_name.partition("_")[0]


def render_profile_table(measurements: tuple[Measurement, ...]) -> list[str]:
    lines = [
        "## Profile cost",
        "",
        "| Profile | Console script | Tools | `tools/list` bytes | Tokens (≈) |",
        "| --- | --- | ---: | ---: | ---: |",
    ]
    for measurement in measurements:
        profile = measurement.profile
        lines.append(
            f"| {profile.name} | `{profile.script}` | {measurement.tool_count} | "
            f"{len(measurement.payload)} | ≈{format_tokens(measurement.token_estimate)} |"
        )
    return lines


def render_resources(resources: tuple[str, ...]) -> str:
    """The profile's resources as one table-safe list; an em dash when it has none."""
    if not resources:
        return "—"
    return ", ".join(f"`{uri}`" for uri in resources).replace("|", "\\|")


def render_tool_section(measurement: Measurement) -> list[str]:
    groups: dict[str, list[dict[str, Any]]] = {}
    for tool in measurement.tools:
        groups.setdefault(source_prefix(str(tool["name"])), []).append(tool)

    lines = [
        f"## {measurement.profile.name} — `{measurement.profile.script}`",
        "",
        f"{measurement.tool_count} tools, {len(measurement.payload)} `tools/list` bytes "
        f"(≈{format_tokens(measurement.token_estimate)} tokens).",
        "",
        f"Resources ({measurement.resource_count}): {render_resources(measurement.resources)}.",
        "Each tool description names its own guide, which carries the return-format field list",
        "and the error mapping that used to sit in the description; `marketplace://errors` lists",
        "every error code.",
        "",
    ]
    for prefix in sorted(groups):
        tools = sorted(groups[prefix], key=lambda tool: str(tool["name"]))
        noun = "tool" if len(tools) == 1 else "tools"
        lines.extend(
            [
                f"### {prefix} — `{prefix}_*` ({len(tools)} {noun})",
                "",
                "| Tool | Parameters | Description |",
                "| --- | --- | --- |",
            ]
        )
        for tool in tools:
            parameters = render_parameters(tool.get("inputSchema") or {})
            lines.append(f"| `{tool['name']}` | `{parameters}` | {first_paragraph(tool.get('description'))} |")
        lines.append("")
    return lines


def render_docs(measurements: tuple[Measurement, ...]) -> str:
    """Render the complete generated tool reference."""
    lines = [
        "<!-- Generated by scripts/gen_tools_doc.py. Do not edit by hand. -->",
        "# Tool reference",
        "",
        "This file is generated from the in-process `list_tools()` surface of the three",
        "default MCP profiles, without local source or tool overrides, after schema",
        "compaction. Regenerate it with `uv run python scripts/gen_tools_doc.py`; CI",
        "runs the same command with `--check` and fails when this file or a README",
        "cost block is stale.",
        "",
        "`tools/list` bytes are the UTF-8 length of the compact, key-sorted",
        '`{"tools": [...]}` result with no whitespace. Token counts are the estimate',
        "`scripts/mcp_wire.py` and the dsh bundle gate share: each tool's compact JSON,",
        "a Cyrillic character as 1/3 token and any other character as 1/4.",
        "",
    ]
    lines.extend(render_profile_table(measurements))
    lines.append("")
    for measurement in measurements:
        lines.extend(render_tool_section(measurement))
    return "\n".join(lines).rstrip() + "\n"


def render_cost_block(language: str, measurements: tuple[Measurement, ...]) -> str:
    tokens = {measurement.profile.name: format_tokens(measurement.token_estimate) for measurement in measurements}
    if language == "ru":
        body = (
            "Так сделано потому, что описания инструментов занимают место в контексте.\n"
            f"Для сравнения цен это ≈{tokens['compare']} токенов, для режима с инспекцией\n"
            f"карточки — ≈{tokens['decision']}, для полного набора — ≈{tokens['full']}. Это оценка\n"
            "размера `tools/list`, а не счёт за запрос. [Методика](docs/TOOLS.md)."
        )
    else:
        body = (
            "A mounted server adds tool descriptions to the model context. Their estimated size is\n"
            f"≈{tokens['compare']} tokens for price comparison, ≈{tokens['decision']} for the decision profile\n"
            f"and ≈{tokens['full']} for the full set. These [tools/list estimates](docs/TOOLS.md)\n"
            "are not a measure of billed usage."
        )
    return f"<!-- tools-cost:start -->\n{body}\n<!-- tools-cost:end -->"


def render_readme(readme: str, measurements: tuple[Measurement, ...], language: str = "ru") -> str:
    """Rewrite the summary figures and the marked block in place: README.md is Russian, README.en.md English."""
    matches = COST_BLOCK.findall(readme)
    if len(matches) != 1:
        name = README_EN_PATH if language == "en" else README_PATH
        raise ValueError(f"{name} must contain exactly one tools-cost block, found {len(matches)}")
    # Only the size cell is generated; preserve the descriptions and the single-source row.
    unit = "инстр." if language == "ru" else "tools"
    for item in measurements:
        script = re.escape(item.profile.script)
        row = re.compile(rf"^([|] `{item.profile.name}`[^|\n]*<br>`{script}` [|] )[^|\n]*(?=[|])", re.MULTILINE)
        size = f"{item.tool_count} {unit} · ≈{format_tokens(item.token_estimate)} "
        readme = row.sub(r"\g<1>" + size, readme)
    return COST_BLOCK.sub(lambda _match: render_cost_block(language, measurements), readme)


DSH_MODE_LABELS = {
    "compare": "`compare-mcp` (recommended)",
    "decision": "`decision-mcp` (shortlist inspection)",
    "full": "`marketplace-mcp` (full)",
}


def count_dsh_skills(root: Path | None = None) -> int:
    """Count the post-sync catalog; standalone documentation trees may only have the bundle."""
    base = REPO_ROOT if root is None else root
    skills_dir = base / "skills"
    if not skills_dir.is_dir():
        skills_dir = base / "dsh" / "skills"
    if not skills_dir.is_dir():
        skills_dir = _SHIPPED_ROOT / "dsh" / "skills"
    return len(list(skills_dir.glob("*/SKILL.md")))


def render_dsh_cost_block(measurements: tuple[Measurement, ...], *, skill_count: int | None = None) -> str:
    """The dsh README mode table; a table cannot hold a comment, so the block holds all of it."""
    entries = count_dsh_skills() if skill_count is None else skill_count
    lines = [
        "<!-- tools-cost-dsh:start -->",
        "| Mode | Cost while mounted | Model-facing tools |",
        "|---|---|---|",
        f"| Skills only (default) | {entries} skill catalog entries; no MCP schemas | 0 |",
    ]
    for measurement in measurements:
        label = DSH_MODE_LABELS[measurement.profile.name]
        lines.append(
            f"| {label} | ~{format_tokens(measurement.token_estimate)} tokens per request | {measurement.tool_count} |"
        )
    lines.append("<!-- tools-cost-dsh:end -->")
    return "\n".join(lines)


def render_dsh_readme(readme: str, measurements: tuple[Measurement, ...], *, skill_count: int | None = None) -> str:
    """Rewrite the one marked mode table in dsh/README.md."""
    matches = DSH_COST_BLOCK.findall(readme)
    if len(matches) != 1:
        raise ValueError(f"dsh/README.md must contain exactly one tools-cost-dsh block, found {len(matches)}")
    return DSH_COST_BLOCK.sub(lambda _match: render_dsh_cost_block(measurements, skill_count=skill_count), readme)


# END_BLOCK_RENDER


# START_BLOCK_ACTIVATION
# Editorial order and line breaks only. Membership, count and script come from list_tools.
_ACTIVATION_ORDER = (
    "compare_prices",
    "compare_basket",
    "compare_from_url",
    "compare_price_history",
    "compare_review_signals",
    "compare_watchlist",
    "compare_sources",
    "compare_verify_offer",
    "compare_browser_snapshot",
)


def _activation_listing(default: Measurement) -> str:
    names = {tool["name"] for tool in default.tools}
    if not names or len(names) != default.tool_count:
        raise ValueError("expected distinct tools on the default compare mount")
    ordered = [name for name in _ACTIVATION_ORDER if name in names]
    ordered.extend(sorted(names.difference(ordered)))
    labels = [f"`{name}`" for name in ordered]
    if len(labels) > 1:
        labels[-2:] = [" and ".join(labels[-2:])]
    lines = (labels[:3], labels[3:7], labels[7:])
    return ",\n".join(", ".join(line) for line in lines if line)


def _render_activation(path: Path, text: str, default: Measurement) -> str:
    """Own just the first paragraph. Never consume the source-specific instructions below it."""
    heading = "## DSH activation"
    newline = "\r\n" if heading + "\r\n" in text else "\n"
    before, marker, section = text.partition(heading + newline * 2)
    old, blank, rest = section.partition(newline * 2)
    if (
        text.count(heading) != 1
        or not marker
        or not old.startswith("In DeepSeek Harness ")
        or not blank
        or not rest.strip()
    ):
        raise ValueError(f"{path} must contain one DSH activation paragraph followed by the skill instructions")
    # Some guides keep the first sentence on one line. Do not reflow their prose.
    wrap = " " if "exposes exactly" in old else newline
    listing = _activation_listing(default).replace("\n", newline)
    paragraph = (
        f"In DeepSeek Harness the default profile mounts `{default.profile.script}`, which exposes{wrap}"
        f"exactly {default.tool_count} tools: {listing}."
    )
    return before + marker + paragraph + blank + rest


# END_BLOCK_ACTIVATION


# START_BLOCK_IO
def _skill_updates(root: Path, default: Measurement) -> dict[Path, str]:
    """Return only changed files. The standalone bundle has real copies, not links."""
    primary = root / "skills"
    vendor = root / "dsh" / "skills"
    if not primary.is_dir():
        return {}
    sources = sorted(primary.glob("*/SKILL.md"))
    expected = {path.relative_to(primary) for path in sources}
    for mirror in sorted(vendor.glob("*/SKILL.md")):
        relative = mirror.relative_to(vendor)
        if relative not in expected:
            raise ValueError(f"unmatched dsh/skills/{relative.as_posix()}; inspect it before regenerating")
    updates: dict[Path, str] = {}
    base = root.resolve()
    for path in sources:
        mirror = vendor / path.relative_to(primary)
        for target in (path, mirror):
            if target.resolve() != base / target.relative_to(root):
                raise ValueError(f"refusing to generate a linked skill: {target}")
        original = path.read_bytes().decode("utf-8")
        rendered = original if path.parent.name == "compare-prices" else _render_activation(path, original, default)
        if original != rendered:
            updates[path] = rendered
        if not mirror.is_file() or mirror.read_bytes() != rendered.encode("utf-8"):
            updates[mirror] = rendered
    return updates


def render_outputs(root: Path) -> dict[Path, str]:
    """Render the reference, README blocks and pending skill updates for ``root`` without writing anything."""
    measurements = collect_profiles()
    default = next(m for m in measurements if m.profile.name == "compare")
    readme = (root / README_PATH).read_text(encoding="utf-8")
    readme_en = (root / README_EN_PATH).read_text(encoding="utf-8")
    dsh_readme = (root / DSH_README_PATH).read_text(encoding="utf-8")
    return {
        root / DOCS_PATH: render_docs(measurements),
        root / README_PATH: render_readme(readme, measurements, "ru"),
        root / README_EN_PATH: render_readme(readme_en, measurements, "en"),
        root / DSH_README_PATH: render_dsh_readme(dsh_readme, measurements, skill_count=count_dsh_skills(root)),
        **_skill_updates(root, default),
    }


def write_outputs(outputs: dict[Path, str]) -> None:
    for path, text in outputs.items():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(text.encode("utf-8"))


def check_outputs(root: Path) -> list[str]:
    """Return stale-file messages; an empty list means all generated outputs are current."""
    problems: list[str] = []
    stale = {
        root / DOCS_PATH: STALE_DOCS,
        root / README_PATH: STALE_README,
        root / README_EN_PATH: STALE_README_EN,
        root / DSH_README_PATH: STALE_DSH_README,
    }
    for path, text in render_outputs(root).items():
        if path not in stale:
            # _skill_updates includes only missing or byte-different entries.
            relative = path.relative_to(root).as_posix()
            problems.append(f"{relative} is stale; run scripts/gen_tools_doc.py")
        elif not path.is_file() or path.read_text(encoding="utf-8") != text:
            problems.append(stale[path])
    return problems


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="fail instead of writing when any file is stale")
    args = parser.parse_args(argv)

    if args.check:
        problems = check_outputs(REPO_ROOT)
        for problem in problems:
            print(problem, file=sys.stderr)
        return 1 if problems else 0

    outputs = render_outputs(REPO_ROOT)
    write_outputs(outputs)
    for path in outputs:
        print(f"wrote {path.relative_to(REPO_ROOT)}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
# END_BLOCK_IO

"""The generated tool reference must describe every tool once and stay fresh.

These tests derive their expectations from the public ``list_tools`` surface and
the documented measurement rule, not from a checked-in copy of the table.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from dataclasses import replace
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))
import gen_tools_doc as gen

STALE_README = """# Test README

<!-- tools-cost:start -->
old Russian numbers
<!-- tools-cost:end -->
"""

STALE_README_EN = """# Test README (English)

<!-- tools-cost:start -->
old English numbers
<!-- tools-cost:end -->
"""


STALE_DSH_README = """# dsh
<!-- tools-cost-dsh:start -->
| old | table |
<!-- tools-cost-dsh:end -->
"""


def _seed_readme_en(root: Path) -> Path:
    path = root / "README.en.md"
    path.write_text(STALE_README_EN, encoding="utf-8", newline="\n")
    return path


def _seed_dsh_readme(root: Path) -> Path:
    path = root / "dsh" / "README.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(STALE_DSH_README, encoding="utf-8", newline="\n")
    return path


@pytest.fixture(scope="module")
def measurements() -> tuple[gen.Measurement, ...]:
    return gen.collect_profiles()


@pytest.mark.req("R-DOCS-TOOLS")
def test_generator_ignores_local_profile_switches_in_fresh_processes(tmp_path: Path) -> None:
    """Exercise writing and checking in new interpreters, before either server is imported."""
    paths = (gen.DOCS_PATH, gen.README_PATH, gen.README_EN_PATH, gen.DSH_README_PATH)
    for relative in paths[1:]:
        dest = tmp_path / relative
        dest.parent.mkdir(exist_ok=True)
        dest.write_bytes((gen.REPO_ROOT / relative).read_bytes())

    clean = os.environ.copy()
    for key in ("MARKETPLACE_GROCERY_TOOLS", "MARKETPLACE_SOURCES", "MCP_FEEDBACK_DB"):
        clean.pop(key, None)
    configured = dict(clean, MARKETPLACE_GROCERY_TOOLS="1", MARKETPLACE_SOURCES="wb")
    # Use the real CLI, substituting only a private destination for the published files.
    command = [
        sys.executable,
        "-c",
        "import gen_tools_doc as gen,sys; from pathlib import Path; "
        "gen.REPO_ROOT=Path(sys.argv.pop(1)); raise SystemExit(gen.main())",
        str(tmp_path),
    ]
    cwd = Path(gen.__file__).parent
    subprocess.run(command, cwd=cwd, env=clean, check=True, timeout=120)
    expected = {path: (tmp_path / path).read_bytes() for path in paths}
    subprocess.run(command, cwd=cwd, env=configured, check=True, timeout=120)
    changed = [str(path) for path, data in expected.items() if (tmp_path / path).read_bytes() != data]
    assert not changed, f"Local profile switches changed published files: {changed}"
    subprocess.run([*command, "--check"], cwd=cwd, env=configured, check=True, timeout=120)


@pytest.mark.req("R-DOCS-TOOLS")
@pytest.mark.parametrize(("path", "lang"), [(gen.README_PATH, "ru"), (gen.README_EN_PATH, "en")])
def test_profile_summary_uses_the_same_measurements_as_the_generated_block(
    path: Path, lang: str, measurements: tuple[gen.Measurement, ...]
) -> None:
    readme = (gen.REPO_ROOT / path).read_text(encoding="utf-8")
    label = "инстр." if lang == "ru" else "tools"
    # An independent changed measurement exposes hand-written numbers even after the initial sync.
    changed = tuple(replace(m, tools=m.tools[:-1]) for m in measurements)
    for sample in (measurements, changed):
        rendered = gen.render_readme(readme, sample, lang)
        for m in sample:
            prefix = f"| `{m.profile.name}`"
            (row,) = (line for line in rendered.splitlines() if line.startswith(prefix))
            assert f"| {m.tool_count} {label} · ≈{gen.format_tokens(m.token_estimate)} |" in row
        assert gen.render_readme(rendered, sample, lang) == rendered


@pytest.mark.req("R-DOCS-TOOLS")
def test_generated_docs_are_deterministic_between_runs() -> None:
    first = gen.render_docs(gen.collect_profiles())
    second = gen.render_docs(gen.collect_profiles())

    assert first == second
    assert "\r" not in first


@pytest.mark.req("R-DOCS-TOOLS")
def test_every_tool_of_each_profile_appears_exactly_once(measurements: tuple[gen.Measurement, ...]) -> None:
    for measurement in measurements:
        docs = gen.render_docs((measurement,))
        rows = [line for line in docs.splitlines() if line.startswith("| `")]
        names = [line.split("`")[1] for line in rows]

        assert len(rows) == measurement.tool_count
        assert names == sorted(str(tool["name"]) for tool in measurement.tools)
        assert len(set(names)) == len(names)


@pytest.mark.req("R-TOOL-RESOURCES")
def test_each_profile_lists_the_resources_it_serves(measurements: tuple[gen.Measurement, ...]) -> None:
    """The reference half moved to resources, so the docs name them.

    Each tool description points at ``guide://<source>/<tool>``; a published
    table that never mentions the guides would leave a reader hunting for field
    lists that are no longer in the description.
    """
    docs = gen.render_docs(measurements)

    for measurement in measurements:
        section = gen.render_tool_section(measurement)
        header = next(line for line in section if line.startswith("Resources ("))
        assert header.startswith(f"Resources ({measurement.resource_count}):")
        for uri in measurement.resources:
            assert f"`{uri}`" in header
    assert gen.render_resources(()) == "—"

    assert "marketplace://errors" in docs


@pytest.mark.req("R-DOCS-TOOLS")
def test_profile_table_uses_the_measured_payload_and_stated_token_rule(
    measurements: tuple[gen.Measurement, ...],
) -> None:
    docs = gen.render_docs(measurements)
    assert "a Cyrillic character as 1/3 token and any other character as 1/4" in docs

    def by_the_stated_rule(tool: dict) -> int:
        text = json.dumps(tool, ensure_ascii=False, separators=(",", ":"))
        cyrillic = sum(1 for ch in text if "\u0400" <= ch <= "\u04ff")
        return int(cyrillic / 3.0 + (len(text) - cyrillic) / 4.0)

    for measurement in measurements:
        expected_tokens = sum(by_the_stated_rule(dict(tool)) for tool in measurement.tools)
        row = (
            f"| {measurement.profile.name} | `{measurement.profile.script}` | "
            f"{measurement.tool_count} | {len(measurement.payload)} | "
            f"≈{gen.format_tokens(expected_tokens)} |"
        )
        assert row in docs
        assert measurement.token_estimate == expected_tokens


@pytest.mark.req("R-DOCS-TOOLS")
def test_check_rejects_a_stale_docs_file_and_accepts_a_fresh_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    (tmp_path / "README.md").write_text(STALE_README, encoding="utf-8", newline="\n")
    _seed_readme_en(tmp_path)
    _seed_dsh_readme(tmp_path)
    gen.write_outputs(gen.render_outputs(tmp_path))
    monkeypatch.setattr(gen, "REPO_ROOT", tmp_path)

    assert gen.main(["--check"]) == 0

    docs = tmp_path / "docs" / "TOOLS.md"
    docs.write_text(docs.read_text(encoding="utf-8") + "\nstale line\n", encoding="utf-8", newline="\n")
    assert gen.main(["--check"]) == 1
    assert gen.STALE_DOCS in capsys.readouterr().err


@pytest.mark.req("R-DOCS-TOOLS")
def test_readme_cost_blocks_are_rewritten_and_checked(
    tmp_path: Path, measurements: tuple[gen.Measurement, ...]
) -> None:
    rendered = gen.render_readme(STALE_README, measurements, "ru")
    rendered_en = gen.render_readme(STALE_README_EN, measurements, "en")

    assert rendered.count("<!-- tools-cost:start -->") == 1
    assert rendered_en.count("<!-- tools-cost:start -->") == 1
    assert "old Russian numbers" not in rendered
    assert "old English numbers" not in rendered_en
    assert "Так сделано" in rendered
    assert "A mounted server" in rendered_en
    for measurement in measurements:
        assert f"≈{gen.format_tokens(measurement.token_estimate)}" in rendered
        assert f"≈{gen.format_tokens(measurement.token_estimate)}" in rendered_en
    assert gen.render_readme(rendered, measurements, "ru") == rendered
    assert gen.render_readme(rendered_en, measurements, "en") == rendered_en
    with pytest.raises(ValueError, match="exactly one tools-cost block"):
        gen.render_readme(STALE_README + STALE_README_EN, measurements, "ru")

    (tmp_path / "README.md").write_text(rendered, encoding="utf-8", newline="\n")
    _seed_readme_en(tmp_path)
    _seed_dsh_readme(tmp_path)
    gen.write_outputs(gen.render_outputs(tmp_path))
    assert gen.check_outputs(tmp_path) == []

    readme = tmp_path / "README.md"
    readme.write_text(
        readme.read_text(encoding="utf-8").replace("Так сделано", "stale Russian numbers\nТак сделано", 1),
        encoding="utf-8",
        newline="\n",
    )
    assert gen.check_outputs(tmp_path) == [gen.STALE_README]

    readme_en = tmp_path / "README.en.md"
    readme.write_text(rendered, encoding="utf-8", newline="\n")
    readme_en.write_text(STALE_README_EN, encoding="utf-8", newline="\n")
    assert gen.check_outputs(tmp_path) == [gen.STALE_README_EN]


@pytest.mark.req("R-DOCS-TOOLS")
def test_parameter_rendering_covers_required_default_enum_and_array() -> None:
    schema = {
        "type": "object",
        "properties": {
            "query": {"type": "string"},
            "page": {"type": "integer", "default": 1},
            "sort": {"type": "string", "enum": ["price", "rating"], "default": "price"},
            "ids": {"type": "array", "items": {"type": "integer"}},
            "note": {"anyOf": [{"type": "string"}, {"type": "null"}], "default": None},
        },
        "required": ["query", "ids"],
    }

    rendered = gen.render_parameters(schema)

    assert rendered == (
        'query: string, page: integer = 1, sort: string (one of "price", "rating") = "price", '
        "ids: array[integer], note: string = null"
    )
    assert "'price'" not in rendered


def test_dsh_readme_mode_table_is_generated_and_checked(
    tmp_path: Path, measurements: tuple[gen.Measurement, ...]
) -> None:
    """The dsh README repeats the per-mode cost; it comes from the same measurement."""
    rendered = gen.render_dsh_readme(STALE_DSH_README, measurements)

    assert "| old | table |" not in rendered
    for measurement in measurements:
        row = f"~{gen.format_tokens(measurement.token_estimate)} tokens per request | {measurement.tool_count} |"
        assert row in rendered
    assert gen.render_dsh_readme(rendered, measurements) == rendered
    with pytest.raises(ValueError, match="exactly one tools-cost-dsh block"):
        gen.render_dsh_readme("# no block\n", measurements)

    (tmp_path / "README.md").write_text(STALE_README, encoding="utf-8", newline="\n")
    _seed_readme_en(tmp_path)
    dsh_readme = _seed_dsh_readme(tmp_path)
    gen.write_outputs(gen.render_outputs(tmp_path))
    assert gen.check_outputs(tmp_path) == []
    dsh_readme.write_text(STALE_DSH_README, encoding="utf-8", newline="\n")
    assert gen.check_outputs(tmp_path) == [gen.STALE_DSH_README]


@pytest.mark.req("R-DOCS-TOOLS")
def test_the_printed_token_numbers_follow_the_stated_rule(measurements: tuple[gen.Measurement, ...]) -> None:
    """The published cost must be the rule's result, not the estimator's echo (audit S4-F18).

    ``Measurement.token_estimate`` *is* ``mcp_wire.wire_tokens(...)``, so
    comparing the two proved nothing. The number is therefore recomputed here,
    by hand, from the documented rule ("a Cyrillic character as 1/3 token and
    any other character as 1/4"), and the figures an operator reads - the
    README cost blocks, the dsh bundle table and the per-profile header - are
    checked against it.
    """

    def by_the_stated_rule(tool: dict) -> int:
        text = json.dumps(tool, ensure_ascii=False, separators=(",", ":"))
        cyrillic = sum(1 for ch in text if "\u0400" <= ch <= "\u04ff")
        return int(cyrillic / 3.0 + (len(text) - cyrillic) / 4.0)

    readme = gen.render_readme(STALE_README, measurements, "ru") + gen.render_readme(
        STALE_README_EN, measurements, "en"
    )
    dsh_readme = gen.render_dsh_readme(STALE_DSH_README, measurements)
    docs = gen.render_docs(measurements)

    expected = {
        measurement.profile.name: gen.format_tokens(sum(by_the_stated_rule(dict(tool)) for tool in measurement.tools))
        for measurement in measurements
    }

    # The README blocks publish the three costs: every number in them is a
    # measured one, and none of the three is missing.
    assert set(re.findall(r"≈([0-9.]+k?)", readme)) == set(expected.values())

    for measurement in measurements:
        printed = expected[measurement.profile.name]
        label = gen.DSH_MODE_LABELS[measurement.profile.name]
        assert f"| {label} | ~{printed} tokens per request | {measurement.tool_count} |" in dsh_readme
        assert f"(≈{printed} tokens)" in docs


@pytest.mark.req("R-DOCS-TOOLS")
def test_dsh_readme_counts_skill_catalog_entries_dynamically(
    tmp_path: Path, measurements: tuple[gen.Measurement, ...]
) -> None:
    """Adding a new skill directory must update the dsh README skill count instead of hardcoding 14."""
    (tmp_path / "README.md").write_text(STALE_README, encoding="utf-8", newline="\n")
    _seed_readme_en(tmp_path)
    _seed_dsh_readme(tmp_path)
    for name in ("skill-a", "skill-b", "skill-c"):
        skill = tmp_path / "dsh" / "skills" / name / "SKILL.md"
        skill.parent.mkdir(parents=True)
        skill.write_text("# skill\n", encoding="utf-8")

    outputs = gen.render_outputs(tmp_path)
    dsh_text = outputs[tmp_path / gen.DSH_README_PATH]
    assert "| Skills only (default) | 3 skill catalog entries; no MCP schemas | 0 |" in dsh_text


def _activation_sample(root: Path, name: str = "sample-connector") -> tuple[Path, Path]:
    (root / gen.README_PATH).write_text(STALE_README, encoding="utf-8")
    _seed_readme_en(root)
    _seed_dsh_readme(root)
    source = root / "skills" / name / "SKILL.md"
    mirror = root / "dsh" / "skills" / name / "SKILL.md"
    source.parent.mkdir(parents=True)
    mirror.parent.mkdir(parents=True)
    original = (gen.REPO_ROOT / "skills/cian-connector/SKILL.md").read_bytes()
    source.write_bytes(original)
    mirror.write_bytes(original)
    return source, mirror


@pytest.mark.req("R-DOCS-TOOLS", "R-SKILL-DSH-BLOCK")
def test_activation_update_uses_measured_tools_and_keeps_the_rest(
    tmp_path: Path, measurements: tuple[gen.Measurement, ...], monkeypatch: pytest.MonkeyPatch
) -> None:
    source, mirror = _activation_sample(tmp_path)
    before = source.read_bytes()
    head, section = before.split(b"## DSH activation\n\n")
    _, tail = section.split(b"\n\n", 1)
    assert b"Cian" in tail
    default, *other = measurements
    removed = {"compare_sources", "compare_watchlist"}
    kept = [t for t in default.tools if t["name"] not in removed]
    tools = (*kept, {**default.tools[0], "name": "new_check"})
    sample = (replace(default, tools=tools), *other)
    monkeypatch.setattr(gen, "collect_profiles", lambda: sample)
    outputs = gen.render_outputs(tmp_path)
    assert source.read_bytes() == mirror.read_bytes() == before
    gen.write_outputs(outputs)
    current = source.read_bytes()
    assert current != before and mirror.read_bytes() == current
    assert current.startswith(head + b"## DSH activation\n\n") and current.endswith(b"\n\n" + tail)
    paragraph = current.split(b"## DSH activation\n\n")[1].split(b"\n\n")[0].decode()
    assert f"exactly {len(tools)} tools" in paragraph
    assert sorted(re.findall(r"`([a-z_]+)`", paragraph)) == sorted(t["name"] for t in tools)
    assert not gen.check_outputs(tmp_path)
    gen.write_outputs(gen.render_outputs(tmp_path))
    assert source.read_bytes() == mirror.read_bytes() == current


@pytest.mark.req("R-DOCS-TOOLS", "R-SKILL-DSH-BLOCK")
@pytest.mark.parametrize("drift", ["source", "mirror", "missing"])
def test_activation_check_reports_the_exact_path_without_writing(tmp_path: Path, drift: str) -> None:
    source, mirror = _activation_sample(tmp_path)
    gen.write_outputs(gen.render_outputs(tmp_path))
    path = source if drift == "source" else mirror
    clean = path.read_bytes()
    if drift == "missing":
        path.unlink()
    else:
        header, marker, section = clean.partition(b"## DSH activation\n\n")
        path.write_bytes(header + marker + section.replace(b"`compare_prices`", b"`obsolete`", 1))
    problems = gen.check_outputs(tmp_path)
    assert len(problems) == 1 and path.relative_to(tmp_path).as_posix() in problems[0]
    if drift == "missing":
        assert not path.exists()
    else:
        assert b"`obsolete`" in path.read_bytes()
    gen.write_outputs(gen.render_outputs(tmp_path))
    assert source.read_bytes() == mirror.read_bytes() == clean
    assert not gen.check_outputs(tmp_path)


@pytest.mark.req("R-DOCS-TOOLS", "R-SKILL-DSH-BLOCK")
@pytest.mark.parametrize("damage", ["absent", "repeated", "unterminated"])
def test_activation_does_not_guess_which_paragraph_to_replace(tmp_path: Path, damage: str) -> None:
    source, mirror = _activation_sample(tmp_path)
    original = source.read_bytes()
    prior, marker, body = original.partition(b"## DSH activation\n\n")
    if damage == "absent":
        broken = prior
    elif damage == "repeated":
        broken = original + marker + body
    else:
        broken = prior + marker + body.replace(b"\n\n", b"\n")
    source.write_bytes(broken)
    with pytest.raises(ValueError, match="sample-connector"):
        gen.render_outputs(tmp_path)
    assert source.read_bytes() == broken and mirror.read_bytes() == original


@pytest.mark.req("R-DOCS-TOOLS", "R-SKILL-DSH-BLOCK")
def test_activation_refuses_an_extra_mirror_entry_without_removing_it(tmp_path: Path) -> None:
    _, mirror = _activation_sample(tmp_path)
    extra = mirror.parents[1] / "extra" / "SKILL.md"
    extra.parent.mkdir()
    extra.write_bytes(b"local file\n")
    with pytest.raises(ValueError, match=r"extra/SKILL[.]md"):
        gen.render_outputs(tmp_path)
    assert extra.read_bytes() == b"local file\n"


@pytest.mark.req("R-DOCS-TOOLS", "R-SKILL-DSH-BLOCK")
@pytest.mark.parametrize("short_lead", [False, True])
def test_activation_preserves_line_endings_and_detects_byte_drift(tmp_path: Path, short_lead: bool) -> None:
    source, mirror = _activation_sample(tmp_path)
    original = source.read_bytes()
    if short_lead:
        original = original.replace(b"exposes\nexactly", b"exposes exactly")
    expected = original.replace(b"\n", b"\r\n")
    header, marker, body = expected.partition(b"## DSH activation\r\n\r\n")
    source.write_bytes(header + marker + body.replace(b"`compare_prices`", b"`obsolete`", 1))
    gen.write_outputs(gen.render_outputs(tmp_path))
    assert source.read_bytes() == mirror.read_bytes() == expected
    mirror.write_bytes(original)
    problems = gen.check_outputs(tmp_path)
    assert len(problems) == 1 and "dsh/skills/sample-connector/SKILL.md" in problems[0]
    assert source.read_bytes() == expected and mirror.read_bytes() == original

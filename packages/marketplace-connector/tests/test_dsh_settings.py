"""Contracts for the optional DSH host and the separately installable skill layer."""

# START_MODULE_CONTRACT
# PURPOSE: Pin the native package boundary and the server registry behind its offline commands.
# SCOPE: Repository inputs and one isolated Node process. No user profile, live server or network.
# DEPENDS: M-SOURCES; pytest; Node; stdlib json,os,pathlib,shutil,subprocess.
# LINKS: M-DSH-SETTINGS; R-DSH-SETTINGS; R-SOURCE-REGISTRY; R-SKILL-DSH-BLOCK.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# test_skill_layer_stays_declarative: Additional catalog is opt-in and keeps the legacy guards.
# test_optional_package_layout: Native settings are separate from optional shopping and browser code.
# test_native_source_index: Every category, alias and tool marker is a projection of M-SOURCES.
# test_native_commands: Exercise the executable contract with no access to the operator configuration.
# END_MODULE_MAP

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest
from mcp_core.sources import ALIASES, SOURCES

ROOT = Path(__file__).resolve().parents[3]
LEGACY = ROOT / "dsh"
NATIVE = ROOT / "dsh-native"


@pytest.mark.req("R-DSH-SETTINGS.compatibility", "R-SKILL-DSH-BLOCK")
def test_skill_layer_stays_declarative() -> None:
    manifest = json.loads((LEGACY / "package.json").read_text(encoding="utf-8"))
    patch = (LEGACY / "cordis.patch.yml").read_text(encoding="utf-8")
    assert {"skills", "grocery-skills", "cordis.patch.yml"} <= set(manifest["files"])
    assert "exports" not in manifest and "dependencies" not in manifest
    assert len(list((LEGACY / "skills").glob("*/SKILL.md"))) == 53
    assert patch.count("disabled: !!js") == patch.count("name: '@deepseek-ai/dsh-mcp-client'") == 3
    grocery = patch.split("- id: ru-marketplace-grocery-skills", 1)[1].split("- id:", 1)[0]
    assert "providerName: ru-marketplace-grocery" in grocery and "includeDefaultRoots: false" in grocery
    assert "customSkillDirs: !!js" in grocery and "process.env.MARKETPLACE_GROCERY_TOOLS === '1'" in grocery
    assert "'grocery-skills'" in grocery and ": []" in grocery


@pytest.mark.req("R-DSH-SETTINGS.compatibility", "R-VERSION")
def test_optional_package_layout() -> None:
    manifest = json.loads((NATIVE / "package.json").read_text(encoding="utf-8"))
    assert manifest["name"] == "ru-marketplace-mcp-dsh-native"
    assert manifest["version"] == json.loads((LEGACY / "package.json").read_text(encoding="utf-8"))["version"]
    assert manifest["engines"]["dsh"] == "^0.4.0-rc.2"
    assert not manifest.keys() & {"scripts", "dependencies", "optionalDependencies", "bundledDependencies"}
    assert {"cordis.patch.yml", "setup", "browser", "shopping", "locale"} <= set(manifest["files"])
    exports = manifest["exports"]
    assert (NATIVE / exports["./setup"]).is_file()
    assert exports["./package.json"] == "./package.json"
    assert exports["."] == "./shopping/index.js" and exports["./client"] == "./shopping/client.cjs"
    assert exports["./browser"] == "./browser/index.js"
    for lang in ("en", "ru"):
        titles = set()
        for locale in ("./locale/*.json", "./setup/locale/*.json"):
            resource = NATIVE / exports[locale].replace("*", lang)
            meta = json.loads(resource.read_text(encoding="utf-8"))["meta"]
            assert meta["title"].strip() and meta["description"].strip()
            titles.add(meta["title"])
        assert len(titles) == 2, "Make the setup and shopping rows distinguishable in Plugins"
    body = (NATIVE / manifest["dsh"]["bundle"]["patch"]).read_text(encoding="utf-8")
    assert "- id: ru-marketplace-setup" in body and "name: 'ru-marketplace-mcp-dsh-native/setup'" in body
    assert "enabled: false" in body and "RU_MARKETPLACE_MCP_SHOPPING_UI !== '1'" in body
    assert "@deepseek-ai/dsh-mcp-client" not in body and "servers:" not in body


@pytest.mark.req("R-DSH-SETTINGS.mount", "R-SOURCE-REGISTRY", "R-SOURCE-CATEGORY-PRESETS.registry")
def test_native_source_index() -> None:
    """The npm package cannot import Python; pin its derived catalog in both directions."""
    exported = json.loads((NATIVE / "setup" / "catalog.json").read_text(encoding="utf-8"))
    assert exported == {
        "aliases": ALIASES,
        "marketplaces": {
            source.name: {
                "categories": list(source.categories),
                "marker": source.card_tool or source.listing_tool,
                "prefix": source.tool_prefix,
            }
            for source in SOURCES
            if source.kind == "marketplace"
        },
    }


@pytest.mark.req("R-DSH-SETTINGS.mount", "R-DSH-SETTINGS.consent", "R-DSH-SETTINGS.diagnostics", "R-CREDENTIALS")
def test_native_commands() -> None:
    node = shutil.which("node")
    assert node, "Node is required for the offline DSH contract tests"
    result = subprocess.run(
        [node, str(ROOT / "scripts" / "test_dsh_settings.mjs")],
        cwd=ROOT,
        env={key: os.environ[key] for key in ("PATH", "SystemRoot") if key in os.environ},
        capture_output=True,
        encoding="utf-8",
        timeout=30,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr

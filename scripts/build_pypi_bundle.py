#!/usr/bin/env python3
"""Build the additional PyPI bundle without changing the uv workspace.

Run from the synced dev environment: python scripts/build_pypi_bundle.py
Use --print-pyproject to inspect derived metadata without writing or building.
"""
# START_MODULE_CONTRACT
# PURPOSE: Derive one publishable distribution from workspace manifests and stage/build its sources locally.
# SCOPE: Root metadata, third-party dependency and console-script unions, import packages, wheel/sdist output.
# DEPENDS: packaging.requirements/utils; stdlib; uv on PATH (or UV); hatchling as the generated build backend.
# LINKS: M-PYPI-BUNDLE; R-PYPI-BUNDLE; R-PYPI-PUBLISH.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# workspace_members: Discover manifests from the root uv workspace patterns, including exclusions.
# bundle_project: Derive metadata, reject ambiguous dependencies/scripts/import destinations and select sources.
# rewrite_readme_for_pypi: Collapse <picture> to a light <img> and turn relative README links into tagged GitHub URLs.
# render_pyproject: Serialize the generated project as portable TOML with LF line endings (UTF-8 on stdout).
# build_bundle: Stage selected files, run uv build and copy exactly one wheel and sdist to the output.
# main: Handle --out and the no-build --print-pyproject mode; report failures on stderr.
# END_MODULE_MAP

from __future__ import annotations

import argparse
import copy
import html
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import tomllib
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from packaging.requirements import Requirement
from packaging.utils import canonicalize_name

REPO_ROOT = Path(__file__).resolve().parents[1]

# START_BLOCK_METADATA


def workspace_members(root: Path) -> list[Path]:
    """Resolve the workspace's own member/exclude patterns, not a second list."""
    workspace = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))["tool"]["uv"]["workspace"]
    excluded = {path for pattern in workspace.get("exclude", []) for path in root.glob(pattern)}
    members = sorted(
        {
            path / "pyproject.toml"
            for pattern in workspace["members"]
            for path in root.glob(pattern)
            if path not in excluded and (path / "pyproject.toml").is_file()
        }
    )
    if not members:
        raise ValueError("The root uv workspace has no member manifests")
    return members


# START_CONTRACT: bundle_project
# PURPOSE: Derive the full bundle contract without merging incompatible constraints or guessing script owners.
# INPUTS: Checkout root whose member manifests declare dependency/script/wheel-package metadata.
# OUTPUTS: Hatchling project dictionary, with only third-party dependencies and repository-relative source paths.
# SIDE_EFFECTS: Read manifests and check package directories; no writes, builds or imports of connector code.
# END_CONTRACT: bundle_project


def bundle_project(root: Path = REPO_ROOT) -> dict[str, Any]:
    root = root.resolve()
    root_project = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    project = copy.deepcopy(
        {
            key: value
            for key, value in root_project.items()
            if key
            in {
                "name",
                "version",
                "description",
                "readme",
                "license",
                "license-files",
                "urls",
                "classifiers",
                "requires-python",
                "authors",
                "maintainers",
                "keywords",
            }
        }
    )
    members = {manifest: tomllib.loads(manifest.read_text(encoding="utf-8")) for manifest in workspace_members(root)}
    workspace_names = {canonicalize_name(member["project"]["name"]) for member in members.values()}
    constraints: dict[str, tuple[Requirement, str, Path]] = {}
    dependencies: set[str] = set()
    scripts: dict[str, str] = {}
    script_owners: dict[str, Path] = {}
    force_include: dict[str, str] = {}
    package_owners: dict[str, Path] = {}

    for manifest, member in members.items():
        metadata = member["project"]
        requirements = list(metadata.get("dependencies", []))
        for extra in metadata.get("optional-dependencies", {}).values():
            requirements.extend(extra)
        for text in requirements:
            requirement = Requirement(text)
            name = canonicalize_name(requirement.name)
            if name in workspace_names:
                continue
            previous = constraints.get(name)
            if previous is not None:
                old, old_text, owner = previous
                if requirement.specifier != old.specifier or requirement.url != old.url:
                    raise ValueError(
                        f"Conflicting dependency {name}: {old_text!r} ({owner.relative_to(root)}) vs "
                        f"{text!r} ({manifest.relative_to(root)}); align member specifiers explicitly"
                    )
            constraints[name] = (requirement, text, manifest)
            requirement.name = name
            requirement.extras = {canonicalize_name(extra) for extra in requirement.extras}
            dependencies.add(str(requirement))
        for name, target in metadata.get("scripts", {}).items():
            if name in scripts or name == project["name"]:
                script_owner = script_owners.get(name)
                raise ValueError(f"Console script clash {name!r}: {script_owner or 'bundle alias'} vs {manifest}")
            scripts[name] = target
            script_owners[name] = manifest
        for package in member["tool"]["hatch"]["build"]["targets"]["wheel"]["packages"]:
            source = (manifest.parent / package).resolve()
            relative = source.relative_to(root).as_posix()
            if not source.is_dir() or not (source / "py.typed").is_file():
                raise ValueError(f"Import package or py.typed missing: {relative}")
            destination = source.name
            if destination in package_owners:
                raise ValueError(f"Import package clash {destination!r}: {package_owners[destination]} vs {manifest}")
            force_include[relative] = destination
            package_owners[destination] = manifest

    scripts[project["name"]] = scripts["marketplace-mcp"]
    project["dependencies"] = sorted(dependencies)
    project["scripts"] = dict(sorted(scripts.items()))
    # The README is the long description only: force-including it would drop a
    # bare README.md into the root of site-packages.
    readme_path = _readme_path(project)
    return {
        "build-system": {"requires": ["hatchling"], "build-backend": "hatchling.build"},
        "project": project,
        "tool.hatch.build.targets.wheel": {"bypass-selection": True},
        "tool.hatch.build.targets.wheel.force-include": dict(sorted(force_include.items())),
        "tool.hatch.build.targets.sdist": {"include": ["/pyproject.toml", "/packages", f"/{readme_path}", "/LICENSE"]},
    }


def _readme_path(project: dict[str, Any]) -> str:
    readme = project["readme"]
    return str(readme if isinstance(readme, str) else readme["file"])


_FENCE_OPEN_RE = re.compile(r"^[ ]{0,3}(`{3,}|~{3,})")
_PICTURE_RE = re.compile(r"<picture\b[^>]*>(.*?)</picture>", re.DOTALL | re.IGNORECASE)
_SOURCE_TAG_RE = re.compile(r"<source\b([^>]*)>", re.DOTALL | re.IGNORECASE)
_IMG_TAG_RE = re.compile(r"<img\b([^>]*)>", re.DOTALL | re.IGNORECASE)
_ANCHOR_TAG_RE = re.compile(r"<a\b([^>]*)>", re.DOTALL | re.IGNORECASE)
_ATTR_RE = re.compile(r'([a-zA-Z_:][-a-zA-Z0-9_:.]*)\s*=\s*"([^"]*)"')
_ATTR_SQ_RE = re.compile(r"([a-zA-Z_:][-a-zA-Z0-9_:.]*)\s*=\s*'([^']*)'")
_MD_IMAGE_RE = re.compile(r"!\[([^\]\n]*)\]\(([^)\s]+)")
_MD_LINK_TARGET_RE = re.compile(r"\]\(([^)\s]+)")
_SCHEME_RE = re.compile(r"^[a-zA-Z][a-zA-Z0-9+.-]*:")


def _github_slug(repo_url: str) -> str | None:
    parts = urlsplit(repo_url.strip())
    if parts.scheme not in {"http", "https"} or parts.netloc.lower() != "github.com":
        return None
    segments = [part for part in parts.path.strip("/").split("/") if part]
    if len(segments) != 2:
        return None
    owner, repo = segments[0], segments[1].removesuffix(".git")
    return f"{owner}/{repo}" if owner and repo else None


def _repo_url_from_project(project: dict[str, Any]) -> str | None:
    urls = project.get("urls")
    if not isinstance(urls, dict):
        return None
    for key in ("Repository", "Source", "Homepage"):
        value = urls.get(key)
        if isinstance(value, str) and _github_slug(value) is not None:
            return value
    return None


def _is_relative_url(target: str) -> bool:
    stripped = target.strip()
    if not stripped or stripped.startswith(("#", "/", "//")):
        return False
    return _SCHEME_RE.match(stripped) is None


def _normalize_relative(target: str) -> str:
    cleaned = target.strip()
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    return cleaned


def _parse_attrs(attr_text: str) -> dict[str, str]:
    attrs: dict[str, str] = {}
    for match in _ATTR_RE.finditer(attr_text):
        attrs[match.group(1).lower()] = html.unescape(match.group(2))
    for match in _ATTR_SQ_RE.finditer(attr_text):
        key = match.group(1).lower()
        attrs.setdefault(key, html.unescape(match.group(2)))
    return attrs


def _split_fenced_blocks(text: str) -> list[tuple[bool, str]]:
    """Split markdown into ``(is_fenced, chunk)`` pieces without matching inside fenced code."""
    parts: list[tuple[bool, str]] = []
    buf: list[str] = []
    in_fence = False
    fence_char = ""
    fence_len = 0
    for line in text.splitlines(keepends=True):
        match = _FENCE_OPEN_RE.match(line)
        if not in_fence:
            if match:
                if buf:
                    parts.append((False, "".join(buf)))
                    buf.clear()
                in_fence = True
                fence_char = match.group(1)[0]
                fence_len = len(match.group(1))
                buf.append(line)
            else:
                buf.append(line)
        else:
            buf.append(line)
            stripped = line.strip()
            if stripped and all(ch == fence_char for ch in stripped) and len(stripped) >= fence_len:
                parts.append((True, "".join(buf)))
                buf.clear()
                in_fence = False
                fence_char = ""
                fence_len = 0
    if buf:
        parts.append((in_fence, "".join(buf)))
    return parts


def _split_inline_code(text: str) -> list[tuple[bool, str]]:
    """Split a non-fenced block into ``(is_code, segment)`` spans in linear time."""
    segments: list[tuple[bool, str]] = []
    pos = 0
    n = len(text)
    plain_start = 0
    while pos < n:
        tick = text.find("`", pos)
        if tick == -1:
            break
        end_tick = tick
        while end_tick < n and text[end_tick] == "`":
            end_tick += 1
        delim = text[tick:end_tick]
        close = text.find(delim, end_tick)
        # Ensure closing fence has the exact backtick length and does not span blank lines.
        if close != -1:
            after = close + len(delim)
            if after < n and text[after] == "`":
                pos = end_tick
                continue
            span = text[end_tick:close]
            if "\n\n" not in span and "\r\n\r\n" not in span:
                if tick > plain_start:
                    segments.append((False, text[plain_start:tick]))
                segments.append((True, text[tick:after]))
                pos = after
                plain_start = after
                continue
        pos = end_tick
    if plain_start < n:
        segments.append((False, text[plain_start:]))
    return segments


def _rewrite_prose_segment(segment: str, raw_base: str, blob_base: str) -> str:
    def _collapse_picture(match: re.Match[str]) -> str:
        inner = match.group(1)
        chosen_src: str | None = None
        for src_match in _SOURCE_TAG_RE.finditer(inner):
            s_attrs = _parse_attrs(src_match.group(1))
            media = s_attrs.get("media", "").lower()
            srcset = s_attrs.get("srcset", "").strip()
            if "light" in media and srcset:
                chosen_src = srcset.split(",", 1)[0].strip().split()[0]
                break
        img_match = _IMG_TAG_RE.search(inner)
        img_attrs = _parse_attrs(img_match.group(1)) if img_match else {}
        if not chosen_src:
            chosen_src = img_attrs.get("src", "").strip()
        if not chosen_src:
            return match.group(0)
        if _is_relative_url(chosen_src):
            chosen_src = f"{raw_base}/{_normalize_relative(chosen_src)}"
        pieces = [f'src="{html.escape(chosen_src, quote=True)}"']
        if "width" in img_attrs:
            pieces.append(f'width="{html.escape(img_attrs["width"], quote=True)}"')
        if "alt" in img_attrs:
            pieces.append(f'alt="{html.escape(img_attrs["alt"], quote=True)}"')
        return f"<img {' '.join(pieces)}>"

    def _rewrite_img_tag(match: re.Match[str]) -> str:
        attrs_raw = match.group(1)
        attrs = _parse_attrs(attrs_raw)
        src = attrs.get("src", "")
        if not _is_relative_url(src):
            return match.group(0)
        new_src = f"{raw_base}/{_normalize_relative(src)}"
        return re.sub(
            r"""(src\s*=\s*)(?:"[^"]*"|'[^']*')""",
            lambda m: f'{m.group(1)}"{html.escape(new_src, quote=True)}"',
            match.group(0),
            count=1,
            flags=re.IGNORECASE,
        )

    def _rewrite_anchor_tag(match: re.Match[str]) -> str:
        attrs = _parse_attrs(match.group(1))
        href = attrs.get("href", "")
        if not _is_relative_url(href):
            return match.group(0)
        new_href = f"{blob_base}/{_normalize_relative(href)}"
        return re.sub(
            r"""(href\s*=\s*)(?:"[^"]*"|'[^']*')""",
            lambda m: f'{m.group(1)}"{html.escape(new_href, quote=True)}"',
            match.group(0),
            count=1,
            flags=re.IGNORECASE,
        )

    def _rewrite_md_image(match: re.Match[str]) -> str:
        alt, target = match.group(1), match.group(2)
        if not _is_relative_url(target):
            return match.group(0)
        return f"![{alt}]({raw_base}/{_normalize_relative(target)}"

    def _rewrite_md_link(match: re.Match[str]) -> str:
        target = match.group(1)
        if not _is_relative_url(target):
            return match.group(0)
        return f"]({blob_base}/{_normalize_relative(target)}"

    out = _PICTURE_RE.sub(_collapse_picture, segment)
    out = _IMG_TAG_RE.sub(_rewrite_img_tag, out)
    out = _ANCHOR_TAG_RE.sub(_rewrite_anchor_tag, out)
    out = _MD_IMAGE_RE.sub(_rewrite_md_image, out)
    return _MD_LINK_TARGET_RE.sub(_rewrite_md_link, out)


def rewrite_readme_for_pypi(text: str, repo_url: str, ref: str = "main") -> str:
    """Rewrite relative README links/images and collapse ``<picture>`` blocks for PyPI."""
    slug = _github_slug(repo_url)
    if slug is None:
        return text
    raw_base = f"https://raw.githubusercontent.com/{slug}/{ref}"
    blob_base = f"https://github.com/{slug}/blob/{ref}"
    rebuilt: list[str] = []
    for is_fenced, chunk in _split_fenced_blocks(text):
        if is_fenced:
            rebuilt.append(chunk)
            continue
        for is_code, seg in _split_inline_code(chunk):
            rebuilt.append(seg if is_code else _rewrite_prose_segment(seg, raw_base, blob_base))
    return "".join(rebuilt)


# END_BLOCK_METADATA
# START_BLOCK_TOML


def _toml_value(value: Any) -> str:
    """Serialize the strings, lists and inline tables used by PEP 621 metadata."""
    if isinstance(value, str):
        return json.dumps(value, ensure_ascii=False)
    if isinstance(value, bool):
        return str(value).lower()
    if isinstance(value, list):
        return "[" + ", ".join(_toml_value(item) for item in value) + "]"
    if isinstance(value, dict):
        return "{ " + ", ".join(f"{_toml_value(key)} = {_toml_value(item)}" for key, item in value.items()) + " }"
    raise TypeError(f"Unsupported TOML metadata value: {value!r}")


def render_pyproject(root: Path = REPO_ROOT) -> str:
    sections = []
    for table, values in bundle_project(root).items():
        lines = [f"[{table}]"]
        lines.extend(f"{_toml_value(key)} = {_toml_value(value)}" for key, value in values.items())
        sections.append("\n".join(lines))
    return "\n\n".join(sections) + "\n"


# END_BLOCK_TOML
# START_BLOCK_BUILD


def build_bundle(root: Path = REPO_ROOT, out: Path | None = None, *, temp_dir: Path | None = None) -> list[Path]:
    """Build local staged sources; temp_dir lets offline tests isolate all writes."""
    root = root.resolve()
    out = out.resolve() if out is not None else root / "dist" / "pypi"
    generated = render_pyproject(root)
    metadata = tomllib.loads(generated)
    sources = metadata["tool"]["hatch"]["build"]["targets"]["wheel"]["force-include"]
    uv = os.environ.get("UV") or shutil.which("uv")
    if uv is None:
        raise ValueError("uv was not found: install uv or set UV to its binary")
    with tempfile.TemporaryDirectory(prefix="ru-marketplace-pypi-", dir=temp_dir) as folder:
        staging = Path(folder)
        (staging / "pyproject.toml").write_text(generated, encoding="utf-8", newline="\n")
        readme_rel = _readme_path(metadata["project"])
        repo_url = _repo_url_from_project(metadata["project"])
        ref = f"v{metadata['project']['version']}"
        for relative in [*sources, readme_rel, "LICENSE"]:
            source = (root / relative).resolve()
            source.relative_to(root)
            destination = staging / relative
            destination.parent.mkdir(parents=True, exist_ok=True)
            if source.is_dir():
                shutil.copytree(source, destination, ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "*.pyo"))
            elif relative == readme_rel and repo_url is not None:
                rewritten = rewrite_readme_for_pypi(source.read_text(encoding="utf-8"), repo_url, ref=ref)
                destination.write_text(rewritten, encoding="utf-8", newline="\n")
            else:
                shutil.copy2(source, destination)
        sys.stderr.write(
            f"[M-PYPI-BUNDLE][BLOCK_BUILD] building {metadata['project']['name']}=={metadata['project']['version']} "
            f"dependencies={len(metadata['project']['dependencies'])} scripts={len(metadata['project']['scripts'])}\n"
        )
        subprocess.run([uv, "build", "--python", sys.executable, "--out-dir", "dist"], cwd=staging, check=True)
        artifacts = sorted((staging / "dist").glob("*.whl")) + sorted((staging / "dist").glob("*.tar.gz"))
        if len(artifacts) != 2 or sum(path.suffix == ".whl" for path in artifacts) != 1:
            raise ValueError(f"Expected exactly one wheel and one sdist, got {artifacts}")
        out.mkdir(parents=True, exist_ok=True)
        result = [Path(shutil.copy2(artifact, out / artifact.name)) for artifact in artifacts]
    sys.stderr.write(f"[R-PYPI-BUNDLE] ok: copied wheel and sdist to {out}\n")
    return result


# END_BLOCK_BUILD
# START_BLOCK_CLI


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, help="Output directory (default: dist/pypi)")
    parser.add_argument("--print-pyproject", action="store_true", help="Print derived TOML; build and write nothing")
    args = parser.parse_args(argv)
    try:
        if args.print_pyproject:
            # Bytes, not text: a Windows console code page would mangle the
            # description's em dash when the output is redirected to a file.
            sys.stdout.buffer.write(render_pyproject().encode("utf-8"))
            sys.stdout.buffer.flush()
        else:
            build_bundle(out=args.out)
    except (ValueError, OSError, subprocess.CalledProcessError) as exc:
        sys.stderr.write(f"[R-PYPI-BUNDLE] fail: {exc}\n")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
# END_BLOCK_CLI

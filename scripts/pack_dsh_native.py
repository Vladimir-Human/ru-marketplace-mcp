#!/usr/bin/env python3
"""Pack only the optional native DSH companion for the GitHub Release.

START_MODULE_CONTRACT
PURPOSE: Admit one version-matched npm tarball to the release directory.
SCOPE: Local npm pack without lifecycle scripts, archive inspection, no activation or publication.
DEPENDS: M-VERSION-SITES; npm; stdlib argparse, json, os, pathlib, shutil, subprocess, tarfile, tempfile.
LINKS: M-PACK-DSH-NATIVE, R-DSH-NATIVE-RELEASE, R-DSH-NATIVE-RELEASE.activation, R-VERSION, R-CI-TAG-WORKFLOWS.
START_MODULE_MAP
  verify: Check inventory, opt-in patch and Web client metadata in the actual archive, not the checkout.
  pack: Stage one local pack and move only a verified archive into the asset glob.
  main: Select the output directory and report validation failures.
END_MODULE_MAP
END_MODULE_CONTRACT
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import tarfile
import tempfile
from pathlib import Path

from version_sites import root_version

ROOT = Path(__file__).resolve().parents[1]
PACKAGE = "ru-marketplace-mcp-dsh-native"

# START_BLOCK_ARCHIVE_CONTRACT
# Pin the public entry points independently of the package: a deleted export
# would otherwise disappear from the check along with the corresponding file.
EXPORTS = {
    ".": "./shopping/index.js",
    "./client": "./shopping/client.cjs",
    "./setup": "./setup/index.js",
    "./browser": "./browser/index.js",
    "./browser/index.js": "./browser/index.js",
    "./package.json": "./package.json",
    "./icon": "./shopping/icon.svg",
    "./setup/icon": "./shopping/icon.svg",
    "./locale/*.json": "./locale/*.json",
    "./setup/locale/*.json": "./setup/locale/*.json",
}
# The patch contains a tagged JavaScript expression. Pin all active rows, including
# indentation, without executing it or mistaking a comment for an opt-in guard.
PATCH_ROWS = [
    "- insert:",
    "    - id: ru-marketplace-setup",
    f"      name: '{PACKAGE}/setup'",
    "      config:",
    "        enabled: false",
    "    - id: ru-marketplace-shopping",
    f"      name: '{PACKAGE}'",
    "      disabled: !!js \"process.env.RU_MARKETPLACE_MCP_SHOPPING_UI !== '1'\"",
]
# The manifest includes whole directories. Only the runtime files in
# scripts/test_dsh_settings.mjs::checkNativeFiles belong in a release.
FILES = {
    "README.md",
    "cordis.patch.yml",
    "setup/catalog.json",
    "setup/commands.js",
    "setup/diagnostics.js",
    "setup/local.js",
    "setup/settings.js",
}
FILES.update(target.removeprefix("./").replace("*", lang) for target in EXPORTS.values() for lang in ("en", "ru"))


def verify(tarball: Path, version: str) -> None:
    """Reject missing, duplicate, non-regular or unexpected members without extracting to disk."""
    expected = {f"package/{path}" for path in FILES}
    with tarfile.open(tarball, "r:gz") as archive:
        members = archive.getmembers()
        names = {member.name for member in members}
        if names != expected:
            raise ValueError(f"missing files: {sorted(expected - names)}; unexpected files: {sorted(names - expected)}")
        if len(names) != len(members) or any(not member.isfile() or not member.size for member in members):
            raise ValueError("expected unique, non-empty regular files in the native bundle")
        raw = archive.extractfile("package/package.json")
        if raw is None:
            raise ValueError("missing native package.json")
        manifest = json.load(raw)
        patch = archive.extractfile("package/cordis.patch.yml")
        if patch is None:
            raise ValueError("missing native cordis.patch.yml")
        lines = patch.read().decode("utf-8").splitlines()
        if [line for line in lines if line.strip() and not line.lstrip().startswith("#")] != PATCH_ROWS:
            raise ValueError("native bundle patch must keep setup disabled and the shopping UI opt-in")

    if manifest.get("name") != PACKAGE:
        raise ValueError(f"expected native package name {PACKAGE}")
    if manifest.get("version") != version:
        raise ValueError(f"expected native package version {version}")
    if tarball.name != f"{PACKAGE}-{version}.tgz":
        raise ValueError(f"expected archive filename {PACKAGE}-{version}.tgz")
    if manifest.get("exports") != EXPORTS:
        raise ValueError("native package exports do not match the release contract")
    if manifest.get("dsh", {}).get("bundle", {}).get("patch") != "./cordis.patch.yml":
        raise ValueError("incorrect native bundle patch")
    client = manifest["dsh"].get("client")
    if (
        not isinstance(client, dict)
        or client.get("platform") != "web"
        or client.get("immediately") is not True
        or client.get("inject") != ["@deepseek-ai/dsh-client-ui-tool", "@deepseek-ai/dsh-client-ui-chat"]
    ):
        raise ValueError("incorrect native Web client metadata")
    if "scripts" in manifest:
        raise ValueError("native bundle must not declare scripts")


# END_BLOCK_ARCHIVE_CONTRACT


# START_BLOCK_LOCAL_PACK
def pack(out: Path, root: Path = ROOT) -> Path:
    native = root / "dsh-native"
    if not (native / "package.json").is_file():
        raise ValueError("missing dsh-native/package.json")
    version = root_version(root)
    npm = shutil.which("npm.cmd" if os.name == "nt" else "npm")
    if not npm:
        raise ValueError("npm is required to pack the native DSH companion")
    out.mkdir(parents=True, exist_ok=True)
    if any(out.glob(f"{PACKAGE}-*.tgz")):
        raise ValueError(f"refusing to mix a new archive with an existing {PACKAGE}-*.tgz")

    with tempfile.TemporaryDirectory(dir=out.resolve()) as temporary:
        stage = Path(temporary)
        # No registry configuration, tokens or user cache are needed for a local pack.
        env = {key: os.environ[key] for key in ("PATH", "SystemRoot") if key in os.environ}
        env.update(
            HOME=temporary,
            USERPROFILE=temporary,
            NPM_CONFIG_USERCONFIG=str(stage / "user.npmrc"),
            NPM_CONFIG_GLOBALCONFIG=str(stage / "global.npmrc"),
            NPM_CONFIG_CACHE=str(stage / "cache"),
            NPM_CONFIG_UPDATE_NOTIFIER="false",
        )
        subprocess.run(
            [npm, "pack", "--offline", "--ignore-scripts", "--pack-destination", temporary],
            cwd=native,
            env=env,
            check=True,
            timeout=60,
        )
        archives = list(stage.glob("*.tgz"))
        if len(archives) != 1:
            raise ValueError(f"expected one native .tgz from npm pack, got {len(archives)}")
        tarball = archives[0]
        verify(tarball, version)
        return tarball.rename(out / tarball.name)


def main() -> None:
    parser = argparse.ArgumentParser(description="Pack and verify the native DSH release asset.")
    parser.add_argument("--out", type=Path, default=ROOT / "dist")
    args = parser.parse_args()
    try:
        tarball = pack(args.out)
    except (OSError, ValueError, subprocess.SubprocessError, tarfile.TarError) as error:
        parser.exit(1, f"native DSH release failed: {error}\n")
    print(f"verified {tarball}")


# END_BLOCK_LOCAL_PACK

if __name__ == "__main__":
    main()

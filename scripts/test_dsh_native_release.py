"""Offline release checks for the optional DSH companion, separate from the declarative bundle.

START_MODULE_CONTRACT
PURPOSE: Exercise the shared bump/check table, real npm output and the exact packaged runtime inventory.
SCOPE: Temporary trees and tarballs; no profile changes or publication.
DEPENDS: pytest, npm, M-PACK-DSH-NATIVE, M-CHECK-VERSIONS, M-BUMP-VERSION.
LINKS: R-VERSION, R-RELEASE-BUMP, R-DSH-NATIVE-RELEASE, R-DSH-NATIVE-RELEASE.activation.
START_MODULE_MAP
  _reject: Verify local packing refuses invalid input and leaves no uploadable file.
  shipped_native: Pack a real control archive once for isolated member changes.
  test_archive_activation_requires_opt_in_and_web_client: Check archive-only drift without loading the plugin.
END_MODULE_MAP
END_MODULE_CONTRACT
"""

from __future__ import annotations

import json
import re
import shutil
import sys
import tarfile
import tomllib
from io import BytesIO
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))
import bump_version
import check_versions

ROOT = Path(__file__).resolve().parents[1]
NATIVE = Path("dsh-native/package.json")
RELEASE = Path(".github/workflows/release.yml")
NAME = "ru-marketplace-mcp-dsh-native"


@pytest.mark.req("R-VERSION", "R-RELEASE-BUMP")
@pytest.mark.parametrize("dry_run", [True, False])
def test_bump_reaches_only_the_native_root_version(tmp_path: Path, capsys, dry_run: bool) -> None:
    project = tmp_path / "pyproject.toml"
    project.write_bytes(b'[project]\nversion = "1.2.3"\n')
    manifest = tmp_path / NATIVE
    manifest.parent.mkdir()
    original = b'{\r\n  "version" : "1.2.3",\r\n  "nested": {\r\n  "version": "4.5.6"\r\n  }\r\n}\r\n'
    manifest.write_bytes(original)

    assert bump_version.bump(tmp_path, "v1.3.0", dry_run=dry_run) == 0
    if dry_run:
        assert f"{NATIVE}:2 1.2.3 -> 1.3.0" in capsys.readouterr().out
        assert manifest.read_bytes() == original
    else:
        assert manifest.read_bytes() == original.replace(b"1.2.3", b"1.3.0")
    assert check_versions.main(["1.2.3" if dry_run else "1.3.0"], root=tmp_path) == 0


@pytest.mark.req("R-VERSION", "R-RELEASE-BUMP")
def test_compact_manifest_keeps_non_release_fields(tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_bytes(b'[project]\nversion = "1.2.3"\n')
    manifest = tmp_path / NATIVE
    manifest.parent.mkdir()
    before = b'{"version":"1.2.3","nested":{"version":"1.2.3"}}'
    manifest.write_bytes(before)
    assert check_versions.main([], root=tmp_path) == 0
    assert bump_version.bump(tmp_path, "1.3.0") == 0
    assert manifest.read_bytes() == before.replace(b"1.2.3", b"1.3.0", 1)


@pytest.mark.req("R-VERSION")
@pytest.mark.parametrize("problem", ["stale", "nested_only", "missing_manifest", "missing_bundle"])
def test_check_cannot_silently_drop_the_companion(tmp_path: Path, capsys, problem: str) -> None:
    (tmp_path / "pyproject.toml").write_bytes(b'[project]\nversion = "1.2.3"\n')
    manifest = tmp_path / NATIVE
    if problem == "missing_bundle":
        (tmp_path / RELEASE).parent.mkdir(parents=True)
        shutil.copyfile(ROOT / RELEASE, tmp_path / RELEASE)
    else:
        manifest.parent.mkdir()
        if problem == "stale":
            manifest.write_bytes(b'{\n  "version": "1.2.2"\n}\n')
        elif problem == "nested_only":
            manifest.write_bytes(b'{\n  "nested": {\n    "version": "1.2.3"\n  }\n}\n')

    assert check_versions.main([], root=tmp_path) == 1
    error = capsys.readouterr().err
    assert str(NATIVE) in error
    assert ("1.2.2 should be 1.2.3" if problem == "stale" else "missing required") in error


@pytest.mark.req("R-DSH-NATIVE-RELEASE", "R-VERSION")
def test_one_ordinary_npm_archive_contains_the_shipped_entries(tmp_path: Path) -> None:
    from pack_dsh_native import pack

    version = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]["version"]
    tarball = pack(tmp_path)
    assert list(tmp_path.iterdir()) == [tmp_path / f"{NAME}-{version}.tgz"] == [tarball]
    with tarfile.open(tarball, "r:gz") as archive:
        raw = archive.extractfile("package/package.json")
        assert raw is not None
        pkg = json.load(raw)
        assert (pkg["name"], pkg["version"]) == (NAME, version)
        targets = [pkg["dsh"]["bundle"]["patch"], *pkg["exports"].values()]
        for target in targets:
            for language in ("en", "ru"):
                path = target.removeprefix("./").replace("*", language)
                stream = archive.extractfile("package/" + path)
                assert stream is not None and stream.read() == (ROOT / "dsh-native" / path).read_bytes()
        assert not any("test" in name or "scratch" in name for name in archive.getnames())


@pytest.fixture
def project(tmp_path: Path) -> Path:
    shutil.copyfile(ROOT / "pyproject.toml", tmp_path / "pyproject.toml")
    shutil.copytree(ROOT / "dsh-native", tmp_path / "dsh-native")
    return tmp_path


def _reject(project: Path, reason: str) -> None:
    from pack_dsh_native import pack

    out = project / "dist"
    with pytest.raises(ValueError, match=reason):
        pack(out, root=project)
    assert not list(out.glob("*.tgz")), "A failed validation must leave nothing uploadable"


@pytest.mark.req("R-DSH-NATIVE-RELEASE")
@pytest.mark.parametrize("problem", ["name", "version", "exports", "patch", "scripts"])
def test_bad_packed_metadata_blocks_upload(project: Path, problem: str) -> None:
    manifest = project / NATIVE
    pkg = json.loads(manifest.read_text(encoding="utf-8"))
    if problem == "exports":
        del pkg["exports"]["./client"]  # The file still exists.
    elif problem == "patch":
        pkg["dsh"]["bundle"]["patch"] = "./missing.yml"
    elif problem == "scripts":
        pkg["scripts"] = {"prepack": "exit 42"}  # Must reach validation, not run this hook.
    else:
        pkg[problem] = "wrong-package" if problem == "name" else "0.0.0"
    manifest.write_text(json.dumps(pkg), encoding="utf-8")
    _reject(project, problem)


@pytest.mark.req("R-DSH-NATIVE-RELEASE")
@pytest.mark.parametrize("path", ["setup/test.mjs", "shopping/scratch.js", "browser/notes.txt"])
def test_unexpected_file_is_not_released(project: Path, path: str) -> None:
    (project / "dsh-native" / path).write_bytes(b"not a release file")
    _reject(project, re.escape(path))


@pytest.mark.req("R-DSH-NATIVE-RELEASE")
@pytest.mark.parametrize("path", ["shopping/client.cjs", "locale/ru.json", "setup/catalog.json"])
def test_missing_packed_file_is_not_hidden_by_the_checkout(project: Path, path: str) -> None:
    source = project / "dsh-native" / path
    assert source.is_file()
    (source.parent / ".npmignore").write_text("/" + source.name + "\n", encoding="utf-8")
    _reject(project, re.escape(path))


@pytest.mark.req("R-DSH-NATIVE-RELEASE")
def test_stale_archive_cannot_join_the_upload(tmp_path: Path) -> None:
    from pack_dsh_native import pack

    stale = tmp_path / f"{NAME}-0.0.0.tgz"
    stale.write_bytes(b"stale")
    with pytest.raises(ValueError, match="tgz"):
        pack(tmp_path)
    assert list(tmp_path.iterdir()) == [stale] and stale.read_bytes() == b"stale"


@pytest.fixture(scope="module")
def shipped_native(tmp_path_factory: pytest.TempPathFactory) -> Path:
    from pack_dsh_native import pack

    return pack(tmp_path_factory.mktemp("native"))


@pytest.mark.req("R-DSH-NATIVE-RELEASE.activation")
@pytest.mark.parametrize("change", ["setup", "shopping", "client", "platform", "immediately", "inject"])
def test_archive_activation_requires_opt_in_and_web_client(shipped_native: Path, tmp_path: Path, change: str) -> None:
    """Change only the tarball; the checkout, filename and exports stay valid."""
    from pack_dsh_native import verify

    version = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]["version"]
    altered = tmp_path / shipped_native.name
    patch_change = change in {"setup", "shopping"}
    with tarfile.open(shipped_native, "r:gz") as source, tarfile.open(altered, "w:gz") as target:
        for member in source.getmembers():
            stream = source.extractfile(member)
            assert stream is not None
            data = stream.read()
            if member.name == "package/cordis.patch.yml" and patch_change:
                before, after = (b"enabled: false", b"enabled: true") if change == "setup" else (b"!==", b"===")
                assert data.count(before) == 1
                data = data.replace(before, after)
            elif member.name == "package/package.json" and not patch_change:
                manifest = json.loads(data)
                if change == "client":
                    del manifest["dsh"]["client"]
                else:
                    wrong = {"platform": "desktop", "immediately": False, "inject": []}
                    manifest["dsh"]["client"][change] = wrong[change]
                data = json.dumps(manifest).encode()
            member.size = len(data)
            target.addfile(member, BytesIO(data))

    with pytest.raises(ValueError, match="patch" if patch_change else "client"):
        verify(altered, version)

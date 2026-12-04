"""Offline tests for scripts/check_no_print.py (R-STDOUT).

START_MODULE_CONTRACT
PURPOSE: Prove the no-print gate catches stdout writes (print, sys.stdout, sys.stdout.buffer) and honors stderr/operator exclusions.
SCOPE: Isolated temporary package trees and real CLI invocation of scripts/check_no_print.py.
DEPENDS: pytest; stdlib pathlib, sys; scripts/check_no_print.py.
LINKS: M-LOGGING; R-STDOUT.
END_MODULE_CONTRACT
START_MODULE_MAP
  _write: Create a Python file inside a temporary package tree.
  test_*: Rejection, allowance, operator exclusion and new-package discovery cases.
END_MODULE_MAP
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))
import check_no_print


def _write(root: Path, relative: str, text: str) -> Path:
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")
    return path


@pytest.mark.req("R-STDOUT")
@pytest.mark.parametrize(
    ("snippet", "expected_fragment"),
    [
        ("print('corrupt json-rpc')\n", "print()"),
        ("import sys\nprint('still stdout', file=sys.stdout)\n", "print()"),
        ("import sys\nsys.stdout.write('raw')\n", "sys.stdout.write()"),
        ("import sys\nsys.stdout.writelines(['a', 'b'])\n", "sys.stdout.writelines()"),
        ("import sys\nsys.stdout.buffer.write(b'raw')\n", "sys.stdout.buffer.write()"),
        ("import sys\nsys.stdout.buffer.writelines([b'a'])\n", "sys.stdout.buffer.writelines()"),
    ],
)
def test_check_no_print_rejects_stdout_writes(tmp_path: Path, snippet: str, expected_fragment: str) -> None:
    target = _write(tmp_path, "packages/newstore-connector/src/newstore_connector/server.py", snippet)
    violations = check_no_print.check_file(target)
    assert len(violations) == 1
    assert expected_fragment in violations[0]
    assert check_no_print.main([str(target)]) == 1


@pytest.mark.req("R-STDOUT")
def test_check_no_print_allows_stderr_logging_and_operator_cli_entrypoints(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    clean = _write(
        tmp_path,
        "packages/newstore-connector/src/newstore_connector/server.py",
        "import sys\nprint('ok diagnostic', file=sys.stderr)\nsys.stderr.write('ok')\n",
    )
    cli = _write(
        tmp_path,
        "packages/newstore-connector/src/newstore_connector/cli.py",
        "print('operator cli output')\n",
    )
    main_mod = _write(
        tmp_path,
        "packages/newstore-connector/src/newstore_connector/__main__.py",
        "print('entrypoint output')\n",
    )
    monkeypatch.setattr(check_no_print, "REPO_ROOT", tmp_path)

    assert check_no_print.check_file(clean) == []
    assert check_no_print.main([str(clean), str(cli), str(main_mod)]) == 0
    # Default discovery scans packages/*/src/**/*.py including new workspace packages.
    assert check_no_print.main([]) == 0

    bad = _write(
        tmp_path,
        "packages/newstore-connector/src/newstore_connector/parser.py",
        "print('oops')\n",
    )
    assert check_no_print.main([]) == 1
    assert check_no_print.check_file(bad)

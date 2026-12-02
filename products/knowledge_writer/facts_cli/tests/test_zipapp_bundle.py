"""Standalone zipapp bundle tests (`python3 -I -S` from empty `/tmp` with zero repo imports)."""

from __future__ import annotations

import os
import json
import stat
import zipfile
import subprocess
from pathlib import Path

import yaml

from products.knowledge_writer.facts_cli import build_facts_cli

from .conftest import given_workspace

FACTS_CLI_SOURCE_DIR = Path(build_facts_cli.__file__).resolve().parent
INSTALLED_YAML_DIR = Path(yaml.__file__).resolve().parent


def test_build_bundle_produces_isolated_zipapp_without_repo_imports(tmp_path: Path) -> None:
    bundle_path = tmp_path / "bin" / "facts"
    build_facts_cli.build_bundle(
        source_dir=FACTS_CLI_SOURCE_DIR,
        yaml_source=INSTALLED_YAML_DIR,
        output=bundle_path,
    )
    assert bundle_path.read_bytes().startswith(b"#!/usr/bin/env -S /usr/bin/python3 -I -S\n")
    assert bundle_path.stat().st_mode & stat.S_IXUSR

    with zipfile.ZipFile(bundle_path, "r") as zf:
        names = set(zf.namelist())
    assert {"__main__.py", "facts_cli/cli.py", "facts_cli/commands.py", "yaml/__init__.py"} <= names
    assert not any(name.startswith(("posthog/", "django/", "pydantic/")) for name in names)


def test_standalone_zipapp_executes_under_usr_bin_python3_isolated_from_tmp(tmp_path: Path) -> None:
    ws = given_workspace(tmp_path / "workspace")
    empty_cwd = tmp_path / "empty-cwd"
    empty_cwd.mkdir()
    bundle_path = tmp_path / "bin" / "facts"
    build_facts_cli.build_bundle(FACTS_CLI_SOURCE_DIR, INSTALLED_YAML_DIR, bundle_path)

    clean_env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": str(empty_cwd), **ws.env}
    proc = subprocess.run(
        ["/usr/bin/python3", "-I", "-S", str(bundle_path), "--json", "query", "SessionQueryRunner"],
        cwd=empty_cwd,
        env=clean_env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0 and proc.stderr == ""
    assert json.loads(proc.stdout)["matches"][0]["code"] == "PROD-API-F-0003"

    blocked = subprocess.run(
        ["/usr/bin/python3", "-I", "-S", str(bundle_path), "--json", "judge", "CLM-001", "--clear", "--reason", "self"],
        cwd=empty_cwd,
        env={**clean_env, "FACTS_ROLE": "writer"},
        capture_output=True,
        text=True,
        check=False,
    )
    assert blocked.returncode == 1 and blocked.stderr != ""

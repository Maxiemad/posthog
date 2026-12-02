"""Bundle the pure-Python `facts` CLI and PyYAML without runtime site-packages."""

from __future__ import annotations

import argparse
from pathlib import Path

SHEBANG = b"#!/usr/bin/env -S /usr/bin/python3 -I -S\n"


def build_bundle(source_dir: Path, yaml_source: Path, output: Path) -> None:
    raise NotImplementedError


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source-dir", type=Path, required=True)
    parser.add_argument("--yaml-source", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    build_bundle(args.source_dir, args.yaml_source, args.output)


if __name__ == "__main__":
    main()

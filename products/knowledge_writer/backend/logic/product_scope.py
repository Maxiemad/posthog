"""Product path-scope matching and feature-flag gating for derived-knowledge runs."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import cast

import yaml

from posthog.dataclasses import frozen
from posthog.models.team import Team
from posthog.settings.utils import get_from_env

from ...facts_cli.models import resolve_facts_root
from .. import feature_flags
from ..feature_flags import DERIVED_KNOWLEDGE_FLAG

DEFAULT_FACTS_BRANCH = "main"
FACTS_REPOSITORY_ENV = "KNOWLEDGE_WRITER_FACTS_REPOSITORY"
FACTS_BRANCH_ENV = "KNOWLEDGE_WRITER_FACTS_BRANCH"


@frozen
class RegisteredProduct:
    slug: str
    prefix: str
    docs_roots: tuple[str, ...]
    repo_prefixes: Mapping[str, tuple[str, ...]]
    required_seams: tuple[str, ...] = ()
    excluded_patterns: tuple[str, ...] = ()


def facts_repository_from_env() -> str | None:
    raw = get_from_env(FACTS_REPOSITORY_ENV, optional=True)
    if not raw or not raw.strip():
        return None
    return raw.strip()


def facts_branch_from_env() -> str:
    raw = get_from_env(FACTS_BRANCH_ENV, optional=True)
    if not raw or not raw.strip():
        return DEFAULT_FACTS_BRANCH
    return raw.strip()


def is_derived_knowledge_enabled(
    team: Team | object | None,
    *,
    facts_repository: str | None = None,
) -> bool:
    if team is None:
        return False
    resolved_repo = facts_repository if facts_repository is not None else facts_repository_from_env()
    if not resolved_repo or not resolved_repo.strip():
        return False
    return feature_flags.team_flag_state(DERIVED_KNOWLEDGE_FLAG, cast(Team, team)) is True


def parse_registered_product(slug: str, raw_yaml: str) -> RegisteredProduct:
    loaded = yaml.safe_load(raw_yaml)
    if not isinstance(loaded, dict):
        raise ValueError(f"Product YAML for {slug!r} must be a mapping.")

    tool_val = loaded.get("tool")
    if isinstance(tool_val, dict) and isinstance(tool_val.get("code"), str):
        prefix = str(tool_val["code"])
    elif isinstance(tool_val, str) and tool_val:
        prefix = tool_val
    else:
        prefix = str(loaded.get("prefix") or "FACT")

    raw_prefixes = loaded.get("repo_prefixes")
    repo_prefixes: dict[str, tuple[str, ...]] = {}
    if isinstance(raw_prefixes, dict):
        for repo_key, paths in raw_prefixes.items():
            if isinstance(paths, list):
                repo_prefixes[str(repo_key)] = tuple(str(p) for p in paths)

    docs_raw = loaded.get("docs_roots")
    docs_path = loaded.get("docs_path")
    if isinstance(docs_raw, list) and docs_raw:
        docs_roots = tuple(str(r) for r in docs_raw)
    elif isinstance(docs_path, str) and docs_path.strip("/"):
        docs_roots = (f"contents/{docs_path.strip('/')}",)
    else:
        docs_roots = ("contents/docs",)

    seams_raw = loaded.get("required_seams")
    seams = tuple(str(s) for s in seams_raw) if isinstance(seams_raw, list) else ()
    excl_raw = loaded.get("excluded_patterns")
    excluded = tuple(str(e) for e in excl_raw) if isinstance(excl_raw, list) else ()
    return RegisteredProduct(
        slug=str(loaded.get("product") or slug),
        prefix=prefix,
        docs_roots=docs_roots,
        repo_prefixes=repo_prefixes,
        required_seams=seams,
        excluded_patterns=excluded,
    )


def _derive_prefixes_from_reach(reach_path: Path) -> dict[str, tuple[str, ...]]:
    if not reach_path.is_file():
        return {}
    try:
        raw = json.loads(reach_path.read_text(encoding="utf-8"))
    except ValueError:
        return {}
    if not isinstance(raw, dict) or not isinstance(raw.get("files"), list):
        return {}

    grouped: dict[str, set[str]] = {}
    for entry in raw["files"]:
        if not isinstance(entry, dict):
            continue
        repo = str(entry.get("repo") or "").strip()
        f_path = str(entry.get("path") or "").strip("/")
        if not repo or not f_path:
            continue
        parts = f_path.split("/")
        prefix = "/".join(parts[:2]) + "/" if len(parts) >= 3 else f_path
        grouped.setdefault(repo, set()).add(prefix)
    return {repo: tuple(sorted(prefixes)) for repo, prefixes in sorted(grouped.items())}


def load_registered_products(facts_dir: Path) -> tuple[RegisteredProduct, ...]:
    facts_root = resolve_facts_root(facts_dir)
    outline_root = facts_root / "outline"
    if not outline_root.is_dir():
        return ()

    products: list[RegisteredProduct] = []
    for prod_dir in sorted(outline_root.iterdir()):
        tool_file = prod_dir / "tool.yml"
        if not prod_dir.is_dir() or not tool_file.is_file():
            continue
        parsed = parse_registered_product(prod_dir.name, tool_file.read_text(encoding="utf-8"))
        if not parsed.repo_prefixes:
            derived = _derive_prefixes_from_reach(facts_root / "data" / f"{prod_dir.name}.reach.json")
            if derived:
                parsed = RegisteredProduct(
                    slug=parsed.slug,
                    prefix=parsed.prefix,
                    docs_roots=parsed.docs_roots,
                    repo_prefixes=derived,
                    required_seams=parsed.required_seams,
                    excluded_patterns=parsed.excluded_patterns,
                )
        products.append(parsed)
    return tuple(products)


def is_path_in_product_scope(
    repository: str,
    path: str,
    product: RegisteredProduct,
) -> bool:
    norm_path = path.lstrip("/")
    short_repo = repository.rsplit("/", 1)[-1]
    for key, prefixes in product.repo_prefixes.items():
        if key.lower() in (repository.lower(), short_repo.lower()):
            if any(norm_path == pref or norm_path.startswith(pref) for pref in prefixes):
                return True
    return False


def match_registered_product(
    repository: str,
    changed_paths: Sequence[str],
    products: Sequence[RegisteredProduct],
) -> RegisteredProduct | None:
    for product in products:
        if any(is_path_in_product_scope(repository, path, product) for path in changed_paths):
            return product
    return None

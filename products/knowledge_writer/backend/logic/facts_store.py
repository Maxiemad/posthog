"""Reads the Knowledge Ledger register on the facts branch."""

import re
import tempfile
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from pathlib import Path, PurePosixPath

import yaml
import structlog

from posthog.dataclasses import frozen
from posthog.models.integration import GitHubIntegration
from posthog.models.team import Team

from ...facts_cli.models import FactsRegister, load_register
from ...merge_check.sources import GitHubReader, LandedChange, read_diff_by_path, read_github
from ..settings import WriterSettings
from .product_scope import (
    RegisteredProduct,
    is_derived_knowledge_enabled,
    match_registered_product,
    parse_registered_product,
)
from .records import SourceChange
from .server_commit import base_tree

logger = structlog.get_logger(__name__)

FACTS_ROOT = "facts"
PRODUCT_FILE_PATTERN = re.compile(r"^facts/products/([^/]+)\.yml$")
UNREAD_PULL_REQUEST_NUMBER = 0


class FactsUnavailable(Exception):
    pass


@frozen
class AvailableFacts:
    product_slug: str
    base_sha: str


def available_facts(
    team: Team,
    writer: WriterSettings,
    source: SourceChange,
    *,
    facts_github: Callable[[], GitHubIntegration | None],
    source_github: GitHubReader | None,
) -> AvailableFacts | None:
    if source_github is None or not writer.facts_repository or not writer.facts_branch:
        return None
    if not is_derived_knowledge_enabled(team, facts_repository=writer.facts_repository):
        return None
    try:
        github = facts_github()
        if github is None:
            return None
        return read_available_facts(writer, source, github, source_github)
    except FactsUnavailable as unavailable:
        logger.info("knowledge_writer_facts_unavailable", team_id=team.id, reason=str(unavailable))
        return None
    except Exception:
        logger.warning("knowledge_writer_facts_unavailable", team_id=team.id, exc_info=True)
        return None


def read_available_facts(
    writer: WriterSettings, source: SourceChange, facts_github: GitHubIntegration, source_github: GitHubReader
) -> AvailableFacts | None:
    if source.repository is None or source.commit_sha is None:
        return None
    facts_repository, facts_branch = facts_location(writer)
    base_sha = facts_branch_head(facts_github, facts_repository, facts_branch)
    tree_paths = facts_tree_paths(facts_github, facts_repository, base_sha)
    changed_paths = changed_source_paths(source_github, source.repository, source.commit_sha)
    matches = [
        product
        for product in registered_products(facts_github, facts_repository, base_sha, tree_paths)
        if match_registered_product(source.repository, changed_paths, [product]) is not None
    ]
    if not matches:
        return None
    if len(matches) > 1:
        raise FactsUnavailable(f"more than one product covers the change: {[match.slug for match in matches]}")
    product = matches[0]
    texts = register_texts(facts_github, facts_repository, base_sha, tree_paths, product.slug)
    with register_checkout(texts) as facts_dir:
        require_readable(load_register(facts_dir, product.slug), product)
    return AvailableFacts(product_slug=product.slug, base_sha=base_sha)


def facts_location(writer: WriterSettings) -> tuple[str, str]:
    if not writer.facts_repository or not writer.facts_branch:
        raise FactsUnavailable("no facts branch is configured")
    return writer.facts_repository, writer.facts_branch


def facts_branch_head(github: GitHubIntegration, facts_repository: str, facts_branch: str) -> str:
    branch = github.get_branch_info(facts_repository.split("/", 1)[1], facts_branch)
    if not branch.get("exists"):
        raise FactsUnavailable("the facts branch could not be read")
    return str(branch["commit_sha"])


def facts_tree_paths(github: GitHubIntegration, facts_repository: str, sha: str) -> list[str]:
    tree = read_github(
        github,
        f"/repos/{facts_repository}/git/trees/{sha}",
        endpoint="/repos/{owner}/{repo}/git/trees/{tree_sha}",
        params={"recursive": 1},
    ).json()
    if tree.get("truncated"):
        raise FactsUnavailable("the facts tree is truncated")
    paths = [entry["path"] for entry in tree.get("tree") or [] if entry.get("type") == "blob"]
    return [path for path in paths if path.startswith(f"{FACTS_ROOT}/")]


def changed_source_paths(github: GitHubReader, repository: str, commit_sha: str) -> list[str]:
    landed = LandedChange(repository=repository, after=commit_sha, pull_request_number=UNREAD_PULL_REQUEST_NUMBER)
    return list(read_diff_by_path(github, landed))


def registered_products(
    github: GitHubIntegration, facts_repository: str, sha: str, tree_paths: list[str]
) -> list[RegisteredProduct]:
    slug_by_path = {path: match.group(1) for path in tree_paths if (match := PRODUCT_FILE_PATTERN.match(path))}
    texts = base_tree(github, facts_repository, sha, frozenset(slug_by_path)).texts
    parsed = (parsed_product_file(slug, texts[path] or "") for path, slug in slug_by_path.items())
    return [product for product in parsed if product is not None]


def parsed_product_file(file_slug: str, raw_yaml: str) -> RegisteredProduct | None:
    try:
        product = parse_registered_product(file_slug, raw_yaml)
    except (ValueError, yaml.YAMLError):
        logger.warning("knowledge_writer_product_file_unreadable", product_slug=file_slug, exc_info=True)
        return None
    if product.slug != file_slug:
        logger.warning("knowledge_writer_product_file_misnamed", product_slug=product.slug, file_slug=file_slug)
        return None
    return product


def register_texts(
    github: GitHubIntegration, facts_repository: str, sha: str, tree_paths: list[str], product_slug: str
) -> dict[str, str]:
    paths = frozenset(path for path in tree_paths if is_register_path(path, product_slug))
    texts = base_tree(github, facts_repository, sha, paths).texts
    unread_paths = sorted(path for path in paths if texts.get(path) is None)
    if unread_paths:
        raise FactsUnavailable(f"register files could not be read: {unread_paths}")
    return {path: text for path, text in texts.items() if text is not None}


def is_register_path(path: str, product_slug: str) -> bool:
    product_root = f"{FACTS_ROOT}/{product_slug}"
    if path in (
        f"{FACTS_ROOT}/repos.yml",
        f"{FACTS_ROOT}/products/{product_slug}.yml",
        f"{product_root}/codes.yml",
        f"{product_root}/docsmap.json",
    ):
        return True
    return PurePosixPath(path).match(f"{product_root}/facts/*.jsonl") or PurePosixPath(path).match(
        f"{FACTS_ROOT}/seams/*/facts.json"
    )


@contextmanager
def register_checkout(texts: Mapping[str, str]) -> Iterator[Path]:
    with tempfile.TemporaryDirectory() as checkout:
        for path, text in texts.items():
            target = Path(checkout) / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(text.encode("utf-8"))
        yield Path(checkout) / FACTS_ROOT


def require_readable(register: FactsRegister, product: RegisteredProduct) -> None:
    if register.prefix != product.prefix:
        raise FactsUnavailable(f"the register loads code prefix {register.prefix}, not {product.prefix}")
    if not register.claims:
        raise FactsUnavailable("the register holds no claims")
    if not register.facts or not all(fact.summary and fact.pins for fact in register.facts.values()):
        raise FactsUnavailable("the register holds facts without a summary and a pin")

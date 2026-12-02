"""Reads and updates the Knowledge Ledger register on the facts branch."""

import re
import json
import tempfile
from collections import defaultdict
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from typing import Any

import yaml
import structlog

from posthog.dataclasses import frozen
from posthog.models.integration import GitHubIntegration
from posthog.models.team import Team

from ...facts_cli import models as register_models
from ...facts_cli.models import (
    FactsRegister,
    dump_staged_change,
    load_register,
    load_staged_change,
    mint_claim_id,
    mint_fact_code,
    normalize_repo_key,
    save_register,
)
from ...facts_cli.types import (
    CallerRole,
    Claim,
    ClaimState,
    Fact,
    FactsError,
    FactState,
    FactsWorkspace,
    Pin,
    StagedClaimBinding,
    StagedFactEdit,
    StagedFactProposal,
    StagedFactsChange,
)
from ...merge_check.sources import GitHubReader, LandedChange, read_diff_by_path, read_github
from ..settings import DEFAULT_FACTS_BRANCH, WriterSettings
from .facts_guard import (
    FACTS_CHANGE_ARTIFACT_NAME,
    FactsChangeRefused,
    guard_register_texts,
    parse_facts_change,
    strict_yaml_load,
)
from .facts_runner import settle_derived_pull_request_in_python
from .product_scope import (
    RegisteredProduct,
    is_derived_knowledge_enabled,
    is_path_in_product_scope,
    load_registered_products,
    parse_registered_product,
)
from .records import SourceChange
from .server_commit import advance_ref, base_tree, build_commit
from .writer_change import WriterChange

logger = structlog.get_logger(__name__)

FACTS_ROOT = "facts"
PRODUCT_FILE_PATTERN = re.compile(r"^facts/outline/([^/]+)/tool\.yml$")
UNREAD_PULL_REQUEST_NUMBER = 0
STAGED_CHANGE_VERSION = 1
DERIVED_FIELDS = frozenset({"totals"})
SHARD_SURFACE_PATTERN = re.compile(r"[a-z0-9]+")
UNSETTLED_CLAIM_STATES = frozenset({ClaimState.CONTRADICTED, ClaimState.STALE})
UNPARSEABLE = (FactsError, ValueError, KeyError, TypeError, AttributeError, RecursionError)


class FactsUnavailable(Exception):
    pass


class FactsPushRefused(Exception):
    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


@frozen
class FactsLocation:
    repository: str
    branch: str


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
    if source_github is None:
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
    location = facts_location(writer)
    base_sha = facts_branch_head(facts_github, location.repository, location.branch)
    tree_paths = facts_tree_paths(facts_github, location.repository, base_sha)
    products = registered_products(facts_github, location.repository, base_sha, tree_paths)
    product = next((product for product in products if product.slug == source.product), None)
    if source.product is None:
        product = covering_product(
            scoped_products(facts_github, location.repository, base_sha, tree_paths, products),
            source.repository,
            changed_source_paths(source_github, source.repository, source.commit_sha),
        )
    if product is None:
        return None
    read_register(facts_github, location.repository, base_sha, tree_paths, product)
    return AvailableFacts(product_slug=product.slug, base_sha=base_sha)


def readable_registers(writer: WriterSettings, facts_github: GitHubIntegration) -> Iterator[FactsRegister]:
    location = facts_location(writer)
    base_sha = facts_branch_head(facts_github, location.repository, location.branch)
    tree_paths = facts_tree_paths(facts_github, location.repository, base_sha)
    for product in registered_products(facts_github, location.repository, base_sha, tree_paths):
        try:
            register = read_register(facts_github, location.repository, base_sha, tree_paths, product)
        except (FactsUnavailable, *UNPARSEABLE):
            logger.info("knowledge_writer_facts_unavailable", product_slug=product.slug, exc_info=True)
            continue
        yield register


def read_register(
    github: GitHubIntegration, facts_repository: str, sha: str, tree_paths: list[str], product: RegisteredProduct
) -> FactsRegister:
    texts = register_texts(github, facts_repository, sha, tree_paths, product.slug)
    with register_checkout(texts) as facts_dir:
        register = load_register(facts_dir, product.slug)
    require_readable(register, product)
    try:
        guarded_texts = product_texts(texts, product.slug)
        guard_register_texts(product.slug, register.prefix, base_texts=guarded_texts, head_texts=guarded_texts)
    except FactsChangeRefused as refused:
        raise FactsUnavailable(f"a fact change to the register would be refused: {refused.reason}") from refused
    return register


def facts_location(writer: WriterSettings) -> FactsLocation:
    if not writer.facts_repository or writer.facts_branch == DEFAULT_FACTS_BRANCH:
        raise FactsUnavailable("no facts branch is configured")
    return FactsLocation(repository=writer.facts_repository, branch=writer.facts_branch)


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


def scoped_products(
    github: GitHubIntegration,
    facts_repository: str,
    sha: str,
    tree_paths: list[str],
    products: Iterable[RegisteredProduct],
) -> tuple[RegisteredProduct, ...]:
    scope_paths = {
        path
        for product in products
        for path in (
            f"{FACTS_ROOT}/outline/{product.slug}/tool.yml",
            f"{FACTS_ROOT}/data/{product.slug}.reach.json",
        )
    }
    texts = base_tree(github, facts_repository, sha, frozenset(scope_paths.intersection(tree_paths))).texts
    with register_checkout({path: text for path, text in texts.items() if text is not None}) as facts_dir:
        return load_registered_products(facts_dir)


def covering_product(
    products: Iterable[RegisteredProduct], repository: str, changed_paths: list[str]
) -> RegisteredProduct | None:
    products_by_path_count: defaultdict[int, list[RegisteredProduct]] = defaultdict(list)
    for product in products:
        path_count = sum(is_path_in_product_scope(repository, path, product) for path in changed_paths)
        products_by_path_count[path_count].append(product)
    most_paths = max(products_by_path_count, default=0)
    if most_paths * 2 <= len(changed_paths):
        return None
    leaders = products_by_path_count[most_paths]
    if len(leaders) > 1:
        raise FactsUnavailable(f"more than one product covers the change: {[leader.slug for leader in leaders]}")
    return leaders[0]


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
    if path in (
        f"{FACTS_ROOT}/repos.yml",
        f"{FACTS_ROOT}/data/{product_slug}.codes.yml",
        f"{FACTS_ROOT}/data/{product_slug}.docsmap.json",
    ):
        return True
    directory, _, name = path.rpartition("/")
    if directory == f"{FACTS_ROOT}/outline/{product_slug}":
        return name.endswith(".yml")
    return directory == f"{FACTS_ROOT}/facts/{product_slug}" and name.endswith(".jsonl")


@contextmanager
def register_checkout(texts: Mapping[str, str]) -> Iterator[Path]:
    with tempfile.TemporaryDirectory() as checkout:
        for path, text in texts.items():
            target = Path(checkout) / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(text.encode("utf-8"))
        try:
            yield Path(checkout) / FACTS_ROOT
        finally:
            evict_from_unbounded_register_caches(Path(checkout).resolve())


def evict_from_unbounded_register_caches(checkout: Path) -> None:
    caches: tuple[dict[Any, Any], ...] = (
        register_models._JSONL_SHARD_CACHE,
        register_models._SEAM_SHARD_CACHE,
        register_models._OUTLINE_REFS_CACHE,
    )
    for cache in caches:
        for cache_key in list(cache):
            if Path(cache_key[0]).is_relative_to(checkout):
                cache.pop(cache_key, None)


def require_readable(register: FactsRegister, product: RegisteredProduct) -> None:
    if register.prefix != product.prefix:
        raise FactsUnavailable(f"the register loads code prefix {register.prefix}, not {product.prefix}")
    if not register.claims:
        raise FactsUnavailable("the register holds no claims")
    if not register.facts or not all(fact.summary and fact.pins for fact in register.facts.values()):
        raise FactsUnavailable("the register holds facts without a summary and a pin")


@contextmanager
def refused_when_unparseable(reason: str) -> Iterator[None]:
    try:
        yield
    except FactsChangeRefused as refused:
        raise FactsPushRefused(refused.reason) from refused
    except UNPARSEABLE as unparseable:
        raise FactsPushRefused(reason) from unparseable


def read_staged_change(raw_staged: bytes, product_slug: str) -> StagedFactsChange:
    with refused_when_unparseable("staged_change_unreadable"), tempfile.TemporaryDirectory() as folder:
        manifest = parse_facts_change(raw_staged)
        staged_path = Path(folder) / FACTS_CHANGE_ARTIFACT_NAME
        staged_path.write_bytes(raw_staged)
        staged = load_staged_change(staged_path)
    if manifest.product != product_slug:
        raise FactsPushRefused("product_mismatch")
    if staged.version != STAGED_CHANGE_VERSION:
        raise FactsPushRefused("unknown_staged_change_version")
    return staged


def changes_the_register(staged: StagedFactsChange) -> bool:
    return bool(staged.proposed or staged.updating or staged.retired or staged.bindings)


def staged_change_lines(staged: StagedFactsChange) -> tuple[str, ...]:
    return (
        *(f"New fact: {fact.summary}" for fact in staged.proposed),
        *(f"{fact.code}: {fact.summary}" for fact in staged.updating),
        *(f"{fact.code} (retired): {fact.reason}" for fact in staged.retired),
        *(f"{claim.page} line {claim.line}: claim tied to {len(claim.codes)} facts" for claim in staged.bindings),
    )


def push_staged_change(
    github: GitHubIntegration,
    writer: WriterSettings,
    product_slug: str,
    raw_staged: bytes,
    source: SourceChange,
    *,
    task_run_id: str,
    pull_request_number: int,
    changed_pages: frozenset[str],
) -> None:
    if source.repository is None or source.commit_sha is None:
        raise FactsPushRefused("no_source_change")
    location = facts_location(writer)
    head_sha = facts_branch_head(github, location.repository, location.branch)
    tree_paths = facts_tree_paths(github, location.repository, head_sha)
    base_texts = register_texts(github, location.repository, head_sha, tree_paths, product_slug)
    with register_checkout(base_texts) as facts_dir:
        with refused_when_unparseable("register_unreadable"):
            register = load_register(facts_dir, product_slug)
            require_shard_surfaces(fact.surface for fact in register.facts.values())
            save_register(facts_dir, register)
            normalized_texts = saved_texts_with_read_docsmap_pins(facts_dir, base_texts, product_slug)
            require_lossless(base_texts, normalized_texts)
            if task_run_id in register.settled_runs:
                return
            staged = replace(read_staged_change(raw_staged, product_slug), run_id=task_run_id)
            staged = pinned_to_source(staged, register, source)
            staged = minted_on_head(staged, register)
            require_appliable(staged, register)
            staged = settled_on_pages(staged, register, changed_pages)
        require_quoted_pins(github, staged, register, source.repository)
        with refused_when_unparseable("staged_change_not_appliable"):
            apply_staged_change(facts_dir, staged, pull_request_number)
            head_texts = saved_texts_with_read_docsmap_pins(facts_dir, base_texts, product_slug)
            save_register(facts_dir, load_register(facts_dir, product_slug))
            require_lossless(head_texts, saved_texts_with_read_docsmap_pins(facts_dir, base_texts, product_slug))
            guard_register_texts(
                product_slug,
                register.prefix,
                base_texts=normalized_texts,
                head_texts=product_texts(head_texts, product_slug),
            )
    change = WriterChange(
        written={path: text.encode("utf-8") for path, text in head_texts.items() if text != normalized_texts.get(path)},
        deleted=frozenset(base_texts) - frozenset(head_texts),
        patches={},
    )
    if not change.paths:
        return
    commit = build_commit(
        github, location.repository, change, head_sha, message=f"facts({product_slug}): update for {source.commit_sha}"
    )
    advance_ref(github, location.repository, location.branch, commit)


def product_texts(texts: Mapping[str, str], product_slug: str) -> dict[str, str]:
    return {path: text for path, text in texts.items() if is_register_path(path, product_slug)}


def require_shard_surfaces(surfaces: Iterable[str]) -> None:
    if not all(SHARD_SURFACE_PATTERN.fullmatch(surface.lower()) for surface in surfaces):
        raise FactsPushRefused("invalid_surface")


def checkout_texts(facts_dir: Path) -> dict[str, str]:
    return {
        path.relative_to(facts_dir.parent).as_posix(): path.read_bytes().decode("utf-8")
        for path in facts_dir.rglob("*")
        if path.is_file()
    }


def saved_texts_with_read_docsmap_pins(
    facts_dir: Path, base_texts: Mapping[str, str], product_slug: str
) -> dict[str, str]:
    texts = checkout_texts(facts_dir)
    docsmap_path = f"{FACTS_ROOT}/data/{product_slug}.docsmap.json"
    docsmap = json.loads(texts[docsmap_path])
    docsmap["pins"] = json.loads(base_texts[docsmap_path]).get("pins", docsmap["pins"])
    return {**texts, docsmap_path: json.dumps(docsmap, indent=2, ensure_ascii=False) + "\n"}


def require_lossless(base_texts: Mapping[str, str], saved_texts: Mapping[str, str]) -> None:
    for path, base_text in base_texts.items():
        saved_text = saved_texts.get(path)
        if saved_text == base_text:
            continue
        if saved_text is None or not is_kept(register_document(path, base_text), register_document(path, saved_text)):
            raise FactsPushRefused("register_not_lossless")


def register_document(path: str, text: str) -> object:
    if path.endswith(".jsonl"):
        return [strict_json_load(line) for line in text.splitlines() if line.strip()]
    if path.endswith(".json"):
        return without_derived_fields(strict_json_load(text))
    return without_derived_fields(strict_yaml_load(text))


def without_derived_fields(document: object) -> object:
    if not isinstance(document, dict):
        return document
    kept = {key: value for key, value in document.items() if key not in DERIVED_FIELDS}
    retired_leaves = kept.get("retiredLeaves")
    if isinstance(retired_leaves, list):
        kept["retiredLeaves"] = sorted(retired_leaves, key=lambda leaf: str(leaf["code"]))
    return kept


def strict_json_load(text: str) -> Any:
    return json.loads(text, object_pairs_hook=uniquely_keyed)


def uniquely_keyed(pairs: list[tuple[str, object]]) -> dict[str, object]:
    by_key = dict(pairs)
    if len(by_key) != len(pairs):
        raise FactsPushRefused("register_not_lossless")
    return by_key


def is_kept(base: object, saved: object) -> bool:
    if not base:
        return True
    if isinstance(base, dict):
        return isinstance(saved, dict) and all(is_kept(value, saved.get(key)) for key, value in base.items())
    if isinstance(base, list):
        return (
            isinstance(saved, list)
            and len(base) == len(saved)
            and all(is_kept(value, kept) for value, kept in zip(base, saved, strict=True))
        )
    return base == saved


def pinned_to_source(staged: StagedFactsChange, register: FactsRegister, source: SourceChange) -> StagedFactsChange:
    return replace(
        staged,
        source_repository=source.repository,
        source_commit_sha=source.commit_sha,
        proposed=tuple(replace(fact, pins=source_pins(fact.pins, register, source)) for fact in staged.proposed),
        updating=tuple(replace(fact, pins=source_pins(fact.pins, register, source)) for fact in staged.updating),
    )


def source_pins(pins: tuple[Pin, ...], register: FactsRegister, source: SourceChange) -> tuple[Pin, ...]:
    if source.repository is None or source.commit_sha is None:
        return pins
    commit_sha, repository = source.commit_sha, source.repository.lower()
    return tuple(
        replace(pin, commit=commit_sha) if pin_repository(pin.repo, register) == repository else pin for pin in pins
    )


def pin_repository(pin_repo: str, register: FactsRegister) -> str:
    if "/" in pin_repo:
        return pin_repo.lower()
    return register.repo_slugs.get(normalize_repo_key(pin_repo, register.repos), pin_repo).lower()


def minted_on_head(staged: StagedFactsChange, register: FactsRegister) -> StagedFactsChange:
    require_shard_surfaces(proposal.surface for proposal in staged.proposed)
    require_unique(proposal.code for proposal in staged.proposed)
    require_unique(binding.claim_id for binding in staged.bindings)
    proposed_codes = {proposal.code for proposal in staged.proposed}
    retired_codes = {retirement.code for retirement in staged.retired}
    head = replace(register, facts=dict(register.facts), claims=dict(register.claims))
    proposals = {
        proposal.code: minted_proposal(proposal, head)
        for proposal in staged.proposed
        if proposal.code not in retired_codes
    }

    def head_codes(codes: tuple[str, ...]) -> tuple[str, ...]:
        return tuple(proposals[code].code if code in proposals else code for code in codes if code not in retired_codes)

    return replace(
        staged,
        proposed=tuple(proposals.values()),
        retired=tuple(
            replace(
                retirement,
                replaced_by=next(iter(head_codes((retirement.replaced_by,))), None) if retirement.replaced_by else None,
                unbound_claims=(),
            )
            for retirement in staged.retired
            if retirement.code not in proposed_codes and retirement.code not in register.retired
        ),
        bindings=tuple(
            minted_binding(replace(binding, codes=head_codes(binding.codes)), head) for binding in staged.bindings
        ),
    )


def require_unique(identifiers: Iterable[str]) -> None:
    listed = list(identifiers)
    if len(set(listed)) != len(listed):
        raise FactsPushRefused("duplicate_identifier")


def minted_proposal(proposal: StagedFactProposal, head: FactsRegister) -> StagedFactProposal:
    code = mint_fact_code(head, proposal.surface)
    head.facts[code] = Fact(
        code=code,
        state=FactState.FRESH,
        surface=proposal.surface,
        summary=proposal.summary,
        pins=proposal.pins,
        flag=proposal.flag,
    )
    return replace(proposal, code=code)


def minted_binding(binding: StagedClaimBinding, head: FactsRegister) -> StagedClaimBinding:
    if binding.existed_before_run:
        return binding
    claim_id = mint_claim_id(head)
    head.claims[claim_id] = Claim(
        claim_id=claim_id,
        page=binding.page,
        line=binding.line,
        state=ClaimState.FRESH,
        text=binding.text,
        codes=binding.codes,
    )
    return replace(binding, claim_id=claim_id)


def settled_on_pages(
    staged: StagedFactsChange, register: FactsRegister, changed_pages: frozenset[str]
) -> StagedFactsChange:
    return replace(
        staged,
        updating=tuple(
            replace(fact, affected_claims=claims_on_pages(fact.affected_claims, register, changed_pages))
            for fact in staged.updating
        ),
        bindings=tuple(
            binding
            for binding in staged.bindings
            if binding.page in changed_pages or not is_unsettled_claim(binding.claim_id, register)
        ),
        contradicted_claims=claims_on_pages(staged.contradicted_claims, register, changed_pages),
    )


def is_unsettled_claim(claim_id: str, register: FactsRegister) -> bool:
    return claim_id in register.claims and register.claims[claim_id].state in UNSETTLED_CLAIM_STATES


def claims_on_pages(
    claim_ids: Iterable[str], register: FactsRegister, changed_pages: frozenset[str]
) -> tuple[str, ...]:
    return tuple(
        claim_id
        for claim_id in claim_ids
        if claim_id in register.claims and register.claims[claim_id].page in changed_pages
    )


def require_appliable(staged: StagedFactsChange, register: FactsRegister) -> None:
    for edit in staged.updating:
        current = register.facts.get(edit.code)
        if current is None:
            raise FactsPushRefused("updated_code_not_live")
        if (current.summary, current.pins) != (edit.prev_summary, edit.prev_pins):
            raise FactsPushRefused("updated_fact_moved")
    for retirement in staged.retired:
        if retirement.code not in register.facts:
            raise FactsPushRefused("retired_code_unknown")
    for binding in staged.bindings:
        if binding.existed_before_run:
            require_unmoved_claim(binding, register.claims.get(binding.claim_id))


def require_unmoved_claim(binding: StagedClaimBinding, claim: Claim | None) -> None:
    if claim is None or claim.page != binding.page or claim.codes not in (binding.prev_codes, binding.codes):
        raise FactsPushRefused("bound_claim_moved")


def require_quoted_pins(
    github: GitHubIntegration, staged: StagedFactsChange, register: FactsRegister, source_repository: str
) -> None:
    changed_facts: tuple[StagedFactProposal | StagedFactEdit, ...] = (*staged.proposed, *staged.updating)
    if not all(fact.summary.strip() and fact.pins for fact in changed_facts):
        raise FactsPushRefused("fact_without_a_pin")
    known_commits = register_commits(register)
    known_commits[source_repository.lower()].add(str(staged.source_commit_sha))
    pins_by_tree: defaultdict[tuple[str, str], list[Pin]] = defaultdict(list)
    for fact in changed_facts:
        for pin in fact.pins:
            repository = pin_repository(pin.repo, register)
            if pin.commit not in known_commits[repository]:
                raise FactsPushRefused("pin_commit_unknown")
            pins_by_tree[(repository, pin.commit)].append(pin)
    for (repository, commit_sha), pins in pins_by_tree.items():
        texts = base_tree(github, repository, commit_sha, frozenset(pin.path for pin in pins)).texts
        if not all(pin.quote.strip() and pin.quote in (texts.get(pin.path) or "") for pin in pins):
            raise FactsPushRefused("quote_not_in_pinned_file")


def register_commits(register: FactsRegister) -> defaultdict[str, set[str]]:
    commits: defaultdict[str, set[str]] = defaultdict(set)
    for repo, commit_sha in register.repos.items():
        commits[pin_repository(repo, register)].add(commit_sha)
    for fact in register.facts.values():
        for pin in fact.pins:
            commits[pin_repository(pin.repo, register)].add(pin.commit)
    return commits


def apply_staged_change(facts_dir: Path, staged: StagedFactsChange, pull_request_number: int) -> None:
    staged_path = facts_dir.parent / FACTS_CHANGE_ARTIFACT_NAME
    dump_staged_change(staged, staged_path)
    settle_derived_pull_request_in_python(
        workspace=FactsWorkspace(facts_dir=facts_dir, docs_dir=facts_dir, source_dirs={}, role=CallerRole.SERVER),
        product=staged.product,
        run_id=staged.run_id,
        pr_number=pull_request_number,
        merged=True,
        staged_path=staged_path,
    )

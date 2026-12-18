"""The documentation manifest is the single source of truth for the Docs UI.

These checks fail when a document is added, moved, deleted or reclassified without updating
the manifest, when a path escapes the repository, or when the public/private boundary is
weakened.
"""

from __future__ import annotations

from pathlib import Path, PurePosixPath

from strength_coach.utils import docs_manifest

ROOT = Path(__file__).resolve().parents[1] / "docs"


def test_manifest_ids_paths_and_files_are_unique_and_exist() -> None:
    manifest = docs_manifest.manifest()
    ids = [doc.id for doc in manifest.documents]
    paths = [doc.path for doc in manifest.documents]
    assert len(ids) == len(set(ids))
    assert len(paths) == len(set(paths))
    for doc in manifest.documents:
        assert (ROOT.parent / doc.path).is_file(), doc.path
        assert doc.description.strip()
        assert doc.category in manifest.category_labels
        assert doc.status in docs_manifest.STATUSES
        assert doc.audience in docs_manifest.AUDIENCES


def test_every_public_markdown_file_is_classified() -> None:
    manifest = docs_manifest.manifest()
    classified = {doc.path for doc in manifest.documents}
    missing = [
        path.relative_to(ROOT.parent).as_posix()
        for path in ROOT.rglob("*.md")
        if path.relative_to(ROOT.parent).as_posix() not in classified
    ]
    assert missing == []


def test_root_entry_points_are_public() -> None:
    paths = {doc.path for doc in docs_manifest.public_docs()}
    assert {"README.md", "USER-GUIDE.md", "ROADMAP.md", "docs/README.md"} <= paths


def test_archive_and_design_classification() -> None:
    manifest = docs_manifest.manifest()
    archive = [doc for doc in manifest.documents if doc.path.startswith("docs/archive/")]
    assert archive
    for doc in archive:
        if doc.path.endswith("/README.md"):
            assert doc.status == "reference"
        else:
            assert doc.status == "archived"
    design = [doc for doc in manifest.documents if doc.path.startswith("docs/design/")]
    assert design
    assert all(doc.audience == "maintainer" and doc.nav is False for doc in design)
    assert not any(doc.path.startswith("docs/design/") for doc in docs_manifest.public_docs())


def test_public_documents_cannot_be_private() -> None:
    for doc in docs_manifest.manifest().documents:
        parts = PurePosixPath(doc.path).parts
        assert parts[0] != "private"
        assert ".." not in parts
        assert not PurePosixPath(doc.path).is_absolute()
    served = {doc.path for doc in docs_manifest.public_docs()}
    assert not any(path.startswith("private/") for path in served)


def test_documents_are_sorted_by_category_and_title() -> None:
    manifest = docs_manifest.manifest()
    order = [key for key, _ in manifest.categories]
    keys = [(order.index(doc.category), doc.title.lower()) for doc in manifest.documents]
    assert keys == sorted(keys)


def test_public_entries_are_navigable() -> None:
    assert all(doc.nav for doc in docs_manifest.public_docs())
    assert all(not doc.nav for doc in docs_manifest.manifest().documents if doc.audience != "public")

# Category -> the directory that shelf lives in. A document must sit under its own shelf so a
# reader browsing the repository finds the same grouping the Docs viewer shows.
CATEGORY_DIRS = {
    "guides": "docs/guides",
    "technical-architecture": "docs/technical/architecture",
    "technical-methodology": "docs/technical/methodology",
    "technical-readiness": "docs/technical/readiness",
    "technical-features": "docs/technical/features",
    "technical-reference": "docs/technical/reference",
    "technical-decisions": "docs/technical/decisions",
    "operations": "docs/operations",
    "plans": "docs/plans",
    "history": "docs/archive",
    "design": "docs/design",
    "agent": "docs/agent",
}

# Root entry points and the two pages that legitimately live at the docs root.
SHELF_ROOT_POINTERS = {"docs/README.md", "docs/READINESS.md"}


def test_documents_live_in_their_shelf_directory() -> None:
    manifest = docs_manifest.manifest()
    misplaced = []
    for doc in manifest.documents:
        if "/" not in doc.path or doc.path in SHELF_ROOT_POINTERS:
            continue
        expected = CATEGORY_DIRS.get(doc.category)
        if expected is None:
            continue
        if not doc.path.startswith(expected + "/"):
            misplaced.append(f"{doc.path} ({doc.category}) is not under {expected}/")
    assert misplaced == [], misplaced

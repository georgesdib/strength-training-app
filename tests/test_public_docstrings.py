"""Keep docstrings complete for declarations re-exported as package APIs."""

from __future__ import annotations

import ast
from importlib.util import resolve_name
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PACKAGE = ROOT / "strength_coach"


def _module_source(module_name: str) -> Path | None:
    source = ROOT.joinpath(*module_name.split(".")).with_suffix(".py")
    if source.is_file():
        return source
    package_init = ROOT.joinpath(*module_name.split(".")) / "__init__.py"
    return package_init if package_init.is_file() else None


def _public_exports(init_path: Path) -> list[tuple[str, ast.AST]]:
    package_name = ".".join(init_path.parent.relative_to(ROOT).parts)
    tree = ast.parse(init_path.read_text(encoding="utf-8"), filename=str(init_path))
    declared: set[str] = set()
    imports: dict[str, tuple[str, str]] = {}

    for node in tree.body:
        if isinstance(node, ast.Assign) and any(
            isinstance(target, ast.Name) and target.id == "__all__"
            for target in node.targets
        ):
            value = ast.literal_eval(node.value)
            if isinstance(value, (tuple, list)):
                declared.update(name for name in value if isinstance(name, str))
        elif isinstance(node, ast.ImportFrom) and node.module:
            if node.level:
                module_name = resolve_name("." * node.level + node.module, package_name)
            else:
                module_name = node.module
            for alias in node.names:
                imports[alias.asname or alias.name] = (module_name, alias.name)

    exports: list[tuple[str, ast.AST]] = []
    for exported_name in sorted(declared):
        source = imports.get(exported_name)
        if source is None:
            continue
        source_path = _module_source(source[0])
        if source_path is None:
            continue
        source_tree = ast.parse(source_path.read_text(encoding="utf-8"), filename=str(source_path))
        declaration = next(
            (
                node
                for node in source_tree.body
                if isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef))
                and node.name == source[1]
            ),
            None,
        )
        if declaration is not None:
            exports.append((str(source_path.relative_to(ROOT)), declaration))
    return exports


def test_exported_package_declarations_and_methods_have_docstrings() -> None:
    missing: list[str] = []
    for init_path in sorted(PACKAGE.rglob("__init__.py")):
        for path, declaration in _public_exports(init_path):
            qualified_name = f"{path}:{declaration.name}"
            if ast.get_docstring(declaration) is None:
                missing.append(qualified_name)
            if isinstance(declaration, ast.ClassDef):
                for member in declaration.body:
                    if (
                        isinstance(member, (ast.FunctionDef, ast.AsyncFunctionDef))
                        and not member.name.startswith("_")
                        and ast.get_docstring(member) is None
                    ):
                        missing.append(f"{qualified_name}.{member.name}")

    assert missing == [], f"public package declarations need docstrings: {missing}"

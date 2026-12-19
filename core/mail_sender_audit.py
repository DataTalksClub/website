"""Find every place in the source tree that records or submits a mail.

``core.mail_required`` can only stop a mail with a missing required key when
the sender passes through it.  This module reads the source (no imports, no
database) and lists the senders, so ``core/tests/test_mail_required_context.py``
can fail when a new one bypasses the check, names a purpose with no template,
or passes a literal context that lacks a required key.

A sender is one of:

- ``send_package_mail(...)``: checked inside the helper itself;
- ``community_base.mail.send(...)`` called directly, an ``EmailDelivery`` built
  or created by hand, or an onboarding ``queue_mail``: its function must call
  ``checked_context``;
- ``submit_transient_list(...)``, a Relay batch with no delivery rows: its
  function must call ``checked_batch_context``.
"""

from __future__ import annotations

import ast
from dataclasses import dataclass, field
from pathlib import Path

#: Directories that hold no site code.
SKIPPED_DIRS = frozenset(
    {
        ".git",
        ".venv",
        ".tmp",
        "node_modules",
        "tests",
        "tests_ci",
        "playwright_tests",
        "e2e",
        "test_support",
        "migrations",
        "scripts",
        "ci",
        "dtc_cli",
        "assets",
        "_docs",
    }
)
HELPER = "send_package_mail"
WRAPPERS = frozenset({HELPER, "queue_mail"})
BATCH = "submit_transient_list"
SINGLE_CHECK = "checked_context"
BATCH_CHECK = "checked_batch_context"


@dataclass(frozen=True)
class Sender:
    path: str
    line: int
    function: str
    kind: str  # "helper", "wrapper", "direct", "row" or "batch"
    #: The purpose when the source names it with a literal or a constant.
    purpose: str | None
    #: Keys of a literal ``context={...}`` with no ``**`` spread, else ``None``.
    literal_keys: frozenset[str] | None
    #: Whether the enclosing function calls the check its kind needs.
    checked: bool

    @property
    def where(self) -> str:
        return f"{self.path}:{self.function}"


@dataclass
class _Module:
    path: Path
    tree: ast.Module
    constants: dict[str, str] = field(default_factory=dict)
    imports: dict[str, tuple[str, str]] = field(default_factory=dict)


def _is_test_file(path: Path) -> bool:
    name = path.name
    return name.startswith(("test_", "tests_")) or name in {"tests.py", "conftest.py"}


def source_files(root: Path) -> list[Path]:
    files = []
    for path in sorted(root.rglob("*.py")):
        relative = path.relative_to(root)
        if SKIPPED_DIRS.intersection(relative.parts) or _is_test_file(path):
            continue
        files.append(path)
    return files


def _load(path: Path) -> _Module:
    module = _Module(path, ast.parse(path.read_text(encoding="utf-8")))
    for node in module.tree.body:
        targets: list[ast.expr] = []
        value: ast.expr | None = None
        if isinstance(node, ast.Assign):
            targets, value = node.targets, node.value
        elif isinstance(node, ast.AnnAssign) and node.value is not None:
            targets, value = [node.target], node.value
        if isinstance(value, ast.Constant) and isinstance(value.value, str):
            for target in targets:
                if isinstance(target, ast.Name):
                    module.constants[target.id] = value.value
    for item in ast.walk(module.tree):
        if isinstance(item, ast.ImportFrom) and item.module:
            for alias in item.names:
                module.imports[alias.asname or alias.name] = (item.module, alias.name)
    return module


class _Resolver:
    def __init__(self, root: Path):
        self.root = root
        self.modules: dict[Path, _Module] = {}

    def module(self, path: Path) -> _Module:
        if path not in self.modules:
            self.modules[path] = _load(path)
        return self.modules[path]

    def _file_of(self, dotted: str) -> Path | None:
        base = self.root.joinpath(*dotted.split("."))
        for candidate in (base.with_suffix(".py"), base / "__init__.py"):
            if candidate.is_file():
                return candidate
        return None

    def constant(self, module: _Module, name: str, depth: int = 0) -> str | None:
        if name in module.constants:
            return module.constants[name]
        origin = module.imports.get(name)
        if origin is None or depth > 3:
            return None
        path = self._file_of(origin[0])
        return self.constant(self.module(path), origin[1], depth + 1) if path else None

    def text(self, module: _Module, node: ast.expr | None) -> str | None:
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            return node.value
        if isinstance(node, ast.Name):
            return self.constant(module, node.id)
        return None


def _call_name(call: ast.Call) -> str:
    func = call.func
    if isinstance(func, ast.Name):
        return func.id
    if isinstance(func, ast.Attribute):
        return func.attr
    return ""


def _keyword(call: ast.Call, name: str) -> ast.expr | None:
    return next((item.value for item in call.keywords if item.arg == name), None)


def _literal_keys(node: ast.expr | None) -> frozenset[str] | None:
    if not isinstance(node, ast.Dict):
        return None
    keys = set()
    for key in node.keys:
        if not (isinstance(key, ast.Constant) and isinstance(key.value, str)):
            return None  # a ``**spread`` or a computed key
        keys.add(key.value)
    return frozenset(keys)


def _is_package_send(module: _Module, call: ast.Call) -> bool:
    """``send(...)`` or ``package_send(...)`` imported from ``community_base.mail``."""

    func = call.func
    if isinstance(func, ast.Name):
        origin = module.imports.get(func.id)
        return (
            origin is not None
            and origin[0]
            in {
                "community_base.mail",
                "community_base.mail.service",
            }
            and origin[1] == "send"
        )
    if isinstance(func, ast.Attribute) and func.attr == "send" and isinstance(func.value, ast.Name):
        origin = module.imports.get(func.value.id)
        return origin == ("community_base", "mail")
    return False


def _is_delivery_row(call: ast.Call) -> bool:
    """``EmailDelivery(...)`` or ``EmailDelivery.objects[...].create(...)``."""

    func = call.func
    if isinstance(func, ast.Name):
        return func.id == "EmailDelivery"
    if isinstance(func, ast.Attribute) and func.attr in {"create", "bulk_create"}:
        return "EmailDelivery" in ast.unparse(func.value)
    return False


def _functions(tree: ast.Module):
    """Every function with the calls made directly in its own body."""

    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            yield node


def _own_calls(function: ast.AST) -> list[ast.Call]:
    calls = []
    stack = list(ast.iter_child_nodes(function))
    while stack:
        node = stack.pop()
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue  # a nested function is audited as its own sender
        if isinstance(node, ast.Call):
            calls.append(node)
        stack.extend(ast.iter_child_nodes(node))
    return calls


def find_senders(root: Path) -> list[Sender]:
    """Every sender in the site's own source, in path and line order."""

    resolver = _Resolver(root)
    found: list[Sender] = []
    for path in source_files(root):
        text = path.read_text(encoding="utf-8")
        if "mail" not in text and BATCH not in text:
            continue
        module = resolver.module(path)
        relative = str(path.relative_to(root))
        for function in _functions(module.tree):
            calls = _own_calls(function)
            names = {_call_name(call) for call in calls}
            for call in calls:
                name = _call_name(call)
                if name == HELPER and isinstance(call.func, ast.Name):
                    kind, purpose_node = "helper", _keyword(call, "purpose")
                elif name in WRAPPERS and function.name not in WRAPPERS:
                    kind, purpose_node = "wrapper", _keyword(call, "purpose")
                elif name == BATCH and function.name != BATCH:
                    kind, purpose_node = "batch", _keyword(call, "template_key")
                elif _is_package_send(module, call):
                    kind = "direct"
                    purpose_node = _keyword(call, "purpose") or (
                        call.args[0] if call.args else None
                    )
                elif _is_delivery_row(call):
                    kind = "row"
                    purpose_node = _keyword(call, "purpose")
                else:
                    continue
                context_node = _keyword(call, "context")
                if kind == "direct" and context_node is None and len(call.args) > 2:
                    context_node = call.args[2]
                found.append(
                    Sender(
                        path=relative,
                        line=call.lineno,
                        function=function.name,
                        kind=kind,
                        purpose=resolver.text(module, purpose_node),
                        literal_keys=_literal_keys(context_node),
                        checked=(
                            kind in {"helper", "wrapper"}
                            or (kind == "batch" and BATCH_CHECK in names)
                            or (kind in {"direct", "row"} and SINGLE_CHECK in names)
                        ),
                    )
                )
    return sorted(found, key=lambda sender: (sender.path, sender.line))

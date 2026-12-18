"""Every ``/api/courses/`` route has a ``dtc`` command or a stated reason for none.

Operators work through the ``dtc`` CLI, never raw HTTP (owner, 2026-12-18).
``dtc_cli/course_api_parity.json`` names, for each course route in
``api/urls.py`` and each method its view accepts, the command that calls it
or why there is none.  A new route or method fails here until it is added
there; ``dtc_cli/tests/test_course_ops_cli.py`` checks the named commands exist.
"""

from __future__ import annotations

import ast
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PARITY = ROOT / "dtc_cli" / "course_api_parity.json"
METHOD_DECORATORS = {"require_GET": {"GET"}, "require_POST": {"POST"}}


def _course_routes() -> dict[str, tuple[str, str]]:
    """``route -> (views module, view function)`` for every ``courses/`` path."""
    tree = ast.parse((ROOT / "api" / "urls.py").read_text(encoding="utf-8"))
    routes: dict[str, tuple[str, str]] = {}
    for node in ast.walk(tree):
        if not (isinstance(node, ast.Call) and getattr(node.func, "id", "") == "path"):
            continue
        route, view = node.args[0], node.args[1]
        assert isinstance(route, ast.Constant), ast.dump(route)
        if not str(route.value).startswith("courses/"):
            continue
        assert isinstance(view, ast.Attribute), ast.dump(view)
        assert isinstance(view.value, ast.Name), ast.dump(view)
        routes[str(route.value)] = (view.value.id, view.attr)
    return routes


def _view_methods(module: str, function: str) -> set[str]:
    tree = ast.parse((ROOT / "api" / "views" / f"{module}.py").read_text(encoding="utf-8"))
    for node in tree.body:
        if isinstance(node, ast.FunctionDef) and node.name == function:
            for decorator in node.decorator_list:
                if isinstance(decorator, ast.Name) and decorator.id in METHOD_DECORATORS:
                    return METHOD_DECORATORS[decorator.id]
                if (
                    isinstance(decorator, ast.Call)
                    and getattr(decorator.func, "id", "") == "require_methods"
                ):
                    return {
                        str(arg.value) for arg in decorator.args if isinstance(arg, ast.Constant)
                    }
    raise AssertionError(f"api/views/{module}.py::{function} declares no allowed methods")


def test_every_course_api_route_and_method_names_a_command_or_a_reason() -> None:
    parity = json.loads(PARITY.read_text(encoding="utf-8"))["routes"]
    routes = _course_routes()
    assert len(routes) > 20, "api/urls.py course routes were not found"

    problems = []
    for route, (module, function) in sorted(routes.items()):
        declared = parity.get(route)
        if declared is None:
            problems.append(f"{route}: not listed")
            continue
        methods = _view_methods(module, function)
        for method in sorted(methods - set(declared)):
            problems.append(f"{route}: {method} not listed")
        for method in sorted(set(declared) - methods):
            problems.append(f"{route}: {method} is listed but the view does not accept it")
    for route in sorted(set(parity) - set(routes)):
        problems.append(f"{route}: listed but no longer in api/urls.py")
    assert not problems, (
        "Add a dtc command (or a no_command reason) to dtc_cli/course_api_parity.json:\n"
        + "\n".join(problems)
    )


def test_every_entry_is_a_dtc_command_or_a_written_reason() -> None:
    parity = json.loads(PARITY.read_text(encoding="utf-8"))["routes"]
    for route, methods in parity.items():
        for method, entry in methods.items():
            if isinstance(entry, str):
                assert entry.startswith("dtc "), (route, method, entry)
            else:
                assert set(entry) == {"no_command"}, (route, method, entry)
                assert len(entry["no_command"]) > 20, (route, method, entry)

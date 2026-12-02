"""Only ``backend/_host.py`` reaches Kiro Crew, and only the public backend SDK, by name.

The gateway's public surface for an app is the ``AppContext`` its hooks get, the
structural route records the registry accepts, the routes its manifest declares
(called with its app token) and the backend SDK (``kiro_crew.apps.backend_sdk``).
``_host.py`` resolves the SDK from the running gateway through ``importlib`` by
name, so a missing name refuses the operation instead of breaking the module
load. No other backend or workflow module may import ``kiro_crew`` in any form or
spell one of its module paths, ``_host.py`` has no ``kiro_crew`` import statement
either, and the one module path it names is the SDK's: a private module path
moves with the wheel. Nothing reads a private attribute off the dashboard state
either: the state is only handed on to ``ctx.chat_slots``.
"""

from __future__ import annotations

import ast
import re
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BACKEND = ROOT / "backend"
_SOURCES = (BACKEND, ROOT / "workflows")
_SHIM = BACKEND / "_host.py"


def _app_sources() -> list[Path]:
    return [p for root in _SOURCES for p in sorted(root.rglob("*.py"))]


def _host_imports(path: Path) -> list[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    found: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            found += [a.name for a in node.names if a.name.split(".")[0] == "kiro_crew"]
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            if node.module.split(".")[0] == "kiro_crew":
                found.append(node.module)
        elif isinstance(node, ast.Call):
            # importlib.import_module("kiro_crew...") / __import__("kiro_crew...")
            name = getattr(node.func, "attr", None) or getattr(node.func, "id", None)
            if name in {"import_module", "__import__"} and node.args:
                arg = node.args[0]
                if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
                    if arg.value.split(".")[0] == "kiro_crew":
                        found.append(arg.value)
    return found


def _host_strings(path: Path) -> list[str]:
    """String literals that spell a ``kiro_crew`` module path (what ``_host_attr`` is handed)."""
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    return [
        node.value
        for node in ast.walk(tree)
        if isinstance(node, ast.Constant)
        and isinstance(node.value, str)
        and re.fullmatch(r"kiro_crew(\.[a-z_]+)*", node.value)
    ]


#: Attributes of the dashboard state the built-in read or called, none of which the
#: app may touch now: each is reached through ``ctx.chat_slots`` instead.
_STATE_PRIVATES = (
    "get_or_create_slot",
    "get_slot",
    "_slots",
    "push_slot_title",
    "push_slots_update",
    "conversation_log",
    "knowledge_store",
    "sessions",
)

#: Private slot attributes the built-in wrote or read for the worker's trust.
_SLOT_PRIVATES = ("_trust", "_trust_scope", "_titled")


class TestNoHostImports(unittest.TestCase):
    def test_no_module_but_the_host_shim_reaches_kiro_crew(self) -> None:
        files = _app_sources()
        self.assertTrue(files, "no backend modules found")
        for path in files:
            if path == _SHIM:
                continue
            with self.subTest(module=path.relative_to(ROOT).as_posix()):
                self.assertEqual(_host_imports(path), [])
                self.assertEqual(_host_strings(path), [])

    def test_the_host_shim_imports_kiro_crew_only_by_name_at_call_time(self) -> None:
        tree = ast.parse(_SHIM.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                names = (
                    [a.name for a in node.names]
                    if isinstance(node, ast.Import)
                    else [node.module or ""]
                )
                self.assertFalse(any(n.split(".")[0] == "kiro_crew" for n in names), names)
        self.assertEqual(_host_imports(_SHIM), [])

    def test_the_host_shim_names_only_the_public_backend_sdk(self) -> None:
        """A private module path moves with the wheel; the SDK is the stable spelling."""
        self.assertEqual(sorted(set(_host_strings(_SHIM))), ["kiro_crew.apps.backend_sdk"])

    def test_the_file_helpers_go_through_the_host_shim(self) -> None:
        """``_fs`` asks ``_host`` for each SDK name: one resolver, one seam to fake."""
        source = (BACKEND / "_fs.py").read_text(encoding="utf-8")
        self.assertNotIn("import_module", source)
        self.assertNotIn("_host_attr", source)
        self.assertIn("_host.require_sdk", source)

    def test_no_module_reads_a_private_attribute_off_the_dashboard_state(self) -> None:
        pattern = re.compile(r"\bstate\.(%s)\b" % "|".join(map(re.escape, _STATE_PRIVATES)))
        for path in _app_sources():
            with self.subTest(module=path.relative_to(ROOT).as_posix()):
                text = path.read_text(encoding="utf-8")
                self.assertEqual(pattern.findall(text), [])
                self.assertNotIn('request.app["knowledge_pipeline"]', text)
                self.assertNotIn('app.get("knowledge_pipeline")', text)

    def test_no_module_touches_a_slots_private_trust(self) -> None:
        pattern = re.compile(r"\bslot\.(%s)\b" % "|".join(map(re.escape, _SLOT_PRIVATES)))
        for path in _app_sources():
            with self.subTest(module=path.relative_to(ROOT).as_posix()):
                self.assertEqual(pattern.findall(path.read_text(encoding="utf-8")), [])

    def test_the_scan_sees_each_import_form(self) -> None:
        """The detector itself: every spelling it must catch is caught."""
        source = (
            "import kiro_crew\n"
            "import kiro_crew.apps as a\n"
            "from kiro_crew.executors import run_in_embed_pool\n"
            "import importlib\n"
            "importlib.import_module('kiro_crew.embeddings')\n"
            "__import__('kiro_crew')\n"
            "from . import kiro_crew_like\n"
            "import kiro_crewish\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "probe.py"
            path.write_text(source, encoding="utf-8")
            self.assertEqual(
                _host_imports(path),
                [
                    "kiro_crew",
                    "kiro_crew.apps",
                    "kiro_crew.executors",
                    "kiro_crew.embeddings",
                    "kiro_crew",
                ],
            )


if __name__ == "__main__":
    unittest.main()

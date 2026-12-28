"""Regression tests for resource/data separation; never start discovery or touch personal data."""
import ast
import html.parser
import importlib.util
import json
import os
import posixpath
import re
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from legacy_payload import legacy_payload_entries
from session_manager import HubSessionManager

ROOT = Path(__file__).parent
PAYLOAD_PATH = ROOT / "desktop/portable/payload.txt"

# `<link href>` / `<script src>` served by the hub itself. The console has no CDN dependency.
_ASSET = re.compile(r"[\w/.-]+\.(?:css|js)")
_ASSET_PREFIX = "/static/"
# Every ES module edge the console uses: `import ... from './x.js'`, `export ... from './x.js'`,
# a bare `import './x.js'` and a dynamic `import('./x.js')`, at any relative depth.
_MODULE_EDGES = (
    re.compile(r"""from\s*['"]([^'"]+\.js)['"]"""),
    re.compile(r"""import\s*['"]([^'"]+\.js)['"]"""),
    re.compile(r"""import\s*\(\s*['"]([^'"]+\.js)['"]\s*\)"""),
)


def payload_entries() -> set:
    """The Rust edition's manifest as repository-relative paths, ignoring blank lines."""
    lines = PAYLOAD_PATH.read_text(encoding="utf-8").splitlines()
    return {line.strip() for line in lines if line.strip()}


def _static_only_client():
    """A TestClient over nothing but the Hub's `/static` mount.

    Deliberately not `from server import app`: that builds a ``HubSessionManager`` against the real
    default ``HUB_DATA_DIR``, so merely asking whether a deleted asset 404s would create session
    directories and ``payload.txt`` in the user's own data dir. ``StaticFiles`` is the same code the
    Hub mounts, and it answers those 404s by itself.
    """
    from starlette.applications import Starlette
    from starlette.routing import Mount
    from starlette.staticfiles import StaticFiles
    from starlette.testclient import TestClient

    routes = [Mount("/static", app=StaticFiles(directory=str(ROOT / "static")))]
    return TestClient(Starlette(routes=routes), base_url="http://127.0.0.1:4444")


class _StaticAssetParser(html.parser.HTMLParser):
    """`/static/` CSS/JS references from index.html, in whichever quotes the tag happens to use."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.paths = set()

    def handle_starttag(self, tag, attrs):
        for name, value in attrs:
            if not value or name not in ("href", "src"):
                continue
            reference = value.strip()
            if not reference.startswith(_ASSET_PREFIX):
                continue
            # A cache-busting query or fragment is not part of the file name.
            path = re.split(r"[?#]", reference[len(_ASSET_PREFIX):], maxsplit=1)[0]
            if _ASSET.fullmatch(path):
                self.paths.add(f"static/{path}")


def html_asset_paths(source: str) -> set:
    """Every `/static/` file `source` references, keyed the way the payload manifest lists them."""
    parser = _StaticAssetParser()
    parser.feed(source)
    parser.close()
    return parser.paths


def module_target(base_dir: str, specifier: str) -> str | None:
    """`static/js/a.js` for `../js/a.js` imported from `static/js/x.js`, else `None`.

    Specifiers are relative to the importing file (`posixpath.dirname(entry)`), so `./`, `../` and
    nested paths all have to be collapsed before the manifest can be compared.
    """
    if not specifier.startswith(("./", "../")):
        return None
    target = posixpath.normpath(posixpath.join(base_dir, specifier))
    if posixpath.isabs(target) or target.split("/")[0] in ("..", ""):
        return None
    return target


def console_module_specifiers(source: str) -> set:
    """The relative `*.js` specifiers `source` imports or re-exports."""
    found = set()
    for pattern in _MODULE_EDGES:
        found.update(pattern.findall(source))
    return found


def console_asset_graph() -> set:
    """Every static file the console loads: index.html references plus the ES module graph."""
    queue = sorted(html_asset_paths((ROOT / "static/index.html").read_text(encoding="utf-8")))
    needed = set()
    while queue:
        entry = queue.pop()
        if entry in needed:
            continue
        needed.add(entry)
        if not (entry.startswith("static/js/") and entry.endswith(".js")):
            continue
        path = ROOT / entry
        if not path.is_file():
            continue
        base = posixpath.dirname(entry)
        queue.extend(target for target in (
            module_target(base, name)
            for name in console_module_specifiers(path.read_text(encoding="utf-8"))
        ) if target is not None)
    return needed


def _module_files(dotted: str) -> set:
    """Repository files for a dotted module: `pkg.mod` is `pkg/mod.py` or `pkg/mod/__init__.py`.

    Every enclosing package `__init__.py` is imported too, so it ships as well.
    """
    parts = [part for part in dotted.split(".") if part]
    found = set()
    for end in range(1, len(parts) + 1):
        stem = "/".join(parts[:end])
        for candidate in (f"{stem}.py", f"{stem}/__init__.py"):
            if (ROOT / candidate).is_file():
                found.add(candidate)
    return found


def _relative_package(level: int, path: Path | None) -> list | None:
    """The package parts `from <dots><module> import ...` resolves against, like `importlib`."""
    if path is None or not path.is_relative_to(ROOT):
        return None
    parts = list(path.relative_to(ROOT).parent.parts)
    if not parts or level > len(parts):
        return None
    # `level` counts the leading dots: one dot is this package, two is its parent.
    keep = len(parts) - (level - 1)
    return parts[:keep] if keep > 0 else None


def local_python_imports(source: str, path: Path | None = None) -> set:
    """Local modules `source` imports as repository-relative files.

    `path` is the importing file and is what makes `from .foo import bar` resolvable; packages are
    followed through their `__init__.py`, and `from pkg import member` adds `pkg/member.py` when it
    exists (that is a submodule, not an attribute).
    """
    imported = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported |= _module_files(alias.name)
        elif isinstance(node, ast.ImportFrom):
            module = node.module or ""
            if node.level:
                package = _relative_package(node.level, path)
                if package is None:
                    continue
                module = ".".join([*package, module]) if module else ".".join(package)
            files = _module_files(module)
            imported |= files
            if any(name.endswith("/__init__.py") for name in files):
                for alias in node.names:
                    imported |= _module_files(".".join(part for part in (module, alias.name) if part))
    return imported


def python_import_closure(start: str) -> set:
    """Every local module reachable from `start` through Python imports."""
    closure = set()
    queue = [start]
    while queue:
        name = queue.pop()
        if name in closure:
            continue
        closure.add(name)
        path = ROOT / name
        if not path.is_file():
            continue
        queue.extend(sorted(local_python_imports(path.read_text(encoding="utf-8"), path) - closure))
    return closure


class PortableDataTests(unittest.IsolatedAsyncioTestCase):
    async def test_source_mode_preserves_original_data_locations(self):
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, {"HUB_DATA_DIR": ""}), patch.object(HubSessionManager, "_initial_discovery", lambda manager: manager._discovery_ready.set()):
            source = Path(directory)
            hub = HubSessionManager(source / "profiles.json", base_dir=source)
            self.assertEqual(hub.data_dir, source.resolve())
            self.assertFalse((source / "hub_state.db").exists(), "constructor must not open SQLite")
            try:
                await hub.start()
                self.assertTrue((source / "hub_state.db").is_file())
            finally:
                await hub.archive_all_sessions_on_shutdown()

    async def test_portable_mode_writes_only_to_data_directory(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(HubSessionManager, "_initial_discovery", lambda manager: manager._discovery_ready.set()):
            source = Path(directory) / "resources"
            source.mkdir()
            data = Path(directory) / "data"
            with patch.dict(os.environ, {"HUB_DATA_DIR": str(data)}):
                hub = HubSessionManager(data / "profiles.json", base_dir=source)
                self.assertEqual(hub.base_dir, source.resolve())
                self.assertEqual(hub.runtime_configs_dir, data / ".runtime_mcp_configs")
                try:
                    await hub.start()
                    self.assertTrue((data / "hub_state.db").is_file())
                    self.assertEqual(list(source.iterdir()), [])
                finally:
                    await hub.archive_all_sessions_on_shutdown()

    def test_the_rust_payload_is_one_program_and_the_console(self):
        listed = payload_entries()
        self.assertEqual({name for name in listed if not name.startswith("static/")},
                         {"terminal-core/target/release/hub.exe", "desktop/portable/README.zh-CN.md"})
        self.assertEqual([name for name in listed if name.endswith((".py", ".pyd", ".ts", ".yml"))], [])

    def test_payload_includes_local_python_imports(self):
        payload = legacy_payload_entries()
        for filename in sorted(payload):
            if not filename.endswith(".py"):
                continue
            imported = local_python_imports((ROOT / filename).read_text(encoding="utf-8"),
                                            ROOT / filename)
            self.assertEqual(sorted(imported - payload), [],
                             f"{filename} imports an unpackaged module")

    def test_payload_includes_recursive_python_imports_from_server(self):
        """`server.py` is the portable entry point: its whole local import graph must ship."""
        imported = python_import_closure("server.py")
        self.assertIn("server.py", imported)
        self.assertGreater(len(imported), 20)
        for name in sorted(imported):
            self.assertTrue((ROOT / name).is_file(), f"{name} is imported but not in the repository")
        self.assertEqual(sorted(imported - legacy_payload_entries()), [],
                         "the portable payload leaves out modules server.py imports")

    def test_payload_includes_routing_critic(self):
        payload = legacy_payload_entries()
        for suffix in ("", "_config", "_context", "_backend", "_env"):
            self.assertIn(f"routing_critic{suffix}.py", payload)

    def test_payload_includes_desktop_update_modules(self):
        payload = legacy_payload_entries()
        for name in ("desktop_update_bridge.py", "desktop_theme_bridge.py"):
            self.assertIn(name, payload)
            self.assertTrue((ROOT / name).is_file(), f"{name} is listed but missing from the repository")
        # Wave 0 moved the console half of the updater into the bundle: the old page-side module is
        # retired and must not reappear in the manifest.
        self.assertNotIn("static/js/desktop-update.js", payload | payload_entries())

    def test_payload_includes_console_modules_and_styles(self):
        """Every `/static/` asset index.html names — in single or double quotes — must ship."""
        referenced = html_asset_paths((ROOT / "static/index.html").read_text(encoding="utf-8"))
        self.assertTrue(referenced)
        self.assertEqual(sorted(referenced - payload_entries()), [],
                         "index.html names a static file the portable build leaves out")

    def test_payload_includes_recursive_console_module_graph(self):
        needed = console_asset_graph()
        self.assertIn("static/js/hub-console.js", needed)
        self.assertIn("static/js/ui-kit.js", needed)
        self.assertIn("static/js/hub-api.js", needed)
        for entry in sorted(needed):
            self.assertTrue((ROOT / entry).is_file(), f"the console references missing file {entry}")
        self.assertEqual(sorted(needed - payload_entries()), [],
                         "the console module graph reaches files the portable build leaves out")
        # The islands live in the bundles the modules import; both must ship with the page.
        for asset in ("static/dist/wave0.mjs", "static/dist/wave0.css"):
            self.assertIn(asset, payload_entries())

    def test_wave3_mounts_and_retired_modules(self):
        index = (ROOT / "static/index.html").read_text(encoding="utf-8")
        for root in ("attnPillMount", "fleetRailMount", "workspaceMount", "inspectorDrawerMount",
                     "quickLaunchMount", "settingsWorkbenchMount", "commandPaletteMount", "shortcutSheetMount",
                     "historyModal", "confirmDialog", "historyComposerMount"):
            self.assertIn(f'id="{root}"', index)
        for root in ("profileModal", "mcpModal", "launchModal", "updateSettingsIsland"):
            self.assertNotIn(f'id="{root}"', index)
        bundle = (ROOT / "static/dist/wave0.mjs").read_text(encoding="utf-8")
        for marker in ("mountWave1", "执行结果未知", "historyComposerMount"):
            self.assertIn(marker, bundle)
        styles = (ROOT / "static/dist/wave0.css").read_text(encoding="utf-8")
        for selector in (".insp-timeline", ".sc-delivery", ".tx-file-chip"):
            self.assertIn(selector, styles)
        workspace = (ROOT / "static/js/session-workspace.js").read_text(encoding="utf-8")
        for source in (index, workspace, bundle):
            self.assertNotRegex(source, r"(?i)reviewHistoryModal|openReviewerHistory|tui[-_]?waiting[-_]?banner")
        payload = payload_entries()
        # The HTTP half of this check is served by a bare StaticFiles mount, not by importing
        # `server`: constructing the real app here would build a HubSessionManager against the
        # user's default `HUB_DATA_DIR` (creating session dirs and payload.txt) just to read 404s.
        client = _static_only_client()
        self.addCleanup(client.close)
        for name in ("session-board.js", "event-feed.js", "profile-manager.js", "engine-catalog.js",
                     "routing-guide.js", "reviewer-settings.js", "session-launcher.js"):
            with self.subTest(name=name):
                relative = f"static/js/{name}"
                self.assertNotIn(relative, payload)
                self.assertFalse((ROOT / relative).exists())
                self.assertEqual(client.get(f"/{relative}").status_code, 404)

    def test_claude_hook_uses_same_data_root(self):
        path = Path(__file__).parent / "engine_policies" / "claude_pre_tool_hook.py"
        spec = importlib.util.spec_from_file_location("portable_hook_test", path)
        hook = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(hook)
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, {"HUB_DATA_DIR": directory, "HUB_CLAUDE_HOOK_LOG": ""}):
            hook._record_permission_request({"session_id": "portable-test", "tool_name": "Bash"})
            log = Path(directory) / ".runtime_mcp_configs" / "claude_hooks_portable-test.jsonl"
            self.assertEqual(json.loads(log.read_text(encoding="utf-8"))["tool_name"], "Bash")


if __name__ == "__main__":
    unittest.main()

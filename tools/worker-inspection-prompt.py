"""Print the worker-inspection prompt snapshot: SERVER_INSTRUCTIONS + the inspection tools' docstrings.

A parent reads all of these, so the stress spec `tools/worker-inspection-stress.json` tests them
together. server.py is read as source with ast, so no hub data folder or MCP import is needed.

Usage: python tools/worker-inspection-prompt.py > snapshot.txt
"""
import ast
import inspect
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from agent_guidance import SERVER_INSTRUCTIONS  # noqa: E402

TOOLS = (
    "get_subagent_status_and_trace",
    "read_subagent_screen",
    "summarize_subagent_transcript",
    "list_active_sessions",
    "get_subagent_final_response",
    "collect_and_terminate",
)


def tool_docstring(path: Path, name: str) -> str:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == name:
            return inspect.cleandoc(ast.get_docstring(node, clean=False) or "")
    raise SystemExit(f"{name} not found in {path}")


def main() -> None:
    source = ROOT / "server.py"
    parts = [SERVER_INSTRUCTIONS]
    for name in TOOLS:
        parts.append(f"## {name} tool description\n\n{tool_docstring(source, name)}")
    # Written as UTF-8 bytes so the snapshot is byte-identical on every platform (LF, no BOM).
    sys.stdout.buffer.write(("\n\n".join(parts) + "\n").encode("utf-8"))


if __name__ == "__main__":
    main()
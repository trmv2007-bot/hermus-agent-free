"""Test helper: concatenated CLI source text.

The CLI implementation split out of ``cato.py`` into the ``cato_cli/``
package (one module per command group). Tests that pin CLI surface text
(parser names, flags) should search this instead of ``cato.py`` alone.
"""

from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def cli_source() -> str:
    """All CLI source (shim + every command module) as one string."""
    parts = [(ROOT / "cato.py").read_text(encoding="utf-8")]
    for mod in sorted((ROOT / "cato_cli").glob("*.py")):
        parts.append(mod.read_text(encoding="utf-8"))
    return "\n".join(parts)

"""Optional packages: never a red error inside a green install.

The defect the trial found: the optional pass printed pip's own ``ERROR`` and
then ``[WARN] Optional dependency unavailable`` for ``pyautogui`` — the package
behind the product's headline capability — and the install went on to install it
anyway. A person reading that screen concludes the install is broken.

Two rules are pinned here:

* a failure is reported as "optional, skipped", never as an error line;
* nothing is called unavailable until the module itself has been probed, so a
  pip failure cannot hide a capability that is actually present.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import bootstrap

ROOT = Path(__file__).resolve().parents[1]


def _pip_failed(message: str) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(["pip"], 1, f"Collecting thing\n{message}\n", "")


def _report(optional: dict) -> dict:
    return {
        "platform": {"family": "Windows"},
        "subsystems": {},
        "overall": {"passed": 1, "total": 1, "required": True},
        "optional_installation": optional,
    }


def test_a_failed_install_whose_module_is_present_is_not_a_failure(monkeypatch):
    """pip can fail on a wheel this machine cannot build while the module works."""
    monkeypatch.setattr(bootstrap, "_optional_specs", lambda path=None: ["pyautogui>=0.9.54"])
    monkeypatch.setattr(bootstrap, "_run", lambda *a, **k: _pip_failed("ERROR: Could not build wheels for pyautogui"))
    monkeypatch.setattr(bootstrap, "_module_ok", lambda name: name == "pyautogui")

    result = bootstrap.install_optional(Path(sys.executable))

    assert result["ok"] is True
    assert result["already"] == ["pyautogui>=0.9.54"]
    assert result["failed"] == []


def test_a_missing_module_is_recorded_with_one_plain_reason(monkeypatch):
    monkeypatch.setattr(bootstrap, "_optional_specs", lambda path=None: ["redis>=5.0.0"])
    monkeypatch.setattr(
        bootstrap,
        "_run",
        lambda *a, **k: _pip_failed("ERROR: No matching distribution found for redis (from versions: none)"),
    )
    monkeypatch.setattr(bootstrap, "_module_ok", lambda name: False)

    result = bootstrap.install_optional(Path(sys.executable))

    assert result["ok"] is False
    failure = result["failed"][0]
    assert failure["requirement"] == "redis>=5.0.0"
    assert failure["reason"] == "No matching distribution found for redis"
    assert "ERROR" not in failure["reason"]


def test_the_report_says_optional_skipped_and_never_prints_an_error_line(capsys):
    optional = {
        "ok": False,
        "installed": ["groq>=0.4.0"],
        "already": [],
        "failed": [{"requirement": "scrapling[ai]>=0.3.10,<0.5", "reason": "No matching distribution found for scrapling"}],
        "skipped": [],
    }
    bootstrap.print_installation_report(_report(optional), optional_install=optional)
    out = capsys.readouterr().out

    assert "optional, skipped: scrapling" in out
    assert "ERROR" not in out
    assert "unavailable" not in out
    # And the install is still allowed to report itself ready.
    assert "HERMUS SETUP: READY" in out


def test_an_all_good_optional_pass_is_one_quiet_line(capsys):
    optional = {"ok": True, "installed": ["a>=1", "b>=2"], "already": ["c>=3"], "failed": [], "skipped": []}
    bootstrap.print_installation_report(_report(optional), optional_install=optional)
    out = capsys.readouterr().out

    assert "3 installed or already satisfied" in out
    assert len([line for line in out.splitlines() if "Optional packages" in line]) == 1

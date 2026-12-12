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
    bootstrap.print_installation_report(_report(optional), optional_install=optional, verbose=True)
    out = capsys.readouterr().out

    assert "optional, skipped: scrapling" in out
    assert "ERROR" not in out
    assert "unavailable" not in out
    # And the install is still allowed to report itself ready.
    assert "HERMUS SETUP: READY" in out


def test_an_all_good_optional_pass_is_one_quiet_line(capsys):
    optional = {"ok": True, "installed": ["a>=1", "b>=2"], "already": ["c>=3"], "failed": [], "skipped": []}
    bootstrap.print_installation_report(_report(optional), optional_install=optional, verbose=True)
    out = capsys.readouterr().out

    assert "3 installed or already satisfied" in out
    assert len([line for line in out.splitlines() if "Optional packages" in line]) == 1


def test_a_green_install_says_one_line_and_hides_the_inventory(capsys):
    """The check-by-check report is for the curious, not the first screen."""
    report = _report({"ok": True, "installed": [], "already": [], "failed": [], "skipped": []})
    report["subsystems"] = {
        "scrapling": {"status": "OK", "name": "Scrapling", "detail": "ready", "ok": True},
        "gateway": {"status": "OK", "name": "Gateway", "detail": "ready", "ok": True},
    }
    bootstrap.print_installation_report(report)
    out = capsys.readouterr().out
    assert "HERMUS SETUP: READY" in out
    assert "Scrapling" not in out and "Gateway" not in out
    assert "hermus doctor" in out
    assert len(out.strip().splitlines()) == 2


def test_the_optional_set_is_one_pip_call_not_fifteen(monkeypatch):
    """pip resolves the whole environment on every call, so fifteen calls is the cost."""
    specs = ["groq>=0.4.0", "redis>=5.0.0", "scrapling[ai]>=0.3.10,<0.5"]
    calls: list[list[str]] = []

    monkeypatch.setattr(bootstrap, "_optional_specs", lambda path=None: list(specs))

    def fake_run(cmd, **kwargs):
        calls.append(list(cmd))
        return subprocess.CompletedProcess(cmd, 0, "Successfully installed\n", "")

    monkeypatch.setattr(bootstrap, "_run", fake_run)

    result = bootstrap.install_optional(Path(sys.executable))

    assert len(calls) == 1, f"expected one resolver pass for the whole file, got {len(calls)}"
    assert "-r" in calls[0]
    assert calls[0][-1] == str(ROOT / "requirements-optional.txt")
    assert result["ok"] is True
    assert result["installed"] == specs


def test_a_failed_bulk_call_is_attributed_one_requirement_at_a_time(monkeypatch):
    """One bad wheel must not cost the other packages their install."""
    specs = ["groq>=0.4.0", "pyautogui>=0.9.54"]
    calls: list[list[str]] = []

    monkeypatch.setattr(bootstrap, "_optional_specs", lambda path=None: list(specs))

    def fake_run(cmd, **kwargs):
        calls.append(list(cmd))
        if "-r" in cmd or cmd[-1].endswith("pyautogui>=0.9.54"):
            return _pip_failed("ERROR: Could not build wheels for pyautogui")
        return subprocess.CompletedProcess(cmd, 0, "Successfully installed groq\n", "")

    monkeypatch.setattr(bootstrap, "_run", fake_run)
    monkeypatch.setattr(bootstrap, "_module_ok", lambda name: False)

    result = bootstrap.install_optional(Path(sys.executable))

    assert calls[0][-1] == str(ROOT / "requirements-optional.txt"), "the bulk call goes first"
    assert [call[-1] for call in calls[1:]] == specs, "a failed batch is retried per requirement"
    assert result["installed"] == ["groq>=0.4.0"]
    assert [failure["requirement"] for failure in result["failed"]] == ["pyautogui>=0.9.54"]

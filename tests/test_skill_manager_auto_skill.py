"""Legacy auto-skill creation must never leave a broken stub on disk."""

import json
from types import SimpleNamespace

from core.skill_manager import SkillManager

TRAJ = [
    {"role": "user", "content": "analyze data", "tool_calls": []},
    {"role": "assistant", "content": "reading", "tool_calls": [{"name": "web_read"}]},
    {"role": "assistant", "content": "searching", "tool_calls": [{"name": "web_search"}]},
    {"role": "assistant", "content": "writing", "tool_calls": [{"name": "file_write"}]},
]

VALID_SKILL = {
    "name": "Analyze Data!",
    "description": "Fetch and summarize a dataset.",
    "capabilities": ["read"],
    "code": (
        "CAPABILITIES = ['read']\n\n"
        "def run(task: str = '', query: str = '', **context):\n"
        "    return {'task': task or query, 'rows': 0}\n"
    ),
}


def _gateway(content=None, exc=None):
    def chat(messages):
        if exc is not None:
            raise exc
        return SimpleNamespace(content=content)

    return SimpleNamespace(chat=chat)


def _skill_dirs(root):
    return sorted(p.name for p in root.iterdir() if p.is_dir())


def test_provider_error_text_writes_no_skill(tmp_path, monkeypatch):
    """The gateway returns error text instead of raising when no provider works."""
    from core.skill_manager import SkillManager

    reply = "No usable provider for 'pooled'.\nDetected:\n- ovh - answers without a key\nRecommended provider: none"
    monkeypatch.setattr("core.models.get_model_gateway", lambda: _gateway(reply))

    root = tmp_path / "skills"
    mgr = SkillManager(str(root))
    res = mgr.create_skill_from_trajectory(TRAJ, session_id="s1")

    assert res["created"] is False
    assert "JSON" in res["reason"] or "json" in res["reason"]
    assert _skill_dirs(root) == []
    assert mgr.list_skills() == []


def test_model_exception_writes_no_skill(tmp_path, monkeypatch):
    from core.skill_manager import SkillManager

    monkeypatch.setattr("core.models.get_model_gateway", lambda: _gateway(exc=RuntimeError("boom")))

    root = tmp_path / "skills"
    mgr = SkillManager(str(root))
    res = mgr.create_skill_from_trajectory(TRAJ, session_id="s1")

    assert res["created"] is False
    assert "boom" in res["reason"]
    assert _skill_dirs(root) == []


def test_code_without_run_function_writes_no_skill(tmp_path, monkeypatch):
    from core.skill_manager import SkillManager

    bad = json.dumps({**VALID_SKILL, "code": "CAPABILITIES = ['read']\nx = 1\n"})
    monkeypatch.setattr("core.models.get_model_gateway", lambda: _gateway(bad))

    root = tmp_path / "skills"
    mgr = SkillManager(str(root))
    res = mgr.create_skill_from_trajectory(TRAJ, session_id="s1")

    assert res["created"] is False
    assert "run()" in res["reason"]
    assert _skill_dirs(root) == []


def test_unparseable_code_writes_no_skill(tmp_path, monkeypatch):
    from core.skill_manager import SkillManager

    bad = json.dumps({**VALID_SKILL, "code": "def run(:\n    pass\n"})
    monkeypatch.setattr("core.models.get_model_gateway", lambda: _gateway(bad))

    root = tmp_path / "skills"
    mgr = SkillManager(str(root))
    res = mgr.create_skill_from_trajectory(TRAJ, session_id="s1")

    assert res["created"] is False
    assert "parse" in res["reason"]
    assert _skill_dirs(root) == []


def test_fenced_valid_json_creates_usable_skill(tmp_path, monkeypatch):
    from core.skill_manager import SkillManager

    reply = "Here you go:\n```json\n" + json.dumps(VALID_SKILL) + "\n```\nEnjoy."
    monkeypatch.setattr("core.models.get_model_gateway", lambda: _gateway(reply))

    root = tmp_path / "skills"
    mgr = SkillManager(str(root))
    res = mgr.create_skill_from_trajectory(TRAJ, session_id="s1")

    assert res["created"] is True
    assert res["name"] == "analyze_data"
    skill_dir = root / "analyze_data"
    assert (skill_dir / "SKILL.md").exists()
    assert (skill_dir / "skill.py").exists()
    assert (skill_dir / "test_skill.py").exists()
    assert "def run(" in (skill_dir / "skill.py").read_text(encoding="utf-8")
    assert "No usable provider" not in (skill_dir / "SKILL.md").read_text(encoding="utf-8")


def test_name_collision_does_not_overwrite_existing_skill(tmp_path, monkeypatch):
    from core.skill_manager import SkillManager

    monkeypatch.setattr("core.models.get_model_gateway", lambda: _gateway(json.dumps(VALID_SKILL)))

    root = tmp_path / "skills"
    existing = root / "analyze_data"
    existing.mkdir(parents=True)
    marker = existing / "SKILL.md"
    marker.write_text("# hand-written skill", encoding="utf-8")

    mgr = SkillManager(str(root))
    res = mgr.create_skill_from_trajectory(TRAJ, session_id="s1")

    assert res["created"] is True
    assert res["name"] == "analyze_data_2"
    assert marker.read_text(encoding="utf-8") == "# hand-written skill"


def test_plain_json_without_fence_also_works(tmp_path, monkeypatch):
    from core.skill_manager import SkillManager

    reply = "Sure! " + json.dumps(VALID_SKILL) + " — done."
    monkeypatch.setattr("core.models.get_model_gateway", lambda: _gateway(reply))

    root = tmp_path / "skills"
    mgr = SkillManager(str(root))
    res = mgr.create_skill_from_trajectory(TRAJ, session_id="s1")

    assert res["created"] is True
    assert res["name"] == "analyze_data"


def test_list_skills_hides_broken_stub_skills(tmp_path):
    from core.cache import skill_cache
    from core.skill_manager import SkillManager

    skill_cache.clear()
    root = tmp_path / "skills"
    good = root / "good_skill"
    good.mkdir(parents=True)
    (good / "SKILL.md").write_text("# good_skill\n\nA real skill.\n", encoding="utf-8")
    (good / "skill.py").write_text(
        "CAPABILITIES = ['read']\n\ndef run(task: str = '', **context):\n    return {'task': task}\n",
        encoding="utf-8",
    )

    stub = root / "auto_skill_20261223_161929"
    stub.mkdir(parents=True)
    (stub / "SKILL.md").write_text("# auto_skill\n\nNo usable provider for 'pooled'.\n", encoding="utf-8")
    (stub / "skill.py").write_text(
        "CAPABILITIES = ['read', 'write_workspace']\n\n"
        "def run(task: str = '', query: str = '', **context):\n"
        "    result = '# Failed to parse, manual implementation needed\\n'\n"
        "    return {'task': task or query, 'result': result}\n",
        encoding="utf-8",
    )

    no_run = root / "broken_skill"
    no_run.mkdir(parents=True)
    (no_run / "SKILL.md").write_text("# broken_skill\n", encoding="utf-8")
    (no_run / "skill.py").write_text("x = 1\n", encoding="utf-8")

    mgr = SkillManager(str(root))
    names = [s["name"] for s in mgr.list_skills()]
    assert names == ["good_skill"]
    skill_cache.clear()

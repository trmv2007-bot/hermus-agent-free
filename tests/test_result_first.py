"""Result-first answers: do the task, report the result, steps only when asked how."""

from __future__ import annotations

from types import SimpleNamespace

from core.result_first import asks_for_how, claims_no_access, looks_like_plan_only, results_nudge


def test_asks_for_how_only_matches_instruction_requests():
    assert asks_for_how("how do I install a game on this pc?") is True
    assert asks_for_how("give me the steps to set up Steam") is True
    assert asks_for_how("explain how to fix the boot loop") is True
    assert asks_for_how("walk me through installing python") is True
    assert asks_for_how("In my pc bruh, what games do I have installed? Check Steam and Epic folders on this PC.") is False
    assert asks_for_how("list my installed games") is False


def test_plan_only_detection_does_not_flag_real_results():
    proposal = "PROPOSAL: 1. Use ls to check C:\\Program Files (x86)\\Steam\n2. Check the Epic Games folder\n3. List the games found"
    assert looks_like_plan_only(proposal) is True
    numbered_steps = "1. Use shell_execute to list Steam\n2. Check Epic\n3. Compile the list"
    assert looks_like_plan_only(numbered_steps) is True
    assert looks_like_plan_only("I'll check the Steam and Epic folders now.") is True

    real_result = "You have 2 games installed: Apex Legends (Steam) and Rocket League (Epic)."
    assert looks_like_plan_only(real_result) is False
    checked = "I checked both folders. Steam has Apex Legends; Epic has no games."
    assert looks_like_plan_only(checked) is False
    assert looks_like_plan_only("1. Apex Legends\n2. Rocket League") is False
    assert looks_like_plan_only("Let me know if you need anything else.") is False


def test_no_access_claims_are_detected_only_when_the_answer_refuses_the_pc():
    assert claims_no_access("I don't have access to your PC, so I cannot check your installed games.") is True
    assert claims_no_access("I cannot access your files from here.") is True
    assert claims_no_access("I am unable to see your folders.") is True
    assert claims_no_access("You have 2 games installed on your PC.") is False
    assert claims_no_access("I checked your Downloads folder and found the installer.") is False


def test_results_nudge_sends_a_plan_or_no_access_claim_back_to_tools():
    task = "list my installed games on this pc"
    plan = "PROPOSAL: 1. Use ls to check Steam\n2. Check Epic"
    nudge = results_nudge(plan, task)
    assert nudge and "plan, not a result" in nudge.lower()
    assert "Only give steps if the person explicitly asks" in nudge

    refused = results_nudge("I don't have access to your PC.", task)
    assert refused and "full access" in refused.lower()

    # A real answer passes untouched.
    assert results_nudge("You have 2 games installed: Apex and Rocket League.", task) is None

    # An explicit how-to ask wants steps, so a plan is not nudged.
    assert results_nudge("1. Open Steam\n2. Open your Library", "how do I install a game on my pc?") is None
    # No tools on offer: a plan cannot be executed, so no nudge.
    assert results_nudge(plan, task, has_tools=False) is None


def test_council_synthesizer_plan_is_replaced_by_the_execution_results(monkeypatch):
    from core.counsel.council import CouncilSession

    session = CouncilSession(
        "In my pc bruh, what games do I have installed? Check Steam and Epic folders on this PC.",
        model="mock/mock",
        difficulty=4,
        max_members=3,
        max_rounds=1,
        execute=False,
    )
    session.members = [SimpleNamespace(role="synthesizer", name="synth", persona="p")]
    session.step_results = [
        {
            "step": 1,
            "goal": "check Steam",
            "status": "done",
            "evidence": ['shell_execute: {"stdout": "Apex Legends"}'],
        },
    ]
    seen: list[list[dict]] = []

    def fake_turn(member, messages, user_text=""):
        seen.append(messages)
        return SimpleNamespace(content="PROPOSAL: 1. Use ls to check Steam\n2. Check the Epic folder")

    monkeypatch.setattr(session, "_turn", fake_turn)
    session.synthesize()

    assert "PROPOSAL" not in session.final_answer
    assert "What I found" in session.final_answer
    assert "Apex Legends" in session.final_answer
    # The synthesizer prompt carries results, not the plan it used to echo.
    user_prompt = seen[0][1]["content"]
    assert "Execution results" in user_prompt
    assert "Plan:" not in user_prompt


def test_council_synthesizer_accepts_a_plan_when_the_person_asked_how(monkeypatch):
    from core.counsel.council import CouncilSession

    session = CouncilSession(
        "How do I install a game on this PC using the Steam and Epic launchers?",
        model="mock/mock",
        difficulty=4,
        max_members=3,
        max_rounds=1,
        execute=False,
    )
    session.members = [SimpleNamespace(role="synthesizer", name="synth", persona="p")]
    session.step_results = [
        {"step": 1, "goal": "check launchers", "status": "done", "evidence": ["shell_execute: Steam is installed"]},
    ]
    monkeypatch.setattr(
        session,
        "_turn",
        lambda member, messages, user_text="": SimpleNamespace(
            content="1. Open Steam\n2. Use the Library tab to install the game"
        ),
    )
    session.synthesize()
    assert "Open Steam" in session.final_answer
    assert "What I found" not in session.final_answer


def test_council_evidence_fallback_is_results_not_plan():
    from core.counsel.council import CouncilSession

    session = CouncilSession(
        "list my installed games on this pc",
        model="mock/mock",
        difficulty=3,
        max_members=3,
        max_rounds=1,
        execute=False,
    )
    session.members = []
    session.step_results = [
        {"step": 1, "goal": "list folders", "status": "done", "evidence": ['shell_execute: {"stdout": "Apex"}']},
        {"step": 2, "goal": "check epic", "status": "failed", "evidence": ['shell_execute: {"error": "not found"}']},
    ]
    session.synthesize()
    assert "What I found" in session.final_answer
    assert "Apex" in session.final_answer
    assert "Could not determine" in session.final_answer
    assert "Council plan" not in session.final_answer


def test_answer_style_rules_and_persona_drop_the_master_honorific(monkeypatch):
    from core.agent import RoverAgent
    from core.config import Config, config
    from core.profiles import PRESETS

    fairy = PRESETS["fairy"].lower()
    assert "address the user as 'master'" not in fairy
    assert "subservient" not in fairy
    assert "never call them 'master'" in fairy
    assert "master" not in Config().voice_ack_phrases.lower()

    monkeypatch.setattr(config, "full_access", True, raising=False)
    monkeypatch.setattr(config, "prompt_compact_mode", "off", raising=False)
    agent = RoverAgent(model="mock/mock", mode="agent")
    full = agent._build_system_prompt("list my installed games").lower()
    assert "never call the person 'master'" in full
    assert "unsolicited 'let me know" in full
    assert "libraryfolders.vdf" in full
    assert "never retry it unchanged" in full

    compact = agent._build_compact_system_prompt("list my installed games").lower()
    assert "give the result first" in compact
    assert "never call the user 'master'" in compact
    assert "never retry it unchanged" in compact


def test_no_access_claims_cover_direct_wording_and_files_on_your_pc():
    assert claims_no_access("I don't have direct access to your PC.") is True
    assert claims_no_access("I can't directly access your PC.") is True
    assert claims_no_access("I can't access files on your PC.") is True
    assert claims_no_access("I cannot check the games on your computer.") is True
    assert claims_no_access("I have access to your PC and checked the folder.") is False


def test_plan_detection_does_not_count_numbered_intentions_as_results():
    plan = "1. Check whether there are games in Steam\n2. Check the Epic folder"
    assert looks_like_plan_only(plan) is True
    result_with_steps = "I found 2 games.\n1. Steam: Apex Legends\n2. Epic: Rocket League"
    assert looks_like_plan_only(result_with_steps) is False


def test_results_nudge_corrects_a_refusal_even_when_the_person_asked_how():
    nudge = results_nudge(
        "I can't access your PC, but here is how: 1. Open Steam\n2. Open Library",
        "how do I check which games are installed on my pc?",
    )
    assert nudge and "full access" in nudge.lower()


def test_council_synthesizer_refusal_is_replaced_by_the_execution_results(monkeypatch):
    from core.counsel.council import CouncilSession

    session = CouncilSession(
        "list my installed games on this pc",
        model="mock/mock",
        difficulty=4,
        max_members=3,
        max_rounds=1,
        execute=False,
    )
    session.members = [SimpleNamespace(role="synthesizer", name="synth", persona="p")]
    session.step_results = [
        {"step": 1, "goal": "check Steam", "status": "done", "evidence": ['shell_execute: {"stdout": "Apex Legends"}']},
    ]
    monkeypatch.setattr(
        session,
        "_turn",
        lambda member, messages, user_text="": SimpleNamespace(
            content="I don't have direct access to your PC, so I cannot check your Steam folder."
        ),
    )
    session.synthesize()
    assert "direct access" not in session.final_answer
    assert "What I found" in session.final_answer
    assert "Apex Legends" in session.final_answer


def test_selected_profile_persona_reaches_the_compact_and_fast_prompts(monkeypatch):
    from core.agent import RoverAgent
    from core.config import config
    from core.fast_turn import small_system
    from core.profiles import PRESETS

    monkeypatch.setattr(config, "full_access", True, raising=False)
    monkeypatch.setattr(config, "prompt_compact_mode", "off", raising=False)
    monkeypatch.setattr(config, "profile", "fairy", raising=False)
    agent = RoverAgent(model="mock/mock", mode="agent")
    persona = " ".join(PRESETS["fairy"].split())[:480]
    compact = agent._build_compact_system_prompt("list my installed games")
    assert "Persona (fairy):" in compact
    assert persona[:60] in compact
    fast = small_system("Rishi", agent._profile_persona())
    assert persona[:60] in fast
    assert "You are FAIRY, the calm companion" not in fast
    # Without a profile the short prompt keeps its built-in identity.
    monkeypatch.setattr(config, "profile", "", raising=False)
    plain = RoverAgent(model="mock/mock", mode="agent")
    assert plain._profile_persona() == ""
    assert "You are FAIRY" in small_system("Rishi", plain._profile_persona())


def test_cursor_or_fast_loop_fast_turn_passes_persona(monkeypatch):
    from core.agent import RoverAgent
    from core.config import config
    from core import fast_turn

    monkeypatch.setattr(config, "fast_chat_enabled", True, raising=False)
    monkeypatch.setattr(config, "full_access", False, raising=False)
    monkeypatch.setattr(config, "profile", "fairy", raising=False)
    agent = RoverAgent(model="mock/mock", mode="agent")
    seen = {}

    def fake_stream(messages, tools=None, on_delta=None):
        seen["messages"] = messages
        return SimpleNamespace(content="Hello there.", tool_calls=None)

    monkeypatch.setattr(agent.llm, "stream_chat", fake_stream)
    monkeypatch.setattr(
        agent, "_finish_fast_turn", lambda user_message, text, resp, emit, started=None: {"content": text, "steps": []}
    )
    out = agent._chat_impl("say hello in one sentence", stream=True, on_event=lambda *a, **k: None)
    assert out.get("content") == "Hello there."
    assert "messages" in seen
    system = seen["messages"][0]["content"]
    assert "Fairy" in system or "fairy" in system.lower()
    assert "You are FAIRY, the calm companion" not in system

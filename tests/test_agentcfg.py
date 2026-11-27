import json
from pathlib import Path

import pytest

from ibid.config import Settings
from ibid.voice import agentcfg, brain
from tests.fakes import TEST_SECRETS

SPRITE = "https://ibid-abc.sprites.app/"


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    return Settings(data_dir=tmp_path)


def build(settings: Settings) -> dict:
    return agentcfg.build(settings, "voice_123", SPRITE, llm_secret_id="sec_llm")


def test_custom_llm_points_at_sprite_with_secret_reference(settings: Settings) -> None:
    cfg = build(settings)
    prompt = cfg["conversation_config"]["agent"]["prompt"]
    assert prompt["llm"] == agentcfg.CUSTOM_LLM
    assert prompt["custom_llm"] == {
        "url": "https://ibid-abc.sprites.app/llm/v1",
        "model_id": settings.models.brain,
        "api_key": {"secret_id": "sec_llm"},
        "api_type": "chat_completions",
    }
    dumped = json.dumps(cfg)
    assert TEST_SECRETS.llm not in dumped and TEST_SECRETS.init not in dumped
    assert cfg["conversation_config"]["tts"]["voice_id"] == "voice_123"


def test_prompt_carries_signed_call_marker_and_rules(settings: Settings) -> None:
    cfg = build(settings)
    text = cfg["conversation_config"]["agent"]["prompt"]["prompt"]
    assert "[[ibid_call={{ibid_call}}]]" in text
    assert "narrator_id" not in json.dumps(cfg)
    lowered = text.lower()
    for rule in ("one question at a time", "slowly", "never correct", "footnote", "source", "end_call", "tired"):
        assert rule in lowered, rule
    token = "7.1790000000.0123456789abcdef0123456789abcdef"
    rendered = text.replace("{{ibid_call}}", token)
    assert brain.parse_markers([{"role": "system", "content": rendered}]) == brain.Markers(token)
    rendered_default = text.replace("{{ibid_call}}", agentcfg.PLACEHOLDERS["ibid_call"])
    assert brain.parse_markers([{"role": "system", "content": rendered_default}]).token in (None, "none")


def test_first_message_is_the_opening_variable(settings: Settings) -> None:
    cfg = build(settings)
    agent = cfg["conversation_config"]["agent"]
    assert agent["first_message"] == "{{opening}}"
    assert agent["dynamic_variables"] == {"dynamic_variable_placeholders": agentcfg.PLACEHOLDERS}
    assert set(agentcfg.PLACEHOLDERS) == {
        "ibid_call", "narrator_name", "family_name", "verify_name", "last_topic", "opening",
    }
    assert agentcfg.PLACEHOLDERS["opening"] == agentcfg.GUEST_FIRST_MESSAGE
    assert agentcfg.PLACEHOLDERS["verify_name"] == "0"
    assert "Thanksgiving" in agentcfg.GUEST_FIRST_MESSAGE and "{{" not in agentcfg.GUEST_FIRST_MESSAGE


def test_openings_per_kind_of_call() -> None:
    assert agentcfg.opening("narrator", "Walt", "Halloran") == (
        "Hi Walt, it's Ibid. This call is recorded for your family's book. "
        "I'd love to hear a few more of your stories today. Is now a good time?"
    )
    assert agentcfg.opening("verify", "Walt", "Halloran") == (
        "Hi, is this Walt? This is Ibid, calling for the Halloran family. The call is recorded for the family's book."
    )
    assert agentcfg.opening("verify", "Walt", "") == (
        "Hi, is this Walt? This is Ibid, calling for your family. The call is recorded for the family's book."
    )
    assert "Halloran family" in agentcfg.opening("household", "Halloran household", "Halloran")
    assert agentcfg.opening("guest", "there", "") == agentcfg.GUEST_FIRST_MESSAGE
    assert "{" not in agentcfg.opening("narrator", "Wa{{ibid_call}}lt", "Hal}}loran")


def test_prompt_tells_agent_to_stop_when_the_wrong_person_answers(settings: Settings) -> None:
    text = build(settings)["conversation_config"]["agent"]["prompt"]["prompt"]
    assert "{{verify_name}}" in text
    assert "{{narrator_name}}" not in text and "{{family_name}}" not in text
    lowered = text.lower()
    assert "not the person" in lowered and "end_call" in lowered


def test_end_call_tool_and_patient_turn_timeout(settings: Settings) -> None:
    cfg = build(settings)
    tools = cfg["conversation_config"]["agent"]["prompt"]["built_in_tools"]
    assert tools["end_call"]["name"] == "end_call"
    assert tools["end_call"]["params"] == {"system_tool_type": "end_call"}
    turn = cfg["conversation_config"]["turn"]
    assert turn["turn_timeout"] >= 15
    assert turn["silence_end_call_timeout"] > turn["turn_timeout"]


@pytest.mark.parametrize("url", ["", "http://ibid.sprites.app", "ftp://x", "https://"])
def test_build_requires_an_https_sprite_url(settings: Settings, url: str) -> None:
    with pytest.raises(ValueError):
        agentcfg.build(settings, "voice_123", url, llm_secret_id="sec_llm")


def test_build_requires_a_secret_reference(settings: Settings) -> None:
    with pytest.raises(ValueError):
        agentcfg.build(settings, "voice_123", SPRITE, llm_secret_id="")


def test_every_opening_says_the_call_is_recorded() -> None:
    guest = agentcfg.GUEST_FIRST_MESSAGE.lower()
    assert "recorded" in guest and "public" in guest and "book" in guest
    for kind, family in (("narrator", "Halloran"), ("verify", "Halloran"), ("household", "Halloran")):
        text = agentcfg.opening(kind, "Walt", family)
        assert "recorded" in text and "book" in text, kind
        assert len(text) <= 200, kind
    assert agentcfg.opening("verify", "Walt", "Halloran").startswith("Hi, is this Walt? ")


def test_agent_requires_a_signed_session(settings: Settings) -> None:
    cfg = build(settings)
    assert cfg["platform_settings"]["auth"]["enable_auth"] is True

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


def test_first_messages_and_guest_override(settings: Settings) -> None:
    cfg = build(settings)
    agent = cfg["conversation_config"]["agent"]
    assert agent["first_message"].startswith("Hi {{narrator_name}}, it's Ibid")
    assert agent["dynamic_variables"] == {"dynamic_variable_placeholders": agentcfg.PLACEHOLDERS}
    assert set(agentcfg.PLACEHOLDERS) == {"ibid_call", "narrator_name"}
    assert cfg["platform_settings"]["overrides"]["conversation_config_override"]["agent"]["first_message"] is True
    guest = agentcfg.guest_override()
    assert guest == {"agent": {"first_message": agentcfg.GUEST_FIRST_MESSAGE}}
    assert "Thanksgiving" in agentcfg.GUEST_FIRST_MESSAGE and "{{" not in agentcfg.GUEST_FIRST_MESSAGE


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

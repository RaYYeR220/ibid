from ibid.models import Narrator
from ibid.pipeline import segment
from ibid.providers.elevenlabs import Turn
from tests.fakes import FakeOllama

NARRATOR = Narrator(id=1, family_id=1, name="Rosa")
LONG = " ".join(["word"] * 30)


def transcript() -> list[Turn]:
    return [
        Turn("agent", "Tell me about the farm.", 1.0),
        Turn("user", LONG, 5.0),
        Turn("agent", "How lovely, thanks for calling.", 40.0),
    ]


async def test_segment_drops_short_units_and_labels_roles() -> None:
    ollama = FakeOllama(
        [
            [
                {"title": "The farm", "text": LONG, "start_s": 5.0, "end_s": 39.0},
                {"title": "Thanks", "text": "How lovely, thanks for calling.", "start_s": 40.0, "end_s": 41.0},
            ]
        ]
    )
    units = await segment.split(ollama, "m", transcript(), NARRATOR)
    assert [u.title for u in units] == ["The farm"]
    assert units[0].start_s == 5.0
    prompt = ollama.calls[0]["messages"][-1]["content"]
    assert "INTERVIEWER: Tell me about the farm." in prompt
    assert "NARRATOR (Rosa)" in prompt


async def test_segment_no_narrator_speech_makes_no_call() -> None:
    ollama = FakeOllama()
    assert await segment.split(ollama, "m", [Turn("agent", "Hello?", 0.0)], NARRATOR) == []
    assert ollama.calls == []


async def test_segment_unit_text_rebuilt_from_narrator_turns() -> None:
    ollama = FakeOllama(
        [[{"title": "The farm", "text": "INVENTED interviewer words " + LONG, "start_s": 0.0, "end_s": 45.0}]]
    )
    units = await segment.split(ollama, "m", transcript(), NARRATOR)
    assert units[0].title == "The farm"
    assert units[0].text == LONG


async def test_segment_range_without_narrator_turn_drops_unit() -> None:
    ollama = FakeOllama([[{"title": "Ghost", "text": LONG, "start_s": 100.0, "end_s": 120.0}]])
    assert await segment.split(ollama, "m", transcript(), NARRATOR) == []

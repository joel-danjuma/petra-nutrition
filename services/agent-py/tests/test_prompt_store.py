"""Versioned prompt files: identity, pins and strict rendering."""

from pathlib import Path

import pytest

from petra_agent.prompt_store import PROMPTS, PromptError, PromptStore, parse_prompt


def write(root: Path, name: str, version: int, front: str, body: str = "Hi {{who}}.") -> None:
    folder = root / name
    folder.mkdir(parents=True, exist_ok=True)
    (folder / f"v{version}.md").write_text(f"---\n{front}\n---\n{body}\n")


def test_the_packaged_chat_prompt_is_pinned_and_says_who_it_is() -> None:
    prompt = PROMPTS.pinned("chat_system")

    assert (prompt.id, prompt.version) == ("chat_system", 2)
    assert prompt.placeholders == {
        "pantry",
        "diets",
        "health_goals",
        "allergies",
        "profile_note",
        "briefing",
    }
    assert prompt.description


def test_a_new_version_changes_nothing_until_its_pin_moves(tmp_path: Path) -> None:
    write(tmp_path, "greet", 1, "id: greet\nversion: 1")
    write(tmp_path, "greet", 2, "id: greet\nversion: 2", "Hello {{who}}!")

    store = PromptStore(tmp_path, {"greet": 1})

    assert store.versions("greet") == [1, 2]
    assert store.pinned("greet").render(who="Ada") == "Hi Ada.\n"
    assert PromptStore(tmp_path, {"greet": 2}).pinned("greet").render(who="Ada") == "Hello Ada!\n"


@pytest.mark.parametrize(
    ("front", "message"),
    [
        ("id: other\nversion: 1", "does not match its folder"),
        ("id: greet\nversion: 2", "does not match its file name"),
        ("id: greet", "does not match its file name"),
        ("id greet\nversion: 1", "is not 'key: value'"),
    ],
)
def test_front_matter_must_agree_with_the_path(tmp_path: Path, front: str, message: str) -> None:
    write(tmp_path, "greet", 1, front)

    with pytest.raises(PromptError, match=message):
        PromptStore(tmp_path, {})


def test_a_file_without_front_matter_is_refused() -> None:
    with pytest.raises(PromptError, match="no front matter"):
        parse_prompt("Just text.", name="greet", version=1, where="x")
    with pytest.raises(PromptError, match="not closed"):
        parse_prompt("---\nid: greet\n", name="greet", version=1, where="x")


def test_a_pin_to_a_missing_version_fails_at_load(tmp_path: Path) -> None:
    write(tmp_path, "greet", 1, "id: greet\nversion: 1")

    with pytest.raises(PromptError, match="pins greet v3"):
        PromptStore(tmp_path, {"greet": 3})
    with pytest.raises(PromptError, match="no pin"):
        PromptStore(tmp_path, {}).pinned("greet")


def test_rendering_is_strict_both_ways(tmp_path: Path) -> None:
    write(tmp_path, "greet", 1, "id: greet\nversion: 1")
    prompt = PromptStore(tmp_path, {"greet": 1}).pinned("greet")

    with pytest.raises(PromptError, match=r"missing \['who'\]"):
        prompt.render()
    with pytest.raises(PromptError, match=r"unused \['whom'\]"):
        prompt.render(who="Ada", whom="Bob")

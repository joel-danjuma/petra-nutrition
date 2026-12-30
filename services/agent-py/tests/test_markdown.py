"""strip_markdown, stream_safe_prefix and SafeStreamer.

The first group is services/agent/tests/stream-safe-prefix.test.ts, case for
case. The properties after it generalise its last test: at no point in a
reply's arrival may a reader see markdown or a recipe marker, and nothing
shown is ever taken back.
"""

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from petra_agent.chat.markdown import SafeStreamer, stream_safe_prefix, strip_markdown
from petra_agent.chat.nodes import clean_reply

# ---------------------------------------------------------------- ported from TypeScript


def test_withholds_an_unclosed_emphasis_run() -> None:
    assert stream_safe_prefix("A fresh **Shopska") == "A fresh "


def test_releases_the_text_once_the_pair_closes() -> None:
    assert stream_safe_prefix("A fresh **Shopska Salad**") == "A fresh **Shopska Salad**"


def test_never_reveals_a_partial_recipe_marker() -> None:
    assert stream_safe_prefix("Try this. [recipe:3076f97b") == "Try this. "


def test_removes_a_closed_marker_rather_than_showing_it() -> None:
    assert stream_safe_prefix("Try this. [recipe:3076f97b]") == "Try this. "


def test_leaves_ordinary_prose_entirely_alone() -> None:
    plain = "Shakshuka with feta keeps well and reheats without drying out."

    assert stream_safe_prefix(plain) == plain


def test_holds_back_only_the_open_construct_not_everything_after_it() -> None:
    assert stream_safe_prefix("First sentence. Then *ital") == "First sentence. Then "


def test_emits_no_markdown_at_any_prefix_length_of_a_marked_up_reply() -> None:
    full = "Try the **Shopska Salad** — it is *quick*. [recipe:abc123]"

    for i in range(len(full) + 1):
        visible = strip_markdown(stream_safe_prefix(full[:i]))
        assert "*" not in visible
        assert "[recipe:" not in visible


# ---------------------------------------------------------------- the spec's details


def test_pairing_is_by_run_length_not_by_count() -> None:
    # "**bold*" has two runs, an even count, and is still open.
    assert stream_safe_prefix("A **bold*") == "A "


def test_stars_inside_code_never_pair_with_stars_outside() -> None:
    assert stream_safe_prefix("`*`*") == "`*`"
    assert strip_markdown(stream_safe_prefix("`*`*")) == "*"


def test_known_limit_a_bullet_can_flash_a_star_until_the_list_closes() -> None:
    # "* one\n*" pairs the two stars as emphasis, then the bullet rule removes
    # only the first, so the reader briefly sees "one\n*". The next line's
    # bullet clears it, and `done` is authoritative either way.
    assert strip_markdown(stream_safe_prefix("* one\n*")) == "one\n*"
    assert strip_markdown(stream_safe_prefix("* one\n* two")) == "one\ntwo"


def test_a_lone_delimiter_in_prose_holds_back_the_rest() -> None:
    # Section 8.2's stated effect: released only when the reply ends.
    assert stream_safe_prefix("Serves 2 * 3 people") == "Serves 2 "
    assert stream_safe_prefix("use snake_case names") == "use snake"


@pytest.mark.parametrize(
    ("raw", "clean"),
    [
        ("**Bold** and *ital* and ***both***", "Bold and ital and both"),
        ("Use `ghee`. ```\ncode\n```", "Use ghee. code"),
        ("``Try ``ghee", "Try ghee"),
        ("# Heading\n> quote", "Heading\nquote"),
        ("[Shopska](https://x.y) salad", "Shopska salad"),
        ("- one\n* two\n1. three", "one\ntwo\nthree"),
        ("keep snake_case and _ital_ here", "keep snake_case and ital here"),
        ("a\n\n\n\nb\n---", "a\n\nb"),
    ],
)
def test_strip_markdown(raw: str, clean: str) -> None:
    assert strip_markdown(raw) == clean


# ---------------------------------------------------------------- the streamer


def stream_all(deltas: list[str]) -> tuple[list[str], str]:
    """Each chunk a reader would see, and the final content ``done`` would carry."""
    streamer = SafeStreamer()
    shown = [s for d in deltas if (s := streamer.feed(d))]
    content = clean_reply("".join(deltas))
    if rest := streamer.finish(content):
        shown.append(rest)
    return shown, content


def test_the_streamer_releases_text_as_it_closes() -> None:
    shown, content = stream_all(["Try the **Shop", "ska Salad**", " now. [recipe:", "abc123]"])

    assert shown == ["Try the", " Shopska Salad", " now."]
    assert "".join(shown) == content == "Try the Shopska Salad now."


# Pieces that make markdown and markers, alone or split across deltas.
PIECES = [
    "Try ",
    "the ",
    "**",
    "*",
    "_",
    "`",
    "[recipe:",
    "abc123",
    "]",
    "[",
    "salad",
    " ",
    "\n",
    "#",
]


def _visible_prefixes(raw: str) -> list[str]:
    return [strip_markdown(stream_safe_prefix(raw[:i])) for i in range(len(raw) + 1)]


# No deadline: a correctness property, and a cold or busy run can be slow.
@settings(max_examples=500, deadline=None)
@given(st.lists(st.sampled_from(PIECES), max_size=30))
def test_no_prefix_ever_shows_a_marker_or_a_code_tick(pieces: list[str]) -> None:
    for visible in _visible_prefixes("".join(pieces)):
        assert "[recipe:" not in visible.lower()
        assert "`" not in visible


@settings(max_examples=500, deadline=None)
@given(st.lists(st.sampled_from([p for p in PIECES if p != "`"]), max_size=30))
def test_no_prefix_ever_shows_unbalanced_emphasis(pieces: list[str]) -> None:
    # Without code spans: inside one, "**" is literal content and rightly shown.
    for visible in _visible_prefixes("".join(pieces)):
        assert visible.count("**") % 2 == 0


@given(raw=st.lists(st.sampled_from(PIECES), max_size=30).map("".join), data=st.data())
def test_readers_see_only_sanitised_prefixes_and_end_with_the_reply(
    raw: str, data: st.DataObject
) -> None:
    cuts = sorted(data.draw(st.sets(st.integers(0, len(raw)), max_size=8)))
    bounds = [0, *cuts, len(raw)]
    deltas = [raw[a:b] for a, b in zip(bounds, bounds[1:], strict=False)]
    streamer = SafeStreamer()
    assembled = ""

    for i, delta in enumerate(deltas):
        assembled += streamer.feed(delta)
        received = "".join(deltas[: i + 1])
        # What the reader has is the sanitised view of some prefix of the reply.
        assert any(
            assembled == strip_markdown(stream_safe_prefix(received[:k]))
            for k in range(len(received) + 1)
        )

    content = clean_reply(raw)
    before_finish = assembled
    assembled += streamer.finish(content)
    # When nothing shown was rewritten by the final parse, the reader ends with
    # exactly the reply; otherwise `done` corrects them (section 8.1).
    if content.startswith(before_finish):
        assert assembled == content
    assert "[recipe:" not in assembled.lower()

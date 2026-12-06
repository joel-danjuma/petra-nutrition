"""Markdown out of replies, whole and mid-stream: docs/agent-spec.md sections 8.2 and 8.3.

A port of services/agent/src/llm/strip-markdown.ts, pattern for pattern. The
app renders no markdown, so a stray ``**dish**`` would reach the chat bubble as
literal asterisks; the prompt forbids markdown and this removes what slips
through.

Streaming is the hard part: shown raw, ``**Shopska Salad**`` arrives over three
chunks and the reader watches asterisks appear and never leave, and a
``[recipe:<id>]`` marker shows before its bracket closes. ``SafeStreamer``
releases only text that ``stream_safe_prefix`` says is closed, after
``strip_markdown``, and never takes back what it has sent.

Known limit, shared with the TypeScript: "* one\n*" pairs its two stars as
emphasis, and the bullet rule then removes only one, so a star shows until
the next list item arrives. ``done`` carries the clean text either way.
"""

import re

_RULES: tuple[tuple[re.Pattern[str], str], ...] = (
    # Fenced and inline code: keep the contents, drop the ticks.
    (re.compile(r"```[a-z]*\n?([\s\S]*?)```", re.IGNORECASE), r"\1"),
    # Any run of backticks closed by the same run: ``x`` as well as `x`. The
    # TypeScript matched single ticks only, so double-tick spans kept theirs.
    (re.compile(r"(`+)([^`]+?)\1"), r"\2"),
    # Emphasis, longest delimiter first so ** is consumed before *.
    (re.compile(r"\*\*\*([^*]+)\*\*\*"), r"\1"),
    (re.compile(r"\*\*([^*]+)\*\*"), r"\1"),
    (re.compile(r"\*([^*\n]+)\*"), r"\1"),
    (re.compile(r"__([^_]+)__"), r"\1"),
    # Underscore italics only at word boundaries, so snake_case survives.
    (re.compile(r"(^|\s)_([^_\n]+)_(?=\s|$|[.,;:!?])"), r"\1\2"),
    # Headings and blockquotes.
    (re.compile(r"^\s{0,3}#{1,6}\s+", re.MULTILINE), ""),
    (re.compile(r"^\s{0,3}>\s?", re.MULTILINE), ""),
    # Links: keep the label, drop the target.
    (re.compile(r"\[([^\]]+)\]\((?:[^)]*)\)"), r"\1"),
    # Bullets and numbered lists become sentences rather than stray glyphs.
    (re.compile(r"^\s*[-*+]\s+", re.MULTILINE), ""),
    (re.compile(r"^\s*\d+[.)]\s+", re.MULTILINE), ""),
    # Horizontal rules.
    (re.compile(r"^\s*([-*_]\s?){3,}$", re.MULTILINE), ""),
    # Collapse the blank lines those removals leave behind.
    (re.compile(r"\n{3,}"), "\n\n"),
)


def strip_markdown(text: str) -> str:
    """Remove markdown from a reply (section 8.3), then trim."""
    for pattern, replacement in _RULES:
        text = pattern.sub(replacement, text)
    return text.strip()


_MARKER = re.compile(r"\[recipe:[^\]]*\]", re.IGNORECASE)
_CODE_SPAN = re.compile(r"(`+)([^`]+?)\1")
_DELIMITERS = ("*", "_", "`")


def stream_safe_prefix(raw: str) -> str:
    """How much of a partly received reply is safe to show (section 8.2).

    Completed ``[recipe:…]`` markers are removed; everything from the first
    construct still open (an unclosed bracket, or an emphasis or code run with
    no partner of the same length) is withheld until it closes.

    Two deliberate differences from the TypeScript, both found by property
    tests: it withholds from the earliest unclosed bracket, not only the last
    (``[recipe:x [recipe:`` showed its first marker), and it re-checks what it
    keeps until nothing in it is open (in ``**_**`` the lone ``_`` cut between
    a matched ``**`` pair and showed the first half).
    """
    text = _MARKER.sub("", raw)
    while (cut := _first_open(text)) < len(text):
        text = text[:cut]
    return text


def _first_open(text: str) -> int:
    """Where the earliest construct that is still open starts; ``len(text)`` if none."""
    cut = len(text)

    # Every "[" after the last "]" is unclosed.
    first_open = text.find("[", text.rfind("]") + 1)
    if first_open != -1:
        cut = min(cut, first_open)

    # Inside a closed code span, * and _ are literal: "`*`*" must not pair its
    # two stars. Spans are blanked to the same length so indices still hold.
    masked = _CODE_SPAN.sub(lambda m: " " * len(m.group(0)), text)

    # Pairing runs by length, not counting them: while "**bold**" arrives it
    # passes through "**bold*", two runs and an even count, still open.
    for delimiter in _DELIMITERS:
        scanned = text if delimiter == "`" else masked
        stack: list[tuple[int, int]] = []
        for run in re.finditer(re.escape(delimiter) + "+", scanned):
            entry = (run.start(), len(run.group()))
            if stack and stack[-1][1] == entry[1]:
                stack.pop()
            else:
                stack.append(entry)
        if stack:
            cut = min(cut, stack[0][0])
    return cut


class SafeStreamer:
    """Turns raw deltas into chunks a reader may see, as respond.ts does (section 8.1).

    ``feed`` returns the new visible text, if any. Text already sent is never
    revised: when sanitising would change it, nothing more is sent until
    ``finish``, and the final ``done`` content is authoritative.
    """

    def __init__(self) -> None:
        self._raw = ""
        self.emitted = ""

    def feed(self, delta: str) -> str:
        self._raw += delta
        safe = strip_markdown(stream_safe_prefix(self._raw))
        if len(safe) > len(self.emitted) and safe.startswith(self.emitted):
            fresh, self.emitted = safe[len(self.emitted) :], safe
            return fresh
        return ""

    def finish(self, content: str) -> str:
        """What is left to send once the whole reply is parsed into ``content``."""
        if content.startswith(self.emitted) and len(content) > len(self.emitted):
            rest, self.emitted = content[len(self.emitted) :], content
            return rest
        return ""

"""The reply's prose, checked for food this cook must not eat before they see it.

The recipes on the cards are checked in full (matching.py, compose.py). The
sentences around them come straight from a model, and so does every answer to
an ordinary question, so they are checked here: a reply may name a blocked
food only to rule it out ("I left out the prawns", "instead of peanuts").

Word matching cannot follow every sentence. It leans towards refusing, and a
refusal costs one more model call, never an unchecked reply.
"""

import re

from petra_agent.chat.markdown import SafeStreamer
from petra_agent.food_terms import (
    ALLERGEN_TERMS,
    Restrictions,
    family_words,
    mentions,
    singular,
    term_spellings,
)

# Before the food, with up to three words between. None of them may be one that
# turns the sense round ("swap the chicken for prawns") or makes the phrase
# about cooking it ("avoid overcooking the pasta").
_TURN = r"(?:for|with|use|try|add|to|in|by|but|then|have|choose|go|\w+ing)"
_BEFORE = re.compile(
    r"\bno (?:added |more )?$"
    r"|\b(?:without|avoid\w*|skip\w*|instead of|rather than|in place of|replac\w+|swap\w*"
    r"|substitut\w+|omit\w*|exclud\w+|free (?:of|from)|leav\w+ out|left out|leav\w+ off|left off"
    r"|allerg\w+ to|allergy to|intoleran\w+ to|can't (?:have|eat)|cannot (?:have|eat)"
    r"|don't (?:have|eat)|doesn't (?:contain|use|need|have)|not (?:use|include|contain))"
    rf"(?:\s+(?!{_TURN}\b)[\w'-]+){{0,3}}\s+$",
    re.IGNORECASE,
)
# After it, in the same sentence.
_AFTER = re.compile(
    r"^(?:[- ]free\b|\s+(?:allerg|intoleran|sensitiv)\w*"
    r"|[^.!?\n]{0,60}\b(?:left (?:it|them|that|those) out|leave (?:it|them|that|those) out"
    r"|off the (?:menu|table|list)|(?:isn't|aren't|not) safe"
    r"|(?:isn't|aren't) (?:suitable|an option)"
    r"|contains? (?:gluten|dairy|nuts|egg|soy|fish|shellfish|sesame)))",
    re.IGNORECASE,
)
_SENTENCE_END = re.compile(r"[.!?](?=\s)|\n")


def suggests(text: str, restrictions: Restrictions, licensed: frozenset[str]) -> str | None:
    """The first blocked food ``text`` offers rather than rules out, or None."""
    for hit in restrictions.found(text):
        if hit.group(1).lower() in licensed:
            continue
        if _BEFORE.search(text[: hit.start()]) or _AFTER.search(text[hit.end() :]):
            continue
        return hit.group(1).lower()
    return None


def asked_about(message: str, restrictions: Restrictions) -> frozenset[str]:
    """Blocked foods the cook named themself, which an answer to their question may name back.

    For questions only ("how long do prawns keep?"). A recipe request gets no
    such allowance.
    """
    named = {singular(m[0].lower()) for m in mentions(message, restrictions.blocked)}
    # "Prawns, like all shellfish": the name of the allergen they belong to.
    kinds = {kind for kind, foods in ALLERGEN_TERMS.items() if named & set(foods)}
    return frozenset(term_spellings(family_words(named) | kinds))


class GuardedStreamer:
    """``SafeStreamer`` a sentence at a time: one that offers blocked food is never sent.

    Once one is met nothing more is sent; ``done`` carries the corrected
    reply, and it replaces what was streamed. With nothing blocked, words go
    out as they arrive.
    """

    def __init__(self, restrictions: Restrictions, licensed: frozenset[str]) -> None:
        self._inner = SafeStreamer()
        self._restrictions = restrictions
        self._licensed = licensed
        self._text = ""
        self._sent = 0
        self._stopped = False

    def feed(self, delta: str) -> str:
        self._text += self._inner.feed(delta)
        if not self._restrictions.blocked:
            return self._send(len(self._text))
        ends = [m.end() for m in _SENTENCE_END.finditer(self._text, self._sent)]
        return self._send(ends[-1]) if ends else ""

    def _send(self, upto: int) -> str:
        if self._stopped:
            return ""
        fresh = self._text[self._sent : upto]
        # The whole text so far, so a sentence is read with what precedes it.
        if suggests(self._text[:upto], self._restrictions, self._licensed) is not None:
            self._stopped = True
            return ""
        self._sent = upto
        return fresh

    def finish(self, content: str) -> str:
        """The rest of a finished reply, if it is safe and continues what was sent."""
        sent = self._text[: self._sent]
        if self._stopped or not content.startswith(sent):
            return ""
        if suggests(content, self._restrictions, self._licensed) is not None:
            return ""
        return content[len(sent) :]

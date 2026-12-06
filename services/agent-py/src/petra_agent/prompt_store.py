"""Prompts as versioned files: ``prompts/<name>/v<N>.md``, each with front matter.

    ---
    id: chat_system
    version: 1
    description: what the prompt is for
    ---
    The prompt text, with {{placeholders}} for the values a caller supplies.

The front matter must agree with the path (``id`` is the folder, ``version``
the number in the file name), so a copied file cannot silently claim another
prompt's identity, and that identity is what every response logs. Which
version a caller gets is pinned in config/prompts.toml, so adding a new
version changes nothing until its pin moves.

Rendering is strict both ways: a placeholder with no value raises, and so
does a value with no placeholder, because either means the code and the
prompt file have drifted apart.
"""

import re
import tomllib
from dataclasses import dataclass
from importlib import resources
from importlib.resources.abc import Traversable
from pathlib import Path

_FILE = re.compile(r"^v(\d+)\.md$")
_PLACEHOLDER = re.compile(r"\{\{\s*([a-z_]+)\s*\}\}")


class PromptError(ValueError):
    """A prompt file, pin or render that does not hold together. The message names the file."""


@dataclass(frozen=True, slots=True)
class Prompt:
    id: str
    version: int
    description: str
    text: str

    @property
    def placeholders(self) -> frozenset[str]:
        return frozenset(_PLACEHOLDER.findall(self.text))

    def render(self, **values: str) -> str:
        missing = self.placeholders - set(values)
        unused = set(values) - self.placeholders
        if missing or unused:
            raise PromptError(
                f"{self.id} v{self.version}: missing {sorted(missing)}, unused {sorted(unused)}"
            )
        return _PLACEHOLDER.sub(lambda m: values[m.group(1)], self.text)


def parse_prompt(source: str, *, name: str, version: int, where: str) -> Prompt:
    lines = source.splitlines()
    if not lines or lines[0].strip() != "---":
        raise PromptError(f"{where}: no front matter")
    try:
        close = lines.index("---", 1)
    except ValueError as error:
        raise PromptError(f"{where}: front matter is not closed") from error
    fields: dict[str, str] = {}
    for line in lines[1:close]:
        key, sep, value = line.partition(":")
        if not sep:
            raise PromptError(f"{where}: front matter line {line!r} is not 'key: value'")
        fields[key.strip()] = value.strip()
    if fields.get("id") != name:
        raise PromptError(f"{where}: id {fields.get('id')!r} does not match its folder {name!r}")
    if fields.get("version") != str(version):
        raise PromptError(
            f"{where}: version {fields.get('version')!r} does not match its file name v{version}"
        )
    text = "\n".join(lines[close + 1 :]).strip() + "\n"
    return Prompt(name, version, fields.get("description", ""), text)


class PromptStore:
    def __init__(self, root: Traversable | Path, pins: dict[str, int]) -> None:
        self._prompts: dict[tuple[str, int], Prompt] = {}
        for folder in root.iterdir():
            if not folder.is_dir() or folder.name.startswith(("_", ".")):
                continue
            for file in folder.iterdir():
                match = _FILE.match(file.name)
                if match is None:
                    continue
                version = int(match.group(1))
                where = f"prompts/{folder.name}/{file.name}"
                prompt = parse_prompt(
                    file.read_text(), name=folder.name, version=version, where=where
                )
                self._prompts[(prompt.id, prompt.version)] = prompt
        for name, version in pins.items():
            if (name, version) not in self._prompts:
                raise PromptError(
                    f"config/prompts.toml pins {name} v{version}, which does not exist"
                )
        self._pins = dict(pins)

    def get(self, name: str, version: int) -> Prompt:
        try:
            return self._prompts[(name, version)]
        except KeyError as error:
            raise PromptError(f"no prompt {name} v{version}") from error

    def pinned(self, name: str) -> Prompt:
        if name not in self._pins:
            raise PromptError(f"{name} has no pin in config/prompts.toml")
        return self.get(name, self._pins[name])

    def versions(self, name: str) -> list[int]:
        return sorted(v for n, v in self._prompts if n == name)


def packaged_store() -> PromptStore:
    package = resources.files("petra_agent")
    pins = tomllib.loads((package / "config" / "prompts.toml").read_text())
    if not all(isinstance(v, int) for v in pins.values()):
        raise PromptError("config/prompts.toml: every pin must be an integer version")
    return PromptStore(package / "prompts", pins)


PROMPTS = packaged_store()

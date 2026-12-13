"""The hotel knowledge base: markdown files split into sections the agent can look up.

Each `## Heading` in a property's kb/*.md files is one section. Its first line must be
`Covers: ...`, a short list of the questions it answers. The agent's system prompt gets a
table of contents built from those lines (ids and topics, no facts), and the lookup tool
returns whole sections by id. So every factual answer about the hotel traces back to the
sections the agent fetched during the call.

At this size (a few dozen curated sections) letting the model pick from a table of contents
is more predictable than fuzzy search. A property with a much larger knowledge base would
swap `lookup` for keyword or embedding search behind the same tool.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class Section:
    id: str
    title: str
    covers: str  # what questions this section answers; goes into the table of contents
    text: str  # the facts
    source: str  # file it came from, for logs


class KnowledgeBaseError(ValueError):
    """Raised at startup for a malformed knowledge base, so it fails before a call, not during one."""


class KnowledgeBase:
    def __init__(self, sections: list[Section]) -> None:
        self._sections = {section.id: section for section in sections}
        if len(self._sections) != len(sections):
            duplicates = sorted({s.id for s in sections if sum(t.id == s.id for t in sections) > 1})
            raise KnowledgeBaseError(f"duplicate section ids: {duplicates}")

    @classmethod
    def load(cls, directory: str | Path) -> KnowledgeBase:
        files = sorted(Path(directory).glob("*.md"))
        if not files:
            raise KnowledgeBaseError(f"no knowledge base files in {directory}")
        return cls([section for path in files for section in _parse(path)])

    @property
    def ids(self) -> list[str]:
        return list(self._sections)

    def table_of_contents(self) -> str:
        """One line per section, for the system prompt: what can be looked up, not the answers."""
        return "\n".join(f"- {s.id}: {s.covers}" for s in self._sections.values())

    def lookup(self, section_ids: list[str]) -> list[Section]:
        unknown = [section_id for section_id in section_ids if section_id not in self._sections]
        if unknown:
            raise KeyError(f"unknown section ids: {unknown}")
        return [self._sections[section_id] for section_id in dict.fromkeys(section_ids)]

    def full_text(self) -> str:
        return "\n\n".join(f"## {s.title}\n{s.text}" for s in self._sections.values())


def _parse(path: Path) -> list[Section]:
    sections: list[Section] = []
    title: str | None = None
    lines: list[str] = []

    def flush() -> None:
        if title is None:
            return
        body = "\n".join(lines).strip()
        first, _, rest = body.partition("\n")
        if not first.startswith("Covers:"):
            raise KnowledgeBaseError(f"{path.name}: section '{title}' must start with a 'Covers:' line")
        if not rest.strip():
            raise KnowledgeBaseError(f"{path.name}: section '{title}' has no content")
        sections.append(
            Section(
                id=_slug(title),
                title=title,
                covers=first.removeprefix("Covers:").strip(),
                text=rest.strip(),
                source=path.name,
            )
        )

    for line in path.read_text().splitlines():
        if line.startswith("## "):
            flush()
            title, lines = line[3:].strip(), []
        elif not line.startswith("# "):  # the file's own title line is not part of any section
            lines.append(line)
    flush()
    return sections


def _slug(title: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")

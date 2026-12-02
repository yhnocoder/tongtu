from __future__ import annotations

import json
import re
from bisect import bisect_right
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from .artifacts.mask import (
    BlockCategory,
    BlockRecord,
    CaptionKind,
    CaptionRecord,
    DecisionSource,
    EnvironmentClass,
    EnvironmentDecisionRecord,
)
from .validation import (
    BLANK_LINE_RE,
    BLOCK_ID_PREFIX,
    CAPTION_ID_PREFIX,
    ENVIRONMENT_NAME_RE,
    SENTINEL_CLOSE,
    SENTINEL_OPEN,
    TOKEN_RE,
    read_control_sequence,
)

ENVIRONMENTS_TABLE_PATH = Path(__file__).resolve().parent / "data" / "environments.json"

DOCUMENT_ENVIRONMENT = "document"

ABSTRACT_ENVIRONMENT = "abstract"

ABSTRACT_COMMANDS: frozenset[str] = frozenset({"abstract"})

DEFINITION_COMMANDS: frozenset[str] = frozenset(
    {
        "def",
        "gdef",
        "edef",
        "xdef",
        "let",
        "newcommand",
        "renewcommand",
        "providecommand",
        "DeclareRobustCommand",
    }
)

METADATA_COMMANDS: frozenset[str] = frozenset({"title", "author", "date", "affiliation", "email"})

INLINE_CROP_COMMAND = "im"

INLINE_CROP_ARGUMENTS = 3

INLINE_CROP_RE = re.compile(r"(?<!\\)\\" + INLINE_CROP_COMMAND + r"(?![A-Za-z@])")

CAPTION_COMMAND = "caption"
CAPTION_OF_COMMAND = "captionof"

DECLARATION_COMMANDS: dict[str, str] = {
    "newtheorem": "newtheorem",
    "newenvironment": "newenvironment",
    "renewenvironment": "newenvironment",
}

TOP_LEVEL_SPECIAL_RE = re.compile(r"[\\%$]")

BODY_SPECIAL_RE = re.compile(r"[\\%]")

WHITESPACE_RUN_RE = re.compile(r"\s+")

COMMENT_TAIL_RE = re.compile(r"(?<!\\)%[^\n]*\n?")

PARAGRAPH_JOINER = " \\par "

DIFFERENCE_CONTEXT_CHARS = 60


class MaskError(Exception):
    pass


@dataclass(frozen=True)
class TableEntry:
    classification: EnvironmentClass
    category: BlockCategory | None


@dataclass(frozen=True)
class MaskOutcome:
    masked: str
    blocks: tuple[BlockRecord, ...]
    captions: tuple[CaptionRecord, ...]
    environments: dict[str, EnvironmentDecisionRecord]
    warnings: tuple[str, ...]


@dataclass(frozen=True)
class Placement:
    token_id: str
    start: int
    end: int


@dataclass(frozen=True)
class UnmaskOutcome:
    text: str
    fallbacks: tuple[str, ...]
    stream: str = ""
    placements: tuple[Placement, ...] = ()


def block_token(block_id: str) -> str:
    return f"{SENTINEL_OPEN}{block_id}{SENTINEL_CLOSE}"


def parse_environment_table(content: str) -> dict[str, TableEntry]:
    try:
        raw = json.loads(content)
    except json.JSONDecodeError as error:
        raise MaskError(f"environment table is not valid JSON: {error}") from error
    if not isinstance(raw, dict):
        raise MaskError("environment table top level must map environment names to objects")
    table: dict[str, TableEntry] = {}
    for name, entry in raw.items():
        if not isinstance(entry, dict):
            raise MaskError(f"environment table entry {name} must be an object")
        try:
            classification = EnvironmentClass(entry.get("class"))
        except ValueError as error:
            raise MaskError(
                f"environment table entry {name} has a class outside the vocabulary: {entry.get('class')!r}"
            ) from error
        category_value = entry.get("category")
        if classification is EnvironmentClass.NON_TRANSLATABLE:
            try:
                category = BlockCategory(category_value)
            except ValueError as error:
                raise MaskError(
                    f"environment table entry {name} has a category outside the vocabulary: {category_value!r}"
                ) from error
        else:
            if category_value is not None:
                raise MaskError(f"environment table entry {name} is text and must not carry a category")
            category = None
        table[name] = TableEntry(classification=classification, category=category)
    return table


def mask_document(text: str, table: Mapping[str, TableEntry]) -> MaskOutcome:
    _check_sentinels(text)
    occurrences, declared = _enumerate_environments(text, table)
    environments = {name: _decide(name, declared, table, count) for name, count in sorted(occurrences.items())}
    return _MaskRun(text, environments, declared, table).run()


def unmask(masked: str, blocks: Sequence[BlockRecord], captions: Sequence[CaptionRecord]) -> UnmaskOutcome:
    filled, fallbacks, stream = _restore_captions(masked, captions)
    text, placements = _restore_blocks(stream, blocks, filled)
    residual = [ch for ch in (SENTINEL_OPEN, SENTINEL_CLOSE) if ch in text]
    if residual:
        raise MaskError(
            f"unmask output still contains sentinel characters {', '.join(residual)}; the masked text has broken placeholders"
        )
    return UnmaskOutcome(text=text, fallbacks=tuple(fallbacks), stream=stream, placements=tuple(placements))


def verify_roundtrip(source: str, outcome: MaskOutcome) -> None:
    restored = unmask(outcome.masked, outcome.blocks, outcome.captions).text
    if restored == source:
        return
    raise MaskError(_describe_difference(source, restored))


def _enumerate_environments(text: str, table: Mapping[str, TableEntry]) -> tuple[dict[str, int], dict[str, str]]:
    occurrences: dict[str, int] = {}
    declared: dict[str, str] = {}
    position = 0
    length = len(text)
    while position < length:
        match = TOP_LEVEL_SPECIAL_RE.search(text, position)
        if match is None:
            break
        position = match.start()
        if text[position] == "%":
            position = _skip_comment(text, position)
            continue
        if text[position] == "$":
            position += 1
            continue
        name, after_name = read_control_sequence(text, position)
        if name == "verb":
            position = skip_verb(text, after_name)
            continue
        if name == "begin":
            environment, after = read_environment_name(text, after_name)
            if environment is None:
                position = after_name
                continue
            if environment != DOCUMENT_ENVIRONMENT:
                occurrences[environment] = occurrences.get(environment, 0) + 1
            entry = _table_lookup(table, environment)
            if entry is not None and entry.category is BlockCategory.CODE:
                position = skip_code_environment(text, after, environment)
            else:
                position = after
            continue
        if name in DECLARATION_COMMANDS:
            declared_name, after = _read_declaration_name(text, after_name)
            if declared_name is not None:
                declared.setdefault(declared_name, DECLARATION_COMMANDS[name])
            position = after
            continue
        position = after_name
    return occurrences, declared


def _decide(
    name: str, declared: Mapping[str, str], table: Mapping[str, TableEntry], occurrences: int
) -> EnvironmentDecisionRecord:
    for candidate in _lookup_names(name):
        source = declared.get(candidate)
        if source is not None:
            return EnvironmentDecisionRecord(
                classification=EnvironmentClass.TEXT,
                decided_by=DecisionSource(source),
                occurrences=occurrences,
            )
        entry = table.get(candidate)
        if entry is not None:
            return EnvironmentDecisionRecord(
                classification=entry.classification,
                category=entry.category,
                decided_by=DecisionSource.TABLE,
                occurrences=occurrences,
            )
    return EnvironmentDecisionRecord(
        classification=EnvironmentClass.NON_TRANSLATABLE,
        category=BlockCategory.UNKNOWN,
        decided_by=DecisionSource.DEFAULT,
        occurrences=occurrences,
    )


def _lookup_names(name: str) -> Iterator[str]:
    yield name
    if name.endswith("*"):
        yield name[:-1]


def _table_lookup(table: Mapping[str, TableEntry], name: str) -> TableEntry | None:
    for candidate in _lookup_names(name):
        entry = table.get(candidate)
        if entry is not None:
            return entry
    return None


@dataclass
class _CaptionSlot:
    start: int
    end: int
    kind: CaptionKind


class _MaskRun:
    def __init__(
        self,
        text: str,
        environments: dict[str, EnvironmentDecisionRecord],
        declared: Mapping[str, str],
        table: Mapping[str, TableEntry],
    ) -> None:
        self.text = text
        self.length = len(text)
        self.environments = environments
        self.declared = declared
        self.table = table
        self.blocks: list[BlockRecord] = []
        self.captions: list[CaptionRecord] = []
        self.warnings: list[str] = []
        self.output: list[str] = []
        self.cursor = 0
        self.line_starts = _line_starts(text)

    def run(self) -> MaskOutcome:
        position = self._mask_preamble()
        self._mask_body(position)
        self.output.append(self.text[self.cursor :])
        return MaskOutcome(
            masked="".join(self.output),
            blocks=tuple(self.blocks),
            captions=tuple(self.captions),
            environments=self.environments,
            warnings=tuple(self.warnings),
        )

    def _mask_preamble(self) -> int:
        end, slots = self._scan_preamble()
        self._emit_block(0, end, BlockCategory.PREAMBLE, environment="", slots=slots)
        return end

    def _scan_preamble(self) -> tuple[int, list[_CaptionSlot]]:
        slots: list[_CaptionSlot] = []
        position = 0
        while position < self.length:
            match = TOP_LEVEL_SPECIAL_RE.search(self.text, position)
            if match is None:
                break
            position = match.start()
            if self.text[position] == "%":
                position = _skip_comment(self.text, position)
                continue
            if self.text[position] == "$":
                position += 1
                continue
            name, after_name = read_control_sequence(self.text, position)
            if name == "verb":
                position = skip_verb(self.text, after_name)
                continue
            if name in ABSTRACT_COMMANDS and not _follows_definition(self.text, position):
                position = self._scan_abstract_command(after_name, slots)
                continue
            if name != "begin":
                position = after_name
                continue
            environment, after = read_environment_name(self.text, after_name)
            if environment is None:
                position = after_name
                continue
            if environment == DOCUMENT_ENVIRONMENT:
                return after, slots
            if environment == ABSTRACT_ENVIRONMENT and not slots:
                body_end, _ = self._scan_environment_body(after, environment, category=None, collect_captions=False)
                close_start = self._environment_close_start(body_end, environment)
                slots.append(_CaptionSlot(start=after, end=close_start, kind=CaptionKind.ABSTRACT))
                position = body_end
                continue
            position = after
        raise MaskError("no \\begin{document} outside comments; cannot delimit the preamble")

    def _scan_abstract_command(self, after_name: int, slots: list[_CaptionSlot]) -> int:
        group = skip_optional_arguments(self.text, after_name)
        if group >= self.length or self.text[group] != "{":
            return after_name
        end = match_group(self.text, group)
        if not slots:
            slots.append(_CaptionSlot(start=group + 1, end=end - 1, kind=CaptionKind.ABSTRACT))
        return end

    def _environment_close_start(self, environment_end: int, name: str) -> int:
        close = self.text.rfind("\\end", 0, environment_end)
        if close < 0:
            raise MaskError(f"failed to locate the \\end of environment {name}")
        return close

    def _mask_body(self, position: int) -> None:
        seen_end_document = False
        while position < self.length:
            match = TOP_LEVEL_SPECIAL_RE.search(self.text, position)
            if match is None:
                break
            position = match.start()
            character = self.text[position]
            if character == "%":
                position = self._mask_comment(position)
                continue
            if character == "$":
                position = self._mask_dollar(position)
                continue
            name, after_name = read_control_sequence(self.text, position)
            if name == "verb":
                position = skip_verb(self.text, after_name)
                continue
            if name == "[":
                position = self._mask_display_math(position, after_name, "\\]")
                continue
            if name == "(":
                position = skip_to_delimiter(self.text, after_name, "\\)", "\\(")
                continue
            if name == "begin":
                position = self._mask_environment(position, after_name)
                continue
            if name == "end":
                environment, after = read_environment_name(self.text, after_name)
                if environment == DOCUMENT_ENVIRONMENT:
                    self._emit_block(position, self.length, BlockCategory.POSTAMBLE, environment="", slots=[])
                    seen_end_document = True
                    break
                position = after_name if environment is None else after
                continue
            if name in METADATA_COMMANDS:
                position = self._mask_metadata(position, after_name)
                continue
            if name == INLINE_CROP_COMMAND:
                position = self._mask_inline_crop(position, after_name)
                continue
            position = after_name
        if not seen_end_document:
            self.warnings.append("no \\end{document} met in the stream; no postamble block emitted")

    def _mask_comment(self, position: int) -> int:
        line_start = self.text.rfind("\n", 0, position) + 1
        line_end = _line_end(self.text, position)
        if line_start >= self.cursor and not self.text[line_start:position].strip():
            end = line_end
            next_start = line_end + 1
            while next_start <= self.length:
                following_end = _line_end(self.text, next_start)
                if not self.text[next_start:following_end].lstrip(" \t").startswith("%"):
                    break
                end = following_end
                next_start = following_end + 1
            self._emit_block(line_start, end, BlockCategory.COMMENT, environment="", slots=[])
            return end
        self._emit_block(position, line_end, BlockCategory.COMMENT, environment="", slots=[])
        return line_end

    def _mask_dollar(self, position: int) -> int:
        if self.text[position + 1 : position + 2] == "$":
            end = _find_display_dollar_close(self.text, position + 2)
            self._emit_block(position, end, BlockCategory.MATH, environment="", slots=[])
            return end
        return find_inline_dollar_close(self.text, position + 1)

    def _mask_display_math(self, start: int, body_start: int, closing: str) -> int:
        end = skip_to_delimiter(self.text, body_start, closing, "\\[")
        self._emit_block(start, end, BlockCategory.MATH, environment="", slots=[])
        return end

    def _mask_environment(self, start: int, after_name: int) -> int:
        environment, after = read_environment_name(self.text, after_name)
        if environment is None or environment == DOCUMENT_ENVIRONMENT:
            return after_name if environment is None else after
        decision = self._decision_for(environment)
        if decision.classification is EnvironmentClass.TEXT:
            return after
        end, slots = self._scan_environment_body(
            after, environment, decision.category, collect_captions=decision.category is not BlockCategory.CODE
        )
        self._emit_block(
            start,
            end,
            decision.category or BlockCategory.UNKNOWN,
            environment=environment,
            slots=slots,
        )
        decision.blocks += 1
        return end

    def _mask_metadata(self, start: int, after_name: int) -> int:
        position = skip_optional_arguments(self.text, after_name)
        if position >= self.length or self.text[position] != "{":
            return after_name
        end = match_group(self.text, position)
        self._emit_block(start, end, BlockCategory.METADATA, environment="", slots=[])
        return end

    def _mask_inline_crop(self, start: int, after_name: int) -> int:
        end = inline_crop_end(self.text, after_name, self.length)
        if end is None:
            return after_name
        self._emit_block(start, end, BlockCategory.MATH, environment="", slots=[])
        return end

    def _scan_environment_body(
        self, body_start: int, name: str, category: BlockCategory | None, *, collect_captions: bool
    ) -> tuple[int, list[_CaptionSlot]]:
        if category is BlockCategory.CODE:
            return skip_code_environment(self.text, body_start, name), []
        slots: list[_CaptionSlot] = []
        depth = 1
        position = body_start
        while position < self.length:
            match = BODY_SPECIAL_RE.search(self.text, position)
            if match is None:
                break
            position = match.start()
            if self.text[position] == "%":
                position = _skip_comment(self.text, position)
                continue
            command, after_name = read_control_sequence(self.text, position)
            if command == "verb":
                position = skip_verb(self.text, after_name)
                continue
            if command == "begin":
                environment, after = read_environment_name(self.text, after_name)
                if environment is None:
                    position = after_name
                    continue
                if environment == name:
                    depth += 1
                    position = after
                    continue
                nested = self._decision_for(environment)
                position = (
                    skip_code_environment(self.text, after, environment)
                    if nested.category is BlockCategory.CODE
                    else after
                )
                continue
            if command == "end":
                environment, after = read_environment_name(self.text, after_name)
                if environment is None:
                    position = after_name
                    continue
                if environment == name:
                    depth -= 1
                    if depth == 0:
                        return after, slots
                position = after
                continue
            if collect_captions and command in (CAPTION_COMMAND, CAPTION_OF_COMMAND):
                slot, position = _read_caption_slot(self.text, command, after_name)
                if slot is not None:
                    slots.append(slot)
                continue
            position = after_name
        raise MaskError(
            f"environment {name} (opened at line {self._line_of(body_start)}) has no matching \\end before end of file"
        )

    def _decision_for(self, name: str) -> EnvironmentDecisionRecord:
        decision = self.environments.get(name)
        if decision is None:
            decision = _decide(name, self.declared, self.table, occurrences=0)
            self.environments[name] = decision
        return decision

    def _emit_block(
        self,
        start: int,
        end: int,
        category: BlockCategory,
        *,
        environment: str,
        slots: list[_CaptionSlot],
    ) -> None:
        block_id = f"{BLOCK_ID_PREFIX}-{len(self.blocks)}"
        caption_ids = [f"{CAPTION_ID_PREFIX}-{len(self.captions) + index}" for index in range(len(slots))]
        self.blocks.append(
            BlockRecord(
                id=block_id,
                category=category,
                environment=environment,
                tex=_apply_slots(self.text, start, end, slots, caption_ids),
            )
        )
        captions = [
            self._emit_caption(caption_id, block_id, slot) for caption_id, slot in zip(caption_ids, slots, strict=True)
        ]
        self.output.append(self.text[self.cursor : start])
        self.output.append(block_token(block_id))
        for caption in captions:
            self.output.append(f"\n{block_token(caption.id)} {caption.masked_text}\n")
        self.cursor = end

    def _emit_caption(self, caption_id: str, block_id: str, slot: _CaptionSlot) -> CaptionRecord:
        tex = self._mask_caption_crops(slot.start, slot.end)
        caption = CaptionRecord(
            id=caption_id,
            block_id=block_id,
            kind=slot.kind,
            tex=tex,
            masked_text=_single_line_text(tex),
        )
        self.captions.append(caption)
        return caption

    def _mask_caption_crops(self, start: int, end: int) -> str:
        parts: list[str] = []
        cursor = start
        for match in INLINE_CROP_RE.finditer(self.text, start, end):
            if match.start() < cursor:
                continue
            crop_end = inline_crop_end(self.text, match.end(), end)
            if crop_end is None:
                continue
            block_id = f"{BLOCK_ID_PREFIX}-{len(self.blocks)}"
            self.blocks.append(
                BlockRecord(
                    id=block_id,
                    category=BlockCategory.MATH,
                    environment="",
                    tex=self.text[match.start() : crop_end],
                )
            )
            parts.append(self.text[cursor : match.start()])
            parts.append(block_token(block_id))
            cursor = crop_end
        parts.append(self.text[cursor:end])
        return "".join(parts)

    def _line_of(self, position: int) -> int:
        return bisect_right(self.line_starts, position)


def read_environment_name(text: str, position: int) -> tuple[str | None, int]:
    cursor = _skip_argument_space(text, position)
    if cursor >= len(text) or text[cursor] != "{":
        return None, position
    match = ENVIRONMENT_NAME_RE.match(text, cursor + 1)
    if match is None or match.end() >= len(text) or text[match.end()] != "}":
        return None, position
    return match.group(0), match.end() + 1


def _read_declaration_name(text: str, position: int) -> tuple[str | None, int]:
    cursor = _skip_argument_space(text, position)
    if cursor < len(text) and text[cursor] == "*":
        cursor = _skip_argument_space(text, cursor + 1)
    if cursor >= len(text) or text[cursor] != "{":
        return None, position
    match = ENVIRONMENT_NAME_RE.match(text, cursor + 1)
    if match is None or match.end() >= len(text) or text[match.end()] != "}":
        return None, position
    return match.group(0), match.end() + 1


def _read_caption_slot(text: str, command: str, position: int) -> tuple[_CaptionSlot | None, int]:
    cursor = position
    if cursor < len(text) and text[cursor] == "*":
        cursor += 1
    if command == CAPTION_OF_COMMAND:
        cursor = _skip_argument_space(text, cursor)
        if cursor >= len(text) or text[cursor] != "{":
            return None, cursor
        cursor = match_group(text, cursor)
    cursor = skip_optional_arguments(text, cursor)
    if cursor >= len(text) or text[cursor] != "{":
        return None, cursor
    end = match_group(text, cursor)
    return _CaptionSlot(start=cursor + 1, end=end - 1, kind=CaptionKind.CAPTION), end


def _follows_definition(text: str, position: int) -> bool:
    cursor = position
    while cursor > 0 and text[cursor - 1].isspace():
        cursor -= 1
    if cursor > 0 and text[cursor - 1] == "*":
        cursor -= 1
    backslash = text.rfind("\\", 0, cursor)
    if backslash < 0:
        return False
    name, end = read_control_sequence(text, backslash)
    return end == cursor and name in DEFINITION_COMMANDS


def _skip_comment(text: str, position: int) -> int:
    return _line_end(text, position)


def skip_verb(text: str, position: int) -> int:
    cursor = position
    if cursor < len(text) and text[cursor] == "*":
        cursor += 1
    if cursor >= len(text):
        return cursor
    delimiter = text[cursor]
    line_end = _line_end(text, cursor)
    close = text.find(delimiter, cursor + 1, line_end)
    return line_end if close < 0 else close + 1


def skip_code_environment(text: str, body_start: int, name: str) -> int:
    marker = f"\\end{{{name}}}"
    close = text.find(marker, body_start)
    if close < 0:
        raise MaskError(f"environment {name} has no matching {marker} before end of file")
    return close + len(marker)


def _skip_argument_space(text: str, position: int) -> int:
    cursor = position
    while cursor < len(text) and text[cursor] in " \t":
        cursor += 1
    if cursor < len(text) and text[cursor] == "\n":
        cursor += 1
        while cursor < len(text) and text[cursor] in " \t":
            cursor += 1
    return cursor


def skip_optional_arguments(text: str, position: int) -> int:
    cursor = position
    while True:
        cursor = _skip_argument_space(text, cursor)
        if cursor >= len(text) or text[cursor] != "[":
            return cursor
        cursor = _match_bracket(text, cursor)


def inline_crop_end(text: str, after_name: int, limit: int) -> int | None:
    end = after_name
    for _ in range(INLINE_CROP_ARGUMENTS):
        if end >= limit or text[end] != "{":
            return None
        end = match_group(text, end)
    return end if end <= limit else None


def match_group(text: str, position: int) -> int:
    return _match_delimited(text, position, "{", "}")


def _match_bracket(text: str, position: int) -> int:
    return _match_delimited(text, position, "[", "]")


def _match_delimited(text: str, position: int, opening: str, closing: str) -> int:
    depth = 0
    cursor = position
    length = len(text)
    while cursor < length:
        character = text[cursor]
        if character == "\\":
            cursor += 2
            continue
        if character == "%":
            cursor = _skip_comment(text, cursor)
            continue
        if character == opening:
            depth += 1
        elif character == closing:
            depth -= 1
            if depth == 0:
                return cursor + 1
        cursor += 1
    raise MaskError(f"{opening}...{closing} starting at offset {position} never closes; braces are unbalanced")


def skip_to_delimiter(text: str, position: int, closing: str, opening: str) -> int:
    cursor = position
    length = len(text)
    while cursor < length:
        index = text.find("\\", cursor)
        if index < 0:
            break
        if text.startswith(closing, index):
            return index + len(closing)
        cursor = index + 2
    raise MaskError(f"{opening} starting at offset {position} has no matching {closing} before end of file")


def find_inline_dollar_close(text: str, position: int) -> int:
    cursor = position
    length = len(text)
    while cursor < length:
        character = text[cursor]
        if character == "\\":
            cursor += 2
            continue
        if character == "$":
            return cursor + 1
        cursor += 1
    raise MaskError(f"inline math starting at offset {position - 1} has no closing $ before end of file")


def _find_display_dollar_close(text: str, position: int) -> int:
    cursor = position
    length = len(text)
    while cursor < length:
        character = text[cursor]
        if character == "\\":
            cursor += 2
            continue
        if character == "$" and text[cursor + 1 : cursor + 2] == "$":
            return cursor + 2
        cursor += 1
    raise MaskError(f"display math starting at offset {position - 2} has no closing $$ before end of file")


def _line_end(text: str, position: int) -> int:
    index = text.find("\n", position)
    return len(text) if index < 0 else index


def _line_starts(text: str) -> list[int]:
    starts = [0]
    index = text.find("\n")
    while index >= 0:
        starts.append(index + 1)
        index = text.find("\n", index + 1)
    return starts


def _check_sentinels(text: str) -> None:
    present = [character for character in (SENTINEL_OPEN, SENTINEL_CLOSE) if character in text]
    if present:
        raise MaskError(
            f"source contains placeholder sentinel characters {', '.join(present)}, conflicting with the masked text format"
        )


def _apply_slots(text: str, start: int, end: int, slots: Sequence[_CaptionSlot], caption_ids: Sequence[str]) -> str:
    parts: list[str] = []
    cursor = start
    for slot, caption_id in zip(slots, caption_ids, strict=True):
        parts.append(text[cursor : slot.start])
        parts.append(block_token(caption_id))
        cursor = slot.end
    parts.append(text[cursor:end])
    return "".join(parts)


def _single_line_text(raw: str) -> str:
    paragraphs = [_normalize_whitespace(part) for part in BLANK_LINE_RE.split(raw)]
    return PARAGRAPH_JOINER.join(part for part in paragraphs if part)


def _normalize_whitespace(raw: str) -> str:
    return WHITESPACE_RUN_RE.sub(" ", COMMENT_TAIL_RE.sub("", raw)).strip()


def _describe_difference(source: str, restored: str) -> str:
    limit = min(len(source), len(restored))
    position = limit
    for index in range(limit):
        if source[index] != restored[index]:
            position = index
            break
    start = max(0, position - DIFFERENCE_CONTEXT_CHARS)
    stop = position + DIFFERENCE_CONTEXT_CHARS
    return (
        f"roundtrip check failed: first difference at offset {position} (source {len(source)} chars, "
        f"restored {len(restored)} chars); source {source[start:stop]!r}; restored {restored[start:stop]!r}"
    )


def _restore_captions(masked: str, captions: Sequence[CaptionRecord]) -> tuple[dict[str, str], list[str], str]:
    filled: dict[str, str] = {}
    fallbacks: list[str] = []
    stream = masked
    for caption in captions:
        token = block_token(caption.id)
        occurrences = stream.count(token)
        if occurrences > 1:
            raise MaskError(
                f"{token} appears {occurrences} times in the stream; each caption token may appear at most once"
            )
        if occurrences == 0:
            filled[caption.id] = caption.tex
            fallbacks.append(caption.id)
            continue
        index = stream.index(token)
        previous_newline = stream.rfind("\n", 0, index)
        following_newline = stream.find("\n", index)
        line_start = 0 if previous_newline < 0 else previous_newline + 1
        line_stop = len(stream) if following_newline < 0 else following_newline
        segment_start = 0 if previous_newline < 0 else previous_newline
        segment_stop = len(stream) if following_newline < 0 else following_newline + 1
        line = stream[line_start:line_stop]
        text = line[line.index(token) + len(token) :]
        if text.startswith(" "):
            text = text[1:]
        filled[caption.id] = caption.tex if text == caption.masked_text else text
        stream = stream[:segment_start] + stream[segment_stop:]
    return filled, fallbacks, stream


def _restore_blocks(
    stream: str, blocks: Sequence[BlockRecord], filled: Mapping[str, str]
) -> tuple[str, list[Placement]]:
    block_by_id = {block.id: block for block in blocks}
    used: dict[str, int] = {}
    filled, inner = _expand_caption_blocks(filled, block_by_id, used)
    parts: list[str] = []
    placements: list[Placement] = []
    length = 0
    cursor = 0
    for match in TOKEN_RE.finditer(stream):
        token_id = f"{match.group(1)}-{match.group(2)}"
        block = block_by_id.get(token_id)
        if block is None:
            raise MaskError(f"{match.group(0)} in the stream has no entry in the blocks records")
        used[token_id] = used.get(token_id, 0) + 1
        parts.append(stream[cursor : match.start()])
        length += match.start() - cursor
        body, slots = _fill_slots(block.tex, filled)
        if block.category is BlockCategory.COMMENT and _text_follows_on_line(stream, match.end()):
            body += "\n"
        placements.append(Placement(token_id, length, length + len(body)))
        placements.extend(Placement(slot.token_id, length + slot.start, length + slot.end) for slot in slots)
        placements.extend(
            Placement(nested.token_id, length + slot.start + nested.start, length + slot.start + nested.end)
            for slot in slots
            for nested in inner.get(slot.token_id, [])
        )
        parts.append(body)
        length += len(body)
        cursor = match.end()
    parts.append(stream[cursor:])
    for block in blocks:
        count = used.get(block.id, 0)
        if count != 1:
            raise MaskError(
                f"{block_token(block.id)} is used {count} times in the stream; each block token must be used exactly once"
            )
    return "".join(parts), placements


def _expand_caption_blocks(
    filled: Mapping[str, str], block_by_id: Mapping[str, BlockRecord], used: dict[str, int]
) -> tuple[dict[str, str], dict[str, list[Placement]]]:
    expanded: dict[str, str] = {}
    inner: dict[str, list[Placement]] = {}
    for caption_id, text in filled.items():
        parts: list[str] = []
        placements: list[Placement] = []
        length = 0
        cursor = 0
        for match in TOKEN_RE.finditer(text):
            token_id = f"{match.group(1)}-{match.group(2)}"
            block = block_by_id.get(token_id)
            if block is None:
                raise MaskError(f"{match.group(0)} inside caption {caption_id} has no entry in the blocks records")
            used[token_id] = used.get(token_id, 0) + 1
            parts.append(text[cursor : match.start()])
            length += match.start() - cursor
            placements.append(Placement(token_id, length, length + len(block.tex)))
            parts.append(block.tex)
            length += len(block.tex)
            cursor = match.end()
        parts.append(text[cursor:])
        expanded[caption_id] = "".join(parts)
        inner[caption_id] = placements
    return expanded, inner


def _text_follows_on_line(stream: str, position: int) -> bool:
    line_end = stream.find("\n", position)
    return bool(stream[position : len(stream) if line_end < 0 else line_end].strip())


def _fill_slots(tex: str, filled: Mapping[str, str]) -> tuple[str, list[Placement]]:
    parts: list[str] = []
    slots: list[Placement] = []
    length = 0
    cursor = 0
    for match in TOKEN_RE.finditer(tex):
        token_id = f"{match.group(1)}-{match.group(2)}"
        text = filled.get(token_id)
        if text is None:
            raise MaskError(f"{match.group(0)} inside a block has no entry in the captions records")
        parts.append(tex[cursor : match.start()])
        length += match.start() - cursor
        slots.append(Placement(token_id, length, length + len(text)))
        parts.append(text)
        length += len(text)
        cursor = match.end()
    parts.append(tex[cursor:])
    return "".join(parts), slots

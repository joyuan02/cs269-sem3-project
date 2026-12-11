"""Transfer one token insertion from a verified SQL pair to a different base query."""

from dataclasses import dataclass
from difflib import SequenceMatcher
import re


# Whitespace and comments carry no anchor evidence. Preserve case in literals,
# quoted identifiers and bind parameters; SQLite folds ASCII in ordinary words.
_TOKEN = re.compile(
    r"""(?P<trivia>\s+|--[^\r\n]*|/\*[\s\S]*?\*/)"""
    r"""|(?P<quoted>[xX]'(?:[A-Fa-f0-9]{2})*'|'(?:''|[^'])*'|"(?:""|[^"])*"|`(?:``|[^`])*`|\[[^\]]*\])"""
    r"""|(?P<number>0[xX][0-9A-Fa-f]+|(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?)"""
    r"""|(?P<bind>[:@$][\w$]+|\?[0-9]*)|(?P<word>[^\W\d][\w$]*)"""
    r"""|(?P<symbol>->>|->|<=|>=|<>|==|!=|\|\||<<|>>|[().,;=*<>+%~&|!/-])"""
)
_ASCII_LOWER = str.maketrans("ABCDEFGHIJKLMNOPQRSTUVWXYZ", "abcdefghijklmnopqrstuvwxyz")


@dataclass(frozen=True)
class InsertionPatch:
    left: tuple[str, ...]
    right: tuple[str, ...]
    fragment: str


def _tokens(sql):
    """Return comparison keys and character spans, or decline unsupported syntax."""
    keys, spans = [], []
    position = 0
    while position < len(sql):
        match = _TOKEN.match(sql, position)
        if match is None or (sql.startswith("/*", position) and match.lastgroup != "trivia"):
            return None
        if match.lastgroup != "trivia":
            raw = match.group()
            keys.append(raw.translate(_ASCII_LOWER) if match.lastgroup == "word" else raw)
            spans.append(match.span())
        position = match.end()
    return tuple(keys), spans


def compile_patch(v1_base: str, v1_changed: str) -> InsertionPatch | None:
    """Keep the exact inserted text when the token alignment has just one insertion."""
    source, changed = _tokens(v1_base), _tokens(v1_changed)
    if source is None or changed is None:
        return None
    before, _ = source
    after, spans = changed
    edits = [op for op in SequenceMatcher(None, before, after, autojunk=False).get_opcodes()
             if op[0] != "equal"]
    if len(edits) != 1:
        return None
    operation, gap, _, start, end = edits[0]
    if operation != "insert" or gap < 2 or len(before) - gap < 2:
        return None
    fragment = v1_changed[spans[start][0]:spans[end - 1][1]]
    return InsertionPatch(before[:gap], before[gap:], fragment)


def _common_prefix(left, right):
    return next((n for n, (a, b) in enumerate(zip(left, right)) if a != b), min(len(left), len(right)))


def apply_patch(patch: InsertionPatch | None, target_base: str) -> str | None:
    """Insert at a uniquely best gap with at least two matching tokens on each side."""
    if patch is None:
        return None
    target = _tokens(target_base)
    if target is None:
        return None
    keys, spans = target
    left_reversed = patch.left[::-1]
    best_score, best_gap = None, None
    for gap in range(2, len(keys) - 1):
        if keys[gap - 2:gap] != patch.left[-2:] or keys[gap:gap + 2] != patch.right[:2]:
            continue
        left = _common_prefix(left_reversed, keys[gap - 1::-1])
        right = _common_prefix(patch.right, keys[gap:])
        score = (min(left, right), left + right)
        if best_score is None or score > best_score:
            best_score, best_gap = score, gap
        elif score == best_score:
            best_gap = None
    if best_gap is None:
        return None
    # Only insert characters. In particular, keep the target's whitespace and
    # any comments already between these tokens, and keep the inserted lexemes.
    offset = spans[best_gap - 1][1]
    separator = "" if target_base[offset].isspace() else " "
    return target_base[:offset] + " " + patch.fragment + separator + target_base[offset:]

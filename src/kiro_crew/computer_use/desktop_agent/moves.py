"""The closed set of moves of a fast desktop run, and the parts code works out itself.

* :func:`pick_app`: the app a request is for, by the request's own words, else the app in
  front;
* :func:`text_in`: the piece of the request that is to be typed. It is the only text a run
  can type, so nothing on the screen can decide what is typed;
* :func:`offer`: the moves a window has: press one control, or type into one field.

Nothing here asks the decision model or touches the desktop.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Iterable, Iterator, Mapping, Sequence

from kiro_crew.computer_use.desktop_agent import never
from kiro_crew.computer_use.render import FRAME_SUBTREE_SUBROLES
from kiro_crew.computer_use.structured import FIELD_ROLES, Row, Window

PRESS = "press"
TYPE = "type"

#: The accessibility actions that press a control.
PRESS_ACTIONS: frozenset[str] = frozenset({"AXPress"})
#: The most controls of one kind a question offers; a window with more is no fit. The
#: strictest local decision server takes this many options.
MAX_OPTIONS = 100
#: The longest request, in characters, a run is considered for.
MAX_REQUEST_CHARS = 400
#: What stands right before text to type, in English and Chinese. A longer one comes before
#: the one it starts with. A request in another language has its text in quotation marks, or
#: is the agent's.
_TYPE_WORDS = (
    "write down",
    "write",
    "type in",
    "type",
    "enter",
    "jot down",
    "note down",
    "add",
) + ("写上", "写下", "写", "输入", "键入", "记下", "添加", "加上")
#: What joins the app's name to the end of such text: "type hello in Notes".
_APP_JOINS = (" in ", " into ", " to ", " on ")
#: Marks a person puts around text to be typed, opening to closing.
QUOTES: Mapping[str, str] = {
    '"': '"',
    "“": "”",
    "„": "“",
    "«": "»",
    "「": "」",
    "『": "』",
}


@dataclass(frozen=True)
class AppName:
    """An app a request may name."""

    name: str
    bundle_id: str = ""
    running: bool = False

    @property
    def query(self) -> str:
        """What a tool call addresses it by."""
        return (self.bundle_id if self.running else "") or self.name


@dataclass(frozen=True)
class Move:
    kind: str
    index: int
    #: The control as a request describes it, redacted.
    words: str
    #: The control's own name, for :mod:`.never`. Never sent.
    name: str
    #: Whether the switch this presses is on; ``None`` for any other move.
    on: "bool | None" = None

    @property
    def key(self) -> str:
        """The entry of the window it is done to, as a request names it."""
        return f"e{self.index}"


#: How a request says whether a switch is on.
ON = {True: "on", False: "off"}


@dataclass(frozen=True)
class Space:
    """The moves on offer, by option key."""

    press: Mapping[str, Move]
    fields: Mapping[str, Move]


# ── the app ──


def pick_app(request: str, front: "AppName | None", known: Iterable[AppName]) -> "AppName | None":
    """The one app *request* names among *known*, else *front*; ``None`` when unclear.

    A name counts only whole, and not where it stands inside a longer name ("Music" in "Music
    Player") or in quotation marks, which hold text to type. Two apps named is unclear. A
    running app stands for its installed namesake.
    """
    request = _unquoted(request).casefold()
    apps: dict[str, AppName] = {}
    for app in known:
        key = app.name.strip().casefold()
        if key and (key not in apps or app.running):
            apps[key] = app
    at = [(start, start + len(key), key) for key in apps for start in _found(request, key)]
    named = {
        key
        for start, end, key in at
        if not any(s <= start and end <= e and (s, e) != (start, end) for s, e, _key in at)
    }
    if len(named) > 1:
        return None
    return apps[named.pop()] if named else front


def _found(folded: str, name: str) -> "Iterator[int]":
    """Where *folded* holds *name* as whole words, or anywhere in a script without spaces."""
    start = folded.find(name)
    while start >= 0:
        end = start + len(name)
        before, after = folded[start - 1 : start], folded[end : end + 1]
        if not (_joins(before, name[0]) or _joins(after, name[-1])):
            yield start
        start = folded.find(name, start + 1)


def _joins(beside: str, edge: str) -> bool:
    """Whether *beside* continues the word that *edge* ends."""
    if not beside.isalnum() or not edge.isalnum():
        return False
    return not (_spaceless(beside) or _spaceless(edge))


def _spaceless(char: str) -> bool:
    """Whether *char* belongs to a script written without spaces between words."""
    code = ord(char)
    return 0x3040 <= code <= 0x30FF or 0x3400 <= code <= 0x9FFF or 0xF900 <= code <= 0xFAFF


# ── the text to type ──


def text_in(request: str, app: str) -> str:
    """The text *request* asks to type into *app*, as written, or ``""`` when code cannot say.

    What the one pair of quotation marks holds, else what follows the first word for typing,
    less the app's name at its end. The decision model is then asked whether it is exactly
    what was meant, so a wrong cut here costs the person speed and nothing else.
    """
    found = _quotes(request)
    if found:
        start, end = found[0]
        return request[start:end] if len(found) == 1 and end < len(request) else ""
    folded, name = request.casefold(), app.strip().casefold()
    if len(folded) != len(request):
        return ""
    at = [(start, i, word) for i, word in enumerate(_TYPE_WORDS) for start in _found(folded, word)]
    if not at:
        return ""
    start, _i, word = min(at)
    end = len(request.rstrip())
    for join in _APP_JOINS:
        if name and folded[:end].endswith(join + name):
            end -= len(join + name)
            break
    return request[start + len(word) : end].strip(" \t\n:：,，、")


def _quotes(request: str) -> "list[tuple[int, int]]":
    """Where the text inside each pair of quotation marks starts and ends. An open pair, always
    the last, ends with *request*."""
    found: "list[tuple[int, int]]" = []
    at = 0
    while at < len(request):
        closing = QUOTES.get(request[at])
        at += 1
        if closing is None:
            continue
        end = request.find(closing, at)
        found.append((at, len(request) if end < 0 else end))
        at = found[-1][1] + 1
    return found


def _unquoted(request: str) -> str:
    """*request* with what stands in quotation marks left out."""
    out, at = "", 0
    for start, end in _quotes(request):
        out, at = out + request[at:start], end
    return out + request[at:]


# ── the window ──


def offer(
    window: Window,
    *,
    text: str,
    dropped: "frozenset[str]" = frozenset(),
    switches: "frozenset[str]" = frozenset(),
) -> "Space | None":
    """The moves *window* has. Fields only while there is *text* to type.

    *dropped*: the words of controls whose last press changed nothing. *switches*: the names of
    those the run has seen to already. ``None`` when a
    kind has more controls than a question may offer. A control without a name is not on
    offer: neither the person nor the decision model could say what it does. Nor is a field or
    a switch that another one of its kind could be taken for, or a switch that does not say
    whether it is on: a press would turn it the wrong way half of the time.
    """
    kinds = [(row.role, row.subrole, row.name) for row in window.rows]
    press: dict[str, Move] = {}
    fields: dict[str, Move] = {}
    for row in window.rows:
        if row.secure or not row.enabled or row.subrole in FRAME_SUBTREE_SUBROLES:
            continue
        if row.toggles or row.role in FIELD_ROLES:
            if kinds.count((row.role, row.subrole, row.name)) != 1:
                continue
        if row.toggles and (row.on is None or row.name in switches):
            continue
        if row.role in FIELD_ROLES:
            if text:
                fields[_key(row)] = Move(TYPE, row.index, row.words, row.name)
        elif row.name.strip() and PRESS_ACTIONS.intersection(row.actions):
            if row.words not in dropped:
                press[_key(row)] = Move(PRESS, row.index, row.words, row.name, row.on)
    if len(press) > MAX_OPTIONS or len(fields) > MAX_OPTIONS:
        return None
    return Space(press, fields)


def _key(row: Row) -> str:
    return f"e{row.index}"


def rows_by_key(window: Window) -> "dict[str, str]":
    """Every row of *window* as a request describes it, by the key a move names it with."""
    return {
        _key(row): row.words + ("" if row.on is None else f" ({ON[row.on]})") for row in window.rows
    }


def took_text(move: Move, text: str, before: Window, now: Window) -> bool:
    """Whether the field of *move* shows *text* in *now* and is as it was *before* otherwise. A
    field that shows only the start of a long text can not say so."""

    def shown(window: Window, kind: "tuple[str, str, str] | None") -> "tuple[Any, str]":
        for row in window.rows:
            this = (row.role, row.subrole, row.name)
            if this == kind or kind is None and row.index == move.index:
                return this, row.words
        return None, ""

    def bare(words: str) -> str:
        # The words fold white space, and an empty field's have no quotation marks.
        return "".join(words.split()).replace('""', "")

    kind, old = shown(before, None)
    _kind, new = shown(now, kind)
    text = " ".join(text.split())
    at = new.find(text) if text else -1
    while at >= 0:
        if bare(new[:at] + new[at + len(text) :]) == bare(old):
            return True
        at = new.find(text, at + 1)
    return False


def new_rows(before: Window, now: Window) -> "Sequence[Row]":
    """The readable rows *now* shows that *before* did not, controls and fields apart."""
    seen = {row.words for row in before.rows}
    return [
        row
        for row in now.rows
        if row.words not in seen
        and not row.secure
        and row.words != row.role
        and row.role not in FIELD_ROLES
        and not PRESS_ACTIONS.intersection(row.actions)
    ]


def never_moves(move: Move) -> bool:
    """Whether code refuses *move* whatever was answered about it. A field is judged by its
    label: what it holds already is not what is done to it."""
    if move.kind == TYPE:
        return never.names_hard_act(move.name)
    return never.control_refused(move.name) or never.names_hard_act(move.words)


__all__ = [
    "MAX_OPTIONS",
    "MAX_REQUEST_CHARS",
    "PRESS",
    "TYPE",
    "AppName",
    "Move",
    "Space",
    "never_moves",
    "new_rows",
    "offer",
    "pick_app",
    "rows_by_key",
    "took_text",
    "text_in",
]

"""What the macOS driver does differently for a call that holds a leave (``structured.Leave``).

It asks ``structured.gate`` right before each native action, and a click is one ``AXPress`` on
the very element that was judged: no other verb, no row selection and no enclosing control.
Every other caller keeps the ladder (``test_computer_use_macos_press_timeout.py``). All of it
runs through the fake frameworks on every host.
"""

from __future__ import annotations

from dataclasses import replace
from typing import Any, Callable

import pytest
from computer_use_snapshot_macos_helpers import (  # noqa: F401 -- the fixture is requested by name
    _APP,
    fakes_fixture,
)
from test_computer_use_ffi import _Fakes
from test_computer_use_macos_press_timeout import (
    _LEFT,
    _PRESS_LADDER,
    _button,
    _refuse,
    _sent,
    _text_in_wrappers,
)

from kiro_crew.computer_use import backend, macos_driver, structured
from kiro_crew.computer_use.types import AppRef, DriverResult

pytestmark = pytest.mark.usefixtures("fresh_darwin_libc_handles")

DRIVER = macos_driver.MacOSBackend()


def _guarded(act: "Callable[[], Any]", may: bool = True) -> "tuple[Any, str, bool]":
    """What *act* answers under a leave, why it was refused, and whether anything was sent."""
    leave = structured.Leave(lambda: may)
    with structured._collecting(None, leave) as call:
        result = act()
    return result, call.refusal, leave.close()


def test_a_press_goes_to_the_element_itself(fakes: _Fakes) -> None:
    rec, handle = _button(fakes, _PRESS_LADDER)
    result, refusal, sent = _guarded(lambda: DRIVER.click(_APP, rec, _LEFT))
    assert (result.ok, refusal, sent) == (True, "", True)
    assert _sent(fakes) == [(handle, "AXPress")]


def test_a_press_the_element_does_not_know_is_no_other_verb(fakes: _Fakes) -> None:
    rec, handle = _button(fakes, _PRESS_LADDER)
    _refuse(fakes, handle, ("AXPress",))
    result, _refusal, sent = _guarded(lambda: DRIVER.click(_APP, rec, _LEFT))
    assert (result.ok, sent) == (False, False)
    assert _sent(fakes) == [(handle, "AXPress")]


def test_no_enclosing_control_is_pressed_instead(fakes: _Fakes) -> None:
    rec, node, _wrappers = _text_in_wrappers(fakes, hops=1)
    result, _refusal, sent = _guarded(lambda: DRIVER.click(_APP, rec, _LEFT))
    assert (result.ok, sent) == (False, False)
    assert {handle for handle, _verb in _sent(fakes)} == {node}


def test_a_leave_that_is_over_sends_nothing(fakes: _Fakes) -> None:
    rec, _handle = _button(fakes, _PRESS_LADDER)
    result, refusal, sent = _guarded(lambda: DRIVER.click(_APP, rec, _LEFT), may=False)
    assert (result.ok, refusal, sent) == (False, structured.OVER, False)
    assert _sent(fakes) == []


def test_a_control_with_another_description_is_not_pressed(fakes: _Fakes) -> None:
    """The driver's own drift check reads the role and the title."""
    rec, _handle = _button(fakes, _PRESS_LADDER)
    with structured._collecting(None, structured.Leave(lambda: True)) as call:
        structured.aim(replace(rec, title="", value="Pause"), replace(rec, title="", value="Play"))
        with pytest.raises(Exception, match="another one now"):
            structured.gate()
    assert call.refusal == structured.OTHER_CONTROL


@pytest.mark.parametrize("may", [True, False])
def test_typing_asks_before_the_focus_and_again_before_the_text(
    fakes: _Fakes, monkeypatch: pytest.MonkeyPatch, may: bool
) -> None:
    rec, _handle = _button(fakes, _PRESS_LADDER)
    order: "list[str]" = []
    gate = structured.gate
    monkeypatch.setattr(structured, "gate", lambda **kw: (order.append("gate"), gate(**kw)))
    ffi = macos_driver.macos_ffi
    monkeypatch.setattr(ffi, "ax_set_true", lambda *_a: order.append("focus") or 0)
    monkeypatch.setattr(ffi, "post_text", lambda *_a: order.append("text"))
    monkeypatch.setattr(macos_driver.apps_macos, "is_frontmost", lambda _pid: False)
    _result, _refusal, sent = _guarded(lambda: DRIVER.type_text(_APP, rec, "hi"), may=may)
    assert order == (["gate", "focus", "gate", "text"] if may else ["gate"])
    assert sent is may


def test_a_stop_after_the_focus_types_nothing_and_says_so(
    fakes: _Fakes, monkeypatch: pytest.MonkeyPatch
) -> None:
    rec, _handle = _button(fakes, _PRESS_LADDER)
    typed: "list[str]" = []
    ffi = macos_driver.macos_ffi
    monkeypatch.setattr(ffi, "ax_set_true", lambda *_a: 0)
    monkeypatch.setattr(ffi, "post_text", lambda _pid, text: typed.append(text))
    monkeypatch.setattr(macos_driver.apps_macos, "is_frontmost", lambda _pid: False)
    asked = iter([True, False])
    leave = structured.Leave(lambda: next(asked))
    with structured._collecting(None, leave) as call:
        assert DRIVER.type_text(_APP, rec, "hi").ok is False
    assert (typed, call.refusal, leave.close()) == ([], structured.OVER, False)


@pytest.mark.parametrize(
    ("running", "may", "spawned"), [(False, True, 1), (False, False, 0), (True, True, 0)]
)
def test_an_app_is_started_only_past_the_gate(running: bool, may: bool, spawned: int) -> None:
    """One that is running already is a refusal, and nothing was sent for it."""
    window = AppRef("Notes", 1, "com.apple.notes", window_id=2)
    started: "list[str]" = []

    def launch() -> DriverResult:
        return backend.run_guarded(
            "launch_app",
            lambda: backend.run_launch(
                "Notes",
                resolve=lambda query: ("/Applications/Notes.app", "Notes"),
                find=lambda name: window if running or started else None,
                spawn=started.append,
                window_timeout=0.0,
            ),
        )

    _result, _refusal, sent = _guarded(launch, may=may)
    assert (len(started), sent) == (spawned, bool(spawned))

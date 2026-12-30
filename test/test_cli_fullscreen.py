"""Tests for full-screen options in the dnfdragora launcher."""

import runpy
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest

import dnfdragora
from manatools.aui.yui import YUI


@pytest.mark.parametrize("option", [None, "--fullscreen", "--full-screen"])
def test_launcher_applies_full_screen_before_main_window(monkeypatch, option):
    calls = []
    ui = ModuleType("dnfdragora.ui")
    misc = ModuleType("dnfdragora.misc")
    ui.mainGui = lambda options: (
        calls.append(("dialog", options))
        or SimpleNamespace(handleevent=lambda: None)
    )
    monkeypatch.setitem(sys.modules, "dnfdragora.ui", ui)
    monkeypatch.setitem(sys.modules, "dnfdragora.misc", misc)
    monkeypatch.setattr(dnfdragora, "ui", ui, raising=False)
    monkeypatch.setattr(dnfdragora, "misc", misc, raising=False)
    monkeypatch.setattr(
        YUI, "app", lambda: SimpleNamespace(
            setFullScreen=lambda enabled: calls.append(("fullscreen", enabled))
        )
    )
    monkeypatch.setattr(sys, "argv", ["dnfdragora"] + ([option] if option else []))

    runpy.run_path(
        str(Path(__file__).resolve().parents[1] / "bin" / "dnfdragora"),
        run_name="__main__",
    )

    assert calls == ([("fullscreen", True)] if option else []) + [("dialog", {})]

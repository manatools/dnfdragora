"""Tests for main-window size persistence and validation."""

import os
import sys
from types import SimpleNamespace

import pytest

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), '..'))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

import dnfdragora.ui as ui_module
from dnfdragora.ui import mainGui


def test_runtime_about_information_includes_framework_version_and_backend(monkeypatch):
    monkeypatch.setattr(ui_module, '_', lambda text: text, raising=False)
    monkeypatch.setattr(ui_module, '_python_manatools_version', lambda: '0.99.6')
    monkeypatch.setattr(
        ui_module.MUI.YUI, 'backend_name', lambda: 'qt', raising=False)

    information = ui_module._runtime_about_information()

    assert '<b>python-manatools:</b> 0.99.6' in information
    assert '<b>User interface backend:</b> qt' in information


class FakeConfig:
    def __init__(self, preferences):
        self.userPreferences = preferences
        self.saved = 0

    def saveUserPreferences(self):
        self.saved += 1


def make_main_gui(preferences, width=1200, height=800):
    gui = mainGui.__new__(mainGui)
    gui.config = FakeConfig(preferences)
    gui.dialog = SimpleNamespace(width=lambda: width, height=lambda: height)
    gui.fuzzy_search = False
    gui.newest_only = False
    gui._filterNameSelected = lambda: 'all'
    gui._viewNameSelected = lambda: 'groups'
    return gui


def test_first_run_uses_default_size():
    gui = make_main_gui({})

    assert gui._initial_main_window_size() == gui._MAIN_WINDOW_DEFAULT_SIZE


def test_size_saved_on_exit_and_restored(monkeypatch):
    preferences = {'settings': {}}
    gui = make_main_gui(preferences)
    monkeypatch.setattr(
        ui_module.MUI.YUI, 'ui',
        lambda: SimpleNamespace(screenSize=lambda: (1920, 1080)))
    monkeypatch.setattr(
        ui_module.MUI.YUI, 'app',
        lambda: SimpleNamespace(fullScreen=lambda: False))

    gui.saveUserPreference(save_window_size=True)

    assert preferences['view']['main_window_size'] == {
        'width': 1200,
        'height': 800,
    }
    assert gui._initial_main_window_size((1920, 1080)) == (1200, 800)
    assert gui.config.saved == 1


def test_full_screen_exit_preserves_saved_window_size(monkeypatch):
    saved_size = {'width': 1100, 'height': 750}
    preferences = {'settings': {}, 'view': {'main_window_size': saved_size}}
    gui = make_main_gui(preferences, width=1920, height=1080)
    monkeypatch.setattr(
        ui_module.MUI.YUI, 'app',
        lambda: SimpleNamespace(fullScreen=lambda: True))

    gui.saveUserPreference(save_window_size=True)

    assert preferences['view']['main_window_size'] == saved_size
    assert gui.config.saved == 1


def test_option_defaults_to_enabled_when_missing():
    gui = make_main_gui({'settings': {}})

    assert gui._is_save_main_window_size_enabled() is True


def test_option_change_is_managed_by_main_gui():
    preferences = {'settings': {}}
    gui = make_main_gui(preferences)
    gui.save_main_window_size = True

    gui._set_save_main_window_size(False)

    assert gui.save_main_window_size is False
    assert preferences['settings']['save_main_window_size'] is False


def test_disabled_option_ignores_and_does_not_update_size():
    old_size = {'width': 1100, 'height': 750}
    preferences = {
        'settings': {'save_main_window_size': False},
        'view': {'main_window_size': old_size},
    }
    gui = make_main_gui(preferences, width=1500, height=900)

    assert gui._initial_main_window_size((1920, 1080)) == gui._MAIN_WINDOW_DEFAULT_SIZE
    gui.saveUserPreference(save_window_size=True)

    assert preferences['view']['main_window_size'] == old_size
    assert gui.config.saved == 1


@pytest.mark.parametrize(
    'saved_size',
    [
        None,
        {},
        {'width': '1000', 'height': 700},
        {'width': True, 'height': 700},
        {'width': 0, 'height': 700},
        {'width': 899, 'height': 700},
        {'width': 8000, 'height': 700},
        {'width': 1000, 'height': 5000},
    ],
)
def test_invalid_or_corrupted_size_falls_back_to_default(saved_size):
    preferences = {
        'settings': {},
        'view': {'main_window_size': saved_size},
    }

    gui = make_main_gui(preferences)
    assert (
        gui._initial_main_window_size((1920, 1080))
        == gui._MAIN_WINDOW_DEFAULT_SIZE
    )


def test_size_larger_than_available_screen_is_clamped():
    gui = make_main_gui({})
    assert gui._validate_main_window_size(
        {'width': 3000, 'height': 1800}, (1920, 1080)
    ) == (1920, 1080)


def test_size_falls_back_when_screen_is_smaller_than_minimum():
    preferences = {
        'settings': {},
        'view': {'main_window_size': {'width': 1000, 'height': 700}},
    }

    gui = make_main_gui(preferences)
    assert (
        gui._initial_main_window_size((800, 500))
        == gui._MAIN_WINDOW_DEFAULT_SIZE
    )

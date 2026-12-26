"""`freedomnas unlock-pools`: the USB key first, then the passphrase on the edition's unlock console."""

import argparse
import importlib.util
from pathlib import Path

import engine as engine_module
import keymgmt

spec = importlib.util.spec_from_file_location("fnas_main", Path(__file__).parent.parent / "__main__.py")
fnas_main = importlib.util.module_from_spec(spec)
spec.loader.exec_module(fnas_main)


class Engine:
    def __init__(self, tmp_path):
        self.tty = tmp_path / "tty12"
        self.tty.write_text("")
        self.console = tmp_path / "console"
        self.calls = []

    def get_profile_value(self, category, key):
        return {"unlock_tty": str(self.tty), "unlock_tty_keys": "Alt+F12",
                "console": str(self.console)}[key]

    def execute(self, category, action, check=True, **kwargs):
        self.calls.append(action)
        return "", ""


class Unlocker:
    usb = False
    opened = []

    def __init__(self, engine):
        self.engine = engine

    def list_locked_pools(self):
        return ["vault"]

    def try_usb_unlock(self, pool):
        return self.usb

    def try_tty_unlock(self, pool, tty, timeout):
        self.engine.calls.append(f"prompt on {tty}")
        return True


def run(monkeypatch, engine, **args):
    monkeypatch.setattr(engine_module, "get_engine", lambda: engine)
    monkeypatch.setattr(keymgmt, "PoolUnlocker", Unlocker)
    options = {"tty": None, "console": False, "tty_timeout": 5, **args}
    return fnas_main.cmd_unlock_pools(argparse.Namespace(**options))


def test_the_passphrase_is_asked_on_the_unlock_console_brought_to_the_front(monkeypatch, tmp_path):
    engine = Engine(tmp_path)
    assert run(monkeypatch, engine, **{"console": True}) == 0
    assert engine.calls == ["unlock_tty_show", f"prompt on {engine.tty}", "unlock_tty_back"]
    notice = engine.console.read_text()
    assert "pool 'vault'" in notice and str(engine.tty) in notice and "Alt+F12" in notice


def test_a_pool_the_usb_key_opens_never_switches_console(monkeypatch, tmp_path):
    engine = Engine(tmp_path)
    monkeypatch.setattr(Unlocker, "usb", True)
    assert run(monkeypatch, engine, **{"console": True}) == 0
    assert engine.calls == []
    assert not engine.console.exists()


def test_an_explicit_tty_is_used_as_it_is(monkeypatch, tmp_path):
    engine = Engine(tmp_path)
    assert run(monkeypatch, engine, **{"console": True, "tty": "/dev/console"}) == 0
    assert engine.calls == ["prompt on /dev/console"]

"""The bar's save and restore decisions, extracted from the panel."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

_QML = Path(__file__).resolve().parents[1] / "omarchy-plugin" / "BarWidget.qml"
_START = "// @panel-logic-start"
_END = "// @panel-logic-end"

_CASES = r"""
const assert = require("assert")
function eq(actual, expected) {
  assert.deepStrictEqual(actual, expected)
}

eq(panelCanRestore(false, 0, "Empty. Restore will build it."), true)
eq(panelCanRestore(false, 0, "Partly there. Restore will keep the matches and open the missing windows."), true)
eq(panelCanRestore(true, 0, "Empty. Restore will build it."), false)
eq(panelCanRestore(false, 1, "Empty. Restore will build it."), false)
eq(panelCanRestore(false, 0, "existing restore already matched"), false)
eq(panelCanRestore(false, 0, "workspace 3 has nothing to open"), false)
eq(panelCanRestore(false, 1, "cannot properly restore, kept occupied layout"), false)
eq(panelOpenMissing("Partly there. Restore will keep the matches and open the missing windows."), true)
eq(panelOpenMissing("Empty. Restore will build it."), false)
eq(panelAutoRestore(0, "Empty. Restore will build it."), true)
eq(panelAutoRestore(0, "Partly there. Restore will keep the matches and open the missing windows."), false)
eq(panelAutoRestore(0, "existing restore already matched"), false)
eq(panelAutoRestore(0, "workspace 3 has nothing to open"), false)
eq(panelAutoRestore(1, "cannot properly restore, kept occupied layout"), false)
eq(panelAutoRestore(1, "Empty. Restore will build it."), false)

eq(panelMessage("check", 0, "existing restore already matched", ""), "existing restore already matched")
eq(panelMessage("check", 1, "", "berth: that monitor is not connected"), "berth: that monitor is not connected")
eq(panelMessage("check", 1, "cannot properly restore, kept occupied layout", "berth: no"), "berth: no\ncannot properly restore, kept occupied layout")
eq(panelMessage("save", 0, "saved 2 windows on workspace 2\nwrote /tmp/x", ""), "")
eq(panelMessage("restore", 0, "opened chromium.desktop: workspace 2\nsplit right 1.000: workspace 2", ""), "Restored.")
eq(panelMessage("restore", 0, "existing restore already matched", ""), "existing restore already matched")
eq(panelMessage("restore", 1, "opened org.kde.kate.desktop: workspace 3\ncould not place split: the window did not land on its split", ""), "could not place split: the window did not land on its split")
eq(panelMessage("restore", 1, "", "berth: the folder is not openable"), "berth: the folder is not openable")

const profiles = ["desk", "workspace2", "workspace4"]

eq(saveChoice(false, "", profiles, ""), { action: "ignore", name: "", desk: false })
eq(saveChoice(true, "   ", profiles, ""), { action: "ignore", name: "", desk: true })
eq(saveChoice(false, "workspace2", profiles, ""), { action: "prompt", name: "workspace2", desk: false })
eq(saveChoice(true, " desk ", profiles, ""), { action: "prompt", name: "desk", desk: true })
eq(saveChoice(false, "workspace2", profiles, "workspace2"), { action: "run", name: "workspace2", desk: false })
eq(saveChoice(false, "  coding  ", profiles, ""), { action: "run", name: "coding", desk: false })
eq(saveChoice(true, "coding", ["coding"], ""), { action: "prompt", name: "coding", desk: true })
eq(saveChoice(true, "coding", ["coding"], "coding"), { action: "run", name: "coding", desk: true })

eq(saveArgv("/bin/berth", { action: "run", name: "workspace4", desk: false }), ["/bin/berth", "save", "workspace4"])
eq(saveArgv("/bin/berth", { action: "run", name: "desk", desk: true }), ["/bin/berth", "save", "desk", "--desk"])
eq(saveArgv("/bin/berth", { action: "ignore", name: "", desk: false }), [])
eq(saveArgv("/bin/berth", { action: "prompt", name: "desk", desk: true }), [])
eq(restoreArgv("/bin/berth", "desk"), ["/bin/berth", "restore", "desk"])

const launched = restoreArgv("/bin/berth", "workspace2").concat(
  saveArgv("/bin/berth", { action: "run", name: "desk", desk: true })
)
for (const arg of launched) {
  assert.ok(arg !== "--into")
  assert.ok(!arg.includes("class"))
  assert.ok(!String(arg).includes("argv"))
}
"""


def _logic() -> str:
    text = _QML.read_text(encoding="utf-8")
    start = text.index(_START)
    end = text.index(_END)
    return text[start + len(_START) : end]


def test_panel_save_and_restore_choices():
    script = _logic() + "\n" + _CASES
    completed = subprocess.run(
        ["node", "-e", script],
        text=True,
        capture_output=True,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr


def test_panel_does_not_focus_then_launch_or_restore_geometry():
    text = _QML.read_text(encoding="utf-8")
    assert "restoreLogic.js" not in text
    assert "--into" not in text
    assert "splitratio" not in text
    assert "focusworkspace" not in text
    assert "hyprctl" not in text
    assert "dismissTransient()" in text
    assert 'profileName = ""' in text
    assert 'placeholderText: strings.t("needName")' in text
    payload = json.loads((_QML.parent / "i18n" / "en.json").read_text(encoding="utf-8"))
    assert payload["needName"] == "Enter profile name"

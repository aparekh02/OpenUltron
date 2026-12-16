"""Ultron desktop control on macOS: real clicks and key presses in any Mac app.

Same tool names as desktop_control (desktop_elements, desktop_click,
desktop_type, desktop_keys). Ultron finds *what* to click through the macOS
accessibility tree (System Events, the same data VoiceOver reads), then
presses it like a person would.

macOS asks once for permission: System Settings > Privacy & Security >
Accessibility (and Automation > System Events) for the app running Ultron.

Safety (OWASP LLM06), same rules as desktop_control: clicking anything that
sounds destructive or outbound (delete, send, buy, install, ...) and risky key
combos (Cmd+Q, Cmd+W, Cmd+Delete, ...) are only *prepared* ({"confirm": ...})
and run after the user's "yes". Secure text fields (AXSecureTextField, which
macOS itself uses for passwords) are never typed into.
"""

from __future__ import annotations

import json
import re
import subprocess
from typing import Any

TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "desktop_elements",
            "description": "List the buttons, links, menus and fields visible in a Mac app window (any app, incl. system dialogs). Use before desktop_click.",
            "parameters": {
                "type": "object",
                "properties": {
                    "app": {
                        "type": "string",
                        "description": "App name, e.g. Safari, Finder, System Settings, TextEdit; empty = the active app",
                    }
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "desktop_click",
            "description": "Really click a button/link/menu item by its visible name in a Mac app window.",
            "parameters": {
                "type": "object",
                "properties": {
                    "name": {"type": "string"},
                    "app": {"type": "string"},
                    "double": {"type": "boolean"},
                    "right": {"type": "boolean"},
                },
                "required": ["name"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "desktop_type",
            "description": "Type text with the real keyboard into a field (by its name) or the focused field of a Mac app.",
            "parameters": {
                "type": "object",
                "properties": {
                    "text": {"type": "string"},
                    "field": {"type": "string"},
                    "app": {"type": "string"},
                },
                "required": ["text"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "desktop_keys",
            "description": "Press a real key or shortcut in a Mac app, e.g. 'cmd+s', 'cmd+shift+n', 'enter', 'esc', 'cmd+tab', 'f11'.",
            "parameters": {
                "type": "object",
                "properties": {"keys": {"type": "string"}, "app": {"type": "string"}},
                "required": ["keys"],
            },
        },
    },
]
NAMES = {t["function"]["name"] for t in TOOLS}

_RISKY = re.compile(
    r"\b(delete|remove|erase|format|uninstall|install|send|post|publish|submit|buy|pay|purchase|order|"
    r"transfer|empty trash|move to (the )?trash|reset|sign out|log ?out|shut ?down|restart|turn off|"
    r"allow|grant|accept|agree)\b",
    re.I,
)
# Checked after translating Windows habits (see _mac_combo).
_RISKY_KEYS = {
    "cmd+q",
    "cmd+w",
    "cmd+shift+w",
    "cmd+option+w",
    "cmd+delete",
    "cmd+shift+delete",
    "cmd+option+shift+delete",
    "cmd+option+delete",
    "cmd+option+esc",
    "ctrl+cmd+q",
    "cmd+shift+q",
    "delete",
}

_MODS = {
    "cmd": "cmd",
    "command": "cmd",
    "win": "cmd",
    "meta": "cmd",
    "super": "cmd",
    "ctrl": "ctrl",
    "control": "ctrl",
    "alt": "option",
    "opt": "option",
    "option": "option",
    "shift": "shift",
}
_MOD_ORDER = ["ctrl", "cmd", "option", "shift"]

# macOS virtual key codes for keys that aren't plain characters.
_KEYCODES = {
    "enter": 36,
    "return": 36,
    "esc": 53,
    "escape": 53,
    "tab": 48,
    "space": 49,
    "backspace": 51,
    "delete": 117,  # forward delete (Windows' Delete key)
    "del": 117,
    "up": 126,
    "down": 125,
    "left": 123,
    "right": 124,
    "pageup": 116,
    "pagedown": 121,
    "home": 115,
    "end": 119,
}
_KEYCODES.update(
    dict(
        zip(
            [f"f{i}" for i in range(1, 13)],
            [122, 120, 99, 118, 96, 97, 98, 100, 101, 109, 103, 111],
        )
    )
)

# Windows shortcuts the model knows, as the Mac equivalents.
_WINDOWS_COMBOS = {
    "option+f4": "cmd+q",
    "cmd+l": "ctrl+cmd+q",  # Win+L = lock (applied only when it came from "win")
    "option+tab": "cmd+tab",
    "ctrl+alt+delete": "cmd+option+esc",
    "shift+delete": "cmd+option+delete",
}


def _mac_combo(raw: str) -> str:
    """Normalise a combo to Mac form: 'ctrl+s' -> 'cmd+s', 'alt+f4' -> 'cmd+q'."""
    parts = [p for p in raw.strip().lower().replace(" ", "").split("+") if p]
    if not parts:
        return ""
    from_win = "win" in parts
    if parts == ["ctrl", "alt", "delete"] or parts == ["ctrl", "alt", "del"]:
        return "cmd+option+esc"
    mods = {_MODS[p] for p in parts[:-1] if p in _MODS}
    key = parts[-1]
    if key in _MODS:  # e.g. just "shift"
        return _MODS[key]
    key = "delete" if key == "del" else key
    # Ctrl+<letter> on Windows is Cmd+<letter> on a Mac (Ctrl+Tab stays).
    if "ctrl" in mods and "cmd" not in mods and len(key) == 1:
        mods = (mods - {"ctrl"}) | {"cmd"}
    combo = "+".join([m for m in _MOD_ORDER if m in mods] + [key])
    if combo == "cmd+l" and not from_win:
        return combo
    return _WINDOWS_COMBOS.get(combo, combo)


# One JXA script for every action. Arguments arrive as JSON in argv, so nothing
# the model says is ever spliced into code.
_JXA = r"""
function run(argv) {
  const a = JSON.parse(argv[0]);
  const se = Application("System Events");
  const CLICK = ["AXButton","AXLink","AXMenuItem","AXMenuButton","AXRadioButton","AXCheckBox",
    "AXPopUpButton","AXTextField","AXTextArea","AXComboBox","AXTab","AXDisclosureTriangle",
    "AXCell","AXStaticText","AXSearchField","AXSlider","AXIncrementor"];
  const SKIP = ["UltronBar", "Ultron"];
  function proc() {
    if (a.app) {
      const want = a.app.toLowerCase();
      const ps = se.applicationProcesses.whose({backgroundOnly: false})();
      let hit = ps.find(p => p.name().toLowerCase() === want)
             || ps.find(p => p.name().toLowerCase().includes(want));
      return hit || null;
    }
    let p = se.applicationProcesses.whose({frontmost: true})()[0];
    return p || null;
  }
  function label(el) {
    for (const k of ["name", "description", "title"]) {
      try { const v = el[k](); if (v && String(v).trim()) return String(v).trim(); } catch (e) {}
    }
    try { const v = el.value(); if (typeof v === "string" && v.trim()) return v.trim(); } catch (e) {}
    return "";
  }
  function walk(root, out, depth) {
    if (depth > 12 || out.length >= 400) return;
    let kids = [];
    try { kids = root.uiElements(); } catch (e) { return; }
    for (const el of kids) {
      if (out.length >= 400) return;
      let role = "", sub = "";
      try { role = el.role(); } catch (e) {}
      try { sub = el.subrole() || ""; } catch (e) {}
      if (CLICK.includes(role)) {
        const name = label(el);
        let generic = false;
        try { generic = name.toLowerCase() === String(el.roleDescription()).toLowerCase(); } catch (e) {}
        if (name && !generic) out.push({el, name, role: role.replace("AX", ""), secure: sub === "AXSecureTextField"});
      }
      walk(el, out, depth + 1);
    }
  }
  function elements(p) {
    const out = [];
    let wins = [];
    try { wins = p.windows(); } catch (e) {}
    if (wins.length) walk(wins[0], out, 0);
    // Sheets/dialogs sit on the window; the menu bar is useful too, but last.
    if (out.length < 400) { try { walk(p.menuBars[0], out, 9); } catch (e) {} }
    return out;
  }
  function find(p, name) {
    const want = name.toLowerCase().trim();
    const els = elements(p);
    return els.find(e => e.name.toLowerCase() === want)
        || els.find(e => e.name.toLowerCase().includes(want)) || null;
  }
  function focusApp(p) {
    try { p.frontmost = true; } catch (e) {}
    delay(0.15);
  }

  const p = proc();
  if (!p) return JSON.stringify({error: "no_window"});
  const pname = p.name();
  if (!a.app && SKIP.includes(pname)) return JSON.stringify({error: "self"});

  if (a.op === "elements") {
    const seen = new Set(), list = [];
    for (const e of elements(p)) {
      const k = e.name.toLowerCase();
      if (seen.has(k)) continue;
      seen.add(k);
      list.push({name: e.name.slice(0, 60), type: e.role});
      if (list.length >= 80) break;
    }
    return JSON.stringify({app: pname, elements: list});
  }
  if (a.op === "find") {
    const e = find(p, a.name);
    return JSON.stringify(e ? {app: pname, name: e.name, role: e.role, secure: e.secure} : {app: pname, missing: true});
  }
  if (a.op === "click") {
    const e = find(p, a.name);
    if (!e) return JSON.stringify({app: pname, missing: true});
    focusApp(p);
    const acts = (() => { try { return e.el.actions().map(x => x.name()); } catch (err) { return []; } })();
    function act(n) { e.el.actions.byName(n).perform(); }
    if (a.right && acts.includes("AXShowMenu")) act("AXShowMenu");
    else if (a.double && acts.includes("AXOpen")) act("AXOpen");
    else if (acts.includes("AXPress")) { act("AXPress"); if (a.double) act("AXPress"); }
    else se.click(e.el);
    return JSON.stringify({app: pname, clicked: e.name});
  }
  if (a.op === "type") {
    if (a.field) {
      const e = find(p, a.field);
      if (!e) return JSON.stringify({app: pname, missing: true});
      if (e.secure) return JSON.stringify({app: pname, secure: true});
      focusApp(p);
      try { e.el.focused = true; } catch (err) { try { se.click(e.el); } catch (err2) {} }
      delay(0.1);
    } else {
      focusApp(p);
    }
    try {
      const f = p.attributes.byName("AXFocusedUIElement").value();
      if (f && f.subrole() === "AXSecureTextField") return JSON.stringify({app: pname, secure: true});
    } catch (err) {}
    se.keystroke(a.text);
    return JSON.stringify({app: pname, typed: true});
  }
  if (a.op === "keys") {
    focusApp(p);
    const using = (a.mods || []).map(m => ({cmd: "command down", ctrl: "control down", option: "option down", shift: "shift down"})[m]);
    if (a.keycode !== null && a.keycode !== undefined) se.keyCode(a.keycode, {using});
    else se.keystroke(a.key, {using});
    return JSON.stringify({app: pname, pressed: true});
  }
  return JSON.stringify({error: "bad_op"});
}
"""

_PERMISSION_HINT = (
    "macOS blocked that. Allow the app running Ultron in System Settings > Privacy & Security > "
    "Accessibility (and Automation > System Events), then try again."
)


def _jxa(args: dict[str, Any], timeout: int = 30) -> dict[str, Any]:
    r = subprocess.run(
        ["osascript", "-l", "JavaScript", "-e", _JXA, json.dumps(args)],
        capture_output=True,
        text=True,
        timeout=timeout,
    )
    if r.returncode != 0:
        err = r.stderr or ""
        if re.search(r"-1719|-25211|-1743|not allowed|assistive access", err, re.I):
            return {"error": "permission"}
        return {"error": "failed", "detail": err.strip()[:200]}
    try:
        return json.loads(r.stdout.strip() or "{}")
    except json.JSONDecodeError:
        return {"error": "failed", "detail": r.stdout.strip()[:200]}


def _problem(res: dict[str, Any], app: str) -> str | None:
    err = res.get("error")
    if not err:
        return None
    if err == "permission":
        return _PERMISSION_HINT
    if err == "no_window":
        return f"I can't see a window for {app or 'the active app'}. Is it open?"
    if err == "self":
        return (
            "Ultron's own window is in front. Name the app you mean (e.g. app: Safari)."
        )
    return f"That didn't work ({res.get('detail') or err})."


def press_spec(combo: str) -> dict[str, Any]:
    """'cmd+shift+n' -> {"mods": ["cmd","shift"], "key": "n", "keycode": None}."""
    parts = combo.split("+")
    mods, key = [p for p in parts[:-1] if p in _MOD_ORDER], parts[-1]
    if key in _MOD_ORDER:
        raise ValueError(f"Missing a key after {key}")
    if key in _KEYCODES:
        return {"mods": mods, "key": "", "keycode": _KEYCODES[key]}
    if len(key) == 1:
        return {"mods": mods, "key": key, "keycode": None}
    raise ValueError(f"Unknown key: {key}")


# -- tools -------------------------------------------------------------------------


def run(name: str, args: dict[str, Any], said: str) -> Any:
    app = str(args.get("app", "") or "").strip()[:80]
    if app.lower() in {"active", "current", "this", "the active window"}:
        app = ""

    if name == "desktop_keys":
        combo = _mac_combo(str(args.get("keys", "")))
        if not combo:
            return "Which key should I press?"
        try:
            press_spec(combo)
        except ValueError as exc:
            return str(exc)
        if combo in _RISKY_KEYS:
            return {
                "confirm": f"I'm about to press {combo} in {app or 'the active app'}. That can close or delete "
                "things. Say yes to press it, or cancel.",
                "action": "keys",
                "args": {"keys": combo, "app": app},
            }
        return execute("keys", {"keys": combo, "app": app})

    if name == "desktop_elements":
        res = _jxa({"op": "elements", "app": app})
        problem = _problem(res, app)
        if problem:
            return problem
        # untrusted, like a web page
        return {
            "page": {"window": res.get("app", app), "elements": res.get("elements", [])}
        }

    if name == "desktop_click":
        target = str(args.get("name", "")).strip()[:100]
        if not target:
            return "What should I click?"
        res = _jxa({"op": "find", "app": app, "name": target})
        problem = _problem(res, app)
        if problem:
            return problem
        where = res.get("app", app)
        if res.get("missing"):
            return f"I couldn't find “{target}” in {where}. Try desktop_elements to see what's there."
        payload = {
            "name": target,
            "app": where,
            "double": bool(args.get("double")),
            "right": bool(args.get("right")),
        }
        if _RISKY.search(res.get("name") or target):
            return {
                "confirm": f"I'm about to click “{res.get('name')}” in {where}. That may delete, send, buy, install "
                "or change something. Say yes to click it, or cancel.",
                "action": "click",
                "args": payload,
            }
        return execute("click", payload)

    if name == "desktop_type":
        text = str(args.get("text", ""))[:2000]
        field = str(args.get("field", "") or "").strip()[:100]
        if re.search(r"pass(word|code)|\bpin\b|otp|cvv|card number", field, re.I):
            return "I don't type passwords, PINs, codes or card numbers. Please type that yourself."
        res = _jxa({"op": "type", "app": app, "field": field, "text": text}, timeout=60)
        problem = _problem(res, app)
        if problem:
            return problem
        where = res.get("app", app)
        if res.get("missing"):
            return f"I couldn't find a field called {field} in {where}."
        if res.get("secure"):
            return "That's a password field, so I won't type into it. Please type it yourself."
        return f"Typed into {field or where}."

    return f"Unknown desktop tool {name}"


def execute(action: str, args: dict[str, Any]) -> str:
    app = str(args.get("app", "") or "")
    if action == "keys":
        spec = press_spec(args["keys"])
        res = _jxa({"op": "keys", "app": app, **spec})
        problem = _problem(res, app)
        if problem:
            return problem
        where = res.get("app")
        return f"Pressed {args['keys']}" + (f" in {where}." if where else ".")
    if action == "click":
        res = _jxa(
            {
                "op": "click",
                "app": app,
                "name": args["name"],
                "double": bool(args.get("double")),
                "right": bool(args.get("right")),
            }
        )
        problem = _problem(res, app)
        if problem:
            return problem
        if res.get("missing"):
            return f"“{args['name']}” is no longer there."
        return f"Clicked “{res.get('clicked')}” in {res.get('app', app)}."
    return f"Unknown desktop action {action}"

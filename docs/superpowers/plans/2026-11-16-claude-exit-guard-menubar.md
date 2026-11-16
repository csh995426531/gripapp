# Claude Exit Guard Menubar Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Build a lightweight Python menubar app that owns the SOCKS exit-guard lifecycle and shows ALLOW/DENY history with live exit IP, right-edge docked panel, and auto-open on DENY.

**Architecture:** Extract JSONL event I/O into a small module; teach the existing SOCKS proxy to append events on ALLOW/DENY and expose start/stop for in-process use; run a rumps/PyObjC menubar that starts the guard thread on launch, tails `events.jsonl`, docks a panel to the right screen edge, and stops the guard on quit. Replace the standalone proxy LaunchAgent with one that starts the menubar.

**Tech Stack:** Python 3, rumps (menu bar), PyObjC/AppKit (floating NSPanel), existing `claude-exit-guard-proxy.py` / `policy.py` / `ctl`, pytest for event helpers.

**Code root:** `/Users/csh/.claude/hooks/` (runtime). Design/plan docs live in the `grip` repo under `docs/superpowers/`.

**Spec:** `docs/superpowers/specs/2026-11-16-claude-exit-guard-menubar-design.md`

---

## File map

| File | Responsibility |
|------|----------------|
| `~/.claude/hooks/claude-exit-guard-events.py` | Append / rotate / load JSONL events |
| `~/.claude/hooks/tests/test_events.py` | Unit tests for events module |
| `~/.claude/hooks/claude-exit-guard-proxy.py` | Emit events; expose `GuardServer` start/stop for menubar |
| `~/.claude/hooks/claude-exit-guard-menubar.py` | Menu bar icon, right-docked panel, lifecycle |
| `~/.claude/hooks/claude-exit-guard-ctl` | Drive menubar LaunchAgent instead of bare proxy |
| `~/Library/LaunchAgents/com.csh.claude-exit-guard-menubar.plist` | Autostart menubar |
| Bootout old `com.csh.claude-exit-guard-proxy` | Avoid double bind on `:17999` |

---

### Task 1: Events module (append + rotate + load)

**Files:**
- Create: `/Users/csh/.claude/hooks/claude-exit-guard-events.py`
- Create: `/Users/csh/.claude/hooks/tests/test_events.py`

- [ ] **Step 1: Write the failing tests**

```python
# /Users/csh/.claude/hooks/tests/test_events.py
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import claude_exit_guard_events as ev  # will rename import after module path

# Prefer importlib if filename has hyphens — load via importlib.util in test helper.
```

Use hyphen-safe loader:

```python
# /Users/csh/.claude/hooks/tests/test_events.py
from __future__ import annotations

import importlib.util
import json
from pathlib import Path

HOOK = Path(__file__).resolve().parents[1]


def load_events_mod():
    path = HOOK / "claude-exit-guard-events.py"
    spec = importlib.util.spec_from_file_location("claude_exit_guard_events", path)
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(mod)
    return mod


def test_append_and_load_last(tmp_path, monkeypatch):
    mod = load_events_mod()
    path = tmp_path / "events.jsonl"
    monkeypatch.setattr(mod, "EVENTS_FILE", path)
    mod.append_event(
        action="ALLOW",
        dest="claude.ai:443",
        exit_ip="179.255.138.40",
        country="US",
        account="other",
        detail="ok",
    )
    rows = mod.load_recent(10)
    assert len(rows) == 1
    assert rows[0]["action"] == "ALLOW"
    assert rows[0]["exit_ip"] == "179.255.138.40"
    assert "ts" in rows[0]


def test_rotate_keeps_last_2000(tmp_path, monkeypatch):
    mod = load_events_mod()
    path = tmp_path / "events.jsonl"
    monkeypatch.setattr(mod, "EVENTS_FILE", path)
    monkeypatch.setattr(mod, "MAX_LINES", 50)
    monkeypatch.setattr(mod, "KEEP_LINES", 20)
    monkeypatch.setattr(mod, "MAX_BYTES", 10_000_000)
    for i in range(60):
        mod.append_event(
            action="ALLOW",
            dest=f"h{i}:443",
            exit_ip="1.2.3.4",
            country="US",
            account="other",
            detail=str(i),
        )
    rows = mod.load_recent(1000)
    assert len(rows) == 20
    assert rows[-1]["detail"] == "59"
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `cd /Users/csh/.claude/hooks && python3 -m pytest tests/test_events.py -v`  
Expected: FAIL (module missing or import error)

- [ ] **Step 3: Implement events module**

```python
# /Users/csh/.claude/hooks/claude-exit-guard-events.py
#!/usr/bin/env python3
from __future__ import annotations

import json
import threading
import time
from pathlib import Path
from typing import Any

HOOK_DIR = Path(__file__).resolve().parent
EVENTS_FILE = HOOK_DIR / "cache" / "events.jsonl"
MAX_BYTES = 2 * 1024 * 1024
MAX_LINES = 5000
KEEP_LINES = 2000

_lock = threading.Lock()


def append_event(
    *,
    action: str,
    dest: str,
    exit_ip: str | None = None,
    country: str | None = None,
    account: str | None = None,
    detail: str | None = None,
) -> None:
    row: dict[str, Any] = {
        "ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "action": action,
        "dest": dest,
        "exit_ip": exit_ip or "",
        "country": country or "",
        "account": account or "",
        "detail": detail or "",
    }
    line = json.dumps(row, ensure_ascii=False) + "\n"
    with _lock:
        EVENTS_FILE.parent.mkdir(parents=True, exist_ok=True)
        with EVENTS_FILE.open("a", encoding="utf-8") as f:
            f.write(line)
        _maybe_rotate_unlocked()


def _maybe_rotate_unlocked() -> None:
    if not EVENTS_FILE.exists():
        return
    size = EVENTS_FILE.stat().st_size
    raw = EVENTS_FILE.read_text(encoding="utf-8", errors="replace").splitlines()
    if size < MAX_BYTES and len(raw) <= MAX_LINES:
        return
    keep = raw[-KEEP_LINES:]
    EVENTS_FILE.write_text("\n".join(keep) + ("\n" if keep else ""), encoding="utf-8")


def load_recent(n: int = 500) -> list[dict[str, Any]]:
    if not EVENTS_FILE.exists():
        return []
    with _lock:
        lines = EVENTS_FILE.read_text(encoding="utf-8", errors="replace").splitlines()
    out: list[dict[str, Any]] = []
    for line in lines[-n:]:
        line = line.strip()
        if not line:
            continue
        try:
            out.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return out
```

- [ ] **Step 4: Run tests to verify they pass**

Run: `cd /Users/csh/.claude/hooks && python3 -m pytest tests/test_events.py -v`  
Expected: PASS

- [ ] **Step 5: Commit note**

Hooks live outside `grip`; if committing only docs in grip, skip code commit here or copy a mirror later. Prefer leaving hooks uncommitted to grip unless a hooks submodule exists. Record in plan checklist as done locally.

---

### Task 2: Proxy emits events + GuardServer API

**Files:**
- Modify: `/Users/csh/.claude/hooks/claude-exit-guard-proxy.py`

- [ ] **Step 1: Add event emit on ALLOW/DENY**

Near existing `log(f"DENY ...")` / `log(f"ALLOW ...")` in `handle_client`:

```python
# after loading policy / ensure_ok result
# import events module via importlib (same pattern as policy_mod)

def _emit(action, dest, detail, pol=None, exit_ip="", country=""):
    try:
        events_mod.append_event(
            action=action,
            dest=dest,
            exit_ip=exit_ip,
            country=country,
            account=(pol or {}).get("account_id") or (pol or {}).get("account"),
            detail=detail,
        )
    except Exception:
        pass
```

On DENY: `_emit("DENY", f"{addr}:{port}", detail, pol=policy_mod.resolve_policy())`  
On ALLOW: parse `exit_ip` / country from `detail` when possible, or pass from `ensure_ok` by changing it to return richer info.

Prefer changing `ensure_ok` return to `(ok, detail, meta)` where `meta` is `{"exit_ip","country","account"}` filled in `run_inner_check` on success and on failure leave exit_ip empty.

Minimal approach without big refactor: regex/`ip=` from detail string for ALLOW; DENY only detail/reason.

- [ ] **Step 2: Expose start/stop for in-process use**

Refactor `serve()` into:

```python
class GuardServer:
    def __init__(self, cfg: dict[str, str] | None = None):
        self.cfg = cfg or load_env()
        self._sock: socket.socket | None = None
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()

    @property
    def running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def start(self) -> None:
        if self.running:
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def stop(self, timeout: float = 2.0) -> None:
        self._stop.set()
        if self._sock:
            try:
                self._sock.close()
            except OSError:
                pass
        if self._thread:
            self._thread.join(timeout=timeout)
        self._thread = None
        self._sock = None

    def _run(self) -> None:
        cfg = self.cfg
        bind = cfg.get("BIND", "127.0.0.1")
        port = int(cfg["GUARD_PORT"])
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind((bind, port))
        sock.listen(128)
        sock.settimeout(0.5)
        self._sock = sock
        log(f"listen {bind}:{port} ...")
        while not self._stop.is_set():
            try:
                conn, _ = sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            threading.Thread(target=handle_client, args=(conn, cfg), daemon=True).start()
        try:
            sock.close()
        except OSError:
            pass
```

Keep `main()`: if no `--check-once`, `GuardServer().start()` then join forever (CLI standalone still works for debug).

- [ ] **Step 3: Smoke test emit**

Run:  
`python3 /Users/csh/.claude/hooks/claude-exit-guard-proxy.py --check-once`  
Then manually call a tiny script that imports GuardServer, starts it, curls via socks to 17999 once (optional).  
At minimum: unit-call `append_event` already tested; after one real DENY/ALLOW through guard, `tail -1 ~/.claude/hooks/cache/events.jsonl` shows JSON.

- [ ] **Step 4: Mark task complete locally**

---

### Task 3: Menubar app skeleton (icon + lifecycle)

**Files:**
- Create: `/Users/csh/.claude/hooks/claude-exit-guard-menubar.py`

- [ ] **Step 1: Ensure dependency**

Run: `python3 -c "import rumps"`  
If fail: `pip3 install rumps pyobjc-framework-Cocoa` (user machine).

- [ ] **Step 2: Implement menubar skeleton**

```python
#!/usr/bin/env python3
"""Claude exit-guard menubar: owns GuardServer lifecycle + status UI."""
from __future__ import annotations

import importlib.util
import sys
import threading
from pathlib import Path

import rumps

HOOK = Path(__file__).resolve().parent


def _load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(mod)
    return mod


proxy = _load("proxy", HOOK / "claude-exit-guard-proxy.py")
events = _load("events", HOOK / "claude-exit-guard-events.py")
policy = _load("policy", HOOK / "claude-exit-guard-policy.py")


class GuardApp(rumps.App):
    def __init__(self):
        super().__init__("●", quit_button=None)
        self.guard = proxy.GuardServer()
        self.status = "gray"  # gray|green|red
        self.pinned = False
        self.menu = [
            rumps.MenuItem("打开面板", callback=self.open_panel),
            rumps.MenuItem("开/关守卫", callback=self.toggle_guard),
            rumps.MenuItem("测一次", callback=self.check_once),
            rumps.MenuItem("钉住面板", callback=self.toggle_pin),
            rumps.separator,
            rumps.MenuItem("退出", callback=self.quit_app),
        ]
        self._timer = rumps.Timer(self.poll_events, 1.0)
        self._timer.start()
        self.guard.start()
        self.set_status("green")

    def set_status(self, kind: str):
        self.status = kind
        # green / red / gray bullet
        self.title = {"green": "●", "red": "●", "gray": "○"}.get(kind, "○")
        # Prefer attributed title colors via PyObjC if rumps allows; else change glyph.

    def toggle_guard(self, _):
        if self.guard.running:
            self.guard.stop()
            self.set_status("gray")
        else:
            self.guard.start()
            self.set_status("green")

    def check_once(self, _):
        cfg = proxy.load_env()
        ok, detail = proxy.ensure_ok(cfg)
        rumps.notification("Claude 出口守卫", "", ("OK " if ok else "FAIL ") + detail[:120])

    def open_panel(self, _):
        # Task 4 fills this
        pass

    def toggle_pin(self, sender):
        self.pinned = not self.pinned
        sender.state = "取消钉住" if self.pinned else "钉住面板"
        self.open_panel(None)

    def poll_events(self, _):
        rows = events.load_recent(1)
        if not self.guard.running:
            self.set_status("gray")
            return
        if rows and rows[-1].get("action") == "DENY":
            self.set_status("red")
            self.open_panel(None)  # auto-open; debounce in Task 4
        elif rows and rows[-1].get("action") == "ALLOW":
            self.set_status("green")

    def quit_app(self, _):
        try:
            self.guard.stop()
        finally:
            rumps.quit_application()


if __name__ == "__main__":
    GuardApp().run()
```

- [ ] **Step 3: Manual smoke**

Stop old LaunchAgent proxy first:  
`launchctl bootout gui/$(id -u)/com.csh.claude-exit-guard-proxy`  

Run: `python3 /Users/csh/.claude/hooks/claude-exit-guard-menubar.py`  
Expected: menu bar glyph appears; `nc -z 127.0.0.1 17999` succeeds; Quit → port down.

---

### Task 4: Right-docked floating panel + history

**Files:**
- Modify: `/Users/csh/.claude/hooks/claude-exit-guard-menubar.py`

- [ ] **Step 1: Implement NSPanel docked to right edge**

Use AppKit:

```python
from AppKit import (
    NSPanel, NSBorderlessWindowMask, NSBackingStoreBuffered,
    NSColor, NSScreen, NSTextView, NSScrollView, NSMakeRect,
    NSFloatingWindowLevel, NSView, NSButton, NSFont,
)
import objc

PANEL_W = 360
PANEL_H = 520

def screen_right_frame(height=PANEL_H, width=PANEL_W, y_offset=None):
    screen = NSScreen.mainScreen().visibleFrame()
    # Cocoa origin bottom-left
    x = screen.origin.x + screen.size.width - width - 8
    if y_offset is None:
        y = screen.origin.y + (screen.size.height - height) / 2
    else:
        y = y_offset
    return NSMakeRect(x, y, width, height)
```

Create borderless or titled utility panel, `setLevel_(NSFloatingWindowLevel)`, `setMovableByWindowBackground_(True)`. On move end (or timer), snap `x` back to right edge; keep user `y`.

Panel contents (NSTextView or NSTableView simplified as monospace text for v1):

- Header lines: account / last IP / guard on-off  
- Body: last 500 events formatted  
- Buttons: already in rumps menu for v1 OR NSButton row calling same callbacks  

**DENY auto-open debounce:** remember `last_deny_ts` shown; only auto-orderFront if new DENY ts > last shown.

**Pin:** if pinned, `orderFront` stays; if not pinned, clicking outside may resign — for v1 keep panel until user closes via menu 「关闭面板」.

- [ ] **Step 2: Manual UI check**

- Panel appears on right edge  
- Drag vertically; release → still right-docked  
- Trigger DENY (temporarily wrong `expected_ip` in policies) → panel auto shows reason  
- Restore policy  

---

### Task 5: LaunchAgent + ctl alignment

**Files:**
- Create: `/Users/csh/Library/LaunchAgents/com.csh.claude-exit-guard-menubar.plist`
- Modify: `/Users/csh/.claude/hooks/claude-exit-guard-ctl`
- Bootout: `com.csh.claude-exit-guard-proxy`

- [ ] **Step 1: Write menubar plist**

```xml
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key>
  <string>com.csh.claude-exit-guard-menubar</string>
  <key>ProgramArguments</key>
  <array>
    <string>/usr/bin/env</string>
    <string>python3</string>
    <string>/Users/csh/.claude/hooks/claude-exit-guard-menubar.py</string>
  </array>
  <key>RunAtLoad</key>
  <true/>
  <key>KeepAlive</key>
  <true/>
  <key>WorkingDirectory</key>
  <string>/Users/csh/.claude/hooks</string>
  <key>StandardOutPath</key>
  <string>/Users/csh/.claude/hooks/cache/menubar.stdout.log</string>
  <key>StandardErrorPath</key>
  <string>/Users/csh/.claude/hooks/cache/menubar.stderr.log</string>
</dict>
</plist>
```

- [ ] **Step 2: Switch agents**

```bash
launchctl bootout "gui/$(id -u)/com.csh.claude-exit-guard-proxy" 2>/dev/null || true
launchctl bootstrap "gui/$(id -u)" "$HOME/Library/LaunchAgents/com.csh.claude-exit-guard-menubar.plist"
launchctl kickstart -k "gui/$(id -u)/com.csh.claude-exit-guard-menubar"
```

Expected: menubar up; only one listener on 17999.

- [ ] **Step 3: Update ctl**

Point `launch_restart` / `on` / `off --stop` at `com.csh.claude-exit-guard-menubar` label and plist path.  
`off --stop` bootouts menubar (stops guard).  
`on` bootstraps menubar.  
`status` still prints resolve_policy + ports + check-once.

- [ ] **Step 4: End-to-end checklist (spec success criteria)**

1. Menubar open → Claude traffic ALLOW with correct IP in `events.jsonl`  
2. Wrong expected_ip → DENY, red icon, panel auto-open  
3. Quit menubar → `nc -z 127.0.0.1 17999` fails  
4. Pin + right dock works  

- [ ] **Step 5: Update design status line in spec (optional)**

Set spec status to 「实现中/已落地」 when done. Commit doc changes in `grip` repo.

---

## Spec coverage check

| Spec item | Task |
|-----------|------|
| Lightweight Python menubar | Task 3–4 |
| Menubar owns guard lifecycle | Task 2–3, 5 |
| Icon colors only | Task 3 |
| Right-edge dock + pin | Task 4 |
| Auto-open on DENY | Task 4 |
| Persistent JSONL history | Task 1–2, 4 |
| on/off / check once / quit | Task 3 |
| No account switch in panel | N/A (omitted) |
| LaunchAgent single entry | Task 5 |
| ctl alignment | Task 5 |

## Placeholder / consistency review

- Event field name unified as `detail`  
- `GuardServer.start/stop/running` used by menubar and ctl  
- Ports remain `17999` / `17998`  
- No Swift path  

---

# Claude Exit Guard (vendored snapshot)

Runtime lives at `/Users/csh/work/self/claude-exit-guard/` (LaunchAgent `com.csh.hud-panel`).

This directory mirrors the SOCKS guard fixes that must stay versioned with grip docs:

- Close client/upstream on every non-pipe exit path (stop `CLOSE_WAIT` storms)
- Short negative cache after failed exit checks (stop ensure_ok stampede)
- Concurrent handler cap
- DNS `:53` skips exit probing (follow positive cache only)
- Preflight timeout copy distinguishes congestion vs true bypass

Apply by copying `claude-exit-guard-proxy.py` into the runtime tree and restarting the HUD LaunchAgent.

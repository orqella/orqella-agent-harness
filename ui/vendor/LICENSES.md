# Bundled markdown renderer

`markdown.js` is a self-contained browser bundle used by Agent Harness.

- **marked 18.3.0** — MIT — https://github.com/markedjs/marked
  See `marked-LICENSE.txt`.
- **DOMPurify 3.5.0** — MPL-2.0 OR Apache-2.0 — https://github.com/cure53/DOMPurify
  This build uses the Apache-2.0 option. See `DOMPurify-LICENSE.txt`.

The bundle exposes `window.OrqellaMarkdown.render(text)` and sanitizes the
rendered HTML with DOMPurify. Regenerate it with esbuild from an entry that
imports `marked` and `dompurify` and sets `window.OrqellaMarkdown`; keep this
notice with the generated file.

# Bundled terminal renderer

`xterm.js` and its addons are vendored under `xterm/` for the Agent Harness
embedded TUI. They are loaded only when a TUI startup destination is active.

- **xterm.js 5.5.0** — MIT — https://github.com/xtermjs/xterm.js
  See `xterm/LICENSE`.
- **addon-fit, addon-web-links, addon-unicode11** — MIT — the same repository.
  See the matching `LICENSE.*` files.

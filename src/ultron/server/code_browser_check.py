"""Load a local web page headlessly and print its JS errors as JSON lines.

Run by code_pipeline as: uv run --with playwright python -I code_browser_check.py <file-url> [keys]
Prints one JSON object per line: {"type": "pageerror"|"console"|"requestfailed", ...}.
Uses the installed Google Chrome when there is one, else Playwright's Chromium.
"""

import json
import sys

from playwright.sync_api import sync_playwright

CANVAS_JS = """() => [...document.querySelectorAll('canvas')].filter(c => c.width && c.height).map(c => {
  let colors = new Set(), sig = 0;
  try {
    const ctx = c.getContext('2d');
    const d = ctx.getImageData(0, 0, c.width, c.height).data;
    const step = Math.max(1, Math.floor(c.width * c.height / 4000)) * 4;
    for (let i = 0; i < d.length; i += step) {
      const v = (d[i] << 16) | (d[i + 1] << 8) | d[i + 2];
      colors.add(v); sig = (sig * 31 + v + d[i + 3]) | 0;
    }
  } catch (e) { colors.add(1); colors.add(2); sig = -1; }  // WebGL/tainted: can't read, assume fine
  return {id: c.id || '', colors: colors.size, sig};
})"""


def canvases(page):
    try:
        return page.evaluate(CANVAS_JS)
    except Exception:
        return []


def main() -> None:
    url = sys.argv[1]
    with sync_playwright() as p:
        try:
            browser = p.chromium.launch(channel="chrome", headless=True)
        except Exception:
            browser = p.chromium.launch(headless=True)
        page = browser.new_page(viewport={"width": 1100, "height": 760})

        def emit(**kw):
            print(json.dumps(kw), flush=True)

        page.on(
            "pageerror",
            lambda e: emit(type="pageerror", text=str(e), stack=(e.stack or "")[:1500]),
        )
        page.on(
            "console",
            lambda m: (
                m.type == "error"
                and emit(
                    type="console",
                    text=m.text,
                    url=(m.location or {}).get("url", ""),
                    line=(m.location or {}).get("lineNumber", 0),
                )
            ),
        )
        page.on(
            "requestfailed",
            lambda r: (
                r.url.startswith("file:")
                and emit(type="requestfailed", text=f"could not load {r.url}")
            ),
        )
        page.goto(url, wait_until="load", timeout=15000)
        page.wait_for_timeout(1200)
        before = canvases(page)
        # Poke it like a user would: click the middle, press common keys.
        try:
            page.mouse.click(550, 380)
            for k in (
                "Enter",
                "Space",
                "ArrowUp",
                "ArrowRight",
                "ArrowDown",
                "ArrowLeft",
                "KeyW",
                "KeyA",
            ):
                page.keyboard.press(k)
                page.wait_for_timeout(80)
            buttons = page.locator("button:visible")
            for i in range(min(buttons.count(), 4)):
                try:
                    buttons.nth(i).click(timeout=800)
                except Exception:
                    pass
        except Exception:
            pass
        page.wait_for_timeout(700)
        mid = canvases(page)
        page.wait_for_timeout(900)
        after = canvases(page)
        for i, c in enumerate(after):
            emit(
                type="canvas",
                id=c["id"],
                blank=c["colors"] <= 1,
                blank_at_start=(before[i]["colors"] <= 1) if i < len(before) else True,
                changed=c["sig"] != (mid[i]["sig"] if i < len(mid) else None)
                or c["sig"] != (before[i]["sig"] if i < len(before) else None),
            )
        body = page.evaluate(
            "document.body ? document.body.innerText.trim().length + document.querySelectorAll('canvas,svg,img,button,input').length : 0"
        )
        emit(type="summary", visible=body)
        browser.close()


if __name__ == "__main__":
    main()

// WCAG 1.4.12: exercise user text spacing without relaxing application CSP.
import assert from "node:assert/strict";

export async function checkTextSpacing(page, name, report) {
  const original = page.viewportSize();
  const styles = await page.evaluateHandle(() => {
    const saved = [];
    for (const element of document.querySelectorAll("body, body *")) {
      if (!(element instanceof HTMLElement) || element.closest(".sr-only, [hidden]")) continue;
      if (["SCRIPT", "STYLE", "NOSCRIPT"].includes(element.tagName)) continue;
      saved.push({element, style:element.getAttribute("style")});
      element.style.setProperty("line-height", "1.5", "important");
      element.style.setProperty("letter-spacing", "0.12em", "important");
      element.style.setProperty("word-spacing", "0.16em", "important");
      if (element.tagName === "P") element.style.setProperty("margin-bottom", "2em", "important");
    }
    return saved;
  });
  try {
    for (const width of [1280, 320]) {
      await page.setViewportSize({width,height:900});
      const result = await page.evaluate(() => {
        const visible = element => element.getClientRects().length > 0 &&
          getComputedStyle(element).visibility === "visible" &&
          !element.closest(".sr-only, [hidden]");
        const clipped = [...document.querySelectorAll("button, a.button, .pill, .mode, h1, h2, h3")]
          .filter(el => visible(el) && el.clientWidth > 0 && el.clientHeight > 0)
          .filter(el => el.scrollHeight > el.clientHeight + 2 ||
            (!el.closest(".table-scroll") && el.scrollWidth > el.clientWidth + 2))
          .map(el => el.tagName + "." + (el.className || ""));
        return {width:innerWidth, documentWidth:document.documentElement.scrollWidth,
          bodyWidth:document.body.scrollWidth, clipped};
      });
      report.push({name:name+"-text-spacing",kind:"text-spacing",viewport:page.viewportSize(),...result});
      assert(result.documentWidth <= result.width + 2 && result.bodyWidth <= result.width + 2,
        name + ": user text spacing introduced page overflow at " + width);
      assert.deepEqual(result.clipped, [], name + ": user text spacing clipped content or controls");
      assert(await page.getByRole("main").isVisible(), name + ": main content unavailable");
    }
  } finally {
    await page.evaluate(saved => {
      for (const {element,style} of saved) {
        if (style === null) element.removeAttribute("style");
        else element.setAttribute("style", style);
      }
    }, styles);
    await styles.dispose();
    await page.setViewportSize(original);
  }
}

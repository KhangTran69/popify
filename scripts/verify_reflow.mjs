// Test page-level reflow without hiding overflow or forbidding scrollable data tables.
import assert from "node:assert/strict";

export async function checkReflow(page, name, report, scan) {
  const original = page.viewportSize();
  try {
    await page.setViewportSize({width:320,height:800});
    const dimensions = await page.evaluate(() => ({
      width:innerWidth,
      documentWidth:document.documentElement.scrollWidth,
      bodyWidth:document.body.scrollWidth
    }));
    assert(dimensions.documentWidth <= dimensions.width + 2 &&
      dimensions.bodyWidth <= dimensions.width + 2, name + ": page-level horizontal overflow at 320 CSS pixels");
    assert(await page.getByRole("main").isVisible(), name + ": main landmark unavailable");
    report.push({name:name+"-reflow",kind:"layout",viewport:page.viewportSize(),reflow:dimensions});
    await scan(page, name+"-320-axe");
  } finally {
    await page.setViewportSize(original);
  }
}

// Check actual keyboard focus against the viewport and overlapping content.
import assert from "node:assert/strict";

export async function checkFocusNotObscured(page, name, report) {
  const visible = await page.evaluate(() => {
    const element = document.activeElement;
    if (!element || element === document.body) return false;
    const width = document.documentElement.clientWidth;
    const height = document.documentElement.clientHeight;
    for (const rect of element.getClientRects()) {
      const left = Math.max(rect.left, 0), right = Math.min(rect.right, width);
      const top = Math.max(rect.top, 0), bottom = Math.min(rect.bottom, height);
      if (right <= left || bottom <= top) continue;
      for (const x of [0.15, 0.5, 0.85]) {
        for (const y of [0.15, 0.5, 0.85]) {
          const hit = document.elementFromPoint(
            left + x * (right - left), top + y * (bottom - top)
          );
          if (hit && element.contains(hit)) return true;
        }
      }
    }
    return false;
  });
  assert(visible, name + ": keyboard focus is outside the viewport or obscured");
  report.push({name, kind:"keyboard-focus", viewport:page.viewportSize(), visible});
}

export async function checkShortSidebar(page, name, report) {
  const original = page.viewportSize();
  const sidebar = page.locator(".sidebar");
  const logout = sidebar.locator("button.logout");
  try {
    await page.setViewportSize({width:1280,height:420});
    await sidebar.evaluate(el => { el.scrollTop = 0; });
    await sidebar.locator("nav a").first().focus();
    let stops = 0;
    for (; stops < 30; stops++) {
      assert(await sidebar.evaluate(el => el.contains(document.activeElement)),
        name + ": focus left navigation before the sign-out control");
      await checkFocusNotObscured(page, name + "-stop-" + stops, report);
      if (await logout.evaluate(el => el === document.activeElement)) break;
      await page.keyboard.press("Tab");
    }
    assert(stops < 30, name + ": sign-out not reachable by Tab");
    assert(await sidebar.evaluate(el => el.scrollTop > 0),
      name + ": short navigation did not scroll to its final focused control");
    report.push({name, kind:"short-sidebar", viewport:page.viewportSize(), tabStops:stops+1});
  } finally {
    await page.setViewportSize(original);
    await sidebar.evaluate(el => { el.scrollTop = 0; });
  }
}

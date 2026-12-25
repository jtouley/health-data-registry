// The pages in site/ pass axe's WCAG 2.1 AA rules, in light and dark, and don't scroll sideways at 320 px.
// Uses the runner's installed Chrome. Run from this folder: npm ci && node axe.mjs
import AxeBuilder from "@axe-core/playwright";
import { chromium } from "playwright-core";
import { readdirSync } from "node:fs";
import { fileURLToPath, pathToFileURL } from "node:url";
import path from "node:path";

const site = fileURLToPath(new URL("../../site/", import.meta.url));
const browser = await chromium.launch({ channel: "chrome" });
let failed = 0;
for (const name of readdirSync(site).filter((f) => f.endsWith(".html"))) {
  for (const colorScheme of ["light", "dark"]) {
    for (const width of [320, 1280]) {
      const context = await browser.newContext({ colorScheme, viewport: { width, height: 800 } });
      const page = await context.newPage();
      await page.goto(pathToFileURL(path.join(site, name)).href);
      // Folded answers are checked open.
      await page.locator("details").evaluateAll((all) => all.forEach((d) => (d.open = true)));
      const styled = await page.evaluate(() => getComputedStyle(document.body).maxWidth !== "none");
      const wide = await page.evaluate(() => document.documentElement.scrollWidth > window.innerWidth);
      const { violations } = await new AxeBuilder({ page })
        .withTags(["wcag2a", "wcag2aa", "wcag21a", "wcag21aa", "best-practice"])
        .analyze();
      const where = `${name} ${colorScheme} ${width}px`;
      if (!styled) console.log(`${where}: the style sheet did not load`);
      if (wide) console.log(`${where}: scrolls sideways`);
      for (const v of violations) {
        console.log(`${where}: ${v.id}: ${v.help} (${v.nodes.map((n) => n.target.join(" ")).join(", ")})`);
      }
      failed += violations.length + (wide ? 1 : 0) + (styled ? 0 : 1);
      await context.close();
    }
  }
}
await browser.close();
console.log(failed ? `${failed} problem(s)` : "no problems");
process.exit(failed ? 1 : 0);

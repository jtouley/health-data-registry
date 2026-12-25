// The pages in site/ pass axe's WCAG 2.1 AA rules in light and dark, don't scroll sideways at 320 or 390 px, and
// load without an error or a missing file. Screenshots are kept in screenshots/ for a person to open.
// Uses the runner's installed Chrome. Run from this folder: npm ci && node axe.mjs
import AxeBuilder from "@axe-core/playwright";
import { chromium } from "playwright-core";
import { mkdirSync, readdirSync } from "node:fs";
import { fileURLToPath, pathToFileURL } from "node:url";
import path from "node:path";

const site = fileURLToPath(new URL("../../site/", import.meta.url));
const shots = fileURLToPath(new URL("screenshots/", import.meta.url));
mkdirSync(shots, { recursive: true });
const browser = await chromium.launch({ channel: "chrome" });
let failed = 0;
for (const name of readdirSync(site).filter((f) => f.endsWith(".html"))) {
  for (const colorScheme of ["light", "dark"]) {
    for (const width of [320, 390, 1280]) {
      const context = await browser.newContext({ colorScheme, viewport: { width, height: 800 } });
      const page = await context.newPage();
      const errors = [];
      page.on("pageerror", (e) => errors.push(`page error: ${e.message}`));
      page.on("console", (m) => m.type() === "error" && errors.push(`console: ${m.text()}`));
      page.on("requestfailed", (r) => errors.push(`missing file: ${r.url()}`));
      await page.goto(pathToFileURL(path.join(site, name)).href);
      await page.screenshot({ path: `${shots}${name}-${colorScheme}-${width}.png`, fullPage: true });
      // What the load itself raised: axe then fetches the style sheet, which the pages' own policy refuses.
      const loadErrors = [...errors];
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
      for (const e of loadErrors) console.log(`${where}: ${e}`);
      failed += loadErrors.length + violations.length + (wide ? 1 : 0) + (styled ? 0 : 1);
      await context.close();
    }
  }
}
await browser.close();
console.log(failed ? `${failed} problem(s)` : "no problems");
process.exit(failed ? 1 : 0);

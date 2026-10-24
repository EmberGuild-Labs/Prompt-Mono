// Renders specimen/specimen.html to specimen/specimen.png using Playwright.
const path = require('path');
const { chromium } = require('playwright');
(async () => {
  const root = path.resolve(__dirname, '..');
  const browser = await chromium.launch();
  const page = await browser.newPage({ viewport: { width: 1200, height: 800 } });
  await page.goto('file://' + path.join(root, 'specimen', 'specimen.html'));
  await page.evaluate(() => document.fonts.ready);
  await page.screenshot({ path: path.join(root, 'specimen', 'specimen.png'), fullPage: true });
  await browser.close();
})();

// Export the Recovery and Resilience Scoreboard's "100 largest final
// recipients per country" table, the source of src/etl/load_rrf_recipients.
//
// The table is a Qlik object with no download URL; its "Export all" button
// is the only bulk export, so a headless browser clicks it and keeps the
// file. Member states update the list twice a year.
//
//   NODE_PATH=/config/repos/fontem-smoke-tests/node_modules \
//     node scripts/rrf_top100_export.cjs src/etl/data/rrf
//
// writes src/etl/data/rrf/rrf_top100_<today>.xlsx; the loader reads the
// newest dated file there. Commit it; the dated file is the source of record.
const { chromium } = require('playwright');
const path = require('path');

const PAGE = 'https://ec.europa.eu/economy_finance/recovery-and-resilience-scoreboard/'
  + 'disbursements.html?table=finalRecipientByCountry';

(async () => {
  const outDir = process.argv[2] || '.';
  const today = new Date().toISOString().slice(0, 10);
  const browser = await chromium.launch();
  try {
    const page = await (await browser.newContext({ acceptDownloads: true })).newPage();
    await page.goto(PAGE, { waitUntil: 'networkidle', timeout: 120000 });
    // The Qlik engine fills the table after the page settles.
    await page.waitForTimeout(15000);
    const [download] = await Promise.all([
      page.waitForEvent('download', { timeout: 180000 }),
      page.locator('#top100finalRecipientsExportButton').click(),
    ]);
    const target = path.join(outDir, `rrf_top100_${today}.xlsx`);
    await download.saveAs(target);
    console.log(`saved ${target}`);
  } finally {
    await browser.close();
  }
})().catch((err) => { console.error(err.message); process.exit(1); });

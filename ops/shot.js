#!/usr/bin/env node
/*
 * Visual acceptance screenshots for the console panel.
 *
 *   node ops/shot.js <url> <password> <outDir>
 */
const fs = require('fs');
const path = require('path');
const puppeteer = require('puppeteer-core');

const EDGE_CANDIDATES = [
  'C:/Program Files (x86)/Microsoft/Edge/Application/msedge.exe',
  'C:/Program Files/Microsoft/Edge/Application/msedge.exe',
];

async function main() {
  const url = process.argv[2] || 'http://127.0.0.1:6099/';
  const password = process.argv[3];
  const outDir = process.argv[4] || '.runtime';
  if (!password) throw new Error('usage: node ops/shot.js <url> <password> [outDir]');
  fs.mkdirSync(outDir, { recursive: true });

  const edge = EDGE_CANDIDATES.find((p) => fs.existsSync(p));
  if (!edge) throw new Error('Edge not found');
  const browser = await puppeteer.launch({
    executablePath: edge,
    headless: true,
    args: ['--no-sandbox', '--disable-gpu', '--hide-scrollbars'],
  });
  try {
    const page = await browser.newPage();
    await page.setViewport({ width: 1440, height: 900, deviceScaleFactor: 1 });
    await page.goto(url, { waitUntil: 'networkidle2', timeout: 30000 });
    await new Promise((r) => setTimeout(r, 1200));
    await page.screenshot({ path: path.join(outDir, 'shot-login.png') });

    await page.type('#password', password);
    await page.click('#login-btn');
    await new Promise((r) => setTimeout(r, 4000));
    await page.screenshot({ path: path.join(outDir, 'shot-dashboard.png'), fullPage: true });

    await page.click('#theme-btn');
    await new Promise((r) => setTimeout(r, 2500));
    await page.screenshot({ path: path.join(outDir, 'shot-dashboard-dark.png'), fullPage: true });
    console.log('screenshots written to ' + path.resolve(outDir));
  } finally {
    await browser.close();
  }
}

main().catch((err) => {
  console.error(err.message);
  process.exit(1);
});

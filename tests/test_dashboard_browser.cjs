const assert = require("node:assert/strict");
const fs = require("node:fs");
const http = require("node:http");
const path = require("node:path");
const { chromium } = require("playwright");

const root = path.resolve(__dirname, "..");
const giveawayItems = [
  { id: 101, text: "Розыгрыш игрового набора", channel_id: "@test_channel", status: "active", winners_cnt: 2, participants_count: 84, end_at: 1893456000 },
  { id: 102, text: "Завершённый конкурс", channel_id: "@archive_channel", status: "finished", winners_cnt: 1, participants_count: 120, end_at: 1893456000 }
];

(async () => {
  const server = http.createServer((req, res) => {
    const pathname = new URL(req.url, "http://127.0.0.1").pathname;
    if (pathname === "/") {
      res.writeHead(200, { "content-type": "text/html; charset=utf-8" });
      return res.end(fs.readFileSync(path.join(root, "web/index.html")));
    }
    if (pathname === "/assets/app.js" || pathname === "/assets/style.css") {
      const file = path.join(root, "web", pathname.slice(1));
      res.writeHead(200, { "content-type": pathname.endsWith(".js") ? "text/javascript; charset=utf-8" : "text/css; charset=utf-8" });
      return res.end(fs.readFileSync(file));
    }
    if (pathname === "/api/me") {
      res.writeHead(200, { "content-type": "application/json" });
      return res.end(JSON.stringify({ user: { name: "Organizer", is_owner: true } }));
    }
    if (pathname === "/api/giveaways") {
      res.writeHead(200, { "content-type": "application/json" });
      return res.end(JSON.stringify({ items: giveawayItems }));
    }
    res.writeHead(404);
    res.end("not found");
  });
  await new Promise(resolve => server.listen(0, "127.0.0.1", resolve));
  const address = server.address();
  let browser;
  try {
    browser = await chromium.launch({ headless: true });
    const page = await browser.newPage();
    const pageErrors = [];
    page.on("pageerror", error => pageErrors.push(error.message));
    await page.route("https://telegram.org/js/telegram-web-app.js", route => route.fulfill({ status: 200, contentType: "text/javascript", body: "window.Telegram={WebApp:{ready(){},expand(){},initData:'',showAlert(){}}};" }));
    await page.goto(`http://127.0.0.1:${address.port}/`);
    await page.waitForSelector(".giveaway-card");
    assert.equal(await page.locator(".giveaway-card").count(), 1, "active contest should render as a card");
    assert.match(await page.locator(".giveaway-card").innerText(), /Розыгрыш игрового набора/);
    await page.locator('#main-tabs [data-tab="completed"]').click();
    await page.waitForFunction(() => document.querySelectorAll(".giveaway-card").length === 1 && document.querySelector(".giveaway-card h3")?.textContent.includes("Завершённый"));
    assert.equal(await page.locator(".giveaway-card").count(), 1, "completed contest should render as a card");
    assert.deepEqual(pageErrors, [], "dashboard should not throw browser runtime errors");
    process.stdout.write("Giveaway dashboard render and tabs: PASS\\n");
  } finally {
    if (browser) await browser.close();
    await new Promise(resolve => server.close(resolve));
  }
})().catch(error => {
  console.error(error);
  process.exitCode = 1;
});

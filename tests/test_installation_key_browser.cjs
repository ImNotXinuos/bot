const assert = require("node:assert/strict");
const http = require("node:http");
const { chromium } = require("playwright");

(async () => {
  const server = http.createServer((_req, res) => {
    res.writeHead(200, { "content-type": "text/html; charset=utf-8" });
    res.end("<!doctype html><meta charset=utf-8><title>CryptoKey persistence test</title>");
  });
  await new Promise(resolve => server.listen(4173, "127.0.0.1", resolve));
  let browser;
  try {
    browser = await chromium.launch({ headless: true });
    const page = await browser.newPage();
    await page.goto("http://127.0.0.1:4173");
    const result = await page.evaluate(async () => {
      const pair = await crypto.subtle.generateKey(
        { name: "ECDSA", namedCurve: "P-256" }, false, ["sign", "verify"]
      );
      if (pair.privateKey.extractable !== false) throw new Error("private key is extractable");
      const publicJwk = await crypto.subtle.exportKey("jwk", pair.publicKey);
      const db = await new Promise((resolve, reject) => {
        const request = indexedDB.open("giveaway_security_browser_test", 1);
        request.onupgradeneeded = () => request.result.createObjectStore("keys", { keyPath: "id" });
        request.onsuccess = () => resolve(request.result);
        request.onerror = () => reject(request.error);
      });
      await new Promise((resolve, reject) => {
        const tx = db.transaction("keys", "readwrite");
        tx.objectStore("keys").put({ id: "installation", privateKey: pair.privateKey, publicKey: publicJwk });
        tx.oncomplete = resolve;
        tx.onerror = () => reject(tx.error);
        tx.onabort = () => reject(tx.error);
      });
      db.close();
      return { privateExtractable: pair.privateKey.extractable, publicJwk };
    });
    await page.reload();
    const verified = await page.evaluate(async publicJwk => {
      const db = await new Promise((resolve, reject) => {
        const request = indexedDB.open("giveaway_security_browser_test", 1);
        request.onsuccess = () => resolve(request.result);
        request.onerror = () => reject(request.error);
      });
      const stored = await new Promise((resolve, reject) => {
        const tx = db.transaction("keys", "readonly");
        const request = tx.objectStore("keys").get("installation");
        request.onsuccess = () => resolve(request.result);
        request.onerror = () => reject(request.error);
      });
      db.close();
      if (!(stored.privateKey instanceof CryptoKey)) throw new Error("CryptoKey was not structured-cloned");
      if (stored.privateKey.extractable !== false) throw new Error("persisted private key became extractable");
      const publicKey = await crypto.subtle.importKey("jwk", publicJwk, { name: "ECDSA", namedCurve: "P-256" }, false, ["verify"]);
      const message = new TextEncoder().encode("installation-key-persistence-regression");
      const signature = await crypto.subtle.sign({ name: "ECDSA", hash: "SHA-256" }, stored.privateKey, message);
      const valid = await crypto.subtle.verify({ name: "ECDSA", hash: "SHA-256" }, publicKey, signature, message);
      if (!valid) throw new Error("persisted private key does not match public key");
      return { persisted: true, privateExtractable: stored.privateKey.extractable, signatureVerified: valid };
    }, result.publicJwk);
    assert.equal(result.privateExtractable, false);
    assert.equal(verified.persisted, true);
    assert.equal(verified.privateExtractable, false);
    assert.equal(verified.signatureVerified, true);
    process.stdout.write("Browser IndexedDB CryptoKey persistence: PASS\\n");
  } finally {
    if (browser) await browser.close();
    await new Promise(resolve => server.close(resolve));
  }
})().catch(error => {
  console.error(error);
  process.exitCode = 1;
});

const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");

const enginePath = process.argv[2] || "/tmp/manageink-business.js";
let source = fs.readFileSync(enginePath, "utf8");
const testExport = "window.__miTests = { commit, audit, admin };\n})();";
const closing = /\}\)\(\);\s*$/;
assert.match(source, closing, "The commercial engine must end with its IIFE closure.");
source = source.replace(closing, testExport);

const messages = [];
let localPersistCount = 0;
const elements = {
  ci: { value: "Test question", focus() {} },
  dg: { open: false, showModal() { this.open = true; }, close() { this.open = false; }, querySelector() { return null; } }
};
const classList = { toggle() {}, add() {}, remove() {} };
const windowObj = {
  MANAGEINK_ACTIVE_STORE: { id: "store-test", role: "admin" },
  MANAGEINK_IDENTITY: { crypt_id: "INK_TEST" },
  addEventListener() {},
  go() { messages.push("go"); },
  jump() { messages.push("jump"); },
  ai(q) { return "Réponse : " + q; },
  miEnterStore: async () => {},
  miLogout: async () => {}
};
const documentObj = {
  body: { classList, dataset: {} },
  head: { appendChild() {} },
  addEventListener() {},
  createElement() { return { style: {}, classList: { add() {}, remove() {} } }; },
  getElementById(id) { return elements[id] || null; }
};

const sandbox = {
  window: windowObj,
  document: documentObj,
  navigator: { onLine: true },
  crypto: { randomUUID: (() => { let n = 0; return () => "tx-" + (++n); })() },
  console,
  confirm: () => true,
  save() {},
  async miOfflinePersistNow() { localPersistCount++; },
  toast(message) { messages.push(String(message)); },
  draw() {},
  go() {},
  jump() {},
  D: {
    p: [{ id: 1, n: "Peinture", q: 10, t: 2, a: 10, v: 15, active: true, barcode: "" }],
    sa: [], pu: [], db: [], rh: [], ch: [], ds: []
  },
  V: {
    stats0: () => "stats",
    stats1: () => "sales",
    stats2: () => "purchases",
    hi1: () => "purchaseHistory",
    hi2: () => "chatHistory",
    inv0: () => "stock",
    inv1: () => "newProduct",
    tools0: () => "chat"
  },
  chat: [], sel: 1, tab: 0, sq: "", sec: "inv", home: 0,
  hist() { return "history"; },
  spf(rows) { return rows; },
  fm(value) { return String(value); },
  esc(value) { return String(value); },
  ic() { return "send"; }
};
windowObj.window = windowObj;

vm.runInNewContext(source, sandbox, { timeout: 5000 });
const api = windowObj.__miTests;

(async () => {
  // Une vente garde son prix réel et diminue le stock.
  const sale = await api.commit("sale", [{ productId: 1, qty: 2, unitPrice: 13 }], {});
  assert.equal(sandbox.D.p[0].q, 8);
  assert.equal(sandbox.D.sa[0].unitPrice, 13);
  assert.equal(sandbox.D.sa[0].costTotal, 20);
  assert.equal(sandbox.D.transactions[0].id, sale.id);
  assert.equal(sandbox.D.transactions[0].type, "sale");
  assert.equal(sandbox.D.transactions[0].lines[0].productId, 1);
  assert.equal(sandbox.D.transactions[0].lines[0].qty, 2);
  assert.equal(sandbox.D.transactions[0].lines[0].delta, -2);
  const saleMovement = sandbox.D.movements.find(row => row.transactionId === sale.id);
  assert.ok(saleMovement, "A sale must create its matching stock movement.");
  assert.equal(saleMovement.productId, 1);
  assert.equal(saleMovement.qty, 2);
  assert.equal(saleMovement.delta, -2);

  // Un achat avec un nouveau prix recalcule le coût moyen pondéré.
  await api.commit("purchase", [{ productId: 1, qty: 3, unitPrice: 12 }], { supplier: "Fournisseur test" });
  assert.equal(sandbox.D.p[0].q, 11);
  assert.ok(Math.abs(sandbox.D.p[0].a - (116 / 11)) < 1e-9);
  assert.equal(sandbox.D.pu[0].unitPrice, 12);
  assert.equal(sandbox.D.pu[0].supplier, "Fournisseur test");

  // Une transaction déjà enregistrée ne peut pas être rejouée.
  await assert.rejects(
    api.commit("sale", [{ productId: 1, qty: 1, unitPrice: 15 }], { transactionId: sale.id }),
    /Transaction déjà enregistrée/
  );

  // Les retours sont plafonnés aux ventes non encore retournées.
  await assert.rejects(
    api.commit("return", [{ productId: 1, qty: 3, unitPrice: 10 }], {}),
    /Quantité retournée supérieure/
  );
  await api.commit("return", [{ productId: 1, qty: 2, unitPrice: 10 }], {});
  assert.equal(sandbox.D.p[0].q, 13);

  // Le contrôle d'intégrité détecte une modification non journalisée.
  sandbox.D.p[0].q++;
  assert.equal(api.audit().length, 1);
  sandbox.D.p[0].q--;

  // Un caissier peut vendre, mais ne peut ni acheter ni ajouter un article.
  windowObj.MANAGEINK_ACTIVE_STORE.role = "cashier";
  await assert.rejects(
    api.commit("purchase", [{ productId: 1, qty: 1, unitPrice: 12 }], {}),
    /réservée à l.administrateur/
  );
  await windowObj.miCreateProduct();
  assert.ok(messages.some(message => message.includes("Action réservée")));
  await api.commit("sale", [{ productId: 1, qty: 1, unitPrice: 14 }], {});
  assert.equal(sandbox.D.p[0].q, 12);
  windowObj.go("stats");
  assert.ok(messages.some(message => message.includes("Statistiques réservées")));
  assert.match(sandbox.V.stats0(), /Accès réservé/);

  // Les conversations Llink sont enregistrées dans les données locales de la boutique.
  windowObj.say({ preventDefault() {} });
  assert.equal(sandbox.D.ch.length, 1);
  assert.equal(sandbox.D.ch[0].q, "Test question");
  assert.ok(localPersistCount >= 1);
  assert.equal(api.audit().length, 0);

  console.log(JSON.stringify({
    ok: true,
    stock: sandbox.D.p[0].q,
    transactions: sandbox.D.transactions.length,
    movements: sandbox.D.movements.length,
    conversations: sandbox.D.ch.length,
    localPersistCount,
    stockAudit: api.audit().length
  }));
})().catch(error => {
  console.error(error);
  process.exit(1);
});

const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");

const index = fs.readFileSync(path.join(__dirname, "../app/index.html"), "utf8");
const offline = fs.readFileSync(path.join(__dirname, "../app/offline.js"), "utf8");
const sync = fs.readFileSync(path.join(__dirname, "../app/sync.js"), "utf8");
const sw = fs.readFileSync(path.join(__dirname, "../app/sw.js"), "utf8");
const stockNavigation = fs.readFileSync(path.join(__dirname, "../app/stock-navigation.js"), "utf8");

assert.match(index, /business\.js"><\/script>\s*<script src="\/app-static\/stock-navigation\.js"><\/script>\s*<script src="\/app-static\/sync\.js"/);
assert.match(stockNavigation, /aria-label="Retour"/);
assert.match(stockNavigation, /home=2;fo=0;draw\(\)/);
assert.doesNotMatch(offline, /synchronisation serveur prévue à l'étape 4/i);
assert.doesNotMatch(offline, /Synchronisation serveur activée · copie locale conservée sur cet appareil/i);
assert.match(offline, /synchronisées au retour du réseau/i);
assert.match(index, /\/api\/llink\/chat/);
assert.match(index, /id="mi-llink-send"/);
assert.match(index, /onclick="say\(event\)"/);
assert.doesNotMatch(index, /function ai\(q\)/);
assert.match(index, /\/api\/stores\//);
assert.match(index, /V\.msg0=/);
assert.match(index, /id="mi-team-send"/);
assert.match(index, /Discussion de l’équipe/);
assert.match(index, /miMessengerStart\(\)/);
assert.match(index, /miCsrfHeader/);
assert.match(sync, /miOfflineOutboxPut/);
assert.match(sync, /miOfflineOutboxDelete/);
assert.match(sync, /addEventListener\("online"/);
assert.match(sync, /addEventListener\("offline"/);
assert.match(sync, /miSyncResolveConflict/);
assert.match(sync, /Copie locale avant résolution du conflit/);
assert.match(sync, /await miOfflinePut\("backups"/);
assert.match(sw, /manageink-shell-v9/);
assert.match(sw, /stock-navigation\.js/);
assert.match(sw, /url\.pathname\.startsWith\("\/api\/"\)/);
assert.doesNotMatch(sw, /indexedDB\.deleteDatabase|localStorage\.clear\(/);

console.log("ManageInk offline/PWA/navigation contracts: OK");

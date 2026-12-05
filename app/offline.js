/* ManageInk Offline First — IndexedDB, local lock, backups and offline recovery */
const MI_OFFLINE_DB = "manageink-offline";
const MI_OFFLINE_DB_VERSION = 1;
let miOfflineDbPromise = null;
let miOfflineSaveTimer = null;
let miOfflineCurrent = false;
let miHasLocalPin = false;
let miDeferredInstallPrompt = null;

function miOfflineOpenDb() {
  if (!("indexedDB" in window)) return Promise.reject(new Error("IndexedDB indisponible"));
  if (miOfflineDbPromise) return miOfflineDbPromise;
  miOfflineDbPromise = new Promise((resolve, reject) => {
    const request = indexedDB.open(MI_OFFLINE_DB, MI_OFFLINE_DB_VERSION);
    request.onupgradeneeded = () => {
      const db = request.result;
      if (!db.objectStoreNames.contains("contexts")) db.createObjectStore("contexts", { keyPath: "key" });
      if (!db.objectStoreNames.contains("meta")) db.createObjectStore("meta", { keyPath: "key" });
      let backups;
      if (!db.objectStoreNames.contains("backups")) {
        backups = db.createObjectStore("backups", { keyPath: "id" });
      } else {
        backups = request.transaction.objectStore("backups");
      }
      if (!backups.indexNames.contains("byContext")) backups.createIndex("byContext", "contextKey", { unique: false });
    };
    request.onsuccess = () => {
      const db = request.result;
      db.onversionchange = () => db.close();
      resolve(db);
    };
    request.onerror = () => reject(request.error || new Error("Ouverture IndexedDB impossible"));
    request.onblocked = () => reject(new Error("La base locale est occupée par un autre onglet"));
  });
  return miOfflineDbPromise;
}

async function miOfflineRequest(storeName, mode, action) {
  const db = await miOfflineOpenDb();
  return new Promise((resolve, reject) => {
    const tx = db.transaction(storeName, mode);
    const store = tx.objectStore(storeName);
    let request;
    try { request = action(store); }
    catch (error) { reject(error); return; }
    let result;
    request.onsuccess = () => { result = request.result; };
    request.onerror = () => reject(request.error || new Error("Opération IndexedDB échouée"));
    tx.oncomplete = () => resolve(result);
    tx.onerror = () => reject(tx.error || new Error("Transaction IndexedDB échouée"));
    tx.onabort = () => reject(tx.error || new Error("Transaction locale annulée"));
  });
}

async function miOfflineGet(store, key) {
  return miOfflineRequest(store, "readonly", objectStore => objectStore.get(key));
}
async function miOfflinePut(store, value) {
  return miOfflineRequest(store, "readwrite", objectStore => objectStore.put(value));
}
async function miOfflineDelete(store, key) {
  return miOfflineRequest(store, "readwrite", objectStore => objectStore.delete(key));
}
async function miOfflineGetBackups(contextKey) {
  return miOfflineRequest("backups", "readonly", objectStore => objectStore.index("byContext").getAll(contextKey));
}

function miOfflineClone(value) {
  return JSON.parse(JSON.stringify(value));
}
function miOfflinePinKey(contextKey) {
  return "local_pin:" + contextKey;
}
async function miOfflineMetaGet(key) {
  try {
    const result = await miOfflineGet("meta", key);
    if (result) return result.value;
  } catch (_) {}
  // Repli nécessaire pour les métadonnées écrites avant la disponibilité d'IndexedDB.
  try { return JSON.parse(LS.getItem("mi_meta_" + key) || "null"); }
  catch (_) { return null; }
}
async function miOfflineMetaPut(key, value) {
  try {
    await miOfflinePut("meta", { key, value });
  } catch (error) {
    try { LS.setItem("mi_meta_" + key, JSON.stringify(value)); } catch (_) {}
  }
}
async function miOfflineContextGet(key) {
  try { return await miOfflineGet("contexts", key); }
  catch (error) {
    try {
      const raw = LS.getItem(key);
      return raw ? { key, data: JSON.parse(raw), updatedAt: Date.now() } : null;
    } catch (_) { return null; }
  }
}

async function miOfflineSetPin(pin, contextKey = miStorageKey) {
  if (!/^\d{4,8}$/.test(pin)) throw new Error("Le code PIN doit contenir 4 à 8 chiffres.");
  if (!crypto?.subtle) throw new Error("Le navigateur ne permet pas de sécuriser le code PIN.");
  const salt = crypto.getRandomValues(new Uint8Array(16));
  const encoder = new TextEncoder();
  const keyMaterial = await crypto.subtle.importKey("raw", encoder.encode(pin), "PBKDF2", false, ["deriveBits"]);
  const derived = await crypto.subtle.deriveBits(
    { name: "PBKDF2", salt, iterations: 150000, hash: "SHA-256" }, keyMaterial, 256
  );
  const toBase64 = bytes => btoa(String.fromCharCode(...new Uint8Array(bytes)));
  await miOfflineMetaPut(miOfflinePinKey(contextKey), {
    algorithm: "PBKDF2-SHA-256", iterations: 150000,
    salt: toBase64(salt), hash: toBase64(derived), updatedAt: Date.now()
  });
  if (contextKey === miStorageKey) miHasLocalPin = true;
}
async function miOfflineVerifyPin(pin, contextKey = miStorageKey) {
  const record = await miOfflineMetaGet(miOfflinePinKey(contextKey));
  if (!record || !crypto?.subtle) return false;
  try {
    const fromBase64 = value => Uint8Array.from(atob(value), char => char.charCodeAt(0));
    const encoder = new TextEncoder();
    const keyMaterial = await crypto.subtle.importKey("raw", encoder.encode(pin), "PBKDF2", false, ["deriveBits"]);
    const derived = await crypto.subtle.deriveBits(
      { name: "PBKDF2", salt: fromBase64(record.salt), iterations: record.iterations, hash: "SHA-256" },
      keyMaterial, 256
    );
    const actual = fromBase64(record.hash);
    const expected = new Uint8Array(derived);
    if (actual.length !== expected.length) return false;
    let diff = 0;
    for (let i = 0; i < actual.length; i++) diff |= actual[i] ^ expected[i];
    return diff === 0;
  } catch (_) { return false; }
}

async function miOfflinePersistNow() {
  if (!miStorageKey || miStorageKey === "sm" || !D || !D.s) return;
  const record = {
    key: miStorageKey,
    data: miOfflineClone(D),
    identity: miIdentity ? { crypt_id: miIdentity.crypt_id, email: miIdentity.email, full_name: miIdentity.full_name } : null,
    workspace: miActiveWorkspace ? miOfflineClone(miActiveWorkspace) : null,
    store: miActiveStore ? miOfflineClone(miActiveStore) : null,
    updatedAt: Date.now()
  };
  try {
    await miOfflinePut("contexts", record);
  } catch (error) {
    try { LS.setItem(miStorageKey, JSON.stringify(record.data)); } catch (_) {}
  }
  await miOfflineMaybeBackup(false);
}
function miOfflineSaveCurrent() {
  if (!miStorageKey || miStorageKey === "sm" || !D || !D.s) return;
  if (miOfflineSaveTimer) clearTimeout(miOfflineSaveTimer);
  miOfflineSaveTimer = setTimeout(() => {
    miOfflineSaveTimer = null;
    miOfflinePersistNow().catch(error => console.warn("ManageInk local save:", error));
  }, 350);
}
async function miOfflineMaybeBackup(force) {
  if (!miStorageKey || miStorageKey === "sm" || !D || !D.s) return;
  const nowTime = Date.now();
  const day = new Date(nowTime).toISOString().slice(0, 10);
  try {
    const backups = await miOfflineGetBackups(miStorageKey);
    const sorted = (backups || []).sort((a, b) => b.createdAt - a.createdAt);
    if (!force && sorted.length && nowTime - sorted[0].createdAt < 24 * 60 * 60 * 1000) return;
    const backup = {
      id: miStorageKey + "::" + day,
      contextKey: miStorageKey,
      createdAt: nowTime,
      data: miOfflineClone(D)
    };
    await miOfflinePut("backups", backup);
    const updated = (await miOfflineGetBackups(miStorageKey)).sort((a, b) => b.createdAt - a.createdAt);
    for (const stale of updated.slice(14)) await miOfflineDelete("backups", stale.id);
  } catch (error) {
    // Secours pour les navigateurs où IndexedDB est désactivé.
    try {
      const key = miStorageKey + "::auto_backup";
      const previous = JSON.parse(LS.getItem(key) || "null");
      if (!force && previous?.createdAt && nowTime - previous.createdAt < 24 * 60 * 60 * 1000) return;
      LS.setItem(key, JSON.stringify({ createdAt: nowTime, data: miOfflineClone(D) }));
    } catch (_) {
      console.warn("ManageInk automatic backup:", error);
    }
  }
}
async function miOfflineLoadBackup() {
  try {
    const backups = await miOfflineGetBackups(miStorageKey);
    if (backups?.length) return backups.sort((a, b) => b.createdAt - a.createdAt)[0];
  } catch (_) {}
  try {
    const automatic = JSON.parse(LS.getItem(miStorageKey + "::auto_backup") || "null");
    if (automatic?.data) return automatic;
  } catch (_) {}
  try {
    const legacy = LS.getItem("smbak");
    return legacy ? { data: JSON.parse(legacy), createdAt: 0 } : null;
  } catch (_) { return null; }
}

window.miActivateLocalStore = async function(workspace, store) {
  miActiveWorkspace = workspace;
  miActiveStore = store;
  miStorageKey = "mi_data_" + (miIdentity?.crypt_id || "local") + "_" + workspace.id + "_" + store.id;
  let record = await miOfflineContextGet(miStorageKey);
  let raw = null;
  let importedLegacyGlobal = false;
  if (record?.data) {
    D = record.data;
  } else {
    try { raw = LS.getItem(miStorageKey); } catch (_) {}
    // Migration de l'ancien stockage global vers le contexte CRYPT/espace/boutique.
    // La clé historique n'est retirée qu'après persistance vérifiée dans le nouveau contexte.
    if (!raw) {
      try {
        raw = LS.getItem("sm");
        importedLegacyGlobal = !!raw;
      } catch (_) {}
    }
    // Ne jamais réutiliser les données de démonstration initialisées par l'interface
    // lorsqu'il s'agit d'une boutique réellement nouvelle.
    D = null;
    if (raw) {
      try {
        const parsed = JSON.parse(raw);
        if (parsed && parsed.s && Array.isArray(parsed.p)) D = parsed;
      } catch (_) { D = null; }
    }
    if (!D || !D.s) {
      importedLegacyGlobal = false;
      D = { p: [], sa: [], pu: [], db: [], rh: [], ch: [], ds: [],
        s: { shop: store.name, tel: "", adr: "", cur: store.currency === "CDF" ? "FC" : store.currency, pin: "", lock: 0 } };
    }
  }
  D.p = D.p || []; D.sa = D.sa || []; D.pu = D.pu || []; D.db = D.db || [];
  D.rh = D.rh || []; D.ch = D.ch || []; D.ds = D.ds || []; D.s = D.s || {};
  D.s.shop = D.s.shop || store.name;
  D.s.tel = D.s.tel || "";
  D.s.adr = D.s.adr || "";
  D.s.cur = D.s.cur || (store.currency === "CDF" ? "FC" : store.currency);
  D.s.lock = Number(D.s.lock || 0);
  const legacyPin = String(D.s.pin || "");
  D.s.pin = "";
  miHasLocalPin = !!(await miOfflineMetaGet(miOfflinePinKey(miStorageKey)));
  if (!miHasLocalPin && /^\d{4,8}$/.test(legacyPin)) {
    await miOfflineSetPin(legacyPin, miStorageKey);
    miHasLocalPin = true;
  }
  // Conserver aussi une ancienne sauvegarde localStorage avant de la retirer.
  try {
    const legacyBackup = LS.getItem("smbak");
    if (legacyBackup && !(await miOfflineLoadBackup())) {
      const oldData = JSON.parse(legacyBackup);
      if (oldData && oldData.s && oldData.p) {
        await miOfflinePut("backups", {
          id: miStorageKey + "::legacy", contextKey: miStorageKey,
          createdAt: 1, data: oldData
        });
      }
    }
  } catch (_) {}
  await miOfflinePersistNow();
  // Une fois la copie dans le contexte IndexedDB/localStorage de secours réussie,
  // on peut seulement alors supprimer l'ancienne clé globale.
  if (importedLegacyGlobal) {
    try { LS.removeItem("sm"); } catch (_) {}
  }
  await miOfflineMaybeBackup(false);
};

window.miEnterStore = async function(workspace, store, offline = false) {
  try {
    miActiveWorkspace = workspace;
    miActiveStore = store;
    await miActivateLocalStore(workspace, store);
    miOfflineCurrent = !!offline;
    if (!offline) {
      await miOfflineMetaPut("last_context", {
        identity: miIdentity,
        workspace,
        store,
        key: miStorageKey,
        workspaces: miSession?.workspaces || [],
        cachedAt: Date.now()
      });
      try { localStorage.setItem("mi_last_context", JSON.stringify({ workspace_id: workspace.id, store_id: store.id })); } catch (_) {}
    }
    window.MANAGEINK_IDENTITY = miIdentity;
    window.MANAGEINK_WORKSPACES = miSession?.workspaces || [workspace];
    window.MANAGEINK_ACTIVE_WORKSPACE = workspace;
    window.MANAGEINK_ACTIVE_STORE = store;
    document.getElementById("mi-auth").classList.remove("on");
    document.getElementById("app").style.display = "";
    home = 1; sec = "inv"; tab = 0; sel = null;
    draw();
    if (D.s.lock && miHasLocalPin && !offline) showLock();
    if (offline) {
      document.body.dataset.offline = "true";
      miUpdateNetworkStatus();
    } else {
      delete document.body.dataset.offline;
      miUpdateNetworkStatus();
    }
  } catch (error) {
    const target = document.getElementById("mi-hub-error");
    if (target) target.textContent = error.message || "Impossible d'ouvrir cet espace local.";
    else miLoginView();
  }
};

window.miRefreshSession = async function() {
  const data = await miCall("/api/identity/session", null, "GET");
  miSession = data;
  miIdentity = data.account;
  await miOfflineMetaPut("cached_session", {
    account: data.account, workspaces: data.workspaces || [], cachedAt: Date.now()
  });
  return data;
};

window.miAfterLogin = async function() {
  try {
    if (!navigator.onLine) {
      if (await miRestoreOfflineSession()) return;
      throw new Error("Aucune session locale disponible. Connectez-vous une première fois avec Internet.");
    }
    await miRefreshSession();
    const cached = await miOfflineMetaGet("last_context");
    if (cached) {
      const workspace = (miSession.workspaces || []).find(item => item.id === cached.workspace?.id);
      const store = workspace?.stores?.find(item => item.id === cached.store?.id);
      if (workspace && store) {
        await miEnterStore(workspace, store, false);
        return;
      }
    }
    let legacy = null;
    try { legacy = JSON.parse(localStorage.getItem("mi_last_context") || "null"); } catch (_) {}
    if (legacy) {
      const workspace = (miSession.workspaces || []).find(item => item.id === legacy.workspace_id);
      const store = workspace?.stores?.find(item => item.id === legacy.store_id);
      if (workspace && store) {
        await miEnterStore(workspace, store, false);
        return;
      }
    }
    miWorkspaceListView();
  } catch (error) {
    console.info("ManageInk: CRYPT ou API injoignable, tentative de reprise locale.", error);
    if (!(await miRestoreOfflineSession())) throw error;
  }
};

function miShowOfflineGate(cached) {
  const html = '<label>Code PIN local</label><input name="pin" type="password" inputmode="numeric" pattern="[0-9]{4,8}" minlength="4" maxlength="8" autocomplete="current-password" required>';
  miPanel(
    "Ouvrir ManageInk hors ligne",
    "Le réseau est indisponible. Déverrouillez le dernier espace et la dernière boutique utilisés avec votre code PIN local.",
    html, "Déverrouiller", async form => {
      const valid = await miOfflineVerifyPin(String(form.get("pin") || ""), cached.key);
      if (!valid) throw new Error("Code PIN incorrect.");
      miIdentity = cached.identity;
      miSession = { account: cached.identity, workspaces: cached.workspaces || [cached.workspace] };
      await miEnterStore(cached.workspace, cached.store, true);
    },
    "Réessayer la connexion", miLoginView
  );
}

async function miRestoreOfflineSession() {
  const cached = await miOfflineMetaGet("last_context");
  if (!cached?.key || !cached.workspace || !cached.store) return false;
  const record = await miOfflineContextGet(cached.key);
  if (!record?.data) return false;
  miIdentity = cached.identity;
  miSession = { account: cached.identity, workspaces: cached.workspaces || [cached.workspace] };
  const pin = await miOfflineMetaGet(miOfflinePinKey(cached.key));
  if (!pin) {
    miPanel(
      "Préparer l'accès hors ligne",
      "Cet appareil n'a pas encore de code PIN local pour cette boutique. Connectez-vous à Internet, ouvrez la boutique et définissez un PIN dans Paramètres avant de passer en mode avion.",
      "", "Retour à la connexion", async () => miLoginView(), "Fermer", miLoginView
    );
    return true;
  }
  miShowOfflineGate(cached);
  return true;
}

window.miInitOfflineFirst = async function() {
  const app = document.getElementById("app");
  if (app) app.style.display = "none";
  try {
    await miOfflineOpenDb();
  } catch (error) {
    console.warn("ManageInk IndexedDB indisponible; stockage local de secours activé.", error);
  }
  try {
    if (navigator.onLine) {
      await miAfterLogin();
      return;
    }
  } catch (error) {
    console.info("ManageInk: accès réseau indisponible, récupération locale.", error);
  }
  try {
    if (await miRestoreOfflineSession()) return;
  } catch (error) {
    console.warn("ManageInk offline restore:", error);
  }
  miLoginView();
};

// La fonction miInit initiale appelle miAfterLogin : on conserve cette entrée
// pour la compatibilité, mais elle bascule sur l'accès local en cas de réseau absent.
window.miInit = miInitOfflineFirst;

window.miLogout = async function() {
  try { if (navigator.onLine) await miCall("/api/identity/logout", {}); } catch (_) {}
  try {
    await miOfflineDelete("meta", "last_context");
    await miOfflineDelete("meta", "cached_session");
  } catch (_) {
    try { LS.removeItem("mi_meta_last_context"); LS.removeItem("mi_meta_cached_session"); } catch (_) {}
  }
  miIdentity = null; miSession = null; miActiveWorkspace = null; miActiveStore = null;
  miOfflineCurrent = false;
  miLoginView();
};

window.lockNow = function() {
  if (!miHasLocalPin) return toast("Définissez un code PIN local dans Paramètres.");
  showLock();
};

window.showLock = function() {
  if (!miHasLocalPin) return toast("Définissez un code PIN local dans Paramètres.");
  const host = document.getElementById("lk");
  host.innerHTML = '<div><div class="lg" style="justify-content:center"><i style="background:var(--sb);color:#2bde73">M</i><div style="text-align:left"><b>ManageInk</b><small>Verrouillage local</small></div></div><p class="mut" style="margin-top:18px">Entrez votre code PIN local</p><form id="mi-lock-form"><input type="password" inputmode="numeric" id="pin" autocomplete="current-password" required><button class="b pr w" type="submit">Déverrouiller</button><p class="mi-error" id="mi-lock-error"></p></form></div>';
  host.classList.add("on");
  document.getElementById("mi-lock-form").onsubmit = async event => {
    event.preventDefault();
    const pin = document.getElementById("pin").value;
    if (await miOfflineVerifyPin(pin)) host.classList.remove("on");
    else document.getElementById("mi-lock-error").textContent = "Code PIN incorrect.";
  };
};

const miOriginalSettingsView = V.set0;
V.set0 = function() {
  return miOriginalSettingsView()
    .replace('Code PIN</label>', 'Code PIN local (4 à 8 chiffres)</label>')
    .replace(/<input id="s_pin" type="password" inputmode="numeric" maxlength="8" value="[^"]*" placeholder="4 chiffres">/,
      '<input id="s_pin" type="password" inputmode="numeric" minlength="4" maxlength="8" placeholder="' +
      (miHasLocalPin ? "Code enregistré — laisser vide pour le conserver" : "Choisir 4 à 8 chiffres") + '">')
    .replace('<div class="sn">Sauvegarde et données</div>',
      '<div class="sn">Mode hors ligne</div><div class="cd"><div class="rw"><span class="mut">Stockage principal</span><b>IndexedDB</b></div><div class="rw"><span class="mut">Code PIN local</span><b>' +
      (miHasLocalPin ? "Configuré" : "Non configuré") + '</b></div><div class="rw"><span class="mut">Réseau</span><b>' +
      (navigator.onLine ? "Connecté" : "Hors ligne") + '</b></div></div><div class="sn">Sauvegarde et données</div>');
};

window.sets = async function() {
  ["shop", "tel", "adr", "cur"].forEach(key => {
    const input = document.getElementById("s_" + key);
    if (input && input.value.trim()) D.s[key] = input.value.trim();
  });
  const pin = (document.getElementById("s_pin")?.value || "").trim();
  if (pin) {
    try { await miOfflineSetPin(pin); }
    catch (error) { return toast(error.message); }
  }
  D.s.pin = "";
  const selected = document.querySelector('[name=lk]:checked');
  D.s.lock = selected ? Number(selected.value) : 0;
  if (D.s.lock && !miHasLocalPin) {
    D.s.lock = 0;
    draw();
    return toast("Configurez un code PIN local pour activer le verrouillage.");
  }
  await miOfflinePersistNow();
  await miOfflineMaybeBackup(true);
  draw();
  toast("Paramètres et données locales enregistrés");
};

window.rest = async function() {
  const backup = await miOfflineLoadBackup();
  if (!backup?.data) return toast("Aucune sauvegarde locale disponible.");
  if (!confirm("Restaurer la sauvegarde locale du " + new Date(backup.createdAt || Date.now()).toLocaleString("fr-FR") + " ?")) return;
  D = miOfflineClone(backup.data);
  D.s = D.s || {};
  D.s.pin = "";
  await miOfflinePersistNow();
  draw();
  toast("Sauvegarde locale restaurée");
};

window.bkp = function() {
  const payload = {
    format: "manageink-local-backup-v2",
    createdAt: new Date().toISOString(),
    workspace: miActiveWorkspace,
    store: miActiveStore,
    data: D
  };
  const anchor = document.createElement("a");
  anchor.href = URL.createObjectURL(new Blob([JSON.stringify(payload, null, 2)], { type: "application/json" }));
  anchor.download = "manageink_" + (miActiveStore?.name || "sauvegarde").replace(/[^a-z0-9_-]/gi, "_") + "_" + now()[0] + ".json";
  anchor.click();
  setTimeout(() => URL.revokeObjectURL(anchor.href), 1000);
};

window.impf = function(input) {
  const file = input.files?.[0];
  if (!file) return;
  const reader = new FileReader();
  reader.onload = async () => {
    try {
      const parsed = JSON.parse(reader.result);
      const imported = parsed.format === "manageink-local-backup-v2" ? parsed.data : parsed;
      if (!imported || !Array.isArray(imported.p) || !imported.s) throw new Error("Fichier de sauvegarde invalide.");
      D = imported;
      D.s = D.s || {};
      const legacyPin = String(D.s.pin || "");
      D.s.pin = "";
      if (legacyPin && /^\d{4,8}$/.test(legacyPin) && !miHasLocalPin) await miOfflineSetPin(legacyPin);
      await miOfflinePersistNow();
      draw();
      toast("Sauvegarde importée dans cette boutique");
    } catch (error) {
      toast(error.message || "Fichier invalide");
    } finally {
      input.value = "";
    }
  };
  reader.readAsText(file);
};

window.rst = async function() {
  if (!confirm("Effacer les données locales de cette boutique et ses sauvegardes sur cet appareil ? Cette action ne supprime pas les données des autres espaces.")) return;
  if (miOfflineSaveTimer) clearTimeout(miOfflineSaveTimer);
  try {
    await miOfflineDelete("contexts", miStorageKey);
    const backups = await miOfflineGetBackups(miStorageKey);
    for (const backup of backups) await miOfflineDelete("backups", backup.id);
    await miOfflineDelete("meta", miOfflinePinKey(miStorageKey));
    try { LS.removeItem(miStorageKey); } catch (_) {}
    miHasLocalPin = false;
    location.reload();
  } catch (error) {
    toast("Impossible d'effacer le stockage local : " + error.message);
  }
};

function miUpdateNetworkStatus() {
  const host = document.getElementById("mi-network-status");
  if (!host) return;
  const offline = !navigator.onLine;
  const localOnly = !!miActiveStore;
  host.textContent = offline
    ? "Hors ligne · données conservées sur cet appareil"
    : (localOnly ? "Données locales · synchronisation serveur prévue à l'étape 4" : "En ligne");
  host.dataset.state = offline ? "offline" : (localOnly ? "local" : "online");
  host.hidden = !offline && !localOnly;
}
window.addEventListener("online", miUpdateNetworkStatus);
window.addEventListener("offline", miUpdateNetworkStatus);
document.addEventListener("visibilitychange", () => {
  if (document.visibilityState === "hidden") {
    if (miOfflineSaveTimer) {
      clearTimeout(miOfflineSaveTimer);
      miOfflineSaveTimer = null;
      miOfflinePersistNow().catch(error => console.warn("ManageInk save on hide:", error));
    }
    if (D?.s?.lock && miHasLocalPin && document.getElementById("app")?.style.display !== "none") showLock();
  }
});
window.addEventListener("pagehide", () => {
  if (miOfflineSaveTimer) clearTimeout(miOfflineSaveTimer);
  miOfflinePersistNow().catch(() => {});
});
setInterval(() => {
  if (document.getElementById("app")?.style.display !== "none" && miStorageKey !== "sm") {
    miOfflinePersistNow().catch(() => {});
  }
}, 30000);

window.addEventListener("beforeinstallprompt", event => {
  event.preventDefault();
  miDeferredInstallPrompt = event;
  const button = document.getElementById("mi-install");
  if (button) button.hidden = false;
});
window.addEventListener("appinstalled", () => {
  const button = document.getElementById("mi-install");
  if (button) button.hidden = true;
  miDeferredInstallPrompt = null;
});
document.getElementById("mi-install")?.addEventListener("click", async () => {
  if (!miDeferredInstallPrompt) {
    toast("Utilisez le menu du navigateur « Installer ManageInk » ou « Ajouter à l'écran d'accueil ».");
    return;
  }
  miDeferredInstallPrompt.prompt();
  await miDeferredInstallPrompt.userChoice;
  miDeferredInstallPrompt = null;
  document.getElementById("mi-install").hidden = true;
});

if ("serviceWorker" in navigator && location.protocol === "https:") {
  window.addEventListener("load", () => {
    navigator.serviceWorker.register("/sw.js", { scope: "/" })
      .then(() => console.info("ManageInk PWA: Service Worker actif"))
      .catch(error => console.warn("ManageInk Service Worker:", error));
  });
}
miUpdateNetworkStatus();

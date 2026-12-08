/* ManageInk Offline First — IndexedDB, local lock, backups and offline recovery */
const MI_OFFLINE_DB = "manageink-offline";
const MI_OFFLINE_DB_VERSION = 2;
let miOfflineDbPromise = null;
let miOfflineSaveTimer = null;
let miOfflineCurrent = false;
let miHasLocalPin = false;
let miDeferredInstallPrompt = null;
let miOfflinePersistenceGranted = false;
let miOfflinePersistenceChecked = false;

async function miOfflineEnsurePersistence(requestPermission) {
  const storage = navigator.storage;
  if (!storage) {
    miOfflinePersistenceChecked = true;
    miOfflinePersistenceGranted = false;
    return false;
  }
  try {
    let granted = false;
    if (requestPermission && typeof storage.persist === "function") {
      // Call persist before the first await so a settings button or setup form
      // can provide the browser's required user activation.
      const pending = storage.persist();
      granted = !!(await pending);
    } else if (typeof storage.persisted === "function") {
      granted = !!(await storage.persisted());
    }
    miOfflinePersistenceGranted = granted;
    miOfflinePersistenceChecked = true;
    await miOfflineMetaPut("storage_persistence", {
      granted: granted,
      checkedAt: Date.now(),
      requested: !!requestPermission
    }).catch(() => {});
    return granted;
  } catch (error) {
    miOfflinePersistenceChecked = true;
    miOfflinePersistenceGranted = false;
    console.info("ManageInk : protection du stockage local non confirmée.", error);
    return false;
  }
}

window.miOfflineRequestPersistence = async function() {
  const granted = await miOfflineEnsurePersistence(true);
  if (granted) {
    toast("Le navigateur a accordé la conservation du stockage ManageInk.");
  } else {
    toast("Le navigateur n'a pas confirmé la protection. Gardez aussi une sauvegarde JSON.");
  }
  if (!home) draw();
  return granted;
};

function miOfflineOpenDb() {
  if (!("indexedDB" in window)) return Promise.reject(new Error("IndexedDB indisponible"));
  if (miOfflineDbPromise) return miOfflineDbPromise;
  miOfflineDbPromise = new Promise((resolve, reject) => {
    const request = indexedDB.open(MI_OFFLINE_DB, MI_OFFLINE_DB_VERSION);
    request.onupgradeneeded = () => {
      const db = request.result;
      if (!db.objectStoreNames.contains("contexts")) db.createObjectStore("contexts", { keyPath: "key" });
      if (!db.objectStoreNames.contains("meta")) db.createObjectStore("meta", { keyPath: "key" });
      let outbox;
      if (!db.objectStoreNames.contains("outbox")) { outbox = db.createObjectStore("outbox", { keyPath: "id" }); }
      else { outbox = request.transaction.objectStore("outbox"); }
      if (!outbox.indexNames.contains("byContext")) outbox.createIndex("byContext", "contextKey", { unique: false });
      if (!outbox.indexNames.contains("byCreatedAt")) outbox.createIndex("byCreatedAt", "createdAt", { unique: false });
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

async function miOfflineOutboxPut(record) {
  return miOfflinePut("outbox", record);
}
async function miOfflineOutboxList(contextKey) {
  return miOfflineRequest("outbox", "readonly", objectStore => objectStore.index("byContext").getAll(contextKey));
}
async function miOfflineOutboxDelete(id) {
  return miOfflineDelete("outbox", id);
}
async function miOfflineOutboxClear(contextKey) {
  const records = await miOfflineOutboxList(contextKey);
  for (const record of records || []) await miOfflineOutboxDelete(record.id);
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
    try { LS.setItem("mi_meta_" + key, JSON.stringify(value)); }
    catch (fallbackError) {
      throw new Error("Impossible d'enregistrer les paramètres locaux : " + (fallbackError?.message || error?.message || "stockage indisponible"));
    }
  }
}
async function miOfflineContextGet(key) {
  try {
    const stored = await miOfflineGet("contexts", key);
    if (stored) return stored;
  } catch (_) {}
  try {
    const raw = LS.getItem(key);
    return raw ? { key, data: JSON.parse(raw), updatedAt: Date.now() } : null;
  } catch (_) { return null; }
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
    try {
      LS.setItem(miStorageKey, JSON.stringify(record.data));
    } catch (fallbackError) {
      throw new Error("IndexedDB et le stockage de secours sont indisponibles : " + (fallbackError?.message || error?.message || "espace local insuffisant"));
    }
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
  return null;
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
  // Migrer l'ancienne sauvegarde globale une seule fois dans le contexte
  // actif, puis supprimer la clé globale pour éviter qu'une autre boutique
  // puisse restaurer accidentellement les données de celle-ci.
  try {
    const legacyBackup = LS.getItem("smbak");
    if (legacyBackup) {
      const oldData = JSON.parse(legacyBackup);
      const existing = await miOfflineGetBackups(miStorageKey).catch(() => []);
      const currentAuto = LS.getItem(miStorageKey + "::auto_backup");
      if (oldData && oldData.s && Array.isArray(oldData.p) && !existing.length && !currentAuto) {
        const legacyRecord = {
          id: miStorageKey + "::legacy", contextKey: miStorageKey,
          createdAt: 1, data: oldData
        };
        try {
          await miOfflinePut("backups", legacyRecord);
        } catch (_) {
          LS.setItem(miStorageKey + "::auto_backup", JSON.stringify({
            createdAt: 1, data: oldData
          }));
        }
        LS.removeItem("smbak");
      }
    }
  } catch (error) {
    console.warn("ManageInk legacy backup migration:", error);
  }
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
    if (D.s.lock && miHasLocalPin) showLock();
    if (offline) {
      document.body.dataset.offline = "true";
      miUpdateNetworkStatus();
    } else {
      delete document.body.dataset.offline;
      miUpdateNetworkStatus();
    }
    if (!miHasLocalPin) miEnsureOfflineAccessPin();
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

function miEnsureOfflineAccessPin() {
  if (miHasLocalPin || !navigator.onLine) return;
  const fields =
    '<label>Créer un code PIN local (4 à 8 chiffres)</label>' +
    '<input name="pin" type="password" inputmode="numeric" pattern="[0-9]{4,8}" minlength="4" maxlength="8" autocomplete="new-password" required>' +
    '<label>Confirmer le code PIN</label>' +
    '<input name="pin_confirm" type="password" inputmode="numeric" pattern="[0-9]{4,8}" minlength="4" maxlength="8" autocomplete="new-password" required>';
  miPanel(
    "Activer l'accès hors ligne",
    "Vos données sont conservées dans la base locale de cet appareil, sans expiration automatique. Créez un PIN pour les retrouver même après plusieurs semaines sans connexion ou lorsque votre session CRYPT aura expiré.",
    fields,
    "Enregistrer et activer",
    async form => {
      const pin = String(form.get("pin") || "");
      const confirmation = String(form.get("pin_confirm") || "");
      if (!/^\d{4,8}$/.test(pin)) throw new Error("Le PIN doit contenir 4 à 8 chiffres.");
      if (pin !== confirmation) throw new Error("Les deux codes PIN ne correspondent pas.");
      const persistenceRequest = miOfflineEnsurePersistence(true);
      await miOfflineSetPin(pin, miStorageKey);
      miHasLocalPin = true;
      const persistent = await persistenceRequest;
      await miOfflinePersistNow();
      await miOfflineMaybeBackup(true);
      document.getElementById("mi-auth").classList.remove("on");
      toast(persistent
        ? "Accès hors ligne activé · stockage protégé sur cet appareil."
        : "Accès hors ligne activé · exportez aussi une sauvegarde JSON.");
      draw();
    },
    "Se déconnecter",
    () => window.miLogout()
  );
}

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
    await miOfflineEnsurePersistence(false);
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

V.set0 = function() {
  const s = D.s || {};
  const storeId = window.MANAGEINK_ACTIVE_STORE?.id || "";
  const workspaceName = miActiveWorkspace?.name || "Espace de travail";
  const pinLabel = miHasLocalPin ? "PIN configuré — laisser vide pour le conserver" : "Choisir un PIN de 4 à 8 chiffres";
  const network = navigator.onLine ? "Connecté" : "Hors ligne";
  return `
    <h2>Paramètres</h2>
    <p class="mut" style="margin:4px 0 16px">Ces réglages sont enregistrés sur cet appareil pour la boutique active.</p>
    <div class="sn">Informations de la boutique</div>
    <div class="cd" style="display:grid;gap:10px">
      <label>Nom de la boutique<input id="mi-setting-shop" value="${miEscape(s.shop || "")}" autocomplete="organization" style="display:block;width:100%;margin-top:5px"></label>
      <label>Numéro de téléphone<input id="mi-setting-phone" value="${miEscape(s.tel || "")}" inputmode="tel" style="display:block;width:100%;margin-top:5px"></label>
      <label>Adresse physique<input id="mi-setting-address" value="${miEscape(s.adr || "")}" style="display:block;width:100%;margin-top:5px"></label>
      <label>Devise principale<input id="mi-setting-currency" value="${miEscape(s.cur || "FC")}" maxlength="8" style="display:block;width:100%;margin-top:5px"></label>
      <div><small class="mut">Identifiant de la boutique</small><div style="display:flex;gap:8px;align-items:center;flex-wrap:wrap"><code style="overflow-wrap:anywhere">${miEscape(storeId || "Indisponible")}</code><button class="b" type="button" onclick="copyStoreId()">Copier</button></div></div>
      <div><small class="mut">Espace de travail</small><b style="display:block;margin-top:4px">${miEscape(workspaceName)}</b></div>
    </div>

    <div class="sn">Sécurité locale</div>
    <div class="cd" style="display:grid;gap:10px">
      <label>Code PIN local<input id="mi-setting-pin" type="password" inputmode="numeric" pattern="[0-9]{4,8}" minlength="4" maxlength="8" autocomplete="new-password" placeholder="${pinLabel}" style="display:block;width:100%;margin-top:5px"></label>
      <label style="display:flex;align-items:center;gap:9px"><input id="mi-setting-lock" type="checkbox" style="width:auto" ${s.lock ? "checked" : ""}> Verrouiller la boutique lorsqu'on quitte l'application</label>
      <div class="mut" style="font-size:12px">État du PIN : <b>${miHasLocalPin ? "Configuré" : "Non configuré"}</b></div>
      <div style="display:flex;gap:8px;flex-wrap:wrap"><button class="b" type="button" onclick="miSettingsRemovePin()" ${miHasLocalPin ? "" : "disabled"}>Retirer le PIN</button></div>
    </div>

    <div class="sn">Stockage et sauvegardes locales</div>
    <div class="cd" style="display:grid;gap:8px">
      <div class="rw"><span class="mut">Stockage principal</span><b>Base locale IndexedDB</b></div>
      <div class="rw"><span class="mut">Conservation locale</span><b>Sans expiration automatique</b></div>
      <div class="rw"><span class="mut">Protection contre l’effacement automatique</span><b>${miOfflinePersistenceGranted ? "Accordée par le navigateur" : "Non confirmée"}</b></div>
      <div class="rw"><span class="mut">Connexion réseau</span><b id="mi-settings-network-state" data-state="${navigator.onLine ? "online" : "offline"}">${network === "Connecté" ? "Online" : "Offline"}</b></div>
      <div class="rw"><span class="mut">Synchronisation serveur</span><b>Optionnelle pour travailler hors ligne</b></div>
      <div class="rw"><span class="mut">Sauvegarde automatique</span><b>Une fois par jour · 14 derniers points de restauration</b></div>
      <p class="mut" style="font-size:12px">La base locale reste sur cet appareil même si vous ne vous connectez pas pendant deux mois. Elle n'est pas effacée à l'expiration du cookie CRYPT.</p>
      <button class="b" type="button" onclick="miOfflineRequestPersistence()">Protéger le stockage de cet appareil</button>
      <div style="display:flex;gap:8px;flex-wrap:wrap">
        <button class="b" type="button" onclick="miSettingsMakeBackup()">Créer une sauvegarde maintenant</button>
        <button class="b" type="button" onclick="miSettingsRestore()">Restaurer la dernière sauvegarde</button>
      </div>
      <div style="display:flex;gap:8px;flex-wrap:wrap">
        <button class="b pr" type="button" onclick="miSettingsExport()">Exporter JSON</button>
        <button class="b" type="button" onclick="miSettingsCsv()">Exporter CSV</button>
        <button class="b" type="button" onclick="document.getElementById('mi-settings-import-file').click()">Importer JSON</button>
        <input id="mi-settings-import-file" type="file" accept=".json,application/json" hidden onchange="miSettingsImport(this)">
      </div>
    </div>

    <div class="sn">Apparence</div>
    <div class="cd">
      <div class="rw"><span>Thème de l'interface</span><div class="rg"><label><input type="radio" name="mi-theme" ${document.documentElement.dataset.theme === "light" ? "checked" : ""} onchange="miSettingsTheme('light')"> Clair</label><label><input type="radio" name="mi-theme" ${document.documentElement.dataset.theme === "dark" ? "checked" : ""} onchange="miSettingsTheme('dark')"> Sombre</label></div></div>
      <div class="rw"><span class="mut">Version</span><b>1.9.2</b></div>
    </div>

    <div class="sn">Publicité et visibilité</div>
    <div class="cd" style="display:grid;gap:10px">
      <p class="mut" style="font-size:13px">Cette option utilise le service <b>CRYPT Design and Vision</b>. Nous créons des vidéos et des sites web sur mesure, adaptés aux besoins de votre boutique.</p>
      <div><a class="b pr" href="https://crypt-dv.vercel.app/" target="_blank" rel="noopener noreferrer" style="text-decoration:none">Faire de la publicité ↗</a></div>
    </div>

    <div class="sn">Enregistrer</div>
    <div class="cd" style="display:flex;gap:8px;flex-wrap:wrap">
      <button class="b pr" type="button" onclick="miSettingsSave()">Enregistrer les paramètres</button>
      <button class="b bad" type="button" onclick="miSettingsClearCurrentStore()">Effacer les données locales de cette boutique</button>
    </div>
    <div id="mi-settings-message" role="status" aria-live="polite" class="mut" style="padding:8px 2px"></div>
  `;
};

function miSettingsMessage(message, isError = false) {
  const host = document.getElementById("mi-settings-message");
  if (host) {
    host.textContent = message;
    host.style.color = isError ? "var(--bad)" : "var(--ok)";
  }
  if (typeof toast === "function") toast(message);
}

window.miSettingsSave = async function() {
  const shop = (document.getElementById("mi-setting-shop")?.value || "").trim();
  const phone = (document.getElementById("mi-setting-phone")?.value || "").trim();
  const address = (document.getElementById("mi-setting-address")?.value || "").trim();
  const currency = (document.getElementById("mi-setting-currency")?.value || "").trim();
  const pin = (document.getElementById("mi-setting-pin")?.value || "").trim();
  const lock = !!document.getElementById("mi-setting-lock")?.checked;

  if (shop.length < 2) return miSettingsMessage("Le nom de la boutique doit contenir au moins 2 caractères.", true);
  if (!currency || currency.length > 8) return miSettingsMessage("Saisissez une devise valide.", true);
  if (pin && !/^\d{4,8}$/.test(pin)) return miSettingsMessage("Le PIN doit contenir uniquement 4 à 8 chiffres.", true);

  try {
    if (pin) await miOfflineSetPin(pin, miStorageKey);
    if (lock && !miHasLocalPin) return miSettingsMessage("Configurez d'abord un PIN local pour activer le verrouillage.", true);

    D.s = D.s || {};
    D.s.shop = shop;
    D.s.tel = phone;
    D.s.adr = address;
    D.s.cur = currency;
    D.s.pin = "";
    D.s.lock = lock ? 1 : 0;

    await miOfflinePersistNow();
    await miOfflineMaybeBackup(true);
    draw();
    miSettingsMessage("Paramètres enregistrés sur cet appareil.");
  } catch (error) {
    console.error("ManageInk settings save:", error);
    miSettingsMessage("Échec de l'enregistrement : " + (error?.message || "erreur de stockage local"), true);
  }
};

window.miSettingsRemovePin = async function() {
  if (!miHasLocalPin) return miSettingsMessage("Aucun PIN local n'est configuré.", true);
  if (!await window.miConfirm("Retirer le PIN local de cette boutique ?","Retirer le PIN","Retirer",true)) return;
  try {
    await miOfflineDelete("meta", miOfflinePinKey(miStorageKey));
    try { LS.removeItem("mi_meta_" + miOfflinePinKey(miStorageKey)); } catch (_) {}
    miHasLocalPin = false;
    D.s.lock = 0;
    D.s.pin = "";
    await miOfflinePersistNow();
    draw();
    miSettingsMessage("PIN local retiré.");
  } catch (error) {
    miSettingsMessage("Impossible de retirer le PIN : " + (error?.message || "erreur locale"), true);
  }
};

window.miSettingsMakeBackup = async function() {
  try {
    await miOfflinePersistNow();
    await miOfflineMaybeBackup(true);
    miSettingsMessage("Sauvegarde locale créée.");
  } catch (error) {
    miSettingsMessage("Échec de la sauvegarde : " + (error?.message || "erreur locale"), true);
  }
};

window.miSettingsRestore = async function() {
  try {
    const backup = await miOfflineLoadBackup();
    if (!backup?.data) return miSettingsMessage("Aucune sauvegarde locale n'est disponible.", true);
    const date = backup.createdAt ? new Date(backup.createdAt).toLocaleString("fr-FR") : "ancienne sauvegarde";
    if (!await window.miConfirm("Restaurer la sauvegarde du " + date + " ? Les données actuelles de cette boutique seront remplacées.","Restaurer une sauvegarde","Restaurer",true)) return;
    const restored = miOfflineClone(backup.data);
    if (!restored || !Array.isArray(restored.p) || !restored.s) throw new Error("Le fichier de sauvegarde ne contient pas de données ManageInk valides.");
    D = restored;
    D.s.pin = "";
    await miOfflinePersistNow();
    draw();
    miSettingsMessage("Sauvegarde restaurée.");
  } catch (error) {
    miSettingsMessage("Échec de la restauration : " + (error?.message || "erreur locale"), true);
  }
};

window.miSettingsExport = function() {
  try {
    const payload = {
      format: "manageink-local-backup-v2",
      createdAt: new Date().toISOString(),
      identity: miIdentity ? { crypt_id: miIdentity.crypt_id, email: miIdentity.email } : null,
      workspace: miActiveWorkspace,
      store: miActiveStore,
      data: D
    };
    const anchor = document.createElement("a");
    const url = URL.createObjectURL(new Blob([JSON.stringify(payload, null, 2)], { type: "application/json" }));
    anchor.href = url;
    anchor.download = "manageink_" + (miActiveStore?.name || "sauvegarde").replace(/[^a-z0-9_-]/gi, "_") + "_" + now()[0] + ".json";
    anchor.click();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
    miSettingsMessage("Export JSON préparé.");
  } catch (error) {
    miSettingsMessage("Échec de l'export : " + (error?.message || "erreur locale"), true);
  }
};

window.miSettingsCsv = function() {
  try {
    if (typeof csv !== "function") throw new Error("Export CSV indisponible.");
    csv();
    miSettingsMessage("Export CSV préparé.");
  } catch (error) {
    miSettingsMessage(error?.message || "Export CSV impossible.", true);
  }
};

window.miSettingsImport = function(input) {
  const file = input?.files?.[0];
  if (!file) return;
  const reader = new FileReader();
  reader.onload = async () => {
    try {
      const parsed = JSON.parse(String(reader.result || ""));
      const imported = parsed?.format === "manageink-local-backup-v2" ? parsed.data : parsed;
      if (!imported || !Array.isArray(imported.p) || !imported.s) throw new Error("Le fichier ne contient pas une sauvegarde ManageInk valide.");
      if (!await window.miConfirm("Importer cette sauvegarde dans la boutique active ? Les données actuelles seront remplacées.","Importer une sauvegarde","Importer",true)) return;
      const safeData = miOfflineClone(imported);
      const importedPin = String(safeData.s.pin || "");
      safeData.s.pin = "";
      if (importedPin && /^\d{4,8}$/.test(importedPin) && !miHasLocalPin) await miOfflineSetPin(importedPin, miStorageKey);
      D = safeData;
      await miOfflinePersistNow();
      draw();
      miSettingsMessage("Sauvegarde importée.");
    } catch (error) {
      miSettingsMessage("Import impossible : " + (error?.message || "fichier invalide"), true);
    } finally {
      input.value = "";
    }
  };
  reader.onerror = () => {
    miSettingsMessage("Impossible de lire ce fichier.", true);
    input.value = "";
  };
  reader.readAsText(file);
};

window.miSettingsTheme = function(theme) {
  if (!["dark", "light"].includes(theme)) return;
  document.documentElement.dataset.theme = theme;
  try { localStorage.setItem("smt", theme); } catch (_) {}
  draw();
};

window.miSettingsClearCurrentStore = async function() {
  if (!await window.miConfirm("Effacer les données et les sauvegardes locales de cette boutique sur cet appareil ? Les autres boutiques ne seront pas touchées.","Effacer les données locales","Effacer",true)) return;
  try {
    if (miOfflineSaveTimer) {
      clearTimeout(miOfflineSaveTimer);
      miOfflineSaveTimer = null;
    }
    await miOfflineDelete("contexts", miStorageKey);
    const backups = await miOfflineGetBackups(miStorageKey);
    for (const backup of backups) await miOfflineDelete("backups", backup.id);
    await miOfflineDelete("meta", miOfflinePinKey(miStorageKey));
    try {
      LS.removeItem(miStorageKey);
      LS.removeItem("mi_meta_" + miOfflinePinKey(miStorageKey));
      LS.removeItem(miStorageKey + "::auto_backup");
    } catch (_) {}
    miHasLocalPin = false;
    D = { p: [], sa: [], pu: [], db: [], rh: [], ch: [], ds: [],
      s: { shop: miActiveStore?.name || "", tel: "", adr: "", cur: "FC", pin: "", lock: 0 } };
    await miOfflinePersistNow();
    draw();
    miSettingsMessage("Données locales de cette boutique effacées.");
  } catch (error) {
    miSettingsMessage("Impossible d'effacer les données : " + (error?.message || "erreur locale"), true);
  }
};

// Alias historiques : le reste de l'interface peut continuer à appeler ces noms.
window.sets = window.miSettingsSave;
window.rest = window.miSettingsRestore;
window.bkp = window.miSettingsExport;
window.impf = window.miSettingsImport;
window.rst = window.miSettingsClearCurrentStore;

function miUpdateNetworkStatus() {
  const host = document.getElementById("mi-settings-network-state");
  if (!host) return;
  const online = navigator.onLine;
  host.textContent = online ? "Online" : "Offline";
  host.dataset.state = online ? "online" : "offline";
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

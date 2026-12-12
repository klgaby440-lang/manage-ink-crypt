/* ManageInk step 4: durable outbox, bidirectional sync and per-device stock leases. */
(function () {
  "use strict";

  var activeContext = "";
  var syncReady = false;
  var busy = false;
  var pushAgain = false;
  var suppressQueue = false;
  var originalPersist = null;
  var registeredDevices = [];
  var devicesRefreshedAt = 0;
  var personnelCache = null;
  var authBlocked = false;

  function storeId() { return window.MANAGEINK_ACTIVE_STORE && window.MANAGEINK_ACTIVE_STORE.id || ""; }
  function ctxKey() { return typeof miStorageKey === "string" ? miStorageKey : ""; }
  function stateKey() { return "mi_sync:" + ctxKey(); }
  function clone(value) { return JSON.parse(JSON.stringify(value)); }
  function makeId() { return crypto.randomUUID(); }
  function now() { return Date.now(); }
  function admin() {
    var role = String(window.MANAGEINK_ACTIVE_STORE && window.MANAGEINK_ACTIVE_STORE.role || "").toLowerCase();
    return role === "admin" || role === "owner";
  }
  function canManageStock() {
    var role = String(window.MANAGEINK_ACTIVE_STORE && window.MANAGEINK_ACTIVE_STORE.role || "").toLowerCase();
    return role === "admin" || role === "owner" || role === "manager_stock";
  }
  function setStatus(message) {
    var el = document.getElementById("mi-sync-status");
    if (el) el.textContent = message;
  }
  function escapeHtml(value) {
    return String(value == null ? "" : value).replace(/[&<>"']/g, function (c) {
      return ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[c];
    });
  }
  function transactionIds(data) {
    return (data && Array.isArray(data.transactions) ? data.transactions : [])
      .map(function (row) { return String(row.id); });
  }
  function hasLocalData(data) {
    return !!(data && (
      (data.p && data.p.length) || (data.transactions && data.transactions.length) ||
      (data.sa && data.sa.length) || (data.pu && data.pu.length) ||
      (data.db && data.db.length) || (data.ch && data.ch.length)
    ));
  }
  function serverSnapshot(value) {
    var snapshot = clone(value);
    if (snapshot && snapshot.s && typeof snapshot.s === "object") {
      delete snapshot.s.pin;
      delete snapshot.s.lock;
    }
    return snapshot;
  }
  function preserveLocalDeviceSettings(snapshot) {
    var incoming = clone(snapshot);
    var localSettings = D && D.s ? D.s : {};
    if (!incoming.s || typeof incoming.s !== "object") incoming.s = {};
    if (Object.prototype.hasOwnProperty.call(localSettings, "pin")) incoming.s.pin = localSettings.pin;
    if (Object.prototype.hasOwnProperty.call(localSettings, "lock")) incoming.s.lock = localSettings.lock;
    return incoming;
  }
  function canonical(value) {
    if (Array.isArray(value)) return value.map(canonical);
    if (value && typeof value === "object") {
      var result = {};
      Object.keys(value).sort().forEach(function (key) { result[key] = canonical(value[key]); });
      return result;
    }
    return value;
  }
  async function digest(value) {
    var bytes = new TextEncoder().encode(JSON.stringify(canonical(serverSnapshot(value))));
    var sum = await crypto.subtle.digest("SHA-256", bytes);
    return Array.from(new Uint8Array(sum)).map(function (x) {
      return x.toString(16).padStart(2, "0");
    }).join("");
  }
  async function readState() {
    var value = await miOfflineMetaGet(stateKey());
    if (value) return value;
    return {
      deviceId: "",
      serverRevision: 0,
      cursor: 0,
      initialized: false,
      lastSyncedHash: "",
      lastQueuedHash: "",
      seenTransactionIds: null,
      leases: [],
      available: [],
      conflict: null
    };
  }
  async function writeState(state) {
    await miOfflineMetaPut(stateKey(), state);
  }
  async function listOutbox() {
    var rows = await miOfflineOutboxList(ctxKey());
    return (rows || []).sort(function (a, b) { return a.createdAt - b.createdAt; });
  }
  async function clearOutbox() {
    await miOfflineOutboxClear(ctxKey());
  }
  async function removeOutbox(id) {
    await miOfflineOutboxDelete(id);
  }
  async function request(path, method, payload) {
    var headers = {};
    if (payload) headers["Content-Type"] = "application/json";
    if (method && method.toUpperCase() !== "GET") {
      var cookie = document.cookie.split(";").map(function (value) { return value.trim(); })
        .find(function (value) { return value.indexOf("manageink_csrf=") === 0; });
      if (cookie) headers["X-ManageInk-CSRF"] = decodeURIComponent(cookie.slice("manageink_csrf=".length));
    }
    var response = await fetch(path, {
      method: method || "GET",
      credentials: "same-origin",
      headers: headers,
      body: payload ? JSON.stringify(payload) : undefined
    });
    var result;
    try { result = await response.json(); }
    catch (_) { throw new Error("Réponse illisible du serveur de synchronisation."); }
    if (!response.ok) {
      var error = new Error(result.detail || result.message || "Synchronisation refusée.");
      error.status = response.status;
      throw error;
    }
    return result;
  }
  async function registerDevice(state) {
    if (!state.deviceId) {
      state.deviceId = makeId();
      await writeState(state);
    }
    var registration = await request("/api/sync/device", "POST", {
      store_id: storeId(),
      device_id: state.deviceId,
      device_name: (navigator.userAgent || "Appareil ManageInk").slice(0, 100)
    });
    if (registration.status === "pending") {
      throw new Error("Cet appareil est en attente d'approbation par l'administrateur de la boutique.");
    }
  }
  async function pull(state) {
    return request(
      "/api/sync/pull?store_id=" + encodeURIComponent(storeId()) +
      "&device_id=" + encodeURIComponent(state.deviceId) +
      "&cursor=" + encodeURIComponent(state.cursor || 0),
      "GET"
    );
  }
  async function refreshRegisteredDevices(force) {
    if (!navigator.onLine || !canManageStock()) return registeredDevices;
    if (!force && now() - devicesRefreshedAt < 30000) return registeredDevices;
    var result = await request("/api/sync/devices?store_id=" + encodeURIComponent(storeId()), "GET");
    registeredDevices = result.devices || [];
    devicesRefreshedAt = now();
    return registeredDevices;
  }
  async function queueSnapshot(snapshot, state, forcedType) {
    var outgoingSnapshot = serverSnapshot(snapshot);
    var snapshotHash = await digest(outgoingSnapshot);
    if (snapshotHash === state.lastQueuedHash) return null;
    var pending = await listOutbox();
    var type = forcedType || (!state.initialized && state.serverRevision === 0 && pending.length === 0 ? "bootstrap" : "snapshot");
    if (type === "bootstrap" && !admin()) {
      setStatus("La synchronisation doit être initialisée par l'administrateur de la boutique.");
      return null;
    }
    var operationId = makeId();
    var operation = {
      id: operationId,
      operationId: operationId,
      contextKey: ctxKey(),
      operationType: type,
      baseRevision: Number(state.serverRevision || 0) + pending.length,
      snapshot: outgoingSnapshot,
      hash: snapshotHash,
      createdAt: now(),
      attempts: 0
    };
    await miOfflineOutboxPut(operation);
    state.lastQueuedHash = snapshotHash;
    await writeState(state);
    return operation;
  }

  async function persistAndQueue() {
    // IndexedDB/local storage is the source of truth. A remote conflict, an
    // expired session or an unavailable server must never block a local write.
    var result = await originalPersist.apply(this, arguments);
    if (suppressQueue || !storeId() || !ctxKey() || !D || !D.s) return result;
    try {
      var state = await readState();
      var snapshot = clone(D);
      state.seenTransactionIds = transactionIds(snapshot);
      if (state.conflict) {
        state.conflict.localSnapshot = clone(snapshot);
        await writeState(state);
        setStatus("Données locales enregistrées · fusion automatique à la prochaine synchronisation.");
      } else if (state.initialized || admin()) {
        var queued = await queueSnapshot(snapshot, state);
        await writeState(state);
        if (navigator.onLine && queued) {
          if (busy) pushAgain = true;
          else window.setTimeout(function () { miSyncPush(); }, 0);
        }
      } else {
        await writeState(state);
        setStatus("Données locales enregistrées · attente de l'initialisation par l'administrateur.");
      }
      if (state.conflict && navigator.onLine) {
        if (busy) pushAgain = true;
        else window.setTimeout(function () { syncStart(); }, 0);
      }
    } catch (syncError) {
      setStatus("Données locales enregistrées · synchronisation à reprendre : " + (syncError.message || "erreur"));
      console.warn("ManageInk sync queue:", syncError);
    }
    return result;
  }
  if (typeof window.miOfflinePersistNow === "function" && !window.__miSyncPersistWrapped) {
    originalPersist = window.miOfflinePersistNow;
    window.miOfflinePersistNow = persistAndQueue;
    window.__miSyncPersistWrapped = true;
  }

  async function persistRemoteSnapshot(snapshot) {
    suppressQueue = true;
    try {
      D = preserveLocalDeviceSettings(snapshot);
      if (typeof originalPersist === "function") await originalPersist();
      if (typeof draw === "function") draw();
    } finally {
      suppressQueue = false;
    }
  }

  async function saveConflictBackup(state) {
    var localSnapshot = state.conflict && state.conflict.localSnapshot || clone(D);
    await miOfflinePut("backups", {
      id: ctxKey() + "::sync-conflict::" + now(),
      contextKey: ctxKey(),
      createdAt: now(),
      reason: "Copie locale avant résolution d'un conflit de synchronisation",
      data: clone(localSnapshot)
    });
  }

  function unionRows(remoteRows, localRows) {
    var map = new Map();
    (remoteRows || []).forEach(function (row) {
      var key = row && row.id != null ? String(row.id) : JSON.stringify(row);
      map.set(key, clone(row));
    });
    (localRows || []).forEach(function (row) {
      var key = row && row.id != null ? String(row.id) : JSON.stringify(row);
      if (!map.has(key)) map.set(key, clone(row));
    });
    return Array.from(map.values());
  }
  function mergeSnapshots(remote, local) {
    var merged = Object.assign({}, clone(remote), clone(local));
    var remoteIds = new Set((remote.transactions || []).map(function (tx) { return String(tx.id); }));
    var localNewTx = (local.transactions || []).filter(function (tx) { return !remoteIds.has(String(tx.id)); });
    var productMap = new Map((remote.p || []).map(function (p) { return [String(p.id), clone(p)]; }));
    (local.p || []).forEach(function (p) {
      var key = String(p.id);
      if (!productMap.has(key)) productMap.set(key, clone(p));
      else {
        var base = productMap.get(key);
        ["n", "a", "v", "t", "barcode", "active"].forEach(function (field) {
          if (p[field] !== undefined) base[field] = p[field];
        });
      }
    });
    var deltas = {};
    localNewTx.forEach(function (tx) {
      (tx.lines || []).forEach(function (line) {
        var key = String(line.productId);
        deltas[key] = (deltas[key] || 0) + Number(line.delta || 0);
      });
    });
    productMap.forEach(function (product, key) {
      var serverProduct = (remote.p || []).find(function (p) { return String(p.id) === key; });
      product.q = Number(serverProduct ? serverProduct.q : 0) + Number(deltas[key] || 0);
    });
    merged.p = Array.from(productMap.values());
    [
      "transactions", "movements", "sa", "pu", "rh", "ds", "ch",
      "priceHistory", "returns", "losses"
    ].forEach(function (key) {
      merged[key] = unionRows(remote[key], local[key]);
    });
    // Les dettes ont un solde mutable : fusion prudente par identifiant.
    merged.db = unionRows(remote.db, local.db);
    return merged;
  }

  async function autoMergeConflict(state) {
    var conflict = state && state.conflict;
    if (!conflict || !conflict.remoteSnapshot) return false;
    var remote = conflict.remoteSnapshot;
    var local = clone(D);
    await miOfflinePut("backups", {
      id: ctxKey() + "::sync-auto-merge::" + now(),
      contextKey: ctxKey(),
      createdAt: now(),
      reason: "Copie locale avant fusion automatique",
      data: clone(local)
    });
    var merged = mergeSnapshots(remote, local);
    await clearOutbox();
    D = preserveLocalDeviceSettings(merged);
    state.serverRevision = Number(conflict.remoteRevision || state.serverRevision || 0);
    state.cursor = state.serverRevision;
    state.initialized = true;
    state.lastSyncedHash = await digest(remote);
    state.lastQueuedHash = state.lastSyncedHash;
    state.seenTransactionIds = transactionIds(merged);
    state.conflict = null;
    await writeState(state);
    suppressQueue = true;
    try {
      if (typeof originalPersist === "function") await originalPersist();
    } finally {
      suppressQueue = false;
    }
    var queued = await queueSnapshot(clone(D), state, "snapshot");
    if (!queued) throw new Error("La fusion locale n'a pas été mise en file.");
    await writeState(state);
    syncReady = true;
    if (typeof draw === "function") draw();
    setStatus("Conflit fusionné · reprise de la synchronisation automatique.");
    return true;
  }

  async function applyRemote(remote, state) {
    if (!remote.snapshot) return;
    await persistRemoteSnapshot(remote.snapshot);
    state.serverRevision = remote.revision;
    state.cursor = remote.cursor;
    state.initialized = true;
    state.lastSyncedHash = await digest(remote.snapshot);
    state.lastQueuedHash = state.lastSyncedHash;
    state.seenTransactionIds = transactionIds(remote.snapshot);
    state.memberRole = remote.role || state.memberRole || "";
    if (remote.role && window.MANAGEINK_ACTIVE_STORE) window.MANAGEINK_ACTIVE_STORE.role = remote.role;
    state.conflict = null;
    await writeState(state);
  }

  async function reconcilePull(state) {
    var remote = await pull(state);
    if (remote.role && window.MANAGEINK_ACTIVE_STORE) window.MANAGEINK_ACTIVE_STORE.role = remote.role;
    var pending = await listOutbox();
    if (!pending.length && state.memberRole && remote.role && state.memberRole !== remote.role) {
      await applyRemote(remote, state);
      return true;
    }
    if (!remote.initialized) {
      if (state.initialized || state.serverRevision > 0) {
        state.conflict = { code: "server_state_missing", message: "L'état serveur a disparu. Aucune donnée locale n'est remplacée." };
        await writeState(state);
        return false;
      }
      if (pending.length) return true;
      if (!admin()) {
        setStatus("En attente de l'administrateur : la synchronisation de cette boutique n'est pas initialisée.");
        return false;
      }
      state.initialized = false;
      state.serverRevision = 0;
      state.seenTransactionIds = transactionIds(D);
      await writeState(state);
      await queueSnapshot(clone(D), state, "bootstrap");
      return true;
    }
    if (pending.length) {
      var last = pending[pending.length - 1];
      if (remote.revision !== Number(state.serverRevision || 0)) {
        state.conflict = {
          code: "revision_conflict",
          message: "Une autre caisse a synchronisé des changements.",
          remoteRevision: remote.revision,
          remoteSnapshot: remote.snapshot,
          localSnapshot: last.snapshot
        };
        await writeState(state);
        return false;
      }
      return true;
    }

    var currentHash = await digest(D);
    if (!state.lastSyncedHash) {
      if (!hasLocalData(D) || currentHash === remote.checksum) {
        await applyRemote(remote, state);
      } else {
        state.conflict = {
          code: "local_data_precedes_server",
          message: "Des données locales existent avant la première synchronisation de cet appareil.",
          remoteRevision: remote.revision,
          remoteSnapshot: remote.snapshot,
          localSnapshot: clone(D)
        };
        await writeState(state);
      }
      return false;
    }
    if (currentHash !== state.lastSyncedHash) {
      await queueSnapshot(clone(D), state, "snapshot");
      return true;
    }
    // A push can be accepted at this revision after another device's
    // event was merged into the canonical snapshot. Compare payload hashes as
    // well as revisions so this device also adopts the combined stock.
    var remoteHash = await digest(remote.snapshot);
    if (remote.revision > Number(state.serverRevision || 0) || remoteHash !== currentHash) {
      await applyRemote(remote, state);
    } else {
      state.cursor = remote.cursor;
      await writeState(state);
    }
    return true;
  }

  async function miSyncPush() {
    if (authBlocked) return false;
    if (!navigator.onLine) {
      setStatus("Hors ligne · les opérations restent conservées dans l'outbox.");
      return false;
    }
    if (busy) return false;
    busy = true;
    try {
      var state = await readState();
      if (!state.deviceId) throw new Error("Appareil non enregistré.");
      var pending = await listOutbox();
      if (!pending.length) return true;
      // Un instantané par requête : limite la taille des paquets et permet
      // de reprendre exactement à la prochaine opération après une coupure.
      for (var offset = 0; offset < pending.length; offset += 1) {
        var batch = pending.slice(offset, offset + 1);
        var result = await request("/api/sync/push", "POST", {
          store_id: storeId(),
          device_id: state.deviceId,
          operations: batch.map(function (op) {
            return {
              operation_id: op.operationId || op.id,
              base_revision: op.baseRevision,
              operation_type: op.operationType,
              snapshot: op.snapshot
            };
          })
        });
        for (var i = 0; i < (result.results || []).length; i++) {
          var receipt = result.results[i];
          var item = batch.find(function (op) { return (op.operationId || op.id) === receipt.operation_id; });
          if (!item) continue;
          if (receipt.status === "accepted" || receipt.status === "duplicate") {
            await removeOutbox(item.id);
            state.serverRevision = Math.max(Number(state.serverRevision || 0), Number(receipt.revision || 0));
            state.initialized = true;
            state.lastSyncedHash = item.hash || await digest(item.snapshot);
            state.seenTransactionIds = transactionIds(item.snapshot);
          } else if (receipt.status === "conflict") {
            var remote = await pull(state).catch(function () { return null; });
            state.conflict = {
              code: receipt.code || "revision_conflict",
              message: receipt.message || "Conflit de synchronisation.",
              remoteRevision: Number(receipt.current_revision || (remote && remote.revision) || state.serverRevision),
              remoteSnapshot: remote && remote.snapshot || null,
              localSnapshot: item.snapshot
            };
            await writeState(state);
            setStatus("Conflit détecté · fusion automatique en cours.");
            if (receipt.code === "revision_conflict" && remote && remote.snapshot) {
              await autoMergeConflict(state);
              pushAgain = true;
            }
            return false;
          } else {
            state.lastError = receipt.message || "Opération non confirmée.";
            await writeState(state);
            setStatus("Opération en attente · " + state.lastError);
            return false;
          }
        }
        await writeState(state);
        if ((result.results || []).some(function (r) {
          return r.status === "conflict" || r.status === "rejected" || r.status === "retry";
        })) return false;
      }
      var remaining = await listOutbox();
      if (!remaining.length) {
        state.lastQueuedHash = state.lastSyncedHash;
        state.conflict = null;
        await writeState(state);
        setStatus("Synchronisation terminée · révision " + state.serverRevision + ".");
        await reconcilePull(state);

        return true;
      }
      setStatus(remaining.length + " opération(s) restent en attente.");
      return false;
    } catch (error) {
      if (error && error.status === 401) {
        authBlocked = true;
        setStatus("Session CRYPT expirée · reconnectez-vous. Les opérations restent enregistrées sur cet appareil.");
      } else {
        setStatus("Synchronisation interrompue · reprise possible : " + (error.message || "erreur réseau"));
      }
      return false;
    } finally {
      busy = false;
      renderStatus();
      if (pushAgain && navigator.onLine) {
        pushAgain = false;
        setTimeout(async function () {
          var latestState = await readState().catch(function () { return null; });
          if (latestState && !latestState.conflict && (await listOutbox()).length) {
            miSyncPush();
          }
        }, 0);
      }
    }
  }

  async function syncStart() {
    if (authBlocked || !storeId() || !ctxKey()) return;
    if (activeContext !== ctxKey()) {
      activeContext = ctxKey();
      syncReady = false;
    }
    var state = await readState();
    if (!navigator.onLine) {
      if (!Array.isArray(state.seenTransactionIds)) state.seenTransactionIds = transactionIds(D);
      syncReady = true;
      await writeState(state);
      if (!state.initialized && admin() && !(await listOutbox()).length) {
        await queueSnapshot(clone(D), state, "bootstrap");
      } else if (state.initialized && await digest(D) !== state.lastSyncedHash) {
        await queueSnapshot(clone(D), state, "snapshot");
      }
      setStatus("Hors ligne · " + (await listOutbox()).length + " opération(s) dans l'outbox.");
      renderStatus();
      return;
    }
    try {
      await registerDevice(state);
      state = await readState();
      if (!Array.isArray(state.seenTransactionIds)) {
        state.seenTransactionIds = transactionIds(D);
        await writeState(state);
      }
      await reconcilePull(state);
      state = await readState();
      if (state.conflict && state.conflict.remoteSnapshot) {
        await autoMergeConflict(state);
        state = await readState();
      }
      syncReady = !state.conflict;
      if (syncReady && (await listOutbox()).length) await miSyncPush();
      state = await readState();

      if (canManageStock()) await refreshRegisteredDevices(true).catch(function () {});
    } catch (error) {
      if (error && error.status === 401) {
        authBlocked = true;
        syncReady = false;
        setStatus("Session CRYPT expirée · reconnectez-vous pour reprendre la synchronisation. Les données locales sont conservées.");
      } else {
        syncReady = !!state.initialized || !!storeId();
        setStatus("Mode local conservé · serveur indisponible : " + (error.message || "erreur réseau"));
      }
    }
    renderStatus();
  }

  window.miSyncResolveConflict = async function (mode) {
    var state = await readState();
    var conflict = state.conflict;
    if (!conflict || !conflict.remoteSnapshot) return toast("Aucun conflit récupérable à résoudre.");
    if (mode === "remote") {
      var localCopy = clone(D);
      await miOfflinePut("backups", {
        id: ctxKey() + "::sync-conflict::" + now(),
        contextKey: ctxKey(),
        createdAt: now(),
        reason: "Copie locale avant résolution du conflit",
        data: localCopy
      });
      await clearOutbox();
      await persistRemoteSnapshot(conflict.remoteSnapshot);
      state.serverRevision = conflict.remoteRevision;
      state.cursor = conflict.remoteRevision;
      state.initialized = true;
      state.lastSyncedHash = await digest(conflict.remoteSnapshot);
      state.lastQueuedHash = state.lastSyncedHash;
      state.seenTransactionIds = transactionIds(conflict.remoteSnapshot);
      state.conflict = null;
      await writeState(state);

      syncReady = true;
      draw();
      return toast("Version serveur chargée. La copie locale reste dans les sauvegardes.");
    }
    if (mode === "merge") {
      var local = clone(D);
      await miOfflinePut("backups", {
        id: ctxKey() + "::sync-conflict::" + now(),
        contextKey: ctxKey(),
        createdAt: now(),
        reason: "Copie locale avant fusion",
        data: clone(local)
      });
      var merged = mergeSnapshots(conflict.remoteSnapshot, local);
      await clearOutbox();
      D = preserveLocalDeviceSettings(merged);
      state.serverRevision = conflict.remoteRevision;
      state.cursor = conflict.remoteRevision;
      state.initialized = true;
      state.lastSyncedHash = await digest(conflict.remoteSnapshot);
      state.lastQueuedHash = state.lastSyncedHash;
      state.seenTransactionIds = transactionIds(merged);
      state.conflict = null;
      await writeState(state);
      // En fusion, on conserve les quotas déjà débités localement et on n'en
      // redéduit pas : les nouvelles transactions sont envoyées au serveur.
      suppressQueue = true;
      try {
        var queued = await queueSnapshot(clone(D), state, "snapshot");
        if (!queued) throw new Error("La fusion n'a pas pu être mise en file.");
        if (typeof originalPersist === "function") await originalPersist();
      } finally { suppressQueue = false; }
      syncReady = true;
      draw();
      return miSyncPush();
    }
    return toast("Mode de résolution inconnu.");
  };

  window.miSyncReauthenticate = function () {
    if (typeof window.miRequireReauth === "function") {
      window.miRequireReauth("Reconnectez-vous avec votre compte CRYPT. Les ventes, articles et opérations non synchronisés sont conservés localement.");
    } else {
      toast("Reconnectez-vous à votre compte CRYPT pour reprendre la synchronisation.");
    }
  };

  window.miSyncNow = async function () {
    if (authBlocked) return window.miSyncReauthenticate();
    if (!navigator.onLine) return toast("Aucune connexion. Les données restent enregistrées sur cet appareil.");
    await syncStart();
    var state = await readState();
    if (!state.conflict && (await listOutbox()).length) await miSyncPush();
    renderStatus();
  };

  window.miSyncRefreshDevices = async function () {
    if (!canManageStock()) return toast("Accès réservé à l'administrateur et au gestionnaire de stock.");
    if (!navigator.onLine) return toast("Connecte-toi pour actualiser la liste des caisses.");
    try {
      await refreshRegisteredDevices(true);
      renderStatus();
      toast(registeredDevices.length + " caisse(s) enregistrée(s).");
    } catch (error) { toast(error.message || "Liste des caisses indisponible."); }
  };

  function roleName(role) {
    return ({owner:"Propriétaire",admin:"Administrateur",manager_stock:"Gestionnaire de stock",cashier:"Caissier"})[role] || role;
  }

  function renderPersonnel(data) {
    var host = document.getElementById("mi-personnel-list");
    if (!host) return;
    var identity = window.MANAGEINK_IDENTITY || {};
    var members = data && data.members || [];
    var invites = data && data.pending_invitations || [];
    var rows = members.map(function (member) {
      var isSelf = String(member.crypt_id) === String(identity.crypt_id);
      var label = (member.full_name || "Membre") + " · " + (member.email || "E-mail absent");
      var status = member.status === "active" ? "Actif" : "Inactif";
      var options = ["admin","manager_stock","cashier"].map(function (role) {
        return '<option value="' + role + '"' + (member.role === role ? " selected" : "") + '>' + roleName(role) + '</option>';
      }).join("");
      var controls = isSelf || member.role === "owner"
        ? '<span class="mut">Accès protégé</span>'
        : '<div style="display:flex;gap:8px;flex-wrap:wrap">' +
          '<select data-mi-personnel-role="' + escapeHtml(member.crypt_id) + '" style="flex:1;min-width:160px">' + options + '</select>' +
          '<button class="b" type="button" data-mi-personnel-save="' + escapeHtml(member.crypt_id) + '" ' + (member.status !== "active" ? "disabled" : "") + '>Enregistrer le rôle</button>' +
          '<button class="b ' + (member.status === "active" ? "bad" : "pr") + '" type="button" data-mi-personnel-status="' + escapeHtml(member.crypt_id) + '" data-next-status="' + (member.status === "active" ? "inactive" : "active") + '">' +
          (member.status === "active" ? "Désactiver" : "Réactiver") + '</button></div>';
      return '<div class="cd" style="display:grid;gap:8px;padding:12px">' +
        '<div><b>' + escapeHtml(label) + '</b><small class="mut" style="display:block">' +
        escapeHtml(status + " · " + roleName(member.role)) + (isSelf ? " · Vous" : "") + '</small></div>' + controls + '</div>';
    }).join("");
    var pending = invites.map(function (invite) {
      return '<div class="rw"><span>' + escapeHtml(invite.email) + '<small class="mut" style="display:block">Invitation en attente · expire ' +
        escapeHtml(invite.expires_at || "") + '</small></span><b>' + escapeHtml(roleName(invite.role)) + '</b></div>';
    }).join("");
    host.innerHTML =
      '<form id="mi-personnel-invite" class="cd" style="display:grid;gap:8px;padding:12px">' +
      '<b>Inviter un employé</b><label>E-mail du compte CRYPT</label>' +
      '<input name="email" type="email" required maxlength="320" placeholder="employe@exemple.com">' +
      '<label>Rôle à attribuer</label><select name="role"><option value="cashier">Caissier</option><option value="manager_stock">Gestionnaire de stock</option><option value="admin">Administrateur</option></select>' +
      '<button class="b pr" type="submit">Créer une invitation (7 jours)</button>' +
      '<div id="mi-personnel-invite-result" class="mut" role="status" aria-live="polite"></div></form>' +
      '<p class="mut">' + members.length + ' membre(s) · ' + invites.length + ' invitation(s) en attente</p>' +
      (rows || '<p class="em">Aucun membre pour le moment.</p>') +
      (invites.length ? '<div class="sn">Invitations en attente</div><div class="cd">' + pending + '</div>' : "");
    var inviteForm = host.querySelector("#mi-personnel-invite");
    if (inviteForm) inviteForm.addEventListener("submit", async function(event) {
      event.preventDefault();
      var button = inviteForm.querySelector("button[type=submit]");
      var resultHost = inviteForm.querySelector("#mi-personnel-invite-result");
      button.disabled = true;
      if (resultHost) resultHost.textContent = "Création de l'invitation…";
      try {
        var form = new FormData(inviteForm);
        var created = await request("/api/stores/" + encodeURIComponent(storeId()) + "/invites", "POST", {
          email: String(form.get("email") || "").trim(),
          role: String(form.get("role") || "cashier")
        });
        if (resultHost) {
          resultHost.textContent = "Code à transmettre à l'employé : " + created.code +
            " · valable jusqu'au " + new Date(created.expires_at).toLocaleString("fr-FR");
        }
        inviteForm.reset();
      } catch (error) {
        if (resultHost) resultHost.textContent = error.message || "Impossible de créer l'invitation.";
      } finally { button.disabled = false; }
    });

    host.querySelectorAll("[data-mi-personnel-status]").forEach(function(button) {
      button.addEventListener("click", async function() {
        var id = button.getAttribute("data-mi-personnel-status");
        var nextStatus = button.getAttribute("data-next-status");
        button.disabled = true;
        try {
          await request("/api/stores/" + encodeURIComponent(storeId()) + "/members/" +
            encodeURIComponent(id) + "/status", "PUT", {status:nextStatus});
          toast(nextStatus === "active" ? "Accès de l'employé réactivé." : "Accès de l'employé désactivé.");
          await window.miPersonnelLoad(true);
        } catch(error) {
          toast(error.message || "Impossible de modifier l'accès.");
        } finally { button.disabled = false; }
      });
    });

    host.querySelectorAll("[data-mi-personnel-save]").forEach(function (button) {
      button.addEventListener("click", async function () {
        var id = button.getAttribute("data-mi-personnel-save");
        var select = host.querySelector('[data-mi-personnel-role="' + CSS.escape(id) + '"]');
        if (!select) return;
        button.disabled = true;
        try {
          await request("/api/stores/" + encodeURIComponent(storeId()) + "/members/" + encodeURIComponent(id), "PUT", {role:select.value});
          toast("Rôle du membre mis à jour.");
          await window.miPersonnelLoad(true);
        } catch (error) {
          toast(error.message || "Impossible de modifier ce rôle.");
        } finally { button.disabled = false; }
      });
    });
  }

  window.miPersonnelLoad = async function (force) {
    if (!admin() || !navigator.onLine) {
      var host = document.getElementById("mi-personnel-list");
      if (host) host.textContent = navigator.onLine ? "Accès réservé à l'administrateur." : "Connectez-vous pour consulter le personnel.";
      return;
    }
    try {
      if (!force && personnelCache && personnelCache.storeId === storeId()) {
        renderPersonnel(personnelCache.data);
        return;
      }
      var data = await request("/api/stores/" + encodeURIComponent(storeId()) + "/members", "GET");
      personnelCache = {storeId:storeId(),data:data};
      renderPersonnel(data);
    } catch (error) {
      var target = document.getElementById("mi-personnel-list");
      if (target) target.textContent = error.message || "Liste du personnel indisponible.";
    }
  };

  window.miSyncApproveDevice = async function (targetDeviceId) {
    if (!admin()) return toast("Seul l'administrateur peut autoriser un nouvel appareil.");
    if (!navigator.onLine) return toast("Connecte-toi pour autoriser cet appareil.");
    var state = await readState();
    if (!await window.miConfirm("Autoriser cet appareil à synchroniser les données de la boutique ?","Autoriser un appareil","Autoriser")) return;
    try {
      await request("/api/sync/devices/approve", "POST", {
        store_id: storeId(), actor_device_id: state.deviceId, target_device_id: targetDeviceId
      });
      await refreshRegisteredDevices(true);
      renderStatus();
      toast("Appareil autorisé. La caisse peut maintenant synchroniser.");
    } catch (error) { toast(error.message || "Autorisation impossible."); }
  };

  window.miSyncRevokeDevice = async function (targetDeviceId) {
    if (!admin()) return toast("Seul l'administrateur peut révoquer un appareil.");
    if (!navigator.onLine) return toast("Connecte-toi pour révoquer cet appareil.");
    var state = await readState();
    if (targetDeviceId === state.deviceId) return toast("Tu ne peux pas révoquer l'appareil utilisé pour cette action.");
    var target = registeredDevices.find(function (row) { return row.device_id === targetDeviceId; });
    if (!target) return toast("Appareil non trouvé dans la liste actualisée.");
    if (!await window.miConfirm("Révoquer " + (target.device_name || "cet appareil") + " ? Il ne pourra plus synchroniser cette boutique.","Révoquer un appareil","Révoquer",true)) return;
    try {
      await request("/api/sync/devices/revoke", "POST", {
        store_id: storeId(), actor_device_id: state.deviceId, target_device_id: targetDeviceId
      });
      await refreshRegisteredDevices(true);
      renderStatus();
      toast("Appareil révoqué. Il ne peut plus synchroniser cette boutique.");
    } catch (error) { toast(error.message || "Révocation impossible."); }
  };

  window.miSyncCheckIntegrity = async function () {
    if (!admin()) return toast("Contrôle réservé à l'administrateur.");
    if (!navigator.onLine) return toast("Connecte-toi pour vérifier les sauvegardes serveur.");
    var host = document.getElementById("mi-sync-integrity");
    if (host) host.textContent = "Contrôle en cours…";
    try {
      var report = await request("/api/sync/integrity?store_id=" + encodeURIComponent(storeId()), "GET");
      var text = report.status === "ok" ? "Intégrité vérifiée." : "Attention : " + (report.issues || []).join(", ");
      text += " · Schéma " + report.schema_version + "/" + report.schema_expected +
        " · Instantané révision " + (report.snapshot.revision || 0) +
        " · Sauvegardes valides " + report.backups.valid + "/" + report.backups.total +
        " · Événements lisibles " + report.events.decryptable + "/" + report.events.total;
      if (host) host.textContent = text;
      toast(report.status === "ok" ? "Intégrité vérifiée." : "Des anomalies ont été détectées.");
    } catch (error) {
      if (host) host.textContent = error.message || "Contrôle indisponible.";
      toast(error.message || "Contrôle impossible.");
    }
  };

  window.miSyncDownloadBackup = async function () {
    if (!navigator.onLine) return toast("Connecte-toi pour télécharger une sauvegarde serveur.");
    if (!admin()) return toast("Téléchargement réservé à l'administrateur.");
    try {
      var list = await request("/api/sync/backups?store_id=" + encodeURIComponent(storeId()), "GET");
      if (!list.backups || !list.backups.length) return toast("Aucune sauvegarde serveur disponible pour cette boutique.");
      var latest = await request("/api/sync/backups/" + encodeURIComponent(list.backups[0].id), "GET");
      var blob = new Blob([JSON.stringify(latest, null, 2)], { type: "application/json" });
      var url = URL.createObjectURL(blob);
      var link = document.createElement("a");
      link.href = url;
      link.download = "manageink-backup-" + storeId() + "-rev" + latest.revision + ".json";
      document.body.appendChild(link);
      link.click();
      link.remove();
      URL.revokeObjectURL(url);
      toast("Sauvegarde serveur téléchargée.");
    } catch (error) { toast(error.message || "Téléchargement impossible."); }
  };

  async function renderStatus() {
    var el = document.getElementById("mi-sync-status");
    if (!el || !ctxKey()) return;
    try {
      var state = await readState();
      var pending = await listOutbox();
      if (authBlocked) {
        el.textContent = "Session CRYPT expirée · " + pending.length + " opération(s) conservées localement. Reconnectez-vous.";
      } else if (state.conflict) {
        el.textContent = "Conflit en cours de fusion · " + pending.length + " opération(s) conservées localement.";
      } else if (!navigator.onLine) {
        el.textContent = "Hors ligne · " + pending.length + " opération(s) en attente sur cet appareil.";
      } else {
        el.textContent = "Synchronisation automatique active · révision " +
          (state.serverRevision || 0) + " · " + pending.length + " opération(s) en attente.";
      }
      var actions = document.getElementById("mi-sync-conflict-actions");
      if (actions) actions.style.display = state.conflict && state.conflict.remoteSnapshot ? "flex" : "none";
      var authActions = document.getElementById("mi-sync-auth-actions");
      if (authActions) authActions.style.display = authBlocked ? "flex" : "none";
      var deviceList = document.getElementById("mi-sync-device-list");
      if (deviceList && canManageStock()) {
        var rows = registeredDevices.map(function (device) {
          var current = device.device_id === state.deviceId;
          var title = escapeHtml((device.member_name || "Membre") + " · " + (device.device_name || "Appareil"));
          var lastSeen = escapeHtml(device.last_seen_at || "Dernière connexion inconnue");
          var html = '<div class="rw"><span><b>' + title + '</b><small class="mut" style="display:block">' +
            escapeHtml(device.role || "Membre") + ' · ' + lastSeen + (current ? ' · Cet appareil' : '') +
            '</small></span>';
          if (admin() && device.status === "pending") {
            html += '<button class="b pr" type="button" data-mi-approve-device="' +
              escapeHtml(device.device_id) + '">Autoriser</button>';
          } else if (admin() && !current) {
            html += '<button class="b bad" type="button" data-mi-revoke-device="' +
              escapeHtml(device.device_id) + '">Révoquer</button>';
          } else if (current) {
            html += '<button class="b" type="button" disabled>Appareil actuel</button>';
          }
          return html + '</div>';
        });
        deviceList.innerHTML = rows.join("") || '<p class="em">Aucun appareil enregistré.</p>';
        deviceList.querySelectorAll("[data-mi-approve-device]").forEach(function (button) {
          button.addEventListener("click", function () {
            window.miSyncApproveDevice(button.getAttribute("data-mi-approve-device"));
          });
        });
        deviceList.querySelectorAll("[data-mi-revoke-device]").forEach(function (button) {
          button.addEventListener("click", function () {
            window.miSyncRevokeDevice(button.getAttribute("data-mi-revoke-device"));
          });
        });
      }
    } catch (error) {
      console.warn("ManageInk status refresh:", error);
    }
  }

  var originalSet0 = V.set0;
  V.set0 = function () {
    var html = originalSet0() +
      '<div class="sn">Données locales et synchronisation</div>' +
      '<div class="cd" style="display:grid;gap:10px">' +
      '<p class="mut">La base de cette boutique reste enregistrée sur cet appareil. Chaque changement est synchronisé automatiquement dès que la connexion est disponible.</p>' +
      '<p id="mi-sync-status">Vérification de la synchronisation…</p>' +
      '<div id="mi-sync-auth-actions" style="display:none;gap:8px;flex-wrap:wrap">' +
      '<button class="b pr" type="button" onclick="miSyncReauthenticate()">Se reconnecter à CRYPT</button></div>' +
      '<div style="display:flex;gap:8px;flex-wrap:wrap">' +
      '<button class="b pr" type="button" onclick="miSyncNow()">Synchroniser maintenant</button>' +
      (admin() ? '<button class="b" type="button" onclick="miSyncDownloadBackup()">Télécharger la dernière sauvegarde serveur</button>' : '') +
      (admin() ? '<button class="b" type="button" onclick="miSyncCheckIntegrity()">Vérifier l’intégrité des données</button>' : '') +
      '</div>' +
      (admin() ? '<p id="mi-sync-integrity" class="mut">Le contrôle des sauvegardes serveur n’a pas encore été lancé.</p>' : '') +
      '<div id="mi-sync-conflict-actions" style="display:none;gap:8px;flex-wrap:wrap">' +
      '<p style="width:100%;color:var(--bad)">Les opérations locales restent disponibles pendant la fusion.</p>' +
      '<button class="b" type="button" onclick="miSyncResolveConflict(&quot;merge&quot;)">Fusionner les historiques</button>' +
      '<button class="b bad" type="button" onclick="miSyncResolveConflict(&quot;remote&quot;)">Remplacer par le serveur (copie locale conservée)</button></div></div>' +
      (canManageStock()
        ? '<div class="sn">Appareils connectés</div><div class="cd" id="mi-sync-device-list"><p class="mut">Actualisation automatique des appareils…</p></div>'
        : '') +
      (admin()
        ? '<div class="sn">Personnel de la boutique</div><div class="cd" style="display:grid;gap:10px">' +
          '<p class="mut">Consulte les membres actifs et inactifs. Tu peux modifier leur rôle depuis une session connectée.</p>' +
          '<button class="b" type="button" onclick="miPersonnelLoad(true)">Actualiser le personnel</button>' +
          '<div id="mi-personnel-list">Chargement du personnel…</div></div>'
        : '');
    setTimeout(function(){renderStatus();if(canManageStock())refreshRegisteredDevices(true).then(renderStatus);if(admin())window.miPersonnelLoad(false);}, 0);
    return html;
  };

  var originalEnterStore = window.miEnterStore;
  window.miEnterStore = async function () {
    authBlocked = false;
    syncReady = false;
    activeContext = "";
    var result = await originalEnterStore.apply(this, arguments);
    await syncStart();
    return result;
  };

  window.addEventListener("online", function () {
    if (!authBlocked && storeId()) syncStart().catch(function (error) { setStatus(error.message); });
  });
  // Les autres appareils reçoivent aussi les changements pendant que l'application reste ouverte.
  window.setInterval(function () {
    if (navigator.onLine && !authBlocked && storeId() && !busy) {
      syncStart().catch(function (error) { setStatus("Mode local conservé · " + (error.message || "serveur indisponible")); });
    }
  }, 15000);
  window.addEventListener("offline", function () {
    setStatus("Hors ligne · les opérations restent enregistrées localement.");
    renderStatus();
  });

  window.miSyncInspect = async function () {
    var state = await readState();
    return { state: state, outbox: await listOutbox() };
  };

  console.info("ManageInk step 4: sync client loaded.");
})();

(function () {
  "use strict";
  var remote = window.MI_REMOTE_LLINK;
  if (!remote || typeof remote.say !== "function" || typeof remote.tools0 !== "function") {
    console.error("ManageInk : interface Llink distant introuvable.");
    return;
  }

  // business.js contient encore une ancienne interface locale qui remplace
  // say(), qk() et l'onglet Llink. On restaure ici l'interface connectée.
  window.V.tools0 = remote.tools0;
  window.say = remote.say;
  if (typeof remote.quick === "function") window.qk = remote.quick;

  // Compatibilité avec les composants historiques qui appellent window.ai.
  // L'assistant de boutique utilise désormais /api/llink/chat, pas un moteur local.
  window.ai = function () {
    return "Llink est connecté au service distant ManageInk.";
  };
})();

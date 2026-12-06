/* Navigation du stock : le moteur commercial remplace le rendu de l'ancien écran. */
(function () {
  "use strict";
  if (typeof V === "undefined" || typeof V.inv0 !== "function") return;
  var originalStockView = V.inv0;
  V.inv0 = function () {
    var html = originalStockView.apply(this, arguments);
    var opening = '<header class="skh"><div><h1>Stock</h1><small>';
    var withBack = '<header class="skh"><div class="hl">' +
      '<button class="hb" type="button" aria-label="Retour" onclick="home=2;fo=0;draw()">' +
      ic("back") + '<span>Retour</span></button><div><h1>Stock</h1><small>';
    if (!html.includes(opening)) return html;
    return html.replace(opening, withBack).replace(
      '</small></div></header>',
      '</small></div></div></header>'
    );
  };
})();

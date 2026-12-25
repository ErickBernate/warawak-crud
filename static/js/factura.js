// Revisión de factura: recalcula subtotales y la suma mientras se escribe.
// La validación de verdad la hace el servidor al guardar; esto solo ayuda a ver los números al instante.
(function () {
  var form = document.getElementById("form-factura");
  if (!form) return;
  var suma = document.getElementById("suma-lineas");
  var total = document.getElementById("total_factura");
  var estado = document.getElementById("estado-total");

  function entero(texto) {
    var limpio = String(texto || "").replace(/[$\s.,]/g, "");
    return /^\d+$/.test(limpio) ? parseInt(limpio, 10) : null;
  }
  function pesos(n) {
    return "$ " + String(n).replace(/\B(?=(\d{3})+(?!\d))/g, ".");
  }
  function recalcular() {
    var acumulado = 0;
    form.querySelectorAll("tr.fila-factura").forEach(function (fila) {
      var cantidad = entero(fila.querySelector(".js-cantidad").value);
      var costo = entero(fila.querySelector(".js-costo").value);
      var omitida = fila.querySelector('input[name="omitir"]').checked;
      var celda = fila.querySelector(".js-subtotal");
      fila.classList.toggle("fila-omitida", omitida);
      if (cantidad && costo) {
        celda.textContent = pesos(cantidad * costo);
        if (!omitida) acumulado += cantidad * costo;
      } else {
        celda.textContent = "—";
      }
    });
    suma.textContent = pesos(acumulado);
    var esperado = entero(total.value);
    if (esperado === null) {
      estado.textContent = "Escribe el total que aparece al final de la factura para comprobar la suma.";
      estado.className = "estado-total total-mal";
    } else if (esperado === acumulado) {
      estado.textContent = "La suma coincide con el total de la factura.";
      estado.className = "estado-total total-ok";
    } else {
      estado.textContent = "La suma no coincide con el total: diferencia de " + pesos(Math.abs(esperado - acumulado)) + ".";
      estado.className = "estado-total total-mal";
    }
  }
  form.addEventListener("input", recalcular);
  form.addEventListener("change", recalcular);
})();

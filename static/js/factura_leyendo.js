// Pide al servidor que lea la factura paso a paso (una página por petición) hasta terminar.
(function () {
  var form = document.getElementById("form-leer");
  if (!form) return;
  var barra = document.getElementById("progreso-lectura");
  var texto = document.getElementById("texto-progreso");
  var fallos = 0;

  function paso() {
    fetch(form.action, {
      method: "POST",
      body: new FormData(form),
      headers: { "X-Requested-With": "fetch" },
      credentials: "same-origin",
    })
      .then(function (respuesta) {
        if (!respuesta.ok) throw new Error("HTTP " + respuesta.status);
        return respuesta.json();
      })
      .then(function (datos) {
        fallos = 0;
        if (datos.listo) {
          window.location.href = datos.redirigir;
          return;
        }
        barra.max = datos.total;
        barra.value = datos.hechos;
        texto.textContent = "Paso " + datos.hechos + " de " + datos.total + ".";
        paso();
      })
      .catch(function () {
        // Un paso que falla (servidor lento) se reintenta unas veces antes de rendirse.
        fallos += 1;
        if (fallos <= 3) {
          texto.textContent = "El servidor está lento; reintentando…";
          setTimeout(paso, 3000 * fallos);
        } else {
          texto.textContent = "No se pudo terminar la lectura. Recarga la página para continuar donde quedó.";
        }
      });
  }
  paso();
})();

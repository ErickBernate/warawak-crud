"""Lector de facturas de compra de Trendy (PDF escaneado, PDF digital o foto del tiquete).

Pasos:
1. Saca las imágenes de cada página del PDF (o abre la foto).
2. Las pasa a blanco y negro con contraste local, lo que ayuda con el papel térmico arrugado.
3. Lee el texto con tesseract (programa de reconocimiento de texto).
4. Entiende cada producto: referencia, tono, cantidad, costo unitario y total.
5. Corrige con el catálogo del proveedor: referencias mal leídas, costo y cantidad.

No depende de app.py. Devuelve filas para la pantalla de revisión, donde la persona confirma.
"""
import difflib
import io
import os
import re
import shutil
import subprocess

from PIL import Image, ImageChops, ImageFilter, ImageOps

from catalogo import bonito, normalizar_referencia, normalizar_tono

MAX_PAGINAS = 8
ANCHO_LECTURA = 1700  # ancho en píxeles al que se lleva cada página antes de leerla
Image.MAX_IMAGE_PIXELS = 60_000_000  # evita imágenes gigantes hechas a propósito


class FacturaIlegible(Exception):
    pass


# ----------------------------------------------------------------------------- archivo -> imágenes
def leer_archivo(datos, nombre_archivo):
    """Devuelve (imagenes, texto_digital). Un PDF hecho por computador trae texto; uno escaneado, imágenes."""
    extension = nombre_archivo.rsplit(".", 1)[-1].lower() if "." in nombre_archivo else ""
    if extension == "pdf":
        try:
            from pypdf import PdfReader
            lector = PdfReader(io.BytesIO(datos))
            paginas = lector.pages
        except Exception as error:
            raise FacturaIlegible("No se pudo abrir el PDF. Revisa que no esté dañado ni protegido con contraseña.") from error
        if len(paginas) > MAX_PAGINAS:
            raise FacturaIlegible(f"El PDF tiene {len(paginas)} páginas; el máximo es {MAX_PAGINAS}.")
        imagenes, textos = [], []
        for pagina in paginas:
            try:
                textos.append(pagina.extract_text() or "")
            except Exception:
                textos.append("")
            try:
                candidatas = [im.image for im in pagina.images]
            except Exception:
                candidatas = []
            if candidatas:
                # CamScanner agrega una imagen pequeña (marca de agua): se usa la más grande de la página.
                imagenes.append(max(candidatas, key=lambda im: im.width * im.height))
        texto = "\n".join(textos)
        return imagenes, texto if len(re.findall(r"UND", texto)) >= 1 else ""
    if extension in ("jpg", "jpeg", "png", "webp"):
        try:
            imagen = Image.open(io.BytesIO(datos))
            imagen.load()
        except Exception as error:
            raise FacturaIlegible("No se pudo abrir la imagen.") from error
        return [ImageOps.exif_transpose(imagen)], ""
    raise FacturaIlegible("Sube la factura en PDF o como foto (JPG o PNG).")


# Tres formas de preparar y leer cada página. Cada una se equivoca en líneas distintas;
# al final se toma, para cada producto, la lectura que mejor cuadra (ver combinar_pasadas).
PASADAS = (
    {"radio": 12, "umbral": 15, "suavizar": 0, "psm": 4},
    {"radio": 8, "umbral": 15, "suavizar": 0, "psm": 4},
    {"radio": 12, "umbral": 10, "suavizar": 1, "psm": 6},
)


def preparar(imagen, radio=12, umbral=15, suavizar=0):
    """Gris, tamaño de lectura y blanco y negro según el brillo de alrededor (contraste local)."""
    gris = ImageOps.grayscale(imagen)
    escala = min(4.0, ANCHO_LECTURA / max(gris.width, 1))
    if abs(escala - 1) > 0.05:
        gris = gris.resize((max(1, int(gris.width * escala)), max(1, int(gris.height * escala))), Image.LANCZOS)
    if suavizar:
        gris = gris.filter(ImageFilter.GaussianBlur(suavizar))
    fondo = gris.filter(ImageFilter.GaussianBlur(radio))
    # Más oscuro que su alrededor por más de `umbral` niveles -> tinta (negro); lo demás -> papel (blanco).
    diferencia = ImageChops.subtract(fondo, gris)
    return diferencia.point(lambda v: 0 if v > umbral else 255).convert("L")


def tesseract_disponible():
    return shutil.which("tesseract") is not None


def leer_texto(imagen, pasada=None, idioma="spa"):
    if not tesseract_disponible():
        raise FacturaIlegible("El lector de texto (tesseract) no está instalado en este servidor.")
    pasada = pasada or PASADAS[0]
    buffer = io.BytesIO()
    preparar(imagen, pasada["radio"], pasada["umbral"], pasada["suavizar"]).save(buffer, format="PNG")
    try:
        # Un solo hilo: en servidores compartidos (PythonAnywhere) varios hilos lo vuelven muy lento.
        entorno = dict(os.environ, OMP_THREAD_LIMIT="1")
        resultado = subprocess.run(
            ["tesseract", "-", "-", "-l", idioma, "--psm", str(pasada["psm"])],
            input=buffer.getvalue(), capture_output=True, timeout=240, env=entorno,
        )
    except subprocess.TimeoutExpired as error:
        raise FacturaIlegible("La lectura tardó demasiado. Intenta con un escaneo más pequeño.") from error
    if resultado.returncode != 0 and idioma != "eng":
        return leer_texto(imagen, pasada, "eng")  # por si el servidor no tiene el español
    return resultado.stdout.decode("utf-8", "ignore")


# ----------------------------------------------------------------------------- texto -> líneas
# 'LVA2689   2.00 UND7,500.00 15,000.00*'  (la impresora térmica a veces se lee con basura alrededor)
_LINEA = re.compile(
    r"(?P<ref>[A-Z0-9|\[\]\-]{2,14})\W{0,3}\s+(?P<cant>\d{1,3})\s?[.,]\s?0{1,2}\W*\s*UN\w?\s*"
    r"(?P<uni>[\d.,]{3,11})\s+(?P<tot>[\d.,]{3,12})"
)
_DESCRIPCION = re.compile(r"^\W{0,3}(?P<num>\d{1,2})\W{0,2}\s*(?P<linea>[A-Z]{3,5})\s+(?P<texto>.+)$")
_TOTAL = re.compile(r"T\s?O\s?T\s?A\s?L\b[^\d\n]{0,40}\$?\s*(?P<valor>\d[\d.,]{3,12})")
_TONO_NUMERO = re.compile(r"(?:#|\$|TONO\s*)\s*0*(\d{1,2}(?:[.,]\d)?)\b")
_LINEAS_TRENDY = {"ACCE", "LABI", "OJOS", "PIEL", "SKIN", "CEJA", "CORP", "BROC", "FACI"}
_CORRECCIONES = str.maketrans({"O": "0", "Q": "0", "D": "0", "I": "1", "L": "1", "|": "1", "S": "5", "Z": "2", "B": "8", "G": "6", "T": "7"})


def numero_pesos(texto):
    """'7,500.00' -> 7500; '18,000.0' -> 18000; '12,000,00' -> 12000. None si no se entiende."""
    limpio = re.sub(r"[^\d.,]", "", texto or "")
    m = re.match(r"^(.*?)[.,](\d{1,2})$", limpio)
    entero = m.group(1) if m else limpio
    digitos = re.sub(r"\D", "", entero)
    if not digitos or len(digitos) > 9:
        return None
    return int(digitos)


def _ref_cruda(texto):
    return re.sub(r"[^A-Z0-9]", "", texto.upper().replace("|", "I"))


def lineas_de_texto(paginas):
    """Encuentra las líneas de producto en el texto de cada página. Devuelve (lineas, total_factura)."""
    lineas, total = [], None
    for numero_pagina, texto in enumerate(paginas):
        filas = [f.strip() for f in texto.upper().splitlines()]
        for i, fila in enumerate(filas):
            m_total = _TOTAL.search(fila)
            if m_total and total is None and "ITEMS" not in fila:
                total = numero_pesos(m_total.group("valor"))
            m = _LINEA.search(fila)
            if not m:
                continue
            anteriores = [f for f in filas[max(0, i - 4):i] if f]
            descripcion, numero_item, linea_trendy = "", None, ""
            for previa in reversed(anteriores):
                d = _DESCRIPCION.match(previa)
                if d and (d.group("linea") in _LINEAS_TRENDY or len(d.group("texto")) > 12):
                    descripcion, numero_item, linea_trendy = d.group("texto"), int(d.group("num")), d.group("linea")
                    break
            lineas.append({
                "pagina": numero_pagina,
                "ref_leida": _ref_cruda(m.group("ref")),
                "cantidad": int(m.group("cant")),
                "unitario": numero_pesos(m.group("uni")),
                "total": numero_pesos(m.group("tot")),
                "linea_tono": anteriores[-1] if anteriores else "",
                "descripcion": descripcion,
                "numero_item": numero_item,
                "linea_trendy": linea_trendy,
                "texto": fila,
            })
    # Escaneos de varias páginas repiten el producto del borde: se quita el repetido.
    unicas = []
    for linea in lineas:
        clave = (linea["ref_leida"], linea["cantidad"], linea["total"])
        if unicas:
            previa = unicas[-1]
            mismo_numero = linea["numero_item"] and linea["numero_item"] == previa["numero_item"]
            if linea["pagina"] != previa["pagina"] and (mismo_numero or clave == (previa["ref_leida"], previa["cantidad"], previa["total"])):
                continue
        unicas.append(linea)
    return unicas, total


# ----------------------------------------------------------------------------- corrección con el catálogo
def corregir_referencia(ref, referencias):
    """Devuelve (referencia, como): como = 'exacta', 'corregida' o 'desconocida'."""
    if not ref:
        return "", "desconocida"
    if ref in referencias:
        return ref, "exacta"
    m = re.match(r"^([A-Z]{1,4})(.+)$", ref)
    if m:  # en la parte de números, letras parecidas a números: O->0, I->1, S->5, Z->2, B->8...
        candidata = m.group(1) + m.group(2).translate(_CORRECCIONES)
        if candidata in referencias:
            return candidata, "corregida"
    candidata = ref.translate(_CORRECCIONES)
    for prefijo_largo in (2, 3, 4):  # 'DY2217' leído como '02217': se compara la parte numérica
        for r in referencias:
            if len(r) > prefijo_largo and r[prefijo_largo:] == candidata[-(len(r) - prefijo_largo):] and len(candidata) >= len(r) - 1:
                if difflib.SequenceMatcher(None, r, candidata).ratio() >= 0.6:
                    return r, "corregida"
    cercana = difflib.get_close_matches(ref, list(referencias), n=1, cutoff=0.72)
    if cercana:
        return cercana[0], "corregida"
    return ref, "desconocida"


def _tono_de(linea_tono, referencia):
    """Tono de la segunda línea del producto: 'LVA2689 #7', 'KDL1765 TONO 4', 'ES26 CAFE'. '' si no tiene."""
    texto = linea_tono.upper()
    if not texto or texto.startswith(("STN", "ESTANDAR", "5TN", "SIN")):
        return ""
    m = _TONO_NUMERO.search(texto)
    if m:
        return normalizar_tono(m.group(1))
    m = re.search(r"\b([A-ZÁÉÍÓÚÑ]{4,})\s*$", texto)
    if m and m.group(1) not in ("ESTANDAR", "UND", "REF") and referencia and referencia[-3:] in _ref_cruda(texto):
        return normalizar_tono(m.group(1))
    return ""


def _nombre_limpio(descripcion):
    """'LABIAL VELVET ANDROMEDA LVA2689' -> 'Labial Velvet Andromeda' (sin REF ni el código al final)."""
    texto = re.sub(r"\bREF\b.*$", "", descripcion or "").strip()
    texto = re.sub(r"\s+[A-Z]{1,5}\d[A-Z0-9]*\W*$", "", texto).strip()
    return bonito(texto)[:120]


def interpretar(paginas, catalogo):
    """paginas: textos leídos. catalogo: lista de dicts (referencia, tono, nombre, categoria,
    precio_mayorista, precio_publico, imagen_url).

    Devuelve (filas, total_factura). Cada fila trae lo necesario para la pantalla de revisión.
    """
    por_ref = {}
    for c in catalogo:
        por_ref.setdefault(c["referencia"], []).append(c)
    lineas, total_factura = lineas_de_texto(paginas)

    filas = []
    for linea in lineas:
        avisos = []
        referencia, como = corregir_referencia(linea["ref_leida"], por_ref)
        if como == "corregida":
            avisos.append(f"Referencia leída «{linea['ref_leida']}», corregida con el catálogo.")
        elif como == "desconocida":
            avisos.append("Esta referencia no está en el catálogo.")
        tono = _tono_de(linea["linea_tono"], referencia)

        precio_catalogo = next((c["precio_mayorista"] for c in por_ref.get(referencia, []) if c["precio_mayorista"]), None)
        cantidad, unitario, total = linea["cantidad"], linea["unitario"], linea["total"]
        if not (unitario and total and cantidad * unitario == total):
            # La cuenta no cuadra: se busca la combinación que sí cuadre con lo leído y el catálogo.
            arreglo = None
            for costo in [c for c in (unitario, precio_catalogo) if c]:
                if total and total % costo == 0 and 0 < total // costo <= 500:
                    arreglo = (total // costo, costo, total)
                    break
                if cantidad and costo:
                    arreglo = arreglo or (cantidad, costo, cantidad * costo)
            if arreglo:
                if arreglo != (cantidad, unitario, total):
                    avisos.append("La cantidad o el valor se leyeron mal; se ajustaron para que la cuenta cuadre. Confírmalo.")
                cantidad, unitario, total = arreglo
            else:
                avisos.append("No se pudo leer bien la cantidad o el valor.")
        if precio_catalogo and unitario and unitario != precio_catalogo:
            avisos.append(f"El costo de la factura no coincide con el catálogo ({precio_catalogo:,}).".replace(",", "."))

        puntaje = {"exacta": 3, "corregida": 1}.get(como, 0)
        puntaje += 2 if (linea["unitario"] and linea["total"] and linea["cantidad"] * linea["unitario"] == linea["total"]) else 0
        puntaje += 1 if tono or not re.search(r"#|\$|TONO", linea["linea_tono"]) else 0
        filas.append({
            "numero_item": linea["numero_item"],
            "puntaje": puntaje,
            "referencia": referencia,
            "tono": tono,
            "nombre_factura": _nombre_limpio(linea["descripcion"]),
            "cantidad": cantidad,
            "costo": unitario,
            "avisos": avisos,
            "texto_leido": linea["texto"],
        })
    return filas, total_factura


def combinar_pasadas(resultados):
    """resultados: lista de (filas, total) de varias lecturas. Para cada producto (por su número de
    ítem en la factura) se queda con la lectura de mayor puntaje. Devuelve (filas, total)."""
    mejores, sin_numero = {}, []
    for filas, _ in resultados:
        for fila in filas:
            n = fila["numero_item"]
            if n is None:
                sin_numero.append(fila)
            elif n not in mejores or fila["puntaje"] > mejores[n]["puntaje"]:
                mejores[n] = fila
    elegidas = [mejores[n] for n in sorted(mejores)]
    vistas = {(f["referencia"], f["tono"], f["cantidad"], f["costo"]) for f in elegidas}
    for fila in sorted(sin_numero, key=lambda f: -f["puntaje"]):
        clave = (fila["referencia"], fila["tono"], fila["cantidad"], fila["costo"])
        # Una lectura sin número solo se agrega si ninguna pasada la ubicó y no repite otra fila.
        if clave not in vistas and fila["puntaje"] >= 3 and not any(
                f["referencia"] == fila["referencia"] and f["cantidad"] == fila["cantidad"] for f in elegidas):
            elegidas.append(fila)
            vistas.add(clave)

    # Total: el que coincide con la suma de las filas; si ninguno, el que más se repite.
    suma = sum((f["cantidad"] or 0) * (f["costo"] or 0) for f in elegidas)
    totales = [t for _, t in resultados if t]
    total = suma if suma in totales else (max(set(totales), key=totales.count) if totales else None)
    return elegidas, total


def revisar_tonos(filas, catalogo):
    """Avisos finales que necesitan ver todas las filas: tonos que faltan y productos repetidos."""
    con_tono = {c["referencia"] for c in catalogo if c.get("tono")}
    sin_tono = {c["referencia"] for c in catalogo if not c.get("tono")}
    vistas = {}
    for fila in filas:
        ref = fila["referencia"]
        if ref in con_tono and ref not in sin_tono and not fila["tono"]:
            fila["avisos"].append("En el catálogo este producto viene en tonos: escribe el tono.")
        clave = (ref, (fila["tono"] or "").lower())
        if clave in vistas:
            fila["avisos"].append("Esta referencia y tono ya aparecen en otra línea: revisa si se repitió o si el tono es otro.")
        vistas[clave] = True
    return filas


def lectura_perfecta(filas, total):
    """True si una sola lectura ya no deja dudas: todas las líneas cuadran y la suma da el total."""
    if not filas or total is None:
        return False
    suma = sum((f["cantidad"] or 0) * (f["costo"] or 0) for f in filas)
    return suma == total and all(f["puntaje"] >= 6 and not f["avisos"] for f in filas)


def resultado_de_textos(textos_por_pasada, catalogo):
    """textos_por_pasada: [[texto página 1, texto página 2...], ...] -> (filas, total)."""
    resultados = [interpretar(textos, catalogo) for textos in textos_por_pasada if textos]
    filas, total = combinar_pasadas(resultados) if len(resultados) > 1 else resultados[0]
    return revisar_tonos(filas, catalogo), total


def leer_factura(datos, nombre_archivo, catalogo):
    """Todo el proceso. Devuelve (filas, total_factura, paginas_leidas)."""
    imagenes, texto_digital = leer_archivo(datos, nombre_archivo)
    if texto_digital:
        filas, total = interpretar([texto_digital], catalogo)
        return revisar_tonos(filas, catalogo), total, 1
    if not imagenes:
        raise FacturaIlegible("No encontré imágenes ni texto en el archivo.")
    resultados = [interpretar([leer_texto(imagen, pasada) for imagen in imagenes], catalogo) for pasada in PASADAS]
    filas, total = combinar_pasadas(resultados)
    return revisar_tonos(filas, catalogo), total, len(imagenes)

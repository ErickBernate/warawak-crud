"""Reglas para entender referencias, tonos y categorías del proveedor, y leer su catálogo en Excel.

No depende de app.py: solo recibe textos o archivos y devuelve datos. Lo usan el formulario de
producto, la carga del catálogo y (más adelante) el importador de facturas.
"""
import re
import unicodedata

from openpyxl import load_workbook

# Categorías de la tienda, en el orden en que se muestran.
CATEGORIAS = [
    "Rostro",
    "Labios",
    "Ojos",
    "Cejas",
    "Brochas",
    "Accesorios",
    "Cuidado facial",
    "Corporal",
    "Navidad",
    "Otros",
]

# Columna CATEGORÍA del catálogo -> categoría de la tienda.
_CATEGORIA_CATALOGO = {
    "ROSTRO": "Rostro",
    "LABIOS": "Labios",
    "OJOS": "Ojos",
    "CEJAS": "Cejas",
    "BROCHAS": "Brochas",
    "ACCESORIOS": "Accesorios",
    "CUIDADO FACIAL": "Cuidado facial",
    "CORPORAL": "Corporal",
    "NAVIDAD": "Navidad",
}
# Columna INTERNO del catálogo y prefijos de la factura (ACCE, LABI, OJOS, PIEL, SKIN) -> categoría.
# Se usan cuando la categoría del catálogo es una licencia (Disney, Nickelodeon...) y no un tipo de producto.
_CATEGORIA_LINEA = {
    "PIEL": "Rostro",
    "ROSTRO": "Rostro",
    "LABIOS": "Labios",
    "LABI": "Labios",
    "OJOS": "Ojos",
    "CEJAS": "Cejas",
    "BROCHAS": "Brochas",
    "ACCESORIOS": "Accesorios",
    "ACCE": "Accesorios",
    "SKIN": "Cuidado facial",
    "FACIAL": "Cuidado facial",
    "CORPORAL": "Corporal",
}

_PALABRAS_MINUSCULA = {"de", "del", "la", "las", "el", "los", "y", "e", "o", "para", "con", "en", "a", "x"}

REFERENCIA_RE = re.compile(r"^[A-Z0-9][A-Z0-9-]{1,29}$")
_REF_EN_NOMBRE = re.compile(r"\bREF\.?\s*:?\s*([A-Z]*\d[A-Z0-9]*|[A-Z]+\d*)\b")
_CODIGO_SUELTO = re.compile(r"\b([A-Z]{1,5}\d{1,5}[A-Z]?)\b")


def _sin_tildes(texto):
    return unicodedata.normalize("NFKD", texto).encode("ascii", "ignore").decode()


def normalizar_referencia(texto):
    """' lva2689 ' -> 'LVA2689'. Devuelve '' si está vacía y None si no es válida."""
    limpio = re.sub(r"\s+", "", _sin_tildes(str(texto or ""))).upper()
    if not limpio:
        return ""
    return limpio if REFERENCIA_RE.match(limpio) else None


def normalizar_tono(texto):
    """'TONO 04', '#4', '4', 'tono 4.5' -> '#4', '#4.5'. 'CAFÉ' -> 'Café'. '' si no hay tono."""
    t = " ".join(str(texto or "").split())
    t = re.sub(r"^(?:TONO|Tono|tono)\s*[:.]?\s*", "", t).strip()
    if not t:
        return ""
    numero = re.match(r"^#?\s*0*(\d+(?:[.,]\d+)?)$", t)
    if numero:
        return "#" + numero.group(1).replace(",", ".")
    if re.match(r"^#?0+$", t):
        return "#0"
    return bonito(t)[:40]


def bonito(texto):
    """'LABIAL VELVET ANDRÓMEDA DE LUJO' -> 'Labial Velvet Andrómeda de Lujo'."""
    palabras = " ".join(str(texto or "").split()).lower().split(" ")
    salida = []
    for i, palabra in enumerate(palabras):
        if i > 0 and palabra in _PALABRAS_MINUSCULA:
            salida.append(palabra)
        else:
            salida.append(palabra[:1].upper() + palabra[1:])
    return " ".join(salida)


# Último recurso: palabras del nombre (para licencias como Disney o Barbie sin línea).
_CATEGORIA_PALABRAS = [
    ("Labios", ("LABI", "BRILLO", "GLOSS", "LIP ", "LIP BALM", "TINTA")),
    ("Ojos", ("DELINEADOR", "PESTA", "SOMBRA")),
    ("Rostro", ("RUBOR", "ILUMINADOR", "POLVO", "BASE", "CONTORNO", "CORRECTOR")),
    ("Brochas", ("BROCHA",)),
    ("Accesorios", ("LLAVERO", "PULSERA", "CEPILLO", "MONEDERO", "COSMETIQUERA", "ESPEJO", "CLIP")),
]


def mapear_categoria(categoria="", linea="", nombre=""):
    """Categoría de la tienda: la del catálogo; si es una licencia, su línea; si no, palabras del nombre."""
    clave = _sin_tildes(str(categoria or "")).strip().upper()
    if clave in _CATEGORIA_CATALOGO:
        return _CATEGORIA_CATALOGO[clave]
    clave_linea = _sin_tildes(str(linea or "")).strip().upper()
    if clave_linea in _CATEGORIA_LINEA:
        return _CATEGORIA_LINEA[clave_linea]
    texto = " " + _sin_tildes(str(nombre or "")).upper() + " "
    for categoria_tienda, palabras in _CATEGORIA_PALABRAS:
        if any(p in texto for p in palabras):
            return categoria_tienda
    return "Otros"


def separar_nombre(nombre_original, sku=""):
    """'LABIAL VELVET ANDRÓMEDA REF LVA2689 TONO 01', 'LVA2689 #1' -> ('Labial Velvet Andrómeda', 'LVA2689', '#1').

    La referencia sale de 'REF xxx'; si no está, del SKU ('STN-XXX') o del último código del nombre.
    El tono es lo que viene después de la referencia (TONO 01, CAFÉ, ROSADO...) o el '#n' / 'TONO n' del SKU.
    Devuelve referencia '' si no encuentra ninguna.
    """
    texto = " ".join(str(nombre_original or "").split())
    mayus = texto.upper()
    sku = " ".join(str(sku or "").split()).upper()

    referencia, antes, despues = "", texto, ""
    m = _REF_EN_NOMBRE.search(mayus)
    if m:
        referencia = m.group(1)
        antes, despues = texto[:m.start()], texto[m.end():]
    else:
        m_sku = re.search(r"STN-([A-Z0-9]+)", sku)
        candidatos = list(_CODIGO_SUELTO.finditer(mayus))
        if m_sku:
            referencia = m_sku.group(1)
            pos = mayus.find(referencia)
            if pos >= 0:
                antes, despues = texto[:pos], texto[pos + len(referencia):]
        elif candidatos:
            ultimo = candidatos[-1]
            referencia = ultimo.group(1)
            antes, despues = texto[:ultimo.start()], texto[ultimo.end():]

    tono = normalizar_tono(despues.strip(" -·"))
    if not tono:
        m_tono = re.search(r"(?:#|TONO\s*)(\d+(?:[.,]\d+)?)", sku)
        if m_tono:
            tono = normalizar_tono(m_tono.group(1))

    nombre = bonito(antes.strip(" -·")) or bonito(texto)
    ref = normalizar_referencia(referencia) or ""
    return nombre[:120], ref, tono


def referencia_de_tienda(valor, nombre=""):
    """Referencia y tono a partir del código de la tienda: 'BAT1878#2' -> ('BAT1878', '#2'),
    'STN-KNL2783' -> ('KNL2783', ''). Si no se entiende, intenta con el nombre del producto."""
    v = " ".join(str(valor or "").split()).upper()
    v = re.sub(r"^(STN|ESTANDAR)[-\s]+", "", v)
    if "#" in v:
        ref, tono = v.split("#", 1)
        ref = normalizar_referencia(ref.strip(" -"))
        if ref:
            return ref, normalizar_tono(tono)
    m = re.match(r"^TONO\s*([0-9.,]+)[-\s]+([A-Z0-9-]+)$", v)  # 'TONO 04-BMT1675'
    if m and normalizar_referencia(m.group(2)):
        return normalizar_referencia(m.group(2)), normalizar_tono(m.group(1))
    partes = v.split(" ", 1)
    if len(partes) == 2:  # 'ES26 FRESA' -> ('ES26', 'Fresa')
        ref = normalizar_referencia(partes[0])
        if ref and re.search(r"\d", ref):
            return ref, normalizar_tono(partes[1])
    ref = normalizar_referencia(v)
    if ref:
        return ref, ""
    _, ref, tono = separar_nombre(nombre or v)
    return ref, tono


def _buscar_columnas(encabezados):
    """Ubica las columnas por su título (no por su posición), por si el proveedor las reordena."""
    columnas = {}
    for i, titulo in enumerate(encabezados):
        t = _sin_tildes(str(titulo or "")).upper()
        if "NOMBRE" in t and "nombre" not in columnas:
            columnas["nombre"] = i
        elif "SKU" in t and "sku" not in columnas:
            columnas["sku"] = i
        elif "VTEX" in t and "vtex" not in columnas:
            columnas["vtex"] = i
        elif "PUBLICO" in t and "precio_publico" not in columnas:
            columnas["precio_publico"] = i
        elif ("IMAGEN" in t or "FOTO" in t) and "imagen" not in columnas:
            columnas["imagen"] = i
        elif t.strip() == "COLOR" and "color" not in columnas:
            columnas["color"] = i
        elif "CATEGOR" in t and "categoria" not in columnas:
            columnas["categoria"] = i
        elif "PRECIO" in t and "precio" not in columnas:
            columnas["precio"] = i
        elif ("MINIMA" in t or "MINIMO" in t) and "minimo" not in columnas:
            columnas["minimo"] = i
        elif "INTERNO" in t and "linea" not in columnas:
            columnas["linea"] = i
    return columnas


def _entero(valor):
    if valor is None or valor == "":
        return None
    try:
        numero = int(round(float(str(valor).replace("$", "").replace(".", "").replace(",", "").strip())
                           if isinstance(valor, str) else float(valor)))
    except ValueError:
        return None
    return numero if 0 <= numero < 100_000_000 else None


def _url_imagen(valor):
    """Solo direcciones https de imágenes (las fotos de la tienda oficial). Lo demás se ignora."""
    texto = str(valor or "").strip()
    if re.match(r"^https://[A-Za-z0-9.-]+\.[A-Za-z]{2,}/[^\s\"'<>]{1,380}$", texto):
        return texto
    return None


def _color(valor):
    texto = str(valor or "").strip().upper()
    return texto if re.match(r"^#[0-9A-F]{6}$", texto) else None


class CatalogoInvalido(Exception):
    pass


def leer_catalogo(archivo, max_filas=5000):
    """Lee el Excel del catálogo. Devuelve (productos, omitidos).

    productos: lista de dicts con referencia, tono, nombre, nombre_original, sku, categoria,
               precio_mayorista y cantidad_minima.
    omitidos: nombres de las filas que no tenían una referencia reconocible.
    """
    try:
        libro = load_workbook(archivo, read_only=True, data_only=True)
    except Exception as error:  # archivo dañado o que no es Excel
        raise CatalogoInvalido("No se pudo abrir el archivo. Debe ser un Excel (.xlsx).") from error
    hoja = libro.worksheets[0]
    filas = hoja.iter_rows(values_only=True)

    columnas = None
    for _ in range(15):  # el encabezado está en las primeras filas
        fila = next(filas, None)
        if fila is None:
            break
        posibles = _buscar_columnas(fila)
        if "nombre" in posibles:
            columnas = posibles
            break
    if columnas is None:
        libro.close()
        raise CatalogoInvalido("No encontré la columna «NOMBRE Y REFERENCIA DEL PRODUCTO» en la primera hoja.")

    def celda(fila, clave):
        i = columnas.get(clave)
        return fila[i] if i is not None and i < len(fila) else None

    productos, omitidos = [], []
    for fila in filas:
        if len(productos) + len(omitidos) >= max_filas:
            break
        nombre_original = " ".join(str(celda(fila, "nombre") or "").split())
        if not nombre_original:
            continue
        sku = " ".join(str(celda(fila, "sku") or "").split())
        nombre, referencia, tono = separar_nombre(nombre_original, sku)
        if not referencia:
            omitidos.append(nombre_original)
            continue
        productos.append({
            "referencia": referencia,
            "tono": tono,
            "nombre": nombre,
            "nombre_original": nombre_original[:200],
            "sku": sku[:60],
            "categoria": mapear_categoria(celda(fila, "categoria"), celda(fila, "linea"), nombre_original),
            "precio_mayorista": _entero(celda(fila, "precio")),
            "cantidad_minima": " ".join(str(celda(fila, "minimo") or "").split())[:40],
            "vtex_id": _entero(celda(fila, "vtex")),
            "precio_publico": _entero(celda(fila, "precio_publico")) or None,
            "imagen_url": _url_imagen(celda(fila, "imagen")),
            "color_hex": _color(celda(fila, "color")),
        })
    libro.close()
    return productos, omitidos

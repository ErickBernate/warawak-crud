"""Agrega al Excel del catálogo de Trendy el PRECIO PÚBLICO, la IMAGEN (foto del tono) y el COLOR del tono
(sacado de la muestra de color que la tienda llama "picker"), tomados de la tienda oficial.

Se corre en TU COMPUTADOR (PythonAnywhere gratuito no puede conectarse a la tienda):

    python precios_trendy.py "ruta\\del\\catalogo.xlsx"

Crea una copia llamada "<nombre> con precios.xlsx" en la misma carpeta, con las columnas
PRECIO PÚBLICO, IMAGEN y COLOR llenas. Esa copia es la que subes en Inventario > Catálogo del proveedor.

Empareja cada fila primero por el ID VTEX y, si no lo encuentra, por referencia + tono.
No cambia el archivo original.
"""
import io
import json
import os
import statistics
import sys
import time
import urllib.error
import urllib.request

from openpyxl import load_workbook
from openpyxl.styles import Font

from catalogo import _buscar_columnas, _entero, referencia_de_tienda, separar_nombre

TIENDA = "https://www.maquillajetrendyshop.com"
POR_PAGINA = 50          # la tienda entrega máximo 50 productos por consulta
TOPE = 2500              # la tienda no deja pasar de este número de resultados
TITULO_COLUMNA = "PRECIO PÚBLICO"
TITULO_IMAGEN = "IMAGEN"
TITULO_COLOR = "COLOR"


def consultar(desde, hasta, intentos=3):
    url = f"{TIENDA}/api/catalog_system/pub/products/search?_from={desde}&_to={hasta}"
    pedido = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (YomyToromy precios)",
                                                  "Accept": "application/json"})
    for intento in range(1, intentos + 1):
        try:
            with urllib.request.urlopen(pedido, timeout=40) as respuesta:
                return json.loads(respuesta.read().decode("utf-8"))
        except urllib.error.HTTPError as error:
            if error.code in (400, 404) or desde >= TOPE:
                return []  # se pasó del final
            if intento == intentos:
                raise
        except (urllib.error.URLError, TimeoutError):
            if intento == intentos:
                raise
        time.sleep(2 * intento)
    return []


def precio_de(item):
    """Precio del SKU: el de venta; si está en 0 (agotado), el de lista. None si no hay."""
    for vendedor in item.get("sellers") or []:
        oferta = vendedor.get("commertialOffer") or {}
        for clave in ("Price", "ListPrice"):
            valor = oferta.get(clave)
            if isinstance(valor, (int, float)) and valor > 0:
                return int(round(valor))
    return None


def imagen_de(item):
    """Primera foto del SKU (la del tono), como dirección https."""
    for imagen in item.get("images") or []:
        url = str(imagen.get("imageUrl") or "")
        if url.startswith("https://"):
            return url.split("?")[0]
    return None


def muestra_de(item):
    """La imagen 'picker' del SKU: la muestra de color que la tienda usa para elegir el tono."""
    for imagen in item.get("images") or []:
        etiqueta = str(imagen.get("imageLabel") or "").strip().lower()
        texto = str(imagen.get("imageText") or "").lower()
        url = str(imagen.get("imageUrl") or "")
        if url.startswith("https://") and (etiqueta == "picker" or "picke" in texto):
            return url
    return None


def color_de_imagen(datos):
    """Color de la muestra: la mediana de los píxeles que no son fondo blanco. Devuelve '#RRGGBB' o None."""
    from PIL import Image  # solo se necesita en este paso
    with Image.open(io.BytesIO(datos)) as imagen:
        imagen = imagen.convert("RGBA").resize((48, 48))
        pixeles = [(r, g, b) for r, g, b, a in imagen.getdata()
                   if a > 200 and not (r > 225 and g > 225 and b > 225)]
    if len(pixeles) < 40:  # casi todo blanco: no es una muestra de color
        return None
    r, g, b = (int(statistics.median(canal)) for canal in zip(*pixeles))
    return f"#{r:02X}{g:02X}{b:02X}"


def descargar_color(url):
    pedido = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (YomyToromy precios)"})
    try:
        with urllib.request.urlopen(pedido, timeout=30) as respuesta:
            return color_de_imagen(respuesta.read())
    except Exception:
        return None


def descargar_precios():
    """Devuelve (por_id, por_referencia): cada uno lleva a (precio, imagen)."""
    por_id, por_ref = {}, {}
    desde = 0
    while desde < TOPE:
        hasta = min(desde + POR_PAGINA - 1, TOPE - 1)
        print(f"  Consultando productos {desde + 1} a {hasta + 1}…", flush=True)
        productos = consultar(desde, hasta)
        if not productos:
            break
        for producto in productos:
            for item in producto.get("items") or []:
                precio = precio_de(item)
                if precio is None:
                    continue
                dato = (precio, imagen_de(item), muestra_de(item))
                item_id = _entero(item.get("itemId"))
                if item_id:
                    por_id[item_id] = dato
                codigo = next((r.get("Value") for r in item.get("referenceId") or [] if r.get("Value")), "")
                ref, tono = referencia_de_tienda(codigo, f"{producto.get('productName', '')} {item.get('name', '')}")
                if ref:
                    por_ref.setdefault((ref, tono.lower()), dato)
        if len(productos) < POR_PAGINA:
            break
        desde += POR_PAGINA
        time.sleep(0.4)  # sin afán, para no cargar la tienda
    return por_id, por_ref


def main():
    if len(sys.argv) < 2:
        raise SystemExit('Uso: python precios_trendy.py "ruta\\del\\catalogo.xlsx"')
    origen = sys.argv[1]
    if not os.path.isfile(origen):
        raise SystemExit(f"No encuentro el archivo: {origen}")

    try:
        import PIL  # noqa: F401
    except ImportError:
        raise SystemExit("Falta la librería Pillow. Instálala con:  pip install -r requirements.txt")
    print("Descargando precios de la tienda oficial de Trendy…")
    try:
        por_id, por_ref = descargar_precios()
    except Exception as error:
        raise SystemExit(f"No pude conectarme a la tienda ({error}). Revisa tu internet e inténtalo de nuevo.")
    if not por_id:
        raise SystemExit("La tienda no devolvió precios. No se creó ningún archivo.")
    print(f"  Listo: {len(por_id)} productos y tonos con precio.\n")

    libro = load_workbook(origen)
    hoja = libro.worksheets[0]
    fila_titulos, columnas = None, None
    for numero, fila in enumerate(hoja.iter_rows(min_row=1, max_row=15, values_only=True), start=1):
        posibles = _buscar_columnas(fila)
        if "nombre" in posibles:
            fila_titulos, columnas = numero, posibles
            break
    if columnas is None:
        raise SystemExit("No encontré la columna «NOMBRE Y REFERENCIA DEL PRODUCTO» en la primera hoja.")

    def columna(clave, titulo, ancho):
        if clave in columnas:
            return columnas[clave] + 1
        ocupadas = [c.column for c in hoja[fila_titulos] if c.value not in (None, "")]
        numero = max(ocupadas) + 1
        celda = hoja.cell(row=fila_titulos, column=numero, value=titulo)
        celda.font = Font(bold=True)
        hoja.column_dimensions[celda.column_letter].width = ancho
        return numero

    col_precio = columna("precio_publico", TITULO_COLUMNA, 18)
    col_imagen = columna("imagen", TITULO_IMAGEN, 40)
    col_color = columna("color", TITULO_COLOR, 12)
    colores = {}  # url de la muestra -> color (cada muestra se descarga una sola vez)

    por_id_ok = por_ref_ok = 0
    sin_precio = []
    for fila in hoja.iter_rows(min_row=fila_titulos + 1):
        def valor(clave):
            i = columnas.get(clave)
            return fila[i].value if i is not None and i < len(fila) else None
        nombre = " ".join(str(valor("nombre") or "").split())
        if not nombre:
            continue
        precio = imagen = muestra = None
        vtex = _entero(valor("vtex"))
        if vtex and vtex in por_id:
            (precio, imagen, muestra), por_id_ok = por_id[vtex], por_id_ok + 1
        else:
            _, ref, tono = separar_nombre(nombre, valor("sku") or "")
            if ref and (ref, tono.lower()) in por_ref:
                (precio, imagen, muestra), por_ref_ok = por_ref[(ref, tono.lower())], por_ref_ok + 1
        color = None
        if muestra:
            if muestra not in colores:
                colores[muestra] = descargar_color(muestra)
                if len(colores) % 50 == 0:
                    print(f"  Colores leídos: {len(colores)}…", flush=True)
                time.sleep(0.1)
            color = colores[muestra]
        hoja.cell(row=fila[0].row, column=col_color, value=color)
        celda = hoja.cell(row=fila[0].row, column=col_precio, value=precio)
        celda.number_format = '"$" #,##0'
        hoja.cell(row=fila[0].row, column=col_imagen, value=imagen)
        if precio is None:
            sin_precio.append(nombre)

    base, _ = os.path.splitext(origen)
    destino = f"{base} con precios.xlsx"
    libro.save(destino)

    print(f"Con precio por ID VTEX:         {por_id_ok}")
    print(f"Con precio por referencia+tono: {por_ref_ok}")
    print(f"Tonos con color:                {sum(1 for c in colores.values() if c)}")
    print(f"Sin precio en la tienda:        {len(sin_precio)}")
    for nombre in sin_precio[:25]:
        print(f"   - {nombre}")
    if len(sin_precio) > 25:
        print(f"   … y {len(sin_precio) - 25} más")
    print(f"\nArchivo creado: {destino}")
    print("Súbelo en la app: Inventario > Catálogo del proveedor (Trendy).")


if __name__ == "__main__":
    main()

"""Reporte de inventario en Excel (.xlsx) para el administrador.

Tres hojas:
  - Resumen: totales del inventario y de los movimientos del periodo.
  - Inventario: cada producto con su precio, existencias, estado y valor.
  - Movimientos: historial de entradas, salidas, ventas, devoluciones y conteos del periodo.

No depende de app.py: recibe los datos ya consultados y devuelve el archivo en memoria.
"""
from datetime import timezone
from io import BytesIO

from openpyxl import Workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter

FORMATO_PESOS = '"$" #,##0'
FORMATO_ENTERO = "#,##0"
FORMATO_CANTIDAD = "+#,##0;-#,##0;0"
FORMATO_FECHA = "dd/mm/yyyy hh:mm"

COLOR_MARCA = "1F1F1F"
RELLENO_ENCABEZADO = PatternFill("solid", fgColor=COLOR_MARCA)
RELLENO_TOTAL = PatternFill("solid", fgColor="EDEDED")
FUENTE_ENCABEZADO = Font(bold=True, color="FFFFFF")
FUENTE_TITULO = Font(bold=True, size=14)
FUENTE_NEGRITA = Font(bold=True)
FUENTE_GRIS = Font(color="666666", italic=True)
BORDE_SUPERIOR = Border(top=Side(style="thin", color="999999"))

# Mismos colores que la pantalla de Inventario.
ESTILO_ESTADO = {
    "Disponible": (PatternFill("solid", fgColor="DCF1E2"), Font(color="17502A", bold=True)),
    "Existencias bajas": (PatternFill("solid", fgColor="FBECC4"), Font(color="6B4B00", bold=True)),
    "Agotado": (PatternFill("solid", fgColor="F6D6D6"), Font(color="7A1F1F", bold=True)),
}


def _texto(celda, valor):
    """Escribe texto tal cual. Un nombre o una nota que empiece con '=' nunca se vuelve fórmula."""
    celda.value = valor
    if isinstance(valor, str):
        celda.data_type = "s"
    return celda


def _encabezados(hoja, fila, titulos, anchos):
    for col, (titulo, ancho) in enumerate(zip(titulos, anchos), start=1):
        celda = hoja.cell(row=fila, column=col, value=titulo)
        celda.font = FUENTE_ENCABEZADO
        celda.fill = RELLENO_ENCABEZADO
        celda.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        hoja.column_dimensions[get_column_letter(col)].width = ancho
    hoja.row_dimensions[fila].height = 22


def _fecha_local(fecha_utc, zona):
    """Fecha guardada en UTC (sin zona) -> fecha local sin zona, que es lo que Excel entiende."""
    if fecha_utc is None:
        return None
    return fecha_utc.replace(tzinfo=timezone.utc).astimezone(zona).replace(tzinfo=None, microsecond=0)


def _hoja_inventario(libro, productos):
    hoja = libro.create_sheet("Inventario")
    titulos = ["ID", "Producto", "Precio de venta", "Existencias", "Estado", "Valor en inventario", "En el menú"]
    _encabezados(hoja, 1, titulos, [7, 38, 16, 13, 19, 20, 12])

    fila = 1
    for p in productos:
        fila += 1
        hoja.cell(row=fila, column=1, value=p.id)
        _texto(hoja.cell(row=fila, column=2), p.nombre)
        hoja.cell(row=fila, column=3, value=p.valor).number_format = FORMATO_PESOS
        hoja.cell(row=fila, column=4, value=p.existencias).number_format = FORMATO_ENTERO
        estado = hoja.cell(row=fila, column=5, value=p.estado_texto)
        relleno, fuente = ESTILO_ESTADO.get(p.estado_texto, (None, None))
        if relleno:
            estado.fill, estado.font = relleno, fuente
        hoja.cell(row=fila, column=6, value=f"=C{fila}*D{fila}").number_format = FORMATO_PESOS
        hoja.cell(row=fila, column=7, value="Sí" if p.activo else "No").alignment = Alignment(horizontal="center")

    ultima = fila
    if productos:
        hoja.auto_filter.ref = f"A1:G{ultima}"

    total = ultima + 1
    _texto(hoja.cell(row=total, column=2), "Total de productos en el menú")
    hoja.cell(row=total, column=4, value=f'=SUMIF(G2:G{ultima},"Sí",D2:D{ultima})' if productos else 0).number_format = FORMATO_ENTERO
    hoja.cell(row=total, column=6, value=f'=SUMIF(G2:G{ultima},"Sí",F2:F{ultima})' if productos else 0).number_format = FORMATO_PESOS
    for col in range(1, 8):
        celda = hoja.cell(row=total, column=col)
        celda.font, celda.fill, celda.border = FUENTE_NEGRITA, RELLENO_TOTAL, BORDE_SUPERIOR

    hoja.freeze_panes = "C2"
    return hoja, ultima


def _hoja_movimientos(libro, movimientos, zona, etiqueta_tipo):
    hoja = libro.create_sheet("Movimientos")
    titulos = ["Fecha", "Producto", "Tipo", "Cantidad", "Existencias después", "Pedido", "Registrado por", "Nota"]
    _encabezados(hoja, 1, titulos, [17, 34, 20, 11, 14, 10, 18, 45])

    fila = 1
    for m in movimientos:
        fila += 1
        hoja.cell(row=fila, column=1, value=_fecha_local(m.creado_en, zona)).number_format = FORMATO_FECHA
        _texto(hoja.cell(row=fila, column=2), m.producto.nombre if m.producto else f"Producto #{m.producto_id}")
        _texto(hoja.cell(row=fila, column=3), etiqueta_tipo(m.tipo))
        cantidad = hoja.cell(row=fila, column=4, value=m.cantidad)
        cantidad.number_format = FORMATO_CANTIDAD
        cantidad.font = Font(color="17502A" if m.cantidad > 0 else "7A1F1F" if m.cantidad < 0 else "000000")
        hoja.cell(row=fila, column=5, value=m.saldo).number_format = FORMATO_ENTERO
        if m.pedido_id:
            hoja.cell(row=fila, column=6, value=m.pedido_id)
        _texto(hoja.cell(row=fila, column=7), m.usuario.nombre if m.usuario else "")
        _texto(hoja.cell(row=fila, column=8), m.nota or "")

    if movimientos:
        hoja.auto_filter.ref = f"A1:H{fila}"
    else:
        _texto(hoja.cell(row=2, column=1), "No hubo movimientos en el periodo elegido.").font = FUENTE_GRIS
    hoja.freeze_panes = "A2"
    return hoja, fila


def _hoja_resumen(hoja, datos, fila_fin_inv, fila_fin_mov, tipos):
    hoja.column_dimensions["A"].width = 38
    hoja.column_dimensions["B"].width = 22
    hoja.column_dimensions["C"].width = 18

    hoja["A1"] = "Warawak · Reporte de inventario"
    hoja["A1"].font = FUENTE_TITULO
    _texto(hoja["A2"], f"Generado el {datos['generado'].strftime('%d/%m/%Y %H:%M')} por {datos['usuario']}")
    hoja["A2"].font = FUENTE_GRIS

    inv = "Inventario"
    rango = f"{inv}!$G$2:$G${max(fila_fin_inv, 2)}"
    existencias = f"{inv}!$D$2:$D${max(fila_fin_inv, 2)}"
    valores = f"{inv}!$F$2:$F${max(fila_fin_inv, 2)}"
    estados = f"{inv}!$E$2:$E${max(fila_fin_inv, 2)}"

    hoja["A4"] = "Inventario actual (productos en el menú)"
    hoja["A4"].font = FUENTE_NEGRITA
    filas = [
        ("Productos en el menú", f'=COUNTIF({rango},"Sí")', FORMATO_ENTERO),
        ("Unidades en existencia", f'=SUMIF({rango},"Sí",{existencias})', FORMATO_ENTERO),
        ("Valor del inventario (a precio de venta)", f'=SUMIF({rango},"Sí",{valores})', FORMATO_PESOS),
        ("Productos agotados", f'=COUNTIFS({rango},"Sí",{estados},"Agotado")', FORMATO_ENTERO),
        (f"Productos con existencias bajas (hasta {datos['umbral']})",
         f'=COUNTIFS({rango},"Sí",{estados},"Existencias bajas")', FORMATO_ENTERO),
        ("Productos eliminados del menú", f'=COUNTIF({rango},"No")', FORMATO_ENTERO),
    ]
    fila = 5
    for etiqueta, formula, formato in filas:
        hoja.cell(row=fila, column=1, value=etiqueta)
        celda = hoja.cell(row=fila, column=2, value=formula if fila_fin_inv >= 2 else 0)
        celda.number_format = formato
        fila += 1

    fila += 1
    hoja.cell(row=fila, column=1, value="Movimientos del periodo").font = FUENTE_NEGRITA
    _texto(hoja.cell(row=fila, column=2),
           f"{datos['desde'].strftime('%d/%m/%Y')} a {datos['hasta'].strftime('%d/%m/%Y')}").font = FUENTE_GRIS
    fila += 1
    for col, titulo in enumerate(["Tipo", "Movimientos", "Unidades"], start=1):
        celda = hoja.cell(row=fila, column=col, value=titulo)
        celda.font, celda.fill = FUENTE_ENCABEZADO, RELLENO_ENCABEZADO
    tipos_col = f"Movimientos!$C$2:$C${max(fila_fin_mov, 2)}"
    cant_col = f"Movimientos!$D$2:$D${max(fila_fin_mov, 2)}"
    inicio = fila + 1
    for etiqueta in tipos:
        fila += 1
        _texto(hoja.cell(row=fila, column=1), etiqueta)
        hoja.cell(row=fila, column=2, value=f'=COUNTIF({tipos_col},"{etiqueta}")').number_format = FORMATO_ENTERO
        hoja.cell(row=fila, column=3, value=f'=SUMIF({tipos_col},"{etiqueta}",{cant_col})').number_format = FORMATO_CANTIDAD
    fila += 1
    hoja.cell(row=fila, column=1, value="Total")
    hoja.cell(row=fila, column=2, value=f"=SUM(B{inicio}:B{fila - 1})").number_format = FORMATO_ENTERO
    hoja.cell(row=fila, column=3, value=f"=SUM(C{inicio}:C{fila - 1})").number_format = FORMATO_CANTIDAD
    for col in range(1, 4):
        celda = hoja.cell(row=fila, column=col)
        celda.font, celda.fill, celda.border = FUENTE_NEGRITA, RELLENO_TOTAL, BORDE_SUPERIOR

    fila += 2
    hoja.cell(row=fila, column=1,
              value="Unidades: positivo = entra al inventario, negativo = sale.").font = FUENTE_GRIS


def construir_reporte(productos, movimientos, *, desde, hasta, generado, usuario, umbral, zona, tipos_movimiento):
    """Devuelve un BytesIO con el .xlsx listo para enviar.

    - productos: lista de Producto (activos e inactivos).
    - movimientos: lista de Movimiento del periodo, en orden cronológico.
    - desde, hasta: fechas (date) del periodo, en hora de Colombia.
    - generado: datetime local de generación. usuario: nombre de quien lo descarga.
    - tipos_movimiento: dict {clave: etiqueta} como TIPOS_MOVIMIENTO de app.py.
    """
    libro = Workbook()
    resumen = libro.active
    resumen.title = "Resumen"

    _, fin_inv = _hoja_inventario(libro, productos)
    _, fin_mov = _hoja_movimientos(libro, movimientos, zona, lambda t: tipos_movimiento.get(t, t))
    _hoja_resumen(
        resumen,
        {"generado": generado, "usuario": usuario, "umbral": umbral, "desde": desde, "hasta": hasta},
        fin_inv, fin_mov, list(tipos_movimiento.values()),
    )

    libro.properties.title = "Reporte de inventario Warawak"
    libro.properties.creator = usuario
    salida = BytesIO()
    libro.save(salida)
    salida.seek(0)
    return salida

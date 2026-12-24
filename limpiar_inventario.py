"""Deja el inventario en limpio para empezar a cargar los productos reales.

Borra TODOS los productos (también los eliminados del menú), sus fotos, el historial de movimientos
de inventario y todos los pedidos. Los números de producto vuelven a empezar en 1.
Las cuentas de administrador se conservan. Las de clientes, solo si así lo eliges.

Antes de borrar guarda una copia de la base de datos en la carpeta instance/.

Uso (con el entorno virtual activo):
    python limpiar_inventario.py
"""
import os
import shutil
from datetime import datetime

from sqlalchemy import inspect, text

from app import (
    CARPETA_IMAGENES,
    FacturaCompra,
    FacturaCompraDetalle,
    HORA_COLOMBIA,
    Movimiento,
    Pedido,
    PedidoDetalle,
    Producto,
    Usuario,
    app,
    db,
)

with app.app_context():
    productos = Producto.query.count()
    movimientos = Movimiento.query.count()
    pedidos = Pedido.query.count()
    facturas = FacturaCompra.query.count()
    clientes = Usuario.query.filter(Usuario.rol != "admin").count()
    admins = Usuario.query.filter_by(rol="admin").count()

    print("Esto es lo que hay ahora:")
    print(f"  - Productos:                 {productos}")
    print(f"  - Movimientos de inventario: {movimientos}")
    print(f"  - Pedidos:                   {pedidos}")
    print(f"  - Facturas de compra:        {facturas}")
    print(f"  - Cuentas de clientes:       {clientes}")
    print(f"  - Administradores:           {admins} (se conservan)")
    print()
    print("Se borrarán TODOS los productos, sus fotos, los movimientos, los pedidos y las facturas de compra.")
    print("El catálogo del proveedor se conserva.")

    borrar_clientes = False
    if clientes:
        borrar_clientes = input("¿Borrar también las cuentas de clientes? (s/n): ").strip().lower() == "s"

    if input("Para confirmar escribe BORRAR (en mayúsculas): ").strip() != "BORRAR":
        raise SystemExit("No se hizo ningún cambio.")

    # 1) Copia de seguridad del archivo de la base de datos.
    ruta_db = db.engine.url.database
    if ruta_db and os.path.isfile(ruta_db):
        db.session.remove()
        db.engine.dispose()
        sello = datetime.now(HORA_COLOMBIA).strftime("%Y-%m-%d_%H%M%S")
        respaldo = os.path.join(os.path.dirname(ruta_db), f"respaldo_antes_de_limpiar_{sello}.db")
        shutil.copy2(ruta_db, respaldo)
        print(f"Copia de seguridad guardada en: {respaldo}")

    # 2) Borrado en una sola transacción: o se borra todo o no cambia nada.
    FacturaCompraDetalle.query.delete()
    FacturaCompra.query.delete()
    PedidoDetalle.query.delete()
    Pedido.query.delete()
    Movimiento.query.delete()
    Producto.query.delete()
    if borrar_clientes:
        Usuario.query.filter(Usuario.rol != "admin").delete()
    if inspect(db.engine).has_table("sqlite_sequence"):
        # Los números de producto, movimiento y pedido vuelven a empezar en 1.
        db.session.execute(text(
            "DELETE FROM sqlite_sequence WHERE name IN ('producto', 'movimiento_inventario', 'pedido', 'pedido_detalle', "
            "'factura_compra', 'factura_compra_detalle')"
        ))
    db.session.commit()

    # 3) Fotos de los productos (esa carpeta solo guarda fotos de productos).
    borradas = 0
    if os.path.isdir(CARPETA_IMAGENES):
        for nombre in os.listdir(CARPETA_IMAGENES):
            ruta = os.path.join(CARPETA_IMAGENES, nombre)
            if os.path.isfile(ruta) and not nombre.startswith("."):
                os.remove(ruta)
                borradas += 1

    print()
    print("Inventario en limpio:")
    print(f"  - Productos borrados:   {productos}")
    print(f"  - Movimientos borrados: {movimientos}")
    print(f"  - Pedidos borrados:     {pedidos}")
    print(f"  - Facturas borradas:    {facturas}")
    print(f"  - Fotos borradas:       {borradas}")
    if borrar_clientes:
        print(f"  - Clientes borrados:    {clientes}")
    print(f"Administradores: {Usuario.query.filter_by(rol='admin').count()}")
    print("Recarga la app (pestaña Web > Reload) y empieza a crear los productos reales.")

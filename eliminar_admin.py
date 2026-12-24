"""Quita un administrador: le retira el rol (queda como cliente) o borra su cuenta.

Nunca deja la app sin administradores: el último no se puede quitar.

Uso (con el entorno virtual activo):
    python eliminar_admin.py
"""
from app import Movimiento, Pedido, Usuario, app, db, limpiar_nombre, usuario_por_nombre

with app.app_context():
    administradores = Usuario.query.filter_by(rol="admin").order_by(Usuario.nombre).all()
    if not administradores:
        raise SystemExit("No hay administradores registrados.")

    print("Administradores registrados:")
    for admin in administradores:
        print(f"  - {admin.nombre}  ({admin.contacto or 'sin contacto'})")
    print()

    nombre = limpiar_nombre(input("Nombre del administrador que quieres quitar: "))
    usuario = usuario_por_nombre(nombre)
    if usuario is None:
        raise SystemExit("No existe ningún usuario con ese nombre. No se hizo ningún cambio.")
    if not usuario.es_admin:
        raise SystemExit(f"{usuario.nombre} no es administrador. No se hizo ningún cambio.")
    if len(administradores) == 1:
        raise SystemExit(
            f"{usuario.nombre} es el único administrador: si lo quitas nadie podría entrar al panel.\n"
            "Crea otro primero con `python crear_admin.py`. No se hizo ningún cambio."
        )

    movimientos = Movimiento.query.filter_by(usuario_id=usuario.id).count()
    pedidos = Pedido.query.filter_by(usuario_id=usuario.id).count()

    print()
    print(f"¿Qué quieres hacer con {usuario.nombre}?")
    print("  1) Quitarle el rol de administrador (la cuenta queda como cliente)")
    print("  2) Borrar la cuenta por completo")
    opcion = input("Escribe 1 o 2: ").strip()

    if opcion == "1":
        usuario.rol = "cliente"
        db.session.commit()
        print(f"{usuario.nombre} ya no es administrador. Su cuenta sigue existiendo como cliente.")

    elif opcion == "2":
        if pedidos:
            raise SystemExit(
                f"{usuario.nombre} tiene {pedidos} pedido(s) a su nombre y no se puede borrar sin perderlos.\n"
                "Usa la opción 1 para quitarle el rol. No se hizo ningún cambio."
            )
        if movimientos:
            print(f"Esta cuenta registró {movimientos} movimiento(s) de inventario. Los movimientos se conservan,")
            print("pero en el historial ya no aparecerá quién los registró.")
        confirmar = input(f"Escribe el nombre {usuario.nombre} para confirmar el borrado: ")
        if limpiar_nombre(confirmar).lower() != usuario.nombre.lower():
            raise SystemExit("El nombre no coincide. No se hizo ningún cambio.")
        nombre_borrado = usuario.nombre
        Movimiento.query.filter_by(usuario_id=usuario.id).update({"usuario_id": None})
        db.session.delete(usuario)
        db.session.commit()
        print(f"Cuenta borrada: {nombre_borrado}")

    else:
        raise SystemExit("Opción no válida. No se hizo ningún cambio.")

    restantes = Usuario.query.filter_by(rol="admin").order_by(Usuario.nombre).all()
    print(f"Administradores que quedan ({len(restantes)}): {', '.join(a.nombre for a in restantes)}")

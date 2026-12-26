"""Prototipo Yomy Toromy (antes Warawak): login, cuentas de usuario, listado, creación, edición y eliminación de productos (Flask + SQLite)."""
import json
import os
import re
import secrets
import unicodedata
import uuid
from datetime import date, datetime, timedelta, timezone
from functools import wraps

from flask import Flask, abort, flash, jsonify, redirect, render_template, request, send_file, session, url_for
from PIL import Image
from flask_login import (
    LoginManager,
    UserMixin,
    current_user,
    login_required,
    login_user,
    logout_user,
)
from flask_sqlalchemy import SQLAlchemy
from flask_wtf.csrf import CSRFError, CSRFProtect
from sqlalchemy import Index, UniqueConstraint, and_, func, inspect, or_, select, text, update
from sqlalchemy.exc import IntegrityError
from werkzeug.security import check_password_hash, generate_password_hash

from catalogo import CATEGORIAS, CatalogoInvalido, leer_catalogo, normalizar_referencia, normalizar_tono
from factura import (PASADAS, FacturaIlegible, leer_archivo, leer_texto, lectura_perfecta,
                     resultado_de_textos, tesseract_disponible)
from reporte_inventario import construir_reporte

app = Flask(__name__)


def obtener_secret_key():
    """Clave que firma las sesiones.

    1) Variable de entorno SECRET_KEY (lo recomendado en un servidor).
    2) Si no existe, una clave aleatoria guardada en instance/secret_key, fuera de Git.
    Nunca queda escrita en el código.
    """
    clave = os.environ.get("SECRET_KEY")
    if clave:
        return clave
    os.makedirs(app.instance_path, exist_ok=True)
    ruta = os.path.join(app.instance_path, "secret_key")
    if os.path.isfile(ruta):
        with open(ruta, encoding="utf-8") as archivo:
            clave = archivo.read().strip()
        if len(clave) >= 32:
            return clave
    clave = secrets.token_hex(32)
    with open(ruta, "w", encoding="utf-8") as archivo:
        archivo.write(clave)
    try:
        os.chmod(ruta, 0o600)
    except OSError:
        pass
    return clave


app.config["SECRET_KEY"] = obtener_secret_key()
app.config["SQLALCHEMY_DATABASE_URI"] = "sqlite:///warawak.db"
app.config["MAX_CONTENT_LENGTH"] = 12 * 1024 * 1024  # tope de toda la petición (facturas escaneadas en PDF)
app.config["SESSION_COOKIE_SAMESITE"] = "Lax"  # el navegador no envía la sesión desde otros sitios
app.config["SESSION_COOKIE_HTTPONLY"] = True
# En un sitio con HTTPS, define la variable de entorno SESSION_COOKIE_SECURE=1
app.config["SESSION_COOKIE_SECURE"] = os.environ.get("SESSION_COOKIE_SECURE") == "1"
app.config["WTF_CSRF_TIME_LIMIT"] = None  # el token vale mientras dure la sesión

CARPETA_IMAGENES = os.path.join(app.static_folder, "img", "productos")
os.makedirs(CARPETA_IMAGENES, exist_ok=True)
EXTENSIONES_PERMITIDAS = {"png", "jpg", "jpeg", "webp", "gif"}
MAX_IMAGEN_BYTES = 2 * 1024 * 1024
MAX_VALOR = 100_000_000
MAX_EXISTENCIAS = 99_999     # tope de existencias por producto
UMBRAL_STOCK_BAJO = 5        # hasta esta cantidad se marca "existencias bajas"
EXISTENCIAS_EJEMPLO = 20     # para los productos de ejemplo de una base nueva
MAX_NOTA = 200
HORA_COLOMBIA = timezone(timedelta(hours=-5))  # Colombia no usa horario de verano
DIAS_REPORTE = 30            # periodo de movimientos que el reporte trae por defecto
MAX_DIAS_REPORTE = 366       # tope del periodo de movimientos en un reporte

csrf = CSRFProtect(app)  # exige token en todos los formularios POST
db = SQLAlchemy(app)
login_manager = LoginManager(app)
login_manager.login_view = "login"
login_manager.login_message = "Inicia sesión para continuar."


class Usuario(UserMixin, db.Model):
    id = db.Column(db.Integer, primary_key=True)
    nombre = db.Column(db.String(80), unique=True, nullable=False)
    contacto = db.Column(db.String(120), unique=True, nullable=True)  # correo o teléfono
    password_hash = db.Column(db.String(255), nullable=False)
    rol = db.Column(db.String(20), nullable=False, default="cliente")  # "cliente" o "admin"
    creado_en = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc))

    @property
    def es_admin(self):
        return self.rol == "admin"

    def poner_password(self, password):
        self.password_hash = generate_password_hash(password)

    def verificar_password(self, password):
        return check_password_hash(self.password_hash, password)


class Producto(db.Model):
    # AUTOINCREMENT: el número de un producto nunca se vuelve a asignar a otro (en bases nuevas).
    # Referencia + tono identifican un producto: el mismo tono de la misma referencia no se repite.
    __table_args__ = (
        Index("ux_producto_ref_tono", "referencia", "tono", unique=True, sqlite_where=text("referencia IS NOT NULL")),
        {"sqlite_autoincrement": True},
    )
    id = db.Column(db.Integer, primary_key=True)
    nombre = db.Column(db.String(120), nullable=False)
    valor = db.Column(db.Integer, nullable=False)
    descripcion = db.Column(db.Text, nullable=False, default="")
    imagen = db.Column(db.String(255), nullable=True)
    existencias = db.Column(db.Integer, nullable=False, default=0)
    # False = eliminado del menú. La fila y su historial se conservan para que el inventario y los
    # pedidos antiguos sigan siendo consistentes (los productos ya no se borran de la base de datos).
    activo = db.Column(db.Boolean, nullable=False, default=True)
    referencia = db.Column(db.String(30), nullable=True, index=True)   # código del proveedor, ej. LVA2689
    tono = db.Column(db.String(40), nullable=False, default="")         # ej. "#4" o "Café"; "" si no tiene
    color_tono = db.Column(db.String(7), nullable=True)                 # ej. "#B3263A", para mostrar el tono
    categoria = db.Column(db.String(40), nullable=False, default="")
    costo = db.Column(db.Integer, nullable=True)  # lo que costó comprarlo. PRIVADO: solo lo ve el administrador
    imagen_url = db.Column(db.String(400), nullable=True)  # foto en la tienda oficial (si no se subió una propia)
    movimientos = db.relationship(
        "Movimiento", backref="producto", cascade="save-update, merge", order_by="Movimiento.id"
    )

    @property
    def estado_stock(self):
        if self.existencias <= 0:
            return "agotado"
        return "bajo" if self.existencias <= UMBRAL_STOCK_BAJO else "disponible"

    @property
    def estado_texto(self):
        return {"agotado": "Agotado", "bajo": "Existencias bajas", "disponible": "Disponible"}[self.estado_stock]

    @property
    def nombre_completo(self):
        """'Labial Velvet Andrómeda · Tono #4' (o solo el nombre si no tiene tono)."""
        return f"{self.nombre} · Tono {self.tono}" if self.tono else self.nombre


class Movimiento(db.Model):
    """Registro de cada cambio de existencias (entrada, salida, conteo físico...)."""

    __tablename__ = "movimiento_inventario"
    id = db.Column(db.Integer, primary_key=True)
    producto_id = db.Column(db.Integer, db.ForeignKey("producto.id"), nullable=False, index=True)
    tipo = db.Column(db.String(20), nullable=False)  # inicial, entrada, salida, ajuste (venta y devolucion, más adelante)
    cantidad = db.Column(db.Integer, nullable=False)  # con signo: +entra, -sale
    saldo = db.Column(db.Integer, nullable=False)     # existencias después del movimiento
    nota = db.Column(db.String(MAX_NOTA), nullable=False, default="")
    usuario_id = db.Column(db.Integer, db.ForeignKey("usuario.id"), nullable=True)
    pedido_id = db.Column(db.Integer, nullable=True, index=True)  # pedido que originó una venta o devolución
    factura_id = db.Column(db.Integer, nullable=True, index=True)  # factura de compra que originó una entrada
    costo_unitario = db.Column(db.Integer, nullable=True)          # costo de cada unidad en una compra
    creado_en = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc))
    usuario = db.relationship("Usuario")


ESTADOS_PEDIDO = {
    "recibido": "Recibido",
    "preparacion": "En preparación",
    "entregado": "Entregado",
    "cancelado": "Cancelado",
}


def _sin_zona(fecha):
    return fecha.replace(tzinfo=None) if fecha else None


class Pedido(db.Model):
    """Pedido confirmado por un cliente. El número de pedido es su id."""

    id = db.Column(db.Integer, primary_key=True)
    usuario_id = db.Column(db.Integer, db.ForeignKey("usuario.id"), nullable=False, index=True)
    estado = db.Column(db.String(20), nullable=False, default="recibido", index=True)
    unidades = db.Column(db.Integer, nullable=False)
    total = db.Column(db.Integer, nullable=False)
    nota = db.Column(db.String(MAX_NOTA), nullable=False, default="")
    token = db.Column(db.String(64), unique=True, nullable=True)  # evita pedidos duplicados por doble clic
    creado_en = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc))
    preparacion_en = db.Column(db.DateTime, nullable=True)
    entregado_en = db.Column(db.DateTime, nullable=True)
    cancelado_en = db.Column(db.DateTime, nullable=True)
    cancelado_por = db.Column(db.String(20), nullable=True)  # "cliente" o "administrador"
    motivo = db.Column(db.String(MAX_NOTA), nullable=False, default="")
    usuario = db.relationship("Usuario")
    detalles = db.relationship("PedidoDetalle", backref="pedido", cascade="all, delete-orphan", order_by="PedidoDetalle.id")

    @property
    def estado_texto(self):
        return ESTADOS_PEDIDO.get(self.estado, self.estado)

    @property
    def segundos_espera(self):
        """Desde que se recibió hasta que empezó la preparación."""
        if self.preparacion_en and self.creado_en:
            return int((_sin_zona(self.preparacion_en) - _sin_zona(self.creado_en)).total_seconds())
        return None

    @property
    def segundos_total(self):
        """Desde que se recibió hasta que se entregó."""
        if self.entregado_en and self.creado_en:
            return int((_sin_zona(self.entregado_en) - _sin_zona(self.creado_en)).total_seconds())
        return None


class PedidoDetalle(db.Model):
    """Cada línea del pedido, con el nombre y el precio del momento de la compra."""

    __tablename__ = "pedido_detalle"
    id = db.Column(db.Integer, primary_key=True)
    pedido_id = db.Column(db.Integer, db.ForeignKey("pedido.id"), nullable=False, index=True)
    producto_id = db.Column(db.Integer, nullable=True)  # sin llave foránea: el producto puede eliminarse
    nombre = db.Column(db.String(120), nullable=False)
    valor_unitario = db.Column(db.Integer, nullable=False)
    cantidad = db.Column(db.Integer, nullable=False)
    costo_unitario = db.Column(db.Integer, nullable=True)  # costo del producto al momento de la venta (privado)

    @property
    def subtotal(self):
        return self.valor_unitario * self.cantidad


class FacturaCompra(db.Model):
    """Factura de compra a un proveedor. Número + proveedor no se repiten: evita cargar dos veces la misma."""

    __tablename__ = "factura_compra"
    __table_args__ = (UniqueConstraint("proveedor", "numero", name="ux_factura_proveedor_numero"),)
    id = db.Column(db.Integer, primary_key=True)
    proveedor = db.Column(db.String(60), nullable=False, default="Trendy")
    numero = db.Column(db.String(40), nullable=False)
    fecha = db.Column(db.Date, nullable=False)
    unidades = db.Column(db.Integer, nullable=False, default=0)
    total = db.Column(db.Integer, nullable=False, default=0)
    nota = db.Column(db.String(MAX_NOTA), nullable=False, default="")
    usuario_id = db.Column(db.Integer, db.ForeignKey("usuario.id"), nullable=True)
    creado_en = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc))
    usuario = db.relationship("Usuario")
    detalles = db.relationship("FacturaCompraDetalle", backref="factura", cascade="all, delete-orphan",
                               order_by="FacturaCompraDetalle.id")


class FacturaCompraDetalle(db.Model):
    """Cada línea de la factura de compra, tal como se guardó."""

    __tablename__ = "factura_compra_detalle"
    id = db.Column(db.Integer, primary_key=True)
    factura_id = db.Column(db.Integer, db.ForeignKey("factura_compra.id"), nullable=False, index=True)
    producto_id = db.Column(db.Integer, nullable=True, index=True)
    referencia = db.Column(db.String(30), nullable=False, default="")
    tono = db.Column(db.String(40), nullable=False, default="")
    nombre = db.Column(db.String(120), nullable=False)
    cantidad = db.Column(db.Integer, nullable=False)
    costo_unitario = db.Column(db.Integer, nullable=False)

    @property
    def subtotal(self):
        return self.costo_unitario * self.cantidad


class CatalogoItem(db.Model):
    """Una fila del catálogo mayorista del proveedor (se reemplaza completo al subir uno nuevo)."""

    __tablename__ = "catalogo_proveedor"
    id = db.Column(db.Integer, primary_key=True)
    proveedor = db.Column(db.String(60), nullable=False, default="Trendy", index=True)
    referencia = db.Column(db.String(30), nullable=False, index=True)
    tono = db.Column(db.String(40), nullable=False, default="")
    nombre = db.Column(db.String(120), nullable=False)
    nombre_original = db.Column(db.String(200), nullable=False, default="")
    sku = db.Column(db.String(60), nullable=False, default="")
    categoria = db.Column(db.String(40), nullable=False, default="")
    precio_mayorista = db.Column(db.Integer, nullable=True)
    precio_publico = db.Column(db.Integer, nullable=True)   # precio de la tienda oficial (precios_trendy.py)
    imagen_url = db.Column(db.String(400), nullable=True)   # foto del producto o tono en la tienda oficial
    color_hex = db.Column(db.String(7), nullable=True)      # color del tono, sacado de la muestra de la tienda
    vtex_id = db.Column(db.Integer, nullable=True)          # ID del producto en la tienda oficial
    cantidad_minima = db.Column(db.String(40), nullable=False, default="")
    actualizado_en = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc))

    @property
    def nombre_completo(self):
        return f"{self.nombre} · Tono {self.tono}" if self.tono else self.nombre

    @property
    def ganancia(self):
        """Ganancia por unidad si se vende al precio de la tienda oficial."""
        if self.precio_publico and self.precio_mayorista:
            return self.precio_publico - self.precio_mayorista
        return None


@login_manager.user_loader
def cargar_usuario(user_id):
    return db.session.get(Usuario, int(user_id))


@app.template_filter("pesos")
def formato_pesos(valor):
    """5500 -> '$ 5.500'"""
    return "$ " + f"{valor:,}".replace(",", ".")


@app.template_filter("miles")
def formato_miles(valor):
    """12000 -> '12.000'"""
    return f"{valor:,}".replace(",", ".")


@app.template_filter("fecha_local")
def formato_fecha_local(valor):
    """Fecha guardada en UTC -> '16/11/2026 14:35' en hora de Colombia."""
    if valor is None:
        return "—"
    return valor.replace(tzinfo=timezone.utc).astimezone(HORA_COLOMBIA).strftime("%d/%m/%Y %H:%M")


@app.template_filter("duracion")
def formato_duracion(segundos):
    """135 -> '2 min 15 s'"""
    if segundos is None:
        return "—"
    minutos, resto = divmod(max(segundos, 0), 60)
    horas, minutos = divmod(minutos, 60)
    if horas:
        return f"{horas} h {minutos} min"
    return f"{minutos} min {resto} s" if minutos else f"{resto} s"


TIPOS_MOVIMIENTO = {
    "inicial": "Existencias iniciales",
    "entrada": "Entrada",
    "salida": "Salida",
    "ajuste": "Conteo físico",
    "venta": "Venta",
    "devolucion": "Devolución",
    "compra": "Compra (factura)",
}


@app.template_global()
def foto_producto(producto):
    """Dirección de la foto: la subida a la app; si no hay, la de la tienda oficial; si no, None."""
    if producto is None:
        return None
    if producto.imagen:
        return url_for("static", filename="img/productos/" + producto.imagen)
    return producto.imagen_url or None


@app.template_filter("tipo_movimiento")
def nombre_tipo_movimiento(tipo):
    return TIPOS_MOVIMIENTO.get(tipo, tipo)


@app.after_request
def cabeceras_de_seguridad(respuesta):
    respuesta.headers.setdefault("X-Content-Type-Options", "nosniff")
    respuesta.headers.setdefault("X-Frame-Options", "DENY")  # evita que otro sitio la muestre en un iframe
    respuesta.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    return respuesta


# ---------------------------------------------------------------- datos de ejemplo
PRODUCTOS_INICIALES = [
    ("Fresas con crema", 5500),
    ("Milo Caliente", 5000),
    ("Cheesecake de frutos rojos", 6000),
    ("Torta de zanahoria", 5000),
    ("Cheesecake de mango", 6000),
    ("Torta de yogurt Griego y arandanos", 6000),
    ("Jugo de Maracuya", 5500),
    ("Frape de cafe con licor", 1000),
]


def sembrar_datos():
    """Solo productos de ejemplo. Los administradores se crean con `python crear_admin.py`."""
    if Producto.query.count() == 0:
        for nombre, valor in PRODUCTOS_INICIALES:
            producto = Producto(nombre=nombre, valor=valor, existencias=EXISTENCIAS_EJEMPLO)
            producto.movimientos.append(
                Movimiento(tipo="inicial", cantidad=EXISTENCIAS_EJEMPLO, saldo=EXISTENCIAS_EJEMPLO,
                           nota="Existencias de ejemplo")
            )
            db.session.add(producto)
    db.session.commit()


def migrar_base():
    """Agrega las columnas nuevas a una base creada con una versión anterior de la app."""
    inspector = inspect(db.engine)
    columnas = {c["name"] for c in inspector.get_columns("usuario")}
    columnas_producto = {c["name"] for c in inspector.get_columns("producto")}
    columnas_mov = (
        {c["name"] for c in inspector.get_columns("movimiento_inventario")}
        if inspector.has_table("movimiento_inventario") else set()
    )
    columnas_detalle = (
        {c["name"] for c in inspector.get_columns("pedido_detalle")}
        if inspector.has_table("pedido_detalle") else set()
    )
    with db.engine.begin() as conexion:
        nuevas_producto = {
            "referencia": "VARCHAR(30)",
            "tono": "VARCHAR(40) NOT NULL DEFAULT ''",
            "color_tono": "VARCHAR(7)",
            "imagen_url": "VARCHAR(400)",
            "categoria": "VARCHAR(40) NOT NULL DEFAULT ''",
            "costo": "INTEGER",
        }
        for columna, tipo in nuevas_producto.items():
            if columna not in columnas_producto:
                conexion.execute(text(f"ALTER TABLE producto ADD COLUMN {columna} {tipo}"))
        conexion.execute(text("CREATE INDEX IF NOT EXISTS ix_producto_referencia ON producto (referencia)"))
        conexion.execute(text(
            "CREATE UNIQUE INDEX IF NOT EXISTS ux_producto_ref_tono ON producto (referencia, tono) WHERE referencia IS NOT NULL"
        ))
        if columnas_mov and "factura_id" not in columnas_mov:
            conexion.execute(text("ALTER TABLE movimiento_inventario ADD COLUMN factura_id INTEGER"))
            conexion.execute(text("CREATE INDEX IF NOT EXISTS ix_movimiento_inventario_factura_id ON movimiento_inventario (factura_id)"))
        if columnas_mov and "costo_unitario" not in columnas_mov:
            conexion.execute(text("ALTER TABLE movimiento_inventario ADD COLUMN costo_unitario INTEGER"))
        if inspector.has_table("catalogo_proveedor"):
            columnas_catalogo = {c["name"] for c in inspector.get_columns("catalogo_proveedor")}
            for columna, tipo in (("precio_publico", "INTEGER"), ("vtex_id", "INTEGER"), ("imagen_url", "VARCHAR(400)"),
                                  ("color_hex", "VARCHAR(7)")):
                if columna not in columnas_catalogo:
                    conexion.execute(text(f"ALTER TABLE catalogo_proveedor ADD COLUMN {columna} {tipo}"))
        if columnas_detalle and "costo_unitario" not in columnas_detalle:
            conexion.execute(text("ALTER TABLE pedido_detalle ADD COLUMN costo_unitario INTEGER"))
        if "activo" not in columnas_producto:
            conexion.execute(text("ALTER TABLE producto ADD COLUMN activo INTEGER NOT NULL DEFAULT 1"))
        if columnas_mov and "pedido_id" not in columnas_mov:
            conexion.execute(text("ALTER TABLE movimiento_inventario ADD COLUMN pedido_id INTEGER"))
            conexion.execute(text("CREATE INDEX IF NOT EXISTS ix_movimiento_inventario_pedido_id ON movimiento_inventario (pedido_id)"))
        if "existencias" not in columnas_producto:
            conexion.execute(text("ALTER TABLE producto ADD COLUMN existencias INTEGER NOT NULL DEFAULT 0"))
        if "contacto" not in columnas:
            conexion.execute(text("ALTER TABLE usuario ADD COLUMN contacto VARCHAR(120)"))
            conexion.execute(text("CREATE UNIQUE INDEX IF NOT EXISTS ix_usuario_contacto ON usuario (contacto)"))
        if "creado_en" not in columnas:
            conexion.execute(text("ALTER TABLE usuario ADD COLUMN creado_en DATETIME"))
        if "rol" not in columnas:
            conexion.execute(text("ALTER TABLE usuario ADD COLUMN rol VARCHAR(20) NOT NULL DEFAULT 'cliente'"))


with app.app_context():
    # Los productos de ejemplo solo se crean en una base NUEVA. Si el inventario se limpió a propósito
    # (python limpiar_inventario.py), queda vacío aunque se reinicie la app.
    base_nueva = not inspect(db.engine).has_table("producto")
    db.create_all()
    migrar_base()
    if base_nueva:
        sembrar_datos()


def admin_requerido(vista):
    """Solo administradores. Sin sesión -> login; cliente con sesión -> 403."""
    @login_required
    @wraps(vista)
    def envoltura(*args, **kwargs):
        if not current_user.es_admin:
            abort(403)
        return vista(*args, **kwargs)

    return envoltura


def destino_tras_login(usuario):
    if usuario.es_admin:
        return url_for("inicio")
    return url_for("carrito") if leer_carrito() else url_for("raiz")


# ---------------------------------------------------------------- carrito (guardado en la sesión)
MAX_CANTIDAD = 20            # unidades por producto
MAX_PRODUCTOS_EN_CARRITO = 30  # productos distintos


def leer_carrito():
    """Carrito de la sesión como {id_producto: cantidad}, ya saneado."""
    crudo = session.get("carrito")
    carrito = {}
    if isinstance(crudo, dict):
        for clave, cantidad in crudo.items():
            try:
                producto_id, unidades = int(clave), int(cantidad)
            except (TypeError, ValueError):
                continue
            if 1 <= unidades <= MAX_CANTIDAD:
                carrito[producto_id] = unidades
    return carrito


def guardar_carrito(carrito):
    session["carrito"] = {str(producto_id): unidades for producto_id, unidades in carrito.items()}


def detalle_carrito():
    """(líneas, unidades, total) con los precios ACTUALES de la base de datos.

    Los productos que el administrador ya eliminó se quitan del carrito.
    """
    carrito = leer_carrito()
    if not carrito:
        return [], 0, 0
    productos = {p.id: p for p in Producto.query.filter(Producto.id.in_(list(carrito)), Producto.activo.is_(True)).all()}
    lineas = [
        {
            "producto": productos[pid],
            "cantidad": cant,
            "subtotal": productos[pid].valor * cant,
            "disponible": productos[pid].existencias,
            "limite": min(MAX_CANTIDAD, productos[pid].existencias),
            "excede": cant > productos[pid].existencias,
        }
        for pid, cant in carrito.items()
        if pid in productos
    ]
    lineas.sort(key=lambda linea: linea["producto"].id)
    if len(lineas) != len(carrito):
        guardar_carrito({l["producto"].id: l["cantidad"] for l in lineas})
    return lineas, sum(l["cantidad"] for l in lineas), sum(l["subtotal"] for l in lineas)


def solo_compradores(vista):
    """El carrito es para visitantes y clientes: el administrador va a su panel."""
    @wraps(vista)
    def envoltura(*args, **kwargs):
        if current_user.is_authenticated and current_user.es_admin:
            return redirect(url_for("inicio"))
        return vista(*args, **kwargs)

    return envoltura


def _mover_stock(producto_id, delta, tipo, nota="", usuario_id=None, esperado=None, validar_tope=True,
                 pedido_id=None, solo_activos=False, factura_id=None, costo_unitario=None):
    """Cambia las existencias y deja el movimiento en la sesión, SIN confirmar la transacción.

    - Normal: solo se aplica si las existencias resultantes no quedan negativas (ni pasan del tope).
      Es una sola sentencia UPDATE condicionada, así dos operaciones simultáneas nunca dejan el stock en negativo.
    - Con `esperado` (conteo físico): solo se aplica si las existencias siguen siendo las que se vieron.
    Devuelve el saldo resultante, o None si no se pudo aplicar.
    """
    condiciones = [Producto.id == producto_id]
    if solo_activos:
        condiciones.append(Producto.activo.is_(True))  # no se vende un producto eliminado del menú
    if esperado is not None:
        condiciones.append(Producto.existencias == esperado)
    else:
        condiciones.append(Producto.existencias + delta >= 0)
        if validar_tope:
            condiciones.append(Producto.existencias + delta <= MAX_EXISTENCIAS)
    resultado = db.session.execute(
        update(Producto)
        .where(*condiciones)
        .values(existencias=Producto.existencias + delta)
        .execution_options(synchronize_session=False)
    )
    if resultado.rowcount != 1:
        return None
    saldo = db.session.execute(select(Producto.existencias).where(Producto.id == producto_id)).scalar_one()
    db.session.add(
        Movimiento(producto_id=producto_id, tipo=tipo, cantidad=delta, saldo=saldo,
                   nota=nota[:MAX_NOTA], usuario_id=usuario_id, pedido_id=pedido_id,
                   factura_id=factura_id, costo_unitario=costo_unitario)
    )
    return saldo


def aplicar_movimiento(producto_id, delta, tipo, nota="", usuario_id=None, esperado=None):
    """Un movimiento manual de inventario: se confirma o no cambia nada. Devuelve el saldo o None."""
    saldo = _mover_stock(producto_id, delta, tipo, nota, usuario_id, esperado)
    if saldo is None:
        db.session.rollback()
        return None
    db.session.commit()
    return saldo


def crear_pedido(usuario, lineas, nota, token):
    """Guarda el pedido y descuenta las existencias en UNA sola transacción.

    Si alguna línea no tiene stock suficiente, no se guarda nada (ni se descuenta nada).
    Devuelve (pedido, None) si salió bien, (pedido_existente, "duplicado") si el token ya se usó
    (doble clic) o (None, mensaje) si falta stock.
    """
    pedido = Pedido(
        usuario_id=usuario.id, token=token, nota=nota,
        unidades=sum(l["cantidad"] for l in lineas), total=sum(l["subtotal"] for l in lineas),
    )
    db.session.add(pedido)
    try:
        db.session.flush()
    except IntegrityError:
        db.session.rollback()
        return Pedido.query.filter_by(token=token, usuario_id=usuario.id).first(), "duplicado"

    for linea in sorted(lineas, key=lambda l: l["producto"].id):
        producto, cantidad = linea["producto"], linea["cantidad"]
        producto_id, nombre, valor, costo = producto.id, producto.nombre_completo[:120], producto.valor, producto.costo
        saldo = _mover_stock(producto_id, -cantidad, "venta", f"Pedido #{pedido.id}", usuario.id,
                             pedido_id=pedido.id, solo_activos=True)
        if saldo is None:
            db.session.rollback()
            fila = db.session.execute(select(Producto.existencias, Producto.activo).where(Producto.id == producto_id)).first()
            if fila is None or not fila.activo:
                return None, f"{nombre} ya no está disponible."
            return None, f"Ya no hay suficientes unidades de {nombre} (quedan {fila.existencias})."
        pedido.detalles.append(
            PedidoDetalle(producto_id=producto_id, nombre=nombre, valor_unitario=valor, cantidad=cantidad,
                          costo_unitario=costo)
        )
    db.session.commit()
    return pedido, None


TRANSICIONES = {
    "preparar": ("recibido", "preparacion", "preparacion_en"),
    "entregar": ("preparacion", "entregado", "entregado_en"),
}


def cambiar_estado(pedido_id, accion):
    """Avanza el pedido un paso. Solo si está en el estado de origen (evita pasos repetidos)."""
    origen, destino, columna = TRANSICIONES[accion]
    resultado = db.session.execute(
        update(Pedido)
        .where(Pedido.id == pedido_id, Pedido.estado == origen)
        .values(estado=destino, **{columna: datetime.now(timezone.utc)})
        .execution_options(synchronize_session=False)
    )
    if resultado.rowcount != 1:
        db.session.rollback()
        return False
    db.session.commit()
    return True


def cancelar_pedido(pedido_id, usuario, por, motivo=""):
    """Cancela el pedido y devuelve las existencias, todo en una transacción.

    El cliente solo puede cancelar si el pedido sigue "recibido"; el administrador, también "en preparación".
    """
    permitidos = ("recibido",) if por == "cliente" else ("recibido", "preparacion")
    resultado = db.session.execute(
        update(Pedido)
        .where(Pedido.id == pedido_id, Pedido.estado.in_(permitidos))
        .values(estado="cancelado", cancelado_en=datetime.now(timezone.utc), cancelado_por=por, motivo=motivo[:MAX_NOTA])
        .execution_options(synchronize_session=False)
    )
    if resultado.rowcount != 1:
        db.session.rollback()
        return False, []
    sin_devolver = []
    for detalle in PedidoDetalle.query.filter_by(pedido_id=pedido_id).all():
        # Solo se devuelve lo que el historial de inventario registra como vendido en ESTE pedido y para
        # ESE producto. Si no hay tal venta (por ejemplo, un producto borrado por una versión anterior cuyo
        # número se reutilizó), no se toca ningún otro artículo.
        venta = db.session.execute(
            select(Movimiento).where(
                Movimiento.tipo == "venta",
                Movimiento.producto_id == detalle.producto_id,
                or_(
                    Movimiento.pedido_id == pedido_id,
                    and_(Movimiento.pedido_id.is_(None), Movimiento.nota == f"Pedido #{pedido_id}"),
                ),
            )
        ).scalars().first()
        if venta is None:
            sin_devolver.append(detalle.nombre)
            continue
        saldo = _mover_stock(detalle.producto_id, -venta.cantidad, "devolucion",
                             f"Pedido #{pedido_id} cancelado", usuario.id, validar_tope=False, pedido_id=pedido_id)
        if saldo is None:
            db.session.rollback()
            return False, []
    db.session.commit()
    return True, sin_devolver


def interpretar_existencias(texto):
    """'15' -> 15. Solo enteros de 0 a MAX_EXISTENCIAS; si no, None."""
    texto = texto.strip()
    if not (texto.isascii() and texto.isdigit()):
        return None
    valor = int(texto)
    return valor if valor <= MAX_EXISTENCIAS else None


@app.context_processor
def datos_del_carrito():
    es_admin = current_user.is_authenticated and current_user.es_admin
    return {
        "mostrar_carrito": not es_admin,
        "carrito_unidades": 0 if es_admin else detalle_carrito()[1],
        "pedidos_pendientes": Pedido.query.filter_by(estado="recibido").count() if es_admin else 0,
    }


# ---------------------------------------------------------------- validaciones
def interpretar_valor(texto):
    """'12.000', '$ 12000' o '12000' -> 12000. Devuelve None si no es válido."""
    limpio = texto.replace("$", "").replace(".", "").replace(",", "").replace(" ", "")
    if not (limpio.isascii() and limpio.isdigit()):
        return None
    valor = int(limpio)
    return valor if 0 < valor < MAX_VALOR else None


def extension_de(nombre_archivo):
    return nombre_archivo.rsplit(".", 1)[-1].lower() if "." in nombre_archivo else ""


def validar_foto(foto):
    """Devuelve un mensaje de error, o None si la foto es válida."""
    if extension_de(foto.filename) not in EXTENSIONES_PERMITIDAS:
        return "Formato no permitido. Usa PNG, JPG, WEBP o GIF."
    foto.seek(0, os.SEEK_END)
    tamano = foto.tell()
    foto.seek(0)
    if tamano > MAX_IMAGEN_BYTES:
        return "La imagen pesa más de 2 MB. Elige una más liviana."
    return None


def leer_formulario():
    """Lee y valida el formulario de producto (sirve para crear y para editar).

    Devuelve (datos, errores, valor, foto). `foto` es None si no se eligió ninguna.
    """
    datos = {
        campo: request.form.get(campo, "").strip()
        for campo in ("nombre", "valor", "descripcion")
    }
    errores = {}

    if not datos["nombre"]:
        errores["nombre"] = "Escribe el nombre del producto."
    elif len(datos["nombre"]) > 120:
        errores["nombre"] = "El nombre admite hasta 120 caracteres."

    valor = interpretar_valor(datos["valor"])
    if valor is None:
        errores["valor"] = (
            "Escribe un valor mayor que cero y menor a 100.000.000, "
            "solo con números (ejemplo: 12000 o 12.000)."
        )

    if len(datos["descripcion"]) > 500:
        errores["descripcion"] = "La descripción admite hasta 500 caracteres."

    foto = request.files.get("foto")
    if not (foto and foto.filename):
        foto = None
    else:
        error_foto = validar_foto(foto)
        if error_foto:
            errores["foto"] = error_foto

    return datos, errores, valor, foto


COLOR_RE = re.compile(r"^#[0-9a-fA-F]{6}$")


def leer_campos_extra(datos, errores, producto_id=None):
    """Lee referencia, tono, color, categoría y costo del formulario de producto.

    Agrega lo escrito a `datos` (para volver a mostrarlo) y los problemas a `errores`.
    Devuelve un dict con los valores listos para guardar.
    """
    for campo in ("referencia", "tono", "categoria", "costo", "color_tono"):
        datos[campo] = request.form.get(campo, "").strip()
    datos["usar_color"] = request.form.get("usar_color") == "1"

    referencia = normalizar_referencia(datos["referencia"])
    if referencia is None:
        errores["referencia"] = "La referencia admite solo letras, números y guiones (ejemplo: LVA2689)."
    tono = normalizar_tono(datos["tono"])
    if tono and not referencia:
        errores.setdefault("tono", "Para indicar un tono, escribe también la referencia del producto.")

    if referencia:
        repetido = Producto.query.filter(
            Producto.referencia == referencia,
            func.lower(Producto.tono) == tono.lower(),
            Producto.id != (producto_id or 0),
        ).first()
        if repetido:
            que = f"la referencia {referencia} tono {tono}" if tono else f"la referencia {referencia} sin tono"
            estado = "" if repetido.activo else " (eliminado del menú; puedes reactivarlo desde Inventario)"
            errores["referencia"] = f"Ya existe un producto con {que}: {repetido.nombre_completo}{estado}."

    categoria = datos["categoria"] if datos["categoria"] in CATEGORIAS else ""

    color = None
    if datos["usar_color"]:
        if COLOR_RE.match(datos["color_tono"]):
            color = datos["color_tono"].upper()
        else:
            errores["color_tono"] = "Elige un color válido para el tono."

    costo = None
    if datos["costo"]:
        costo = interpretar_valor(datos["costo"])
        if costo is None:
            errores["costo"] = "Escribe el costo solo con números, mayor que cero (ejemplo: 7500 o 7.500)."

    return {"referencia": referencia or None, "tono": tono, "categoria": categoria,
            "color_tono": color, "costo": costo}


def avisar_errores(foto):
    if foto is not None:
        flash("Revisa el formulario. Vuelve a elegir la foto, porque el navegador no la conserva.", "error")
    else:
        flash("Revisa los campos marcados e intenta de nuevo.", "error")


def guardar_foto(foto):
    """Guarda la foto con un nombre aleatorio y devuelve ese nombre."""
    nombre_imagen = f"{uuid.uuid4().hex}.{extension_de(foto.filename)}"
    foto.save(os.path.join(CARPETA_IMAGENES, nombre_imagen))
    return nombre_imagen


def borrar_foto(nombre_imagen):
    if not nombre_imagen:
        return
    ruta = os.path.join(CARPETA_IMAGENES, os.path.basename(nombre_imagen))
    if os.path.isfile(ruta):
        os.remove(ruta)


def normalizar(texto):
    """Minúsculas, sin tildes ni signos: 'Sándwich-Jamón Pavo' -> 'sandwich jamon pavo'."""
    sin_tildes = unicodedata.normalize("NFKD", texto).encode("ascii", "ignore").decode()
    return re.sub(r"[^a-z0-9]+", " ", sin_tildes.lower()).strip()


def buscar_productos(consulta):
    """Coincidencia exacta de nombre si existe; si no, nombres que contengan el texto."""
    buscado = normalizar(consulta)
    if not buscado:
        return []
    todos = Producto.query.filter(Producto.activo.is_(True)).order_by(Producto.id).all()
    por_referencia = [p for p in todos if p.referencia and normalizar(p.referencia) == buscado]
    if por_referencia:
        return por_referencia
    exactos = [p for p in todos if normalizar(p.nombre_completo) == buscado]
    return exactos or [p for p in todos if buscado in normalizar(p.nombre_completo)]


CORREO_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
TELEFONO_RE = re.compile(r"^\+?[0-9]{7,15}$")


def normalizar_contacto(texto):
    """Correo (en minúsculas) o teléfono (solo dígitos y +). Devuelve None si no es ninguno."""
    texto = texto.strip()
    if len(texto) <= 120 and CORREO_RE.match(texto):
        return texto.lower()
    limpio = re.sub(r"[\s\-().]", "", texto)
    if not TELEFONO_RE.match(limpio):
        return None
    # Celulares de Colombia: +57 300 123 4567 y 300 123 4567 son el mismo número.
    colombiano = re.match(r"^(?:\+57|0057|57)([0-9]{10})$", limpio)
    return colombiano.group(1) if colombiano else limpio


def limpiar_nombre(texto):
    return " ".join(texto.split())


def usuario_por_nombre(nombre):
    """Búsqueda sin distinguir mayúsculas de minúsculas."""
    return Usuario.query.filter(func.lower(Usuario.nombre) == nombre.lower()).first()


PANELES = {
    "no_encontrado": "No se encontró el Producto",
    "eliminado": "Producto eliminado correctamente",
}


def pantalla_busqueda(accion):
    """Búsqueda por nombre, compartida por Editar y Eliminar."""
    consulta = request.args.get("q")
    panel = PANELES.get(request.args.get("resultado"))
    error = None
    encontrados = []

    if consulta is not None:
        consulta = consulta.strip()
        if not normalizar(consulta):
            error = "Escribe el nombre del producto que buscas."
        else:
            encontrados = buscar_productos(consulta)
            if len(encontrados) == 1:
                destino = "editar_producto" if accion == "editar" else "eliminar_producto"
                return redirect(url_for(destino, producto_id=encontrados[0].id))
            if not encontrados:
                panel = PANELES["no_encontrado"]

    return render_template(
        "buscar.html",
        accion=accion,
        q_valor=consulta or "",
        error=error,
        panel=panel,
        productos=encontrados,
    )


# ---------------------------------------------------------------- rutas
def tarjetas_del_menu(productos):
    """Una tarjeta por producto, salvo los tonos de una misma referencia, que van juntos en una sola.

    Cada tarjeta: producto (el tono que se muestra), tonos (lista; vacía si no tiene varios), nombre,
    precio (el menor), desde (True si los tonos tienen precios distintos) y agotado.
    """
    por_referencia = {}
    for p in productos:
        if p.referencia and p.tono:
            por_referencia.setdefault(p.referencia, []).append(p)
    tarjetas, agrupadas = [], set()
    for p in productos:
        grupo = por_referencia.get(p.referencia) if (p.referencia and p.tono) else None
        if grupo and len(grupo) > 1:
            if p.referencia in agrupadas:
                continue
            agrupadas.add(p.referencia)
            tonos = sorted(grupo, key=lambda t: orden_tono(t.tono))
            disponibles = [t for t in tonos if t.existencias > 0]
            principal = (disponibles or tonos)[0]  # se muestra el primer tono que tenga unidades
            precios = {t.valor for t in tonos}
            tarjetas.append({"producto": principal, "tonos": tonos, "nombre": principal.nombre,
                             "precio": min(precios), "desde": len(precios) > 1, "agotado": not disponibles})
        else:
            tarjetas.append({"producto": p, "tonos": [], "nombre": p.nombre_completo,
                             "precio": p.valor, "desde": False, "agotado": p.existencias <= 0})
    return tarjetas


def tonos_de(producto):
    """Los tonos (en el menú) de la misma referencia, en orden. Lista vacía si el producto no tiene otros tonos."""
    if not (producto.referencia and producto.tono):
        return []
    tonos = Producto.query.filter(
        Producto.referencia == producto.referencia, Producto.activo.is_(True), Producto.tono != ""
    ).all()
    return sorted(tonos, key=lambda t: orden_tono(t.tono)) if len(tonos) > 1 else []


@app.route("/")
def raiz():
    """Menú digital público: lo ve cualquier persona, sin iniciar sesión."""
    consulta = request.args.get("q", "").strip()[:120]
    productos = Producto.query.filter(Producto.activo.is_(True)).order_by(Producto.id).all()
    buscado = normalizar(consulta)
    if buscado:
        productos = [p for p in productos
                     if buscado in normalizar(p.nombre_completo) or (p.referencia and buscado == normalizar(p.referencia))]
    return render_template("menu_publico.html", tarjetas=tarjetas_del_menu(productos),
                           consulta=consulta if buscado else "")


@app.route("/producto/<int:producto_id>")
def ver_producto(producto_id):
    producto = db.session.get(Producto, producto_id)
    if producto is None or not producto.activo:
        flash("No se encontró el producto.", "error")
        return redirect(url_for("raiz"))
    return render_template(
        "producto_detalle.html", producto=producto, tonos=tonos_de(producto),
        max_cantidad=min(MAX_CANTIDAD, producto.existencias),
    )


@app.route("/login", methods=["GET", "POST"])
def login():
    if current_user.is_authenticated:
        return redirect(destino_tras_login(current_user))

    if request.method == "POST":
        nombre = limpiar_nombre(request.form.get("nombre", ""))
        password = request.form.get("password", "")
        usuario = usuario_por_nombre(nombre) if nombre else None
        if usuario and usuario.verificar_password(password):
            login_user(usuario)
            return redirect(destino_tras_login(usuario))
        flash("El nombre o la contraseña no coinciden. Revisa los datos e intenta de nuevo.", "error")

    return render_template("login.html")


@app.route("/registro", methods=["GET", "POST"])
def registro():
    if current_user.is_authenticated:
        return redirect(destino_tras_login(current_user))

    errores, datos = {}, {}
    if request.method == "POST":
        nombre = limpiar_nombre(request.form.get("nombre", ""))
        datos = {"nombre": nombre, "contacto": request.form.get("contacto", "").strip()}
        password = request.form.get("password", "")

        if len(nombre) < 2:
            errores["nombre"] = "Escribe tu nombre (mínimo 2 caracteres)."
        elif len(nombre) > 80:
            errores["nombre"] = "El nombre admite hasta 80 caracteres."
        elif usuario_por_nombre(nombre):
            errores["nombre"] = "Ese nombre ya está registrado. Usa otro o inicia sesión."

        contacto = normalizar_contacto(datos["contacto"])
        if contacto is None:
            errores["contacto"] = "Escribe un correo válido (nombre@dominio.com) o un teléfono de 7 a 15 dígitos."
        elif Usuario.query.filter_by(contacto=contacto).first():
            errores["contacto"] = "Ese correo o teléfono ya tiene una cuenta."

        if len(password) < 8:
            errores["password"] = "La contraseña debe tener al menos 8 caracteres."
        elif len(password) > 128:
            errores["password"] = "La contraseña admite hasta 128 caracteres."

        if not errores:
            usuario = Usuario(nombre=nombre, contacto=contacto, rol="cliente")  # nunca se toma de la web
            usuario.poner_password(password)
            db.session.add(usuario)
            try:
                db.session.commit()
            except IntegrityError:  # dos personas registrándose a la vez con los mismos datos
                db.session.rollback()
                errores["nombre"] = "No se pudo crear la cuenta porque esos datos ya existen. Revisa e intenta de nuevo."
            else:
                flash("Cuenta creada correctamente. Ya puedes iniciar sesión.", "success")
                return redirect(url_for("login"))

        flash("Revisa los campos marcados e intenta de nuevo.", "error")

    return render_template("registro.html", errores=errores, datos=datos)


@app.route("/carrito")
@solo_compradores
def carrito():
    lineas, unidades, total = detalle_carrito()
    return render_template(
        "carrito.html", lineas=lineas, unidades=unidades, total=total,
        hay_excedidos=any(l["excede"] for l in lineas),
    )


@app.route("/carrito/agregar/<int:producto_id>", methods=["POST"])
@solo_compradores
def carrito_agregar(producto_id):
    desde_detalle = request.form.get("destino") == "carrito"
    volver_a_menu = redirect(url_for("raiz", q=request.form.get("q", "").strip()[:120] or None))

    producto = db.session.get(Producto, producto_id)
    if producto is None or not producto.activo:
        flash("No se encontró el producto.", "error")
        return redirect(url_for("raiz"))

    volver_con_error = (
        redirect(url_for("ver_producto", producto_id=producto_id)) if desde_detalle else volver_a_menu
    )
    try:
        cantidad = int(request.form.get("cantidad", "1"))
    except ValueError:
        cantidad = 0
    if not 1 <= cantidad <= MAX_CANTIDAD:
        flash(f"Elige una cantidad entre 1 y {MAX_CANTIDAD}.", "error")
        return volver_con_error

    if producto.existencias <= 0:
        flash(f"{producto.nombre} está agotado.", "error")
        return volver_con_error

    carrito_actual = leer_carrito()
    if producto_id not in carrito_actual and len(carrito_actual) >= MAX_PRODUCTOS_EN_CARRITO:
        flash(f"Tu carrito ya tiene el máximo de {MAX_PRODUCTOS_EN_CARRITO} productos distintos.", "error")
        return redirect(url_for("carrito"))

    limite = min(MAX_CANTIDAD, producto.existencias)
    nueva = carrito_actual.get(producto_id, 0) + cantidad
    if nueva > limite:
        carrito_actual[producto_id] = limite
        if producto.existencias < MAX_CANTIDAD:
            flash(f"Solo hay {producto.existencias} unidades de {producto.nombre}: tu carrito quedó en {limite}.", "error")
        else:
            flash(f"El máximo es {MAX_CANTIDAD} unidades por producto: {producto.nombre} quedó en {MAX_CANTIDAD}.", "error")
    else:
        carrito_actual[producto_id] = nueva
        flash(f"Agregado al carrito: {producto.nombre} (x{cantidad}).", "success")
    guardar_carrito(carrito_actual)

    return redirect(url_for("carrito")) if desde_detalle else volver_a_menu


@app.route("/carrito/cambiar/<int:producto_id>", methods=["POST"])
@solo_compradores
def carrito_cambiar(producto_id):
    carrito_actual = leer_carrito()
    if producto_id in carrito_actual:
        accion = request.form.get("accion")
        if accion == "mas":
            producto = db.session.get(Producto, producto_id)
            limite = min(MAX_CANTIDAD, producto.existencias) if producto and producto.activo else 0
            if carrito_actual[producto_id] + 1 > limite:
                flash("No hay más unidades disponibles de este producto.", "error")
            else:
                carrito_actual[producto_id] += 1
        elif accion == "menos":
            carrito_actual[producto_id] -= 1
            if carrito_actual[producto_id] < 1:
                del carrito_actual[producto_id]
        elif accion == "quitar":
            del carrito_actual[producto_id]
        guardar_carrito(carrito_actual)
    return redirect(url_for("carrito"))


@app.route("/carrito/vaciar", methods=["POST"])
@solo_compradores
def carrito_vaciar():
    session.pop("carrito", None)
    return redirect(url_for("carrito"))


@app.route("/pedido/nuevo", methods=["GET", "POST"])
@solo_compradores
def pedido_nuevo():
    """Revisar y confirmar el pedido. Exige cuenta; el pago y la entrega son en el local."""
    if not current_user.is_authenticated:
        flash("Inicia sesión o crea una cuenta para confirmar tu pedido.", "error")
        return redirect(url_for("login"))

    if request.method == "POST":
        token = request.form.get("token", "")[:64]
        existente = Pedido.query.filter_by(token=token, usuario_id=current_user.id).first() if token else None
        if existente:  # doble clic o reenvío: no se crea otro pedido
            session.pop("carrito", None)
            return redirect(url_for("ver_pedido", pedido_id=existente.id))

    lineas, unidades, total = detalle_carrito()
    if not lineas:
        return redirect(url_for("carrito"))
    if any(l["excede"] for l in lineas):
        flash("Hay productos con más unidades de las disponibles. Ajusta las cantidades marcadas.", "error")
        return redirect(url_for("carrito"))

    if request.method == "POST":
        nota = " ".join(request.form.get("nota", "").split())
        if not token:
            flash("No se pudo verificar el pedido. Inténtalo de nuevo.", "error")
            return redirect(url_for("pedido_nuevo"))
        if len(nota) > MAX_NOTA:
            flash(f"La nota admite hasta {MAX_NOTA} caracteres.", "error")
            return redirect(url_for("pedido_nuevo"))
        if request.form.get("total_esperado") != str(total):
            flash("Los precios o las cantidades cambiaron. Revisa el total actualizado antes de confirmar.", "error")
            return redirect(url_for("pedido_nuevo"))

        pedido, error = crear_pedido(current_user, lineas, nota, token)
        if error == "duplicado" and pedido:
            session.pop("carrito", None)
            return redirect(url_for("ver_pedido", pedido_id=pedido.id))
        if pedido is None:
            flash(error, "error")
            return redirect(url_for("carrito"))
        session.pop("carrito", None)
        flash(f"Pedido #{pedido.id} recibido. Págalo y retíralo en el local.", "success")
        return redirect(url_for("ver_pedido", pedido_id=pedido.id))

    return render_template(
        "pedido_nuevo.html", lineas=lineas, unidades=unidades, total=total, token=secrets.token_hex(16),
        max_nota=MAX_NOTA,
    )


@app.route("/pedidos")
@login_required
def mis_pedidos():
    if current_user.es_admin:
        return redirect(url_for("pedidos_admin"))
    pedidos = Pedido.query.filter_by(usuario_id=current_user.id).order_by(Pedido.id.desc()).all()
    return render_template("mis_pedidos.html", pedidos=pedidos)


@app.route("/pedidos/<int:pedido_id>")
@login_required
def ver_pedido(pedido_id):
    pedido = db.session.get(Pedido, pedido_id)
    if pedido is None or (not current_user.es_admin and pedido.usuario_id != current_user.id):
        flash("No se encontró el pedido.", "error")
        return redirect(url_for("pedidos_admin" if current_user.es_admin else "mis_pedidos"))
    return render_template("pedido_detalle.html", pedido=pedido, max_nota=MAX_NOTA)


@app.route("/pedidos/<int:pedido_id>/cancelar", methods=["POST"])
@login_required
def pedido_cancelar(pedido_id):
    pedido = db.session.get(Pedido, pedido_id)
    if pedido is None or (not current_user.es_admin and pedido.usuario_id != current_user.id):
        flash("No se encontró el pedido.", "error")
        return redirect(url_for("pedidos_admin" if current_user.es_admin else "mis_pedidos"))

    por = "administrador" if current_user.es_admin else "cliente"
    motivo = " ".join(request.form.get("motivo", "").split())[:MAX_NOTA] if current_user.es_admin else ""
    cancelado, sin_devolver = cancelar_pedido(pedido_id, current_user, por, motivo)
    if cancelado:
        flash(f"Pedido #{pedido_id} cancelado. Las existencias se devolvieron al inventario.", "success")
        if sin_devolver:
            flash("No se devolvieron existencias de: " + ", ".join(sin_devolver)
                  + " (ese producto ya no existe en el inventario o fue reemplazado).", "error")
    elif current_user.es_admin:
        flash("Este pedido ya no se puede cancelar (ya fue entregado o cancelado).", "error")
    else:
        flash("Este pedido ya no se puede cancelar porque el local ya lo está atendiendo. Comunícate con el local.", "error")
    return redirect(url_for("ver_pedido", pedido_id=pedido_id))


@app.route("/admin/pedidos")
@admin_requerido
def pedidos_admin():
    filtro = request.args.get("estado", "")
    consulta = Pedido.query
    if filtro in ESTADOS_PEDIDO:
        consulta = consulta.filter_by(estado=filtro)
    else:
        filtro = ""
    pedidos = consulta.order_by(Pedido.id.desc()).limit(200).all()
    conteos = dict(db.session.execute(select(Pedido.estado, func.count()).group_by(Pedido.estado)).all())
    return render_template(
        "pedidos_admin.html", pedidos=pedidos, filtro=filtro, conteos=conteos,
        total_pedidos=sum(conteos.values()), estados=ESTADOS_PEDIDO,
    )


@app.route("/pedidos/<int:pedido_id>/estado", methods=["POST"])
@admin_requerido
def pedido_estado(pedido_id):
    accion = request.form.get("accion", "")
    destino = (
        url_for("pedidos_admin", estado=request.form.get("filtro") or None)
        if request.form.get("volver") == "lista"
        else url_for("ver_pedido", pedido_id=pedido_id)
    )
    if db.session.get(Pedido, pedido_id) is None:
        flash("No se encontró el pedido.", "error")
        return redirect(url_for("pedidos_admin"))
    if accion not in TRANSICIONES:
        flash("Acción no válida.", "error")
        return redirect(destino)
    if cambiar_estado(pedido_id, accion):
        flash(f"Pedido #{pedido_id}: {'en preparación' if accion == 'preparar' else 'entregado'}.", "success")
    else:
        flash(f"El pedido #{pedido_id} ya cambió de estado. Revisa su estado actual.", "error")
    return redirect(destino)


@app.route("/logout", methods=["POST"])
@login_required
def logout():
    logout_user()
    session.pop("carrito", None)  # el carrito no queda en un equipo compartido
    return redirect(url_for("raiz"))


@app.route("/inicio")
@admin_requerido
def inicio():
    productos = Producto.query.filter(Producto.activo.is_(True)).order_by(Producto.id).all()
    return render_template("inicio.html", productos=productos)


@app.route("/productos/crear", methods=["GET", "POST"])
@admin_requerido
def crear():
    errores, datos = {}, {"existencias": "0"}

    if request.method == "POST":
        datos, errores, valor, foto = leer_formulario()
        extra = leer_campos_extra(datos, errores)
        datos["existencias"] = request.form.get("existencias", "").strip()
        existencias = interpretar_existencias(datos["existencias"])
        if existencias is None:
            errores["existencias"] = (
                f"Escribe las existencias iniciales: un número entero entre 0 y {formato_miles(MAX_EXISTENCIAS)} "
                "(0 si aún no hay)."
            )
        if not errores:
            producto = Producto(
                nombre=datos["nombre"],
                valor=valor,
                descripcion=datos["descripcion"],
                imagen=guardar_foto(foto) if foto else None,
                existencias=existencias,
                **extra,
            )
            if existencias > 0:
                producto.movimientos.append(
                    Movimiento(tipo="inicial", cantidad=existencias, saldo=existencias,
                               nota="Existencias iniciales al crear el producto", usuario_id=current_user.id,
                               costo_unitario=extra["costo"])
                )
            db.session.add(producto)
            try:
                db.session.commit()
            except IntegrityError:  # otro administrador creó la misma referencia y tono al mismo tiempo
                db.session.rollback()
                if producto.imagen:
                    borrar_foto(producto.imagen)
                flash("Ya existe un producto con esa referencia y ese tono. Revisa el inventario.", "error")
                return render_template("producto_form.html", modo="crear", producto=None, errores=errores,
                                       datos=datos, categorias=CATEGORIAS)
            flash(f"Producto creado: {producto.nombre_completo}.", "success")
            return redirect(url_for("inicio"))
        avisar_errores(foto)

    return render_template("producto_form.html", modo="crear", producto=None, errores=errores, datos=datos,
                           categorias=CATEGORIAS)


@app.route("/productos/editar")
@admin_requerido
def editar_buscar():
    return pantalla_busqueda("editar")


@app.route("/productos/eliminar")
@admin_requerido
def eliminar_buscar():
    return pantalla_busqueda("eliminar")


@app.route("/productos/<int:producto_id>/editar", methods=["GET", "POST"])
@admin_requerido
def editar_producto(producto_id):
    producto = db.session.get(Producto, producto_id)
    if producto is None or not producto.activo:
        return redirect(url_for("editar_buscar", resultado="no_encontrado"))
    errores = {}
    datos = {
        "nombre": producto.nombre,
        "valor": str(producto.valor),
        "descripcion": producto.descripcion,
        "referencia": producto.referencia or "",
        "tono": producto.tono or "",
        "categoria": producto.categoria or "",
        "costo": str(producto.costo) if producto.costo else "",
        "color_tono": producto.color_tono or "",
        "usar_color": bool(producto.color_tono),
    }

    if request.method == "POST":
        datos, errores, valor, foto = leer_formulario()
        extra = leer_campos_extra(datos, errores, producto_id=producto.id)
        if not errores:
            imagen_anterior = producto.imagen
            producto.nombre = datos["nombre"]
            producto.valor = valor
            producto.descripcion = datos["descripcion"]
            for campo, valor_extra in extra.items():
                setattr(producto, campo, valor_extra)
            nueva_imagen = guardar_foto(foto) if foto else None
            if nueva_imagen:
                producto.imagen = nueva_imagen
            try:
                db.session.commit()
            except IntegrityError:
                db.session.rollback()
                borrar_foto(nueva_imagen)
                flash("Ya existe un producto con esa referencia y ese tono. Revisa el inventario.", "error")
                return redirect(url_for("editar_producto", producto_id=producto_id))
            if foto:
                borrar_foto(imagen_anterior)
            flash(f"Cambios guardados: {producto.nombre_completo}.", "success")
            return redirect(url_for("inicio"))
        avisar_errores(foto)

    return render_template("producto_form.html", modo="editar", producto=producto, errores=errores, datos=datos,
                           categorias=CATEGORIAS)


@app.route("/productos/<int:producto_id>/eliminar", methods=["GET", "POST"])
@admin_requerido
def eliminar_producto(producto_id):
    """Elimina el producto del menú. No se borra de la base de datos: se inactiva y se conserva su
    historial de inventario y la foto, para que los pedidos antiguos y el inventario sigan siendo consistentes."""
    producto = db.session.get(Producto, producto_id)
    if producto is None or not producto.activo:
        return redirect(url_for("eliminar_buscar", resultado="no_encontrado"))

    if request.method == "POST":
        producto.activo = False
        db.session.commit()
        return redirect(url_for("eliminar_buscar", resultado="eliminado"))

    return render_template(
        "eliminar.html",
        producto=producto,
        confirmar=request.args.get("confirmar") == "1",
    )


@app.route("/inventario")
@admin_requerido
def inventario():
    todos = Producto.query.order_by(func.lower(Producto.nombre)).all()
    productos = [p for p in todos if p.activo]
    return render_template(
        "inventario.html",
        productos=productos,
        inactivos=[p for p in todos if not p.activo],
        agotados=sum(1 for p in productos if p.existencias <= 0),
        bajos=sum(1 for p in productos if 0 < p.existencias <= UMBRAL_STOCK_BAJO),
        umbral=UMBRAL_STOCK_BAJO,
        max_existencias=MAX_EXISTENCIAS,
        reporte_desde=periodo_por_defecto()[0].isoformat(),
        reporte_hasta=periodo_por_defecto()[1].isoformat(),
    )


@app.route("/inventario/<int:producto_id>")
@admin_requerido
def inventario_producto(producto_id):
    producto = db.session.get(Producto, producto_id)
    if producto is None:
        flash("No se encontró el producto.", "error")
        return redirect(url_for("inventario"))
    movimientos = (
        Movimiento.query.filter_by(producto_id=producto_id).order_by(Movimiento.id.desc()).limit(50).all()
    )
    return render_template(
        "inventario_producto.html", producto=producto, movimientos=movimientos,
        max_existencias=MAX_EXISTENCIAS, max_nota=MAX_NOTA,
    )


@app.route("/inventario/<int:producto_id>/movimiento", methods=["POST"])
@admin_requerido
def inventario_movimiento(producto_id):
    producto = db.session.get(Producto, producto_id)
    if producto is None:
        flash("No se encontró el producto.", "error")
        return redirect(url_for("inventario"))
    if not producto.activo:
        flash("Este producto está eliminado del menú. Reactívalo para registrar movimientos.", "error")
        return redirect(url_for("inventario_producto", producto_id=producto_id))

    desde_lista = request.form.get("volver") == "lista"
    destino = url_for("inventario") if desde_lista else url_for("inventario_producto", producto_id=producto_id)

    tipo = request.form.get("tipo", "")
    nota = " ".join(request.form.get("nota", "").split())
    if tipo not in ("entrada", "salida", "ajuste"):
        flash("Elige un tipo de movimiento válido.", "error")
        return redirect(destino)
    if len(nota) > MAX_NOTA:
        flash(f"La nota admite hasta {MAX_NOTA} caracteres.", "error")
        return redirect(destino)

    try:
        cantidad = int(request.form.get("cantidad", ""))
    except ValueError:
        cantidad = -1
    minimo = 0 if tipo == "ajuste" else 1
    if not minimo <= cantidad <= MAX_EXISTENCIAS:
        flash(f"La cantidad debe ser un número entero entre {minimo} y {formato_miles(MAX_EXISTENCIAS)}.", "error")
        return redirect(destino)

    anterior = producto.existencias
    esperado = None
    if tipo == "entrada":
        delta = cantidad
        if anterior + cantidad > MAX_EXISTENCIAS:
            flash(f"Las existencias no pueden superar {formato_miles(MAX_EXISTENCIAS)}.", "error")
            return redirect(destino)
    elif tipo == "salida":
        delta = -cantidad
        if cantidad > anterior:
            flash(f"No puedes sacar {cantidad}: solo hay {anterior} de {producto.nombre}.", "error")
            return redirect(destino)
    else:  # conteo físico: fija el total contado y guarda la diferencia
        delta = cantidad - anterior
        esperado = anterior

    saldo = aplicar_movimiento(producto_id, delta, tipo, nota, current_user.id, esperado)
    if saldo is None:
        flash("Las existencias cambiaron mientras registrabas el movimiento. Revisa el valor actual e inténtalo de nuevo.", "error")
    elif tipo == "entrada":
        flash(f"Entrada registrada: +{cantidad} de {producto.nombre}. Existencias: {saldo}.", "success")
    elif tipo == "salida":
        flash(f"Salida registrada: −{cantidad} de {producto.nombre}. Existencias: {saldo}.", "success")
    elif delta == 0:
        flash(f"Conteo registrado: {producto.nombre} coincide con el sistema ({saldo}).", "success")
    else:
        flash(f"Conteo registrado: {producto.nombre} pasó de {anterior} a {saldo} (diferencia {delta:+d}).", "success")
    return redirect(destino)


@app.route("/productos/<int:producto_id>/reactivar", methods=["POST"])
@admin_requerido
def producto_reactivar(producto_id):
    producto = db.session.get(Producto, producto_id)
    if producto is None:
        flash("No se encontró el producto.", "error")
        return redirect(url_for("inventario"))
    producto.activo = True
    db.session.commit()
    flash(f"Producto reactivado: {producto.nombre}. Vuelve a mostrarse en el menú.", "success")
    return redirect(url_for("inventario"))


def leer_fecha(texto):
    """'2026-12-04' -> date, o None si no es una fecha válida."""
    try:
        return date.fromisoformat((texto or "").strip())
    except ValueError:
        return None


def periodo_por_defecto():
    hoy = datetime.now(HORA_COLOMBIA).date()
    return hoy - timedelta(days=DIAS_REPORTE - 1), hoy


@app.route("/inventario/reporte.xlsx")
@admin_requerido
def inventario_excel():
    """Descarga el inventario y los movimientos del periodo en un archivo de Excel."""
    desde_def, hasta_def = periodo_por_defecto()
    desde = leer_fecha(request.args.get("desde")) or desde_def
    hasta = leer_fecha(request.args.get("hasta")) or hasta_def
    if desde > hasta:
        flash("La fecha inicial del reporte no puede ser posterior a la final.", "error")
        return redirect(url_for("inventario"))
    if (hasta - desde).days >= MAX_DIAS_REPORTE:
        flash(f"El periodo del reporte puede ser de hasta {MAX_DIAS_REPORTE} días.", "error")
        return redirect(url_for("inventario"))

    # Las fechas se guardan en UTC: el día local de Colombia empieza a las 05:00 UTC.
    inicio_utc = datetime.combine(desde, datetime.min.time(), HORA_COLOMBIA).astimezone(timezone.utc).replace(tzinfo=None)
    fin_utc = datetime.combine(hasta + timedelta(days=1), datetime.min.time(), HORA_COLOMBIA).astimezone(timezone.utc).replace(tzinfo=None)

    productos = Producto.query.order_by(Producto.activo.desc(), func.lower(Producto.nombre)).all()
    movimientos = (
        Movimiento.query.filter(Movimiento.creado_en >= inicio_utc, Movimiento.creado_en < fin_utc)
        .order_by(Movimiento.creado_en, Movimiento.id).all()
    )
    ahora = datetime.now(HORA_COLOMBIA)
    archivo = construir_reporte(
        productos, movimientos, desde=desde, hasta=hasta, generado=ahora.replace(tzinfo=None),
        usuario=current_user.nombre, umbral=UMBRAL_STOCK_BAJO, zona=HORA_COLOMBIA,
        tipos_movimiento=TIPOS_MOVIMIENTO,
    )
    return send_file(
        archivo,
        mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        as_attachment=True,
        download_name=f"inventario_warawak_{ahora.strftime('%Y-%m-%d_%H%M')}.xlsx",
        max_age=0,
    )


PROVEEDOR_PRINCIPAL = "Trendy"


def orden_tono(tono):
    """Para ordenar: '' primero, luego #1, #2 … #10 por número, y al final los tonos con nombre."""
    if not tono:
        return (0, 0, "")
    m = re.match(r"^#(\d+(?:\.\d+)?)$", tono)
    return (1, float(m.group(1)), "") if m else (2, 0, tono.lower())


@app.route("/inventario/catalogo", methods=["GET", "POST"])
@admin_requerido
def catalogo_proveedor():
    """Catálogo mayorista del proveedor: se sube en Excel y sirve de guía para importar facturas."""
    if request.method == "POST":
        archivo = request.files.get("catalogo")
        if not (archivo and archivo.filename):
            flash("Elige el archivo de Excel del catálogo.", "error")
            return redirect(url_for("catalogo_proveedor"))
        if extension_de(archivo.filename) != "xlsx":
            flash("El catálogo debe ser un archivo de Excel (.xlsx).", "error")
            return redirect(url_for("catalogo_proveedor"))
        try:
            productos, omitidos = leer_catalogo(archivo.stream)
        except CatalogoInvalido as error:
            flash(str(error), "error")
            return redirect(url_for("catalogo_proveedor"))
        if not productos:
            flash("No encontré productos con referencia en ese archivo. No se cambió el catálogo.", "error")
            return redirect(url_for("catalogo_proveedor"))

        # Se reemplaza el catálogo completo del proveedor en una sola transacción.
        CatalogoItem.query.filter_by(proveedor=PROVEEDOR_PRINCIPAL).delete()
        vistos = set()
        repetidos = 0
        for item in productos:
            clave = (item["referencia"], item["tono"].lower())
            if clave in vistos:  # el catálogo a veces trae la misma fila dos veces
                repetidos += 1
                continue
            vistos.add(clave)
            db.session.add(CatalogoItem(proveedor=PROVEEDOR_PRINCIPAL, **item))
        # Los productos que ya tienes y no tienen color toman el del catálogo (misma referencia y tono).
        colores = {(item["referencia"], item["tono"].lower()): item["color_hex"] for item in productos if item.get("color_hex")}
        coloreados = 0
        for producto in Producto.query.filter(Producto.referencia.isnot(None), Producto.color_tono.is_(None)).all():
            color = colores.get((producto.referencia, (producto.tono or "").lower()))
            if color and producto.tono:
                producto.color_tono = color
                coloreados += 1
        db.session.commit()
        con_precio = sum(1 for item in productos if item.get("precio_publico"))
        mensaje = f"Catálogo actualizado: {len(vistos)} productos de {PROVEEDOR_PRINCIPAL}"
        mensaje += f", {con_precio} con precio público." if con_precio else " (sin precio público: usa precios_trendy.py para agregarlo)."
        if repetidos:
            mensaje += f" Se ignoraron {repetidos} filas repetidas."
        if coloreados:
            mensaje += f" {coloreados} productos de tu inventario recibieron el color de su tono."
        flash(mensaje, "success")
        if omitidos:
            flash(f"{len(omitidos)} filas no tenían una referencia reconocible y no se cargaron: "
                  + "; ".join(omitidos[:5]) + ("…" if len(omitidos) > 5 else ""), "error")
        return redirect(url_for("catalogo_proveedor"))

    consulta = request.args.get("q", "").strip()[:60]
    total = CatalogoItem.query.filter_by(proveedor=PROVEEDOR_PRINCIPAL).count()
    con_precio_publico = CatalogoItem.query.filter(
        CatalogoItem.proveedor == PROVEEDOR_PRINCIPAL, CatalogoItem.precio_publico.isnot(None)).count()
    actualizado = db.session.execute(
        select(func.max(CatalogoItem.actualizado_en)).where(CatalogoItem.proveedor == PROVEEDOR_PRINCIPAL)
    ).scalar()
    resultados = []
    if consulta:
        buscado = normalizar(consulta)
        todos = sorted(CatalogoItem.query.filter_by(proveedor=PROVEEDOR_PRINCIPAL).all(),
                       key=lambda c: (c.referencia, orden_tono(c.tono)))
        resultados = [
            c for c in todos
            if buscado in normalizar(c.referencia) or buscado in normalizar(c.nombre_completo)
        ][:60]
        # ¿Cuáles ya están en el inventario? (misma referencia y tono)
        en_inventario = {
            (p.referencia, (p.tono or "").lower())
            for p in Producto.query.filter(Producto.referencia.in_({c.referencia for c in resultados})).all()
        } if resultados else set()
        for c in resultados:
            c.en_inventario = (c.referencia, c.tono.lower()) in en_inventario
    return render_template(
        "catalogo.html", total=total, actualizado=actualizado, consulta=consulta, con_precio_publico=con_precio_publico,
        resultados=resultados, proveedor=PROVEEDOR_PRINCIPAL,
    )


# ---------------------------------------------------------------- facturas de compra
CARPETA_BORRADORES = os.path.join(app.instance_path, "borradores")
EXTENSIONES_FACTURA = {"pdf", "jpg", "jpeg", "png", "webp"}
MAX_FILAS_FACTURA = 120
BORRADOR_ID_RE = re.compile(r"^[0-9a-f]{32}$")


def catalogo_como_lista():
    return [
        {"referencia": c.referencia, "tono": c.tono, "nombre": c.nombre, "categoria": c.categoria,
         "precio_mayorista": c.precio_mayorista, "precio_publico": c.precio_publico, "imagen_url": c.imagen_url,
         "color_hex": c.color_hex}
        for c in CatalogoItem.query.filter_by(proveedor=PROVEEDOR_PRINCIPAL).all()
    ]


def _ruta_borrador(borrador_id):
    if not BORRADOR_ID_RE.match(borrador_id or ""):
        return None
    return os.path.join(CARPETA_BORRADORES, borrador_id + ".json")


def guardar_borrador(borrador_id, datos):
    os.makedirs(CARPETA_BORRADORES, exist_ok=True)
    temporal = _ruta_borrador(borrador_id) + ".tmp"
    with open(temporal, "w", encoding="utf-8") as archivo:
        json.dump(datos, archivo, ensure_ascii=False)
    os.replace(temporal, _ruta_borrador(borrador_id))


def leer_borrador(borrador_id):
    """El borrador solo lo ve el administrador que lo creó."""
    ruta = _ruta_borrador(borrador_id)
    if not ruta or not os.path.isfile(ruta):
        return None
    try:
        with open(ruta, encoding="utf-8") as archivo:
            datos = json.load(archivo)
    except (OSError, ValueError):
        return None
    return datos if datos.get("usuario_id") == current_user.id else None


def borrar_borrador(borrador_id):
    ruta = _ruta_borrador(borrador_id)
    if not ruta:
        return
    for nombre in os.listdir(CARPETA_BORRADORES) if os.path.isdir(CARPETA_BORRADORES) else []:
        if nombre.startswith(borrador_id):  # el borrador y sus imágenes de páginas
            try:
                os.remove(os.path.join(CARPETA_BORRADORES, nombre))
            except OSError:
                pass


def limpiar_borradores_viejos(dias=3):
    if not os.path.isdir(CARPETA_BORRADORES):
        return
    limite = datetime.now().timestamp() - dias * 86400
    for nombre in os.listdir(CARPETA_BORRADORES):
        ruta = os.path.join(CARPETA_BORRADORES, nombre)
        try:
            if os.path.isfile(ruta) and os.path.getmtime(ruta) < limite:
                os.remove(ruta)
        except OSError:
            pass


def _clave_tono(tono):
    return (tono or "").lower()


def _tono_sin_tildes(tono):
    return unicodedata.normalize("NFKD", tono or "").encode("ascii", "ignore").decode().lower()


def preparar_revision(borrador):
    """Completa cada fila con el catálogo y el inventario, y calcula avisos, errores y totales.

    No cambia la base de datos. Devuelve (filas, resumen).
    """
    referencias = {normalizar_referencia(f.get("referencia", "")) for f in borrador["filas"]} - {None, ""}
    catalogo = {}
    for c in CatalogoItem.query.filter(CatalogoItem.proveedor == PROVEEDOR_PRINCIPAL,
                                       CatalogoItem.referencia.in_(referencias)).all() if referencias else []:
        catalogo.setdefault((c.referencia, _clave_tono(c.tono)), c)
    existentes = {
        (p.referencia, _clave_tono(p.tono)): p
        for p in (Producto.query.filter(Producto.referencia.in_(referencias)).all() if referencias else [])
    }
    tonos_en_catalogo = {ref for (ref, tono) in catalogo if tono}
    base_por_ref = {}
    for (ref, _), c in sorted(catalogo.items(), key=lambda par: par[0]):
        base_por_ref.setdefault(ref, c)  # cualquier tono sirve para el nombre y el precio sugerido

    filas, vistas = [], {}
    suma = unidades = 0
    for numero, fila in enumerate(borrador["filas"], start=1):
        f = dict(fila)
        f["numero"] = numero
        f["errores"], f["avisos_actuales"] = [], []
        if f.get("omitir"):
            filas.append(f)
            continue
        referencia = normalizar_referencia(f.get("referencia", ""))
        tono = normalizar_tono(f.get("tono", ""))
        if referencia and tono and (referencia, _clave_tono(tono)) not in catalogo:
            # 'Cafe' leído en la factura y 'Café' en el catálogo son el mismo tono: se usa la forma del catálogo.
            igual = next((t for (r, t) in catalogo if r == referencia and _tono_sin_tildes(t) == _tono_sin_tildes(tono)), None)
            if igual is not None:
                tono = catalogo[(referencia, igual)].tono
        if not referencia:
            f["errores"].append("Escribe una referencia válida (letras, números y guiones).")
        f["referencia"], f["tono"] = referencia or f.get("referencia", ""), tono
        cantidad = interpretar_existencias(str(f.get("cantidad", "")))
        if not cantidad:
            f["errores"].append("La cantidad debe ser un número entero mayor que cero.")
        costo = interpretar_valor(str(f.get("costo", "")))
        if costo is None:
            f["errores"].append("Escribe el costo unitario.")

        item = catalogo.get((referencia, _clave_tono(tono))) if referencia else None
        if referencia and not item:
            if referencia in tonos_en_catalogo and not tono:
                f["avisos_actuales"].append("En el catálogo este producto viene en tonos: escribe el tono.")
            elif any(r == referencia for (r, _) in catalogo):
                f["avisos_actuales"].append(f"El tono «{tono}» no está en el catálogo para {referencia}.")
            else:
                f["avisos_actuales"].append("Esta referencia no está en el catálogo.")
        if item and costo and item.precio_mayorista and costo != item.precio_mayorista:
            f["avisos_actuales"].append(f"El catálogo dice que el costo es {formato_pesos(item.precio_mayorista)}.")
        base = item or base_por_ref.get(referencia)
        if not f.get("nombre"):
            f["nombre"] = base.nombre if base else (f.get("nombre_factura") or "")
        if not f.get("nombre"):
            f["errores"].append("Escribe el nombre del producto.")
        f["categoria"] = base.categoria if base else ""
        f["imagen_url"] = item.imagen_url if item else None
        f["color_hex"] = item.color_hex if item and tono else None

        existente = existentes.get((referencia, _clave_tono(tono))) if referencia else None
        f["existente"] = existente
        if existente:
            f["precio"] = str(existente.valor)
        else:
            if not str(f.get("precio") or "").strip() and base and base.precio_publico:
                f["precio"] = str(base.precio_publico)
            if interpretar_valor(str(f.get("precio") or "")) is None:
                f["errores"].append("Pon el precio de venta al público.")

        clave = (referencia, _clave_tono(tono))
        if referencia and clave in vistas:
            f["errores"].append(f"Repite la línea {vistas[clave]} (misma referencia y tono). Únelas o corrige el tono.")
        vistas.setdefault(clave, numero)

        # Los avisos de la lectura se muestran mientras la fila siga como se leyó.
        original = fila.get("original") or {}
        sin_cambios = (str(original.get("referencia", "")) == str(fila.get("referencia", "")) and
                       str(original.get("tono", "")) == str(fila.get("tono", "")) and
                       str(original.get("cantidad", "")) == str(fila.get("cantidad", "")) and
                       str(original.get("costo", "")) == str(fila.get("costo", "")))
        if sin_cambios:
            f["avisos_actuales"] = list(dict.fromkeys((fila.get("avisos") or []) + f["avisos_actuales"]))
        if cantidad and costo:
            f["subtotal"] = cantidad * costo
            suma += f["subtotal"]
            unidades += cantidad
        filas.append(f)

    total_factura = borrador.get("total_factura")
    activas = [f for f in filas if not f.get("omitir")]
    resumen = {
        "suma": suma,
        "unidades": unidades,
        "total_factura": total_factura,
        "cuadra": total_factura is not None and suma == total_factura,
        "errores": sum(len(f["errores"]) for f in activas),
        "avisos": sum(1 for f in activas if f["avisos_actuales"]),
        "nuevos": sum(1 for f in activas if not f["errores"] and not f.get("existente")),
        "existentes": sum(1 for f in activas if f.get("existente")),
        "lineas": len(activas),
    }
    return filas, resumen


def leer_filas_del_formulario():
    """Las filas tal como las dejó la persona en la pantalla de revisión."""
    campos = ("referencia", "tono", "nombre", "cantidad", "costo", "precio")
    listas = {campo: request.form.getlist(campo) for campo in campos}
    omitidas = set(request.form.getlist("omitir"))
    filas = []
    for i in range(min(len(listas["referencia"]), MAX_FILAS_FACTURA)):
        fila = {campo: " ".join((listas[campo][i] if i < len(listas[campo]) else "").split())[:120] for campo in campos}
        fila["omitir"] = str(i) in omitidas
        filas.append(fila)
    return filas


def filas_para_borrador(filas):
    vacia = {"referencia": "", "tono": "", "nombre": "", "cantidad": "", "costo": "", "precio": ""}
    return [
        {
            "referencia": f["referencia"], "tono": f["tono"], "nombre": "",
            "nombre_factura": f.get("nombre_factura", ""),
            "cantidad": str(f["cantidad"] or ""), "costo": str(f["costo"] or ""), "precio": "",
            "avisos": f["avisos"], "texto_leido": f.get("texto_leido", ""),
            "original": {"referencia": f["referencia"], "tono": f["tono"],
                         "cantidad": str(f["cantidad"] or ""), "costo": str(f["costo"] or "")},
        }
        for f in filas
    ] or [vacia]


def _ruta_pagina(borrador_id, numero):
    return os.path.join(CARPETA_BORRADORES, f"{borrador_id}-p{numero}.png")


def _terminar_lectura(borrador_id, borrador, textos):
    """Con los textos ya leídos, arma las filas de la revisión y borra las imágenes temporales."""
    filas, total = resultado_de_textos(textos, catalogo_como_lista())
    borrador.update(estado="revisar", filas=filas_para_borrador(filas), total_factura=total)
    borrador.pop("textos", None)
    guardar_borrador(borrador_id, borrador)
    for numero in range(borrador.get("paginas", 0)):
        ruta = _ruta_pagina(borrador_id, numero)
        if os.path.isfile(ruta):
            os.remove(ruta)
    if len(filas) < 3:
        flash("Se leyeron muy pocas líneas. Si la imagen es pequeña o borrosa, escanéala de nuevo "
              "(de frente y con buena luz) o completa las líneas a mano.", "error")
    else:
        flash(f"Leí {len(filas)} líneas de la factura. Revisa las marcadas antes de guardar.", "success")


@app.route("/inventario/facturas/borrador/<borrador_id>/leer", methods=["POST"])
@admin_requerido
def factura_leer_paso(borrador_id):
    """Lee UNA página con UNA forma de lectura. La pantalla de progreso llama esto hasta terminar,
    así ninguna petición se acerca al límite de tiempo del servidor."""
    quiere_json = request.headers.get("X-Requested-With") == "fetch"
    borrador = leer_borrador(borrador_id)
    destino = url_for("factura_revisar", borrador_id=borrador_id)
    if borrador is None or borrador.get("estado") != "leyendo":
        return jsonify(listo=True, redirigir=destino) if quiere_json else redirect(destino)

    textos = borrador["textos"]
    pendiente = next(((k, j) for k, pasada in enumerate(textos) for j, t in enumerate(pasada) if t is None), None)
    try:
        if pendiente:
            k, j = pendiente
            with Image.open(_ruta_pagina(borrador_id, j)) as imagen:
                textos[k][j] = leer_texto(imagen, PASADAS[k])
            borrador["textos"] = textos
            guardar_borrador(borrador_id, borrador)
            # Si la primera lectura ya salió perfecta, no hace falta leer las otras dos veces.
            if k == 0 and all(t is not None for t in textos[0]):
                filas, total = resultado_de_textos([textos[0]], catalogo_como_lista())
                if lectura_perfecta(filas, total):
                    _terminar_lectura(borrador_id, borrador, [textos[0]])
                    return jsonify(listo=True, redirigir=destino) if quiere_json else redirect(destino)
        if all(t is not None for pasada in textos for t in pasada):
            _terminar_lectura(borrador_id, borrador, textos)
            return jsonify(listo=True, redirigir=destino) if quiere_json else redirect(destino)
    except (FacturaIlegible, OSError) as error:
        borrar_borrador(borrador_id)
        flash(f"No se pudo leer la factura: {error}", "error")
        fin = url_for("factura_importar")
        return jsonify(listo=True, redirigir=fin) if quiere_json else redirect(fin)

    hechos = sum(1 for pasada in textos for t in pasada if t is not None)
    total_pasos = sum(len(pasada) for pasada in textos)
    return jsonify(listo=False, hechos=hechos, total=total_pasos) if quiere_json else redirect(destino)


@app.route("/inventario/facturas")
@admin_requerido
def facturas():
    lista = FacturaCompra.query.order_by(FacturaCompra.fecha.desc(), FacturaCompra.id.desc()).limit(200).all()
    return render_template("facturas.html", facturas=lista)


@app.route("/inventario/facturas/<int:factura_id>")
@admin_requerido
def factura_detalle(factura_id):
    factura = db.session.get(FacturaCompra, factura_id)
    if factura is None:
        flash("No se encontró la factura.", "error")
        return redirect(url_for("facturas"))
    return render_template("factura_detalle.html", factura=factura)


@app.route("/inventario/facturas/importar", methods=["GET", "POST"])
@admin_requerido
def factura_importar():
    total_catalogo = CatalogoItem.query.filter_by(proveedor=PROVEEDOR_PRINCIPAL).count()
    actualizado = db.session.execute(
        select(func.max(CatalogoItem.actualizado_en)).where(CatalogoItem.proveedor == PROVEEDOR_PRINCIPAL)
    ).scalar()
    datos = {"numero": "", "fecha": datetime.now(HORA_COLOMBIA).date().isoformat(), "catalogo_ok": False}
    errores = {}

    if request.method == "POST":
        datos = {
            "numero": " ".join(request.form.get("numero", "").split()).upper()[:40],
            "fecha": request.form.get("fecha", "").strip(),
            "catalogo_ok": request.form.get("catalogo_ok") == "1",
        }
        if not datos["catalogo_ok"]:
            errores["catalogo_ok"] = "Confirma que el catálogo está actualizado (o actualízalo primero)."
        if not datos["numero"]:
            errores["numero"] = "Escribe el número de la factura (está en la parte de arriba del tiquete)."
        elif FacturaCompra.query.filter_by(proveedor=PROVEEDOR_PRINCIPAL, numero=datos["numero"]).first():
            errores["numero"] = f"La factura {datos['numero']} ya fue cargada. No se puede cargar dos veces."
        fecha = leer_fecha(datos["fecha"])
        hoy = datetime.now(HORA_COLOMBIA).date()
        if fecha is None or fecha > hoy or fecha < hoy - timedelta(days=3650):
            errores["fecha"] = "Escribe la fecha de la factura (no puede ser futura)."

        archivo = request.files.get("archivo")
        manual = request.form.get("modo") == "manual"
        if not manual:
            if not (archivo and archivo.filename):
                errores["archivo"] = "Elige el PDF o la foto de la factura, o usa «Escribirla a mano»."
            elif extension_de(archivo.filename) not in EXTENSIONES_FACTURA:
                errores["archivo"] = "La factura debe ser PDF, JPG o PNG."

        if not errores:
            imagenes, texto_digital = [], ""
            if not manual:
                try:
                    imagenes, texto_digital = leer_archivo(archivo.read(), archivo.filename)
                except FacturaIlegible as error:
                    errores["archivo"] = str(error)
                if not errores and not imagenes and not texto_digital:
                    errores["archivo"] = "No encontré imágenes ni texto en el archivo."
            if not errores:
                limpiar_borradores_viejos()
                borrador_id = uuid.uuid4().hex
                borrador = {
                    "usuario_id": current_user.id, "numero": datos["numero"], "fecha": fecha.isoformat(),
                    "total_factura": None, "paginas": 0, "manual": manual, "estado": "revisar",
                    "filas": filas_para_borrador([]),
                }
                if texto_digital:  # PDF hecho por computador: el texto ya viene, se procesa de una vez
                    borrador["paginas"] = 1
                    guardar_borrador(borrador_id, borrador)
                    _terminar_lectura(borrador_id, borrador, [[texto_digital]])
                elif imagenes:  # escaneo o foto: se guardan las páginas y se leen por pasos
                    os.makedirs(CARPETA_BORRADORES, exist_ok=True)
                    for numero, imagen in enumerate(imagenes):
                        imagen.convert("L").save(_ruta_pagina(borrador_id, numero), format="PNG")
                    borrador.update(estado="leyendo", paginas=len(imagenes),
                                    textos=[[None] * len(imagenes) for _ in PASADAS])
                    guardar_borrador(borrador_id, borrador)
                else:
                    guardar_borrador(borrador_id, borrador)
                return redirect(url_for("factura_revisar", borrador_id=borrador_id))

    return render_template(
        "factura_importar.html", datos=datos, errores=errores, total_catalogo=total_catalogo,
        actualizado=actualizado, lector_disponible=tesseract_disponible(),
    )


@app.route("/inventario/facturas/borrador/<borrador_id>", methods=["GET", "POST"])
@admin_requerido
def factura_revisar(borrador_id):
    borrador = leer_borrador(borrador_id)
    if borrador is None:
        flash("Ese borrador ya no existe (se guardó, se descartó o pasaron más de 3 días). Vuelve a importar la factura.", "error")
        return redirect(url_for("facturas"))

    if request.method == "POST":
        accion = request.form.get("accion", "revisar")
        if borrador.get("estado") == "leyendo" and accion != "descartar":
            return redirect(url_for("factura_revisar", borrador_id=borrador_id))
        if accion == "descartar":
            borrar_borrador(borrador_id)
            flash("Importación descartada. No se guardó nada.", "success")
            return redirect(url_for("facturas"))
        anteriores = borrador["filas"]
        nuevas = leer_filas_del_formulario()
        for i, fila in enumerate(nuevas):  # conserva lo que se leyó, para mostrar sus avisos
            if i < len(anteriores):
                for clave in ("avisos", "texto_leido", "original", "nombre_factura"):
                    if clave in anteriores[i]:
                        fila[clave] = anteriores[i][clave]
        if accion == "agregar" and len(nuevas) < MAX_FILAS_FACTURA:
            nuevas.append({"referencia": "", "tono": "", "nombre": "", "cantidad": "", "costo": "", "precio": ""})
        borrador["filas"] = nuevas
        total_texto = request.form.get("total_factura", "").strip()
        borrador["total_factura"] = interpretar_valor(total_texto) if total_texto else None
        guardar_borrador(borrador_id, borrador)
        if accion == "guardar":
            filas, resumen = preparar_revision(borrador)
            if resumen["errores"]:
                flash("Hay líneas con errores (en rojo). Corrígelas o quítalas antes de guardar.", "error")
            elif not resumen["lineas"]:
                flash("No hay líneas para guardar.", "error")
            elif not resumen["cuadra"] and request.form.get("confirmar_total") != "1":
                flash("La suma de las líneas no coincide con el total de la factura. Revisa o marca «Guardar aunque no coincida».", "error")
            else:
                return guardar_factura(borrador_id, borrador, filas)
        return redirect(url_for("factura_revisar", borrador_id=borrador_id))

    if borrador.get("estado") == "leyendo":
        textos = borrador["textos"]
        return render_template(
            "factura_leyendo.html", borrador=borrador, borrador_id=borrador_id,
            hechos=sum(1 for pasada in textos for t in pasada if t is not None),
            total_pasos=sum(len(pasada) for pasada in textos),
        )
    filas, resumen = preparar_revision(borrador)
    return render_template("factura_revisar.html", borrador=borrador, borrador_id=borrador_id,
                           filas=filas, resumen=resumen, max_filas=MAX_FILAS_FACTURA)


def guardar_factura(borrador_id, borrador, filas):
    """Guarda la factura en UNA transacción: crea los productos nuevos y suma unidades a los existentes."""
    factura = FacturaCompra(
        proveedor=PROVEEDOR_PRINCIPAL, numero=borrador["numero"], fecha=date.fromisoformat(borrador["fecha"]),
        usuario_id=current_user.id,
    )
    db.session.add(factura)
    try:
        db.session.flush()
    except IntegrityError:
        db.session.rollback()
        flash(f"La factura {borrador['numero']} ya fue cargada. No se guardó de nuevo.", "error")
        return redirect(url_for("facturas"))

    nuevos = actualizados = reactivados = unidades = total = 0
    nota = f"Factura {factura.numero}"
    for f in filas:
        if f.get("omitir"):
            continue
        cantidad = interpretar_existencias(str(f["cantidad"]))
        costo = interpretar_valor(str(f["costo"]))
        producto = Producto.query.filter(
            Producto.referencia == f["referencia"], func.lower(Producto.tono) == _clave_tono(f["tono"])
        ).first()
        if producto is None:
            producto = Producto(
                nombre=f["nombre"][:120], valor=interpretar_valor(str(f["precio"])), descripcion="",
                referencia=f["referencia"], tono=f["tono"], categoria=f.get("categoria") or "",
                costo=costo, imagen_url=f.get("imagen_url"), color_tono=f.get("color_hex"), existencias=0, activo=True,
            )
            db.session.add(producto)
            db.session.flush()
            nuevos += 1
        else:
            if not producto.activo:
                producto.activo = True
                reactivados += 1
            producto.costo = costo  # queda el costo de la compra más reciente
            if not producto.imagen and not producto.imagen_url and f.get("imagen_url"):
                producto.imagen_url = f["imagen_url"]
            if not producto.color_tono and f.get("color_hex"):
                producto.color_tono = f["color_hex"]
            actualizados += 1
        saldo = _mover_stock(producto.id, cantidad, "compra", nota, current_user.id,
                             factura_id=factura.id, costo_unitario=costo)
        if saldo is None:
            db.session.rollback()
            flash(f"{producto.nombre_completo} superaría el máximo de {formato_miles(MAX_EXISTENCIAS)} unidades. "
                  "No se guardó la factura.", "error")
            return redirect(url_for("factura_revisar", borrador_id=borrador_id))
        factura.detalles.append(FacturaCompraDetalle(
            producto_id=producto.id, referencia=f["referencia"], tono=f["tono"], nombre=f["nombre"][:120],
            cantidad=cantidad, costo_unitario=costo,
        ))
        unidades += cantidad
        total += cantidad * costo
    factura.unidades, factura.total = unidades, total
    db.session.commit()
    borrar_borrador(borrador_id)
    mensaje = (f"Factura {factura.numero} guardada: {unidades} unidades por {formato_pesos(total)}. "
               f"{nuevos} productos nuevos y {actualizados} actualizados")
    mensaje += f" ({reactivados} volvieron al menú)." if reactivados else "."
    flash(mensaje, "success")
    return redirect(url_for("factura_detalle", factura_id=factura.id))


@app.errorhandler(CSRFError)
def csrf_invalido(_error):
    return render_template("400.html"), 400


@app.errorhandler(403)
def sin_permiso(_error):
    return render_template("403.html"), 403


@app.errorhandler(413)
def peticion_muy_grande(_error):
    flash("El archivo supera el tamaño permitido (fotos hasta 2 MB, facturas hasta 12 MB). Elige uno más liviano.", "error")
    return redirect(request.url)


if __name__ == "__main__":
    # Para desarrollar con recarga automática: $env:FLASK_DEBUG="1"  (nunca en un servidor público)
    app.run(debug=os.environ.get("FLASK_DEBUG") == "1")

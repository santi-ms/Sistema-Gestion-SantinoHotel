from fastapi import FastAPI, HTTPException, Depends, status, Query, Header
from fastapi.security import OAuth2PasswordBearer, OAuth2PasswordRequestForm
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from fastapi import Request, UploadFile, File
from app.services.receipt_service import scan_receipt, MAX_IMAGE_BYTES, IMAGE_TYPES
from fastapi.encoders import jsonable_encoder
from sqlmodel import SQLModel, Field, Session, select, create_engine, text
from sqlalchemy import func, Column, DateTime, event
from passlib.context import CryptContext
from jose import JWTError, jwt
from datetime import datetime, timedelta, timezone
from typing import Optional, List
from enum import Enum
from pydantic import BaseModel, validator
import json
from collections import defaultdict
import os
import re

app = FastAPI()

# Configuración de CORS
# En producción, especificar explícitamente los orígenes permitidos
ALLOWED_ORIGINS_STR = os.getenv(
    "ALLOWED_ORIGINS",
    "https://hotel-santino-frontend.vercel.app,http://localhost:5173,http://localhost:3000"
)

# Limpiar y procesar orígenes (eliminar espacios y filtrar vacíos)
ALLOWED_ORIGINS = [
    origin.strip() 
    for origin in ALLOWED_ORIGINS_STR.split(",") 
    if origin.strip()
]

# Agregar orígenes por defecto si no están presentes
DEFAULT_ORIGINS = [
    "https://hotel-santino-frontend.vercel.app",
    "http://localhost:5173",
    "http://localhost:3000"
]

for origin in DEFAULT_ORIGINS:
    if origin not in ALLOWED_ORIGINS:
        ALLOWED_ORIGINS.append(origin)

print(f"🌐 [CORS] Orígenes permitidos: {ALLOWED_ORIGINS}")

app.add_middleware(
    CORSMiddleware,
    allow_origins=ALLOWED_ORIGINS,  # Orígenes específicos permitidos
    allow_credentials=True,
    allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=["*"],
    expose_headers=["*"],
)


def _cabeceras_cors(request: "Request") -> dict:
    """Cabeceras CORS para una respuesta que no pasa por el middleware."""
    origen = request.headers.get("origin")
    if origen and origen in ALLOWED_ORIGINS:
        return {
            "Access-Control-Allow-Origin": origen,
            "Access-Control-Allow-Credentials": "true",
        }
    return {}


@app.exception_handler(Exception)
async def manejar_error_no_atrapado(request: "Request", exc: Exception):
    """Devuelve los errores inesperados CON cabeceras CORS.

    Sin esto, un error no atrapado sale por el manejador de Starlette, que está
    por FUERA del middleware de CORS. El navegador recibe un 500 sin esas
    cabeceras, no puede leerlo, y lo reporta como "Network Error" — que fue
    exactamente lo que ocultó una columna faltante en la tabla de gastos
    durante todo un diagnóstico.

    El error se sigue registrando entero en los logs; al frontend va el tipo y
    el mensaje, que es lo que hace falta para saber qué mirar.
    """
    import traceback
    print(f"💥 [Error] {request.method} {request.url.path}: {type(exc).__name__}: {exc}")
    traceback.print_exc()

    return JSONResponse(
        status_code=500,
        content={
            "detail": f"{type(exc).__name__}: {exc}",
            "ruta": request.url.path,
        },
        headers=_cabeceras_cors(request),
    )


# 1) Toma la URL de Postgres que pusiste en las variables de Railway.
# 2) Si la variable no existe (por ejemplo, corriendo local), sigue usando SQLite.
# NOTA: En Railway, DATABASE_URL se configura automáticamente al agregar PostgreSQL
DATABASE_URL = os.getenv("DATABASE_URL", "sqlite:///hotel.db")

# 3) Railway obliga a usar SSL en Postgres, así que le pasamos sslmode=require
engine = create_engine(
    DATABASE_URL,
    echo=False,
    connect_args={"sslmode": "require"} if DATABASE_URL.startswith("postgres") else {}
)


# SECRET_KEY: En producción, usar variable de entorno. En desarrollo local, usar valor por defecto.
# IMPORTANTE: Cambiar en producción por seguridad
SECRET_KEY = os.getenv("SECRET_KEY", "clave-secreta-desarrollo-local-cambiar-en-produccion")
ALGORITHM = "HS256"
ACCESS_TOKEN_EXPIRE_MINUTES = 120

pwd_context = CryptContext(schemes=["bcrypt"], deprecated="auto")
oauth2_scheme = OAuth2PasswordBearer(tokenUrl="login")

# ─────────── CONFIGURACIÓN DE ZONA HORARIA ───────────
# Zona horaria de Argentina (UTC-3)
ARGENTINA_TZ = timezone(timedelta(hours=-3))

# ─────────── COBRADO vs FACTURADO ───────────
# El panel informaba como ingreso el total de cada reserva no cancelada, sin
# importar si esa plata había entrado. Una reserva del bot que nadie pagó
# sumaba igual. Estos dos conjuntos separan una cosa de la otra.

# El huésped todavía no puso nada.
ESTADOS_SIN_COBRO = {
    "PENDIENTE_SEÑA", "Seña Pendiente", "Seña Pendiente Verificación",
    "Cancelado",
}

# Entró la seña, falta el saldo.
ESTADOS_SOLO_SEÑA = {"Seña Recibida", "PAGADO_SEÑA"}

# Entró todo.
ESTADOS_COBRO_COMPLETO = {"Pagado Completo"}


_ESTADOS_NO_METODO = {
    "Seña Recibida", "Seña Pendiente", "Pagado Completo", "Cancelado",
    "Seña Pendiente Verificación",
    "PENDIENTE_SEÑA", "PAGADO_SEÑA",
    # Lo escribía el cierre de estadías anterior, pisando el medio de pago real.
    "Checkout Automático", "checkout_manual",
}


# Los cuatro estados en que puede estar el cobro de una reserva. Son pocos a
# propósito: cada variante histórica de `forma_pago` cae en uno de estos.
PAGO_PENDIENTE = "Pendiente"
PAGO_SEÑA = "Seña recibida"
PAGO_COMPLETO = "Pagado"
PAGO_SIN_REGISTRAR = "Sin registrar"

# Medios de pago de verdad. Lo que no está acá y no es un estado conocido se
# trata igual que un medio, para no perder un medio nuevo que alguien cargue.
_ESTADOS_CONOCIDOS = (
    ESTADOS_SIN_COBRO | ESTADOS_SOLO_SEÑA | ESTADOS_COBRO_COMPLETO | _ESTADOS_NO_METODO
    | {"Pendiente - Reserva Web", "pendiente"}
)


def derivar_estado_de_pago(forma_pago: Optional[str]) -> str:
    """Traduce el `forma_pago` histórico al estado de cobro que representa.

    Reproduce exactamente lo que `monto_cobrado_de_reserva` venía deduciendo,
    para que separar los campos no mueva ni un peso de los informes:

      - vacío                       -> sin registrar (cuenta la seña)
      - un estado de "no cobrado"   -> pendiente     (cuenta cero)
      - un estado de seña           -> seña recibida (cuenta la seña)
      - cualquier otra cosa         -> pagado        (cuenta el total)

    Esa última rama incluye los medios de pago: cargar "efectivo" siempre
    significó que la reserva estaba paga.
    """
    valor = (forma_pago or "").strip()
    if not valor:
        return PAGO_SIN_REGISTRAR
    if valor in ESTADOS_SIN_COBRO or valor in {"Pendiente - Reserva Web", "pendiente"}:
        return PAGO_PENDIENTE
    if valor in ESTADOS_SOLO_SEÑA:
        return PAGO_SEÑA
    return PAGO_COMPLETO


def estado_de_pago_de(reserva) -> str:
    """En qué estado está el cobro. Prefiere la columna nueva y, si todavía no
    está cargada, lo deduce del campo viejo."""
    guardado = (getattr(reserva, "estado_pago", None) or "").strip()
    if guardado:
        return guardado
    return derivar_estado_de_pago(getattr(reserva, "forma_pago", None))


def medio_de_pago_de(reserva) -> Optional[str]:
    """Cómo pagó: efectivo, transferencia, etc. None si lo que hay guardado es
    un estado y no un medio.

    Es la mitad que el gráfico de formas de pago necesita. Antes mezclaba las
    dos y mostraba "Seña Pendiente" como si fuera una manera de pagar.
    """
    valor = (getattr(reserva, "forma_pago", None) or "").strip()
    if not valor or valor in _ESTADOS_CONOCIDOS:
        return None
    return valor


def monto_cobrado_de_reserva(reserva) -> float:
    """Cuánta plata de esta reserva entró efectivamente.

    Mira el estado del cobro, que ahora vive en su propio campo en vez de
    deducirse de `forma_pago`:

      - Pendiente      -> 0
      - Seña recibida  -> la seña
      - Pagado         -> el total
      - Sin registrar  -> la seña, que es lo único que consta que entró

    Cargar un medio de pago real ("efectivo") cuenta como pagado: así es como
    el panel registra una reserva ya saldada.
    """
    total = reserva.total_estadia or 0
    seña = reserva.seña or 0

    if (reserva.estado or "").strip().lower() == "cancelada":
        return 0.0

    estado = estado_de_pago_de(reserva)

    if estado == PAGO_PENDIENTE:
        return 0.0
    if estado == PAGO_COMPLETO:
        return float(total)

    # Seña recibida o sin registrar: lo único que consta es la seña.
    return float(min(seña, total))


def monto_cobrado_de_pedido(pedido) -> float:
    """Un pedido cobrado es el que está PAGADO.

    El pendiente ya está consumido y facturado, pero la plata no entró. El
    dato estaba en `estado` desde siempre y los reportes lo ignoraban.
    """
    return float(pedido.monto or 0) if (pedido.estado or "").strip().upper() == "PAGADO" else 0.0


def pedido_cuenta_como_ingreso(pedido) -> bool:
    """Un pedido suma a los ingresos salvo que esté cancelado.

    Único lugar donde se decide esto. Antes el criterio estaba escrito cuatro
    veces y había divergido: /analytics/detalle-diario y /finanzas/ingresos
    descartaban los cancelados, pero /analytics/dashboard y
    /analytics/ingresos-por-dia los sumaban igual. Para el mismo día, el número
    grande del panel no coincidía con la tabla del detalle diario.

    La comparación es tolerante a None, "" y mayúsculas porque el estado se
    escribió desde varios lugares a lo largo del tiempo.
    """
    return (getattr(pedido, "estado", None) or "").strip().upper() != "CANCELADO"


def reserva_cuenta_como_ingreso(reserva) -> bool:
    """Una reserva suma a los ingresos salvo que esté cancelada."""
    return (getattr(reserva, "estado", None) or "").strip().lower() != "cancelada"


def fecha_para_sql(fecha):
    """Prepara un datetime para usarlo como parámetro de una query cruda.

    Las columnas datetime se guardan SIN timezone (hora de pared argentina).
    El ORM ya adapta los parámetros a ese formato, pero en las queries de
    `text()` el datetime va directo al driver: con timezone, SQLite lo
    serializa como "2026-04-10 00:00:00-03:00" y lo compara como texto contra
    el "2026-04-10 00:00:00.000000" guardado. Como "-" ordena antes que ".",
    una salida y una entrada el MISMO DÍA se leían como solape y la habitación
    quedaba bloqueada — justo la rotación más común de un hotel.

    Postgres castea el parámetro a timestamp y descarta el offset, así que ahí
    la comparación daba bien; esto hace que los dos motores coincidan.
    """
    if fecha is None:
        return None
    if fecha.tzinfo is not None:
        fecha = fecha.astimezone(ARGENTINA_TZ).replace(tzinfo=None)
    return fecha


def formatear_pesos(monto) -> str:
    """Formatea un monto en pesos con la convención argentina: $1.234.567

    El formato de Python (`f"{x:,.0f}"`) usa la coma como separador de miles,
    que acá se lee como separador decimal: "$50,000" para un huésped argentino
    son cincuenta pesos, no cincuenta mil. Es el mismo criterio que usa
    `formatARS` en el frontend (utils/moneda.js).
    """
    try:
        return f"${float(monto):,.0f}".replace(",", ".")
    except (TypeError, ValueError):
        return "$0"


def obtener_fecha_argentina():
    """Obtiene la fecha y hora actual en zona horaria de Argentina"""
    # Usar UTC como base y convertir a Argentina para evitar problemas cuando el servidor está en otra zona horaria
    ahora_utc = datetime.now(timezone.utc)
    return ahora_utc.astimezone(ARGENTINA_TZ)

def convertir_a_argentina(fecha_utc):
    """Convierte una fecha UTC a zona horaria de Argentina"""
    if fecha_utc.tzinfo is None:
        fecha_utc = fecha_utc.replace(tzinfo=timezone.utc)
    return fecha_utc.astimezone(ARGENTINA_TZ)

def normalizar_fecha_argentina(fecha):
    """Devuelve la fecha en hora de Argentina.

    Con las columnas en timestamptz, Postgres devuelve siempre un datetime CON
    zona horaria: convertirlo es exacto y no hay nada que asumir.

    El caso naive es un fallback para SQLite (que ignora el flag de zona y
    devuelve datetimes pelados) y para filas anteriores a la migración
    003_timestamptz. En los dos casos el valor está medido en UTC. En
    producción, después de la migración, esta rama no se usa.

    Esta asunción silenciosa es justamente la que hacía que un pedido de las
    21:30 apareciera al día siguiente: el motivo de que las columnas ahora
    lleven la zona encima.
    """
    if fecha is None:
        return None
    if fecha.tzinfo is None:
        return fecha.replace(tzinfo=timezone.utc).astimezone(ARGENTINA_TZ)
    return fecha.astimezone(ARGENTINA_TZ)


def dia_argentina(fecha):
    """Día calendario argentino (date) de un timestamp de la BD.

    Delega en `normalizar_fecha_argentina` a propósito: agrupar por día y
    mostrar la hora tienen que usar la MISMA interpretación. Cuando cada una
    tenía la suya, un pedido se mostraba con una hora y se contabilizaba en
    otro día.
    """
    normalizada = normalizar_fecha_argentina(fecha)
    return normalizada.date() if normalizada else None


def columna_fecha(*, nullable: bool = False) -> Column:
    """Columna de fecha CON zona horaria (timestamptz en Postgres).

    Sin zona, el valor guardado no dice en qué zona está medido y el código
    tiene que asumirlo: asumir mal corre las fechas un día entero. Con
    timestamptz, Postgres guarda el instante y devuelve un datetime con
    tzinfo, así que no queda nada que adivinar — ni acá, ni en una consulta
    suelta, ni en cualquier herramienta que lea la base más adelante.

    SQLite (que se usa en los tests) ignora el flag y devuelve datetimes sin
    zona; por eso `normalizar_fecha_argentina` mantiene un fallback, que en
    producción no se usa nunca.
    """
    return Column(DateTime(timezone=True), nullable=nullable)


# ─────────── MODELOS ACTUALIZADOS ───────────
class Rol(str, Enum):
    dueño = "dueño"
    empleado = "empleado"

class Usuario(SQLModel, table=True):
    id: Optional[int] = Field(default=None, primary_key=True)
    email: str
    contraseña: str
    rol: Rol

class Habitacion(SQLModel, table=True):
    id: Optional[int] = Field(default=None, primary_key=True)
    numero: int
    tipo: str
    precio: Optional[float] = None  # Precio fijo; rige cuando el modo es "fijo"
    precio_minimo: Optional[float] = None  # Piso del rango; rige cuando el modo es "dinamico"
    precio_maximo: Optional[float] = None  # Techo del rango, con el hotel lleno
    # Lo que se le descuenta por noche a quien paga por transferencia.
    descuento_transferencia: Optional[float] = None
    capacidad: Optional[int] = 2
    descripcion: Optional[str] = None

class Cliente(SQLModel, table=True):
    id: Optional[int] = Field(default=None, primary_key=True)
    nombre: str
    dni: str
    celular: str
    patente: Optional[str] = None

class Reserva(SQLModel, table=True):
    id: Optional[int] = Field(default=None, primary_key=True)
    cliente_id: int
    habitacion_id: int
    fecha_checkin: datetime = Field(sa_column=columna_fecha())
    fecha_checkout: datetime = Field(sa_column=columna_fecha())
    seña: float
    total_estadia: float
    # `forma_pago` guarda históricamente DOS cosas distintas: a veces el medio
    # ("efectivo", "transferencia") y a veces el estado ("Seña Recibida").
    # `estado_pago` separa la segunda. No se toca `forma_pago` para no perder
    # datos: los lectores usan las funciones de más abajo.
    forma_pago: str
    estado_pago: Optional[str] = None
    nombre_huesped: Optional[str] = None
    origen: Optional[str] = None  # "whatsapp", "web", "gestion", etc.
    estado: str = "activa"  # "activa", "completada", "cancelada"
    # Se cobra un extra por mascota desde siempre, pero el dato se tiraba: la
    # reserva llegaba sin ninguna señal de que venía un perro.
    mascota: bool = False

@event.listens_for(Reserva, "before_insert")
@event.listens_for(Reserva, "before_update")
def _mantener_estado_de_pago(mapper, connection, reserva):
    """Mantiene `estado_pago` al día en cada alta y cada edición.

    Se hace con un disparador y no en cada endpoint porque hay más de diez
    lugares que escriben `forma_pago` —el panel, la web, el bot, la
    confirmación de seña, el cierre de estadías— y alcanzaba con olvidarse de
    uno para que el estado quedara viejo y los informes mintieran. Acá no se
    puede olvidar ninguno.

    Hoy el estado se deriva del campo viejo. El día que el panel cargue el
    medio y el estado por separado, este disparador sale.
    """
    reserva.estado_pago = derivar_estado_de_pago(reserva.forma_pago)


class Pedido(SQLModel, table=True):
    id: Optional[int] = Field(default=None, primary_key=True)
    detalle: str  # Almacena JSON con los items
    monto: float
    habitacion_id: Optional[int] = None
    externo: bool = False
    forma_pago: Optional[str] = None  # Se define al cobrar (si está pendiente puede ser None)
    estado: str = "PENDIENTE"  # PENDIENTE | PAGADO | CANCELADO
    pagado_at: Optional[datetime] = Field(default=None, sa_column=columna_fecha(nullable=True))
    fecha: datetime = Field(default_factory=obtener_fecha_argentina, sa_column=columna_fecha())

# Categorías de gasto. Sin esto, un gasto era sólo descripción y monto: se
# podía cargar, pero no saber en qué se va la plata.
CATEGORIAS_GASTO = [
    "proveedores",
    "sueldos",
    "servicios",
    "mantenimiento",
    "insumos",
    "impuestos",
    "otros",
]
CATEGORIA_GASTO_POR_DEFECTO = "otros"


class GastoAdicional(SQLModel, table=True):
    id: Optional[int] = Field(default=None, primary_key=True)
    habitacion_id: Optional[int] = None  # Opcional: solo si el gasto es específico de una habitación
    descripcion: str
    monto: float
    # Los gastos anteriores a esta columna quedan en NULL y se leen como "otros".
    categoria: Optional[str] = Field(default=CATEGORIA_GASTO_POR_DEFECTO, index=True)
    forma_pago: Optional[str] = None
    fecha: datetime = Field(sa_column=columna_fecha())

class ConfiguracionSistema(SQLModel, table=True):
    """Ajustes del hotel que no pertenecen a ninguna habitación ni reserva.

    Hoy guarda uno solo: qué modo de precio rige. Es una tabla clave-valor
    porque la alternativa —una columna repetida en cada habitación— fue
    justamente lo que permitió que distintas habitaciones quedaran en modos
    distintos sin que nadie lo decidiera.
    """
    clave: str = Field(primary_key=True)
    valor: str


class Actividad(SQLModel, table=True):
    id: Optional[int] = Field(default=None, primary_key=True)
    titulo: str
    descripcion: Optional[str] = None
    estado: str = "pendiente"  # pendiente, en_progreso, completada
    prioridad: str = "media"  # baja, media, alta
    fecha_creacion: datetime = Field(default_factory=obtener_fecha_argentina, sa_column=columna_fecha())
    fecha_vencimiento: Optional[datetime] = Field(default=None, sa_column=columna_fecha(nullable=True))
    creado_por: int  # ID del usuario que creó la actividad
    asignado_a: Optional[int] = None  # ID del usuario asignado (opcional)

class Stock(SQLModel, table=True):
    id: Optional[int] = Field(default=None, primary_key=True)
    nombre_producto: str  # Nombre del producto (ej: "Coca Cola 350ml")
    categoria: str  # "bebidas" o "comidas"
    cantidad: int = 0  # Cantidad en stock
    cantidad_minima: int = 0  # Cantidad mínima antes de alertar
    fecha_actualizacion: datetime = Field(default_factory=obtener_fecha_argentina, sa_column=columna_fecha())

class ChatSession(SQLModel, table=True):
    id: Optional[int] = Field(default=None, primary_key=True)
    phone: str = Field(unique=True, index=True)  # Número de WhatsApp (wa_id)
    estado: str = Field(default="INICIO")  # Estados del chatbot
    checkin: Optional[str] = None  # Fecha checkin en formato YYYY-MM-DD
    checkout: Optional[str] = None  # Fecha checkout en formato YYYY-MM-DD
    personas: Optional[int] = None
    mascota: Optional[bool] = None
    reserva_id: Optional[int] = None  # ID de reserva si se crea
    bot_pausado: bool = Field(default=False)
    updated_at: datetime = Field(default_factory=obtener_fecha_argentina, sa_column=columna_fecha())

class MovimientoStock(SQLModel, table=True):
    id: Optional[int] = Field(default=None, primary_key=True)
    stock_id: int  # ID del producto
    # Pedido que originó el movimiento, si vino de uno. Es lo que permite
    # revertir exactamente lo que se descontó cuando el pedido se cancela,
    # se borra o se edita — en vez de volver a adivinar por nombre.
    pedido_id: Optional[int] = Field(default=None, index=True)
    tipo: str  # "entrada", "salida", "ajuste", "venta", "devolucion"
    cantidad_anterior: int
    cantidad_nueva: int
    diferencia: int  # Positivo para entradas, negativo para salidas
    motivo: Optional[str] = None  # Motivo del movimiento
    usuario_id: Optional[int] = None  # ID del usuario que hizo el movimiento
    fecha: datetime = Field(default_factory=obtener_fecha_argentina, sa_column=columna_fecha())

# ─────────── MODELOS PARA ITEMS MÚLTIPLES ───────────
class ItemPedido(BaseModel):
    descripcion: str
    cantidad: int
    precio: float

class PedidoConItems(BaseModel):
    items: List[ItemPedido]
    habitacion_id: Optional[int] = None
    externo: bool = False
    # Si el pedido se guarda como pendiente, forma_pago puede ser None/"" y estado se setea a PENDIENTE
    forma_pago: Optional[str] = None
    estado: Optional[str] = None  # PENDIENTE | PAGADO

class PedidoRespuesta(BaseModel):
    id: int
    items: List[ItemPedido]
    monto: float
    habitacion_id: Optional[int]
    externo: bool
    forma_pago: Optional[str] = None
    estado: Optional[str] = None
    pagado_at: Optional[datetime] = None
    fecha: datetime

class PedidoCobrarEntrada(BaseModel):
    forma_pago: str  # efectivo | tarjeta | transferencia | etc.

class GastoAdicionalEntrada(BaseModel):
    habitacion_id: Optional[int] = None  # Opcional: puede ser None, 0, o un número válido
    descripcion: str
    monto: float
    categoria: Optional[str] = None
    forma_pago: Optional[str] = None
    
    @validator('habitacion_id', pre=True)
    def parse_habitacion_id(cls, v):
        # Aceptar None, 0, "", o cualquier valor que pueda convertirse a int
        if v is None or v == "" or v == 0:
            return None
        try:
            return int(v)
        except (ValueError, TypeError):
            return None


# ─────────── MODELOS PARA RESERVAS ───────────
class ReservaEntrada(BaseModel):
    habitacion_id: int
    nombre_huesped: str
    precio: float
    seña: float = 0
    forma_pago: str = "pendiente"
    fecha_checkin: datetime
    fecha_checkout: datetime
    mascota: bool = False

class ReservaActualizar(BaseModel):
    habitacion_id: Optional[int] = None
    nombre_huesped: Optional[str] = None
    precio: Optional[float] = None
    seña: Optional[float] = None
    forma_pago: Optional[str] = None
    fecha_checkin: Optional[datetime] = None
    fecha_checkout: Optional[datetime] = None

class ActualizarPagoEntrada(BaseModel):
    forma_pago: str

# ─────────── MODELO PARA RESERVAS WEB (ACTUALIZADO) ───────────
class ReservaWeb(BaseModel):
    firstName: str
    lastName: str
    email: str
    phone: str
    checkin: str  # formato: "2025-01-15"
    checkout: str # formato: "2025-01-16"
    roomType: str
    guests: int
    requests: Optional[str] = None
    pet: bool = False
    dni: Optional[str] = None  # DNI del cliente (si se solicita en el formulario web)
    # NUEVOS CAMPOS PARA MANEJAR LA SEÑA
    tipoPago: Optional[str] = "transferencia"  # Tipo de pago desde el frontend
    montoSeña: Optional[float] = None  # Monto de la seña calculado en el frontend

# ─────────── MODELO PARA SISTEMA DE GESTIÓN ───────────
class ReservaGestion(BaseModel):
    # Datos del cliente
    nombre_completo: str
    dni: str
    celular: str
    patente: Optional[str] = None
    cantidad_personas: int
    
    # Datos de la reserva
    habitacion_id: int
    fecha_ingreso: str  # formato: "dd/mm/aaaa"
    fecha_egreso: str   # formato: "dd/mm/aaaa"
    precio_total: float  # Mantenemos para compatibilidad
    seña: float
    forma_pago: str
    
    # Nuevos campos opcionales para dos precios
    precio_lista: Optional[float] = None  # Precio de lista
    precio_efectivo: Optional[float] = None  # Precio con descuento en efectivo
    
    # NUEVO: Campo para mascotas
    mascota: bool = False
    observaciones_mascota: Optional[str] = None  # Para notas adicionales sobre la mascota

# ─────────── MODELOS PARA ENDPOINTS DE WHATSAPP BOT ───────────
class DisponibilidadInteligenteEntrada(BaseModel):
    checkin: str  # formato: "YYYY-MM-DD"
    checkout: str  # formato: "YYYY-MM-DD"
    personas: int
    mascota: bool = False
    exclude_habitacion_ids: Optional[List[int]] = []  # IDs a excluir (para búsquedas de múltiples habitaciones)

class ReservaBotEntrada(BaseModel):
    nombre_completo: str
    dni: str
    celular: str
    patente: Optional[str] = None
    cantidad_personas: int
    habitacion_id: int
    fecha_ingreso: str  # formato: "YYYY-MM-DD"
    fecha_egreso: str   # formato: "YYYY-MM-DD"
    mascota: bool = False
    observaciones_mascota: Optional[str] = None
    precio_override: Optional[float] = None  # precio acordado por el bot (ej. tarifa 1 persona, tarifa trabajo)

class ActualizarSenaBotEntrada(BaseModel):
    reserva_id: int
    estado: str
    monto_detectado: Optional[float] = None
    banco_origen: Optional[str] = None
    titular_origen: Optional[str] = None
    fecha_transferencia: Optional[str] = None
    comprobante_url: Optional[str] = None
    observaciones_bot: Optional[str] = None

# ─────────── SCHEMAS PARA BOT DE WHATSAPP ───────────
class BotMessageIn(BaseModel):
    from_field: str = Field(alias="from")  # Número de WhatsApp
    text: str

class BotMessageOut(BaseModel):
    reply: Optional[str] = None
    action: Optional[str] = None  # Acción opcional (ej: "PAUSADO", "PEDIR_CHECKIN")

# ─────────── MIGRACIÓN AUTOMÁTICA DE FECHAS A timestamptz ───────────
# Columnas de "cuándo pasó algo". Nunca pueden tener fecha futura, y de eso
# depende la detección de abajo. `reserva.fecha_checkin` queda afuera a
# propósito: una reserva SÍ puede ser para el mes que viene.
COLUMNAS_DE_EVENTO = [
    ("pedido", "fecha"),
    ("pedido", "pagado_at"),
    ("gastoadicional", "fecha"),
    ("actividad", "fecha_creacion"),
    ("stock", "fecha_actualizacion"),
    ("chatsession", "updated_at"),
    ("movimientostock", "fecha"),
]

COLUMNAS_A_MIGRAR = [
    ("reserva", "fecha_checkin"),
    ("reserva", "fecha_checkout"),
    ("pedido", "fecha"),
    ("pedido", "pagado_at"),
    ("gastoadicional", "fecha"),
    ("actividad", "fecha_creacion"),
    ("actividad", "fecha_vencimiento"),
    ("stock", "fecha_actualizacion"),
    ("chatsession", "updated_at"),
    ("movimientostock", "fecha"),
]


def decidir_si_migrar(max_evento, ahora_utc, ahora_ar):
    """¿Se puede PROBAR que lo guardado está en UTC? (decisión, motivo)

    El razonamiento es por descarte, no por estimación: una columna de evento
    nunca puede contener una fecha futura. Si el valor más nuevo es POSTERIOR
    a la hora argentina de ahora, entonces no puede estar medido en hora
    argentina — sería del futuro. Sólo queda UTC.

    Requiere actividad en las últimas 3 horas. Si no la hay, no se puede
    probar nada y NO se migra: se reintenta en el próximo arranque. Nunca se
    adivina, porque migrar con la zona equivocada corre todos los datos.
    """
    if max_evento is None:
        return False, "no hay registros con fecha para comparar"

    if max_evento > ahora_utc + timedelta(minutes=5):
        return False, (
            f"hay fechas en el futuro (máxima: {max_evento}, ahora UTC: {ahora_utc}); "
            "no se puede determinar la zona de forma segura"
        )

    if max_evento > ahora_ar:
        return True, (
            f"el registro más nuevo ({max_evento}) es posterior a la hora argentina "
            f"actual ({ahora_ar}): no puede estar en hora argentina, está en UTC"
        )

    return False, (
        f"sin actividad en las últimas 3 horas (registro más nuevo: {max_evento}); "
        "no se puede probar la zona. Se reintenta en el próximo arranque"
    )


def migrar_fechas_a_timestamptz():
    """Convierte las columnas de fecha a timestamptz, si puede probarlo.

    Ver MIGRACION_FECHAS.md. Es idempotente y no corre en SQLite.

    Si no logra determinar la zona con certeza, NO toca nada y lo dice. El
    código funciona igual sin la migración (normalizar_fecha_argentina trata
    las fechas sin zona como UTC), así que no migrar no rompe nada: sólo deja
    el dato ambiguo un rato más.
    """
    if not DATABASE_URL.startswith("postgres"):
        return

    try:
        with engine.begin() as con:
            pendientes = con.execute(text("""
                SELECT table_name, column_name
                FROM information_schema.columns
                WHERE table_schema = 'public'
                  AND data_type = 'timestamp without time zone'
            """)).fetchall()
            pendientes = [(t, c) for t, c in pendientes if (t, c) in COLUMNAS_A_MIGRAR]

            if not pendientes:
                print("✅ [Fechas] Las columnas ya declaran zona horaria")
                return

            existentes = {
                (t, c) for t, c in con.execute(text("""
                    SELECT table_name, column_name FROM information_schema.columns
                    WHERE table_schema = 'public'
                """)).fetchall()
            }

            # Máximo global sobre las columnas de evento que existan
            partes = [
                f"SELECT MAX({col}) AS m FROM {tab}"
                for tab, col in COLUMNAS_DE_EVENTO
                if (tab, col) in existentes
            ]
            max_evento = None
            if partes:
                max_evento = con.execute(
                    text(f"SELECT MAX(m) FROM ({' UNION ALL '.join(partes)}) AS t")
                ).scalar()

            ahora_utc = con.execute(text("SELECT now() AT TIME ZONE 'UTC'")).scalar()
            ahora_ar = con.execute(text(
                "SELECT now() AT TIME ZONE 'America/Argentina/Buenos_Aires'"
            )).scalar()

            migrar, motivo = decidir_si_migrar(max_evento, ahora_utc, ahora_ar)
            if not migrar:
                print(f"⏸️  [Fechas] Migración pospuesta: {motivo}")
                print(f"    Quedan {len(pendientes)} columnas sin zona horaria. "
                      "El sistema funciona igual mientras tanto.")
                return

            print(f"🕐 [Fechas] Zona determinada: UTC — {motivo}")
            for tabla, columna in pendientes:
                con.execute(text(
                    f"ALTER TABLE {tabla} ALTER COLUMN {columna} "
                    f"TYPE timestamptz USING {columna} AT TIME ZONE 'UTC'"
                ))
                print(f"   ✅ {tabla}.{columna} -> timestamptz")
            print(f"✅ [Fechas] {len(pendientes)} columnas migradas")

    except Exception as e:
        # Nunca impedir el arranque por esto: sin migrar, el sistema anda igual.
        print(f"⚠️  [Fechas] No se pudo migrar (el sistema sigue funcionando): {e}")


@app.on_event("startup")
def sincronizar_columnas_faltantes():
    """Agrega a la base las columnas que los modelos declaran y no existen.

    Reemplaza la lista de ALTER TABLE escritos a mano que había acá. Esa lista
    tenía dos problemas, y los dos rompieron producción:

    1. Todos los ALTER compartían UNA transacción. El primero
       (`ADD COLUMN origen`, sin IF NOT EXISTS) falla siempre porque la columna
       ya existe, y en Postgres un statement fallido aborta la transacción: todo
       lo que venía después se ignoraba en silencio. Cualquier columna agregada
       a esa lista nunca llegaba a producción.

    2. Había que acordarse de sumar cada columna nueva a la lista. Agregar un
       campo al modelo y olvidarse del ALTER dejaba a la app pidiendo una
       columna inexistente: la consulta explota con UndefinedColumn, el endpoint
       devuelve 500 sin cabeceras CORS y el navegador lo muestra como
       "Network Error".

    Ahora las columnas salen de los propios modelos y cada ALTER va en su propia
    transacción, así una falla no arrastra a las demás.

    Las columnas se agregan siempre como NULLABLE, aunque el modelo las declare
    obligatorias: agregar una columna NOT NULL sin default a una tabla con
    datos falla, y perder el NOT NULL es mucho más barato que no aplicar la
    migración.
    """
    from sqlalchemy import inspect as inspeccionar

    try:
        inspector = inspeccionar(engine)
        tablas_existentes = set(inspector.get_table_names())
    except Exception as e:
        print(f"⚠️ [Esquema] No se pudo inspeccionar la base: {e}")
        return

    agregadas = 0
    for nombre_tabla, tabla in SQLModel.metadata.tables.items():
        if nombre_tabla not in tablas_existentes:
            continue  # create_all() la va a crear completa

        columnas_actuales = {c["name"] for c in inspector.get_columns(nombre_tabla)}

        for columna in tabla.columns:
            if columna.name in columnas_actuales:
                continue
            try:
                tipo = columna.type.compile(engine.dialect)
                with engine.begin() as con:
                    con.execute(text(
                        f'ALTER TABLE {nombre_tabla} ADD COLUMN {columna.name} {tipo}'
                    ))
                print(f"✅ [Esquema] {nombre_tabla}.{columna.name} ({tipo}) agregada")
                agregadas += 1
            except Exception as e:
                # Aislado: que falte una columna no impide agregar las otras.
                print(f"⚠️ [Esquema] No se pudo agregar {nombre_tabla}.{columna.name}: {e}")

        # Los índices de una columna agregada después no los crea create_all(),
        # que sólo actúa sobre tablas nuevas. checkfirst evita duplicarlos.
        for indice in tabla.indexes:
            try:
                indice.create(bind=engine, checkfirst=True)
            except Exception as e:
                print(f"⚠️ [Esquema] No se pudo crear el índice {indice.name}: {e}")

    if agregadas == 0:
        print("✅ [Esquema] Todas las columnas de los modelos existen en la base")


# Lista de precios por capacidad, acordada con el dueño en diciembre de 2026.
# Cada entrada es: capacidad -> (mínimo, máximo, descuento por noche si transfiere).
# La de 7 personas lleva el mismo rango que la de 6, por decisión del dueño.
LISTA_DE_PRECIOS_POR_CAPACIDAD = {
    2: (75000, 90000, 5000),
    3: (85000, 98000, 5000),
    4: (120000, 140000, 10000),
    5: (135000, 150000, 15000),
    6: (145000, 160000, 15000),
    7: (145000, 160000, 15000),
}
CLAVE_LISTA_PRECIOS = "lista_precios_aplicada"
VERSION_LISTA_PRECIOS = "2026-12-capacidad"


def completar_estado_de_pago():
    """Carga `estado_pago` en las reservas viejas, que lo tienen vacío.

    El disparador lo mantiene al día de acá en más, pero sólo corre cuando
    algo se escribe: las reservas que ya estaban quedarían sin el dato.
    Deriva el mismo valor que `estado_de_pago_de` deduciría, así que no
    cambia ningún número; sólo lo deja guardado y consultable.
    """
    try:
        with Session(engine) as db:
            pendientes = db.exec(
                select(Reserva).where(
                    (Reserva.estado_pago == None) | (Reserva.estado_pago == "")  # noqa: E711
                )
            ).all()
            if not pendientes:
                return {"completadas": 0}

            for reserva in pendientes:
                reserva.estado_pago = derivar_estado_de_pago(reserva.forma_pago)
                db.add(reserva)
            db.commit()

            print(f"✅ [Pagos] Estado de cobro completado en {len(pendientes)} reservas")
            return {"completadas": len(pendientes)}
    except Exception as e:
        # Nunca debe impedir que la app arranque.
        print(f"⚠️ [Pagos] No se pudo completar el estado de cobro: {e}")
        return {"completadas": 0, "error": str(e)}


def aplicar_lista_de_precios():
    """Carga la lista de precios por capacidad. Corre una sola vez.

    Hace falta porque desde acá no hay acceso a la base de producción, así que
    los precios no se pueden cargar a mano. Queda registrada en
    `configuracionsistema` con su versión: si el dueño después cambia un precio
    desde el panel, un redeploy no se lo pisa.

    No toca las habitaciones cuya capacidad no esté en la lista; las informa.
    """
    try:
        with Session(engine) as db:
            ya = db.get(ConfiguracionSistema, CLAVE_LISTA_PRECIOS)
            if ya and ya.valor == VERSION_LISTA_PRECIOS:
                print(f"ℹ️ [Precios] La lista {VERSION_LISTA_PRECIOS} ya estaba aplicada")
                return {"aplicada": False, "actualizadas": 0, "sin_lista": []}

            habitaciones = db.exec(select(Habitacion)).all()
            actualizadas, sin_lista = [], []

            for hab in habitaciones:
                tarifa = LISTA_DE_PRECIOS_POR_CAPACIDAD.get(hab.capacidad)
                if not tarifa:
                    sin_lista.append(hab.numero)
                    continue
                minimo, maximo, descuento = tarifa
                hab.precio_minimo = minimo
                hab.precio_maximo = maximo
                hab.descuento_transferencia = descuento
                # El precio fijo queda igual al piso del rango: así, si algún
                # día se pasa a modo fijo, el huésped no se encuentra con otro
                # número. Tener los dos campos en desacuerdo fue el problema.
                hab.precio = minimo
                db.add(hab)
                actualizadas.append(hab.numero)

            registro = ya or ConfiguracionSistema(clave=CLAVE_LISTA_PRECIOS, valor="")
            registro.valor = VERSION_LISTA_PRECIOS
            db.add(registro)
            db.commit()

            print(f"✅ [Precios] Lista {VERSION_LISTA_PRECIOS} aplicada a {len(actualizadas)} habitaciones")
            if sin_lista:
                print(f"⚠️ [Precios] Sin tarifa para su capacidad: habitaciones {sorted(sin_lista)}")
            return {"aplicada": True, "actualizadas": len(actualizadas), "sin_lista": sorted(sin_lista)}
    except Exception as e:
        # Nunca debe impedir que la app arranque.
        print(f"⚠️ [Precios] No se pudo aplicar la lista: {e}")
        return {"aplicada": False, "error": str(e)}


@app.on_event("startup")
def crear_tablas():
    """Deja la base al día con los modelos, sin tocar los datos.

    Orden: primero las tablas nuevas, después las columnas que falten, y por
    último la migración de fechas. Antes los ALTER corrían ANTES de create_all,
    o sea contra tablas que quizás todavía no existían.
    """
    try:
        with engine.connect() as connection:
            try:
                total = connection.execute(text("SELECT COUNT(*) FROM reserva")).scalar()
                print(f"📊 [Startup] Reservas existentes en BD: {total}")
            except Exception:
                print("ℹ️ [Startup] La tabla reserva todavía no existe")
    except Exception as e:
        print(f"⚠️ [Startup] No se pudo conectar para el chequeo inicial: {e}")

    SQLModel.metadata.create_all(engine)
    print("✅ [Startup] Tablas verificadas/creadas")

    sincronizar_columnas_faltantes()
    migrar_fechas_a_timestamptz()
    aplicar_lista_de_precios()
    completar_estado_de_pago()

    # Falla ruidosamente en los logs si no se pueden hashear contraseñas: sin
    # esto nadie entra al panel y el síntoma no dice por qué.
    try:
        pwd_context.hash("comprobacion-de-arranque")
        print("✅ [Startup] Hasher de contraseñas operativo")
    except Exception as e:
        print(f"🚨 [Startup] NO SE PUEDEN HASHEAR CONTRASEÑAS: {e}")
        print("🚨 [Startup] Nadie va a poder iniciar sesión. Falta el paquete 'bcrypt'.")

    # Bootstrap de usuarios vía variables de entorno (útil cuando no hay acceso a shell).
    # Si el email no existe, lo crea. Si existe, no toca nada.
    def _bootstrap_user(email_var: str, pass_var: str, rol: "Rol"):
        email = os.getenv(email_var, "").strip()
        password = os.getenv(pass_var, "").strip()
        if not email or not password:
            return
        try:
            with Session(engine) as db:
                existente = db.exec(select(Usuario).where(Usuario.email == email)).first()
                if existente:
                    print(f"ℹ️ [Bootstrap] Usuario {email} ya existe, no se modifica")
                    return
                db.add(Usuario(email=email, contraseña=pwd_context.hash(password), rol=rol))
                db.commit()
                print(f"✅ [Bootstrap] Usuario {rol.value} creado: {email}")
        except Exception as e:
            print(f"⚠️ [Bootstrap] Error creando {email}: {e}")

    _bootstrap_user("BOOTSTRAP_OWNER_EMAIL", "BOOTSTRAP_OWNER_PASSWORD", Rol.dueño)
    _bootstrap_user("BOOTSTRAP_EMPLOYEE_EMAIL", "BOOTSTRAP_EMPLOYEE_PASSWORD", Rol.empleado)

# ─────────── UTILIDADES ───────────
def obtener_db():
    with Session(engine) as session:
        yield session

def crear_token(datos: dict):
    to_encode = datos.copy()
    expire = obtener_fecha_argentina() + timedelta(minutes=ACCESS_TOKEN_EXPIRE_MINUTES)
    to_encode.update({"exp": expire.timestamp()})
    return jwt.encode(to_encode, SECRET_KEY, algorithm=ALGORITHM)

def verificar_token(token: str = Depends(oauth2_scheme)):
    try:
        payload = jwt.decode(token, SECRET_KEY, algorithms=[ALGORITHM])
        return payload
    except JWTError:
        raise HTTPException(status_code=401, detail="Token inválido")

def verificar_admin(token: dict = Depends(verificar_token)):
    """Verifica que el usuario tenga rol de administrador (dueño)"""
    if token.get("rol") != "dueño":
        raise HTTPException(status_code=403, detail="Solo los administradores pueden realizar esta acción")
    return token

# ─────────── ENDPOINT PARA ARREGLAR LA BASE DE DATOS ───────────
@app.get("/reservas/reporte-habitaciones")
def reporte_habitaciones_reservas(db: Session = Depends(obtener_db), token: dict = Depends(verificar_token)):
    """
    Genera un reporte de todas las reservas con su habitación actual.
    Útil para identificar reservas que pueden tener habitacion_id incorrecto.
    """
    try:
        todas_reservas = db.exec(select(Reserva)).all()
        todas_habitaciones = db.exec(select(Habitacion)).all()
        
        # Crear mapeo de ID a número para referencia rápida
        mapeo_id_a_numero = {hab.id: hab.numero for hab in todas_habitaciones}
        
        reporte = []
        reservas_con_problemas = []
        
        for reserva in todas_reservas:
            habitacion_actual = db.get(Habitacion, reserva.habitacion_id)
            
            if not habitacion_actual:
                reservas_con_problemas.append({
                    "reserva_id": reserva.id,
                    "problema": f"Habitación con ID {reserva.habitacion_id} no existe",
                    "nombre_huesped": reserva.nombre_huesped,
                    "fecha_checkin": reserva.fecha_checkin.isoformat() if reserva.fecha_checkin else None
                })
                continue
            
            reporte.append({
                "reserva_id": reserva.id,
                "nombre_huesped": reserva.nombre_huesped,
                "habitacion_id": reserva.habitacion_id,
                "habitacion_numero": habitacion_actual.numero,
                "fecha_checkin": reserva.fecha_checkin.isoformat() if reserva.fecha_checkin else None,
                "fecha_checkout": reserva.fecha_checkout.isoformat() if reserva.fecha_checkout else None,
                "estado": reserva.estado
            })
        
        return {
            "success": True,
            "total_reservas": len(todas_reservas),
            "reservas": reporte,
            "reservas_con_problemas": reservas_con_problemas,
            "nota": "Usa PUT /reservas/{id} con habitacion_id para corregir una reserva específica"
        }
        
    except Exception as e:
        print(f"💥 Error al generar reporte: {str(e)}")
        return {
            "success": False,
            "error": f"Error al generar reporte: {str(e)}"
        }

@app.post("/fix-database")
def arreglar_base_datos(db: Session = Depends(obtener_db), token: dict = Depends(verificar_token)):
    try:
        print("🔧 Iniciando reparación de base de datos...")
        
        # Ejecutar comandos SQL directamente para agregar columnas faltantes
        with engine.connect() as connection:
            # Verificar si la tabla reserva existe y contar registros ANTES de modificar
            try:
                result = connection.execute(text("SELECT COUNT(*) FROM reserva"))
                count_before = result.scalar()
                print(f"📊 Reservas existentes ANTES de la migración: {count_before}")
            except Exception as e:
                print(f"⚠️ Error al contar reservas: {e}")
                count_before = 0
            
            try:
                # Agregar columna descripcion si no existe
                connection.execute(text("ALTER TABLE habitacion ADD COLUMN descripcion TEXT"))
                print("✅ Columna 'descripcion' agregada a tabla habitacion")
            except Exception as e:
                print(f"⚠️ Columna 'descripcion': {e}")
            
            try:
                # Agregar columna capacidad si no existe  
                connection.execute(text("ALTER TABLE habitacion ADD COLUMN capacidad INTEGER DEFAULT 2"))
                print("✅ Columna 'capacidad' agregada a tabla habitacion")
            except Exception as e:
                print(f"⚠️ Columna 'capacidad': {e}")
                
            try:
                # Agregar columna precio si no existe
                connection.execute(text("ALTER TABLE habitacion ADD COLUMN precio REAL"))
                print("✅ Columna 'precio' agregada a tabla habitacion")
            except Exception as e:
                print(f"⚠️ Columna 'precio': {e}")
            
            # ✅ AGREGAR COLUMNAS NUEVAS A RESERVA DE FORMA SEGURA
            try:
                # Verificar cuántas reservas hay antes
                result = connection.execute(text("SELECT COUNT(*) FROM reserva"))
                count_before = result.scalar()
                print(f"📊 Reservas existentes: {count_before}")
            except Exception as e:
                print(f"⚠️ Error al contar reservas: {e}")
            
            try:
                # Agregar columna precio_lista si no existe (PostgreSQL usa REAL, SQLite también)
                if DATABASE_URL.startswith("postgres"):
                    connection.execute(text("ALTER TABLE reserva ADD COLUMN IF NOT EXISTS precio_lista REAL"))
                else:
                    connection.execute(text("ALTER TABLE reserva ADD COLUMN precio_lista REAL"))
                print("✅ Columna 'precio_lista' agregada a tabla reserva")
            except Exception as e:
                # Si la columna ya existe, ignorar el error
                if "already exists" not in str(e).lower() and "duplicate column" not in str(e).lower():
                    print(f"⚠️ Columna 'precio_lista': {e}")
                else:
                    print("ℹ️ Columna 'precio_lista' ya existe")
            
            try:
                # Agregar columna precio_efectivo si no existe
                if DATABASE_URL.startswith("postgres"):
                    connection.execute(text("ALTER TABLE reserva ADD COLUMN IF NOT EXISTS precio_efectivo REAL"))
                else:
                    connection.execute(text("ALTER TABLE reserva ADD COLUMN precio_efectivo REAL"))
                print("✅ Columna 'precio_efectivo' agregada a tabla reserva")
            except Exception as e:
                # Si la columna ya existe, ignorar el error
                if "already exists" not in str(e).lower() and "duplicate column" not in str(e).lower():
                    print(f"⚠️ Columna 'precio_efectivo': {e}")
                else:
                    print("ℹ️ Columna 'precio_efectivo' ya existe")
            
            try:
                # Agregar columna origen si no existe (para tracking de origen: whatsapp, web, gestion)
                if DATABASE_URL.startswith("postgres"):
                    # Para PostgreSQL, verificar primero si existe
                    try:
                        check_result = connection.execute(text("SELECT column_name FROM information_schema.columns WHERE table_name='reserva' AND column_name='origen'"))
                        exists = check_result.fetchone() is not None
                        if not exists:
                            connection.execute(text("ALTER TABLE reserva ADD COLUMN origen TEXT"))
                            connection.commit()
                            print("✅ Columna 'origen' agregada a tabla reserva (PostgreSQL)")
                        else:
                            print("ℹ️ Columna 'origen' ya existe en PostgreSQL")
                    except Exception as e:
                        print(f"⚠️ Error verificando/existiendo columna 'origen' en PostgreSQL: {e}")
                        # Intentar agregar de todas formas
                        try:
                            connection.execute(text("ALTER TABLE reserva ADD COLUMN origen TEXT"))
                            connection.commit()
                            print("✅ Columna 'origen' agregada a tabla reserva (PostgreSQL - sin verificación)")
                        except Exception as e2:
                            if "already exists" not in str(e2).lower() and "duplicate column" not in str(e2).lower():
                                print(f"⚠️ Error al agregar columna 'origen': {e2}")
                else:
                    # Para SQLite
                    connection.execute(text("ALTER TABLE reserva ADD COLUMN origen TEXT"))
                    connection.commit()
                    print("✅ Columna 'origen' agregada a tabla reserva (SQLite)")
            except Exception as e:
                # Si la columna ya existe, ignorar el error
                if "already exists" not in str(e).lower() and "duplicate column" not in str(e).lower() and "already" not in str(e).lower():
                    print(f"⚠️ Columna 'origen': {e}")
                else:
                    print("ℹ️ Columna 'origen' ya existe")
            
            # Verificar que las reservas siguen ahí después
            try:
                result = connection.execute(text("SELECT COUNT(*) FROM reserva"))
                count_after = result.scalar()
                print(f"📊 Reservas existentes DESPUÉS: {count_after}")
                if count_before != count_after:
                    print(f"⚠️⚠️⚠️ ADVERTENCIA: El número de reservas cambió de {count_before} a {count_after}")
            except Exception as e:
                print(f"⚠️ Error al contar reservas después: {e}")
            
            connection.commit()

            # ✅ AGREGAR COLUMNAS NUEVAS A PEDIDO (estado, pagado_at)
            try:
                if DATABASE_URL.startswith("postgres"):
                    connection.execute(text("ALTER TABLE pedido ADD COLUMN IF NOT EXISTS estado TEXT DEFAULT 'PENDIENTE'"))
                    connection.execute(text("ALTER TABLE pedido ADD COLUMN IF NOT EXISTS pagado_at TIMESTAMPTZ"))
                    connection.execute(text("ALTER TABLE movimientostock ADD COLUMN IF NOT EXISTS pedido_id INTEGER"))
                    connection.execute(text("ALTER TABLE gastoadicional ADD COLUMN IF NOT EXISTS categoria TEXT"))
                    connection.execute(text("ALTER TABLE gastoadicional ADD COLUMN IF NOT EXISTS forma_pago TEXT"))
                    connection.commit()
                    print("✅ Columnas 'estado' y 'pagado_at' agregadas a tabla pedido (PostgreSQL)")
                else:
                    try:
                        connection.execute(text("ALTER TABLE pedido ADD COLUMN estado TEXT DEFAULT 'PENDIENTE'"))
                        print("✅ Columna 'estado' agregada a tabla pedido (SQLite)")
                    except Exception as e:
                        print(f"ℹ️ Columna 'estado': {e}")

                    try:
                        connection.execute(text("ALTER TABLE pedido ADD COLUMN pagado_at DATETIME"))
                        print("✅ Columna 'pagado_at' agregada a tabla pedido (SQLite)")
                    except Exception as e:
                        print(f"ℹ️ Columna 'pagado_at': {e}")
                    connection.commit()
            except Exception as e:
                print(f"⚠️ Error agregando columnas en pedido: {e}")
        
        # Crear habitaciones de ejemplo si no existen
        habitacion_estandar = db.exec(select(Habitacion).where(Habitacion.tipo == "Estándar")).first()
        if not habitacion_estandar:
            hab_estandar = Habitacion(
                numero=1,
                tipo="Estándar", 
                precio=50000,
                capacidad=2,
                descripcion="Habitación estándar con todas las comodidades"
            )
            db.add(hab_estandar)
            print("✅ Habitación Estándar creada")
            
        habitacion_confort = db.exec(select(Habitacion).where(Habitacion.tipo == "Confort")).first()
        if not habitacion_confort:
            hab_confort = Habitacion(
                numero=2,
                tipo="Confort",
                precio=70000, 
                capacidad=2,
                descripcion="Habitación confort con servicios adicionales"
            )
            db.add(hab_confort)
            print("✅ Habitación Confort creada")
            
        db.commit()
        
        return {
            "success": True,
            "mensaje": "Base de datos reparada exitosamente",
            "habitaciones_creadas": ["Estándar", "Confort"]
        }
        
    except Exception as e:
        print(f"💥 Error al reparar base de datos: {str(e)}")
        return {
            "success": False,
            "error": f"Error al reparar base de datos: {str(e)}"
        }

# ─────────── ENDPOINTS DE AUTENTICACIÓN ───────────
class UsuarioRegistro(BaseModel):
    email: str
    contraseña: str
    rol: Rol

@app.post("/registro")
def registrar_usuario(data: UsuarioRegistro, db: Session = Depends(obtener_db)):
    hashed = pwd_context.hash(data.contraseña)
    usuario = Usuario(email=data.email, contraseña=hashed, rol=data.rol)
    db.add(usuario)
    db.commit()
    db.refresh(usuario)
    return {"mensaje": "Usuario registrado"}

@app.options("/login")
async def login_options():
    """Manejo explícito de solicitudes OPTIONS para CORS"""
    return {"message": "OK"}

@app.post("/login")
def login(form_data: OAuth2PasswordRequestForm = Depends(), db: Session = Depends(obtener_db)):
    usuario = db.exec(select(Usuario).where(Usuario.email == form_data.username)).first()
    if not usuario or not pwd_context.verify(form_data.password, usuario.contraseña):
        raise HTTPException(status_code=400, detail="Credenciales incorrectas")
    token = crear_token({"sub": usuario.email, "rol": usuario.rol})
    return {"access_token": token, "token_type": "bearer"}

# ─────────── ENDPOINTS DE HABITACIONES ───────────
class HabitacionEntrada(BaseModel):
    numero: int
    tipo: str
    precio: Optional[float] = None
    precio_minimo: Optional[float] = None
    precio_maximo: Optional[float] = None
    descuento_transferencia: Optional[float] = None
    capacidad: Optional[int] = 2
    descripcion: Optional[str] = None


class ModoPrecioEntrada(BaseModel):
    modo: str

# ─────────── MODO DE PRECIO ───────────
# El sistema tenía los dos precios cargados a la vez (fijo y rango) y cada
# canal elegía por su cuenta cuál leer: la web cobraba el rango, el panel
# mostraba el fijo y el bot cotizaba con uno y guardaba con el otro. No había
# ningún lugar donde constara cuál mandaba. Ahora hay uno solo, y es global:
# por habitación volvería a permitir que la mitad del hotel quede en un modo
# y la otra mitad en el otro, que es exactamente como se llegó hasta acá.
MODO_PRECIO_FIJO = "fijo"
MODO_PRECIO_DINAMICO = "dinamico"
MODOS_DE_PRECIO = (MODO_PRECIO_FIJO, MODO_PRECIO_DINAMICO)
CLAVE_MODO_PRECIO = "modo_precio"
MODO_PRECIO_POR_DEFECTO = MODO_PRECIO_DINAMICO


def obtener_modo_precio(db: Session) -> str:
    """Qué precio rige hoy en todo el hotel."""
    fila = db.get(ConfiguracionSistema, CLAVE_MODO_PRECIO)
    if fila and fila.valor in MODOS_DE_PRECIO:
        return fila.valor
    return MODO_PRECIO_POR_DEFECTO


def guardar_modo_precio(db: Session, modo: str) -> str:
    if modo not in MODOS_DE_PRECIO:
        raise HTTPException(
            status_code=400,
            detail=f"Modo de precio inválido. Use '{MODO_PRECIO_FIJO}' o '{MODO_PRECIO_DINAMICO}'",
        )
    fila = db.get(ConfiguracionSistema, CLAVE_MODO_PRECIO)
    if fila:
        fila.valor = modo
    else:
        fila = ConfiguracionSistema(clave=CLAVE_MODO_PRECIO, valor=modo)
    db.add(fila)
    db.commit()
    return modo


def tasa_de_ocupacion(fecha_checkin: datetime, fecha_checkout: datetime, db: Session) -> float:
    """Qué proporción del hotel está tomada en esas fechas. 0 = vacío, 1 = lleno.

    Se mide sobre TODAS las habitaciones, no sólo las del mismo tipo: la idea
    del precio por disponibilidad es que suba cuando queda poco lugar en el
    hotel, sea del tipo que sea.
    """
    total = len(db.exec(select(Habitacion)).all())
    if total == 0:
        return 0.0

    reservas = db.exec(
        select(Reserva).where(
            Reserva.fecha_checkin < fecha_checkout,
            Reserva.fecha_checkout > fecha_checkin,
            Reserva.estado != "cancelada",
        )
    ).all()
    ocupadas = {r.habitacion_id for r in reservas if r.habitacion_id}

    return max(0.0, min(1.0, len(ocupadas) / total))


def calcular_precio_dinamico(
    habitacion: Habitacion,
    fecha_checkin: datetime,
    fecha_checkout: datetime,
    db: Session,
    modo: Optional[str] = None,
) -> float:
    """El precio de UNA noche. Único lugar donde se decide fijo contra rango.

    En modo fijo manda `precio`. En modo dinámico el precio arranca en
    `precio_minimo` con el hotel vacío y llega a `precio_maximo` con el hotel
    lleno:

        precio = mínimo + (máximo − mínimo) × ocupación

    Una habitación sin rango cargado cae al precio fijo: no hay entre qué
    valores variar. Eso no es un modo distinto, es un dato que falta, y el
    panel lo marca para que se vea.
    """
    modo = modo or obtener_modo_precio(db)

    if modo == MODO_PRECIO_FIJO:
        return float(habitacion.precio or 0)

    minimo = habitacion.precio_minimo
    maximo = habitacion.precio_maximo
    if minimo is None or maximo is None:
        return float(habitacion.precio or 0)

    # Un rango invertido es un error de carga, no una orden de bajar el precio.
    if maximo < minimo:
        maximo = minimo

    ocupacion = tasa_de_ocupacion(fecha_checkin, fecha_checkout, db)
    return float(round(minimo + (maximo - minimo) * ocupacion))


def es_transferencia(forma_pago: Optional[str]) -> bool:
    return "transferencia" in (forma_pago or "").strip().lower()


def cotizar_estadia(habitacion, fecha_checkin, fecha_checkout, mascota, db, forma_pago=None):
    """Cotiza una estadía. Único camino de precio del sistema.

    Lo usan el panel, la página web y el bot. Antes cada uno calculaba por su
    lado y el mismo cuarto salía distinto según por dónde entrara el huésped;
    el bot llegaba a cotizar un número y guardar otro.

    Devuelve siempre las dos puntas —con y sin descuento por transferencia—
    para que cualquier pantalla pueda mostrarlas, y además `precio_total` ya
    resuelto según la `forma_pago` que se le pase. Quien cobra pasa la forma
    de pago; quien sólo muestra, no.
    """
    from app.services.availability_service import calculate_nights, calculate_pricing
    from types import SimpleNamespace

    # Las habitaciones que arma el repositorio de disponibilidad vienen sin los
    # campos de precio, así que se relee la de la base cuando falta alguno.
    if getattr(habitacion, "precio_minimo", None) is None and getattr(habitacion, "id", None):
        completa = db.get(Habitacion, habitacion.id)
        if completa is not None:
            habitacion = completa

    noches = calculate_nights(fecha_checkin, fecha_checkout)
    precio_noche = calcular_precio_dinamico(habitacion, fecha_checkin, fecha_checkout, db)

    precios = calculate_pricing(
        habitacion=SimpleNamespace(
            precio=precio_noche,
            numero=habitacion.numero,
            capacidad=habitacion.capacidad,
            tipo=habitacion.tipo,
        ),
        noches=noches,
        mascota=bool(mascota),
    )

    # El descuento por transferencia es por noche, igual que el extra de mascota.
    descuento_por_noche = float(getattr(habitacion, "descuento_transferencia", None) or 0)
    descuento = min(descuento_por_noche * noches, precios["precio_total"])

    precios["descuento_por_noche"] = descuento_por_noche
    precios["descuento_transferencia"] = descuento
    precios["precio_total_lista"] = precios["precio_total"]
    precios["precio_total_transferencia"] = precios["precio_total"] - descuento

    if es_transferencia(forma_pago):
        precios["precio_total"] = precios["precio_total_transferencia"]
        precios["pago_con_descuento"] = True
    else:
        precios["pago_con_descuento"] = False

    return precios


@app.get("/configuracion/modo-precio")
def leer_modo_precio(db: Session = Depends(obtener_db), token: dict = Depends(verificar_token)):
    """Qué precio rige hoy: el fijo o el que varía con la disponibilidad."""
    modo = obtener_modo_precio(db)
    habitaciones = db.exec(select(Habitacion)).all()

    # Una habitación en modo dinámico sin rango cargado cobra su precio fijo
    # igual. Es el agujero por el que se coló el problema anterior, así que se
    # informa para poder mostrarlo.
    sin_rango = [
        h.numero for h in habitaciones
        if h.precio_minimo is None or h.precio_maximo is None
    ]
    sin_precio_fijo = [h.numero for h in habitaciones if not h.precio]

    return {
        "modo": modo,
        "habitaciones_sin_rango": sorted(sin_rango),
        "habitaciones_sin_precio_fijo": sorted(sin_precio_fijo),
        "incompletas": sorted(sin_rango if modo == MODO_PRECIO_DINAMICO else sin_precio_fijo),
    }


@app.put("/configuracion/modo-precio")
def cambiar_modo_precio(
    data: ModoPrecioEntrada,
    db: Session = Depends(obtener_db),
    token: dict = Depends(verificar_token),
):
    """Cambia el modo de precio de todo el hotel. Sólo el dueño."""
    if token.get("rol") != "dueño":
        raise HTTPException(status_code=403, detail="Sólo el dueño puede cambiar el modo de precio")

    modo = guardar_modo_precio(db, data.modo)
    return {"modo": modo, "mensaje": f"Modo de precio: {modo}"}


@app.get("/habitaciones/{habitacion_id}/cotizar")
def cotizar_habitacion(
    habitacion_id: int,
    fecha_checkin: str = Query(..., description="YYYY-MM-DD"),
    fecha_checkout: str = Query(..., description="YYYY-MM-DD"),
    mascota: bool = False,
    forma_pago: Optional[str] = None,
    db: Session = Depends(obtener_db),
    token: dict = Depends(verificar_token),
):
    """El precio que corresponde cobrar por esta estadía.

    Lo usa el panel para proponer el precio al cargar una reserva, en vez de
    que lo escriba cada uno de memoria. Es la misma cotización que ve el
    huésped en la web y en WhatsApp.
    """
    habitacion = db.get(Habitacion, habitacion_id)
    if not habitacion:
        raise HTTPException(status_code=404, detail="Habitación no encontrada")

    try:
        checkin = datetime.strptime(fecha_checkin, "%Y-%m-%d").replace(tzinfo=ARGENTINA_TZ)
        checkout = datetime.strptime(fecha_checkout, "%Y-%m-%d").replace(tzinfo=ARGENTINA_TZ)
    except ValueError:
        raise HTTPException(status_code=400, detail="Formato de fecha inválido. Use YYYY-MM-DD")

    precios = cotizar_estadia(habitacion, checkin, checkout, mascota, db, forma_pago)
    precios["modo"] = obtener_modo_precio(db)
    return precios


@app.post("/habitaciones")
def agregar_habitacion(data: HabitacionEntrada, db: Session = Depends(obtener_db), token: dict = Depends(verificar_token)):
    hab = Habitacion(
        numero=data.numero, 
        tipo=data.tipo,
        precio=data.precio,
        precio_minimo=data.precio_minimo,
        precio_maximo=data.precio_maximo,
        descuento_transferencia=data.descuento_transferencia,
        capacidad=data.capacidad,
        descripcion=data.descripcion
    )
    db.add(hab)
    db.commit()
    return {"mensaje": "Habitación agregada"}

@app.get("/habitaciones")
def obtener_habitaciones(
    db: Session = Depends(obtener_db), 
    token: dict = Depends(verificar_token),
    fecha_checkin: Optional[str] = Query(None, description="Fecha check-in para calcular precio dinámico (YYYY-MM-DD)"),
    fecha_checkout: Optional[str] = Query(None, description="Fecha check-out para calcular precio dinámico (YYYY-MM-DD)")
):
    habitaciones_raw = db.exec(select(Habitacion).order_by(Habitacion.numero)).all()
    
    # Eliminar duplicados por ID (mantener el primero encontrado)
    habitaciones = []
    ids_vistos = set()
    numeros_vistos = set()
    
    for hab in habitaciones_raw:
        if hab.id in ids_vistos:
            print(f"⚠️ Habitación duplicada por ID: ID={hab.id}, Número={hab.numero}")
            continue
        if hab.numero in numeros_vistos:
            print(f"⚠️ Habitación duplicada por número: ID={hab.id}, Número={hab.numero}")
            continue
        ids_vistos.add(hab.id)
        numeros_vistos.add(hab.numero)
        habitaciones.append(hab)
    
    print(f"📊 Habitaciones únicas: {len(habitaciones)} (de {len(habitaciones_raw)} totales)")
    print(f"📋 Números de habitaciones: {sorted([h.numero for h in habitaciones])}")
    
    # Si se proporcionan fechas, calcular precios dinámicos
    if fecha_checkin and fecha_checkout:
        try:
            fecha_inicio = datetime.strptime(fecha_checkin, "%Y-%m-%d").replace(tzinfo=ARGENTINA_TZ)
            fecha_fin = datetime.strptime(fecha_checkout, "%Y-%m-%d").replace(tzinfo=ARGENTINA_TZ)
            
            resultado = []
            for hab in habitaciones:
                precio_calculado = calcular_precio_dinamico(hab, fecha_inicio, fecha_fin, db)
                hab_dict = {
                    "id": hab.id,
                    "numero": hab.numero,
                    "tipo": hab.tipo,
                    "precio": precio_calculado,
                    "precio_minimo": hab.precio_minimo,
                    "precio_maximo": hab.precio_maximo,
                    "capacidad": hab.capacidad,
                    "descripcion": hab.descripcion
                }
                resultado.append(hab_dict)
            return resultado
        except ValueError:
            # Si las fechas son inválidas, devolver sin cálculo dinámico
            pass
    
    return habitaciones

@app.get("/habitaciones/precios-dinamicos")
def obtener_precios_dinamicos(
    fecha_checkin: str = Query(..., description="Fecha check-in (YYYY-MM-DD)"),
    fecha_checkout: str = Query(..., description="Fecha check-out (YYYY-MM-DD)"),
    db: Session = Depends(obtener_db),
    token: dict = Depends(verificar_token)
):
    """
    Obtiene todas las habitaciones con sus precios dinámicos calculados
    basados en la disponibilidad para el rango de fechas especificado.
    """
    try:
        fecha_inicio = datetime.strptime(fecha_checkin, "%Y-%m-%d").replace(tzinfo=ARGENTINA_TZ)
        fecha_fin = datetime.strptime(fecha_checkout, "%Y-%m-%d").replace(tzinfo=ARGENTINA_TZ)
    except ValueError:
        raise HTTPException(status_code=400, detail="Formato de fecha inválido. Use YYYY-MM-DD")
    
    habitaciones = db.exec(select(Habitacion).order_by(Habitacion.numero)).all()
    
    resultado = []
    for hab in habitaciones:
        precio_calculado = calcular_precio_dinamico(hab, fecha_inicio, fecha_fin, db)
        
        # Calcular disponibilidad para esta habitación específica
        reservas_ocupadas = db.exec(
            select(Reserva).where(
                Reserva.habitacion_id == hab.id,
                Reserva.fecha_checkin < fecha_fin,
                Reserva.fecha_checkout > fecha_inicio,
                Reserva.estado != "cancelada"
            )
        ).all()
        
        disponible = len(reservas_ocupadas) == 0
        
        resultado.append({
            "id": hab.id,
            "numero": hab.numero,
            "tipo": hab.tipo,
            "precio_actual": precio_calculado,
            "precio_minimo": hab.precio_minimo,
            "precio_maximo": hab.precio_maximo,
            "precio_fijo": hab.precio,  # Precio fijo si existe
            "capacidad": hab.capacidad,
            "descripcion": hab.descripcion,
            "disponible": disponible,
            "rango_precios": hab.precio_minimo is not None and hab.precio_maximo is not None
        })
    
    return resultado

@app.put("/habitaciones/{habitacion_id}")
def actualizar_habitacion(
    habitacion_id: int,
    data: HabitacionEntrada,
    db: Session = Depends(obtener_db),
    token: dict = Depends(verificar_token)
):
    habitacion = db.get(Habitacion, habitacion_id)
    if not habitacion:
        raise HTTPException(status_code=404, detail="Habitación no encontrada")
    
    habitacion.numero = data.numero
    habitacion.tipo = data.tipo
    habitacion.precio = data.precio
    habitacion.precio_minimo = data.precio_minimo
    habitacion.precio_maximo = data.precio_maximo
    habitacion.descuento_transferencia = data.descuento_transferencia
    habitacion.capacidad = data.capacidad
    habitacion.descripcion = data.descripcion
    
    db.add(habitacion)
    db.commit()
    return {"mensaje": "Habitación actualizada"}

@app.delete("/habitaciones/{habitacion_id}")
def eliminar_habitacion(
    habitacion_id: int,
    db: Session = Depends(obtener_db),
    token: dict = Depends(verificar_token)
):
    habitacion = db.get(Habitacion, habitacion_id)
    if not habitacion:
        raise HTTPException(status_code=404, detail="Habitación no encontrada")
    
    db.delete(habitacion)
    db.commit()
    return {"mensaje": "Habitación eliminada"}

# ─────────── ENDPOINTS DE CLIENTES ───────────
@app.post("/clientes")
def crear_cliente(cliente: Cliente, db: Session = Depends(obtener_db), token: dict = Depends(verificar_token)):
    cliente_existente = db.exec(select(Cliente).where(Cliente.dni == cliente.dni)).first()
    if cliente_existente:
        raise HTTPException(status_code=400, detail="Ya existe un cliente con ese DNI")
    
    db.add(cliente)
    db.commit()
    db.refresh(cliente)
    return {"mensaje": "Cliente registrado correctamente"}

@app.get("/clientes")
def obtener_clientes(db: Session = Depends(obtener_db), token: dict = Depends(verificar_token)):
    clientes = db.exec(select(Cliente)).all()
    return clientes

@app.put("/clientes/{cliente_id}")
def actualizar_cliente(
    cliente_id: int,
    data: Cliente,
    db: Session = Depends(obtener_db),
    token: dict = Depends(verificar_token)
):
    cliente = db.get(Cliente, cliente_id)
    if not cliente:
        raise HTTPException(status_code=404, detail="Cliente no encontrado")
    
    cliente_existente = db.exec(
        select(Cliente).where(Cliente.dni == data.dni, Cliente.id != cliente_id)
    ).first()
    if cliente_existente:
        raise HTTPException(status_code=400, detail="Ya existe un cliente con ese DNI")
    
    cliente.nombre = data.nombre
    cliente.dni = data.dni
    cliente.celular = data.celular
    cliente.patente = data.patente
    
    db.add(cliente)
    db.commit()
    return {"mensaje": "Cliente actualizado"}

@app.delete("/clientes/{cliente_id}")
def eliminar_cliente(
    cliente_id: int,
    db: Session = Depends(obtener_db),
    token: dict = Depends(verificar_token)
):
    cliente = db.get(Cliente, cliente_id)
    if not cliente:
        raise HTTPException(status_code=404, detail="Cliente no encontrado")
    
    db.delete(cliente)
    db.commit()
    return {"mensaje": "Cliente eliminado"}

# ─────────── ENDPOINTS DE PEDIDOS ───────────
# Función auxiliar para descontar stock cuando se registra un pedido
def _buscar_producto_en_stock(descripcion: str, productos: List["Stock"]):
    """Busca el producto de stock que corresponde a la descripción de un ítem.

    Dos pasadas, no una: antes se evaluaban los dos criterios dentro del mismo
    bucle, así que una coincidencia parcial con un producto que venía primero
    le ganaba a la coincidencia EXACTA de otro que venía después.
    """
    buscado = (descripcion or "").strip().lower()
    if not buscado:
        return None

    for producto in productos:
        if producto.nombre_producto.strip().lower() == buscado:
            return producto

    # El nombre completo del stock contenido en la descripción
    # ("Coca Cola 350ml" dentro de "Coca Cola 350ml - Fría"). El mínimo de 5
    # caracteres evita que "Coca" matchee cualquier cosa.
    for producto in productos:
        nombre = producto.nombre_producto.strip().lower()
        if len(nombre) >= 5 and nombre in buscado:
            return producto

    return None


def _neto_de_pedido(pedido_id: int, db: Session) -> dict:
    """Cuánto se movió el stock por este pedido, por producto.

    Se lee del historial de movimientos en vez de recalcular por nombre: si el
    producto se renombró después, el nombre ya no sirve para encontrarlo, pero
    el stock_id sí. Devuelve {stock_id: diferencia_neta}, negativo si se
    descontó.
    """
    movimientos = db.exec(
        select(MovimientoStock).where(MovimientoStock.pedido_id == pedido_id)
    ).all()
    neto = defaultdict(int)
    for m in movimientos:
        neto[m.stock_id] += m.diferencia
    return {k: v for k, v in neto.items() if v != 0}


def reponer_stock_de_pedido(pedido_id: int, db: Session, motivo: str) -> int:
    """Devuelve al stock lo que este pedido había descontado.

    Antes no existía: cancelar o borrar un pedido dejaba el stock descontado
    para siempre, así que el conteo del sistema se despegaba del real sin que
    hubiera forma de saber desde cuándo.

    Es idempotente. Repone exactamente el neto que el pedido movió, así que
    después de reponer el neto queda en cero y una segunda llamada no hace
    nada. Devuelve cuántos productos tocó.
    """
    if not pedido_id:
        return 0

    repuestos = 0
    for stock_id, diferencia in _neto_de_pedido(pedido_id, db).items():
        if diferencia >= 0:
            continue  # no se había descontado nada de este producto
        producto = db.get(Stock, stock_id)
        if not producto:
            continue

        anterior = producto.cantidad
        producto.cantidad = anterior - diferencia  # diferencia es negativa
        producto.fecha_actualizacion = obtener_fecha_argentina()
        db.add(producto)
        registrar_movimiento_stock(
            stock_id=stock_id,
            pedido_id=pedido_id,
            tipo="devolucion",
            cantidad_anterior=anterior,
            cantidad_nueva=producto.cantidad,
            motivo=motivo,
            db=db,
            commit=False,
        )
        repuestos += 1

    if repuestos:
        db.commit()
    return repuestos


def sincronizar_stock_de_pedido(items: List[ItemPedido], db: Session, pedido_id: int) -> dict:
    """Deja el stock reflejando exactamente los ítems actuales del pedido.

    Primero revierte lo que el pedido había movido y después aplica los ítems
    que tiene ahora. Así sirve igual para crear un pedido (no hay nada que
    revertir) que para editarlo — antes, editar los ítems no tocaba el stock,
    y pasar de 2 a 10 cervezas no descontaba las 8 de diferencia.

    Devuelve un informe: qué se descontó, qué no se encontró en el stock y de
    qué faltaban unidades. Los ítems sin coincidencia no son un error (una
    comida puede no estar en el stock), pero antes se descartaban en silencio
    y ahora quedan a la vista de quien carga el pedido.
    """
    informe = {"descontados": [], "sin_seguimiento": [], "sin_stock_suficiente": []}

    reponer_stock_de_pedido(
        pedido_id, db, motivo=f"Recalculo de stock del pedido #{pedido_id}"
    )

    # Una sola consulta, no una por ítem. Y sobre TODAS las categorías: antes
    # se miraba sólo "bebidas", así que un producto de comida que sí estaba en
    # el stock nunca se descontaba.
    productos = db.exec(select(Stock)).all()

    for item in items:
        if item.cantidad <= 0:
            continue

        producto = _buscar_producto_en_stock(item.descripcion, productos)
        if not producto:
            informe["sin_seguimiento"].append(item.descripcion)
            continue

        anterior = producto.cantidad
        nueva = anterior - item.cantidad
        if nueva < 0:
            # Se clava en cero para no mostrar stock negativo, pero el faltante
            # queda registrado: que el conteo no alcance es justamente lo que
            # hay que poder ver.
            informe["sin_stock_suficiente"].append(
                {"producto": producto.nombre_producto, "faltaban": -nueva}
            )
            nueva = 0

        producto.cantidad = nueva
        producto.fecha_actualizacion = obtener_fecha_argentina()
        db.add(producto)

        descontado = anterior - nueva
        motivo = f"Venta del pedido #{pedido_id}: {item.descripcion} x{item.cantidad}"
        if descontado != item.cantidad:
            motivo += f" (sólo había {descontado})"

        registrar_movimiento_stock(
            stock_id=producto.id,
            pedido_id=pedido_id,
            tipo="venta",
            cantidad_anterior=anterior,
            cantidad_nueva=nueva,
            motivo=motivo,
            db=db,
            commit=False,
        )
        informe["descontados"].append(
            {"producto": producto.nombre_producto, "cantidad": descontado}
        )

    db.commit()
    return informe


def descontar_stock_de_pedido(items: List[ItemPedido], db: Session, pedido_id: Optional[int] = None):
    """Compatibilidad: alias de sincronizar_stock_de_pedido."""
    return sincronizar_stock_de_pedido(items, db, pedido_id)


def validar_items_de_pedido(items):
    """El monto lo calcula el servidor, pero cantidad y precio los manda el
    cliente. Un precio negativo restaba de la caja del día sin que nada lo
    frenara."""
    if not items:
        raise HTTPException(status_code=400, detail="El pedido no tiene items")

    for item in items:
        if item.cantidad <= 0:
            raise HTTPException(
                status_code=400,
                detail=f"La cantidad de '{item.descripcion}' debe ser mayor a cero",
            )
        if item.precio < 0:
            raise HTTPException(
                status_code=400,
                detail=f"El precio de '{item.descripcion}' no puede ser negativo",
            )


@app.post("/pedidos")
def registrar_pedido_con_items(pedido: PedidoConItems, db: Session = Depends(obtener_db), token: dict = Depends(verificar_token)):
    validar_items_de_pedido(pedido.items)
    monto_total = sum(item.cantidad * item.precio for item in pedido.items)
    items_json = json.dumps([item.dict() for item in pedido.items])

    estado_inicial = (pedido.estado or "").strip().upper() if pedido.estado else None
    if estado_inicial not in (None, "", "PENDIENTE", "PAGADO"):
        raise HTTPException(status_code=400, detail="Estado inválido. Use PENDIENTE o PAGADO")
    if estado_inicial in (None, ""):
        # Si no se envía estado, inferir por forma_pago
        estado_inicial = "PAGADO" if (pedido.forma_pago and str(pedido.forma_pago).strip()) else "PENDIENTE"
    if estado_inicial == "PAGADO" and not (pedido.forma_pago and str(pedido.forma_pago).strip()):
        raise HTTPException(status_code=400, detail="Para estado PAGADO debe indicar forma_pago")
    
    # Determinar forma_pago: si es PENDIENTE y no hay forma_pago, usar cadena vacía
    # (la BD requiere NOT NULL, pero para pendientes no hay forma de pago aún)
    forma_pago_final = None
    if estado_inicial == "PAGADO":
        if not pedido.forma_pago or not str(pedido.forma_pago).strip():
            raise HTTPException(status_code=400, detail="Para estado PAGADO debe indicar forma_pago")
        forma_pago_final = pedido.forma_pago.strip()
    else:  # PENDIENTE
        # Para pedidos pendientes, usar cadena vacía si no hay forma_pago
        # Esto cumple con la restricción NOT NULL de la BD
        forma_pago_final = (pedido.forma_pago.strip() if pedido.forma_pago and str(pedido.forma_pago).strip() else "")
    
    nuevo_pedido = Pedido(
        detalle=items_json,
        monto=monto_total,
        habitacion_id=pedido.habitacion_id,
        externo=pedido.externo,
        forma_pago=forma_pago_final,
        estado=estado_inicial,  # Asegurar que se guarde el estado correcto
        pagado_at=(obtener_fecha_argentina() if estado_inicial == "PAGADO" else None),
        fecha=obtener_fecha_argentina()
    )
    
    print(f"📝 [POST /pedidos] Guardando pedido con estado: {estado_inicial}, forma_pago: {forma_pago_final}")
    
    db.add(nuevo_pedido)
    db.commit()
    db.refresh(nuevo_pedido)
    
    print(f"✅ [POST /pedidos] Pedido guardado - ID: {nuevo_pedido.id}, Estado en BD: {nuevo_pedido.estado}")
    db.refresh(nuevo_pedido)
    
    # El stock no debe hacer fallar el pedido: registrar la venta importa más.
    # Pero el resultado se informa en la respuesta en vez de quedar en un print
    # que nadie mira — así quien carga el pedido ve si algo no se descontó.
    informe_stock = None
    try:
        informe_stock = sincronizar_stock_de_pedido(pedido.items, db, nuevo_pedido.id)
    except Exception as e:
        print(f"⚠️ [Stock] No se pudo actualizar por el pedido #{nuevo_pedido.id}: {e}")
        informe_stock = {"error": str(e)}
    
    # Normalizar fecha a zona horaria de Argentina antes de serializar
    fecha_normalizada = normalizar_fecha_argentina(nuevo_pedido.fecha)

    return {
        "mensaje": "Pedido registrado correctamente",
        "id": nuevo_pedido.id,
        "estado": nuevo_pedido.estado,
        "forma_pago": nuevo_pedido.forma_pago,
        "fecha": fecha_normalizada.isoformat() if fecha_normalizada else nuevo_pedido.fecha.isoformat(),
        "stock": informe_stock
    }

@app.get("/pedidos", response_model=List[PedidoRespuesta])
def obtener_todos_los_pedidos_con_items(db: Session = Depends(obtener_db), token: dict = Depends(verificar_token)):
    pedidos = db.exec(select(Pedido)).all()
    
    resultado = []
    for pedido in pedidos:
        try:
            items_data = json.loads(pedido.detalle)
            items = [ItemPedido(**item) for item in items_data]
        except:
            items = [ItemPedido(descripcion=pedido.detalle, cantidad=1, precio=pedido.monto)]
        
        # Normalizar fecha a timezone de Argentina
        fecha_normalizada = normalizar_fecha_argentina(pedido.fecha)
        
        # Obtener estado del pedido - si no existe, inferir del forma_pago
        estado_pedido = getattr(pedido, "estado", None)
        if not estado_pedido:
            # Si el pedido no tiene estado (pedidos antiguos), inferir del forma_pago
            estado_pedido = "PAGADO" if (pedido.forma_pago and pedido.forma_pago.strip()) else "PENDIENTE"
        
        resultado.append(PedidoRespuesta(
            id=pedido.id,
            items=items,
            monto=pedido.monto,
            habitacion_id=pedido.habitacion_id,
            externo=pedido.externo,
            forma_pago=pedido.forma_pago,
            estado=estado_pedido,  # Usar estado inferido o existente
            pagado_at=getattr(pedido, "pagado_at", None),
            fecha=fecha_normalizada
        ))
    
    return resultado

@app.get("/pedidos/hoy")
def obtener_pedidos_hoy(db: Session = Depends(obtener_db), token: dict = Depends(verificar_token)):
    # Obtener todos los pedidos y filtrar en Python normalizando fechas
    # Esto asegura que la comparación se haga con timezone correcto
    todos_pedidos = db.exec(select(Pedido)).all()
    hoy_argentina_date = obtener_fecha_argentina().date()
    
    # Filtrar pedidos que corresponden al día actual
    pedidos = []
    for pedido in todos_pedidos:
        fecha_normalizada = normalizar_fecha_argentina(pedido.fecha)
        if fecha_normalizada and fecha_normalizada.date() == hoy_argentina_date:
            pedidos.append(pedido)
    
    resultado = []
    for pedido in pedidos:
        try:
            items_data = json.loads(pedido.detalle)
            items = [{"descripcion": item["descripcion"], "cantidad": item["cantidad"], "precio": item["precio"]} for item in items_data]
        except:
            items = [{"descripcion": pedido.detalle, "cantidad": 1, "precio": pedido.monto}]
        
        # Obtener estado del pedido - si no existe, inferir del forma_pago
        estado_pedido = getattr(pedido, "estado", None)
        if not estado_pedido:
            estado_pedido = "PAGADO" if (pedido.forma_pago and pedido.forma_pago.strip()) else "PENDIENTE"
        
        resultado.append({
            "id": pedido.id,
            "items": items,
            "monto": pedido.monto,
            "habitacion_id": pedido.habitacion_id,
            "externo": pedido.externo,
            "forma_pago": pedido.forma_pago,
            "estado": estado_pedido,
            "pagado_at": getattr(pedido, "pagado_at", None).isoformat() if getattr(pedido, "pagado_at", None) else None,
            "fecha": normalizar_fecha_argentina(pedido.fecha).isoformat() if normalizar_fecha_argentina(pedido.fecha) else pedido.fecha.isoformat()
        })
    
    return resultado

@app.get("/pedidos-dia", response_model=List[PedidoRespuesta])
def obtener_pedidos_por_dia_con_items(
    fecha: str = Query(...),
    db: Session = Depends(obtener_db),
    token: dict = Depends(verificar_token)
):
    try:
        fecha_solicitada = datetime.strptime(fecha, "%Y-%m-%d").date()
    except:
        raise HTTPException(status_code=400, detail="Formato de fecha inválido")
    
    # Obtener todos los pedidos y filtrar en Python normalizando fechas
    # Esto asegura que la comparación se haga con timezone correcto
    todos_pedidos = db.exec(select(Pedido)).all()
    
    # Filtrar pedidos que corresponden a la fecha solicitada
    pedidos = []
    for pedido in todos_pedidos:
        fecha_normalizada = normalizar_fecha_argentina(pedido.fecha)
        if fecha_normalizada and fecha_normalizada.date() == fecha_solicitada:
            pedidos.append(pedido)
    
    resultado = []
    for pedido in pedidos:
        try:
            items_data = json.loads(pedido.detalle)
            items = [ItemPedido(**item) for item in items_data]
        except:
            items = [ItemPedido(descripcion=pedido.detalle, cantidad=1, precio=pedido.monto)]
        
        # Normalizar fecha a timezone de Argentina
        fecha_normalizada = normalizar_fecha_argentina(pedido.fecha)
        
        # Obtener estado del pedido - si no existe, inferir del forma_pago
        estado_pedido = getattr(pedido, "estado", None)
        if not estado_pedido:
            # Si el pedido no tiene estado (pedidos antiguos), inferir del forma_pago
            estado_pedido = "PAGADO" if (pedido.forma_pago and pedido.forma_pago.strip()) else "PENDIENTE"
        
        resultado.append(PedidoRespuesta(
            id=pedido.id,
            items=items,
            monto=pedido.monto,
            habitacion_id=pedido.habitacion_id,
            externo=pedido.externo,
            forma_pago=pedido.forma_pago,
            estado=estado_pedido,  # Usar estado inferido o existente
            pagado_at=getattr(pedido, "pagado_at", None),
            fecha=fecha_normalizada
        ))
    
    return resultado

@app.put("/pedidos/{pedido_id}")
def actualizar_pedido_con_items(
    pedido_id: int,
    datos: PedidoConItems,
    db: Session = Depends(obtener_db),
    token: dict = Depends(verificar_token)
):
    pedido = db.get(Pedido, pedido_id)
    if not pedido:
        raise HTTPException(status_code=404, detail="Pedido no encontrado")

    validar_items_de_pedido(datos.items)
    monto_total = sum(item.cantidad * item.precio for item in datos.items)
    items_json = json.dumps([item.dict() for item in datos.items])

    pedido.detalle = items_json
    pedido.monto = monto_total
    pedido.habitacion_id = datos.habitacion_id
    pedido.externo = datos.externo
    
    # Estado: si viene explícito, validar y setear; si no, conservar.
    estado_actual = getattr(pedido, "estado", None) or "PENDIENTE"  # Si no tiene estado, asumir PENDIENTE
    estado_final = estado_actual  # Mantener estado actual por defecto
    
    if datos.estado is not None:
        estado_final = str(datos.estado).strip().upper()
        if estado_final not in ("PENDIENTE", "PAGADO", "CANCELADO"):
            raise HTTPException(status_code=400, detail="Estado inválido. Use PENDIENTE, PAGADO o CANCELADO")
        
        print(f"📝 [PUT /pedidos/{pedido_id}] Actualizando estado: {estado_actual} -> {estado_final}")
        
        pedido.estado = estado_final
        if estado_final == "PAGADO" and pedido.pagado_at is None:
            pedido.pagado_at = obtener_fecha_argentina()
        if estado_final != "PAGADO":
            pedido.pagado_at = None
    else:
        # Si no se envía estado, mantener el actual (o inferir si no existe)
        if not estado_actual or estado_actual == "PENDIENTE":
            # Si no tiene estado o es PENDIENTE, inferir del forma_pago
            estado_final = "PAGADO" if (pedido.forma_pago and pedido.forma_pago.strip()) else "PENDIENTE"
            if estado_final != estado_actual:
                pedido.estado = estado_final
                print(f"📝 [PUT /pedidos/{pedido_id}] Estado inferido: {estado_actual} -> {estado_final}")
    
    # Manejar forma_pago según el estado
    # Si se envía forma_pago explícitamente (puede ser None, "", o un valor)
    if datos.forma_pago is not None:
        forma_pago_enviada = datos.forma_pago
        # Convertir None a cadena vacía para cumplir con NOT NULL de la BD
        if forma_pago_enviada is None or (isinstance(forma_pago_enviada, str) and not forma_pago_enviada.strip()):
            forma_pago_enviada = ""
        else:
            forma_pago_enviada = str(forma_pago_enviada).strip()
        
        if estado_final == "PAGADO":
            # Para PAGADO, debe tener forma_pago válida (no vacía)
            if not forma_pago_enviada:
                raise HTTPException(status_code=400, detail="Para estado PAGADO debe indicar forma_pago")
            pedido.forma_pago = forma_pago_enviada
        else:
            # Para PENDIENTE o CANCELADO, puede ser cadena vacía
            pedido.forma_pago = forma_pago_enviada
    else:
        # Si no se envía forma_pago en la actualización, mantener el valor existente
        # pero asegurar que si es PENDIENTE y está vacío, use cadena vacía
        if estado_final == "PAGADO" and not pedido.forma_pago:
            # Si cambia a PAGADO sin forma_pago, error
            raise HTTPException(status_code=400, detail="Para estado PAGADO debe indicar forma_pago")
        elif estado_final == "PENDIENTE" and not pedido.forma_pago:
            # Si es PENDIENTE y no hay forma_pago, usar cadena vacía
            pedido.forma_pago = ""

    db.add(pedido)
    db.commit()
    db.refresh(pedido)

    # El stock tiene que seguir a los ítems. Antes editar un pedido no lo
    # tocaba: pasar de 2 a 10 cervezas no descontaba las 8 de diferencia.
    # Y un pedido cancelado no consume stock, así que se repone entero.
    informe_stock = None
    try:
        if estado_final == "CANCELADO":
            repuestos = reponer_stock_de_pedido(
                pedido_id, db, motivo=f"Pedido #{pedido_id} cancelado"
            )
            informe_stock = {"productos_repuestos": repuestos}
        else:
            informe_stock = sincronizar_stock_de_pedido(datos.items, db, pedido_id)
    except Exception as e:
        print(f"⚠️ [Stock] No se pudo actualizar por el pedido #{pedido_id}: {e}")
        informe_stock = {"error": str(e)}

    print(f"✅ [PUT /pedidos/{pedido_id}] Pedido actualizado - Estado final en BD: {pedido.estado}, Forma pago: {pedido.forma_pago}")

    return {"mensaje": "Pedido actualizado correctamente", "stock": informe_stock}


@app.patch("/pedidos/{pedido_id}/pagar")
def pagar_pedido(
    pedido_id: int,
    data: PedidoCobrarEntrada,
    db: Session = Depends(obtener_db),
    token: dict = Depends(verificar_token)
):
    pedido = db.get(Pedido, pedido_id)
    if not pedido:
        raise HTTPException(status_code=404, detail="Pedido no encontrado")

    if not data.forma_pago or not data.forma_pago.strip():
        raise HTTPException(status_code=400, detail="Debe indicar forma_pago")

    pedido.forma_pago = data.forma_pago.strip()
    pedido.estado = "PAGADO"
    pedido.pagado_at = obtener_fecha_argentina()

    db.add(pedido)
    db.commit()
    db.refresh(pedido)

    return {
        "mensaje": "Pedido marcado como pagado",
        "id": pedido.id,
        "estado": pedido.estado,
        "forma_pago": pedido.forma_pago,
        "pagado_at": pedido.pagado_at
    }

@app.delete("/pedidos/{pedido_id}")
def eliminar_pedido_actualizado(
    pedido_id: int,
    db: Session = Depends(obtener_db),
    token: dict = Depends(verificar_token)
):
    pedido = db.get(Pedido, pedido_id)
    if not pedido:
        raise HTTPException(status_code=404, detail="Pedido no encontrado")

    # Lo que el pedido había descontado vuelve al stock: si no, borrar un
    # pedido dejaba el conteo del sistema por debajo del real para siempre.
    repuestos = reponer_stock_de_pedido(
        pedido_id, db, motivo=f"Pedido #{pedido_id} eliminado"
    )

    db.delete(pedido)
    db.commit()
    return {
        "mensaje": "Pedido eliminado correctamente",
        "productos_repuestos": repuestos,
    }

# ─────────── ENDPOINTS DE GASTOS ───────────
def normalizar_categoria_gasto(categoria: Optional[str]) -> str:
    """Categoría válida, o "otros". Los gastos cargados antes de que existiera
    la columna quedan en NULL y se leen como "otros"."""
    limpia = (categoria or "").strip().lower()
    return limpia if limpia in CATEGORIAS_GASTO else CATEGORIA_GASTO_POR_DEFECTO


def serializar_gasto(gasto: GastoAdicional) -> dict:
    """Un gasto tal como lo consume el frontend."""
    fecha = normalizar_fecha_argentina(gasto.fecha)
    return {
        "id": gasto.id,
        "habitacion_id": gasto.habitacion_id,
        "descripcion": gasto.descripcion,
        "monto": gasto.monto,
        "categoria": normalizar_categoria_gasto(getattr(gasto, "categoria", None)),
        "forma_pago": getattr(gasto, "forma_pago", None) or None,
        "fecha": fecha.isoformat() if fecha else None,
    }


@app.get("/gastos/categorias")
def listar_categorias_gasto(token: dict = Depends(verificar_token)):
    """Las categorías disponibles, para que el frontend no las tenga duplicadas."""
    return {"categorias": CATEGORIAS_GASTO}


@app.post("/gastos/escanear")
async def escanear_gasto(
    archivo: UploadFile = File(...), token: dict = Depends(verificar_token),
):
    """Devuelve un borrador para revisar. No guarda la imagen ni crea un gasto."""
    try:
        if archivo.content_type not in IMAGE_TYPES:
            raise HTTPException(400, "Usá una foto JPG, PNG o WebP.")
        data = await archivo.read(MAX_IMAGE_BYTES + 1)
        if len(data) > MAX_IMAGE_BYTES:
            raise HTTPException(413, "La foto debe pesar como máximo 10 MB.")
        if not data:
            raise HTTPException(400, "La foto está vacía.")
        return await scan_receipt(data)
    finally:
        await archivo.close()


@app.post("/gastos")
def registrar_gasto(gasto: GastoAdicionalEntrada, db: Session = Depends(obtener_db), token: dict = Depends(verificar_token)):
    try:
        # Asegurar que use fecha de Argentina
        # habitacion_id es opcional: solo se asigna si tiene un valor válido (mayor a 0)
        habitacion_id_parsed = None
        if gasto.habitacion_id is not None and gasto.habitacion_id != 0:
            try:
                parsed_id = int(gasto.habitacion_id)
                if parsed_id > 0:
                    habitacion_id_parsed = parsed_id
            except (ValueError, TypeError):
                pass  # Si no es un número válido o es 0, se mantiene None
        
        # Validar que descripcion no esté vacía
        descripcion_limpia = gasto.descripcion.strip() if gasto.descripcion else ""
        if not descripcion_limpia:
            raise HTTPException(status_code=400, detail="La descripción del gasto es obligatoria")
        
        # Validar que monto sea positivo
        if gasto.monto <= 0:
            raise HTTPException(status_code=400, detail="El monto debe ser mayor a 0")
        
        nuevo_gasto = GastoAdicional(
            habitacion_id=habitacion_id_parsed,
            descripcion=descripcion_limpia,
            monto=gasto.monto,
            categoria=normalizar_categoria_gasto(gasto.categoria),
            forma_pago=(gasto.forma_pago or "").strip() or None,
            fecha=obtener_fecha_argentina()
        )
        db.add(nuevo_gasto)
        db.commit()
        db.refresh(nuevo_gasto)
        return {"mensaje": "Gasto registrado correctamente", "gasto": serializar_gasto(nuevo_gasto)}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error al registrar gasto: {str(e)}")

@app.get("/gastos")
def obtener_todos_los_gastos(
    desde: Optional[str] = Query(None, description="Fecha desde YYYY-MM-DD (inclusive)"),
    hasta: Optional[str] = Query(None, description="Fecha hasta YYYY-MM-DD (inclusive)"),
    categoria: Optional[str] = Query(None, description="Filtrar por categoría"),
    db: Session = Depends(obtener_db),
    token: dict = Depends(verificar_token),
):
    """Gastos del período, con totales por categoría.

    Antes devolvía todo sin filtros y la pantalla sólo mostraba el día actual,
    así que no había forma de consultar el mes pasado ni de saber en qué se
    fue la plata.

    Sin `desde`/`hasta` devuelve todo, para no romper a quien ya lo llamaba así.
    """
    consulta = select(GastoAdicional)

    try:
        if desde:
            consulta = consulta.where(
                GastoAdicional.fecha
                >= datetime.strptime(desde, "%Y-%m-%d").replace(tzinfo=ARGENTINA_TZ)
            )
        if hasta:
            # Inclusive: el corte va al inicio del día siguiente.
            consulta = consulta.where(
                GastoAdicional.fecha
                < datetime.strptime(hasta, "%Y-%m-%d").replace(tzinfo=ARGENTINA_TZ)
                + timedelta(days=1)
            )
    except ValueError:
        raise HTTPException(status_code=400, detail="Formato de fecha inválido. Usá YYYY-MM-DD")

    gastos = db.exec(consulta.order_by(GastoAdicional.fecha.desc())).all()

    # El filtro por categoría se aplica sobre el valor normalizado, para que
    # "otros" también alcance a los gastos viejos que tienen la columna en NULL.
    if categoria:
        buscada = normalizar_categoria_gasto(categoria)
        gastos = [
            g for g in gastos
            if normalizar_categoria_gasto(getattr(g, "categoria", None)) == buscada
        ]

    serializados = [serializar_gasto(g) for g in gastos]

    por_categoria = defaultdict(float)
    for g in serializados:
        por_categoria[g["categoria"]] += g["monto"]

    return {
        "gastos": serializados,
        "resumen": {
            "cantidad": len(serializados),
            "total": sum(g["monto"] for g in serializados),
            "por_categoria": [
                {"categoria": c, "monto": m}
                for c, m in sorted(por_categoria.items(), key=lambda x: x[1], reverse=True)
            ],
        },
        "desde": desde,
        "hasta": hasta,
    }

@app.get("/gastos-dia")
def obtener_gastos_por_dia(
    fecha: str = Query(...),
    db: Session = Depends(obtener_db),
    token: dict = Depends(verificar_token)
):
    try:
        fecha_obj = datetime.strptime(fecha, "%Y-%m-%d").replace(tzinfo=ARGENTINA_TZ)
    except:
        raise HTTPException(status_code=400, detail="Formato de fecha inválido")

    gastos = db.exec(
        select(GastoAdicional).where(GastoAdicional.fecha >= fecha_obj, GastoAdicional.fecha < fecha_obj + timedelta(days=1))
    ).all()
    return [serializar_gasto(g) for g in gastos]

@app.put("/gastos/{gasto_id}")
def actualizar_gasto(
    gasto_id: int,
    datos: GastoAdicionalEntrada,
    db: Session = Depends(obtener_db),
    token: dict = Depends(verificar_token)
):
    try:
        gasto = db.get(GastoAdicional, gasto_id)
        if not gasto:
            raise HTTPException(status_code=404, detail="Gasto no encontrado")

        # habitacion_id es opcional: solo se asigna si tiene un valor válido (mayor a 0)
        habitacion_id_parsed = None
        if datos.habitacion_id is not None and datos.habitacion_id != 0:
            try:
                parsed_id = int(datos.habitacion_id)
                if parsed_id > 0:
                    habitacion_id_parsed = parsed_id
            except (ValueError, TypeError):
                pass  # Si no es un número válido o es 0, se mantiene None
        
        # Validar que descripcion no esté vacía
        descripcion_limpia = datos.descripcion.strip() if datos.descripcion else ""
        if not descripcion_limpia:
            raise HTTPException(status_code=400, detail="La descripción del gasto es obligatoria")
        
        # Validar que monto sea positivo
        if datos.monto <= 0:
            raise HTTPException(status_code=400, detail="El monto debe ser mayor a 0")
        
        gasto.habitacion_id = habitacion_id_parsed
        gasto.descripcion = descripcion_limpia
        gasto.monto = datos.monto
        gasto.categoria = normalizar_categoria_gasto(datos.categoria)
        gasto.forma_pago = (datos.forma_pago or "").strip() or None

        db.add(gasto)
        db.commit()
        db.refresh(gasto)
        return {"mensaje": "Gasto actualizado correctamente", "gasto": serializar_gasto(gasto)}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error al actualizar gasto: {str(e)}")

@app.delete("/gastos/{gasto_id}")
def eliminar_gasto(
    gasto_id: int,
    db: Session = Depends(obtener_db),
    token: dict = Depends(verificar_token)
):
    gasto = db.get(GastoAdicional, gasto_id)
    if not gasto:
        raise HTTPException(status_code=404, detail="Gasto no encontrado")
    
    db.delete(gasto)
    db.commit()
    return {"mensaje": "Gasto eliminado"}

# ─────────── ENDPOINTS DE ACTIVIDADES ───────────
class ActividadEntrada(BaseModel):
    titulo: str
    descripcion: Optional[str] = None
    prioridad: str = "media"  # baja, media, alta
    fecha_vencimiento: Optional[str] = None  # formato: "YYYY-MM-DD" o "YYYY-MM-DD HH:MM"
    asignado_a: Optional[int] = None

class ActividadActualizar(BaseModel):
    titulo: Optional[str] = None
    descripcion: Optional[str] = None
    estado: Optional[str] = None  # pendiente, en_progreso, completada
    prioridad: Optional[str] = None  # baja, media, alta
    fecha_vencimiento: Optional[str] = None
    asignado_a: Optional[int] = None

@app.post("/actividades")
def crear_actividad(
    data: ActividadEntrada,
    db: Session = Depends(obtener_db),
    token: dict = Depends(verificar_token)
):
    # Obtener el usuario actual desde el token
    usuario_actual = db.exec(select(Usuario).where(Usuario.email == token["sub"])).first()
    if not usuario_actual:
        raise HTTPException(status_code=404, detail="Usuario no encontrado")
    
    # Parsear fecha de vencimiento si se proporciona
    fecha_vencimiento = None
    if data.fecha_vencimiento:
        try:
            # Intentar formato con hora
            try:
                fecha_vencimiento = datetime.strptime(data.fecha_vencimiento, "%Y-%m-%d %H:%M").replace(tzinfo=ARGENTINA_TZ)
            except:
                # Si falla, intentar solo fecha
                fecha_vencimiento = datetime.strptime(data.fecha_vencimiento, "%Y-%m-%d").replace(tzinfo=ARGENTINA_TZ)
        except ValueError:
            raise HTTPException(status_code=400, detail="Formato de fecha inválido. Use YYYY-MM-DD o YYYY-MM-DD HH:MM")
    
    actividad = Actividad(
        titulo=data.titulo,
        descripcion=data.descripcion,
        prioridad=data.prioridad,
        fecha_vencimiento=fecha_vencimiento,
        creado_por=usuario_actual.id,
        asignado_a=data.asignado_a
    )
    
    db.add(actividad)
    db.commit()
    db.refresh(actividad)
    return {"mensaje": "Actividad creada correctamente", "actividad": actividad}

@app.get("/actividades")
def obtener_actividades(
    estado: Optional[str] = Query(None, description="Filtrar por estado: pendiente, en_progreso, completada"),
    prioridad: Optional[str] = Query(None, description="Filtrar por prioridad: baja, media, alta"),
    db: Session = Depends(obtener_db),
    token: dict = Depends(verificar_token)
):
    query = select(Actividad)
    
    # Filtrar por estado si se proporciona
    if estado:
        query = query.where(Actividad.estado == estado)
    
    # Filtrar por prioridad si se proporciona
    if prioridad:
        query = query.where(Actividad.prioridad == prioridad)
    
    actividades = db.exec(query.order_by(Actividad.fecha_creacion.desc())).all()
    return actividades

@app.get("/actividades/{actividad_id}")
def obtener_actividad(
    actividad_id: int,
    db: Session = Depends(obtener_db),
    token: dict = Depends(verificar_token)
):
    actividad = db.get(Actividad, actividad_id)
    if not actividad:
        raise HTTPException(status_code=404, detail="Actividad no encontrada")
    return actividad

@app.put("/actividades/{actividad_id}")
def actualizar_actividad(
    actividad_id: int,
    data: ActividadActualizar,
    db: Session = Depends(obtener_db),
    token: dict = Depends(verificar_token)
):
    actividad = db.get(Actividad, actividad_id)
    if not actividad:
        raise HTTPException(status_code=404, detail="Actividad no encontrada")
    
    # Actualizar campos si se proporcionan
    if data.titulo is not None:
        actividad.titulo = data.titulo
    if data.descripcion is not None:
        actividad.descripcion = data.descripcion
    if data.estado is not None:
        actividad.estado = data.estado
    if data.prioridad is not None:
        actividad.prioridad = data.prioridad
    if data.asignado_a is not None:
        actividad.asignado_a = data.asignado_a
    if data.fecha_vencimiento is not None:
        if data.fecha_vencimiento == "":
            actividad.fecha_vencimiento = None
        else:
            try:
                try:
                    actividad.fecha_vencimiento = datetime.strptime(data.fecha_vencimiento, "%Y-%m-%d %H:%M").replace(tzinfo=ARGENTINA_TZ)
                except:
                    actividad.fecha_vencimiento = datetime.strptime(data.fecha_vencimiento, "%Y-%m-%d").replace(tzinfo=ARGENTINA_TZ)
            except ValueError:
                raise HTTPException(status_code=400, detail="Formato de fecha inválido")
    
    db.add(actividad)
    db.commit()
    db.refresh(actividad)
    return {"mensaje": "Actividad actualizada correctamente", "actividad": actividad}

@app.delete("/actividades/{actividad_id}")
def eliminar_actividad(
    actividad_id: int,
    db: Session = Depends(obtener_db),
    token: dict = Depends(verificar_token)
):
    actividad = db.get(Actividad, actividad_id)
    if not actividad:
        raise HTTPException(status_code=404, detail="Actividad no encontrada")
    
    db.delete(actividad)
    db.commit()
    return {"mensaje": "Actividad eliminada correctamente"}

# ─────────── ENDPOINTS DE STOCK ───────────
def registrar_movimiento_stock(
    stock_id: int,
    tipo: str,  # "entrada", "salida", "ajuste", "venta", "devolucion"
    cantidad_anterior: int,
    cantidad_nueva: int,
    motivo: Optional[str] = None,
    usuario_id: Optional[int] = None,
    db: Session = None,
    pedido_id: Optional[int] = None,
    commit: bool = True,
):
    """Registra un movimiento en el historial de stock"""
    movimiento = MovimientoStock(
        stock_id=stock_id,
        pedido_id=pedido_id,
        tipo=tipo,
        cantidad_anterior=cantidad_anterior,
        cantidad_nueva=cantidad_nueva,
        diferencia=cantidad_nueva - cantidad_anterior,
        motivo=motivo,
        usuario_id=usuario_id
    )
    db.add(movimiento)
    if commit:
        db.commit()

class StockEntrada(BaseModel):
    nombre_producto: str
    categoria: str  # "bebidas" o "comidas"
    cantidad: int
    cantidad_minima: int = 0

class StockActualizar(BaseModel):
    nombre_producto: Optional[str] = None
    categoria: Optional[str] = None
    cantidad: Optional[int] = None
    cantidad_minima: Optional[int] = None
    motivo: Optional[str] = None  # Motivo del ajuste

@app.post("/stock")
def crear_actualizar_stock(
    data: StockEntrada,
    db: Session = Depends(obtener_db),
    token: dict = Depends(verificar_admin)
):
    # Obtener usuario actual
    usuario_actual = db.exec(select(Usuario).where(Usuario.email == token["sub"])).first()
    usuario_id = usuario_actual.id if usuario_actual else None
    
    # Buscar si ya existe stock para este producto
    stock_existente = db.exec(
        select(Stock).where(Stock.nombre_producto == data.nombre_producto)
    ).first()
    
    if stock_existente:
        # Actualizar stock existente
        cantidad_anterior = stock_existente.cantidad
        stock_existente.cantidad = data.cantidad
        stock_existente.cantidad_minima = data.cantidad_minima
        stock_existente.fecha_actualizacion = obtener_fecha_argentina()
        db.add(stock_existente)
        db.commit()
        db.refresh(stock_existente)
        
        # Registrar movimiento
        if cantidad_anterior != data.cantidad:
            registrar_movimiento_stock(
                stock_id=stock_existente.id,
                tipo="ajuste",
                cantidad_anterior=cantidad_anterior,
                cantidad_nueva=data.cantidad,
                motivo="Actualización manual de stock",
                usuario_id=usuario_id,
                db=db
            )
        
        return {"mensaje": "Stock actualizado correctamente", "stock": stock_existente}
    else:
        # Crear nuevo stock
        nuevo_stock = Stock(
            nombre_producto=data.nombre_producto,
            categoria=data.categoria,
            cantidad=data.cantidad,
            cantidad_minima=data.cantidad_minima
        )
        db.add(nuevo_stock)
        db.commit()
        db.refresh(nuevo_stock)
        
        # Registrar movimiento inicial
        registrar_movimiento_stock(
            stock_id=nuevo_stock.id,
            tipo="entrada",
            cantidad_anterior=0,
            cantidad_nueva=data.cantidad,
            motivo="Creación inicial de stock",
            usuario_id=usuario_id,
            db=db
        )
        
        return {"mensaje": "Stock creado correctamente", "stock": nuevo_stock}

@app.get("/stock")
def obtener_stock(
    categoria: Optional[str] = Query(None, description="Filtrar por categoría: bebidas, comidas"),
    db: Session = Depends(obtener_db),
    token: dict = Depends(verificar_token)
):
    query = select(Stock)
    
    if categoria:
        query = query.where(Stock.categoria == categoria)
    
    stock = db.exec(query.order_by(Stock.nombre_producto)).all()
    return stock

# Va ANTES de /stock/{stock_id}: FastAPI matchea las rutas en orden de
# declaración, y con el orden inverso "estadisticas" caía en {stock_id},
# fallaba al parsearse como entero y el dashboard de stock recibía un 422.
@app.get("/stock/estadisticas")
def obtener_estadisticas_stock(
    db: Session = Depends(obtener_db),
    token: dict = Depends(verificar_token)
):
    """Obtiene estadísticas del stock para el dashboard"""
    todos_stock = db.exec(select(Stock)).all()
    
    # Calcular estadísticas
    total_productos = len(todos_stock)
    productos_agotados = [s for s in todos_stock if s.cantidad <= 0]
    productos_bajo_minimo = [s for s in todos_stock if s.cantidad > 0 and s.cantidad <= s.cantidad_minima and s.cantidad_minima > 0]
    productos_en_stock = [s for s in todos_stock if s.cantidad > 0]
    
    # Productos más vendidos (últimos 30 días)
    fecha_limite = obtener_fecha_argentina() - timedelta(days=30)
    movimientos_ventas = db.exec(
        select(MovimientoStock)
        .where(
            MovimientoStock.tipo == "venta",
            MovimientoStock.fecha >= fecha_limite
        )
    ).all()
    
    # Agrupar por producto
    ventas_por_producto = defaultdict(int)
    for mov in movimientos_ventas:
        ventas_por_producto[mov.stock_id] += abs(mov.diferencia)
    
    # Obtener top 5 productos más vendidos
    top_ventas = sorted(ventas_por_producto.items(), key=lambda x: x[1], reverse=True)[:5]
    productos_mas_vendidos = []
    for stock_id, cantidad_vendida in top_ventas:
        stock = db.get(Stock, stock_id)
        if stock:
            productos_mas_vendidos.append({
                "nombre_producto": stock.nombre_producto,
                "cantidad_vendida": cantidad_vendida,
                "stock_actual": stock.cantidad
            })
    
    # Estadísticas por categoría
    bebidas = [s for s in todos_stock if s.categoria == "bebidas"]
    comidas = [s for s in todos_stock if s.categoria == "comidas"]
    
    return {
        "resumen": {
            "total_productos": total_productos,
            "productos_en_stock": len(productos_en_stock),
            "productos_agotados": len(productos_agotados),
            "productos_bajo_minimo": len(productos_bajo_minimo)
        },
        "productos_agotados": [
            {
                "id": s.id,
                "nombre_producto": s.nombre_producto,
                "categoria": s.categoria
            }
            for s in productos_agotados
        ],
        "productos_bajo_minimo": [
            {
                "id": s.id,
                "nombre_producto": s.nombre_producto,
                "categoria": s.categoria,
                "cantidad": s.cantidad,
                "cantidad_minima": s.cantidad_minima
            }
            for s in productos_bajo_minimo
        ],
        "productos_mas_vendidos": productos_mas_vendidos,
        "por_categoria": {
            "bebidas": {
                "total": len(bebidas),
                "en_stock": len([s for s in bebidas if s.cantidad > 0]),
                "agotados": len([s for s in bebidas if s.cantidad <= 0])
            },
            "comidas": {
                "total": len(comidas),
                "en_stock": len([s for s in comidas if s.cantidad > 0]),
                "agotados": len([s for s in comidas if s.cantidad <= 0])
            }
        }
    }

@app.get("/stock/{stock_id}")
def obtener_stock_por_id(
    stock_id: int,
    db: Session = Depends(obtener_db),
    token: dict = Depends(verificar_token)
):
    stock = db.get(Stock, stock_id)
    if not stock:
        raise HTTPException(status_code=404, detail="Stock no encontrado")
    return stock

@app.put("/stock/{stock_id}")
def actualizar_stock(
    stock_id: int,
    data: StockActualizar,
    db: Session = Depends(obtener_db),
    token: dict = Depends(verificar_admin)
):
    # Obtener usuario actual
    usuario_actual = db.exec(select(Usuario).where(Usuario.email == token["sub"])).first()
    usuario_id = usuario_actual.id if usuario_actual else None
    
    stock = db.get(Stock, stock_id)
    if not stock:
        raise HTTPException(status_code=404, detail="Stock no encontrado")
    
    cantidad_anterior = stock.cantidad
    nombre_anterior = stock.nombre_producto
    categoria_anterior = stock.categoria
    
    # Nota: Solo los administradores pueden acceder a este endpoint (verificar_admin)
    # Por lo tanto, pueden aumentar o reducir stock manualmente
    
    if data.nombre_producto is not None:
        stock.nombre_producto = data.nombre_producto.strip()
    if data.categoria is not None:
        stock.categoria = data.categoria.strip()
    if data.cantidad is not None:
        stock.cantidad = data.cantidad
    if data.cantidad_minima is not None:
        stock.cantidad_minima = data.cantidad_minima
    
    stock.fecha_actualizacion = obtener_fecha_argentina()
    db.add(stock)
    db.commit()
    db.refresh(stock)
    
    # Registrar movimiento si cambió cantidad o si se editó nombre/categoría
    cambio_cantidad = data.cantidad is not None and cantidad_anterior != data.cantidad
    cambio_identidad = (data.nombre_producto is not None and nombre_anterior != stock.nombre_producto) or (
        data.categoria is not None and categoria_anterior != stock.categoria
    )

    if cambio_cantidad or cambio_identidad:
        partes = []
        if cambio_identidad:
            if nombre_anterior != stock.nombre_producto:
                partes.append(f"Renombre: '{nombre_anterior}' → '{stock.nombre_producto}'")
            if categoria_anterior != stock.categoria:
                partes.append(f"Categoría: '{categoria_anterior}' → '{stock.categoria}'")
        if cambio_cantidad:
            partes.append(f"Cantidad: {cantidad_anterior} → {stock.cantidad}")

        motivo = data.motivo or " | ".join(partes) or "Edición manual de stock"
        registrar_movimiento_stock(
            stock_id=stock_id,
            tipo="ajuste",
            cantidad_anterior=cantidad_anterior,
            cantidad_nueva=stock.cantidad,
            motivo=motivo,
            usuario_id=usuario_id,
            db=db
        )
    
    return {"mensaje": "Stock actualizado correctamente", "stock": stock}

@app.delete("/stock/{stock_id}")
def eliminar_stock(
    stock_id: int,
    db: Session = Depends(obtener_db),
    token: dict = Depends(verificar_token)
):
    stock = db.get(Stock, stock_id)
    if not stock:
        raise HTTPException(status_code=404, detail="Stock no encontrado")
    
    db.delete(stock)
    db.commit()
    return {"mensaje": "Stock eliminado correctamente"}

@app.get("/stock/{stock_id}/historial")
def obtener_historial_stock(
    stock_id: int,
    db: Session = Depends(obtener_db),
    token: dict = Depends(verificar_token)
):
    """Obtiene el historial de movimientos de un producto específico"""
    movimientos = db.exec(
        select(MovimientoStock)
        .where(MovimientoStock.stock_id == stock_id)
        .order_by(MovimientoStock.fecha.desc())
    ).all()
    return movimientos

@app.get("/stock/historial/todos")
def obtener_todo_el_historial(
    limite: Optional[int] = Query(50, description="Límite de resultados"),
    db: Session = Depends(obtener_db),
    token: dict = Depends(verificar_token)
):
    """Obtiene todo el historial de movimientos de stock"""
    movimientos = db.exec(
        select(MovimientoStock)
        .order_by(MovimientoStock.fecha.desc())
        .limit(limite)
    ).all()
    
    # Enriquecer con información del producto
    resultado = []
    for mov in movimientos:
        stock = db.get(Stock, mov.stock_id)
        resultado.append({
            "id": mov.id,
            "stock_id": mov.stock_id,
            "nombre_producto": stock.nombre_producto if stock else "Producto eliminado",
            "categoria": stock.categoria if stock else None,
            "tipo": mov.tipo,
            "cantidad_anterior": mov.cantidad_anterior,
            "cantidad_nueva": mov.cantidad_nueva,
            "diferencia": mov.diferencia,
            "motivo": mov.motivo,
            "fecha": mov.fecha
        })
    
    return resultado

# ─────────── ENDPOINTS DE RESERVAS ───────────
@app.post("/reservas")
def crear_reserva_simple(data: ReservaEntrada, db: Session = Depends(obtener_db), token: dict = Depends(verificar_token)):
    # Los endpoints del bot validaban esto desde siempre; el del panel no. Una
    # reserva con la salida antes de la entrada deja una estadía de noches
    # negativas que después ensucia ocupación y análisis.
    if data.fecha_checkout <= data.fecha_checkin:
        raise HTTPException(
            status_code=400,
            detail="La fecha de salida debe ser posterior a la de entrada",
        )

    if data.precio < 0:
        raise HTTPException(status_code=400, detail="El precio no puede ser negativo")

    if data.seña < 0:
        raise HTTPException(status_code=400, detail="La seña no puede ser negativa")

    # ✅ VALIDAR DISPONIBILIDAD DE LA HABITACIÓN ANTES DE CREAR LA RESERVA
    reservas_solapadas = db.exec(
        select(Reserva).where(
            Reserva.habitacion_id == data.habitacion_id,
            Reserva.fecha_checkin < data.fecha_checkout,  # Reserva empieza antes del checkout
            Reserva.fecha_checkout > data.fecha_checkin,  # Reserva termina después del checkin
            Reserva.estado != "cancelada"  # Excluir reservas canceladas
        )
    ).all()
    
    if reservas_solapadas:
        # Obtener información de la habitación para el mensaje
        habitacion = db.get(Habitacion, data.habitacion_id)
        numero_hab = habitacion.numero if habitacion else data.habitacion_id
        
        # Construir mensaje con detalles de las reservas conflictivas
        conflictos = []
        for r in reservas_solapadas:
            conflictos.append(f"Reserva #{r.id} ({r.nombre_huesped or 'Sin nombre'}) del {r.fecha_checkin.date()} al {r.fecha_checkout.date()}")
        
        mensaje_error = f"❌ La habitación #{numero_hab} ya está ocupada en esas fechas. Conflictos: {'; '.join(conflictos)}"
        raise HTTPException(status_code=400, detail=mensaje_error)
    
    reserva = Reserva(
        habitacion_id=data.habitacion_id,
        fecha_checkin=data.fecha_checkin,
        fecha_checkout=data.fecha_checkout,
        total_estadia=data.precio,
        seña=data.seña,
        forma_pago=data.forma_pago,
        nombre_huesped=data.nombre_huesped,
        cliente_id=0,
        origen="gestion",
        mascota=bool(data.mascota),
    )
    db.add(reserva)
    db.commit()
    return {"mensaje": "Reserva registrada"}

# ─────────── ENDPOINT PARA RESERVAS DESDE SISTEMA DE GESTIÓN ───────────
@app.post("/reservas-gestion")
def crear_reserva_desde_gestion(data: ReservaGestion, db: Session = Depends(obtener_db), token: dict = Depends(verificar_token)):
    try:
        print(f"📥 Datos recibidos del sistema de gestión: {data}")
        print(f"🔑 habitacion_id recibido: {data.habitacion_id} (tipo: {type(data.habitacion_id)})")
        
        # Verificar que la habitación existe y obtener su número
        habitacion = db.get(Habitacion, data.habitacion_id)
        if not habitacion:
            raise HTTPException(status_code=404, detail=f"Habitación con ID {data.habitacion_id} no encontrada")
        
        print(f"🏠 Habitación encontrada: ID={habitacion.id}, Número={habitacion.numero}")
        
        # Convertir fechas formato dd/mm/aaaa a datetime
        fecha_checkin = datetime.strptime(data.fecha_ingreso, "%d/%m/%Y").replace(tzinfo=ARGENTINA_TZ)
        fecha_checkout = datetime.strptime(data.fecha_egreso, "%d/%m/%Y").replace(tzinfo=ARGENTINA_TZ)
        
        # ✅ VALIDAR DISPONIBILIDAD DE LA HABITACIÓN ANTES DE CREAR LA RESERVA
        reservas_solapadas = db.exec(
            select(Reserva).where(
                Reserva.habitacion_id == data.habitacion_id,
                Reserva.fecha_checkin < fecha_checkout,  # Reserva empieza antes del checkout
                Reserva.fecha_checkout > fecha_checkin,  # Reserva termina después del checkin
                Reserva.estado != "cancelada"  # Excluir reservas canceladas
            )
        ).all()
        
        if reservas_solapadas:
            # Obtener información de la habitación para el mensaje
            habitacion = db.get(Habitacion, data.habitacion_id)
            numero_hab = habitacion.numero if habitacion else data.habitacion_id
            
            # Construir mensaje con detalles de las reservas conflictivas
            conflictos = []
            for r in reservas_solapadas:
                conflictos.append(f"Reserva #{r.id} ({r.nombre_huesped or 'Sin nombre'}) del {r.fecha_checkin.date()} al {r.fecha_checkout.date()}")
            
            mensaje_error = f"❌ La habitación #{numero_hab} ya está ocupada en esas fechas. Conflictos: {'; '.join(conflictos)}"
            print(f"⚠️ {mensaje_error}")
            raise HTTPException(status_code=400, detail=mensaje_error)
        
        # Verificar si el cliente ya existe por DNI y celular (combinación única)
        cliente_existente = db.exec(
            select(Cliente).where(
                Cliente.dni == data.dni,
                Cliente.celular == data.celular
            )
        ).first()
        
        if cliente_existente:
            # Verificar si el nombre también coincide
            nombre_coincide = cliente_existente.nombre.lower().strip() == data.nombre_completo.lower().strip()
            
            if nombre_coincide:
                # Es exactamente el mismo cliente, reutilizar
                cliente = cliente_existente
                print(f"✅ Cliente existente reutilizado: ID={cliente.id}, DNI={cliente.dni}, Nombre={cliente.nombre}, Celular={cliente.celular}")
            else:
                # Mismo DNI y celular pero nombre diferente - actualizar nombre por seguridad
                cliente = cliente_existente
                cliente.nombre = data.nombre_completo  # Actualizar nombre (puede haber cambiado o corregido)
                if data.patente:
                    cliente.patente = data.patente
                db.add(cliente)
                db.commit()
                print(f"✅ Cliente existente actualizado (nombre corregido): ID={cliente.id}, DNI={cliente.dni}, Nombre actualizado a '{cliente.nombre}', Celular={cliente.celular}")
        else:
            # Buscar solo por DNI para ver si hay conflicto
            cliente_con_mismo_dni = db.exec(select(Cliente).where(Cliente.dni == data.dni)).first()
            if cliente_con_mismo_dni:
                # DNI existe pero con diferente celular - crear nuevo cliente (puede ser error de DNI o persona diferente)
                print(f"⚠️ ADVERTENCIA: DNI {data.dni} existe pero con celular diferente:")
                print(f"   Existente: ID={cliente_con_mismo_dni.id}, Nombre='{cliente_con_mismo_dni.nombre}', Celular={cliente_con_mismo_dni.celular}")
                print(f"   Nuevo: Nombre='{data.nombre_completo}', Celular={data.celular}")
                print(f"   Creando nuevo cliente (verificar si el DNI es correcto)")
            
            # Crear nuevo cliente
            cliente = Cliente(
                nombre=data.nombre_completo,
                dni=data.dni,
                celular=data.celular,
                patente=data.patente
            )
            db.add(cliente)
            db.commit()
            db.refresh(cliente)
            print(f"✅ Nuevo cliente creado: ID={cliente.id}, DNI={cliente.dni}, Nombre={cliente.nombre}, Celular={cliente.celular}")
        
        # Preparar observaciones/requests
        observaciones = []
        if data.mascota:
            observaciones.append("🐾 Viaja con mascota pequeña")
            if data.observaciones_mascota:
                observaciones.append(f"Detalles mascota: {data.observaciones_mascota}")
        
        observaciones_texto = " | ".join(observaciones) if observaciones else None
        
        # Crear reserva
        reserva = Reserva(
            cliente_id=cliente.id,
            habitacion_id=data.habitacion_id,
            fecha_checkin=fecha_checkin,
            fecha_checkout=fecha_checkout,
            seña=data.seña,
            total_estadia=data.precio_total,
            forma_pago=data.forma_pago,
            nombre_huesped=data.nombre_completo,
            origen="gestion",
            mascota=bool(data.mascota)
        )
        db.add(reserva)
        db.commit()
        db.refresh(reserva)
        
        print(f"✅ Reserva creada: ID={reserva.id}, habitacion_id={reserva.habitacion_id}, habitacion_numero={habitacion.numero}")
        
        mascota_msg = " (con mascota)" if data.mascota else ""
        print(f"🎉 Reserva creada desde sistema de gestión - ID: {reserva.id}{mascota_msg}")

        return {
            "mensaje": f"Reserva registrada desde sistema de gestión{mascota_msg}",
            "reserva_id": reserva.id,
            "cliente_id": cliente.id,
            "mascota": data.mascota,
            "precio_total": data.precio_total
        }
        
    except Exception as e:
        print(f"💥 Error al procesar reserva desde gestión: {str(e)}")
        raise HTTPException(status_code=400, detail=f"Error al procesar reserva: {str(e)}")

@app.get("/reservas")
def obtener_todas_las_reservas(db: Session = Depends(obtener_db), token: dict = Depends(verificar_token)):
    reservas = db.exec(select(Reserva)).all()
    
    # Enriquecer reservas con datos del cliente (celular)
    resultado = []
    for reserva in reservas:
        reserva_dict = {
            "id": reserva.id,
            "cliente_id": reserva.cliente_id,
            "habitacion_id": reserva.habitacion_id,
            "fecha_checkin": reserva.fecha_checkin,
            "fecha_checkout": reserva.fecha_checkout,
            "seña": reserva.seña,
            "total_estadia": reserva.total_estadia,
            "forma_pago": reserva.forma_pago,
            "nombre_huesped": reserva.nombre_huesped,
            "origen": reserva.origen,
            "estado": reserva.estado,
            "mascota": bool(reserva.mascota),
            # Separados: cómo pagó y si pagó. Antes venían mezclados en
            # `forma_pago`, que se sigue mandando por compatibilidad.
            "medio_pago": medio_de_pago_de(reserva),
            "estado_pago": estado_de_pago_de(reserva)
        }
        
        # Obtener celular del cliente si existe
        cliente = db.get(Cliente, reserva.cliente_id)
        if cliente:
            reserva_dict["cliente_celular"] = cliente.celular
            reserva_dict["cliente_nombre"] = cliente.nombre
            print(f"📋 [Ver Reservas] Reserva #{reserva.id}: Cliente ID={reserva.cliente_id}, DNI={cliente.dni}, Nombre={cliente.nombre}, Celular={cliente.celular}, nombre_huesped={reserva.nombre_huesped}")
        else:
            print(f"⚠️ [Ver Reservas] Reserva #{reserva.id}: Cliente ID={reserva.cliente_id} no encontrado, nombre_huesped={reserva.nombre_huesped}")
        
        # Obtener número de habitación
        habitacion = db.get(Habitacion, reserva.habitacion_id)
        if habitacion:
            reserva_dict["habitacion_numero"] = habitacion.numero
            print(f"🏠 [Ver Reservas] Reserva #{reserva.id}: habitacion_id={reserva.habitacion_id}, habitacion_numero={habitacion.numero}")
        else:
            print(f"⚠️ [Ver Reservas] Reserva #{reserva.id}: Habitación ID={reserva.habitacion_id} no encontrada")
        
        resultado.append(reserva_dict)
    
    return resultado

@app.get("/reservas/dia")
def obtener_reservas_por_dia(fecha: str, db: Session = Depends(obtener_db), token: dict = Depends(verificar_token)):
    try:
        fecha_obj = datetime.strptime(fecha, "%Y-%m-%d").replace(tzinfo=ARGENTINA_TZ)
    except:
        raise HTTPException(status_code=400, detail="Formato de fecha inválido")

    # ✅ Filtrar reservas activas y completadas (excluir canceladas)
    reservas = db.exec(
        select(Reserva).where(
            Reserva.fecha_checkin <= fecha_obj,
            Reserva.fecha_checkout > fecha_obj,
            Reserva.estado != "cancelada"  # Excluir reservas canceladas
        )
    ).all()
    
    # Enriquecer reservas con datos del cliente (celular y nombre) y número de habitación
    resultado = []
    for reserva in reservas:
        reserva_dict = {
            "id": reserva.id,
            "cliente_id": reserva.cliente_id,
            "habitacion_id": reserva.habitacion_id,
            "fecha_checkin": reserva.fecha_checkin,
            "fecha_checkout": reserva.fecha_checkout,
            "seña": reserva.seña,
            "total_estadia": reserva.total_estadia,
            "forma_pago": reserva.forma_pago,
            "nombre_huesped": reserva.nombre_huesped,
            "origen": reserva.origen,
            "estado": reserva.estado,
            "mascota": bool(reserva.mascota),
            # Separados: cómo pagó y si pagó. Antes venían mezclados en
            # `forma_pago`, que se sigue mandando por compatibilidad.
            "medio_pago": medio_de_pago_de(reserva),
            "estado_pago": estado_de_pago_de(reserva)
        }
        
        # Obtener datos del cliente si existe
        cliente = db.get(Cliente, reserva.cliente_id)
        if cliente:
            reserva_dict["cliente_celular"] = cliente.celular
            reserva_dict["cliente_nombre"] = cliente.nombre
            print(f"📋 Reserva #{reserva.id}: Cliente ID={reserva.cliente_id}, Nombre={cliente.nombre}, Celular={cliente.celular}")
        else:
            print(f"⚠️ Reserva #{reserva.id}: Cliente ID={reserva.cliente_id} no encontrado")
        
        # Obtener número de habitación
        habitacion = db.get(Habitacion, reserva.habitacion_id)
        if habitacion:
            reserva_dict["habitacion_numero"] = habitacion.numero
            print(f"🏠 Reserva #{reserva.id}: habitacion_id={reserva.habitacion_id}, habitacion_numero={habitacion.numero}")
        else:
            print(f"⚠️ Reserva #{reserva.id}: Habitación ID={reserva.habitacion_id} no encontrada")
        
        resultado.append(reserva_dict)
    
    return resultado

# ─────────── ENDPOINT PARA EDITAR RESERVA COMPLETA ───────────
@app.put("/reservas/{reserva_id}")
def actualizar_reserva_completa(
    reserva_id: int,
    data: ReservaActualizar,
    db: Session = Depends(obtener_db),
    token: dict = Depends(verificar_token)
):
    reserva = db.get(Reserva, reserva_id)
    if not reserva:
        raise HTTPException(status_code=404, detail="Reserva no encontrada")
    
    # Determinar habitación y fechas finales (pueden cambiar)
    habitacion_id_final = data.habitacion_id if data.habitacion_id is not None else reserva.habitacion_id
    fecha_checkin_final = data.fecha_checkin if data.fecha_checkin is not None else reserva.fecha_checkin
    fecha_checkout_final = data.fecha_checkout if data.fecha_checkout is not None else reserva.fecha_checkout

    # Editar una reserva podía dejar la salida antes de la entrada: el alta no
    # lo validaba y la edición tampoco.
    if fecha_checkout_final <= fecha_checkin_final:
        raise HTTPException(
            status_code=400,
            detail="La fecha de salida debe ser posterior a la de entrada",
        )

    # ✅ VALIDAR DISPONIBILIDAD si cambió habitación o fechas (excluyendo la reserva actual)
    reservas_solapadas = db.exec(
        select(Reserva).where(
            Reserva.id != reserva_id,  # Excluir la reserva que estamos editando
            Reserva.habitacion_id == habitacion_id_final,
            Reserva.fecha_checkin < fecha_checkout_final,
            Reserva.fecha_checkout > fecha_checkin_final,
            Reserva.estado != "cancelada"  # Excluir reservas canceladas
        )
    ).all()
    
    if reservas_solapadas:
        habitacion = db.get(Habitacion, habitacion_id_final)
        numero_hab = habitacion.numero if habitacion else habitacion_id_final
        
        conflictos = []
        for r in reservas_solapadas:
            conflictos.append(f"Reserva #{r.id} ({r.nombre_huesped or 'Sin nombre'}) del {r.fecha_checkin.date()} al {r.fecha_checkout.date()}")
        
        mensaje_error = f"❌ La habitación #{numero_hab} ya está ocupada en esas fechas. Conflictos: {'; '.join(conflictos)}"
        raise HTTPException(status_code=400, detail=mensaje_error)
    
    # Actualizar solo los campos que se enviaron
    if data.habitacion_id is not None:
        # Verificar que la habitación existe
        habitacion_nueva = db.get(Habitacion, data.habitacion_id)
        if not habitacion_nueva:
            raise HTTPException(status_code=400, detail="Habitación no encontrada")
        
        habitacion_anterior = db.get(Habitacion, reserva.habitacion_id)
        print(f"🔄 [PUT /reservas/{reserva_id}] Cambiando habitación: {reserva.habitacion_id} (Hab. #{habitacion_anterior.numero if habitacion_anterior else 'N/A'}) -> {data.habitacion_id} (Hab. #{habitacion_nueva.numero})")
        
        reserva.habitacion_id = data.habitacion_id
    
    if data.nombre_huesped is not None:
        reserva.nombre_huesped = data.nombre_huesped
    
    if data.precio is not None:
        reserva.total_estadia = data.precio
    
    if data.seña is not None:
        reserva.seña = data.seña
    
    if data.forma_pago is not None:
        reserva.forma_pago = data.forma_pago
    
    if data.fecha_checkin is not None:
        reserva.fecha_checkin = data.fecha_checkin
    
    if data.fecha_checkout is not None:
        reserva.fecha_checkout = data.fecha_checkout
    
    # Guardar el ID de habitación que estamos asignando antes del commit
    habitacion_id_asignado = data.habitacion_id if data.habitacion_id is not None else reserva.habitacion_id
    
    # Asegurarse de que el objeto esté marcado como modificado
    if data.habitacion_id is not None:
        reserva.habitacion_id = data.habitacion_id
    
    db.add(reserva)
    db.flush()  # Forzar que los cambios se envíen a la BD sin hacer commit aún
    
    # Verificar antes del commit
    print(f"🔍 [PUT /reservas/{reserva_id}] Antes del commit - reserva.habitacion_id = {reserva.habitacion_id}")
    
    db.commit()
    
    # Limpiar la sesión y obtener la reserva directamente de la BD
    db.expire_all()  # Invalidar todos los objetos en caché
    reserva_verificada = db.get(Reserva, reserva_id)
    
    if reserva_verificada:
        habitacion_final = db.get(Habitacion, reserva_verificada.habitacion_id)
        if habitacion_final:
            print(f"✅ [PUT /reservas/{reserva_id}] Cambio completado - Reserva #{reserva_id} ahora en Habitación #{habitacion_final.numero} (ID: {reserva_verificada.habitacion_id})")
            # Verificar que el cambio se aplicó correctamente
            if data.habitacion_id is not None and reserva_verificada.habitacion_id != data.habitacion_id:
                print(f"❌ [PUT /reservas/{reserva_id}] ERROR CRÍTICO: Se intentó asignar habitación ID {data.habitacion_id} pero la reserva tiene ID {reserva_verificada.habitacion_id}")
                raise HTTPException(status_code=500, detail=f"Error al actualizar habitación. Se intentó asignar ID {data.habitacion_id} pero se guardó ID {reserva_verificada.habitacion_id}")
        else:
            print(f"⚠️ [PUT /reservas/{reserva_id}] Cambio completado pero habitación con ID {reserva_verificada.habitacion_id} no encontrada")
    else:
        print(f"❌ [PUT /reservas/{reserva_id}] ERROR: No se pudo verificar la reserva después del commit")
        raise HTTPException(status_code=500, detail="Error al verificar la reserva después de actualizar")
    
    return {
        "mensaje": "Reserva actualizada correctamente",
        "habitacion_id": reserva_verificada.habitacion_id,
        "habitacion_numero": habitacion_final.numero if habitacion_final else None
    }

# ─────────── ENDPOINT PARA ELIMINAR RESERVA ───────────
@app.delete("/reservas/{reserva_id}")
def eliminar_reserva(
    reserva_id: int,
    db: Session = Depends(obtener_db),
    token: dict = Depends(verificar_token)
):
    reserva = db.get(Reserva, reserva_id)
    if not reserva:
        raise HTTPException(status_code=404, detail="Reserva no encontrada")
    
    # Cancelar es la forma correcta de deshacer una reserva cargada por error, y
    # quien la carga es el empleado. Cuando esto era sólo del dueño, el empleado
    # usaba el botón de check-out para lo mismo, que no libera la habitación.
    # No se borra la fila: se marca cancelada, así queda el historial.
    reserva.estado = "cancelada"
    db.add(reserva)
    db.commit()
    return {"mensaje": "Reserva cancelada correctamente", "estado": "cancelada"}

# ─────────── ENDPOINTS EXISTENTES DE RESERVAS ───────────
@app.patch("/reservas/{reserva_id}/checkout")
def realizar_checkout(reserva_id: int, db: Session = Depends(obtener_db), token: dict = Depends(verificar_token)):
    """Marca la salida del huésped.

    Lo que define que la reserva terminó es `estado`, no la fecha. Antes acá se
    pisaba `fecha_checkout` con la fecha de AYER, lo que borraba para siempre la
    salida real y descontaba una noche que el huésped sí había dormido.

    Ahora la fecha sólo se toca cuando el huésped se va ANTES de lo previsto, y
    se acorta hasta HOY (el día en que efectivamente deja la habitación), nunca
    más atrás. Si se va el día previsto, o más tarde, la fecha queda intacta.
    """
    reserva = db.get(Reserva, reserva_id)
    if not reserva:
        raise HTTPException(status_code=404, detail="Reserva no encontrada")

    if reserva.estado == "cancelada":
        raise HTTPException(
            status_code=400, detail="La reserva está cancelada: no corresponde check-out"
        )

    hoy = obtener_fecha_argentina().date()
    dia_checkin = dia_argentina(reserva.fecha_checkin)
    dia_checkout = dia_argentina(reserva.fecha_checkout)

    # Una estadía que no empezó no se puede cerrar. Si se permitía, la reserva
    # quedaba "completada" pero con sus fechas futuras intactas: el piso de
    # abajo, max(hoy, checkin + 1 noche), cae DESPUÉS de la salida cuando el
    # huésped todavía no entró, así que no había nada que acortar. Y como todo
    # el sistema da por hecho que una reserva completada ya tiene su salida en
    # el pasado (ver availability_repo.listar_disponibles), la habitación
    # quedaba bloqueada para siempre en esos días — y la estadía, que nunca
    # ocurrió, se contaba como ingreso cobrado.
    if dia_checkin is not None and hoy < dia_checkin:
        raise HTTPException(
            status_code=400,
            detail=(
                f"La estadía todavía no empezó: el huésped entra el "
                f"{dia_checkin.strftime('%d/%m/%Y')}. Si la reserva se cargó "
                f"por error, cancelala en vez de hacerle check-out."
            ),
        )

    salida_anticipada = False
    if dia_checkin is not None and dia_checkout is not None:
        # Nunca por debajo de una noche: una reserva no puede terminar el mismo
        # día que empieza sin dejar la estadía en cero noches.
        nuevo_dia = max(hoy, dia_checkin + timedelta(days=1))
        if nuevo_dia < dia_checkout:
            reserva.fecha_checkout = datetime.combine(
                nuevo_dia, datetime.min.time()
            ).replace(tzinfo=ARGENTINA_TZ)
            salida_anticipada = True

    reserva.estado = "completada"

    db.add(reserva)
    db.commit()
    db.refresh(reserva)

    return {
        "mensaje": "Checkout realizado",
        "estado": "completada",
        "salida_anticipada": salida_anticipada,
        "fecha_checkout": reserva.fecha_checkout.isoformat(),
    }

@app.patch("/reservas/{reserva_id}/pago")
def actualizar_forma_pago(reserva_id: int, data: ActualizarPagoEntrada, db: Session = Depends(obtener_db), token: dict = Depends(verificar_token)):
    reserva = db.get(Reserva, reserva_id)
    if not reserva:
        raise HTTPException(status_code=404, detail="Reserva no encontrada")
    reserva.forma_pago = data.forma_pago
    db.add(reserva)
    db.commit()
    return {"mensaje": "Forma de pago actualizada"}

@app.patch("/reservas/{reserva_id}/actualizar-sena")
def actualizar_estado_sena(
    reserva_id: int,
    estado: str = Query(..., description="'Seña Recibida' o 'Seña Pendiente'"),
    db: Session = Depends(obtener_db),
    token: dict = Depends(verificar_token)
):
    """
    Actualiza el estado de la seña de una reserva
    """
    reserva = db.get(Reserva, reserva_id)
    if not reserva:
        raise HTTPException(status_code=404, detail="Reserva no encontrada")
    
    # Validar estados permitidos
    estados_permitidos = ["Seña Recibida", "Seña Pendiente", "Pagado Completo", "Cancelado"]
    if estado not in estados_permitidos:
        raise HTTPException(
            status_code=400, 
            detail=f"Estado inválido. Estados permitidos: {', '.join(estados_permitidos)}"
        )
    
    estado_anterior = reserva.forma_pago
    reserva.forma_pago = estado

    db.add(reserva)
    db.commit()

    print(f"📋 Reserva {reserva_id}: Estado actualizado de '{estado_anterior}' a '{estado}'")

    return {
        "mensaje": f"Estado de seña actualizado correctamente",
        "reserva_id": reserva_id,
        "estado_anterior": estado_anterior,
        "estado_nuevo": estado,
        "seña": reserva.seña,
        "total": reserva.total_estadia
    }

@app.post("/setup-habitaciones")
def configurar_habitaciones_completas(db: Session = Depends(obtener_db)):
    """
    Configura todas las 15 habitaciones del Complejo Santino (idempotente).
    
    - Crea habitaciones faltantes (1..15)
    - Actualiza capacidad si está NULL o incorrecta
    - Actualiza precio si está NULL o incorrecto
    - No duplica por número
    - Seguro de ejecutar múltiples veces
    
    Returns:
        Resumen: creadas, actualizadas, intactas
    """
    import logging
    logger = logging.getLogger(__name__)
    
    try:
        # Configuración real de habitaciones del Complejo Santino
        # Basada en las reglas de negocio: capacidades según número
        habitaciones_config = [
            # Habitaciones Estándar para 5 personas (1-4)
            {"numero": 1, "tipo": "Estándar", "capacidad": 5, "precio": 110000},
            {"numero": 2, "tipo": "Estándar", "capacidad": 5, "precio": 110000},
            {"numero": 3, "tipo": "Estándar", "capacidad": 5, "precio": 110000},
            {"numero": 4, "tipo": "Estándar", "capacidad": 5, "precio": 110000},
            
            # Habitación Estándar para 3 personas (5)
            {"numero": 5, "tipo": "Estándar", "capacidad": 3, "precio": 85000},
            
            # Habitaciones Estándar para 2 personas (6, 11)
            {"numero": 6, "tipo": "Estándar", "capacidad": 2, "precio": 70000},
            {"numero": 11, "tipo": "Estándar", "capacidad": 2, "precio": 70000},
            
            # Habitación Estándar para 6 personas (7)
            {"numero": 7, "tipo": "Estándar", "capacidad": 6, "precio": 125000},
            
            # Habitaciones Estándar para 3 personas (8, 9)
            {"numero": 8, "tipo": "Estándar", "capacidad": 3, "precio": 85000},
            {"numero": 9, "tipo": "Estándar", "capacidad": 3, "precio": 85000},
            
            # Habitación Estándar para 7 personas (10)
            {"numero": 10, "tipo": "Estándar", "capacidad": 7, "precio": 140000},
            
            # Habitaciones Confort para 4 personas (12-15)
            {"numero": 12, "tipo": "Confort", "capacidad": 4, "precio": 100000},
            {"numero": 13, "tipo": "Confort", "capacidad": 4, "precio": 100000},
            {"numero": 14, "tipo": "Confort", "capacidad": 4, "precio": 100000},
            {"numero": 15, "tipo": "Confort", "capacidad": 4, "precio": 100000},
        ]
        
        creadas = []
        actualizadas = []
        intactas = []
        
        for config in habitaciones_config:
            # Buscar habitación existente por número (único)
            habitacion_existente = db.exec(
                select(Habitacion).where(Habitacion.numero == config["numero"])
            ).first()
            
            descripcion = f"Habitación {config['tipo']} para {config['capacidad']} personas"
            
            # Info especial para hab. 6 y 11
            if config["numero"] in [6, 11]:
                descripcion += " (1 persona: $40,000 | 2 personas: $50,000)"
            
            if habitacion_existente:
                # Verificar si necesita actualización
                necesita_actualizacion = False
                
                # Actualizar capacidad si es NULL o incorrecta
                if habitacion_existente.capacidad is None or habitacion_existente.capacidad != config["capacidad"]:
                    habitacion_existente.capacidad = config["capacidad"]
                    necesita_actualizacion = True
                
                # Actualizar precio si es NULL o incorrecto
                if habitacion_existente.precio is None or habitacion_existente.precio != config["precio"]:
                    habitacion_existente.precio = config["precio"]
                    necesita_actualizacion = True
                
                # Actualizar tipo si es diferente
                if habitacion_existente.tipo != config["tipo"]:
                    habitacion_existente.tipo = config["tipo"]
                    necesita_actualizacion = True
                
                # Actualizar descripción siempre (puede haber cambiado)
                habitacion_existente.descripcion = descripcion
                
                if necesita_actualizacion:
                    db.add(habitacion_existente)
                    actualizadas.append(config["numero"])
                    logger.info(f"Habitación {config['numero']} actualizada: capacidad={config['capacidad']}, precio={config['precio']}")
                else:
                    intactas.append(config["numero"])
            else:
                # Crear nueva habitación
                nueva_habitacion = Habitacion(
                    numero=config["numero"],
                    tipo=config["tipo"],
                    capacidad=config["capacidad"],
                    precio=config["precio"],
                    descripcion=descripcion
                )
                db.add(nueva_habitacion)
                creadas.append(config["numero"])
                logger.info(f"Habitación {config['numero']} creada: capacidad={config['capacidad']}, precio={config['precio']}")
        
        db.commit()
        logger.info(f"Setup habitaciones completado: {len(creadas)} creadas, {len(actualizadas)} actualizadas, {len(intactas)} intactas")
        
        return {
            "success": True,
            "mensaje": f"✅ Complejo Santino - 15 habitaciones configuradas correctamente",
            "resumen": {
                "creadas": len(creadas),
                "actualizadas": len(actualizadas),
                "intactas": len(intactas),
                "total": len(habitaciones_config)
            },
            "detalle": {
                "creadas": creadas,
                "actualizadas": actualizadas,
                "intactas": intactas
            },
            "detalles": {
                "estandar_5_personas": "Hab. 1-4: $110,000 (capacidad 5)",
                "estandar_3_personas": "Hab. 5,8,9: $85,000 (capacidad 3)", 
                "estandar_2_personas": "Hab. 6,11: $70,000 (capacidad 2)",
                "estandar_6_personas": "Hab. 7: $125,000 (capacidad 6)",
                "estandar_7_personas": "Hab. 10: $140,000 (capacidad 7)",
                "confort_4_personas": "Hab. 12-15: $100,000 (capacidad 4)"
            }
        }
        
    except Exception as e:
        logger.error(f"Error al configurar habitaciones: {e}", exc_info=True)
        return {"success": False, "error": str(e)}

# 2. ENDPOINT PARA VERIFICAR DISPONIBILIDAD
# ✅ FUNCIÓN CORREGIDA - Reemplazar en el backend
@app.get("/verificar-disponibilidad")
def verificar_disponibilidad(
    checkin: str,
    checkout: str,
    huespedes: int,
    tipo_preferido: str = Query(None, description="Estándar o Confort"),
    db: Session = Depends(obtener_db)
):
    """
    Verifica disponibilidad para fechas y número de huéspedes específicos
    """
    try:
        print(f"🔍 Verificando disponibilidad:")
        print(f"   - Fechas: {checkin} a {checkout}")
        print(f"   - Huéspedes: {huespedes}")
        print(f"   - Tipo preferido: {tipo_preferido}")
        
        # Convertir fechas
        fecha_checkin = datetime.strptime(checkin, "%Y-%m-%d").replace(tzinfo=ARGENTINA_TZ)
        fecha_checkout = datetime.strptime(checkout, "%Y-%m-%d").replace(tzinfo=ARGENTINA_TZ)
        
        # ✅ OBTENER TODAS LAS HABITACIONES SIN FILTRO DE CAPACIDAD PRIMERO
        todas_habitaciones = db.exec(select(Habitacion)).all()
        print(f"📊 Total habitaciones en BD: {len(todas_habitaciones)}")
        
        # ✅ FILTRAR POR CAPACIDAD (>= huéspedes, no solo ==)
        habitaciones_adecuadas = [h for h in todas_habitaciones if h.capacidad >= huespedes]
        print(f"📊 Habitaciones con capacidad >= {huespedes}: {len(habitaciones_adecuadas)}")
        
        # Mostrar detalles para debug
        for hab in habitaciones_adecuadas:
            print(f"   - Hab {hab.numero}: capacidad {hab.capacidad}, tipo {hab.tipo}")
        
        # ✅ FILTRAR POR TIPO SI SE ESPECIFICA
        if tipo_preferido:
            habitaciones_filtradas = [h for h in habitaciones_adecuadas if h.tipo == tipo_preferido]
            print(f"📊 Después de filtrar por tipo '{tipo_preferido}': {len(habitaciones_filtradas)}")
            habitaciones_adecuadas = habitaciones_filtradas
        
        # ✅ VERIFICAR DISPONIBILIDAD EN FECHAS
        habitaciones_disponibles = []
        
        for habitacion in habitaciones_adecuadas:
            print(f"🔍 Verificando habitación {habitacion.numero}...")
            
            # Buscar reservas que se solapen con las fechas solicitadas (excluir canceladas)
            reservas_solapadas = db.exec(
                select(Reserva).where(
                    Reserva.habitacion_id == habitacion.id,
                    Reserva.fecha_checkin < fecha_checkout,  # Reserva empieza antes del checkout
                    Reserva.fecha_checkout > fecha_checkin,  # Reserva termina después del checkin
                    Reserva.estado != "cancelada"  # Excluir reservas canceladas
                )
            ).all()
            
            print(f"   - Reservas encontradas: {len(reservas_solapadas)}")
            for r in reservas_solapadas:
                print(f"     • {r.nombre_huesped}: {r.fecha_checkin.date()} a {r.fecha_checkout.date()}")
            
            # Si no hay reservas solapadas, la habitación está disponible
            if not reservas_solapadas:
                # El precio de la noche según el modo que rija hoy.
                precio_mostrar = calcular_precio_dinamico(habitacion, fecha_checkin, fecha_checkout, db)
                descuento_noche = float(habitacion.descuento_transferencia or 0)

                habitaciones_disponibles.append({
                    "id": habitacion.id,
                    "numero": habitacion.numero,
                    "tipo": habitacion.tipo,
                    "capacidad": habitacion.capacidad,
                    "precio": precio_mostrar,
                    # Lo que paga por noche quien transfiere, para que la web
                    # pueda mostrar las dos puntas sin recalcular nada.
                    "precio_transferencia": max(0.0, precio_mostrar - descuento_noche),
                    "descuento_transferencia": descuento_noche,
                    "precio_fijo": habitacion.precio,  # Precio fijo original (si existe)
                    "precio_minimo": habitacion.precio_minimo,
                    "precio_maximo": habitacion.precio_maximo,
                    "descripcion": habitacion.descripcion
                })
                print(f"   ✅ Habitación {habitacion.numero} DISPONIBLE - Precio: ${precio_mostrar}")
            else:
                print(f"   ❌ Habitación {habitacion.numero} OCUPADA")
        
        print(f"🎯 RESULTADO: {len(habitaciones_disponibles)} habitaciones disponibles")
        
        # Organizar por tipo
        disponibles_por_tipo = {}
        for hab in habitaciones_disponibles:
            tipo = hab["tipo"]
            if tipo not in disponibles_por_tipo:
                disponibles_por_tipo[tipo] = []
            disponibles_por_tipo[tipo].append(hab)
        
        resultado = {
            "disponible": len(habitaciones_disponibles) > 0,
            "habitaciones_libres": len(habitaciones_disponibles),
            "total_habitaciones_adecuadas": len(habitaciones_adecuadas),
            "fechas": {
                "checkin": checkin,
                "checkout": checkout
            },
            "huespedes": huespedes,
            "habitaciones_disponibles": habitaciones_disponibles,
            "disponibles_por_tipo": disponibles_por_tipo,
            "recomendacion": seleccionar_mejor_habitacion(habitaciones_disponibles, huespedes, tipo_preferido),
            # ✅ INFORMACIÓN DE DEBUG
            "debug": {
                "total_habitaciones_bd": len(todas_habitaciones),
                "capacidades_disponibles": [h.capacidad for h in todas_habitaciones],
                "habitaciones_capacidad_suficiente": len(habitaciones_adecuadas),
                "tipo_filtro_aplicado": tipo_preferido
            }
        }
        
        print(f"📤 Enviando respuesta: {resultado['disponible']}")
        return resultado
        
    except Exception as e:
        print(f"💥 Error en verificar_disponibilidad: {str(e)}")
        import traceback
        traceback.print_exc()
        
        return {
            "disponible": False,
            "error": f"Error al verificar disponibilidad: {str(e)}",
            "habitaciones_libres": 0,
            "habitaciones_disponibles": []
        }

def seleccionar_mejor_habitacion(habitaciones_disponibles, huespedes, tipo_preferido):
    """
    Selecciona la mejor habitación basada en criterios de optimización
    """
    if not habitaciones_disponibles:
        return None
    
    # Filtrar por tipo preferido si se especifica
    if tipo_preferido:
        habitaciones_filtradas = [h for h in habitaciones_disponibles if h["tipo"] == tipo_preferido]
        if habitaciones_filtradas:
            habitaciones_disponibles = habitaciones_filtradas
    
    # Ordenar por criterios de preferencia:
    # 1. Capacidad exacta o lo más cercana posible
    # 2. Precio (menor es mejor)
    # 3. Número de habitación (menor es mejor)
    
    def criterio_seleccion(habitacion):
        diferencia_capacidad = habitacion["capacidad"] - huespedes
        # Penalizar mucho si la capacidad es menor (no debería pasar)
        if diferencia_capacidad < 0:
            diferencia_capacidad = 100
        
        return (diferencia_capacidad, habitacion["precio"], habitacion["numero"])
    
    mejor_habitacion = min(habitaciones_disponibles, key=criterio_seleccion)
    
    return {
        "habitacion_recomendada": mejor_habitacion,
        "razon": f"Mejor opción para {huespedes} huéspedes: capacidad {mejor_habitacion['capacidad']}, precio {formatear_pesos(mejor_habitacion['precio'])}"
    }


@app.get("/reservas/senas-pendientes")
def obtener_reservas_senas_pendientes(db: Session = Depends(obtener_db), token: dict = Depends(verificar_token)):
    """
    Obtiene todas las reservas con seña pendiente
    """
    reservas_pendientes = db.exec(
        select(Reserva).where(
            Reserva.forma_pago.in_(["Seña Pendiente", "Pendiente - Reserva Web"]),
            Reserva.estado != "cancelada"  # Excluir reservas canceladas
        )
    ).all()
    
    resultado = []
    for reserva in reservas_pendientes:
        # Obtener datos del cliente
        cliente = db.get(Cliente, reserva.cliente_id)
        # Obtener datos de la habitación
        habitacion = db.get(Habitacion, reserva.habitacion_id)
        
        resultado.append({
            "reserva_id": reserva.id,
            "cliente": {
                "nombre": cliente.nombre if cliente else "Cliente no encontrado",
                "dni": cliente.dni if cliente else "N/A",
                "celular": cliente.celular if cliente else "N/A"
            },
            "habitacion": {
                "numero": habitacion.numero if habitacion else "N/A",
                "tipo": habitacion.tipo if habitacion else "N/A"
            },
            "fecha_checkin": reserva.fecha_checkin.strftime("%Y-%m-%d"),
            "fecha_checkout": reserva.fecha_checkout.strftime("%Y-%m-%d"),
            "seña": reserva.seña,
            "total_estadia": reserva.total_estadia,
            "estado": reserva.forma_pago,
            "dias_restantes": (reserva.fecha_checkin - obtener_fecha_argentina()).days
        })
    
    return {
        "total_pendientes": len(resultado),
        "monto_total_pendiente": sum(r["seña"] for r in resultado),
        "reservas": resultado
    }

@app.get("/estadisticas/senas")
def estadisticas_senas(db: Session = Depends(obtener_db), token: dict = Depends(verificar_token)):
    """
    Obtiene estadísticas sobre el estado de las señas
    """
    todas_reservas = db.exec(
        select(Reserva).where(Reserva.estado != "cancelada")  # Excluir reservas canceladas
    ).all()
    
    estadisticas = {
        "total_reservas": len(todas_reservas),
        "senas_pendientes": 0,
        "senas_recibidas": 0,
        "pagado_completo": 0,
        "otros_estados": 0,
        "monto_pendiente": 0,
        "monto_recibido": 0
    }
    
    for reserva in todas_reservas:
        estado = reserva.forma_pago.lower()
        
        if "pendiente" in estado:
            estadisticas["senas_pendientes"] += 1
            estadisticas["monto_pendiente"] += reserva.seña
        elif "recibida" in estado:
            estadisticas["senas_recibidas"] += 1
            estadisticas["monto_recibido"] += reserva.seña
        elif "pagado" in estado or "completo" in estado:
            estadisticas["pagado_completo"] += 1
            estadisticas["monto_recibido"] += reserva.total_estadia
        else:
            estadisticas["otros_estados"] += 1
    
    return estadisticas

# ─────────── ENDPOINT PÚBLICO PARA RESERVAS WEB (CORREGIDO) ───────────
@app.post("/reservas-web")
def crear_reserva_desde_web(data: ReservaWeb, db: Session = Depends(obtener_db)):
    try:
        print(f"🌐 Reserva recibida desde página web")
        print(f"📥 Datos recibidos: {data}")
        print(f"💰 Monto seña recibido: {data.montoSeña}")
        print(f"💳 Tipo de pago: {data.tipoPago}")
        
        # Convertir fechas string a datetime
        try:
            fecha_checkin = datetime.strptime(data.checkin, "%Y-%m-%d").replace(tzinfo=ARGENTINA_TZ)
            fecha_checkout = datetime.strptime(data.checkout, "%Y-%m-%d").replace(tzinfo=ARGENTINA_TZ)
        except ValueError as e:
            print(f"❌ Error en formato de fechas: {e}")
            raise HTTPException(status_code=400, detail=f"Formato de fecha inválido: {e}")
        
        # ✅ VERIFICAR DISPONIBILIDAD INTELIGENTE
        tipo_preferido = data.roomType if data.roomType in ["Estándar", "Confort"] else None
        
        disponibilidad = verificar_disponibilidad(
            checkin=data.checkin,
            checkout=data.checkout,
            huespedes=data.guests,
            tipo_preferido=tipo_preferido,
            db=db
        )
        
        if not disponibilidad["disponible"]:
            return {
                "success": False,
                "error": f"No hay habitaciones disponibles para {data.guests} huéspedes del {data.checkin} al {data.checkout}",
                "alternativas": "Por favor selecciona otras fechas o contacta al hotel"
            }
        
        # Obtener la habitación recomendada
        habitacion_recomendada = disponibilidad["recomendacion"]["habitacion_recomendada"]
        habitacion_id = habitacion_recomendada["id"]
        precio_por_noche = habitacion_recomendada["precio"]
        
        print(f"✅ Habitación asignada automáticamente: {habitacion_recomendada['numero']} ({habitacion_recomendada['tipo']})")
        
        # Crear cliente automáticamente
        nombre_completo = f"{data.firstName} {data.lastName}"
        
        # Verificar si el cliente ya existe por teléfono o email
        cliente_existente = db.exec(
            select(Cliente).where(
                (Cliente.celular == data.phone) | 
                (Cliente.nombre == nombre_completo)
            )
        ).first()
        
        if cliente_existente:
            cliente = cliente_existente
            print(f"✅ Cliente existente encontrado: {cliente.nombre}")
        else:
            # Crear nuevo cliente: usar DNI real si lo mandó la web, sino placeholder
            dni_web = data.dni if data.dni else f"WEB-{data.phone[-8:]}"
            cliente = Cliente(
                nombre=nombre_completo,
                dni=dni_web,
                celular=data.phone,
                patente=None
            )
            db.add(cliente)
            db.commit()
            db.refresh(cliente)
            print(f"✅ Nuevo cliente creado: {cliente.nombre} (DNI: {dni_web})")
        
        # Precio por el mismo camino que el panel y el bot. Antes acá se
        # recalculaba a mano, y la mascota se cobraba una sola vez mientras el
        # bot la cobraba por noche: la misma estadía salía distinta según por
        # dónde entrara el huésped.
        habitacion_db = db.get(Habitacion, habitacion_id)
        precios = cotizar_estadia(
            habitacion_db, fecha_checkin, fecha_checkout, data.pet, db, data.tipoPago
        )
        noches = precios["noches"]
        precio_por_noche = precios["precio_por_noche"]
        precio_total = precios["precio_total"]

        if data.pet:
            print(f"🐾 Costo de mascota: +${precios['extra_mascota']:,.0f} ({noches} noche/s)")
        if precios["descuento_transferencia"]:
            print(f"🏦 Descuento por transferencia: -${precios['descuento_transferencia']:,.0f}")
        
        # ✅ PROCESAR SEÑA Y TIPO DE PAGO CORRECTAMENTE
        # Usar el monto de seña enviado desde el frontend (50% calculado)
        monto_sena = data.montoSeña if data.montoSeña is not None else (precio_total * 0.5)
        
        # Establecer estado según el tipo de pago
        if data.tipoPago == "transferencia":
            estado_pago = "Seña Pendiente"
        else:
            estado_pago = "Pendiente - Reserva Web"
        
        print(f"💰 Seña calculada: ${monto_sena:,.0f}")
        print(f"📋 Estado de pago: {estado_pago}")
        
        # Crear reserva con seña y estado correctos
        reserva = Reserva(
            cliente_id=cliente.id,
            habitacion_id=habitacion_id,
            fecha_checkin=fecha_checkin,
            fecha_checkout=fecha_checkout,
            seña=monto_sena,  # ✅ AHORA GUARDA LA SEÑA CORRECTAMENTE
            total_estadia=precio_total,
            forma_pago=estado_pago,  # ✅ ESTABLECE EL ESTADO CORRECTO
            nombre_huesped=nombre_completo,
            origen="web",
            mascota=bool(data.pet)
        )
        db.add(reserva)
        db.commit()
        db.refresh(reserva)
        
        # Número de confirmación
        numero_confirmacion = f"CS{reserva.id:08d}"
        
        print(f"🎉 Reserva web creada exitosamente:")
        print(f"   - ID: {reserva.id}")
        print(f"   - Cliente: {nombre_completo}")
        print(f"   - Habitación: {habitacion_recomendada['numero']} ({habitacion_recomendada['tipo']})")
        print(f"   - Capacidad: {habitacion_recomendada['capacidad']} personas")
        print(f"   - Fechas: {data.checkin} a {data.checkout} ({noches} noches)")
        print(f"   - Precio total: ${precio_total:,}")
        print(f"   - Seña: ${monto_sena:,}")
        print(f"   - Estado: {estado_pago}")
        print(f"   - Confirmación: {numero_confirmacion}")
        
        return {
            "success": True,
            "mensaje": "Reserva confirmada y habitación asignada automáticamente",
            "confirmacion": numero_confirmacion,
            "habitacion_asignada": {
                "numero": habitacion_recomendada["numero"],
                "tipo": habitacion_recomendada["tipo"],
                "capacidad": habitacion_recomendada["capacidad"]
            },
            "precio_total": precio_total,
            "precio_por_noche": precio_por_noche,
            "seña_requerida": monto_sena,  # ✅ DEVUELVE EL MONTO DE SEÑA
            "estado_pago": estado_pago,  # ✅ DEVUELVE EL ESTADO
            "noches": noches,
            "checkin": data.checkin,
            "checkout": data.checkout,
            "huespedes": data.guests,
            "cliente": nombre_completo,
            "reserva_id": reserva.id,
            "cliente_id": cliente.id,
            "mascota": data.pet,
            "tipo_pago": data.tipoPago
        }
        
    except HTTPException:
        # Re-lanzar HTTPExceptions
        raise
    except Exception as e:
        print(f"💥 Error completo al procesar reserva web: {str(e)}")
        import traceback
        traceback.print_exc()
        
        return {
            "success": False, 
            "error": f"Error interno del servidor: {str(e)}"
        }

# ─────────── ENDPOINTS PARA WHATSAPP BOT ───────────
@app.post("/api/disponibilidad-inteligente")
def disponibilidad_inteligente(data: DisponibilidadInteligenteEntrada, db: Session = Depends(obtener_db)):
    """
    Endpoint inteligente para verificar disponibilidad y encontrar la mejor habitación.
    
    Usa el service de disponibilidad que encapsula toda la lógica de negocio.
    """
    import logging
    logger = logging.getLogger(__name__)
    
    try:
        logger.info(f"Verificando disponibilidad: checkin={data.checkin}, checkout={data.checkout}, personas={data.personas}, mascota={data.mascota}")
        
        # Convertir fechas
        fecha_checkin = datetime.strptime(data.checkin, "%Y-%m-%d").replace(tzinfo=ARGENTINA_TZ)
        fecha_checkout = datetime.strptime(data.checkout, "%Y-%m-%d").replace(tzinfo=ARGENTINA_TZ)
        
        # Validar fechas
        if fecha_checkout <= fecha_checkin:
            raise HTTPException(status_code=400, detail="La fecha de egreso debe ser posterior a la fecha de ingreso")
        
        # Importar service (aquí para evitar imports circulares)
        from app.services.availability_service import (
            get_available_rooms,
            pick_best_room,
            calculate_pricing,
            calculate_nights,
            EXTRA_MASCOTA_POR_NOCHE
        )
        
        # Obtener habitaciones disponibles usando el service
        habitaciones_disponibles = get_available_rooms(
            session=db,
            checkin=fecha_checkin,
            checkout=fecha_checkout,
            personas=data.personas
        )

        # Excluir habitaciones ya asignadas en consultas anteriores (multi-habitación)
        if data.exclude_habitacion_ids:
            habitaciones_disponibles = [h for h in habitaciones_disponibles if h.id not in data.exclude_habitacion_ids]

        logger.info(f"Habitaciones candidatas encontradas: {len(habitaciones_disponibles)}")
        
        # Seleccionar la mejor habitación
        mejor_habitacion = pick_best_room(habitaciones_disponibles, data.personas)
        
        if not mejor_habitacion:
            logger.warning(f"No hay habitaciones disponibles para {data.personas} personas en fechas {data.checkin} a {data.checkout}")
            return {
                "disponible": False,
                "mensaje": f"No hay habitaciones disponibles para {data.personas} personas en las fechas solicitadas",
                "habitacion_seleccionada": None,
                "precios": None,
                "extras": None
            }
        
        logger.info(f"Mejor habitación seleccionada: Hab {mejor_habitacion.numero} (capacidad={mejor_habitacion.capacidad})")
        
        noches = calculate_nights(fecha_checkin, fecha_checkout)
        precios = cotizar_estadia(
            mejor_habitacion, fecha_checkin, fecha_checkout, data.mascota, db
        )
        
        # Preparar extras
        extras = None
        if data.mascota:
            extras = {
                "mascota": {
                    "incluida": True,
                    "precio_por_noche": 7000,
                    "total": precios["extra_mascota"]
                }
            }
        
        logger.info(f"Disponibilidad verificada: Hab {mejor_habitacion.numero} disponible, precio_total={precios['precio_total']}")
        
        return {
            "disponible": True,
            "mensaje": f"Habitación {mejor_habitacion.numero} disponible",
            "habitacion_seleccionada": {
                "id": mejor_habitacion.id,
                "numero": mejor_habitacion.numero,
                "tipo": mejor_habitacion.tipo,
                "capacidad": mejor_habitacion.capacidad,
                "descripcion": mejor_habitacion.descripcion
            },
            "precios": precios,
            "extras": extras,
            "fechas": {
                "checkin": data.checkin,
                "checkout": data.checkout
            }
        }
        
    except ValueError as e:
        logger.error(f"Error de formato de fecha: {str(e)}")
        raise HTTPException(status_code=400, detail=f"Formato de fecha inválido: {str(e)}")
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error en disponibilidad-inteligente: {str(e)}", exc_info=True)
        raise HTTPException(status_code=500, detail=f"Error al verificar disponibilidad: {str(e)}")

@app.post("/api/reservas/bot")
def crear_reserva_bot(data: ReservaBotEntrada, db: Session = Depends(obtener_db)):
    """
    Crea una reserva desde WhatsApp Bot.
    Estado inicial: PENDIENTE_SEÑA
    Valida disponibilidad antes de crear.
    Calcula total y seña (50%).
    """
    try:
        print(f"🤖 [WhatsApp Bot] Creando reserva:")
        print(f"   - Cliente: {data.nombre_completo}")
        print(f"   - DNI: {data.dni}")
        print(f"   - Habitación: {data.habitacion_id}")
        print(f"   - Fechas: {data.fecha_ingreso} a {data.fecha_egreso}")
        print(f"   - Mascota: {data.mascota}")
        
        # Convertir fechas
        fecha_checkin = datetime.strptime(data.fecha_ingreso, "%Y-%m-%d").replace(tzinfo=ARGENTINA_TZ)
        fecha_checkout = datetime.strptime(data.fecha_egreso, "%Y-%m-%d").replace(tzinfo=ARGENTINA_TZ)
        
        # Validar fechas
        if fecha_checkout <= fecha_checkin:
            raise HTTPException(status_code=400, detail="La fecha de egreso debe ser posterior a la fecha de ingreso")
        
        # Verificar que la habitación exista
        habitacion = db.get(Habitacion, data.habitacion_id)
        if not habitacion:
            raise HTTPException(status_code=404, detail=f"Habitación {data.habitacion_id} no encontrada")
        
        # Validar capacidad
        if habitacion.capacidad < data.cantidad_personas:
            raise HTTPException(
                status_code=400, 
                detail=f"La habitación {habitacion.numero} tiene capacidad para {habitacion.capacidad} personas, se solicitaron {data.cantidad_personas}"
            )
        
        # ✅ VALIDAR DISPONIBILIDAD - Verificar que la habitación siga libre.
        # Sólo una reserva cancelada libera la habitación: el mismo criterio que
        # usan el panel y list_available_rooms. Una reserva "completada" ya tiene
        # su fecha de salida ajustada al día real (ver PATCH /checkout), así que
        # el solape de fechas alcanza para saber si la habitación está libre.
        # Con el ORM y no con text(): en SQL crudo los datetime van directo al
        # driver y en SQLite se comparan como strings, con lo que una salida y
        # una entrada el mismo día se leen como solape (ver fecha_para_sql).
        reservas_solapadas = db.exec(
            select(Reserva.id).where(
                Reserva.habitacion_id == data.habitacion_id,
                Reserva.fecha_checkin < fecha_checkout,
                Reserva.fecha_checkout > fecha_checkin,
                Reserva.estado != "cancelada",
            )
        ).all()
        
        if reservas_solapadas:
            raise HTTPException(
                status_code=409, 
                detail=f"La habitación {habitacion.numero} ya está ocupada en las fechas solicitadas"
            )
        
        # Verificar o crear cliente
        cliente_existente = db.exec(select(Cliente).where(Cliente.dni == data.dni)).first()
        if cliente_existente:
            cliente = cliente_existente
            # Actualizar datos del cliente
            cliente.nombre = data.nombre_completo
            cliente.celular = data.celular
            if data.patente:
                cliente.patente = data.patente
            db.add(cliente)
            db.commit()
            print(f"✅ Cliente existente actualizado: {cliente.nombre}")
        else:
            cliente = Cliente(
                nombre=data.nombre_completo,
                dni=data.dni,
                celular=data.celular,
                patente=data.patente
            )
            db.add(cliente)
            db.commit()
            db.refresh(cliente)
            print(f"✅ Nuevo cliente creado: {cliente.nombre}")
        
        # Calcular noches
        noches = (fecha_checkout - fecha_checkin).days
        if noches <= 0:
            noches = 1
        
        # El bot cotizaba la estadía con `cotizar_estadia` y después guardaba la
        # reserva con `habitacion.precio`: le prometía un precio al huésped por
        # WhatsApp y registraba otro. Ahora guarda lo mismo que cotizó.
        # `precio_override` sigue existiendo para tarifas especiales (1 persona,
        # viajante de trabajo) sin tocar el precio del cuarto.
        if data.precio_override:
            precio_por_noche = data.precio_override
            precio_base = precio_por_noche * noches
            extra_mascota = EXTRA_MASCOTA_POR_NOCHE * noches if data.mascota else 0
            precio_total = precio_base + extra_mascota
        else:
            precios = cotizar_estadia(
                habitacion, fecha_checkin, fecha_checkout, data.mascota, db
            )
            precio_por_noche = precios["precio_por_noche"]
            precio_base = precios["precio_base"]
            extra_mascota = precios["extra_mascota"]
            precio_total = precios["precio_total"]

        # Calcular seña (50% del total)
        seña = precio_total * 0.5
        
        # Preparar observaciones si hay mascota
        observaciones = []
        if data.mascota:
            observaciones.append("🐾 Viaja con mascota pequeña")
            if data.observaciones_mascota:
                observaciones.append(f"Detalles mascota: {data.observaciones_mascota}")
        observaciones_texto = " | ".join(observaciones) if observaciones else None
        
        # Crear reserva con estado PENDIENTE_SEÑA
        reserva = Reserva(
            cliente_id=cliente.id,
            habitacion_id=data.habitacion_id,
            fecha_checkin=fecha_checkin,
            fecha_checkout=fecha_checkout,
            seña=seña,
            total_estadia=precio_total,
            forma_pago="PENDIENTE_SEÑA",  # Estado inicial: pendiente de seña
            nombre_huesped=data.nombre_completo + (f" ({observaciones_texto})" if observaciones_texto else ""),
            origen="whatsapp",  # Marcar origen
            mascota=bool(data.mascota)
        )
        db.add(reserva)
        db.commit()
        db.refresh(reserva)
        
        print(f"🎉 Reserva creada desde WhatsApp Bot - ID: {reserva.id}")
        print(f"   - Total: ${precio_total:,.0f}")
        print(f"   - Seña requerida: ${seña:,.0f}")
        
        return {
            "success": True,
            "mensaje": "Reserva creada exitosamente. Pendiente de seña del 50%.",
            "reserva_id": reserva.id,
            "cliente": {
                "id": cliente.id,
                "nombre": cliente.nombre,
                "dni": cliente.dni,
                "celular": cliente.celular
            },
            "habitacion": {
                "id": habitacion.id,
                "numero": habitacion.numero,
                "tipo": habitacion.tipo,
                "capacidad": habitacion.capacidad
            },
            "fechas": {
                "checkin": data.fecha_ingreso,
                "checkout": data.fecha_egreso,
                "noches": noches
            },
            "precios": {
                "precio_por_noche": precio_por_noche,
                "precio_base": precio_base,
                "extra_mascota": extra_mascota,
                "precio_total": precio_total,
                "seña_requerida": seña
            },
            "estado": "PENDIENTE_SEÑA",
            "origen": "whatsapp",
            "mascota": data.mascota
        }
        
    except HTTPException:
        raise
    except ValueError as e:
        raise HTTPException(status_code=400, detail=f"Formato de fecha inválido: {str(e)}")
    except Exception as e:
        print(f"💥 Error al crear reserva desde bot: {str(e)}")
        import traceback
        traceback.print_exc()
        raise HTTPException(status_code=500, detail=f"Error al crear reserva: {str(e)}")

@app.post("/api/reservas/bot/actualizar-sena")
def actualizar_sena_bot(
    data: ActualizarSenaBotEntrada,
    db: Session = Depends(obtener_db),
    x_bot_secret: Optional[str] = Header(None, alias="X-Bot-Secret"),
):
    """
    Actualiza el estado de la seña de una reserva creada por el bot de WhatsApp.
    Pensado para ser llamado cuando el cliente envía el comprobante de transferencia
    y Claude vision lo analiza desde n8n.

    Autenticación: header X-Bot-Secret validado contra env var BOT_SHARED_SECRET.
    Si BOT_SHARED_SECRET no está seteada, se permite el request (con warning).
    """
    import logging
    import traceback
    logger = logging.getLogger(__name__)

    ESTADOS_PERMITIDOS = [
        "Seña Pendiente Verificación",
        "Seña Recibida",
        "Seña Pendiente",
        "Cancelado",
        "Pagado Completo",
    ]

    try:
        # 1. Validar shared secret
        expected_secret = os.getenv("BOT_SHARED_SECRET")
        if expected_secret:
            if not x_bot_secret or x_bot_secret != expected_secret:
                raise HTTPException(status_code=401, detail="X-Bot-Secret inválido o ausente")
        else:
            logger.warning(
                "⚠️ BOT_SHARED_SECRET no está seteada — endpoint actualizar-sena sin autenticación"
            )

        # 2. Validar estado
        if data.estado not in ESTADOS_PERMITIDOS:
            raise HTTPException(
                status_code=400,
                detail=f"Estado '{data.estado}' no permitido. Estados válidos: {ESTADOS_PERMITIDOS}",
            )

        # 3. Validar que la reserva exista
        reserva = db.get(Reserva, data.reserva_id)
        if not reserva:
            raise HTTPException(status_code=404, detail=f"Reserva {data.reserva_id} no encontrada")

        # 4. Origen no restringido — el dueño puede confirmar reservas de cualquier origen
        estado_anterior = reserva.forma_pago

        # 5. Actualizar estado
        reserva.forma_pago = data.estado

        # 6. Agregar bloque idempotente con info del comprobante a nombre_huesped
        partes_sena = []
        if data.monto_detectado is not None:
            partes_sena.append(f"monto=${data.monto_detectado:,.0f}")
        if data.banco_origen:
            partes_sena.append(f"banco={data.banco_origen}")
        if data.titular_origen:
            partes_sena.append(f"titular={data.titular_origen}")
        if data.fecha_transferencia:
            partes_sena.append(f"fecha={data.fecha_transferencia}")
        if data.comprobante_url:
            partes_sena.append(f"comprobante={data.comprobante_url}")
        if data.observaciones_bot:
            partes_sena.append(f"nota={data.observaciones_bot}")

        if partes_sena:
            bloque_nuevo = f"[Seña verif.: {', '.join(partes_sena)}]"
            nombre_actual = reserva.nombre_huesped or ""
            patron = re.compile(r"\s*\|\s*\[Seña verif\.:[^\]]*\]|\[Seña verif\.:[^\]]*\]")
            nombre_limpio = patron.sub("", nombre_actual).strip(" |")
            if nombre_limpio:
                reserva.nombre_huesped = f"{nombre_limpio} | {bloque_nuevo}"
            else:
                reserva.nombre_huesped = bloque_nuevo

        db.add(reserva)
        db.commit()
        db.refresh(reserva)

        logger.info(
            f"🤖 [Bot actualizar-sena] reserva_id={data.reserva_id} "
            f"estado: '{estado_anterior}' → '{data.estado}' "
            f"monto_detectado={data.monto_detectado}"
        )
        print(
            f"🤖 [Bot actualizar-sena] reserva_id={data.reserva_id} "
            f"estado: '{estado_anterior}' → '{data.estado}' "
            f"monto_detectado={data.monto_detectado}"
        )

        return {
            "success": True,
            "mensaje": f"Estado de seña actualizado a '{data.estado}'",
            "reserva_id": data.reserva_id,
            "estado_anterior": estado_anterior,
            "estado_nuevo": data.estado,
            "monto_detectado": data.monto_detectado,
            "comprobante_url": data.comprobante_url,
            "total_estadia": reserva.total_estadia,
            "seña_esperada": reserva.seña,
        }

    except HTTPException:
        raise
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        logger.error(f"💥 Error en actualizar-sena: {str(e)}")
        traceback.print_exc()
        raise HTTPException(status_code=500, detail=f"Error al actualizar seña: {str(e)}")

@app.get("/api/reservas/bot/buscar")
def buscar_reservas_bot(
    celular: Optional[str] = Query(None),
    dni: Optional[str] = Query(None),
    reserva_id: Optional[int] = Query(None),
    incluir_canceladas: bool = Query(False),
    solo_pendientes: bool = Query(False),
    incluir_completadas: bool = Query(False),
    db: Session = Depends(obtener_db),
    x_bot_secret: Optional[str] = Header(None, alias="X-Bot-Secret"),
):
    """
    Búsqueda de reservas para el bot de WhatsApp.
    Filtros: celular (LIKE parcial), dni (exacto) o reserva_id.
    Si no se pasa ninguno pero solo_pendientes=true, lista todas las pendientes.
    Con solo_pendientes=true se restringe además a estado='activa' (a menos
    que incluir_completadas=true).
    Devuelve hasta 10 reservas, excluyendo canceladas por default.
    """
    import logging
    import traceback
    logger = logging.getLogger(__name__)

    ESTADOS_PENDIENTES = ["PENDIENTE_SEÑA", "Seña Pendiente", "Seña Pendiente Verificación"]

    try:
        # 1. Validar shared secret
        expected_secret = os.getenv("BOT_SHARED_SECRET")
        if expected_secret:
            if not x_bot_secret or x_bot_secret != expected_secret:
                raise HTTPException(status_code=401, detail="X-Bot-Secret inválido o ausente")
        else:
            logger.warning(
                "⚠️ BOT_SHARED_SECRET no está seteada — endpoint buscar sin autenticación"
            )

        # 2. Validar que al menos un filtro esté presente (o solo_pendientes)
        if not (celular or dni or reserva_id or solo_pendientes):
            raise HTTPException(
                status_code=400,
                detail="Debe proporcionar al menos uno de: celular, dni, reserva_id, solo_pendientes",
            )

        # 3. Construir consulta
        reservas: list[Reserva] = []

        if reserva_id is not None:
            r = db.get(Reserva, reserva_id)
            ok = r is not None
            if ok and not incluir_canceladas and r.estado == "cancelada":
                ok = False
            if ok and solo_pendientes and r.forma_pago not in ESTADOS_PENDIENTES:
                ok = False
            if ok and solo_pendientes and not incluir_completadas and r.estado != "activa":
                ok = False
            if ok:
                reservas = [r]
        else:
            query = select(Reserva).join(Cliente, Cliente.id == Reserva.cliente_id)
            if dni:
                query = query.where(Cliente.dni == dni)
            if celular:
                celular_limpio = celular.replace("@c.us", "").strip()
                query = query.where(Cliente.celular.ilike(f"%{celular_limpio}%"))
            if solo_pendientes:
                query = query.where(Reserva.forma_pago.in_(ESTADOS_PENDIENTES))
                if not incluir_completadas:
                    query = query.where(Reserva.estado == "activa")
            if not incluir_canceladas:
                query = query.where(Reserva.estado != "cancelada")
            query = query.order_by(Reserva.fecha_checkin.desc()).limit(10)
            reservas = list(db.exec(query).all())

        # 4. Construir respuesta
        resultado = []
        for r in reservas:
            cliente = db.get(Cliente, r.cliente_id)
            habitacion = db.get(Habitacion, r.habitacion_id)
            noches = (r.fecha_checkout - r.fecha_checkin).days
            if noches <= 0:
                noches = 1
            resultado.append({
                "reserva_id": r.id,
                "cliente": {
                    "nombre": cliente.nombre if cliente else None,
                    "dni": cliente.dni if cliente else None,
                    "celular": cliente.celular if cliente else None,
                },
                "habitacion": {
                    "numero": habitacion.numero if habitacion else None,
                    "tipo": habitacion.tipo if habitacion else None,
                    "capacidad": habitacion.capacidad if habitacion else None,
                },
                "fechas": {
                    "checkin": r.fecha_checkin.strftime("%Y-%m-%d"),
                    "checkout": r.fecha_checkout.strftime("%Y-%m-%d"),
                    "noches": noches,
                },
                "precios": {
                    "precio_total": r.total_estadia,
                    "seña": r.seña,
                },
                "estado_pago": r.forma_pago,
                "estado_reserva": r.estado,
                "origen": r.origen,
                "nombre_huesped": r.nombre_huesped,
                "created_at": None,
            })

        logger.info(
            f"🔍 [Bot buscar] filtros: celular={celular} dni={dni} reserva_id={reserva_id} "
            f"solo_pendientes={solo_pendientes} incluir_completadas={incluir_completadas} "
            f"→ {len(resultado)} resultado(s)"
        )

        return {"count": len(resultado), "reservas": resultado}

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"💥 Error en buscar-reservas: {str(e)}")
        traceback.print_exc()
        raise HTTPException(status_code=500, detail=f"Error al buscar reservas: {str(e)}")

# ─────────── ENDPOINT PARA BOT DE WHATSAPP ───────────
@app.post("/api/bot/handle-message", response_model=BotMessageOut)
def handle_bot_message(
    data: BotMessageIn,
    db: Session = Depends(obtener_db)
):
    """
    Endpoint único para manejar mensajes del bot de WhatsApp.
    
    Recibe mensajes desde n8n/Evolution API y devuelve la respuesta a enviar.
    Mantiene el estado de la conversación por número de teléfono.
    """
    import logging
    logger = logging.getLogger(__name__)
    
    try:
        phone = data.from_field
        texto = data.text.strip()
        
        logger.info(f"📱 Mensaje recibido de {phone}: '{texto}'")
        
        # Buscar o crear sesión
        chat_session = db.exec(
            select(ChatSession).where(ChatSession.phone == phone)
        ).first()
        
        if not chat_session:
            chat_session = ChatSession(
                phone=phone,
                estado="INICIO",
                bot_pausado=False
            )
            db.add(chat_session)
            db.commit()
            db.refresh(chat_session)
            logger.info(f"✅ Nueva sesión creada para {phone}")
        else:
            logger.info(f"📋 Sesión existente para {phone}, estado: {chat_session.estado}")
        
        estado_anterior = chat_session.estado
        
        # Si está pausado o derivado a humano, no responder
        if chat_session.bot_pausado or chat_session.estado == "DERIVADO_A_HUMANO":
            logger.info(f"🔇 Bot pausado o derivado a humano para {phone}, no respondiendo")
            return BotMessageOut(reply=None, action="PAUSADO")
        
        # Importar service
        from app.services.bot_service import (
            procesar_mensaje,
            generar_respuesta_confirmacion_reserva,
            ESTADO_INICIO,
            ESTADO_ESPERANDO_CHECKIN,
            ESTADO_MOSTRANDO_DISPONIBILIDAD,
            ESTADO_ESPERANDO_CONFIRMACION,
            ESTADO_DERIVADO_A_HUMANO
        )
        
        # Procesar mensaje
        reply, nuevo_estado, datos_adicionales = procesar_mensaje(chat_session, texto)
        
        # Aplicar cambios según datos adicionales
        if datos_adicionales.get("reset_campos"):
            chat_session.checkin = None
            chat_session.checkout = None
            chat_session.personas = None
            chat_session.mascota = None
            chat_session.reserva_id = None
            chat_session.bot_pausado = False
        
        if datos_adicionales.get("reset_fechas"):
            chat_session.checkin = None
            chat_session.checkout = None
        
        if datos_adicionales.get("limpiar_reserva_id"):
            chat_session.reserva_id = None
        
        if datos_adicionales.get("pausar_bot"):
            chat_session.bot_pausado = True
        
        # Actualizar campos si vienen en datos_adicionales
        if "checkin" in datos_adicionales:
            chat_session.checkin = datos_adicionales["checkin"]
        if "checkout" in datos_adicionales:
            chat_session.checkout = datos_adicionales["checkout"]
        if "personas" in datos_adicionales:
            chat_session.personas = datos_adicionales["personas"]
        if "mascota" in datos_adicionales:
            chat_session.mascota = datos_adicionales["mascota"]
        
        chat_session.estado = nuevo_estado
        chat_session.updated_at = obtener_fecha_argentina()
        
        # Si necesita consultar disponibilidad
        if datos_adicionales.get("necesita_disponibilidad"):
            if chat_session.checkin and chat_session.checkout and chat_session.personas is not None and chat_session.mascota is not None:
                # Llamar endpoint interno de disponibilidad
                from app.services.availability_service import (
                    get_available_rooms,
                    pick_best_room,
                    calculate_pricing,
                    calculate_nights
                )
                
                fecha_checkin = datetime.strptime(chat_session.checkin, "%Y-%m-%d").replace(tzinfo=ARGENTINA_TZ)
                fecha_checkout = datetime.strptime(chat_session.checkout, "%Y-%m-%d").replace(tzinfo=ARGENTINA_TZ)
                
                habitaciones = get_available_rooms(
                    session=db,
                    checkin=fecha_checkin,
                    checkout=fecha_checkout,
                    personas=chat_session.personas
                )
                
                mejor_habitacion = pick_best_room(habitaciones, chat_session.personas)
                
                if mejor_habitacion:
                    noches = calculate_nights(fecha_checkin, fecha_checkout)
                    precios = cotizar_estadia(
                        mejor_habitacion, fecha_checkin, fecha_checkout,
                        chat_session.mascota, db
                    )
                    
                    disponibilidad_data = {
                        "disponible": True,
                        "habitacion_seleccionada": {
                            "id": mejor_habitacion.id,
                            "numero": mejor_habitacion.numero,
                            "tipo": mejor_habitacion.tipo,
                            "capacidad": mejor_habitacion.capacidad
                        },
                        "precios": precios
                    }
                    
                    # Reprocesar con datos de disponibilidad
                    reply, nuevo_estado, datos_adicionales = procesar_mensaje(
                        chat_session,
                        texto,
                        disponibilidad_data
                    )
                    
                    if "habitacion_id" in datos_adicionales:
                        # Guardar habitacion_id temporalmente - lo usaremos cuando se confirme
                        pass
                    
                    chat_session.estado = nuevo_estado
                else:
                    disponibilidad_data = {
                        "disponible": False,
                        "mensaje": "No hay habitaciones disponibles para las fechas solicitadas"
                    }
                    
                    reply, nuevo_estado, datos_adicionales = procesar_mensaje(
                        chat_session,
                        texto,
                        disponibilidad_data
                    )
                    chat_session.estado = nuevo_estado
                    if datos_adicionales.get("reset_fechas"):
                        chat_session.checkin = None
                        chat_session.checkout = None
        
        # Si necesita crear reserva
        if datos_adicionales.get("confirmar_reserva"):
            if chat_session.checkin and chat_session.checkout and chat_session.personas and chat_session.mascota is not None:
                # Necesitamos habitacion_id - reconsultamos disponibilidad si no lo tenemos
                habitacion_id = datos_adicionales.get("habitacion_id")
                
                if not habitacion_id:
                    fecha_checkin = datetime.strptime(chat_session.checkin, "%Y-%m-%d").replace(tzinfo=ARGENTINA_TZ)
                    fecha_checkout = datetime.strptime(chat_session.checkout, "%Y-%m-%d").replace(tzinfo=ARGENTINA_TZ)
                    
                    from app.services.availability_service import get_available_rooms, pick_best_room
                    habitaciones = get_available_rooms(
                        session=db,
                        checkin=fecha_checkin,
                        checkout=fecha_checkout,
                        personas=chat_session.personas
                    )
                    mejor_habitacion = pick_best_room(habitaciones, chat_session.personas)
                    if mejor_habitacion:
                        habitacion_id = mejor_habitacion.id
                
                if habitacion_id:
                    # Crear reserva usando lógica similar a crear_reserva_bot
                    # Por ahora usamos datos mínimos - en producción el bot debería pedir nombre/dni
                    nombre_temp = f"Cliente WhatsApp {phone[-4:]}"
                    dni_temp = f"WA-{phone[-8:]}"
                    
                    # Crear o buscar cliente
                    cliente_existente = db.exec(select(Cliente).where(Cliente.dni == dni_temp)).first()
                    if cliente_existente:
                        cliente = cliente_existente
                    else:
                        cliente = Cliente(
                            nombre=nombre_temp,
                            dni=dni_temp,
                            celular=phone,
                            patente=None
                        )
                        db.add(cliente)
                        db.commit()
                        db.refresh(cliente)
                    
                    # Crear reserva
                    fecha_checkin = datetime.strptime(chat_session.checkin, "%Y-%m-%d").replace(tzinfo=ARGENTINA_TZ)
                    fecha_checkout = datetime.strptime(chat_session.checkout, "%Y-%m-%d").replace(tzinfo=ARGENTINA_TZ)
                    
                    from app.services.availability_service import calculate_nights, calculate_pricing
                    
                    habitacion = db.get(Habitacion, habitacion_id)
                    if habitacion:
                        noches = calculate_nights(fecha_checkin, fecha_checkout)
                        precios = cotizar_estadia(
                            habitacion, fecha_checkin, fecha_checkout,
                            chat_session.mascota, db
                        )
                        seña = precios["precio_total"] * 0.5
                        
                        nueva_reserva = Reserva(
                            cliente_id=cliente.id,
                            habitacion_id=habitacion_id,
                            fecha_checkin=fecha_checkin,
                            fecha_checkout=fecha_checkout,
                            seña=seña,
                            total_estadia=precios["precio_total"],
                            forma_pago="PENDIENTE_SEÑA",
                            nombre_huesped=nombre_temp,
                            origen="whatsapp",
                            mascota=bool(chat_session.mascota)
                        )
                        db.add(nueva_reserva)
                        db.commit()
                        db.refresh(nueva_reserva)
                        
                        chat_session.reserva_id = nueva_reserva.id
                        chat_session.estado = ESTADO_DERIVADO_A_HUMANO
                        
                        reply = generar_respuesta_confirmacion_reserva(nueva_reserva.id, seña)
                        logger.info(f"✅ Reserva creada: {nueva_reserva.id} para {phone}")
        
        # Guardar cambios
        db.add(chat_session)
        db.commit()
        
        logger.info(f"📤 Estado {estado_anterior} → {nuevo_estado} para {phone}")
        logger.info(f"💬 Reply: {reply[:50] if reply else 'None'}...")
        
        return BotMessageOut(reply=reply, action=None)
        
    except Exception as e:
        logger.error(f"💥 Error en handle_bot_message: {str(e)}", exc_info=True)
        raise HTTPException(status_code=500, detail=f"Error al procesar mensaje: {str(e)}")

# 4. ENDPOINT PARA OBTENER ESTADÍSTICAS DE OCUPACIÓN
@app.get("/ocupacion-estadisticas")
def obtener_estadisticas_ocupacion(
    fecha_inicio: str,
    fecha_fin: str,
    db: Session = Depends(obtener_db),
    token: dict = Depends(verificar_token)
):
    """
    Obtiene estadísticas detalladas de ocupación para un rango de fechas
    Incluye días ocupados, ingresos y total de reservas por habitación
    """
    try:
        inicio = datetime.strptime(fecha_inicio, "%Y-%m-%d").replace(tzinfo=ARGENTINA_TZ)
        fin = datetime.strptime(fecha_fin, "%Y-%m-%d").replace(tzinfo=ARGENTINA_TZ)
        
        # Obtener todas las habitaciones
        todas_habitaciones = db.exec(select(Habitacion)).all()
        total_habitaciones = len(todas_habitaciones)
        
        # Obtener reservas en el rango
        reservas = db.exec(
            select(Reserva).where(
                Reserva.fecha_checkin < fin,
                Reserva.fecha_checkout > inicio,
                Reserva.estado != "cancelada"  # Excluir reservas canceladas
            )
        ).all()
        
        # Calcular días totales
        dias_total = (fin - inicio).days
        
        # Calcular estadísticas por habitación
        stats_por_habitacion = {}
        for habitacion in todas_habitaciones:
            stats_por_habitacion[habitacion.id] = {
                "numero": habitacion.numero,
                "tipo": habitacion.tipo,
                "capacidad": habitacion.capacidad,
                "precio": habitacion.precio,
                "dias_ocupados": 0,
                "total_reservas": 0,
                "ingresos": 0
            }
        
        # Procesar reservas para calcular estadísticas por habitación
        for reserva in reservas:
            if reserva.habitacion_id and reserva.habitacion_id in stats_por_habitacion:
                # Normalizar fechas de la reserva para asegurar que tengan timezone
                checkin_reserva = normalizar_fecha_argentina(reserva.fecha_checkin)
                checkout_reserva = normalizar_fecha_argentina(reserva.fecha_checkout)
                
                # Calcular días ocupados en el rango
                checkin_efectivo = max(checkin_reserva, inicio)
                checkout_efectivo = min(checkout_reserva, fin)
                dias_reserva = (checkout_efectivo - checkin_efectivo).days
                if dias_reserva > 0:
                    stats_por_habitacion[reserva.habitacion_id]["dias_ocupados"] += dias_reserva
                    stats_por_habitacion[reserva.habitacion_id]["total_reservas"] += 1
                    # Calcular ingresos proporcionales al período
                    dias_totales_reserva = (checkout_reserva - checkin_reserva).days
                    if dias_totales_reserva > 0:
                        ingresos_proporcionales = (reserva.total_estadia / dias_totales_reserva) * dias_reserva
                        stats_por_habitacion[reserva.habitacion_id]["ingresos"] += ingresos_proporcionales
        
        # Calcular tasa de ocupación por habitación
        for hab_id, stats in stats_por_habitacion.items():
            dias_disponibles = dias_total
            tasa = (stats["dias_ocupados"] / dias_disponibles * 100) if dias_disponibles > 0 else 0
            stats["dias_disponibles"] = dias_disponibles
            stats["tasa_ocupacion"] = round(tasa, 2)
        
        # Agrupar por tipo para mantener compatibilidad
        stats_por_tipo = {}
        for hab_id, stats in stats_por_habitacion.items():
            tipo = stats["tipo"]
            if tipo not in stats_por_tipo:
                stats_por_tipo[tipo] = {
                    "total_habitaciones": 0,
                    "capacidad_total": 0,
                    "habitaciones": []
                }
            
            stats_por_tipo[tipo]["total_habitaciones"] += 1
            stats_por_tipo[tipo]["capacidad_total"] += stats["capacidad"]
            stats_por_tipo[tipo]["habitaciones"].append({
                "numero": stats["numero"],
                "capacidad": stats["capacidad"],
                "precio": stats["precio"],
                "dias_ocupados": stats["dias_ocupados"],
                "dias_disponibles": stats["dias_disponibles"],
                "tasa_ocupacion": stats["tasa_ocupacion"],
                "total_reservas": stats["total_reservas"],
                "ingresos": round(stats["ingresos"], 2)
            })
        
        # Calcular ocupación general
        habitaciones_ocupadas = set(r.habitacion_id for r in reservas if r.habitacion_id)
        tasa_ocupacion_general = (len(habitaciones_ocupadas) / total_habitaciones * 100) if total_habitaciones > 0 else 0
        
        return {
            "periodo": {
                "inicio": fecha_inicio,
                "fin": fecha_fin,
                "dias": dias_total
            },
            "resumen": {
                "total_habitaciones": total_habitaciones,
                "habitaciones_ocupadas": len(habitaciones_ocupadas),
                "habitaciones_libres": total_habitaciones - len(habitaciones_ocupadas),
                "tasa_ocupacion": round(tasa_ocupacion_general, 2)
            },
            "por_tipo": stats_por_tipo,
            "reservas_activas": len(reservas)
        }
        
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Error al calcular estadísticas: {str(e)}")

# ─────────── ENDPOINT DE RESUMEN ───────────
@app.get("/resumen-dia")
def resumen_del_dia(fecha: str, db: Session = Depends(obtener_db), token: dict = Depends(verificar_token)):
    try:
        fecha_obj = datetime.strptime(fecha, "%Y-%m-%d").replace(tzinfo=ARGENTINA_TZ)
    except:
        raise HTTPException(status_code=400, detail="Formato de fecha inválido")

    dia_siguiente = fecha_obj + timedelta(days=1)

    ingresos_reservas = db.exec(
        select(Reserva.total_estadia).where(
            Reserva.fecha_checkin >= fecha_obj,
            Reserva.fecha_checkin < dia_siguiente,
            Reserva.estado != "cancelada"  # Excluir reservas canceladas
        )
    ).all()
    total_reservas = sum(ingresos_reservas)

    ingresos_pedidos = db.exec(
        select(Pedido.monto).where(
            Pedido.fecha >= fecha_obj,
            Pedido.fecha < dia_siguiente
        )
    ).all()
    total_pedidos = sum(ingresos_pedidos)

    gastos = db.exec(
        select(GastoAdicional.monto).where(
            GastoAdicional.fecha >= fecha_obj,
            GastoAdicional.fecha < dia_siguiente
        )
    ).all()
    total_gastos = sum(gastos)

    return {
        "total_reservas": total_reservas,
        "total_pedidos": total_pedidos,
        "total_gastos": total_gastos,
        "balance": total_reservas + total_pedidos - total_gastos
    }

# ─────────── ENDPOINTS DE ANALYTICS ───────────

# Estados internos que se guardan en Reserva.forma_pago pero NO son métodos
# de pago reales (vienen del flow del bot o del UI de seña). En analytics
# los mostramos agrupados como "No especificado" para no ensuciar la torta.
def _normalizar_forma_pago(forma):
    """Devuelve la forma de pago lista para mostrar. Si está vacía o es
    un estado interno (no un método real), retorna 'No especificado'."""
    if not forma:
        return "No especificado"
    forma_clean = str(forma).strip()
    if not forma_clean or forma_clean in _ESTADOS_NO_METODO:
        return "No especificado"
    return forma_clean


@app.get("/analytics/dashboard")
def dashboard_analytics(db: Session = Depends(obtener_db), token: dict = Depends(verificar_token)):
    hoy = obtener_fecha_argentina()
    inicio_mes = hoy.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    # Fin del día de hoy: así se incluyen reservas/pedidos cuya hora exacta
    # es posterior al momento de la consulta pero dentro del mismo día.
    fin_hoy = hoy.replace(hour=23, minute=59, second=59, microsecond=999999)

    reservas_mes = db.exec(
        select(Reserva).where(
            Reserva.fecha_checkin >= inicio_mes,
            Reserva.fecha_checkin <= fin_hoy,
            Reserva.estado != "cancelada"  # Excluir reservas canceladas
        )
    ).all()

    pedidos_mes = db.exec(
        select(Pedido).where(
            Pedido.fecha >= inicio_mes,
            Pedido.fecha <= fin_hoy
        )
    ).all()

    gastos_mes = db.exec(
        select(GastoAdicional).where(
            GastoAdicional.fecha >= inicio_mes,
            GastoAdicional.fecha <= fin_hoy
        )
    ).all()
    
    total_habitaciones = db.exec(select(Habitacion)).all()
    
    # Mismo criterio que detalle-diario y /finanzas/ingresos: los cancelados
    # no son ingreso. Antes acá se sumaban igual y el dashboard no cerraba
    # contra la tabla del análisis diario.
    pedidos_mes = [p for p in pedidos_mes if pedido_cuenta_como_ingreso(p)]

    ingresos_reservas = sum(r.total_estadia for r in reservas_mes)
    ingresos_pedidos = sum(p.monto for p in pedidos_mes)
    total_gastos = sum(g.monto for g in gastos_mes)
    total_ingresos = ingresos_reservas + ingresos_pedidos
    beneficio_neto = total_ingresos - total_gastos

    # Lo facturado no es lo cobrado: una reserva que nadie pagó sumaba igual.
    cobrado_reservas = sum(monto_cobrado_de_reserva(r) for r in reservas_mes)
    cobrado_pedidos = sum(monto_cobrado_de_pedido(p) for p in pedidos_mes)
    total_cobrado = cobrado_reservas + cobrado_pedidos
    # El resultado de caja resta gastos EFECTIVAMENTE pagados de plata
    # EFECTIVAMENTE cobrada. `beneficio_neto` mezcla las dos cosas y siempre da
    # mejor de lo real; se conserva para no romper a quien ya lo consumía.
    resultado_caja = total_cobrado - total_gastos
    
    dias_mes = (hoy - inicio_mes).days + 1
    ocupacion_total_posible = len(total_habitaciones) * dias_mes

    # La ocupación se cuenta sobre las reservas que se SUPERPONEN con el mes
    # corrido, no sólo las que empezaron en él, y sólo por las noches que caen
    # dentro del período. (reservas_mes sigue siendo por check-in porque de ahí
    # salen los ingresos, que se imputan al día de check-in.)
    reservas_ocupacion = db.exec(
        select(Reserva).where(
            Reserva.fecha_checkin <= fin_hoy,
            Reserva.fecha_checkout >= inicio_mes,
            Reserva.estado != "cancelada"
        )
    ).all()

    dia_inicio_mes = inicio_mes.date()
    dia_hoy = hoy.date()
    dias_ocupados = 0
    for r in reservas_ocupacion:
        dia_checkin = dia_argentina(r.fecha_checkin)
        dia_checkout = dia_argentina(r.fecha_checkout)
        if dia_checkin is None or dia_checkout is None:
            continue
        primera_noche = max(dia_checkin, dia_inicio_mes)
        ultima_noche = min(max(dia_checkout - timedelta(days=1), dia_checkin), dia_hoy)
        if ultima_noche >= primera_noche:
            dias_ocupados += (ultima_noche - primera_noche).days + 1

    tasa_ocupacion = (dias_ocupados / ocupacion_total_posible * 100) if ocupacion_total_posible > 0 else 0
    
    return {
        "periodo": f"{inicio_mes.strftime('%B %Y')}",
        "total_reservas": len(reservas_mes),
        "total_pedidos": len(pedidos_mes),
        "total_gastos_count": len(gastos_mes),
        "ingresos_reservas": ingresos_reservas,
        "ingresos_pedidos": ingresos_pedidos,
        "total_ingresos": total_ingresos,
        "total_gastos_monto": total_gastos,
        "beneficio_neto": beneficio_neto,
        "cobrado_reservas": cobrado_reservas,
        "cobrado_pedidos": cobrado_pedidos,
        "total_cobrado": total_cobrado,
        "pendiente_de_cobro": total_ingresos - total_cobrado,
        "resultado_caja": resultado_caja,
        "tasa_ocupacion": round(tasa_ocupacion, 2),
        "habitaciones_disponibles": len(total_habitaciones)
    }

@app.get("/analytics/ingresos-por-dia")
def ingresos_por_dia(
    dias: int = Query(30, description="Número de días hacia atrás"),
    db: Session = Depends(obtener_db),
    token: dict = Depends(verificar_token)
):
    hoy = obtener_fecha_argentina()
    fecha_fin = hoy.replace(hour=23, minute=59, second=59, microsecond=999999)
    fecha_inicio = (hoy - timedelta(days=dias)).replace(hour=0, minute=0, second=0, microsecond=0)

    reservas = db.exec(
        select(Reserva).where(
            Reserva.fecha_checkin >= fecha_inicio,
            Reserva.fecha_checkin <= fecha_fin,
            Reserva.estado != "cancelada"  # Excluir reservas canceladas (no son ingreso)
        )
    ).all()

    pedidos = db.exec(
        select(Pedido).where(
            Pedido.fecha >= fecha_inicio,
            Pedido.fecha <= fecha_fin
        )
    ).all()
    
    ingresos_diarios = defaultdict(lambda: {"reservas": 0, "pedidos": 0, "total": 0})
    
    for reserva in reservas:
        dia = dia_argentina(reserva.fecha_checkin)
        if dia is None:
            continue
        fecha_str = dia.strftime("%Y-%m-%d")
        ingresos_diarios[fecha_str]["reservas"] += reserva.total_estadia
        ingresos_diarios[fecha_str]["total"] += reserva.total_estadia

    for pedido in pedidos:
        # Los cancelados no son ingreso (mismo criterio que el resto).
        if not pedido_cuenta_como_ingreso(pedido):
            continue
        dia = dia_argentina(pedido.fecha)
        if dia is None:
            continue
        fecha_str = dia.strftime("%Y-%m-%d")
        ingresos_diarios[fecha_str]["pedidos"] += pedido.monto
        ingresos_diarios[fecha_str]["total"] += pedido.monto
    
    resultado = []
    fecha_actual = fecha_inicio
    while fecha_actual <= fecha_fin:
        fecha_str = fecha_actual.strftime("%Y-%m-%d")
        datos = ingresos_diarios[fecha_str]
        resultado.append({
            "fecha": fecha_str,
            "reservas": datos["reservas"],
            "pedidos": datos["pedidos"],
            "total": datos["total"]
        })
        fecha_actual += timedelta(days=1)
    
    return resultado

@app.get("/analytics/pendiente-de-cobro")
def listar_pendiente_de_cobro(
    db: Session = Depends(obtener_db), token: dict = Depends(verificar_token)
):
    """Quién debe plata: reservas y pedidos facturados que no se cobraron.

    Es la contracara del número de "pendiente de cobro" del panel. Sirve para
    saber a quién reclamarle antes de que se vaya, y para detectar reservas del
    bot que quedaron abiertas porque nadie transfirió la seña.

    No se filtra por fecha a propósito: una deuda vieja sigue siendo una deuda.
    """
    reservas = db.exec(
        select(Reserva).where(Reserva.estado != "cancelada")
    ).all()

    deudas = []
    for reserva in reservas:
        facturado = reserva.total_estadia or 0
        cobrado = monto_cobrado_de_reserva(reserva)
        pendiente = facturado - cobrado
        if pendiente <= 0:
            continue

        dia_entrada = dia_argentina(reserva.fecha_checkin)
        habitacion = db.get(Habitacion, reserva.habitacion_id)
        cliente = db.get(Cliente, reserva.cliente_id)
        deudas.append({
            "tipo": "reserva",
            "id": reserva.id,
            "huesped": reserva.nombre_huesped or (cliente.nombre if cliente else None),
            "celular": cliente.celular if cliente else None,
            "habitacion": habitacion.numero if habitacion else reserva.habitacion_id,
            "fecha_checkin": dia_entrada.isoformat() if dia_entrada else None,
            "estado_cobro": reserva.forma_pago or "Sin registrar",
            "origen": reserva.origen,
            "facturado": facturado,
            "cobrado": cobrado,
            "pendiente": pendiente,
        })

    pedidos = db.exec(select(Pedido)).all()
    for pedido in pedidos:
        if not pedido_cuenta_como_ingreso(pedido):
            continue
        pendiente = (pedido.monto or 0) - monto_cobrado_de_pedido(pedido)
        if pendiente <= 0:
            continue

        dia = dia_argentina(pedido.fecha)
        deudas.append({
            "tipo": "pedido",
            "id": pedido.id,
            "huesped": None,
            "habitacion": pedido.habitacion_id,
            "fecha_checkin": dia.isoformat() if dia else None,
            "estado_cobro": pedido.estado or "PENDIENTE",
            "facturado": pedido.monto or 0,
            "cobrado": 0,
            "pendiente": pendiente,
        })

    deudas.sort(key=lambda d: d["pendiente"], reverse=True)

    return {
        "total_pendiente": sum(d["pendiente"] for d in deudas),
        "cantidad": len(deudas),
        "por_tipo": {
            "reservas": sum(d["pendiente"] for d in deudas if d["tipo"] == "reserva"),
            "pedidos": sum(d["pendiente"] for d in deudas if d["tipo"] == "pedido"),
        },
        "pendientes": deudas,
    }


@app.get("/analytics/formas-pago")
def analisis_formas_pago(db: Session = Depends(obtener_db), token: dict = Depends(verificar_token)):
    hoy = obtener_fecha_argentina()
    inicio_mes = hoy.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    fin_hoy = hoy.replace(hour=23, minute=59, second=59, microsecond=999999)

    reservas = db.exec(
        select(Reserva).where(
            Reserva.fecha_checkin >= inicio_mes,
            Reserva.fecha_checkin <= fin_hoy,
            Reserva.estado != "cancelada"  # Excluir reservas canceladas
        )
    ).all()

    pedidos = db.exec(
        select(Pedido).where(
            Pedido.fecha >= inicio_mes,
            Pedido.fecha <= fin_hoy
        )
    ).all()

    formas_pago = defaultdict(lambda: {"cantidad": 0, "monto": 0})

    for reserva in reservas:
        # El medio, no el estado: antes "Seña Pendiente" aparecía en el
        # gráfico como si fuera una manera de pagar.
        forma = medio_de_pago_de(reserva) or "No especificado"
        formas_pago[forma]["cantidad"] += 1
        formas_pago[forma]["monto"] += reserva.total_estadia

    for pedido in pedidos:
        forma = _normalizar_forma_pago(pedido.forma_pago)
        formas_pago[forma]["cantidad"] += 1
        formas_pago[forma]["monto"] += pedido.monto
    
    resultado = []
    for forma, datos in formas_pago.items():
        resultado.append({
            "forma_pago": forma,
            "cantidad": datos["cantidad"],
            "monto": datos["monto"]
        })
    
    return sorted(resultado, key=lambda x: x["monto"], reverse=True)

@app.get("/analytics/detalle-diario")
def detalle_diario_analytics(
    fecha_inicio: str = Query(..., description="Fecha inicio (YYYY-MM-DD)"),
    fecha_fin: str = Query(..., description="Fecha fin (YYYY-MM-DD)"),
    db: Session = Depends(obtener_db),
    token: dict = Depends(verificar_token)
):
    """
    Devuelve información detallada día por día de reservas y pedidos.
    Incluye: dinero de reservas, habitaciones ocupadas, formas de pago, y lo mismo para pedidos.
    """
    try:
        # Parsear fechas
        fecha_inicio_dt = datetime.strptime(fecha_inicio, "%Y-%m-%d").replace(tzinfo=ARGENTINA_TZ)
        fecha_fin_dt = datetime.strptime(fecha_fin, "%Y-%m-%d").replace(tzinfo=ARGENTINA_TZ)
        fecha_fin_dt = fecha_fin_dt.replace(hour=23, minute=59, second=59)
        
        # Reservas que se superponen con el rango (no sólo las que empiezan
        # dentro): una estadía que arrancó antes ocupa habitación igual.
        reservas = db.exec(
            select(Reserva).where(
                Reserva.fecha_checkin <= fecha_fin_dt,
                Reserva.fecha_checkout >= fecha_inicio_dt,
                Reserva.estado != "cancelada"  # Excluir reservas canceladas
            )
        ).all()
        
        # Obtener pedidos en el rango
        pedidos = db.exec(
            select(Pedido).where(
                Pedido.fecha >= fecha_inicio_dt,
                Pedido.fecha <= fecha_fin_dt
            )
        ).all()

        # Y los gastos: sin ellos la tabla mostraba lo que entró sin restar lo
        # que salió, así que el "total del día" no era el resultado del día.
        gastos = db.exec(
            select(GastoAdicional).where(
                GastoAdicional.fecha >= fecha_inicio_dt,
                GastoAdicional.fecha <= fecha_fin_dt
            )
        ).all()
        
        # Estructura para almacenar datos por día
        datos_por_dia = defaultdict(lambda: {
            "fecha": "",
            "reservas": {
                "monto_total": 0,
                "cobrado": 0,
                "cantidad": 0,
                "habitaciones_ocupadas": set(),  # Usar set para evitar duplicados
                "formas_pago": defaultdict(float)  # forma_pago -> monto
            },
            "pedidos": {
                "monto_total": 0,
                "cobrado": 0,
                "cantidad": 0,
                "formas_pago": defaultdict(float)  # forma_pago -> monto
            },
            "gastos": {
                "monto_total": 0,
                "cantidad": 0,
                "por_categoria": defaultdict(float)  # categoria -> monto
            }
        })
        
        # Procesar reservas
        dia_inicio = fecha_inicio_dt.date()
        dia_fin = fecha_fin_dt.date()

        for reserva in reservas:
            dia_checkin = dia_argentina(reserva.fecha_checkin)
            dia_checkout = dia_argentina(reserva.fecha_checkout)
            if dia_checkin is None or dia_checkout is None:
                continue

            # Facturación: se imputa íntegra al día de check-in, igual que
            # /finanzas/ingresos. Repartirla por noche duplicaría ingresos.
            if dia_inicio <= dia_checkin <= dia_fin:
                fecha_str = dia_checkin.strftime("%Y-%m-%d")
                datos_por_dia[fecha_str]["fecha"] = fecha_str

                datos_por_dia[fecha_str]["reservas"]["monto_total"] += reserva.total_estadia
                datos_por_dia[fecha_str]["reservas"]["cobrado"] += monto_cobrado_de_reserva(reserva)
                datos_por_dia[fecha_str]["reservas"]["cantidad"] += 1

                # Formas de pago (normalizadas — los estados internos van a "No especificado")
                forma_pago = _normalizar_forma_pago(reserva.forma_pago)
                datos_por_dia[fecha_str]["reservas"]["formas_pago"][forma_pago] += reserva.total_estadia

            # Ocupación: la habitación está ocupada todas las noches de la
            # estadía, desde el check-in hasta la noche previa al check-out.
            # Una reserva que entra y sale el mismo día ocupa ese día.
            if reserva.habitacion_id:
                ultima_noche = max(dia_checkout - timedelta(days=1), dia_checkin)
                noche = max(dia_checkin, dia_inicio)
                ultima_noche = min(ultima_noche, dia_fin)
                while noche <= ultima_noche:
                    fecha_str = noche.strftime("%Y-%m-%d")
                    datos_por_dia[fecha_str]["fecha"] = fecha_str
                    datos_por_dia[fecha_str]["reservas"]["habitaciones_ocupadas"].add(reserva.habitacion_id)
                    noche += timedelta(days=1)
        
        # Procesar pedidos
        for pedido in pedidos:
            # Un pedido sin forma_pago igual cuenta como ingreso: se etiqueta
            # "No especificado". Lo que no cuenta es el cancelado.
            if not pedido_cuenta_como_ingreso(pedido):
                continue

            dia_pedido = dia_argentina(pedido.fecha)
            if dia_pedido is None:
                continue
            fecha_str = dia_pedido.strftime("%Y-%m-%d")
            datos_por_dia[fecha_str]["fecha"] = fecha_str

            datos_por_dia[fecha_str]["pedidos"]["monto_total"] += pedido.monto
            datos_por_dia[fecha_str]["pedidos"]["cobrado"] += monto_cobrado_de_pedido(pedido)
            datos_por_dia[fecha_str]["pedidos"]["cantidad"] += 1

            forma_pago = _normalizar_forma_pago(pedido.forma_pago)
            datos_por_dia[fecha_str]["pedidos"]["formas_pago"][forma_pago] += pedido.monto
        
        for gasto in gastos:
            dia_gasto = dia_argentina(gasto.fecha)
            if dia_gasto is None:
                continue
            fecha_str = dia_gasto.strftime("%Y-%m-%d")
            datos_por_dia[fecha_str]["fecha"] = fecha_str
            datos_por_dia[fecha_str]["gastos"]["monto_total"] += gasto.monto
            datos_por_dia[fecha_str]["gastos"]["cantidad"] += 1
            categoria = normalizar_categoria_gasto(getattr(gasto, "categoria", None))
            datos_por_dia[fecha_str]["gastos"]["por_categoria"][categoria] += gasto.monto

        # Convertir a lista y formatear
        resultado = []
        fecha_actual = fecha_inicio_dt
        while fecha_actual <= fecha_fin_dt:
            fecha_str = fecha_actual.strftime("%Y-%m-%d")
            datos = datos_por_dia[fecha_str]
            
            # Convertir set de habitaciones a lista y contar
            habitaciones_ocupadas_list = list(datos["reservas"]["habitaciones_ocupadas"])
            
            # Convertir defaultdict de formas de pago a lista
            formas_pago_reservas = [
                {"forma_pago": forma, "monto": monto}
                for forma, monto in datos["reservas"]["formas_pago"].items()
            ]
            formas_pago_pedidos = [
                {"forma_pago": forma, "monto": monto}
                for forma, monto in datos["pedidos"]["formas_pago"].items()
            ]
            
            resultado.append({
                "fecha": fecha_str,
                "reservas": {
                    "monto_total": datos["reservas"]["monto_total"],
                    "cobrado": datos["reservas"]["cobrado"],
                    "cantidad": datos["reservas"]["cantidad"],
                    "habitaciones_ocupadas": len(habitaciones_ocupadas_list),
                    "habitaciones_ids": habitaciones_ocupadas_list,
                    "formas_pago": sorted(formas_pago_reservas, key=lambda x: x["monto"], reverse=True)
                },
                "pedidos": {
                    "monto_total": datos["pedidos"]["monto_total"],
                    "cobrado": datos["pedidos"]["cobrado"],
                    "cantidad": datos["pedidos"]["cantidad"],
                    "formas_pago": sorted(formas_pago_pedidos, key=lambda x: x["monto"], reverse=True)
                },
                "gastos": {
                    "monto_total": datos["gastos"]["monto_total"],
                    "cantidad": datos["gastos"]["cantidad"],
                    "por_categoria": sorted(
                        [
                            {"categoria": c, "monto": m}
                            for c, m in datos["gastos"]["por_categoria"].items()
                        ],
                        key=lambda x: x["monto"],
                        reverse=True,
                    ),
                },
                # `total_dia` se mantiene como el ingreso bruto: es lo que ya
                # consumía el frontend. El neto va aparte.
                "total_dia": datos["reservas"]["monto_total"] + datos["pedidos"]["monto_total"],
                "cobrado_dia": datos["reservas"]["cobrado"] + datos["pedidos"]["cobrado"],
                "resultado_caja": (
                    datos["reservas"]["cobrado"]
                    + datos["pedidos"]["cobrado"]
                    - datos["gastos"]["monto_total"]
                ),
                "resultado_neto": (
                    datos["reservas"]["monto_total"]
                    + datos["pedidos"]["monto_total"]
                    - datos["gastos"]["monto_total"]
                ),
            })
            
            fecha_actual += timedelta(days=1)
        
        return {
            "fecha_inicio": fecha_inicio,
            "fecha_fin": fecha_fin,
            "dias": resultado,
            "resumen": {
                "total_reservas": sum(d["reservas"]["cantidad"] for d in resultado),
                "total_pedidos": sum(d["pedidos"]["cantidad"] for d in resultado),
                "total_ingresos_reservas": sum(d["reservas"]["monto_total"] for d in resultado),
                "total_ingresos_pedidos": sum(d["pedidos"]["monto_total"] for d in resultado),
                "total_ingresos": sum(d["total_dia"] for d in resultado),
                "total_gastos": sum(d["gastos"]["monto_total"] for d in resultado),
                "cantidad_gastos": sum(d["gastos"]["cantidad"] for d in resultado),
                "resultado_neto": sum(d["resultado_neto"] for d in resultado),
                "total_cobrado": sum(d["cobrado_dia"] for d in resultado),
                "pendiente_de_cobro": sum(d["total_dia"] - d["cobrado_dia"] for d in resultado),
                "resultado_caja": sum(d["resultado_caja"] for d in resultado),
            }
        }
    except ValueError as e:
        raise HTTPException(status_code=400, detail=f"Formato de fecha inválido: {str(e)}")
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error al procesar datos: {str(e)}")

# ─────────── ENDPOINT ROOT ───────────
@app.get("/")
def root():
    fecha_argentina = obtener_fecha_argentina()
    return {
        "mensaje": "API del Hotel Santino funcionando correctamente",
        "version": "3.0",
        "fecha": fecha_argentina.strftime("%Y-%m-%d %H:%M:%S"),
        "zona_horaria": "Argentina (UTC-3)",
        "status": "Conectado ✅",
        "endpoints_principales": [
            "/login",
            "/pedidos",
            "/pedidos/hoy",
            "/habitaciones",
            "/clientes",
            "/reservas",
            "/reservas-web (público)",
            "/reservas-gestion",
            "/gastos",
            "/analytics/dashboard",
            "/fix-database"
        ],
        "nuevos_endpoints": [
            "POST /reservas-web - Reservas desde página web (público)",
            "POST /reservas-gestion - Reservas desde sistema de gestión",
            "POST /fix-database - Reparar base de datos",
            "PUT /reservas/{id} - Editar reserva completa",
            "DELETE /reservas/{id} - Eliminar reserva (solo dueño)"
        ]
    }

# ─────────── ENDPOINT TEMPORAL PARA DEBUGGING ───────────
@app.post("/test-registrar-pedido")
def test_registrar_pedido_simple(db: Session = Depends(obtener_db)):
    try:
        # Test simple sin autenticación usando fecha de Argentina
        items_test = [{"descripcion": "Test Item", "cantidad": 1, "precio": 1000}]
        items_json = json.dumps(items_test)
        
        nuevo_pedido = Pedido(
            detalle=items_json,
            monto=1000,
            habitacion_id=None,
            externo=False,
            forma_pago="test",
            fecha=obtener_fecha_argentina()
        )
        
        db.add(nuevo_pedido)
        db.commit()
        db.refresh(nuevo_pedido)
        
        return {
            "status": "success", 
            "mensaje": "Pedido de prueba creado",
            "id": nuevo_pedido.id,
            "fecha_argentina": nuevo_pedido.fecha.strftime("%Y-%m-%d %H:%M:%S")
        }
    except Exception as e:
        return {"status": "error", "error": str(e)}

# ─────────── ENDPOINT DE ESTADO Y ESTADÍSTICAS ───────────
@app.get("/diagnostico")
def diagnostico_del_sistema(db: Session = Depends(obtener_db)):
    """Estado real del backend, sin autenticación, para diagnosticar desde el navegador.

    Existe porque un "Network Error" en el frontend no dice nada: puede ser el
    servidor caído, una columna faltante o un error de CORS. Abriendo esta URL
    se ve cuál de los tres es, sin depender de los logs del hosting.
    """
    informe = {
        "estado": "ok",
        "fecha_servidor": obtener_fecha_argentina().isoformat(),
        # Railway expone el commit desplegado: sirve para saber si el último
        # deploy realmente salió.
        "commit": os.getenv("RAILWAY_GIT_COMMIT_SHA", "desconocido")[:8],
        "problemas": [],
    }

    # ¿Se pueden hashear contraseñas? Sin esto no entra nadie al panel, y el
    # navegador sólo muestra un error que no dice nada. Pasó: passlib necesita
    # un backend para bcrypt y no lo arrastra solo, así que un rebuild que no
    # lo instaló dejó el login tirando "MissingBackendError".
    try:
        pwd_context.hash("comprobacion-de-arranque")
        informe["hasher"] = "ok"
    except Exception as e:
        informe["hasher"] = f"{type(e).__name__}: {e}"
        informe["problemas"].append(
            "No se pueden hashear contraseñas: nadie puede iniciar sesión. "
            "Suele ser que falta el paquete 'bcrypt'."
        )

    # ¿El esquema tiene lo que los modelos declaran?
    try:
        from sqlalchemy import inspect as inspeccionar

        inspector = inspeccionar(engine)
        tablas = set(inspector.get_table_names())
        faltantes = []
        for nombre, tabla in SQLModel.metadata.tables.items():
            if nombre not in tablas:
                faltantes.append(f"{nombre} (tabla entera)")
                continue
            reales = {c["name"] for c in inspector.get_columns(nombre)}
            for columna in tabla.columns:
                if columna.name not in reales:
                    faltantes.append(f"{nombre}.{columna.name}")
        informe["columnas_faltantes"] = faltantes
        if faltantes:
            informe["problemas"].append(
                "Faltan columnas en la base: las consultas que las pidan van a fallar"
            )
    except Exception as e:
        informe["problemas"].append(f"No se pudo inspeccionar el esquema: {e}")

    # ¿Las fechas ya tienen zona horaria?
    try:
        from sqlalchemy import inspect as inspeccionar

        sin_zona = []
        for tabla, columna in COLUMNAS_A_MIGRAR:
            for c in inspeccionar(engine).get_columns(tabla):
                if c["name"] == columna and not getattr(c["type"], "timezone", True):
                    sin_zona.append(f"{tabla}.{columna}")
        informe["fechas_sin_zona_horaria"] = sin_zona
    except Exception:
        pass

    # ¿Responden las consultas que usa la pantalla de Analytics?
    consultas = {
        "reservas": Reserva,
        "pedidos": Pedido,
        "gastos": GastoAdicional,
        "habitaciones": Habitacion,
        "stock": Stock,
        "movimientos_stock": MovimientoStock,
    }
    conteos = {}
    for nombre, modelo in consultas.items():
        try:
            conteos[nombre] = len(db.exec(select(modelo)).all())
        except Exception as e:
            conteos[nombre] = f"💥 {type(e).__name__}: {str(e).splitlines()[0]}"
            informe["problemas"].append(f"La consulta de {nombre} falla")
            # En Postgres un statement fallido aborta la transacción y todo lo
            # que siga falla también. Sin este rollback, una sola consulta rota
            # haría parecer que están rotas todas — justo el tipo de pista
            # falsa que este endpoint existe para evitar.
            db.rollback()
    informe["consultas"] = conteos

    if informe["problemas"]:
        informe["estado"] = "con problemas"
    return informe


@app.get("/status")
def obtener_estado_sistema(db: Session = Depends(obtener_db)):
    try:
        # Contar elementos en la base de datos
        total_usuarios = len(db.exec(select(Usuario)).all())
        total_habitaciones = len(db.exec(select(Habitacion)).all())
        total_clientes = len(db.exec(select(Cliente)).all())
        total_reservas = len(db.exec(select(Reserva)).all())
        total_pedidos = len(db.exec(select(Pedido)).all())
        total_gastos = len(db.exec(select(GastoAdicional)).all())
        
        # Última reserva
        ultima_reserva = db.exec(select(Reserva).order_by(Reserva.id.desc())).first()
        
        return {
            "sistema": "Hotel Santino API",
            "version": "3.0",
            "status": "✅ Funcionando correctamente",
            "fecha": obtener_fecha_argentina().strftime("%Y-%m-%d %H:%M:%S"),
            "base_datos": {
                "usuarios": total_usuarios,
                "habitaciones": total_habitaciones,
                "clientes": total_clientes,
                "reservas": total_reservas,
                "pedidos": total_pedidos,
                "gastos": total_gastos
            },
            "ultima_reserva": {
                "id": ultima_reserva.id if ultima_reserva else None,
                "cliente": ultima_reserva.nombre_huesped if ultima_reserva else None,
                "fecha": ultima_reserva.fecha_checkin.strftime("%Y-%m-%d") if ultima_reserva else None
            } if ultima_reserva else None
        }
    except Exception as e:
        return {
            "sistema": "Hotel Santino API",
            "status": "❌ Error en base de datos",
            "error": str(e)
        }

# ✅ ENDPOINT PARA DEBUG - Agregar temporalmente al backend
@app.get("/debug/habitaciones")
def debug_habitaciones(db: Session = Depends(obtener_db)):
    """
    Endpoint temporal para verificar la configuración de habitaciones
    """
    habitaciones = db.exec(select(Habitacion)).all()
    
    resultado = []
    for hab in habitaciones:
        resultado.append({
            "id": hab.id,
            "numero": hab.numero,
            "tipo": hab.tipo,
            "capacidad": hab.capacidad,
            "precio": hab.precio,
            "descripcion": hab.descripcion
        })
    
    # Agrupar por capacidad
    por_capacidad = {}
    for hab in resultado:
        cap = hab["capacidad"]
        if cap not in por_capacidad:
            por_capacidad[cap] = []
        por_capacidad[cap].append(hab["numero"])
    
    return {
        "total_habitaciones": len(resultado),
        "habitaciones_detalle": resultado,
        "agrupadas_por_capacidad": por_capacidad,
        "resumen": {
            "capacidad_1-2": len([h for h in resultado if h["capacidad"] <= 2]),
            "capacidad_3": len([h for h in resultado if h["capacidad"] == 3]),
            "capacidad_4": len([h for h in resultado if h["capacidad"] == 4]),
            "capacidad_5+": len([h for h in resultado if h["capacidad"] >= 5])
        }
    }

# ===============================================
# SISTEMA DE CHECK-OUT AUTOMÁTICO SIMPLIFICADO
# ─────────── CIERRE DE ESTADÍAS (CHECK-OUT) ───────────
# Hora a la que el huésped deja la habitación. Una reserva que termina HOY se
# cierra recién pasada esta hora; las de días anteriores se cierran siempre.
HORA_CHECKOUT = 10

# Cada cuánto despierta la tarea que lo ejecuta sola. No hace falta que sea
# preciso: la función es idempotente y sabe si ya corrió hoy.
INTERVALO_CHECKOUT_SEGUNDOS = 15 * 60

# Último día que se procesó, para no repetir trabajo en cada despertar.
_ultimo_dia_de_checkout = None


def cerrar_estadias_terminadas(db: Session, ahora: Optional[datetime] = None) -> dict:
    """Marca como completadas las reservas cuya estadía ya terminó.

    Toca UNA sola cosa: `estado`. La versión anterior de esta función hacía
    justo lo contrario de lo que debía:

      - Escribía en `forma_pago` en vez de `estado`, así que la reserva quedaba
        "activa" y el cierre no cerraba nada.
      - Reescribía `fecha_checkout` con la fecha de hoy. Para una reserva vieja
        eso EXTENDÍA la estadía: una de enero pasaba a durar ocho meses.
      - La consulta no tenía límite inferior, así que alcanzaba a todo el
        historial: una sola ejecución reescribía la salida de cada reserva que
        hubiera terminado alguna vez.
      - Y destruía la forma de pago real ("efectivo", "transferencia") al
        sobrescribirla con "Checkout Automático".

    Acá no se toca ninguna fecha ni la forma de pago. Sólo se cierran las
    reservas que siguen `activa` y cuya salida ya pasó, así que correrla dos
    veces no hace nada la segunda vez.

    Las reservas de días anteriores también se cierran: si el sistema estuvo
    caído o nadie ejecutó el cierre, se ponen al día. Como no se tocan fechas,
    cerrar una vieja es inofensivo — el huésped efectivamente se fue.
    """
    ahora = ahora or obtener_fecha_argentina()
    dia_limite = ahora.date()

    # Antes de la hora de check-out, la reserva que termina hoy sigue en curso.
    if ahora.hour < HORA_CHECKOUT:
        dia_limite = dia_limite - timedelta(days=1)

    fin_del_dia_limite = datetime.combine(
        dia_limite, datetime.max.time()
    ).replace(tzinfo=ARGENTINA_TZ)

    candidatas = db.exec(
        select(Reserva).where(
            Reserva.estado == "activa",
            Reserva.fecha_checkout <= fin_del_dia_limite,
        )
    ).all()

    cerradas = []
    for reserva in candidatas:
        dia_salida = dia_argentina(reserva.fecha_checkout)
        if dia_salida is None or dia_salida > dia_limite:
            continue

        reserva.estado = "completada"
        db.add(reserva)

        habitacion = db.get(Habitacion, reserva.habitacion_id)
        cerradas.append({
            "reserva_id": reserva.id,
            "habitacion_numero": habitacion.numero if habitacion else reserva.habitacion_id,
            "huesped": reserva.nombre_huesped,
            "fecha_checkout": dia_salida.isoformat(),
            "total_estadia": reserva.total_estadia,
        })

    if cerradas:
        db.commit()
        print(f"🏨 [Check-out] {len(cerradas)} estadía(s) cerradas hasta el {dia_limite}")

    return {
        "success": True,
        "ejecutado": ahora.isoformat(),
        "dia_limite": dia_limite.isoformat(),
        "total_cerradas": len(cerradas),
        "reservas_cerradas": cerradas,
    }


async def _bucle_de_checkout():
    """Ejecuta el cierre una vez por día, sin depender de un cron externo.

    Despierta cada tanto en vez de dormir hasta la hora exacta: así se pone al
    día solo si el contenedor estuvo dormido o se reinició, que en Railway pasa
    seguido. Que la función sea idempotente es lo que hace esto seguro.
    """
    global _ultimo_dia_de_checkout
    import asyncio

    while True:
        try:
            ahora = obtener_fecha_argentina()
            if ahora.hour >= HORA_CHECKOUT and _ultimo_dia_de_checkout != ahora.date():
                with Session(engine) as db:
                    cerrar_estadias_terminadas(db, ahora)
                _ultimo_dia_de_checkout = ahora.date()
        except Exception as e:
            # Nunca dejar morir el bucle: mañana se vuelve a intentar.
            print(f"⚠️ [Check-out] Falló el cierre automático: {e}")

        await asyncio.sleep(INTERVALO_CHECKOUT_SEGUNDOS)


@app.on_event("startup")
async def programar_checkout_diario():
    """Arranca la tarea de cierre diario junto con el servidor."""
    import asyncio

    asyncio.create_task(_bucle_de_checkout())
    print(f"✅ [Check-out] Cierre automático activo (diario, {HORA_CHECKOUT}:00 hora Argentina)")


@app.post("/checkout-automatico")
def ejecutar_checkout_manual(db: Session = Depends(obtener_db), token: dict = Depends(verificar_token)):
    """Ejecuta el cierre a pedido. Corre todos los días solo; esto es por si
    se quiere adelantar. Es la misma función, así que es igual de segura."""
    return cerrar_estadias_terminadas(db)


@app.get("/checkout-automatico/proximos")
def obtener_proximos_checkouts(db: Session = Depends(obtener_db), token: dict = Depends(verificar_token)):
    """Estadías que terminan en los próximos 7 días y siguen abiertas."""
    ahora = obtener_fecha_argentina()
    hasta = datetime.combine(
        ahora.date() + timedelta(days=7), datetime.max.time()
    ).replace(tzinfo=ARGENTINA_TZ)

    reservas = db.exec(
        select(Reserva).where(
            Reserva.estado == "activa",
            Reserva.fecha_checkout <= hasta,
        ).order_by(Reserva.fecha_checkout)
    ).all()

    proximos = []
    for reserva in reservas:
        dia_salida = dia_argentina(reserva.fecha_checkout)
        habitacion = db.get(Habitacion, reserva.habitacion_id)
        proximos.append({
            "reserva_id": reserva.id,
            "habitacion_numero": habitacion.numero if habitacion else reserva.habitacion_id,
            "huesped": reserva.nombre_huesped,
            "fecha_checkout": dia_salida.isoformat() if dia_salida else None,
            "dias_restantes": (dia_salida - ahora.date()).days if dia_salida else None,
            "forma_pago": reserva.forma_pago,
            "total_estadia": reserva.total_estadia,
        })

    return {"total": len(proximos), "proximos_checkouts": proximos}


@app.get("/checkout-automatico/historial")
def obtener_historial_checkout(
    dias: int = Query(30, description="Días hacia atrás"),
    db: Session = Depends(obtener_db),
    token: dict = Depends(verificar_token),
):
    """Estadías ya cerradas. Se identifican por `estado`, no por `forma_pago`:
    antes el historial buscaba forma_pago == "Checkout Automático", que era el
    valor que el cierre escribía encima del medio de pago real."""
    ahora = obtener_fecha_argentina()
    desde = datetime.combine(
        ahora.date() - timedelta(days=dias), datetime.min.time()
    ).replace(tzinfo=ARGENTINA_TZ)

    reservas = db.exec(
        select(Reserva).where(
            Reserva.estado == "completada",
            Reserva.fecha_checkout >= desde,
        ).order_by(Reserva.fecha_checkout.desc())
    ).all()

    historial = []
    for reserva in reservas:
        dia_salida = dia_argentina(reserva.fecha_checkout)
        habitacion = db.get(Habitacion, reserva.habitacion_id)
        historial.append({
            "reserva_id": reserva.id,
            "habitacion_numero": habitacion.numero if habitacion else reserva.habitacion_id,
            "huesped": reserva.nombre_huesped,
            "fecha_checkout": dia_salida.isoformat() if dia_salida else None,
            "forma_pago": reserva.forma_pago,
            "total_estadia": reserva.total_estadia,
        })

    return {"dias_consultados": dias, "total": len(historial), "historial": historial}


@app.get("/status-checkout")
def obtener_estado_checkout(db: Session = Depends(obtener_db), token: dict = Depends(verificar_token)):
    """Si el cierre automático está corriendo y qué tiene pendiente."""
    ahora = obtener_fecha_argentina()

    pendientes = [
        r for r in db.exec(select(Reserva).where(Reserva.estado == "activa")).all()
        if (d := dia_argentina(r.fecha_checkout)) is not None and d < ahora.date()
    ]

    return {
        "estado": "✅ Automático (diario)",
        "hora_de_cierre": f"{HORA_CHECKOUT}:00 hora Argentina",
        "ultimo_dia_procesado": (
            _ultimo_dia_de_checkout.isoformat() if _ultimo_dia_de_checkout else "todavía no corrió"
        ),
        "fecha_servidor": ahora.isoformat(),
        "estadias_vencidas_sin_cerrar": len(pendientes),
        "ejecutar_ahora": "POST /checkout-automatico",
    }


# ─── ENDPOINT TEMPORAL: ver datos creados durante el outage de Railway ───
# Eliminar este endpoint cuando ya no se necesite.
from fastapi.responses import HTMLResponse

@app.get("/admin/datos-outage", response_class=HTMLResponse)
def ver_datos_outage(token: str = Query(...), db: Session = Depends(obtener_db)):
    if token != os.getenv("DUMP_TOKEN", "outage-2026-05"):
        raise HTTPException(status_code=403, detail="Token inválido")

    desde = datetime(2026, 5, 19, 0, 0, 0, tzinfo=timezone(timedelta(hours=-3)))

    clientes = {c.id: c for c in db.exec(select(Cliente)).all()}
    habs = {h.id: h for h in db.exec(select(Habitacion)).all()}

    reservas = db.exec(
        select(Reserva).where(Reserva.fecha_checkin >= desde).order_by(Reserva.id)
    ).all()
    pedidos = db.exec(
        select(Pedido).where(Pedido.fecha >= desde).order_by(Pedido.id)
    ).all()

    def esc(v):
        if v is None:
            return "-"
        return str(v).replace("<", "&lt;").replace(">", "&gt;")

    html = ["""<!doctype html><meta charset='utf-8'><title>Datos durante outage</title>
    <style>
      body{font-family:system-ui,Arial;padding:20px;max-width:1200px;margin:auto;background:#f7f7f8}
      h2{border-bottom:2px solid #333;padding-bottom:6px;margin-top:30px}
      table{border-collapse:collapse;width:100%;background:white;margin-bottom:20px;font-size:14px}
      th,td{border:1px solid #ddd;padding:8px;text-align:left;vertical-align:top}
      th{background:#333;color:white}
      tr:nth-child(even){background:#f3f3f3}
      .badge{display:inline-block;padding:2px 6px;border-radius:4px;background:#e0e0e0;font-size:12px}
      .estado-activa{background:#c8e6c9}
      .estado-completada{background:#bbdefb}
      .estado-cancelada{background:#ffcdd2}
      .estado-PAGADO{background:#c8e6c9}
      .estado-PENDIENTE{background:#fff9c4}
      pre{margin:0;font-family:inherit;white-space:pre-wrap}
    </style>"""]

    html.append(f"<h1>Datos de Render desde 19/05</h1>")
    html.append(f"<p><b>{len(reservas)}</b> reserva(s) &nbsp;|&nbsp; <b>{len(pedidos)}</b> pedido(s)</p>")

    # RESERVAS
    html.append("<h2>📋 Reservas</h2>")
    if not reservas:
        html.append("<p><i>Sin reservas en el rango.</i></p>")
    else:
        html.append("<table><tr><th>#</th><th>Estado</th><th>Origen</th><th>Huésped / Cliente</th>"
                    "<th>Habitación</th><th>Check-in</th><th>Check-out</th>"
                    "<th>Total</th><th>Seña</th><th>Pago</th></tr>")
        for r in reservas:
            cli = clientes.get(r.cliente_id)
            hab = habs.get(r.habitacion_id)
            huesped = r.nombre_huesped or (cli.nombre if cli else "?")
            cli_info = f"<br><small>{esc(cli.dni)} · {esc(cli.celular)} · pat: {esc(cli.patente)}</small>" if cli else ""
            hab_txt = f"{hab.numero} ({esc(hab.tipo)})" if hab else f"id={r.habitacion_id}(?)"
            html.append(f"<tr>"
                        f"<td>{r.id}</td>"
                        f"<td><span class='badge estado-{esc(r.estado)}'>{esc(r.estado)}</span></td>"
                        f"<td>{esc(r.origen)}</td>"
                        f"<td><b>{esc(huesped)}</b>{cli_info}</td>"
                        f"<td>{esc(hab_txt)}</td>"
                        f"<td>{esc(r.fecha_checkin)}</td>"
                        f"<td>{esc(r.fecha_checkout)}</td>"
                        f"<td>${r.total_estadia:.2f}</td>"
                        f"<td>${r.seña:.2f}</td>"
                        f"<td>{esc(r.forma_pago)}</td>"
                        f"</tr>")
        html.append("</table>")

    # PEDIDOS
    html.append("<h2>🍽️ Pedidos</h2>")
    if not pedidos:
        html.append("<p><i>Sin pedidos en el rango.</i></p>")
    else:
        html.append("<table><tr><th>#</th><th>Estado</th><th>Fecha</th><th>Habitación</th>"
                    "<th>Monto</th><th>Pago</th><th>Detalle</th></tr>")
        for p in pedidos:
            hab = habs.get(p.habitacion_id) if p.habitacion_id else None
            hab_txt = str(hab.numero) if hab else ("externo" if p.externo else "-")
            try:
                det = json.loads(p.detalle) if p.detalle else []
                if isinstance(det, list):
                    det_html = "<br>".join(
                        f"• {esc(it.get('cantidad','?'))}x {esc(it.get('nombre') or it.get('producto') or '?')} @ ${esc(it.get('precio','?'))}"
                        for it in det
                    )
                else:
                    det_html = esc(p.detalle)
            except Exception:
                det_html = esc(p.detalle)
            html.append(f"<tr>"
                        f"<td>{p.id}</td>"
                        f"<td><span class='badge estado-{esc(p.estado)}'>{esc(p.estado)}</span></td>"
                        f"<td>{esc(p.fecha)}</td>"
                        f"<td>{esc(hab_txt)}</td>"
                        f"<td>${p.monto:.2f}</td>"
                        f"<td>{esc(p.forma_pago)}</td>"
                        f"<td><pre>{det_html}</pre></td>"
                        f"</tr>")
        html.append("</table>")

    return "".join(html)


# ═══════════════════════════════════════════════════════════════════════
#                    INTEGRACIÓN CON SISTEMA DE FINANZAS
# ═══════════════════════════════════════════════════════════════════════
# Modelo PULL: el sistema de finanzas consulta GET /finanzas/ingresos
# cuando el usuario aprieta "Sincronizar". No hay webhook push.
# ═══════════════════════════════════════════════════════════════════════

FINANZAS_API_KEY = os.getenv("FINANZAS_API_KEY", "")


def verificar_finanzas_api_key(x_api_key: str = Header(..., alias="X-Api-Key")):
    if not FINANZAS_API_KEY or x_api_key != FINANZAS_API_KEY:
        raise HTTPException(status_code=401, detail="API key inválida")


@app.get("/finanzas/ingresos")
def listar_ingresos_finanzas(
    desde: str = Query(..., description="Fecha desde YYYY-MM-DD (inclusive)"),
    hasta: str = Query(..., description="Fecha hasta YYYY-MM-DD (inclusive)"),
    db: Session = Depends(obtener_db),
    _: None = Depends(verificar_finanzas_api_key),
):
    """
    Retorna ingresos en [desde, hasta] inclusive, alineado con la lógica de
    /analytics/detalle-diario (facturación, no cash-flow real).

    Criterio EXACTO (debe coincidir con el panel de análisis diario):
      - Pedidos en el rango (filtrados por `fecha` de creación), excluyendo
        los cancelados (comparación case-insensitive sobre `estado`).
      - Reservas en el rango (filtradas por `fecha_checkin`), excluyendo
        `estado == "cancelada"`. Se suma `total_estadia`.
      - `forma_pago` normalizada: estados internos como "Seña Recibida",
        "PENDIENTE_SEÑA", "Pagado Completo" → "No especificado".
      - `fecha` en la respuesta normalizada a hora Argentina y bucketeada
        por la fecha de creación del pedido (no por `pagado_at`).
    """
    try:
        d_desde = datetime.strptime(desde, "%Y-%m-%d").replace(tzinfo=ARGENTINA_TZ)
        d_hasta_excl = (datetime.strptime(hasta, "%Y-%m-%d") + timedelta(days=1)).replace(tzinfo=ARGENTINA_TZ)
    except ValueError:
        raise HTTPException(status_code=400, detail="Formato de fecha inválido. Usá YYYY-MM-DD")

    ingresos = []

    # ── Pedidos en el rango (excluir cancelados case-insensitive) ──────
    pedidos = db.exec(
        select(Pedido).where(
            Pedido.fecha >= d_desde,
            Pedido.fecha < d_hasta_excl,
        )
    ).all()
    for p in pedidos:
        if not pedido_cuenta_como_ingreso(p):
            continue

        # Bucketear por fecha de creación normalizada a ART (consistente
        # con analytics)
        fecha_norm = normalizar_fecha_argentina(p.fecha) or p.fecha

        try:
            items = json.loads(p.detalle) if p.detalle else []
            if isinstance(items, list) and items:
                resumen = ", ".join(
                    f"{it.get('cantidad', '?')}x {it.get('nombre') or it.get('producto') or 'item'}"
                    for it in items[:4]
                )
                if len(items) > 4:
                    resumen += "…"
            else:
                resumen = ""
        except Exception:
            resumen = ""
        descripcion = f"Pedido #{p.id}"
        if p.habitacion_id:
            descripcion += f" — hab {p.habitacion_id}"
        elif p.externo:
            descripcion += " — externo"
        if p.estado and p.estado.upper() != "PAGADO":
            descripcion += f" [{p.estado}]"
        if resumen:
            descripcion += f" ({resumen})"

        ingresos.append({
            "id": f"pedido_{p.id}",
            "tipo": "restobar",
            "monto": float(p.monto),
            "forma_pago": _normalizar_forma_pago(p.forma_pago),
            "fecha": fecha_norm.isoformat() if fecha_norm else None,
            "descripcion": descripcion,
        })

    # ── Reservas no canceladas, total_estadia, filtradas por check-in ─
    reservas = db.exec(
        select(Reserva).where(
            Reserva.estado != "cancelada",
            Reserva.fecha_checkin >= d_desde,
            Reserva.fecha_checkin < d_hasta_excl,
        )
    ).all()
    for r in reservas:
        fecha_norm = normalizar_fecha_argentina(r.fecha_checkin) or r.fecha_checkin
        descripcion = f"Reserva #{r.id}"
        if r.nombre_huesped:
            descripcion += f" — {r.nombre_huesped}"
        if r.habitacion_id:
            descripcion += f" — hab {r.habitacion_id}"
        ingresos.append({
            "id": f"reserva_{r.id}",
            "tipo": "reserva",
            "monto": float(r.total_estadia),
            "forma_pago": _normalizar_forma_pago(r.forma_pago),
            "fecha": fecha_norm.isoformat() if fecha_norm else None,
            "descripcion": descripcion,
        })

    return {"desde": desde, "hasta": hasta, "ingresos": ingresos}

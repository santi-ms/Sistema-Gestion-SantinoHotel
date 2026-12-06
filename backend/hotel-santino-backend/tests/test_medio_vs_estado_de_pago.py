"""
Tests de la separación entre CÓMO pagó y SI pagó.

`forma_pago` guardaba las dos cosas en un mismo campo: a veces un medio real
("efectivo", "transferencia") y a veces un estado del cobro ("Seña Recibida",
"Pagado Completo"). Por eso el gráfico de formas de pago mostraba
"Seña Pendiente" como si fuera una manera de pagar, y no se podía responder
algo tan básico como cuánto entró por transferencia.

Ahora el estado vive en su propio campo, `estado_pago`, que un disparador
mantiene al día en cada alta y cada edición. `forma_pago` no se toca: los
datos viejos quedan donde estaban y los lectores usan las dos funciones.

Lo que más importa de este archivo son los tests de la última sección: la
separación no puede mover ni un peso de lo que el panel venía informando.
"""
import pytest
from fastapi.testclient import TestClient
from passlib.context import CryptContext
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, SQLModel, create_engine, select

from tests.fechas_de_prueba import momento_argentino

import hotel
from hotel import (
    PAGO_COMPLETO,
    PAGO_PENDIENTE,
    PAGO_SEÑA,
    PAGO_SIN_REGISTRAR,
    Cliente,
    ConfiguracionSistema,
    Habitacion,
    Reserva,
    derivar_estado_de_pago,
    estado_de_pago_de,
    medio_de_pago_de,
    monto_cobrado_de_reserva,
)

HASHER_DE_TEST = CryptContext(schemes=["pbkdf2_sha256"])


def _reserva(forma_pago, total=200000, seña=50000, estado="activa"):
    return Reserva(
        cliente_id=1, habitacion_id=1,
        fecha_checkin=momento_argentino(2027, 4, 10),
        fecha_checkout=momento_argentino(2027, 4, 12),
        seña=seña, total_estadia=total, forma_pago=forma_pago,
        nombre_huesped="X", estado=estado,
    )


# ─────────── Qué es un estado y qué es un medio ───────────

@pytest.mark.parametrize("valor, esperado", [
    ("efectivo", PAGO_COMPLETO),
    ("transferencia", PAGO_COMPLETO),
    ("Pagado Completo", PAGO_COMPLETO),
    ("Seña Recibida", PAGO_SEÑA),
    ("PAGADO_SEÑA", PAGO_SEÑA),
    ("PENDIENTE_SEÑA", PAGO_PENDIENTE),
    ("Seña Pendiente", PAGO_PENDIENTE),
    ("Seña Pendiente Verificación", PAGO_PENDIENTE),
    ("Pendiente - Reserva Web", PAGO_PENDIENTE),
    ("", PAGO_SIN_REGISTRAR),
    (None, PAGO_SIN_REGISTRAR),
])
def test_cada_valor_historico_cae_en_un_estado(valor, esperado):
    assert derivar_estado_de_pago(valor) == esperado


@pytest.mark.parametrize("valor", [
    "efectivo", "transferencia", "tarjeta", "mercadopago",
])
def test_un_medio_de_pago_real_se_reconoce(valor):
    assert medio_de_pago_de(_reserva(valor)) == valor


@pytest.mark.parametrize("valor", [
    "Seña Recibida", "Seña Pendiente", "Pagado Completo", "PENDIENTE_SEÑA",
    "Cancelado", "", None,
])
def test_un_estado_no_es_un_medio_de_pago(valor):
    """El gráfico mostraba "Seña Pendiente" como si fuera una forma de pagar."""
    assert medio_de_pago_de(_reserva(valor)) is None


def test_checkout_automatico_tampoco_es_un_medio(_=None):
    """Lo escribía el cierre de estadías anterior, pisando el medio real."""
    assert medio_de_pago_de(_reserva("Checkout Automático")) is None
    assert medio_de_pago_de(_reserva("checkout_manual")) is None


def test_un_medio_nuevo_que_nadie_previo_se_respeta(_=None):
    """Si mañana cargan "cripto", no hay que tocar el código para que cuente."""
    assert medio_de_pago_de(_reserva("cripto")) == "cripto"


# ─────────── El disparador no deja el estado viejo ───────────

@pytest.fixture
def db_con_reserva(test_db: Session):
    test_db.add(Habitacion(numero=1, tipo="Estándar", capacidad=2, precio=75000))
    test_db.add(Cliente(nombre="Juan", dni="1", celular="1"))
    test_db.commit()
    return test_db


def test_al_crearla_queda_con_su_estado(db_con_reserva):
    r = _reserva("PENDIENTE_SEÑA")
    db_con_reserva.add(r)
    db_con_reserva.commit()
    db_con_reserva.refresh(r)

    assert r.estado_pago == PAGO_PENDIENTE


def test_al_cambiar_la_forma_de_pago_el_estado_la_sigue(db_con_reserva):
    """Hay más de diez lugares que escriben forma_pago. Si el estado no los
    siguiera, los informes mentirían apenas se olvidara uno."""
    r = _reserva("PENDIENTE_SEÑA")
    db_con_reserva.add(r)
    db_con_reserva.commit()

    r.forma_pago = "Pagado Completo"
    db_con_reserva.add(r)
    db_con_reserva.commit()
    db_con_reserva.refresh(r)

    assert r.estado_pago == PAGO_COMPLETO


def test_una_reserva_vieja_sin_el_campo_igual_se_entiende(db_con_reserva):
    """Las que ya estaban en la base lo tienen vacío hasta que corre el
    backfill; mientras tanto se deduce del campo de siempre."""
    r = _reserva("Seña Recibida")
    r.estado_pago = None
    assert estado_de_pago_de(r) == PAGO_SEÑA


def test_el_backfill_completa_las_viejas(db_con_reserva, monkeypatch):
    monkeypatch.setattr(hotel, "engine", db_con_reserva.get_bind())
    r = _reserva("Seña Recibida")
    db_con_reserva.add(r)
    db_con_reserva.commit()
    # Simula una fila vieja: el disparador ya la completó, la vaciamos.
    db_con_reserva.exec(
        hotel.text("UPDATE reserva SET estado_pago = NULL")
    )
    db_con_reserva.commit()

    resultado = hotel.completar_estado_de_pago()

    db_con_reserva.expire_all()
    assert resultado["completadas"] == 1
    assert db_con_reserva.exec(select(Reserva)).first().estado_pago == PAGO_SEÑA


def test_correr_el_backfill_dos_veces_no_hace_nada_la_segunda(db_con_reserva, monkeypatch):
    monkeypatch.setattr(hotel, "engine", db_con_reserva.get_bind())
    db_con_reserva.add(_reserva("efectivo"))
    db_con_reserva.commit()

    hotel.completar_estado_de_pago()
    assert hotel.completar_estado_de_pago()["completadas"] == 0


# ─────────── Lo que no puede cambiar: la plata ───────────

@pytest.mark.parametrize("forma_pago, esperado", [
    ("efectivo", 200000),                    # medio real -> cobrado completo
    ("transferencia", 200000),
    ("Pagado Completo", 200000),
    ("Seña Recibida", 50000),                # sólo la seña
    ("PAGADO_SEÑA", 50000),
    ("PENDIENTE_SEÑA", 0),                   # no entró nada
    ("Seña Pendiente", 0),
    ("Seña Pendiente Verificación", 0),
    ("", 50000),                             # sin dato: consta la seña
    (None, 50000),
])
def test_la_separacion_no_mueve_un_peso(forma_pago, esperado):
    """El criterio de cobro es exactamente el de antes del cambio. Si esto se
    rompe, los informes del dueño cambian de un día para el otro."""
    assert monto_cobrado_de_reserva(_reserva(forma_pago)) == esperado


def test_una_cancelada_sigue_sin_contar():
    assert monto_cobrado_de_reserva(_reserva("efectivo", estado="cancelada")) == 0


def test_la_seña_nunca_supera_el_total():
    assert monto_cobrado_de_reserva(_reserva("Seña Recibida", total=30000, seña=99999)) == 30000


# ─────────── El gráfico de formas de pago ───────────

@pytest.fixture
def api(monkeypatch):
    monkeypatch.setattr(hotel, "pwd_context", HASHER_DE_TEST)
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    SQLModel.metadata.create_all(engine)
    monkeypatch.setattr(hotel, "engine", engine)

    def _db():
        with Session(engine) as session:
            yield session

    hotel.app.dependency_overrides[hotel.obtener_db] = _db
    monkeypatch.setattr(
        hotel, "obtener_fecha_argentina",
        lambda: hotel.datetime(2027, 4, 20, 12, 0, tzinfo=hotel.ARGENTINA_TZ),
    )

    with Session(engine) as s:
        s.add(ConfiguracionSistema(
            clave=hotel.CLAVE_LISTA_PRECIOS, valor=hotel.VERSION_LISTA_PRECIOS))
        s.add(Habitacion(numero=1, tipo="Estándar", capacidad=2, precio=75000))
        s.add(Cliente(nombre="Juan", dni="1", celular="1"))
        s.commit()

    with TestClient(hotel.app) as client:
        client.post("/registro", json={"email": "d@s.com", "contraseña": "x", "rol": "dueño"})
        token = client.post("/login", data={"username": "d@s.com", "password": "x"}).json()["access_token"]
        client.headers["Authorization"] = f"Bearer {token}"
        yield client, engine

    hotel.app.dependency_overrides.clear()


def test_el_grafico_ya_no_muestra_estados_como_formas_de_pago(api):
    """Era el síntoma más visible: "Seña Pendiente" figuraba al lado de
    "efectivo" como si fueran dos maneras de pagar."""
    client, engine = api
    with Session(engine) as s:
        s.add(_reserva("efectivo"))
        s.add(_reserva("Seña Pendiente"))
        s.add(_reserva("Pagado Completo"))
        s.commit()

    formas = {f["forma_pago"] for f in client.get("/analytics/formas-pago").json()}

    assert "efectivo" in formas
    assert "Seña Pendiente" not in formas
    assert "Pagado Completo" not in formas
    assert "No especificado" in formas       # las dos sin medio real


def test_se_puede_saber_cuanto_entro_por_cada_medio(api):
    client, engine = api
    with Session(engine) as s:
        s.add(_reserva("efectivo", total=100000))
        s.add(_reserva("transferencia", total=300000))
        s.commit()

    por_medio = {f["forma_pago"]: f["monto"]
                 for f in client.get("/analytics/formas-pago").json()}

    assert por_medio["efectivo"] == 100000
    assert por_medio["transferencia"] == 300000


def test_el_listado_separa_las_dos_cosas(api):
    client, engine = api
    with Session(engine) as s:
        s.add(_reserva("Seña Recibida"))
        s.commit()

    reserva = client.get("/reservas").json()[0]

    assert reserva["estado_pago"] == PAGO_SEÑA
    assert reserva["medio_pago"] is None
    assert reserva["forma_pago"] == "Seña Recibida"   # el campo viejo intacto

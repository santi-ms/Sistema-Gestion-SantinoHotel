"""
Tests de punta a punta: que los tres canales cobren lo mismo.

El hotel vende por tres lados —el panel, la página web y el bot de WhatsApp—
y cada uno calculaba el precio por su cuenta. Para la Habitación 7 eso daba:

    la web decía y cobraba   $150.000
    el bot decía $150.000 y guardaba $110.000
    el panel decía y cobraba $110.000

El huésped pagaba distinto según por dónde entrara, y el bot se contradecía a
sí mismo. Estos tests corren contra los endpoints de verdad para que no pueda
volver a pasar.
"""
import pytest
from fastapi.testclient import TestClient
from passlib.context import CryptContext
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, SQLModel, create_engine, select

import hotel
from hotel import Cliente, ConfiguracionSistema, Habitacion, Reserva

HASHER_DE_TEST = CryptContext(schemes=["pbkdf2_sha256"])

CHECKIN = "2027-01-10"
CHECKOUT = "2027-01-12"   # 2 noches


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

    with Session(engine) as s:
        # La lista de precios ya aplicada: el arranque no debe pisar los datos
        # que arma este test. (Que la pise es justo lo que prueba su propio
        # test de idempotencia en test_precios.py.)
        s.add(ConfiguracionSistema(
            clave=hotel.CLAVE_LISTA_PRECIOS, valor=hotel.VERSION_LISTA_PRECIOS
        ))
        # La Habitación 7 tal cual estaba: dos precios distintos cargados.
        s.add(Habitacion(
            numero=7, tipo="Estándar", capacidad=6,
            precio=110000, precio_minimo=150000, precio_maximo=160000,
            descuento_transferencia=15000,
        ))
        s.add(Cliente(nombre="Juan", dni="1", celular="1155667788"))
        s.commit()

    with TestClient(hotel.app) as client:
        client.post("/registro", json={"email": "d@s.com", "contraseña": "x", "rol": "dueño"})
        token = client.post("/login", data={"username": "d@s.com", "password": "x"}).json()["access_token"]
        client.headers["Authorization"] = f"Bearer {token}"
        yield client, engine

    hotel.app.dependency_overrides.clear()


def _hab_id(engine):
    with Session(engine) as s:
        return s.exec(select(Habitacion)).first().id


def _payload_bot(hab_id, mascota=False):
    return {
        "nombre_completo": "Juan Pérez",
        "dni": "30111222",
        "celular": "1155667788",
        "cantidad_personas": 2,
        "habitacion_id": hab_id,
        "fecha_ingreso": CHECKIN,
        "fecha_egreso": CHECKOUT,
        "mascota": mascota,
    }


def _precio_web(client):
    r = client.get("/verificar-disponibilidad", params={
        "checkin": CHECKIN, "checkout": CHECKOUT, "huespedes": 2})
    assert r.status_code == 200, r.text
    habs = r.json()["habitaciones_disponibles"]
    return habs[0]["precio"]


def _precio_panel(client, hab_id):
    r = client.get(f"/habitaciones/{hab_id}/cotizar", params={
        "fecha_checkin": CHECKIN, "fecha_checkout": CHECKOUT})
    assert r.status_code == 200, r.text
    return r.json()["precio_por_noche"]


# ─────────── Los tres canales ───────────

def test_la_web_y_el_panel_cotizan_lo_mismo(api):
    client, engine = api
    assert _precio_web(client) == _precio_panel(client, _hab_id(engine))


def test_el_bot_guarda_el_mismo_precio_que_cotizo(api):
    """El bug que más plata costaba: cotizaba $150.000 y guardaba $110.000."""
    client, engine = api
    cotizado = _precio_panel(client, _hab_id(engine))

    r = client.post("/api/reservas/bot", json=_payload_bot(_hab_id(engine)))
    assert r.status_code == 200, r.text

    with Session(engine) as s:
        reserva = s.exec(select(Reserva)).first()

    assert reserva.total_estadia == cotizado * 2       # 2 noches
    assert reserva.total_estadia != 110000 * 2         # ya no usa el precio fijo


def test_el_modo_fijo_manda_en_todos_los_canales(api):
    client, engine = api

    r = client.put("/configuracion/modo-precio", json={"modo": "fijo"})
    assert r.status_code == 200, r.text

    assert _precio_web(client) == 110000
    assert _precio_panel(client, _hab_id(engine)) == 110000


def test_el_modo_dinamico_manda_en_todos_los_canales(api):
    client, engine = api

    client.put("/configuracion/modo-precio", json={"modo": "dinamico"})

    assert _precio_web(client) == 150000      # hotel vacío: el piso del rango
    assert _precio_panel(client, _hab_id(engine)) == 150000


# ─────────── El interruptor ───────────

def test_el_modo_arranca_en_dinamico(api):
    client, _ = api
    assert client.get("/configuracion/modo-precio").json()["modo"] == "dinamico"


def test_avisa_que_habitaciones_les_falta_el_rango(api):
    """En modo dinámico, una habitación sin rango cobra su precio fijo y nadie
    se entera. Ese fue el agujero la vez pasada."""
    client, engine = api
    with Session(engine) as s:
        s.add(Habitacion(numero=99, tipo="Estándar", capacidad=2, precio=50000))
        s.commit()

    d = client.get("/configuracion/modo-precio").json()

    assert 99 in d["habitaciones_sin_rango"]
    assert 99 in d["incompletas"]


def test_un_empleado_no_puede_cambiar_el_modo(api):
    client, _ = api
    client.post("/registro", json={"email": "e@s.com", "contraseña": "x", "rol": "empleado"})
    token = client.post("/login", data={"username": "e@s.com", "password": "x"}).json()["access_token"]

    r = client.put("/configuracion/modo-precio", json={"modo": "fijo"},
                   headers={"Authorization": f"Bearer {token}"})

    assert r.status_code == 403


def test_un_modo_inventado_se_rechaza(api):
    client, _ = api
    assert client.put("/configuracion/modo-precio", json={"modo": "vaya a saber"}).status_code == 400


# ─────────── El precio sube cuando se llena ───────────

def test_la_web_sube_el_precio_cuando_se_llena_el_hotel(api):
    """Lo que no pasaba: con máximo = mínimo + $0,01 el precio no se movía."""
    client, engine = api
    assert _precio_web(client) == 150000      # vacío

    with Session(engine) as s:
        s.add(Habitacion(numero=8, tipo="Estándar", capacidad=6,
                         precio=0, precio_minimo=150000, precio_maximo=160000))
        s.commit()
        otra = s.exec(select(Habitacion).where(Habitacion.numero == 8)).first()
        s.add(Reserva(
            cliente_id=1, habitacion_id=otra.id,
            fecha_checkin=hotel.datetime(2027, 1, 10, tzinfo=hotel.ARGENTINA_TZ),
            fecha_checkout=hotel.datetime(2027, 1, 12, tzinfo=hotel.ARGENTINA_TZ),
            seña=0, total_estadia=0, forma_pago="efectivo",
            nombre_huesped="Ocupa", estado="activa",
        ))
        s.commit()

    # Media ocupación: el precio se corre a la mitad del rango.
    assert _precio_web(client) == 155000


# ─────────── Descuento por transferencia y mascota ───────────

def test_la_web_informa_el_precio_con_transferencia(api):
    client, _ = api
    r = client.get("/verificar-disponibilidad", params={
        "checkin": CHECKIN, "checkout": CHECKOUT, "huespedes": 2})
    hab = r.json()["habitaciones_disponibles"][0]

    assert hab["precio"] == 150000
    assert hab["descuento_transferencia"] == 15000
    assert hab["precio_transferencia"] == 135000


def test_el_panel_cotiza_con_descuento_si_se_le_dice(api):
    client, engine = api
    r = client.get(f"/habitaciones/{_hab_id(engine)}/cotizar", params={
        "fecha_checkin": CHECKIN, "fecha_checkout": CHECKOUT,
        "forma_pago": "transferencia"})
    p = r.json()

    assert p["precio_total_lista"] == 300000          # 150.000 × 2
    assert p["descuento_transferencia"] == 30000      # 15.000 × 2 noches
    assert p["precio_total"] == 270000


def test_la_reserva_guarda_que_viene_una_mascota(api):
    """Se le cobraba el extra y el dato se tiraba: nadie en el hotel se
    enteraba de que venía un perro."""
    client, engine = api

    r = client.post("/api/reservas/bot", json=_payload_bot(_hab_id(engine), mascota=True))
    assert r.status_code == 200, r.text

    with Session(engine) as s:
        reserva = s.exec(select(Reserva)).first()
    assert reserva.mascota is True

    listado = client.get("/reservas").json()
    assert listado[0]["mascota"] is True

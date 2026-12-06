"""
Tests de las validaciones de entrada.

Tres agujeros que la auditoría encontró abiertos:

  - `POST /reservas` (el panel) no comprobaba que la salida fuera posterior a
    la entrada. Los endpoints del bot sí lo hacían desde siempre. Una reserva
    al revés deja una estadía de noches negativas que después ensucia la
    ocupación y los análisis. La edición tenía el mismo agujero.
  - Los ítems de un pedido llegaban con cantidad y precio del cliente, sin
    control. El monto lo calcula el servidor, pero sobre esos números: un
    precio negativo restaba de la caja del día.
  - Un precio o una seña negativos entraban igual.
"""
import pytest
from fastapi.testclient import TestClient
from passlib.context import CryptContext
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, SQLModel, create_engine, select

import hotel
from hotel import Cliente, ConfiguracionSistema, Habitacion, Pedido, Reserva

HASHER_DE_TEST = CryptContext(schemes=["pbkdf2_sha256"])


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
        s.add(ConfiguracionSistema(
            clave=hotel.CLAVE_LISTA_PRECIOS, valor=hotel.VERSION_LISTA_PRECIOS))
        s.add(Habitacion(numero=1, tipo="Estándar", capacidad=2,
                         precio=75000, precio_minimo=75000, precio_maximo=90000))
        s.add(Cliente(nombre="Juan", dni="1", celular="1"))
        s.commit()

    with TestClient(hotel.app) as client:
        client.post("/registro", json={"email": "d@s.com", "contraseña": "x", "rol": "dueño"})
        token = client.post("/login", data={"username": "d@s.com", "password": "x"}).json()["access_token"]
        client.headers["Authorization"] = f"Bearer {token}"
        yield client, engine

    hotel.app.dependency_overrides.clear()


def _reserva(checkin="2027-03-10T00:00:00", checkout="2027-03-12T00:00:00",
             precio=150000, seña=0):
    return {
        "habitacion_id": 1,
        "nombre_huesped": "Juan Pérez",
        "precio": precio,
        "seña": seña,
        "forma_pago": "efectivo",
        "fecha_checkin": checkin,
        "fecha_checkout": checkout,
    }


def _contar_reservas(engine):
    with Session(engine) as s:
        return len(s.exec(select(Reserva)).all())


# ─────────── Fechas de la reserva ───────────

def test_una_reserva_normal_entra(api):
    client, engine = api
    assert client.post("/reservas", json=_reserva()).status_code == 200
    assert _contar_reservas(engine) == 1


def test_no_se_puede_salir_antes_de_entrar(api):
    client, engine = api
    r = client.post("/reservas", json=_reserva(
        checkin="2027-03-12T00:00:00", checkout="2027-03-10T00:00:00"))

    assert r.status_code == 400
    assert "posterior" in r.json()["detail"]
    assert _contar_reservas(engine) == 0


def test_no_se_puede_entrar_y_salir_el_mismo_instante(api):
    client, engine = api
    r = client.post("/reservas", json=_reserva(
        checkin="2027-03-10T00:00:00", checkout="2027-03-10T00:00:00"))

    assert r.status_code == 400
    assert _contar_reservas(engine) == 0


def test_tampoco_al_editar(api):
    """El alta no lo validaba y la edición tampoco."""
    client, engine = api
    client.post("/reservas", json=_reserva())
    with Session(engine) as s:
        original = s.exec(select(Reserva)).first()
        reserva_id, salida_original = original.id, original.fecha_checkout

    r = client.put(f"/reservas/{reserva_id}", json={
        "fecha_checkin": "2027-03-12T00:00:00",
        "fecha_checkout": "2027-03-10T00:00:00",
    })

    assert r.status_code == 400
    with Session(engine) as s:
        # La reserva quedó exactamente como estaba.
        assert s.exec(select(Reserva)).first().fecha_checkout == salida_original


# ─────────── Montos de la reserva ───────────

def test_un_precio_negativo_no_entra(api):
    client, engine = api
    r = client.post("/reservas", json=_reserva(precio=-50000))

    assert r.status_code == 400
    assert _contar_reservas(engine) == 0


def test_una_seña_negativa_no_entra(api):
    client, engine = api
    r = client.post("/reservas", json=_reserva(seña=-10000))

    assert r.status_code == 400
    assert _contar_reservas(engine) == 0


def test_una_reserva_de_cortesia_en_cero_sigue_siendo_valida(api):
    """Cero no es lo mismo que negativo: un familiar que no paga es legítimo."""
    client, _ = api
    assert client.post("/reservas", json=_reserva(precio=0)).status_code == 200


# ─────────── Items del pedido ───────────

def _pedido(items, estado="PAGADO", forma_pago="efectivo"):
    return {"items": items, "estado": estado, "forma_pago": forma_pago}


def _contar_pedidos(engine):
    with Session(engine) as s:
        return len(s.exec(select(Pedido)).all())


def test_un_pedido_normal_entra(api):
    client, engine = api
    r = client.post("/pedidos", json=_pedido(
        [{"descripcion": "Coca", "cantidad": 2, "precio": 3000}]))

    assert r.status_code == 200
    with Session(engine) as s:
        assert s.exec(select(Pedido)).first().monto == 6000


def test_un_precio_negativo_no_puede_restar_de_la_caja(api):
    client, engine = api
    r = client.post("/pedidos", json=_pedido(
        [{"descripcion": "Coca", "cantidad": 1, "precio": -99999}]))

    assert r.status_code == 400
    assert "precio" in r.json()["detail"].lower()
    assert _contar_pedidos(engine) == 0


def test_una_cantidad_negativa_tampoco(api):
    client, engine = api
    r = client.post("/pedidos", json=_pedido(
        [{"descripcion": "Coca", "cantidad": -5, "precio": 3000}]))

    assert r.status_code == 400
    assert _contar_pedidos(engine) == 0


def test_cantidad_cero_no_tiene_sentido(api):
    client, engine = api
    r = client.post("/pedidos", json=_pedido(
        [{"descripcion": "Coca", "cantidad": 0, "precio": 3000}]))

    assert r.status_code == 400
    assert _contar_pedidos(engine) == 0


def test_un_pedido_sin_items_no_entra(api):
    client, engine = api
    assert client.post("/pedidos", json=_pedido([])).status_code == 400
    assert _contar_pedidos(engine) == 0


def test_un_item_gratis_es_valido(api):
    """Una cortesía con precio cero es legítima; negativo no."""
    client, _ = api
    assert client.post("/pedidos", json=_pedido(
        [{"descripcion": "Agua cortesía", "cantidad": 1, "precio": 0}])).status_code == 200


def test_el_item_malo_se_nombra_en_el_error(api):
    """Para que el que carga sepa cuál corregir."""
    client, _ = api
    r = client.post("/pedidos", json=_pedido([
        {"descripcion": "Coca", "cantidad": 1, "precio": 3000},
        {"descripcion": "Fernet", "cantidad": 1, "precio": -500},
    ]))

    assert "Fernet" in r.json()["detail"]


def test_al_editar_un_pedido_tambien_se_valida(api):
    client, engine = api
    client.post("/pedidos", json=_pedido(
        [{"descripcion": "Coca", "cantidad": 2, "precio": 3000}]))
    with Session(engine) as s:
        pedido_id = s.exec(select(Pedido)).first().id

    r = client.put(f"/pedidos/{pedido_id}", json=_pedido(
        [{"descripcion": "Coca", "cantidad": 2, "precio": -3000}]))

    assert r.status_code == 400
    with Session(engine) as s:
        assert s.exec(select(Pedido)).first().monto == 6000   # quedó como estaba

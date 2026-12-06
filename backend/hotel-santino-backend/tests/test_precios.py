"""
Tests del precio: un solo número por habitación.

Qué estaba roto
---------------
Cada habitación tenía DOS precios cargados a la vez —`precio` (fijo) y
`precio_minimo`/`precio_maximo` (rango)— y no había ningún lugar donde
constara cuál mandaba. Cada canal elegía por su cuenta:

  - la página web cobraba el rango,
  - el panel mostraba el fijo,
  - y el bot de WhatsApp cotizaba con el rango y guardaba con el fijo, así que
    le prometía $150.000 al huésped y registraba $110.000.

Encima el formulario exigía cargar el rango aunque se quisiera precio fijo, y
para pasar esa validación alguien puso máximo = mínimo + $0,01 en las quince
habitaciones: el precio "por disponibilidad" no se movía ni un peso entre el
hotel vacío y el hotel lleno.

Lo que fija este archivo: que el modo sea explícito, que haya un solo camino
de precio y que los tres canales digan lo mismo.
"""
from datetime import datetime

import pytest
from sqlmodel import Session, select

from tests.fechas_de_prueba import momento_argentino

import hotel
from hotel import (
    ARGENTINA_TZ,
    Cliente,
    ConfiguracionSistema,
    Habitacion,
    Reserva,
    MODO_PRECIO_DINAMICO,
    MODO_PRECIO_FIJO,
    calcular_precio_dinamico,
    cotizar_estadia,
    guardar_modo_precio,
    obtener_modo_precio,
    tasa_de_ocupacion,
)

CHECKIN = datetime(2027, 1, 10, 14, 0, tzinfo=ARGENTINA_TZ)
CHECKOUT = datetime(2027, 1, 12, 10, 0, tzinfo=ARGENTINA_TZ)  # 2 noches


def _hab(db, numero, capacidad, precio, minimo=None, maximo=None, descuento=None):
    h = Habitacion(
        numero=numero, tipo="Estándar", capacidad=capacidad, precio=precio,
        precio_minimo=minimo, precio_maximo=maximo, descuento_transferencia=descuento,
    )
    db.add(h)
    db.commit()
    db.refresh(h)
    return h


def _ocupar(db, habitacion_id, nombre="X"):
    db.add(Reserva(
        cliente_id=1, habitacion_id=habitacion_id,
        fecha_checkin=momento_argentino(2027, 1, 10, 14),
        fecha_checkout=momento_argentino(2027, 1, 12, 10),
        seña=0, total_estadia=0, forma_pago="efectivo",
        nombre_huesped=nombre, estado="activa",
    ))
    db.commit()


# ─────────── El modo es explícito ───────────

def test_sin_configurar_arranca_en_dinamico(test_db):
    assert obtener_modo_precio(test_db) == MODO_PRECIO_DINAMICO


def test_el_modo_se_guarda_y_se_lee(test_db):
    guardar_modo_precio(test_db, MODO_PRECIO_FIJO)
    assert obtener_modo_precio(test_db) == MODO_PRECIO_FIJO

    guardar_modo_precio(test_db, MODO_PRECIO_DINAMICO)
    assert obtener_modo_precio(test_db) == MODO_PRECIO_DINAMICO


def test_un_modo_inventado_se_rechaza(test_db):
    from fastapi import HTTPException
    with pytest.raises(HTTPException):
        guardar_modo_precio(test_db, "lo_que_sea")
    assert obtener_modo_precio(test_db) == MODO_PRECIO_DINAMICO


def test_el_modo_vale_para_todo_el_hotel(test_db):
    """Por habitación volvería a permitir medio hotel en cada modo, que es
    exactamente como se llegó al problema."""
    a = _hab(test_db, 1, 2, precio=65000, minimo=75000, maximo=90000)
    b = _hab(test_db, 2, 2, precio=70000, minimo=75000, maximo=90000)

    guardar_modo_precio(test_db, MODO_PRECIO_FIJO)
    assert calcular_precio_dinamico(a, CHECKIN, CHECKOUT, test_db) == 65000
    assert calcular_precio_dinamico(b, CHECKIN, CHECKOUT, test_db) == 70000

    guardar_modo_precio(test_db, MODO_PRECIO_DINAMICO)
    assert calcular_precio_dinamico(a, CHECKIN, CHECKOUT, test_db) == 75000
    assert calcular_precio_dinamico(b, CHECKIN, CHECKOUT, test_db) == 75000


# ─────────── El precio por disponibilidad se mueve de verdad ───────────

def test_con_el_hotel_vacio_cobra_el_minimo(test_db):
    h = _hab(test_db, 1, 2, precio=0, minimo=75000, maximo=90000)
    assert calcular_precio_dinamico(h, CHECKIN, CHECKOUT, test_db) == 75000


def test_con_el_hotel_lleno_cobra_el_maximo(test_db):
    h = _hab(test_db, 1, 2, precio=0, minimo=75000, maximo=90000)
    _ocupar(test_db, h.id)
    assert calcular_precio_dinamico(h, CHECKIN, CHECKOUT, test_db) == 90000


def test_a_mitad_de_ocupacion_cobra_el_punto_medio(test_db):
    """Esto es lo que NO pasaba: con máximo = mínimo + $0,01 el precio no se
    movía un peso entre el hotel vacío y el lleno."""
    a = _hab(test_db, 1, 2, precio=0, minimo=75000, maximo=90000)
    _hab(test_db, 2, 2, precio=0, minimo=75000, maximo=90000)
    _ocupar(test_db, a.id)

    assert tasa_de_ocupacion(CHECKIN, CHECKOUT, test_db) == 0.5
    assert calcular_precio_dinamico(a, CHECKIN, CHECKOUT, test_db) == 82500


def test_una_reserva_cancelada_no_empuja_el_precio(test_db):
    h = _hab(test_db, 1, 2, precio=0, minimo=75000, maximo=90000)
    test_db.add(Reserva(
        cliente_id=1, habitacion_id=h.id,
        fecha_checkin=momento_argentino(2027, 1, 10, 14),
        fecha_checkout=momento_argentino(2027, 1, 12, 10),
        seña=0, total_estadia=0, forma_pago="efectivo",
        nombre_huesped="Canceló", estado="cancelada",
    ))
    test_db.commit()

    assert calcular_precio_dinamico(h, CHECKIN, CHECKOUT, test_db) == 75000


def test_sin_rango_cargado_cae_al_precio_fijo(test_db):
    """No es otro modo: es un dato que falta. El panel lo marca aparte."""
    h = _hab(test_db, 1, 2, precio=65000, minimo=None, maximo=None)
    assert calcular_precio_dinamico(h, CHECKIN, CHECKOUT, test_db) == 65000


def test_un_rango_invertido_no_baja_el_precio(test_db):
    """Un error de carga no puede terminar cobrando menos que el piso."""
    h = _hab(test_db, 1, 2, precio=0, minimo=90000, maximo=75000)
    _ocupar(test_db, h.id)
    assert calcular_precio_dinamico(h, CHECKIN, CHECKOUT, test_db) == 90000


# ─────────── Descuento por transferencia: por noche ───────────

def test_el_descuento_por_transferencia_es_por_noche(test_db):
    h = _hab(test_db, 1, 2, precio=0, minimo=75000, maximo=75000, descuento=5000)

    p = cotizar_estadia(h, CHECKIN, CHECKOUT, False, test_db, "transferencia")

    assert p["noches"] == 2
    assert p["precio_total_lista"] == 150000
    assert p["descuento_transferencia"] == 10000     # 5.000 × 2 noches
    assert p["precio_total"] == 140000


def test_pagando_de_otra_forma_no_hay_descuento(test_db):
    h = _hab(test_db, 1, 2, precio=0, minimo=75000, maximo=75000, descuento=5000)

    p = cotizar_estadia(h, CHECKIN, CHECKOUT, False, test_db, "efectivo")

    assert p["precio_total"] == 150000
    assert p["pago_con_descuento"] is False


def test_la_cotizacion_siempre_informa_las_dos_puntas(test_db):
    """Para que cualquier pantalla las muestre sin recalcular nada."""
    h = _hab(test_db, 1, 2, precio=0, minimo=75000, maximo=75000, descuento=5000)

    p = cotizar_estadia(h, CHECKIN, CHECKOUT, False, test_db)

    assert p["precio_total_lista"] == 150000
    assert p["precio_total_transferencia"] == 140000


def test_el_descuento_nunca_deja_el_total_en_negativo(test_db):
    h = _hab(test_db, 1, 2, precio=0, minimo=3000, maximo=3000, descuento=99999)

    p = cotizar_estadia(h, CHECKIN, CHECKOUT, False, test_db, "transferencia")

    assert p["precio_total"] == 0


def test_sin_descuento_cargado_no_pasa_nada(test_db):
    h = _hab(test_db, 1, 2, precio=0, minimo=75000, maximo=75000, descuento=None)

    p = cotizar_estadia(h, CHECKIN, CHECKOUT, False, test_db, "transferencia")

    assert p["precio_total"] == 150000


# ─────────── La mascota ───────────

def test_la_mascota_se_cobra_por_noche(test_db):
    """La web la cobraba una sola vez y el bot por noche: la misma estadía
    salía $7.000 o $21.000 según por dónde entrara el huésped."""
    h = _hab(test_db, 1, 2, precio=0, minimo=75000, maximo=75000)

    p = cotizar_estadia(h, CHECKIN, CHECKOUT, True, test_db)

    assert p["extra_mascota"] == 14000   # 7.000 × 2 noches
    assert p["precio_total"] == 164000


def test_el_descuento_se_aplica_despues_de_la_mascota(test_db):
    h = _hab(test_db, 1, 2, precio=0, minimo=75000, maximo=75000, descuento=5000)

    p = cotizar_estadia(h, CHECKIN, CHECKOUT, True, test_db, "transferencia")

    assert p["precio_total"] == 150000 + 14000 - 10000


# ─────────── El caso exacto de la auditoría ───────────

@pytest.fixture
def hab_7(test_db):
    """La Habitación 7 tal como estaba: panel $110.000, web $150.000."""
    return _hab(test_db, 7, 6, precio=110000, minimo=150000, maximo=150000.01)


def test_ya_no_hay_dos_precios_para_la_misma_habitacion(hab_7, test_db):
    """El panel pedía la cotización y la web otra; ahora es la misma función."""
    del_panel = cotizar_estadia(hab_7, CHECKIN, CHECKOUT, False, test_db)
    por_noche = calcular_precio_dinamico(hab_7, CHECKIN, CHECKOUT, test_db)

    assert del_panel["precio_por_noche"] == por_noche


def test_en_modo_fijo_manda_el_precio_fijo_y_nadie_mas(hab_7, test_db):
    guardar_modo_precio(test_db, MODO_PRECIO_FIJO)
    assert calcular_precio_dinamico(hab_7, CHECKIN, CHECKOUT, test_db) == 110000


def test_en_modo_dinamico_manda_el_rango_y_nadie_mas(hab_7, test_db):
    guardar_modo_precio(test_db, MODO_PRECIO_DINAMICO)
    assert calcular_precio_dinamico(hab_7, CHECKIN, CHECKOUT, test_db) == 150000


# ─────────── La lista de precios nueva ───────────

def test_la_lista_carga_los_rangos_por_capacidad(test_db, monkeypatch):
    monkeypatch.setattr(hotel, "engine", test_db.get_bind())
    for numero, capacidad in [(6, 2), (5, 3), (12, 4), (1, 5), (7, 6), (10, 7)]:
        _hab(test_db, numero, capacidad, precio=1)

    hotel.aplicar_lista_de_precios()

    esperado = {
        6:  (75000, 90000, 5000),
        5:  (85000, 98000, 5000),
        12: (120000, 140000, 10000),
        1:  (135000, 150000, 15000),
        7:  (145000, 160000, 15000),
        10: (145000, 160000, 15000),   # la de 7 personas, igual que la de 6
    }
    for numero, (minimo, maximo, descuento) in esperado.items():
        h = test_db.exec(select(Habitacion).where(Habitacion.numero == numero)).first()
        test_db.refresh(h)
        assert (h.precio_minimo, h.precio_maximo, h.descuento_transferencia) == \
            (minimo, maximo, descuento), f"habitación {numero}"


def test_el_precio_fijo_queda_igual_al_piso_del_rango(test_db, monkeypatch):
    """Para que cambiar de modo no le cambie el número al huésped. Tener los
    dos campos en desacuerdo fue justamente el problema."""
    monkeypatch.setattr(hotel, "engine", test_db.get_bind())
    _hab(test_db, 7, 6, precio=110000)

    hotel.aplicar_lista_de_precios()

    h = test_db.exec(select(Habitacion).where(Habitacion.numero == 7)).first()
    test_db.refresh(h)
    assert h.precio == h.precio_minimo == 145000


def test_la_lista_se_aplica_una_sola_vez(test_db, monkeypatch):
    """Un redeploy no puede pisar un precio que el dueño cambió después."""
    monkeypatch.setattr(hotel, "engine", test_db.get_bind())
    _hab(test_db, 6, 2, precio=1)

    primera = hotel.aplicar_lista_de_precios()

    h = test_db.exec(select(Habitacion).where(Habitacion.numero == 6)).first()
    h.precio_minimo = 80000          # el dueño lo retoca desde el panel
    test_db.add(h)
    test_db.commit()

    segunda = hotel.aplicar_lista_de_precios()

    test_db.refresh(h)
    assert primera["aplicada"] is True
    assert segunda["aplicada"] is False
    assert h.precio_minimo == 80000


def test_informa_las_habitaciones_sin_tarifa_para_su_capacidad(test_db, monkeypatch):
    monkeypatch.setattr(hotel, "engine", test_db.get_bind())
    _hab(test_db, 6, 2, precio=1)
    _hab(test_db, 99, 12, precio=1)   # capacidad que no está en la lista

    r = hotel.aplicar_lista_de_precios()

    assert r["sin_lista"] == [99]
    assert r["actualizadas"] == 1


# ─────────── Las noches ───────────

def test_las_noches_se_cuentan_por_dia_no_por_horas(test_db):
    """Lo encontró este archivo: con ingreso 14:00 y salida 10:00 la
    diferencia es un día y veinte horas, y se truncaba a UNA noche. Del 10 al
    12 son dos noches, se entre y se salga a la hora que se entre y se salga.
    """
    h = _hab(test_db, 1, 2, precio=0, minimo=75000, maximo=75000)

    con_hora_real = cotizar_estadia(
        h,
        datetime(2027, 1, 10, 14, 0, tzinfo=ARGENTINA_TZ),
        datetime(2027, 1, 12, 10, 0, tzinfo=ARGENTINA_TZ),
        False, test_db,
    )
    a_medianoche = cotizar_estadia(
        h,
        datetime(2027, 1, 10, 0, 0, tzinfo=ARGENTINA_TZ),
        datetime(2027, 1, 12, 0, 0, tzinfo=ARGENTINA_TZ),
        False, test_db,
    )

    assert con_hora_real["noches"] == 2
    assert con_hora_real["precio_total"] == a_medianoche["precio_total"]


def test_entrar_y_salir_el_mismo_dia_es_una_noche(test_db):
    h = _hab(test_db, 1, 2, precio=0, minimo=75000, maximo=75000)

    p = cotizar_estadia(
        h,
        datetime(2027, 1, 10, 14, 0, tzinfo=ARGENTINA_TZ),
        datetime(2027, 1, 10, 20, 0, tzinfo=ARGENTINA_TZ),
        False, test_db,
    )

    assert p["noches"] == 1

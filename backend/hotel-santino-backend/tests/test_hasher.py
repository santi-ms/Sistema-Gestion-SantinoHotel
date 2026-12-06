"""
Tests del hasher de contraseñas.

Qué pasó
--------
`hotel.py` configura `CryptContext(schemes=["bcrypt"])`, pero `bcrypt` no
estaba declarado en requirements.txt: venía instalado de rebote como
dependencia de otra cosa. Un rebuild limpio resolvió las dependencias de
nuevo, bcrypt no entró, y el login empezó a tirar

    MissingBackendError: bcrypt: no backends available

Nadie podía entrar al panel. El código no había cambiado: lo que cambió fue
lo que el servidor tenía instalado, y nada en el repositorio lo fijaba.

Estos tests corren contra el `pwd_context` real —sin el parche que usan los
demás tests— para que la falta del backend se vea acá y no en producción.
"""
import pytest

import hotel


def test_el_hasher_tiene_backend():
    """Si esto falla, nadie puede iniciar sesión. Suele ser bcrypt ausente."""
    try:
        hotel.pwd_context.hash("una-clave")
    except Exception as e:
        pytest.fail(
            f"El hasher no tiene backend disponible ({type(e).__name__}: {e}). "
            "Revisá que 'bcrypt' esté en requirements.txt y realmente instalado."
        )


def test_hashea_y_verifica():
    h = hotel.pwd_context.hash("clave-del-dueño")

    assert h != "clave-del-dueño"           # no la guarda en claro
    assert hotel.pwd_context.verify("clave-del-dueño", h)
    assert not hotel.pwd_context.verify("otra-clave", h)


def test_sigue_verificando_los_hashes_que_ya_estan_guardados():
    """Cambiar la versión de bcrypt no puede dejar afuera a los usuarios que
    ya existen: sus contraseñas están hasheadas con el formato viejo."""
    import bcrypt

    guardado = bcrypt.hashpw(b"clave-vieja", bcrypt.gensalt(rounds=12)).decode()

    assert hotel.pwd_context.verify("clave-vieja", guardado)
    assert not hotel.pwd_context.verify("clave-nueva", guardado)


def test_dos_hashes_de_la_misma_clave_son_distintos():
    """Con sal: dos cuentas con la misma contraseña no comparten el hash."""
    a = hotel.pwd_context.hash("misma")
    b = hotel.pwd_context.hash("misma")

    assert a != b
    assert hotel.pwd_context.verify("misma", a)
    assert hotel.pwd_context.verify("misma", b)


def test_el_diagnostico_avisa_si_el_hasher_esta_roto(monkeypatch):
    """Para no volver a diagnosticar a ciegas: la URL lo tiene que decir."""
    from fastapi.testclient import TestClient
    from sqlalchemy import create_engine
    from sqlalchemy.pool import StaticPool
    from sqlmodel import Session, SQLModel

    engine = create_engine("sqlite:///:memory:",
                           connect_args={"check_same_thread": False},
                           poolclass=StaticPool)
    SQLModel.metadata.create_all(engine)
    monkeypatch.setattr(hotel, "engine", engine)

    def _db():
        with Session(engine) as s:
            yield s

    hotel.app.dependency_overrides[hotel.obtener_db] = _db

    class HasherRoto:
        def hash(self, _):
            raise RuntimeError("bcrypt: no backends available")

    monkeypatch.setattr(hotel, "pwd_context", HasherRoto())

    try:
        d = TestClient(hotel.app).get("/diagnostico").json()
    finally:
        hotel.app.dependency_overrides.clear()

    assert d["estado"] == "con problemas"
    assert "no backends available" in d["hasher"]
    assert any("iniciar sesión" in p for p in d["problemas"])

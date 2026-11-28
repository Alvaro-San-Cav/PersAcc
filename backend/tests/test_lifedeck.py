"""Tests del cliente de la bandeja de LifeDeck (sin red: requests.request simulado)."""
import sys
from datetime import date
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.integrations import lifedeck  # noqa: E402
from src.integrations import notion_parser as np  # noqa: E402
from src.models import TipoMovimiento  # noqa: E402


class FakeResp:
    def __init__(self, status, payload):
        self.status_code = status
        self._payload = payload

    def json(self):
        return self._payload


@pytest.fixture
def calls(monkeypatch):
    log = []
    responses = {}

    def fake_request(method, url, params=None, json=None, headers=None, timeout=None):
        log.append({"method": method, "url": url, "op": params["op"], "json": json, "auth": headers["Authorization"]})
        return responses.get(params["op"], FakeResp(200, {}))

    monkeypatch.setattr(lifedeck.requests, "request", fake_request)
    return log, responses


def client():
    return lifedeck.LifeDeckClient({"enabled": True, "url": "https://ld.example/", "token": "t" * 43})


def test_get_all_entries_maps_to_notion_shape(calls):
    log, responses = calls
    responses["pending"] = FakeResp(200, {"entries": [
        {"id": "a", "date": "2026-11-02", "kind": "INVERSION_AHORRO", "amount": 50, "concept": "Fondo",
         "category": None, "relevance": None},
        {"id": "b", "date": "2026-11-03", "kind": "GASTO", "amount": "12.5", "concept": "Café",
         "category": "Comida", "relevance": "LI"},
    ]})
    out = client().get_all_entries()
    assert log[0]["url"] == "https://ld.example/api/finance"
    assert log[0]["auth"] == "Bearer " + "t" * 43
    assert out[1] == {"id": "b", "concepto": "Café", "importe": 12.5, "tipo": "Gasto", "categoria": "Comida",
                      "relevancia": "LI", "fecha": date(2026, 11, 3)}
    assert np.map_tipo_movimiento(out[0]["tipo"]) == TipoMovimiento.INVERSION


def test_ack_batches_and_discard(calls, monkeypatch):
    log, responses = calls
    monkeypatch.setattr(lifedeck, "ACK_BATCH", 2)
    responses["ack"] = FakeResp(200, {"updated": 2})
    assert client().discard(["1", "2", "2", "3"]) == 4
    assert [c["json"] for c in log] == [
        {"ids": ["1", "2"], "status": "discarded"},
        {"ids": ["3"], "status": "discarded"},
    ]


def test_test_connection_reports_bad_token(calls):
    _, responses = calls
    responses["ping"] = FakeResp(401, {"error": "unauthorized"})
    ok, detail = client().test_connection()
    assert ok is False and "Token no válido" in detail


def test_not_configured_is_noop():
    c = lifedeck.LifeDeckClient({"enabled": True, "url": "", "token": ""})
    assert c.is_configured() is False
    assert c.get_all_entries() == []


def test_norm_concept_matches_lifedeck():
    assert lifedeck.norm_concept("Café  Starbucks 2x!") == "cafe starbucks x"
    assert lifedeck.norm_concept("Año Nuevo") == "ano nuevo"


def test_build_hints_most_used_category_and_relevance():
    from types import SimpleNamespace as NS
    from src.models import RelevanciaCode

    cats = [NS(id=1, nombre="Cafetería", es_activo=True), NS(id=2, nombre="Otros", es_activo=True),
            NS(id=3, nombre="Vieja", es_activo=False), NS(id=4, nombre="Salario", es_activo=True)]
    g = TipoMovimiento.GASTO
    entries = [
        NS(concepto="Café", categoria_id=1, tipo_movimiento=g, relevancia_code=RelevanciaCode.LI, fecha_real=date(2026, 1, 1)),
        NS(concepto="cafe", categoria_id=1, tipo_movimiento=g, relevancia_code=RelevanciaCode.LI, fecha_real=date(2026, 2, 1)),
        NS(concepto="CAFÉ", categoria_id=2, tipo_movimiento=g, relevancia_code=RelevanciaCode.SUP, fecha_real=date(2026, 3, 1)),
        NS(concepto="Algo", categoria_id=3, tipo_movimiento=g, relevancia_code=None, fecha_real=date(2026, 3, 1)),
        NS(concepto="Nómina", categoria_id=4, tipo_movimiento=TipoMovimiento.INGRESO, relevancia_code=None, fecha_real=date(2026, 3, 1)),
    ]
    hints = lifedeck.build_hints(entries, cats)
    assert hints[0] == {"c": "cafe", "k": "GASTO", "cat": "Cafetería", "r": "LI", "n": 3}
    assert {"c": "nomina", "k": "INGRESO", "cat": "Salario", "r": None, "n": 1} in hints
    assert all(h["cat"] != "Vieja" for h in hints)


def test_build_movements_newest_first_compact_and_capped(monkeypatch):
    from types import SimpleNamespace as NS

    g = TipoMovimiento.GASTO
    entries = [
        NS(id=1, concepto="Mercadona ", categoria_id=1, tipo_movimiento=g, importe=23.456, fecha_real=date(2026, 11, 3)),
        NS(id=2, concepto="Nómina", categoria_id=2, tipo_movimiento=TipoMovimiento.INGRESO, importe=1800, fecha_real=date(2026, 11, 1)),
        NS(id=3, concepto="Bar", categoria_id=9, tipo_movimiento=g, importe=4, fecha_real=date(2026, 11, 3)),
    ]
    movs = lifedeck.build_movements(entries, {1: "Súper", 2: "Salario"})
    assert movs[0] == {"f": "2026-11-03", "t": "GASTO", "c": "Bar", "i": 4.0, "cat": ""}
    assert movs[1] == {"f": "2026-11-03", "t": "GASTO", "c": "Mercadona", "i": 23.46, "cat": "Súper"}
    assert movs[2]["t"] == "INGRESO"

    monkeypatch.setattr(lifedeck, "MAX_MOVEMENTS_BYTES", 150)
    assert len(lifedeck.build_movements(entries, {})) == 2


def test_autosync_if_stale_throttles(monkeypatch):
    started = []
    monkeypatch.setattr(lifedeck, "_lifedeck_active", lambda: True)
    monkeypatch.setattr(lifedeck, "sync_summary_background", lambda: started.append(1))
    monkeypatch.setattr(lifedeck, "_last_sync", 0.0)
    assert lifedeck.autosync_if_stale(now=1000.0) is True
    monkeypatch.setattr(lifedeck, "_last_sync", 1000.0)
    assert lifedeck.autosync_if_stale(now=1060.0) is False
    assert lifedeck.autosync_if_stale(now=1200.0) is True
    monkeypatch.setattr(lifedeck, "_lifedeck_active", lambda: False)
    monkeypatch.setattr(lifedeck, "_last_sync", 0.0)
    assert lifedeck.autosync_if_stale(now=5000.0) is False
    assert len(started) == 2


class _Cierre:
    def __init__(self, mes):
        self.mes_fiscal = mes


def test_mes_activo_es_el_siguiente_al_ultimo_cierre(monkeypatch):
    from src import business_logic as bl
    from src import database as db

    monkeypatch.setattr(db, "get_all_meses_fiscales_cerrados", lambda *a, **k: [_Cierre("2026-10"), _Cierre("2026-11")])
    assert bl.primer_mes_abierto() == "2026-12"
    assert lifedeck._current_month() == "2026-12"
    monkeypatch.setattr(db, "get_all_meses_fiscales_cerrados", lambda *a, **k: [_Cierre("2026-12")])
    assert bl.primer_mes_abierto() == "2027-01"
    monkeypatch.setattr(db, "get_all_meses_fiscales_cerrados", lambda *a, **k: [])
    assert bl.primer_mes_abierto(hoy=date(2026, 11, 27)) == "2026-11"


def test_bandeja_de_mes_cerrado_va_al_dia_1_del_activo(monkeypatch):
    """Cerrado noviembre al cobrar la nómina el 25: un gasto del 27-nov se apunta el 1-dic."""
    from src import business_logic as bl
    from src import database as db

    monkeypatch.setattr(db, "get_all_meses_fiscales_cerrados", lambda *a, **k: [_Cierre("2026-11")])
    ajustar = bl.ajustador_mes_abierto()
    assert ajustar(date(2026, 11, 27)) == date(2026, 12, 1)
    assert ajustar(date(2026, 12, 3)) == date(2026, 12, 3)
    assert ajustar(date(2027, 1, 2)) == date(2027, 1, 2)


class _CierreF:
    def __init__(self, mes, fecha, saldo=0.0):
        from datetime import datetime as _dt

        self.mes_fiscal = mes
        self.fecha_cierre = _dt.fromisoformat(fecha)
        self.saldo_inicio = saldo


def test_build_pace_saldo_e_inicio_y_proxima_nomina(monkeypatch):
    from src import database as db

    cierres = [_CierreF("2026-09", "2026-09-26T10:00"), _CierreF("2026-10", "2026-10-24T09:00"),
               _CierreF("2026-11", "2026-11-25T20:00")]
    monkeypatch.setattr(db, "get_all_meses_fiscales_cerrados", lambda *a, **k: cierres)
    monkeypatch.setattr(db, "get_cierre_mes", lambda mes, *a, **k: _CierreF(mes, "2026-11-25T20:00", 300.0))
    out = lifedeck.build_pace("2026-12", {"balance_mes": 1500.0, "total_inversion": 400.0})
    assert out == {"saldo_inicio": 300.0, "saldo_cuenta": 1400.0, "inicio_nomina": "2026-11-25",
                   "proxima_nomina": "2026-12-26"}


def test_push_history_sube_cerrados_una_vez(monkeypatch):
    from src import config as cfg
    from src import database as db

    store = {"lifedeck.history_pushed": ["2026-10"]}
    monkeypatch.setattr(cfg, "get_config_value", lambda k, d=None: store.get(k, d))
    monkeypatch.setattr(cfg, "set_config_value", lambda k, v: store.__setitem__(k, v))
    monkeypatch.setattr(db, "get_all_meses_fiscales_cerrados", lambda *a, **k: [_Cierre("2026-09"), _Cierre("2026-10"), _Cierre("2026-11")])
    pushed = []

    class C:
        def push_snapshot(self, mes):
            pushed.append(mes)
            return mes

    assert lifedeck.push_history(C()) == 2
    assert pushed == ["2026-11", "2026-09"]
    assert store["lifedeck.history_pushed"] == ["2026-09", "2026-10", "2026-11"]
    assert lifedeck.push_history(C()) == 0


def test_proxima_nomina_alrededor_del_cambio_de_mes(monkeypatch):
    """Cierres el 31, el 2, el 1…: la próxima nómina cae en torno al 1, no a mitad de mes."""
    from src import database as db

    cierres = [_CierreF("2026-06", "2026-07-02T10:00"), _CierreF("2026-07", "2026-07-31T10:00"),
               _CierreF("2026-08", "2026-09-01T10:00"), _CierreF("2026-09", "2026-10-02T10:00"),
               _CierreF("2026-10", "2026-10-31T10:00"), _CierreF("2026-11", "2026-11-27T10:00")]
    monkeypatch.setattr(db, "get_all_meses_fiscales_cerrados", lambda *a, **k: cierres)
    monkeypatch.setattr(db, "get_cierre_mes", lambda mes, *a, **k: None)
    out = lifedeck.build_pace("2026-12", {})
    assert out["inicio_nomina"] == "2026-11-27"
    assert out["proxima_nomina"] in ("2026-12-31", "2027-01-01")

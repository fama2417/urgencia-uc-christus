"""Casos que rompían el backend: entradas basura, caída larga de camas, horas inconsistentes."""
import json
import os
from datetime import datetime, timedelta
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import simulador
import urgencia
from conector import Conector
from motor import Motor, cargar_diario, fecha, reproducir, validar
from test_conector import Servidor
from urgencia import Turno, crear_api

CORTE = "2026-12-16T12:00"
with open("eventos.jsonl", encoding="utf-8") as f:
    BASE = [json.loads(l) for l in f if l.strip()]


class Entradas(unittest.TestCase):
    def test_eventos_malformados_no_envenenan_el_motor(self):
        m = reproducir(BASE, CORTE)
        antes = m.informe(CORTE)["cola"]
        malos = [[1], "texto", {"event_id": "B1"}, {"event_id": "B2", "paciente_id": "P", "tipo": "llegada", "fecha_hora": "ayer"},
                 {"event_id": "B3", "paciente_id": "P", "tipo": "llegada", "fecha_hora": "2026-12-16T12:00+00:00"},
                 {"event_id": "B4", "paciente_id": [1], "tipo": "llegada", "fecha_hora": CORTE}]
        for malo in malos:
            self.assertFalse(m.procesar(malo))
        self.assertEqual(m.informe(CORTE)["cola"], antes)
        self.assertEqual(len(m.rechazos), 4 + len(malos))
        self.assertTrue(m.procesar({"event_id": "OK", "paciente_id": "PAC-N", "tipo": "llegada", "fecha_hora": CORTE}))
        self.assertEqual(len(m.rechazos), 4 + len(malos))  # sobreviven a la reconstrucción
        json.dumps(m.informe(CORTE))

    def test_lineas_malformadas_en_el_archivo(self):
        m = reproducir(BASE + [{"event_id": "X"}, "basura"], CORTE)
        self.assertEqual(len(m.cola(CORTE)), 25)
        self.assertEqual(len(m.rechazos), 6)

    def test_caida_larga_no_infla_eventos_ni_alertas(self):
        m = reproducir(BASE, CORTE)
        pid, n = m.cola(CORTE)[0]["paciente_id"], len(m.eventos)
        for _ in range(500):
            self.assertTrue(m.pendiente(pid, CORTE))
        self.assertEqual(len(m.eventos), n + 1)
        self.assertEqual(sum(a["tipo"] == "pendiente_box" for a in m.alertas), 1)

    def test_cola_a_hora_anterior_no_tiene_esperas_negativas(self):
        m = reproducir(BASE, CORTE)
        self.assertEqual(m.cola("2026-12-16T06:00"), [])
        self.assertTrue(all(p["espera_min"] >= 0 for p in m.cola("2026-12-16T09:00")))

    def test_event_id_externo_no_choca_con_ids_locales(self):
        m = reproducir(BASE, CORTE)
        for i in range(len(m.eventos), len(m.eventos) + 3):
            m.procesar({"event_id": f"local-{i}", "paciente_id": f"PAC-L{i}", "tipo": "llegada", "fecha_hora": CORTE})
        pid = m.cola(CORTE)[0]["paciente_id"]
        self.assertTrue(m.iniciar(pid, "BOX-50", "2026-12-16T12:01"))
        self.assertEqual(m.pacientes[pid]["estado"], "atencion")

    def test_motivo_de_rechazo_informativo(self):
        motivos = {r["event_id"]: r["motivo"] for r in reproducir(BASE, CORTE).rechazos}
        self.assertEqual(motivos["EV-9001"], "alta no permitido: paciente sin llegada")


def ev(eid, pid, tipo, hora, **campos):
    return dict(event_id=eid, paciente_id=pid, tipo=tipo, fecha_hora="2026-12-16T" + hora, **campos)


def en_espera(*categorias):
    """Motor con PAC-0, PAC-1... triados a las 10:00 con esas categorías."""
    m = Motor()
    for i, c in enumerate(categorias):
        m.procesar(ev(f"L{i}", f"PAC-{i}", "llegada", "10:00"))
        m.procesar(ev(f"T{i}", f"PAC-{i}", "triage", "10:00", categoria=c))
    return m


class Ataques(unittest.TestCase):
    def test_tipos_hostiles_se_rechazan_sin_tocar_el_estado(self):
        m = en_espera(3)
        antes = m.informe("2026-12-16T11:00")
        malos = [ev("B1", "PAC-0", "inicio_atencion", "10:05", box="   "),
                 ev("B2", "PAC-0", "inicio_atencion", "10:05", box=123),
                 ev("B3", "PAC-0", "inicio_atencion", "10:05", box=[1]),
                 ev("B4", "PAC-0", "inicio_atencion", "10:05", box=" BOX-1"),
                 ev("L9", " PAC-0 ", "llegada", "10:05"),
                 ev(" T0 ", "PAC-0", "triage", "10:05", categoria=1),
                 ev("N1", "PAC-9", "llegada", "10:05", nota=float("nan")),
                 ev("N2", "PAC-9", "llegada", "10:05", nota=[[[]]])]
        for malo in malos:
            self.assertFalse(m.procesar(malo), malo)
        informe = m.informe("2026-12-16T11:00")
        self.assertEqual(informe["cola"], antes["cola"])
        self.assertEqual(list(m.pacientes), ["PAC-0"])
        json.dumps(informe, allow_nan=False)  # JSON estricto: sin NaN ni anidamiento hostil

    def test_reenvio_de_event_id_con_otro_contenido_no_reescribe_el_pasado(self):
        m = en_espera(4)
        impostor = ev("T0", "PAC-0", "triage", "09:59", categoria=1)  # mismo id, antes y más grave
        self.assertFalse(m.procesar(impostor))
        self.assertEqual(m.pacientes["PAC-0"]["categoria"], 4)
        self.assertIn("otro contenido", m.rechazos[-1]["motivo"])
        self.assertTrue(m.procesar(ev("T0", "PAC-0", "triage", "10:00", categoria=4)))  # reenvío idéntico
        self.assertEqual(m.metricas["duplicados_ignorados"], 1)

    def test_evento_tardio_no_revierte_un_box_confirmado_por_camas(self):
        m = en_espera(3)
        self.assertTrue(m.iniciar("PAC-0", "BOX-9", "2026-12-16T11:00"))
        self.assertFalse(m.procesar(ev("X", "PAC-0", "inicio_atencion", "10:30", box="BOX-2")))
        self.assertEqual((m.pacientes["PAC-0"]["estado"], m.pacientes["PAC-0"]["box"]), ("atencion", "BOX-9"))
        self.assertIn("contradice", m.rechazos[-1]["motivo"])
        self.assertTrue(m.procesar(ev("A", "PAC-0", "alta", "12:00")))  # el flujo normal sigue

    def test_consultar_el_informe_no_modifica_alertas_ni_historial(self):
        m = reproducir(BASE, CORTE)
        antes = m.informe(CORTE)
        futuro = m.informe("9999-01-01T00:00")
        self.assertGreater(len(futuro["alertas"]), len(antes["alertas"]))  # se informan...
        self.assertEqual(m.informe(CORTE), antes)  # ...pero no quedan grabadas

    def test_reingreso_tras_alta_se_rechaza_e_informa(self):
        m = en_espera(3)
        m.iniciar("PAC-0", "BOX-9", "2026-12-16T10:10")
        m.procesar(ev("A", "PAC-0", "alta", "10:20"))
        self.assertFalse(m.procesar(ev("L2", "PAC-0", "llegada", "11:00")))
        self.assertEqual(m.rechazos[-1]["motivo"], "llegada no permitido: paciente en estado alta")

    def test_ingesta_de_eventos_en_orden_no_es_cuadratica(self):
        eventos = []
        for i in range(600):
            hora = f"2026-12-16T{6 + i // 60:02d}:{i % 60:02d}"
            eventos += [dict(event_id=f"L{i}", paciente_id=f"P{i}", tipo="llegada", fecha_hora=hora),
                        dict(event_id=f"T{i}", paciente_id=f"P{i}", tipo="triage", fecha_hora=hora, categoria=3 + i % 3)]
        m, t = Motor(), time.monotonic()
        for e in eventos:
            m.procesar(e)
        self.assertLess(time.monotonic() - t, 5)  # antes: ~21 s con solo 400 eventos
        fin = "2026-12-16T17:00"
        self.assertEqual(m.informe(fin), reproducir(eventos, fin).informe(fin))  # mismo estado que la reconstrucción


    def test_bordes_de_las_reglas(self):
        m = en_espera(1, 2, 3, 4)  # triados a las 10:00
        cola = {p["paciente_id"]: p for p in m.cola("2026-12-16T12:00")}  # 120 min = 2 x 60 exacto
        self.assertFalse(cola["PAC-2"]["escalada"])  # R4: "más del doble", estricto
        self.assertTrue({p["paciente_id"]: p for p in m.cola("2026-12-16T12:00:01")}["PAC-2"]["escalada"])
        self.assertFalse(cola["PAC-1"]["escalada"])  # C2 nunca escala
        self.assertEqual(cola["PAC-0"]["categoria_efectiva"], 1)
        self.assertFalse(m.cola("2026-12-16T10:00")[0]["excedido"])  # C1 a los 0 min aún no excede
        c4 = {p["paciente_id"]: p for p in m.cola("2026-12-17T10:00")}["PAC-3"]
        self.assertEqual(c4["categoria_efectiva"], 3)  # una sola vez, aunque espere 24 h
        m = en_espera(*[3] * 5)
        m.procesar(ev("Z1", "PAC-Z", "llegada", "11:00"))
        m.procesar(ev("Z2", "PAC-Y", "llegada", "11:30"))  # dentro de la hora: sin otra alerta
        self.assertEqual([a["fecha_hora"] for a in m.alertas if a["tipo"] == "saturacion"],
                         ["2026-12-16T10:00", "2026-12-16T11:00"])  # exactamente 60 min: se permite

    def test_ingesta_de_a_uno_equivale_a_reproducir_en_cualquier_orden(self):
        esperado = reproducir(BASE, CORTE).informe(CORTE)
        for orden in (BASE, BASE[::-1]):  # en orden usa el camino incremental; al revés, la reconstrucción
            m = Motor()
            for e in orden:
                if e["fecha_hora"] <= CORTE:
                    m.procesar(e)
            informe = m.informe(CORTE)
            for campo in ("cola", "alertas", "metricas", "historial"):
                self.assertEqual(informe[campo], esperado[campo], campo)


class Escala(unittest.TestCase):
    """Ingesta masiva: en orden y al revés debe ser rápida y dar el mismo resultado."""

    @staticmethod
    def dia_repetido(veces):
        return sorted((dict(e, event_id=f"{e['event_id']}-{k}", paciente_id=f"{e['paciente_id']}-{k}")
                       for k in range(veces) for e in BASE), key=lambda e: (e["fecha_hora"], e["event_id"]))

    def test_rafaga_al_reves_es_lineal_y_equivale_a_reproducir(self):
        eventos = self.dia_repetido(4)  # ~1 240 eventos
        m, t = Motor(), time.perf_counter()
        for e in reversed(eventos):
            m.procesar(e)
        hora = "2026-12-16T23:59"  # después de todos los eventos
        informe = m.informe(hora)
        self.assertLess(time.perf_counter() - t, 10)  # antes: ~140 s
        esperado = reproducir(eventos, hora).informe(hora)
        for campo in ("cola", "alertas", "rechazos"):
            self.assertEqual(informe[campo], esperado[campo], campo)

    def test_tardio_rechazado_informa_motivo_sin_reconstruir(self):
        m = reproducir(BASE, CORTE)
        self.assertFalse(m.procesar(ev("T1", "PAC-T", "alta", "06:00")))
        self.assertEqual(m.ultimo_motivo, "alta no permitido: paciente sin llegada")
        self.assertTrue(m.procesar(ev("T2", "PAC-T", "llegada", "05:00")))
        self.assertIn("PAC-T", m.pacientes)


class Reloj(unittest.TestCase):
    def test_saturacion_se_ve_al_consultar_aunque_no_lleguen_eventos(self):
        m = Motor()
        for i in range(5):
            m.procesar(ev(f"L{i}", f"P{i}", "llegada", "08:00"))
            m.procesar(ev(f"T{i}", f"P{i}", "triage", "08:00", categoria=4))
        self.assertFalse([a for a in m.alertas if a["tipo"] == "saturacion"])
        # Sin eventos nuevos: a las 12:01 los cinco C4 escalan a C3 (espera > 240 min)
        alertas = [a for a in m.informe("2026-12-16T12:01")["alertas"] if a["tipo"] == "saturacion"]
        self.assertEqual(alertas, [{"tipo": "saturacion", "fecha_hora": "2026-12-16T12:01"}])
        self.assertFalse([a for a in m.alertas if a["tipo"] == "saturacion"])  # consultar no graba

    def test_salto_de_mas_de_24_horas_se_rechaza(self):
        m = reproducir(BASE, CORTE)
        self.assertFalse(m.procesar(dict(ev("F1", "PAC-F", "llegada", "00:00"), fecha_hora="9999-01-01T00:00")))
        self.assertIn("24 h", m.ultimo_motivo)
        self.assertTrue(m.procesar(dict(ev("F2", "PAC-F", "llegada", "00:00"), fecha_hora="2026-12-17T08:00")))


class Cierres(unittest.TestCase):
    """Los tres límites que quedaban: box huérfano, alerta des-emitida y estado en memoria."""

    def simulador(self):
        srv = simulador.crear_servidor(puerto=0, semilla=3, rapido=True)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        return f"http://127.0.0.1:{srv.server_port}"

    def estado(self, url):
        with urlopen(url + "/estado", timeout=5) as r:
            return json.load(r)

    def test_simulador_libera_sin_reutilizar_numeracion(self):
        url = self.simulador()
        c = Conector(url)
        box = c.asignar("PAC-1")
        self.assertTrue(c.liberar("PAC-1"))
        self.assertEqual(self.estado(url), [])
        self.assertTrue(c.liberar("PAC-1"))  # idempotente
        self.assertNotEqual(c.asignar("PAC-2"), box)

    def carrera(self, url):
        """El paciente recibe atención por otra vía mientras se espera a camas."""
        turno = Turno(en_espera(2), Conector(url))
        original = turno.conector.asignar

        def asignar(pid):
            box = original(pid)
            turno.motor.procesar(ev("X1", pid, "inicio_atencion", "10:30", box="BOX-80"))
            return box
        turno.conector.asignar = asignar
        return turno, turno.asignar_siguiente("2026-12-16T10:30")

    def test_box_no_usado_se_devuelve_a_camas(self):
        url = self.simulador()
        turno, r = self.carrera(url)
        self.assertEqual(r["estado"], "sin cambios")
        self.assertIn("devuelto al sistema de camas", r["motivo"])
        self.assertEqual(self.estado(url), [])
        self.assertEqual(turno.informe("2026-12-16T10:30")["camas"]["boxes_por_liberar"], [])

    def test_sin_liberar_en_camas_queda_registrado(self):
        camas = Servidor([])  # doble que no conoce /liberar
        self.addCleanup(camas.cerrar)
        turno, r = self.carrera(camas.url)
        self.assertIn("boxes_por_liberar", r["motivo"])
        pendientes = turno.informe("2026-12-16T10:30")["camas"]["boxes_por_liberar"]
        self.assertEqual([p["paciente_id"] for p in pendientes], ["PAC-0"])

    def test_alerta_de_saturacion_emitida_no_se_borra(self):
        m = en_espera(3, 3, 3, 3, 3)  # a las 10:00 hay 5 en C3: alerta
        self.assertEqual([a["fecha_hora"] for a in m.alertas if a["tipo"] == "saturacion"], ["2026-12-16T10:00"])
        m.procesar(ev("L9", "PAC-9", "llegada", "10:20"))
        # "T0z" se ordena entre T0 y T1: a la hora del triage T4 solo quedaban 4 en C3
        self.assertTrue(m.procesar(ev("T0z", "PAC-0", "inicio_atencion", "10:00", box="BOX-70")))
        saturacion = [a for a in m.alertas if a["tipo"] == "saturacion"]
        self.assertEqual(len(saturacion), 1)
        self.assertIn("nota", saturacion[0])  # sigue en el registro, marcada
        for i in range(5, 9):  # nuevo pico a las 10:30: dentro de la hora, no se repite
            m.procesar(ev(f"L{i}", f"PAC-{i}", "llegada", "10:30"))
            m.procesar(ev(f"T{i}", f"PAC-{i}", "triage", "10:30", categoria=3))
        self.assertEqual(len([a for a in m.alertas if a["tipo"] == "saturacion"]), 1)

    def test_diario_recupera_el_estado_tras_reiniciar(self):
        ruta = Path(tempfile.mkdtemp()) / "diario.jsonl"
        m = cargar_diario(reproducir(BASE, CORTE), ruta, CORTE)
        m.procesar(ev("D1", "PAC-D", "llegada", "12:01"))
        m.procesar(ev("D2", "PAC-D", "triage", "12:02", categoria=2))
        m.procesar(ev("D1", "PAC-D", "alta", "11:00"))  # impostor
        m.procesar([1])  # malformado
        pid = m.cola("2026-12-16T12:05")[0]["paciente_id"]
        self.assertTrue(m.iniciar(pid, "BOX-90", "2026-12-16T12:05"))
        antes = m.informe("2026-12-16T12:10")
        m.diario.close()
        with open(ruta, "a", encoding="utf-8") as f:
            f.write('\n{"event_id": "D9", "pacien')  # caída a mitad de escritura (cada entrada empieza con salto)
        r = cargar_diario(reproducir(BASE, CORTE), ruta, CORTE)
        self.addCleanup(r.diario.close)
        self.assertEqual(r.informe("2026-12-16T12:10")["cola"], antes["cola"])
        self.assertEqual(r.informe("2026-12-16T12:10")["rechazos"], antes["rechazos"])
        self.assertEqual(r.confirmados, m.confirmados)

    def test_diario_conserva_boxes_por_liberar(self):
        ruta = Path(tempfile.mkdtemp()) / "diario.jsonl"
        m = cargar_diario(reproducir(BASE, CORTE), ruta, CORTE)
        m.box_por_liberar("PAC-0", "BOX-77", CORTE)
        m.diario.close()
        r = cargar_diario(reproducir(BASE, CORTE), ruta, CORTE)
        self.addCleanup(r.diario.close)
        self.assertEqual(r.por_liberar, [{"paciente_id": "PAC-0", "box": "BOX-77", "fecha_hora": CORTE}])


class Ronda2(unittest.TestCase):
    """Segunda ronda: diario, reloj, caché de fechas y /liberar."""

    def ruta(self):
        return Path(tempfile.mkdtemp()) / "diario.jsonl"

    def abrir(self, ruta, motor=None, corte=CORTE):
        m = cargar_diario(motor or reproducir([], corte), ruta, corte)
        self.addCleanup(m.diario.close)
        return m

    def simulador(self):
        srv = simulador.crear_servidor(puerto=0, semilla=3, rapido=True)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        return f"http://127.0.0.1:{srv.server_port}"

    def test_registros_internos_no_se_inyectan_por_la_api(self):
        ruta = self.ruta()
        m = self.abrir(ruta)
        self.assertFalse(m.procesar({"_confirmado": "EV-X"}))
        self.assertFalse(m.procesar({"_por_liberar": {"box": "FALSO"}}))
        m.diario.close()
        r = self.abrir(ruta)
        self.assertEqual((r.confirmados, r.por_liberar), (set(), []))  # antes: {'EV-X'} y un box falso
        self.assertEqual(len(r.rechazos), 2)

    def test_alerta_emitida_sobrevive_al_reinicio(self):
        ruta = self.ruta()
        m = self.abrir(ruta)
        m.procesar(ev("L9", "PAC-9", "llegada", "10:20"))
        for i in range(5):  # llegan atrasados: no se aplican hasta que alguien lee
            m.procesar(ev(f"L{i}", f"PAC-{i}", "llegada", "10:00"))
            m.procesar(ev(f"T{i}", f"PAC-{i}", "triage", "10:00", categoria=3))
        m.informe("2026-12-16T10:30")  # el jefe de turno ve la alerta de las 10:00
        m.procesar(ev("T0z", "PAC-0", "inicio_atencion", "10:00", box="BOX-70"))  # atrasado: ya no la justifica
        antes = m.informe("2026-12-16T10:30")["alertas"]
        self.assertTrue(any("nota" in a for a in antes))
        m.diario.close()
        self.assertEqual(self.abrir(ruta).informe("2026-12-16T10:30")["alertas"], antes)  # antes: desaparecía

    def test_escritura_fallida_no_corrompe_el_diario(self):
        ruta = self.ruta()
        m = self.abrir(ruta)
        real = m.diario

        class DiscoLleno:  # la primera escritura queda a medias, como con el disco lleno
            fallar = True

            def write(self, datos):
                if DiscoLleno.fallar:
                    DiscoLleno.fallar = False
                    real.write(datos[:len(datos) // 2])
                    real.flush()
                    raise OSError(28, "No space left on device")
                return real.write(datos)

            def __getattr__(self, nombre):
                return getattr(real, nombre)
        m.diario = DiscoLleno()
        with self.assertRaises(OSError):
            m.procesar(ev("D1", "PAC-D", "llegada", "12:01"))
        self.assertNotIn("PAC-D", m.pacientes)  # sin anotar no cambia el estado
        self.assertTrue(m.procesar(ev("D2", "PAC-E", "llegada", "12:02")))
        real.close()
        r = self.abrir(ruta)
        self.assertEqual(sorted(r.pacientes), ["PAC-E"])  # antes: se perdía PAC-E (línea pegada a la rota)

    def test_dos_procesos_no_comparten_diario(self):
        ruta = self.ruta()
        self.abrir(ruta)
        with self.assertRaises(OSError):
            self.abrir(ruta)

    def test_diario_de_otro_corte_se_rechaza(self):
        ruta = self.ruta()
        self.abrir(ruta).diario.close()
        with self.assertRaises(ValueError):
            self.abrir(ruta, corte="2026-12-16T10:00")

    def test_fechas_gigantes_no_llenan_la_cache(self):
        larga = "2026-12-16T10:00:00." + "1" * 60000
        self.assertIn("fecha_hora", validar(ev("G", "PAC-G", "llegada", "10:00") | {"fecha_hora": larga}))
        with self.assertRaises(ValueError):
            fecha(larga)

    def test_eventos_rechazados_no_adelantan_el_reloj(self):
        m, t = reproducir(BASE, CORTE), datetime(2026, 12, 16, 12)
        for i in range(10):  # altas imposibles, cada una 23 h después de la anterior
            t += timedelta(hours=23)
            self.assertFalse(m.procesar(dict(ev(f"R{i}", f"NO{i}", "alta", "00:00"), fecha_hora=t.isoformat())))
        self.assertFalse(m.procesar(dict(ev("OK", "PAC-X", "llegada", "00:00"), fecha_hora=t.isoformat())))
        self.assertIn("24 h", m.ultimo_motivo)
        self.assertEqual(m.hora_actual(), CORTE)
        self.assertFalse(reproducir([], CORTE).procesar(dict(ev("F", "P", "llegada", "00:00"), fecha_hora="9999-01-01T00:00")))

    def test_metricas_tras_tardio_contradictorio(self):
        m = en_espera(3)
        m.iniciar("PAC-0", "BOX-9", "2026-12-16T11:00")
        self.assertFalse(m.procesar(ev("X", "PAC-0", "inicio_atencion", "10:30", box="BOX-2")))
        self.assertEqual(m.metricas["eventos_procesados"], len(m.eventos))

    def test_siguiente_con_hora_fuera_de_rango_no_llama_a_camas(self):
        camas = Servidor([])
        self.addCleanup(camas.cerrar)
        turno = Turno(reproducir(BASE, CORTE), Conector(camas.url, timeout=0.5))
        with self.assertRaises(ValueError):
            turno.asignar_siguiente("9999-01-01T00:00")
        self.assertEqual(camas.claves, [])  # antes: pedía box y luego lo devolvía

    def test_no_libera_el_box_que_el_paciente_si_usa(self):
        url = self.simulador()
        turno = Turno(en_espera(2), Conector(url))
        original = turno.conector.asignar

        def asignar(pid):  # el jefe registra a mano el mismo box que entregó camas
            box = original(pid)
            turno.motor.procesar(ev("X1", pid, "inicio_atencion", "10:30", box=box))
            return box
        turno.conector.asignar = asignar
        r = turno.asignar_siguiente("2026-12-16T10:30")
        self.assertEqual(r["estado"], "sin cambios")
        with urlopen(url + "/estado", timeout=5) as respuesta:
            self.assertEqual(len(json.load(respuesta)), 1)  # antes: lo liberaba y camas lo creía libre

    def test_liberar_exige_su_clave_y_no_reasigna(self):
        url = self.simulador()
        c = Conector(url)
        box = c.asignar("PAC-L")
        ajena = Request(url + "/liberar", data=json.dumps({"paciente_id": "PAC-L", "clave": "otra"}).encode(), method="POST")
        with urlopen(ajena, timeout=5) as r:
            self.assertEqual(json.load(r), {"liberado": None})  # antes: liberaba con cualquier clave
        self.assertTrue(c.liberar("PAC-L"))
        self.assertIsNone(c.asignar("PAC-L"))  # un asignar atrasado no crea un box nuevo
        with urlopen(url + "/estado", timeout=5) as r:
            self.assertEqual(json.load(r), [])
        self.assertIsNotNone(box)

    def test_liberar_respeta_el_circuito_abierto(self):
        camas = Servidor([])
        self.addCleanup(camas.cerrar)
        c = Conector(camas.url)
        c.abierto_hasta = time.monotonic() + 60
        self.assertFalse(c.liberar("PAC-1"))
        self.assertEqual(camas.claves, [])

    def test_diario_sobrevive_a_matar_el_proceso(self):
        ruta = self.ruta()

        def levantar():
            with socket.socket() as s:
                s.bind(("127.0.0.1", 0))
                puerto = s.getsockname()[1]
            proc = subprocess.Popen([sys.executable, "urgencia.py", "--servir", str(puerto), "--diario", str(ruta)],
                                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            self.addCleanup(proc.kill)
            url = f"http://127.0.0.1:{puerto}"
            for _ in range(100):
                try:
                    with urlopen(url + "/informe?corte=2026-12-16T12:10", timeout=1) as r:
                        return proc, url, json.load(r)
                except OSError:
                    time.sleep(0.1)
            self.fail("la API no levantó")

        proc, url, _ = levantar()
        for e in (ev("K1", "PAC-K", "llegada", "12:01"), ev("K2", "PAC-K", "triage", "12:02", categoria=1),
                  ev("K3", "PAC-404", "alta", "12:03")):  # K3 se rechaza (409): también debe sobrevivir
            try:
                urlopen(Request(url + "/eventos", data=json.dumps(e).encode(), method="POST"), timeout=5).close()
            except HTTPError as error:
                self.assertEqual((e["event_id"], error.code), ("K3", 409))
        with urlopen(url + "/informe?corte=2026-12-16T12:10", timeout=5) as r:
            antes = json.load(r)
        proc.kill()  # TerminateProcess en Windows, SIGKILL en POSIX: sin cierre ordenado
        proc.wait()
        _, _, despues = levantar()
        for campo in ("cola", "alertas", "rechazos", "historial"):
            self.assertEqual(despues[campo], antes[campo], campo)
        self.assertEqual(despues["cola"][0]["paciente_id"], "PAC-K")

    def test_token_no_ascii_se_rechaza_al_iniciar(self):
        r = subprocess.run([sys.executable, "urgencia.py", "--servir", "0"], capture_output=True, text=True,
                           timeout=10, env={**os.environ, "URGENCIA_TOKEN": "ñandú"})
        self.assertEqual(r.returncode, 2)
        self.assertNotIn("Traceback", r.stderr)


class Camas(unittest.TestCase):
    """Sistema de camas hostil: gotea bytes, responde gigante o con box sucio."""

    def servidor(self, responder):
        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                datos = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                try:
                    responder(self, datos)
                except OSError:
                    pass
        s = ThreadingHTTPServer(("127.0.0.1", 0), H)
        s.daemon_threads = True
        threading.Thread(target=s.serve_forever, daemon=True).start()
        self.addCleanup(s.server_close)
        self.addCleanup(s.shutdown)
        return f"http://127.0.0.1:{s.server_port}"

    def test_servidor_que_gotea_no_burla_el_timeout(self):
        def gotear(h, datos):
            h.wfile.write(b"HTTP/1.1 200 OK\r\n")
            for _ in range(30):
                time.sleep(0.1)
                h.wfile.write(b"X-A: b\r\n")
        url = self.servidor(gotear)
        antes = {h for h in threading.enumerate() if h.name.endswith("(pedir)")}
        c, t = Conector(url, timeout=0.3), time.monotonic()
        self.assertIsNone(c.asignar("PAC-1"))
        self.assertLess(time.monotonic() - t, 2)  # 3 intentos x 0,3 s; antes ~9 s
        time.sleep(0.2)  # al vencer el plazo se corta el socket: los hilos de intento ya terminaron
        vivos = {h for h in threading.enumerate() if h.name.endswith("(pedir)")} - antes
        self.assertEqual(vivos, set())

    def test_respuesta_gigante_se_descarta(self):
        def gigante(h, datos):
            cuerpo = b" " * 2_000_000 + json.dumps({"paciente_id": datos["paciente_id"], "box": "BOX-1"}).encode()
            h.send_response(200)
            h.send_header("Content-Length", str(len(cuerpo)))
            h.end_headers()
            h.wfile.write(cuerpo)
        self.assertIsNone(Conector(self.servidor(gigante), timeout=1).asignar("PAC-1"))

    def test_box_con_espacios_se_normaliza(self):
        def sucio(h, datos):
            cuerpo = json.dumps({"paciente_id": datos["paciente_id"], "box": " BOX-1 "}).encode()
            h.send_response(200)
            h.send_header("Content-Length", str(len(cuerpo)))
            h.end_headers()
            h.wfile.write(cuerpo)
        self.assertEqual(Conector(self.servidor(sucio), timeout=1).asignar("PAC-1"), "BOX-1")

    def test_conflicto_de_box_no_bloquea_la_cola(self):
        camas = Servidor([])  # entrega BOX-1, BOX-2... por clave
        self.addCleanup(camas.cerrar)
        m = en_espera(2, 3, 3)
        m.iniciar("PAC-2", "BOX-1", "2026-12-16T10:01")  # BOX-1 ocupado por PAC-2
        turno, ahora = Turno(m, Conector(camas.url, timeout=0.5)), "2026-12-16T10:30"
        self.assertEqual(turno.asignar_siguiente(ahora)["motivo"], "conflicto de box")  # PAC-0 recibe BOX-1
        self.assertEqual(turno.asignar_siguiente(ahora),
                         {"paciente_id": "PAC-1", "estado": "en atención", "box": "BOX-2"})  # antes: PAC-0 otra vez
        m.procesar(ev("A2", "PAC-2", "alta", "10:40"))  # se libera BOX-1: PAC-0 vuelve a ser elegible
        self.assertEqual(turno.asignar_siguiente("2026-12-16T10:41")["paciente_id"], "PAC-0")


    def test_rafaga_de_despachos_y_eventos_concurrentes_sin_doble_box(self):
        camas = Servidor([])
        self.addCleanup(camas.cerrar)
        turno, ahora = Turno(en_espera(3, 3, 3, 3), Conector(camas.url, timeout=0.5)), "2026-12-16T10:30"

        def evento(i):
            with turno.lock:
                turno.motor.procesar(ev(f"LX{i}", f"PAC-X{i}", "llegada", "10:20"))
        hilos = [threading.Thread(target=turno.asignar_siguiente, args=(ahora,)) for _ in range(4)]
        hilos += [threading.Thread(target=evento, args=(i,)) for i in range(4)]
        for h in hilos:
            h.start()
        for h in hilos:
            h.join()
        boxes = [p["box"] for p in turno.motor.pacientes.values() if p["estado"] == "atencion"]
        self.assertEqual(sorted(boxes), ["BOX-1", "BOX-2", "BOX-3", "BOX-4"])
        self.assertEqual(len(camas.asignaciones), 4)
        self.assertEqual(len(turno.motor.pacientes), 8)


class Cli(unittest.TestCase):
    def cli(self, *args):
        return subprocess.run([sys.executable, "urgencia.py", *args], capture_output=True, text=True, timeout=30)

    def test_errores_de_uso_sin_traceback(self):
        for args in (["--eventos", "no-existe.jsonl"], ["--corte", "ayer"], ["--corte", "2026-12-16T12:00+03:00"]):
            r = self.cli(*args)
            self.assertEqual(r.returncode, 2, args)
            self.assertNotIn("Traceback", r.stderr)

    def test_linea_no_json_en_el_archivo_se_rechaza(self):
        with tempfile.NamedTemporaryFile("w", suffix=".jsonl", delete=False, encoding="utf-8") as f:
            f.write('{"event_id": "a"\n' + json.dumps(BASE[0]) + "\n")
        r = self.cli("--eventos", f.name)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(json.loads(r.stdout)["metricas"]["rechazados"], 1)


class Api(unittest.TestCase):
    def setUp(self):
        camas = Servidor([])
        self.addCleanup(camas.cerrar)
        self.turno = Turno(reproducir(BASE, CORTE), Conector(camas.url, timeout=0.5))
        self.api = crear_api(self.turno, 0, CORTE)
        threading.Thread(target=self.api.serve_forever, daemon=True).start()
        self.addCleanup(self.api.server_close)
        self.addCleanup(self.api.shutdown)
        self.url = f"http://127.0.0.1:{self.api.server_port}"

    def pedir(self, ruta, cuerpo=None):
        req = Request(self.url + ruta, data=cuerpo, method="POST" if cuerpo is not None else "GET")
        try:
            with urlopen(req, timeout=5) as r:
                return r.status, json.load(r)
        except HTTPError as e:
            return e.code, json.load(e)

    def test_entradas_invalidas_responden_4xx_y_el_servicio_sigue(self):
        self.assertEqual(self.pedir("/informe?corte=ayer")[0], 400)
        self.assertEqual(self.pedir("/informe?corte=2026-12-16T12:00%2B03:00")[0], 400)
        self.assertEqual(self.pedir("/siguiente?ahora=nunca", b"")[0], 400)
        self.assertEqual(self.pedir("/eventos", b"no-json")[0], 400)
        self.assertEqual(self.pedir("/eventos", b"[1]")[0], 400)
        self.assertEqual(self.pedir("/eventos", b"x" * 70000)[0], 413)
        codigo, datos = self.pedir("/eventos", json.dumps({"event_id": "Z", "paciente_id": "PAC-999",
                                                           "tipo": "alta", "fecha_hora": CORTE}).encode())
        self.assertEqual((codigo, datos["motivo"]), (409, "alta no permitido: paciente sin llegada"))
        codigo, informe = self.pedir("/informe")
        self.assertEqual((codigo, len(informe["cola"])), (200, 25))

    def test_siguiente_usa_la_hora_del_ultimo_evento(self):
        llegada = {"event_id": "N1", "paciente_id": "PAC-N", "tipo": "llegada", "fecha_hora": "2026-12-16T13:00"}
        self.assertEqual(self.pedir("/eventos", json.dumps(llegada).encode())[0], 200)
        codigo, r = self.pedir("/siguiente", b"")
        # El doble de camas entrega BOX-1, ocupado en los datos históricos: el motor no lo reasigna.
        self.assertEqual((codigo, r["estado"], r["motivo"]), (200, "pendiente de box", "conflicto de box"))
        hist = self.pedir("/informe")[1]["historial"]
        self.assertEqual(hist[-1]["fecha_hora"], "2026-12-16T13:00")

    def test_json_hostil_responde_400(self):
        nan = b'{"event_id": "N", "paciente_id": "PAC-N", "tipo": "llegada", "fecha_hora": "2026-12-16T12:00", "x": NaN}'
        self.assertEqual(self.pedir("/eventos", nan)[0], 400)
        self.assertEqual(self.pedir("/eventos", b"[" * 50000)[0], 400)  # antes: conexión cortada (RecursionError)
        with urlopen(self.url + "/informe", timeout=5) as r:
            json.loads(r.read(), parse_constant=self.fail)  # JSON estricto

    def test_informe_no_espera_a_camas_lentas(self):
        camas = Servidor(["lento"] * 3)
        self.addCleanup(camas.cerrar)
        self.turno.conector = Conector(camas.url, timeout=0.4)
        hilo = threading.Thread(target=self.pedir, args=("/siguiente", b""))
        hilo.start()
        time.sleep(0.2)
        t = time.monotonic()
        self.assertEqual(self.pedir("/informe")[0], 200)
        self.assertLess(time.monotonic() - t, 0.5)  # antes: esperaba ~1,2 s el lock de /siguiente
        hilo.join()


class ApiSegura(unittest.TestCase):
    def setUp(self):
        camas = Servidor([])
        self.addCleanup(camas.cerrar)
        self.turno = Turno(reproducir(BASE, CORTE), Conector(camas.url, timeout=0.5))
        self.api = crear_api(self.turno, 0, CORTE, token="secreto")
        threading.Thread(target=self.api.serve_forever, daemon=True).start()
        self.addCleanup(self.api.server_close)
        self.addCleanup(self.api.shutdown)
        self.url = f"http://127.0.0.1:{self.api.server_port}"
        self.cabecera = {"Authorization": "Bearer secreto"}

    def pedir(self, ruta, cuerpo=None, cabeceras=None):
        req = Request(self.url + ruta, data=cuerpo, method="POST" if cuerpo is not None else "GET",
                      headers=self.cabecera if cabeceras is None else cabeceras)
        try:
            with urlopen(req, timeout=5) as r:
                return r.status, json.load(r)
        except HTTPError as e:
            return e.code, json.load(e)

    def test_sin_token_o_token_errado_es_401(self):
        self.assertEqual(self.pedir("/informe", cabeceras={})[0], 401)
        self.assertEqual(self.pedir("/informe", cabeceras={"Authorization": "Bearer otro"})[0], 401)
        self.assertEqual(self.pedir("/eventos", b"{}", cabeceras={})[0], 401)
        self.assertEqual(self.pedir("/informe")[0], 200)

    def test_panel_sin_token_pero_sin_datos(self):
        with urlopen(self.url + "/", timeout=5) as r:  # la página es pública; los datos piden token
            self.assertIn("text/html", r.headers["Content-Type"])
            self.assertIn(b"/informe", r.read())
        codigo, informe = self.pedir("/informe")
        self.assertEqual((codigo, informe["hora"], informe["objetivos"]["3"]), (200, CORTE, 60))

    def test_head_y_cabeceras_del_panel(self):
        with urlopen(Request(self.url + "/", method="HEAD"), timeout=5) as r:  # antes: 501
            self.assertEqual((r.status, r.read()), (200, b""))
            self.assertEqual(r.headers["X-Frame-Options"], "DENY")
            self.assertIn("no-transform", r.headers["Cache-Control"])
        with self.assertRaises(HTTPError) as ctx:
            urlopen(Request(self.url + "/informe", method="HEAD"), timeout=5)
        self.assertEqual(ctx.exception.code, 404)

    def test_eventos_avisa_duplicado(self):  # el panel muestra CA3: el reenvío se acepta sin efecto
        cuerpo = json.dumps(ev("D1", "PAC-D", "llegada", "12:00")).encode()
        self.assertEqual(self.pedir("/eventos", cuerpo), (200, {"aceptado": True, "duplicado": False}))
        self.assertEqual(self.pedir("/eventos", cuerpo), (200, {"aceptado": True, "duplicado": True}))
        self.assertEqual(self.pedir("/informe")[1]["metricas"]["duplicados_ignorados"], 6)

    def test_tope_de_eventos_responde_507(self):
        with mock.patch.object(urgencia, "MAX_EVENTOS", len(self.turno.motor.eventos)):
            codigo, _ = self.pedir("/eventos", json.dumps(ev("M1", "PAC-M", "llegada", "12:00")).encode())
        self.assertEqual(codigo, 507)

    def test_401_llega_siempre_aunque_traiga_cuerpo(self):
        for _ in range(60):  # sin leer el cuerpo se perdía ~1 de cada 200 respuestas 401 (RST)
            self.assertEqual(self.pedir("/eventos", b"x" * 60000, cabeceras={})[0], 401)

    def test_413_llega_siempre(self):
        # Sin leer el cuerpo, Windows corta con RST y ~2,5 % de los clientes pierde la respuesta.
        for _ in range(60):
            self.assertEqual(self.pedir("/eventos", b"x" * 70000)[0], 413)


class Slowloris(unittest.TestCase):
    """Un cliente que abre la conexión y no envía nada no retiene el hilo para siempre."""

    def comprobar(self, servidor):
        threading.Thread(target=servidor.serve_forever, daemon=True).start()
        self.addCleanup(servidor.server_close)
        self.addCleanup(servidor.shutdown)
        with socket.create_connection(servidor.server_address[:2]) as s:
            s.settimeout(5)
            self.assertEqual(s.recv(10), b"")  # el servidor cerró; antes: TimeoutError

    @mock.patch("urgencia.TIMEOUT_CLIENTE", 0.3)
    def test_api(self):
        self.comprobar(crear_api(Turno(Motor(), Conector("http://127.0.0.1:9")), 0, CORTE))

    @mock.patch("simulador.TIMEOUT_CLIENTE", 0.3)
    def test_simulador(self):
        self.comprobar(simulador.crear_servidor(puerto=0))


class Metricas(unittest.TestCase):
    def test_tiempos_excedidos_acumulados_incluye_a_los_ya_atendidos(self):
        m = Motor()
        for e in (ev("A1", "PAC-A", "llegada", "08:00"), ev("A2", "PAC-A", "triage", "08:00", categoria=2),
                  ev("B1", "PAC-B", "llegada", "08:00"), ev("B2", "PAC-B", "triage", "08:00", categoria=4),
                  ev("A3", "PAC-A", "inicio_atencion", "08:30", box="BOX-1")):  # PAC-A excedió (C2: 10 min) y ya entró
            self.assertTrue(m.procesar(e))
        metricas = m.informe("2026-12-16T08:31")["metricas"]
        self.assertEqual((metricas["tiempos_excedidos"], metricas["tiempos_excedidos_acumulados"]), (0, 1))
        metricas = m.informe("2026-12-16T10:01")["metricas"]  # PAC-B (C4: 120 min) excede ahora
        self.assertEqual((metricas["tiempos_excedidos"], metricas["tiempos_excedidos_acumulados"]), (1, 2))


if __name__ == "__main__":
    unittest.main()


class Ronda3(unittest.TestCase):
    """Cierre de los cuatro pendientes: diario acotado, reloj, carrera sin /liberar y hora exacta."""

    def test_evento_gigante_no_infla_el_diario(self):
        ruta = Path(tempfile.mkdtemp()) / "diario.jsonl"
        m = cargar_diario(reproducir(BASE, CORTE), ruta, CORTE)
        self.addCleanup(m.diario.close)
        tam = ruta.stat().st_size
        self.assertFalse(m.procesar(ev("G1", "PAC-G", "llegada", "12:01", nota="x" * 60000)))
        self.assertFalse(m.procesar(dict(ev("G2", "PAC-G", "llegada", "12:01"), **{f"c{i}": i for i in range(20)})))
        self.assertLess(ruta.stat().st_size - tam, 400)  # solo el veredicto, no el cuerpo
        self.assertIn("200 caracteres", m.rechazos[-2]["motivo"])
        self.assertIn("campos", m.rechazos[-1]["motivo"])

    def test_descartados_se_recuperan_del_diario(self):
        ruta = Path(tempfile.mkdtemp()) / "diario.jsonl"
        m = cargar_diario(reproducir(BASE, CORTE), ruta, CORTE)
        m.procesar(ev("G1", "PAC-G", "llegada", "12:01", nota="x" * 300))
        antes = m.informe(CORTE)["rechazos"]
        m.diario.close()
        r = cargar_diario(reproducir(BASE, CORTE), ruta, CORTE)
        self.addCleanup(r.diario.close)
        self.assertEqual(r.informe(CORTE)["rechazos"], antes)

    def test_reloj_graba_saturacion_sin_eventos_y_va_al_diario(self):
        ruta = Path(tempfile.mkdtemp()) / "diario.jsonl"
        m = cargar_diario(reproducir([], "2026-12-16T08:00"), ruta, "2026-12-16T08:00")
        for i in range(5):
            m.procesar(ev(f"L{i}", f"P{i}", "llegada", "08:00"))
            m.procesar(ev(f"T{i}", f"P{i}", "triage", "08:00", categoria=4))
        self.assertTrue(m.reloj("2026-12-16T12:01"))  # los cinco C4 escalan a C3 con el tiempo
        self.assertTrue(m.reloj("2026-12-16T12:01"))  # el mismo tic dos veces no duplica
        sat = [a for a in m.alertas if a["tipo"] == "saturacion"]
        self.assertEqual(sat, [{"tipo": "saturacion", "fecha_hora": "2026-12-16T12:01"}])
        self.assertTrue(any(h.get("tipo") == "escalamiento" for h in m.historial))
        m.diario.close()
        r = cargar_diario(reproducir([], "2026-12-16T08:00"), ruta, "2026-12-16T08:00")
        self.addCleanup(r.diario.close)
        self.assertEqual(r.alertas, m.alertas)

    def test_tipo_reloj_externo_se_rechaza(self):
        m = en_espera(3)
        self.assertFalse(m.procesar(ev("R1", "PAC-X", "reloj", "12:00")))
        self.assertIn("reservado", m.ultimo_motivo)

    def test_reloj_respeta_el_tope_de_24_horas(self):
        m = en_espera(3)
        self.assertFalse(m.reloj("9999-01-01T00:00"))

    def test_hora_exacta_tras_atrasados(self):
        m = en_espera(3)
        m.procesar(ev("L9", "PAC-9", "llegada", "11:00"))
        m.procesar(ev("A0", "PAC-0", "alta", "10:30"))  # atrasado y rechazado: no mueve el reloj
        self.assertEqual(m.hora_actual(exacta=True), "2026-12-16T11:00")


class CarreraApi(unittest.TestCase):
    """Vía API, un evento del paciente cuyo box se está pidiendo espera: nunca queda box huérfano."""

    def test_evento_del_paciente_espera_al_pedido_de_box(self):
        camas = Servidor([])
        self.addCleanup(camas.cerrar)
        turno = Turno(en_espera(2), Conector(camas.url))
        original = turno.conector.asignar

        def lento(pid):
            time.sleep(0.6)
            return original(pid)
        turno.conector.asignar = lento
        api = crear_api(turno, 0, "2026-12-16T10:00")
        threading.Thread(target=api.serve_forever, daemon=True).start()
        self.addCleanup(api.server_close)
        self.addCleanup(api.shutdown)
        url = f"http://127.0.0.1:{api.server_port}"

        def post(ruta, datos=b""):
            try:
                with urlopen(Request(url + ruta, data=datos, method="POST"), timeout=20) as r:
                    return r.status, json.load(r)
            except HTTPError as e:
                return e.code, json.load(e)
        resultado = {}
        hilo = threading.Thread(target=lambda: resultado.update(s=post("/siguiente?ahora=2026-12-16T10:30")))
        hilo.start()
        time.sleep(0.2)  # el pedido a camas está en curso
        t = time.monotonic()
        otro = post("/eventos", json.dumps(ev("L5", "PAC-5", "llegada", "10:31")).encode())
        self.assertLess(time.monotonic() - t, 0.3)  # otro paciente: no espera
        mismo = post("/eventos", json.dumps(ev("X1", "PAC-0", "inicio_atencion", "10:31", box="BOX-80")).encode())
        hilo.join()
        self.assertEqual(otro[0], 200)
        self.assertEqual(resultado["s"][1]["estado"], "en atención")  # el despacho ganó limpio
        self.assertEqual(mismo[0], 409)  # el evento llegó después: ya estaba en atención
        self.assertEqual(turno.motor.por_liberar, [])


class Ronda4(unittest.TestCase):
    """Tercera ronda de ataque: tics suplantados, métricas, tamaño real del diario y /reloj sin tope."""

    def test_tic_no_se_puede_suplantar(self):
        m = Motor()
        for i in range(5):
            m.procesar(ev(f"L{i}", f"P{i}", "llegada", "08:00"))
            m.procesar(ev(f"T{i}", f"P{i}", "triage", "08:00", categoria=4))
        self.assertFalse(m.procesar(ev("reloj-2026-12-16T12:01", "PX", "llegada", "08:01")))  # antes: aceptado
        self.assertIn("reservado", m.ultimo_motivo)
        self.assertTrue(m.reloj("2026-12-16T12:01"))
        self.assertEqual([a["fecha_hora"] for a in m.alertas if a["tipo"] == "saturacion"], ["2026-12-16T12:01"])

    def test_tics_no_cuentan_como_eventos_procesados(self):
        m = reproducir([], "2026-12-16T10:00")
        m.procesar(ev("A", "PAC-A", "llegada", "10:00"))
        for k in range(5):
            m.reloj(f"2026-12-16T10:0{k + 1}")
        m.procesar(ev("B", "PAC-B", "llegada", "09:00"))  # atrasado: fuerza la reconstrucción
        self.assertEqual(m.metricas["eventos_procesados"], 2)  # antes: 7

    def test_evento_valido_pesa_como_maximo_1_kb(self):
        base = ev("E", "PAC-E", "llegada", "10:00")
        enteros = dict(base, **{f"n{i}": int("9" * 4000) for i in range(10)})  # antes: 40 KB aceptados
        emoji = dict(base, **{f"c{i}": "😀" * 200 for i in range(10)})  # antes: 8 KB aceptados
        self.assertIn("1024 bytes", validar(enteros))
        self.assertIn("1024 bytes", validar(emoji))
        self.assertTrue(all(validar(e) is None for e in BASE))  # el dataset sigue siendo válido

    def test_descartado_no_guarda_textos_gigantes(self):
        m = Motor()
        m.procesar({"event_id": "X" * 60000, "paciente_id": [1]})
        m.procesar(dict(ev("Y", "PAC-Y", "llegada", "10:00"), **{"k" * 60000: [1]}))
        for r in m.rechazos:
            self.assertLessEqual(len(r["event_id"] or "") + len(r["motivo"]), 400)  # antes: 60 000 cada uno

    def test_cada_linea_del_diario_esta_acotada(self):
        ruta = Path(tempfile.mkdtemp()) / "diario.jsonl"
        m = cargar_diario(reproducir(BASE, CORTE), ruta, CORTE)
        grande = dict(ev("G" * 200, "P" * 200, "alta", "12:00"), **{f"{k:02d}".ljust(200, "😀"): "😀" * 200 for k in range(12)})
        m.procesar(grande)
        m.procesar({"event_id": "X" * 60000, "paciente_id": [1]})
        m.reloj("2026-12-16T12:05")
        m.diario.close()  # en Windows el bloqueo impide leerlo abierto
        lineas = ruta.read_bytes().split(b"\n")
        self.assertLessEqual(max(map(len, lineas)), 1100)  # antes: 19 751 y 60 000 bytes

    def test_reloj_respeta_el_tope_de_eventos(self):
        turno = Turno(reproducir(BASE, CORTE), Conector("http://127.0.0.1:9"))
        api = crear_api(turno, 0, CORTE)
        threading.Thread(target=api.serve_forever, daemon=True).start()
        self.addCleanup(api.server_close)
        self.addCleanup(api.shutdown)
        with mock.patch.object(urgencia, "MAX_EVENTOS", len(turno.motor.eventos)):
            try:
                urlopen(Request(f"http://127.0.0.1:{api.server_port}/reloj?ahora=2026-12-16T12:05", data=b"", method="POST"), timeout=5)
                codigo = 200
            except HTTPError as e:
                codigo = e.code
        self.assertEqual(codigo, 507)  # antes: 200 y el diario seguía creciendo


class Panel(unittest.TestCase):
    def test_valores_largos_no_rompen_la_grilla(self):
        """paciente_id/event_id/box los escribe cualquiera: un id de 200 caracteres sin espacios debe
        poder cortarse. Sin overflow-wrap, un solo evento desbordaba la grilla y rompía el panel."""
        panel = Path(__file__).with_name("panel.html").read_text(encoding="utf-8")
        self.assertIn("overflow-wrap:anywhere", panel)

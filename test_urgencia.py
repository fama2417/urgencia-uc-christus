import json
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from urllib.request import urlopen

from conector import Conector
from motor import reproducir
from simulador import crear_servidor
from test_conector import Servidor
from urgencia import Turno

CORTE = "2026-12-16T11:05"


def preparar(url, categorias=(4, 2)):
    eventos = []
    for i, categoria in enumerate(categorias):
        datos = {"paciente_id": f"PAC-{i}", "fecha_hora": "2026-12-16T11:00"}
        eventos.append(dict(datos, event_id=f"L{i}", tipo="llegada"))
        eventos.append(dict(datos, event_id=f"T{i}", tipo="triage",
                            categoria=categoria, fecha_hora="2026-12-16T11:01"))
    return Turno(reproducir(eventos, CORTE), Conector(url, timeout=0.1))


class Integracion(unittest.TestCase):
    def servidor(self, pasos):
        servidor = Servidor(pasos)
        self.addCleanup(servidor.cerrar)
        return servidor

    def test_ca5_prioridad_y_asignacion_unica(self):
        s = self.servidor([503, 503, "ok"])
        turno = preparar(s.url)
        self.assertEqual(turno.asignar_siguiente(CORTE),
                         {"paciente_id": "PAC-1", "box": "BOX-1", "estado": "en atención"})
        informe = turno.informe(CORTE)
        self.assertEqual([p["paciente_id"] for p in informe["cola"]], ["PAC-0"])
        self.assertEqual(informe["camas"], {"intentos": 3, "reintentos": 2,
                                            "circuito_abierto": False, "llamadas_evitadas": 0,
                                            "boxes_por_liberar": []})
        self.assertEqual(len(s.asignaciones), 1)
        self.assertEqual(len(set(s.claves)), 1)

    def test_ca6_tres_timeouts_y_recuperacion(self):
        s = self.servidor(["lento"] * 3)
        turno = preparar(s.url)
        self.assertEqual(turno.asignar_siguiente(CORTE)["estado"], "pendiente de box")
        informe = turno.informe(CORTE)
        self.assertEqual(informe["camas"]["reintentos"], 2)
        self.assertTrue(informe["alertas"])
        self.assertTrue(informe["cola"][0]["pendiente_box"])
        self.assertEqual(len(informe["cola"]), 2)
        self.assertEqual(turno.asignar_siguiente(CORTE)["paciente_id"], "PAC-1")
        self.assertEqual(len(turno.motor.cola(CORTE)), 1)
        self.assertEqual(len(set(s.claves)), 1)

    def test_camas_caidas_circuito_abierto_no_pierde_pacientes(self):
        s = self.servidor([503] * 3)
        turno = preparar(s.url)
        turno.conector.umbral = 1
        self.assertEqual(turno.asignar_siguiente(CORTE)["motivo"],
                         "intentos agotados; se abre el circuito")
        llamadas = len(s.claves)
        r = turno.asignar_siguiente(CORTE)
        self.assertEqual((r["estado"], r["motivo"]), ("pendiente de box", "sistema de camas caído (circuito abierto)"))
        self.assertEqual(len(s.claves), llamadas)  # no esperó otros 9 s
        informe = turno.informe(CORTE)
        self.assertEqual(len(informe["cola"]), 2)
        self.assertTrue(informe["camas"]["circuito_abierto"])
        self.assertEqual(informe["camas"]["llamadas_evitadas"], 1)

    def test_simulador_con_dos_despachos_concurrentes(self):
        with crear_servidor(puerto=0, semilla=42, rapido=True) as servidor:
            hilo = threading.Thread(target=servidor.serve_forever, daemon=True)
            hilo.start()
            try:
                url = f"http://127.0.0.1:{servidor.server_port}"
                turno = preparar(url, (3,))
                turno.conector = Conector(url)
                with ThreadPoolExecutor(2) as pool:
                    resultados = list(pool.map(turno.asignar_siguiente, [CORTE, CORTE]))
                self.assertEqual(resultados.count(None), 1)
                with urlopen(url + "/estado", timeout=2) as respuesta:
                    estado = json.load(respuesta)
                self.assertEqual(len(estado), 1)
                asignado = next(r for r in resultados if r)
                self.assertEqual(estado[0]["box"], asignado["box"])
                self.assertEqual(estado[0]["paciente_id"], "PAC-0")
            finally:
                servidor.shutdown()
                hilo.join()

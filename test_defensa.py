"""Pregunta de defensa: «¿qué pasa si el sistema de camas queda caído dos horas durante un turno de noche?»

Verifica, por la API HTTP y contra el código final, cada afirmación del README:
1. la ingesta y la cola siguen funcionando;
2. los primeros `umbral` despachos hacen 1 intento + 2 reintentos con timeout acotado;
3. luego el circuit breaker responde al instante, sin llamar a camas;
4. el paciente queda `pendiente_box`, con alerta, y sigue en la cola;
5. con tics de reloj, el escalamiento y la saturación se graban aunque no lleguen eventos;
6. el jefe de turno puede asignar box a mano;
7. cuando camas vuelve, se reintenta con la misma clave y no hay doble asignación.
Tiempos a escala: timeout de 0,2 s en vez de 3 s y enfriamiento de 0,5 s en vez de 60 s.
Camas caído = un puerto que acepta la conexión y nunca responde: cada intento agota su timeout
en cualquier sistema operativo (una conexión rechazada es instantánea en Linux y no lo probaría).
"""
import json
import socket
import threading
import time
import unittest
from datetime import datetime, timedelta
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import simulador
from conector import Conector
from motor import reproducir
from urgencia import Turno, crear_api

CORTE = "2026-12-16T12:00"
with open("eventos.jsonl", encoding="utf-8") as f:
    BASE = [json.loads(linea) for linea in f if linea.strip()]


class CamasCaidasDosHoras(unittest.TestCase):
    def setUp(self):
        self.agujero = socket.socket()  # escucha pero nunca acepta ni responde: camas colgado
        self.agujero.bind(("127.0.0.1", 0))
        self.agujero.listen(64)
        self.addCleanup(self.agujero.close)
        self.puerto_camas = self.agujero.getsockname()[1]
        self.conector = Conector(f"http://127.0.0.1:{self.puerto_camas}", timeout=0.2, umbral=3, enfriamiento=0.5)
        self.turno = Turno(reproducir(BASE, CORTE), self.conector)
        api = crear_api(self.turno, 0, CORTE)
        threading.Thread(target=api.serve_forever, daemon=True).start()
        self.addCleanup(api.server_close)
        self.addCleanup(api.shutdown)
        self.url = f"http://127.0.0.1:{api.server_port}"

    def post(self, ruta, datos=None):
        cuerpo = b"" if datos is None else json.dumps(datos).encode()
        try:
            with urlopen(Request(self.url + ruta, data=cuerpo, method="POST"), timeout=20) as r:
                return r.status, json.load(r)
        except HTTPError as e:
            return e.code, json.load(e)

    def informe(self, hora):
        with urlopen(f"{self.url}/informe?corte={hora}", timeout=20) as r:
            return json.load(r)

    def test_escenario_completo(self):
        hora = datetime.fromisoformat(CORTE)
        iso = lambda h: h.strftime("%Y-%m-%dT%H:%M")
        cola_inicial = len(self.informe(CORTE)["cola"])

        # 2. Los primeros 3 despachos: 3 intentos cada uno, acotados por el timeout.
        for n in range(3):
            t = time.monotonic()
            codigo, r = self.post(f"/siguiente?ahora={CORTE}")
            esperado = "intentos agotados; se abre el circuito" if n == 2 else "intentos agotados"
            self.assertEqual((codigo, r["estado"], r["motivo"]), (200, "pendiente de box", esperado))
            duracion = time.monotonic() - t
            self.assertGreaterEqual(duracion, 3 * 0.2 - 0.05)  # esperó de verdad los 3 timeouts
            self.assertLess(duracion, 3 * 0.2 + 0.3)  # y nada más: 1 intento + 2 reintentos, sin pausas
            self.assertEqual(self.conector.intentos, 3 * (n + 1))
        # 3. Circuito abierto: respuesta inmediata y sin tocar la red.
        t = time.monotonic()
        codigo, r = self.post(f"/siguiente?ahora={CORTE}")
        self.assertEqual(r["motivo"], "sistema de camas caído (circuito abierto)")
        self.assertLess(time.monotonic() - t, 0.2)
        self.assertEqual(self.conector.intentos, 9)
        # 4. Nadie sale de la cola; el pendiente queda marcado y con alerta.
        inf = self.informe(CORTE)
        self.assertEqual(len(inf["cola"]), cola_inicial)
        primero = inf["cola"][0]["paciente_id"]
        self.assertTrue(inf["cola"][0]["pendiente_box"])
        self.assertIn(primero, {a.get("paciente_id") for a in inf["alertas"] if a["tipo"] == "pendiente_box"})

        # 1 y 5. Dos horas de noche: llegan pacientes C3 y un cron envía un tic por minuto.
        minutos_con_evento = {iso(hora + timedelta(minutes=m)) for m in range(20, 121, 20)}
        escalados_antes = sum(h.get("tipo") == "escalamiento" for h in self.informe(CORTE)["historial"])
        for minuto in range(1, 121):
            hora_tic = hora + timedelta(minutes=minuto)
            if minuto % 20 == 0:  # la ingesta sigue: llegada + triage
                pid = f"PAC-N{minuto}"
                for tipo, extra in (("llegada", {}), ("triage", {"categoria": 3})):
                    codigo, r = self.post("/eventos", dict(event_id=f"{pid}-{tipo}", paciente_id=pid, tipo=tipo,
                                                           fecha_hora=iso(hora_tic), **extra))
                    self.assertEqual(codigo, 200, r)
            self.assertEqual(self.post(f"/reloj?ahora={iso(hora_tic)}")[0], 200)
        fin = iso(hora + timedelta(minutes=120))
        inf = self.informe(fin)
        self.assertEqual(len(inf["cola"]), cola_inicial + 6)
        self.assertGreater(sum(h.get("tipo") == "escalamiento" for h in inf["historial"]), escalados_antes)
        saturaciones = [datetime.fromisoformat(a["fecha_hora"]) for a in inf["alertas"]
                        if a["tipo"] == "saturacion" and a["fecha_hora"] > CORTE]
        self.assertGreaterEqual(len(saturaciones), 2)  # una por hora como máximo
        self.assertTrue(all(b - a >= timedelta(hours=1) for a, b in zip(saturaciones, saturaciones[1:])))
        # Las grabó el reloj, no los eventos: caen en minutos en que no llegó ningún evento.
        nocturnas = lambda lista, tipo: {x["fecha_hora"] for x in lista if x.get("tipo") == tipo and x["fecha_hora"] > CORTE}
        for lista, tipo in ((inf["alertas"], "saturacion"), (inf["alertas"], "tiempo_excedido"), (inf["historial"], "escalamiento")):
            self.assertTrue(nocturnas(lista, tipo) - minutos_con_evento, tipo)

        # 6. Asignación manual de box por el jefe de turno.
        manual = inf["cola"][1]["paciente_id"]
        codigo, _ = self.post("/eventos", dict(event_id="M1", paciente_id=manual, tipo="inicio_atencion",
                                               fecha_hora=fin, box="BOX-50"))
        self.assertEqual(codigo, 200)
        self.assertNotIn(manual, [p["paciente_id"] for p in self.informe(fin)["cola"]])

        # 7. Camas vuelve: tras el enfriamiento, el despacho reintenta con la misma clave.
        self.agujero.close()
        camas = simulador.crear_servidor(puerto=self.puerto_camas, semilla=5, rapido=True)
        threading.Thread(target=camas.serve_forever, daemon=True).start()
        self.addCleanup(camas.server_close)
        self.addCleanup(camas.shutdown)
        self.conector.timeout = 1.0  # el simulador rápido tarda hasta 0,6 s
        time.sleep(0.6)
        asignados = []
        for _ in range(10):
            codigo, r = self.post(f"/siguiente?ahora={fin}")
            if r and r["estado"] == "en atención":
                asignados.append(r)
            if len(asignados) == 3:
                break
            time.sleep(0.6)  # si falló (503) y el circuito se reabrió, esperar el enfriamiento
        self.assertEqual(asignados[0]["paciente_id"], primero)  # el pendiente no perdió su lugar
        with urlopen(f"http://127.0.0.1:{self.puerto_camas}/estado", timeout=5) as r:
            estado = json.load(r)
        self.assertEqual(len(estado), len({e["paciente_id"] for e in estado}))  # un box por paciente
        self.assertEqual(len(estado), len({e["box"] for e in estado}))  # ningún box dos veces
        self.assertEqual({e["paciente_id"]: e["box"] for e in estado},
                         {a["paciente_id"]: a["box"] for a in asignados})
        self.assertEqual(self.conector.asignar(primero), asignados[0]["box"])  # misma clave, mismo box


if __name__ == "__main__":
    unittest.main()

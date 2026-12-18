"""Sistema de camas simulado (contrato en sistema_camas_simulado.md).

POST /asignar {"paciente_id", "clave"} -> 200 {"paciente_id", "box"} | 503 (1 de cada 5) | 400 | 409
GET  /estado -> 200 [{"paciente_id", "box"}, ...] en orden de asignacion.
POST /liberar {"paciente_id", "clave"} -> 200 {"liberado": "BOX-n" | null}  (extension: devolver un box que no se uso;
     exige la clave con que se asigno, y esa clave ya no asigna: un reintento atrasado recibe 409)
Boxes desde BOX-9 (BOX-1..BOX-8 los ocupan los datos historicos de eventos.jsonl),
asignados correlativos y nunca reutilizados. Latencia 0-6 s (0-0.6 s con rapido). Semilla -> misma secuencia de latencias y fallos.
Uso: python simulador.py --rapido --semilla 42 --puerto 8080
"""
import argparse
import json
import random
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PRIMER_BOX = 9  # BOX-1..BOX-8 ocupados por los datos historicos
TIMEOUT_CLIENTE = 10  # s sin datos antes de cerrar la conexion (slowloris)


def crear_servidor(host="127.0.0.1", puerto=8080, semilla=None, rapido=False):
    rng = random.Random(semilla)
    lock = threading.Lock()
    por_paciente = {}
    por_clave = {}  # clave -> {"paciente_id", "box"}
    liberadas = set()  # claves devueltas con /liberar
    asignaciones = []  # orden de asignacion, lo que devuelve /estado
    emitidos = [0]  # boxes entregados: la numeracion no retrocede aunque se liberen
    factor = 0.1 if rapido else 1.0

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        timeout = TIMEOUT_CLIENTE

        def log_message(self, *args):
            pass

        def _responder(self, codigo, cuerpo):
            datos = json.dumps(cuerpo).encode()
            try:
                self.send_response(codigo)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(datos)))
                self.end_headers()
                self.wfile.write(datos)
            except OSError:
                # Cliente se desconecto (timeout): la asignacion ya quedo registrada.
                self.close_connection = True

        def do_GET(self):
            if self.path != "/estado":
                return self._responder(404, {"error": "no encontrado"})
            with lock:
                copia = [dict(a) for a in asignaciones]
            self._responder(200, copia)

        def do_POST(self):
            if self.path not in ("/asignar", "/liberar"):
                return self._responder(404, {"error": "no encontrado"})
            try:
                largo = int(self.headers.get("Content-Length", 0))
                cuerpo = json.loads(self.rfile.read(largo) or b"null")
                paciente_id, clave = cuerpo["paciente_id"], cuerpo["clave"]
                if not (isinstance(paciente_id, str) and paciente_id and isinstance(clave, str) and clave):
                    raise ValueError
            except (ValueError, KeyError, TypeError, RecursionError):
                return self._responder(400, {"error": "se requiere paciente_id y clave (texto)"})
            if self.path == "/liberar":  # idempotente: liberar dos veces no hace nada la segunda
                with lock:
                    previa = por_clave.get(clave)
                    if previa is None or previa["paciente_id"] != paciente_id:
                        return self._responder(200, {"liberado": None})
                    liberadas.add(clave)
                    asignaciones.remove(previa)
                    del por_paciente[paciente_id]
                    for k in [k for k, v in por_clave.items() if v is previa]:
                        del por_clave[k]
                return self._responder(200, {"liberado": previa["box"]})

            with lock:  # sorteos bajo lock: la semilla fija la secuencia de latencias/fallos
                espera = rng.uniform(0, 6) * factor
                falla = rng.random() < 0.2
            time.sleep(espera)
            if falla:
                return self._responder(503, {"error": "sistema de camas no disponible"})

            # Verificar-y-asignar atomico: reintentos concurrentes con la misma clave
            # obtienen el mismo box y nunca se crea un segundo.
            with lock:
                if clave in liberadas:  # un intento atrasado no debe crear un box nuevo tras /liberar
                    return self._responder(409, {"error": "clave liberada"})
                previa = por_clave.get(clave)
                if previa is None:
                    previa = por_paciente.get(paciente_id)
                    if previa is None:
                        previa = {"paciente_id": paciente_id, "box": f"BOX-{PRIMER_BOX + emitidos[0]}"}
                        emitidos[0] += 1
                        por_paciente[paciente_id] = previa
                        asignaciones.append(previa)
                    por_clave[clave] = previa
                resultado = dict(previa)
            if resultado["paciente_id"] != paciente_id:
                return self._responder(409, {"error": "clave ya usada por otro paciente"})
            self._responder(200, resultado)

    servidor = ThreadingHTTPServer((host, puerto), Handler)
    servidor.daemon_threads = True
    return servidor


def main():
    p = argparse.ArgumentParser(description="Sistema de camas simulado")
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--puerto", type=int, default=8080)
    p.add_argument("--semilla", type=int, default=None)
    p.add_argument("--rapido", action="store_true", help="esperas divididas por 10")
    a = p.parse_args()
    servidor = crear_servidor(a.host, a.puerto, a.semilla, a.rapido)
    host, puerto = servidor.server_address[:2]
    print(f"Sistema de camas simulado en http://{host}:{puerto} (semilla={a.semilla}, rapido={a.rapido})", flush=True)
    try:
        servidor.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        servidor.server_close()


if __name__ == "__main__":
    main()

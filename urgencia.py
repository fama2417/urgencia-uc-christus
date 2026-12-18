"""Integración de la cola de urgencias con el sistema de camas."""
import argparse
import hmac
import json
import os
import sys
from pathlib import Path
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Condition, Lock
from urllib.parse import parse_qs, urlparse

from conector import Conector
from motor import OBJETIVOS, cargar_diario, fecha, reproducir, validar

PANEL = Path(__file__).with_name("panel.html")

MAX_CUERPO = 64 * 1024
TIMEOUT_CLIENTE = 10  # s sin datos antes de cerrar la conexión (slowloris)
MAX_EVENTOS = 20_000  # tope por turno (uno real tiene cientos); peor caso medido: ver README
ESPERA_RESERVA = 15  # s máximos que un evento espera a que termine el pedido de box de su paciente


class Turno:
    """Un único punto de despacho por motor. El reloj lo proporciona el llamador."""

    def __init__(self, motor, conector):
        self.motor = motor
        self.conector = conector
        self.lock = Condition()  # protege al motor (no es thread-safe); la API usa el mismo
        self.reservado = None  # paciente cuyo box se está pidiendo: sus eventos esperan (ver crear_api)
        self._despacho = Lock()  # un despacho a la vez: nunca dos pedidos de box en paralelo
        self._conflictos = {}  # paciente_id -> box ocupado que camas insiste en darle

    def asignar_siguiente(self, ahora):
        """Selecciona por prioridad vigente. Repetir tras una falla reutiliza la clave.
        La llamada a camas (hasta ~9 s) ocurre fuera de self.lock: /informe y /eventos no esperan."""
        with self._despacho:
            with self.lock:
                motivo = self.motor.salto(ahora)
                if motivo:  # antes de pedir box: una hora absurda no debe gastar un box de camas
                    raise ValueError(f"ahora: {motivo}")
                ocupados = {p.get("box") for p in self.motor.pacientes.values() if p["estado"] == "atencion"}
                # Quien recibió un box ocupado espera a que se libere; mientras, no bloquea al resto de la cola.
                cola = [p for p in self.motor.cola(ahora) if self._conflictos.get(p["paciente_id"]) not in ocupados]
                if not cola:
                    return None
                paciente = cola[0]["paciente_id"]
                self.reservado = paciente
            try:
                return self._pedir_box(paciente, ahora)
            finally:
                with self.lock:
                    self.reservado = None
                    self.lock.notify_all()

    def _pedir_box(self, paciente, ahora):
        """Sin self.lock durante la llamada a camas. Vía API, los eventos de `paciente` esperan a que
        termine, así que no puede cambiar de estado a mitad (box huérfano). La rama "sin cambios"
        queda para quien use el motor directamente como librería."""
        intentos = self.conector.intentos
        box = self.conector.asignar(paciente)
        llamo = self.conector.intentos > intentos  # False: el circuito ya estaba abierto
        with self.lock:
            if box and self.motor.iniciar(paciente, box, ahora):
                self._conflictos.pop(paciente, None)
                return {"paciente_id": paciente, "estado": "en atención", "box": box}
            if box:
                self._conflictos[paciente] = box
            cambio = not self.motor.pendiente(paciente, ahora)  # cambió de estado mientras se llamaba a camas
            usa_el_box = box and self.motor.pacientes[paciente].get("box") == box  # lo registraron a mano
        if cambio:
            motivo = "el paciente cambió de estado durante la asignación"
            if usa_el_box:
                motivo += f"; ya está en {box}, se conserva en el sistema de camas"
            elif box and self.conector.liberar(paciente):  # fuera del lock: camas puede tardar
                motivo += f"; {box} devuelto al sistema de camas"
            elif box:
                with self.lock:
                    self.motor.box_por_liberar(paciente, box, ahora)
                motivo += f"; {box} queda en boxes_por_liberar (camas no respondió)"
            return {"paciente_id": paciente, "estado": "sin cambios", "motivo": motivo}
        return {"paciente_id": paciente, "estado": "pendiente de box",
                "motivo": "conflicto de box" if box else
                "sistema de camas caído (circuito abierto)" if not llamo else
                "intentos agotados; se abre el circuito" if self.conector.abierto else "intentos agotados"}

    def informe(self, ahora):
        return {**self.motor.informe(ahora),
                "camas": {"intentos": self.conector.intentos,
                          "reintentos": self.conector.reintentos,
                          "circuito_abierto": self.conector.abierto,
                          "llamadas_evitadas": self.conector.cortocircuitos,
                          "boxes_por_liberar": list(self.motor.por_liberar)}}


def crear_api(turno, puerto, corte, token=None):
    """API HTTP local. GET /informe?corte=ISO | POST /eventos (evento JSON) | POST /siguiente?ahora=ISO
    Con token, toda petición debe traer la cabecera Authorization: Bearer <token>."""
    esperado = f"Bearer {token}".encode() if token else None

    def lleno():
        """507 si el turno llegó al tope de entradas (eventos, tics y rechazados); si no, None."""
        if len(turno.motor.eventos) + len(turno.motor.descartados) >= MAX_EVENTOS:
            return 507, {"error": f"límite de {MAX_EVENTOS} eventos por turno alcanzado"}
        return None

    class Handler(BaseHTTPRequestHandler):
        timeout = TIMEOUT_CLIENTE

        def autorizado(self):
            if esperado is None or hmac.compare_digest(self.headers.get("Authorization", "").encode(), esperado):
                return True
            self.descartar_cuerpo()
            self.responder(401, {"error": "falta Authorization: Bearer <token>"})
            return False

        def descartar_cuerpo(self):
            """Cerrar con datos sin leer hace que Windows corte con RST y el cliente pierda la respuesta."""
            self.close_connection = True
            try:
                largo = int(self.headers.get("Content-Length", 0))
            except ValueError:
                return
            if 0 < largo <= 16 * MAX_CUERPO:
                self.rfile.read(largo)

        def responder(self, codigo, datos):
            cuerpo = json.dumps(datos, ensure_ascii=False, indent=2).encode("utf-8")
            self.send_response(codigo)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(cuerpo)))
            self.send_header("Cache-Control", "no-store")  # detrás de un CDN el estado del turno nunca se cachea
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            self.wfile.write(cuerpo)

        def hora(self, nombre):
            """Hora pedida, o la más reciente entre --corte y el último evento recibido."""
            valor = parse_qs(urlparse(self.path).query).get(nombre)
            if valor:
                if fecha(valor[0]).tzinfo:
                    raise ValueError(f"{nombre} debe ser hora local, sin zona horaria")
                return valor[0]
            return max(filter(None, (corte, turno.motor.hora_actual(exacta=True))), key=fecha)

        def manejar(self, accion, bloquear=True):
            try:
                if not bloquear:  # /siguiente: Turno toma el lock solo mientras toca el motor
                    return self.responder(*accion())
                with turno.lock:  # ponytail: un lock global; el motor no es thread-safe
                    self.responder(*accion())
            except ValueError as error:
                self.responder(400, {"error": str(error)})
            except Exception as error:  # nunca cortar la conexión sin respuesta
                self.responder(500, {"error": f"{type(error).__name__}: {error}"})

        def do_HEAD(self):  # monitores y `curl -I`: solo el panel; la API no expone nada por HEAD
            self.close_connection = True
            if urlparse(self.path).path != "/":
                self.send_response(404)
                return self.end_headers()
            self.panel(cuerpo=False)

        def panel(self, cuerpo=True):
            datos = PANEL.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Cache-Control", "no-cache, no-transform")  # no-transform: el CDN no inyecta scripts
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "DENY")  # nadie puede incrustar el panel para inducir clics
            self.send_header("Content-Length", str(len(datos)))
            self.end_headers()
            if cuerpo:
                self.wfile.write(datos)

        def do_GET(self):
            if urlparse(self.path).path == "/":  # el panel es estático y sin datos: los pide con el token
                return self.panel()
            if not self.autorizado():
                return
            if urlparse(self.path).path != "/informe":
                return self.responder(404, {"error": "rutas: GET / (panel), GET /informe, POST /eventos, POST /siguiente, POST /reloj"})

            def informe():
                ahora = self.hora("corte")
                return 200, {"hora": ahora, "objetivos": OBJETIVOS, **turno.informe(ahora)}
            self.manejar(informe)

        def do_POST(self):
            if not self.autorizado():
                return
            ruta = urlparse(self.path).path
            if ruta == "/siguiente":
                def siguiente():
                    with turno.lock:
                        ahora = self.hora("ahora")
                    return 200, turno.asignar_siguiente(ahora)
                return self.manejar(siguiente, bloquear=False)
            if ruta == "/reloj":
                def tic():
                    if tope := lleno():  # cada tic queda en memoria y en el diario: cuenta para el tope
                        return tope
                    ahora = self.hora("ahora")
                    if not turno.motor.reloj(ahora):
                        raise ValueError(f"ahora: {turno.motor.ultimo_motivo}")
                    return 200, {"reloj": ahora}
                self.descartar_cuerpo()
                return self.manejar(tic)
            if ruta != "/eventos":
                return self.responder(404, {"error": "ruta desconocida"})
            try:
                largo = int(self.headers.get("Content-Length", 0))
            except ValueError:
                largo = -1
            if not 0 < largo <= MAX_CUERPO:
                self.descartar_cuerpo()
                return self.responder(413 if largo > MAX_CUERPO else 400,
                                      {"error": f"cuerpo JSON de 1 a {MAX_CUERPO} bytes"})
            try:
                evento = json.loads(self.rfile.read(largo), parse_constant=no_json)
            except (ValueError, RecursionError):  # NaN/Infinity o anidamiento hostil
                return self.responder(400, {"error": "cuerpo no es JSON"})

            def procesar():
                pid = evento.get("paciente_id") if isinstance(evento, dict) else None
                # Si se está pidiendo box para este paciente, su evento espera (sin bloquear al resto):
                # así no cambia de estado a mitad del pedido y camas nunca queda con un box huérfano.
                turno.lock.wait_for(lambda: pid is None or turno.reservado != pid, timeout=ESPERA_RESERVA)
                if tope := lleno():
                    return tope
                repetido = isinstance(evento, dict) and isinstance(evento.get("event_id"), str) \
                    and evento["event_id"] in turno.motor.primero
                if turno.motor.procesar(evento):  # un reenvío idéntico se acepta sin efecto (CA3): se avisa
                    return 200, {"aceptado": True, "duplicado": repetido}
                return (400 if validar(evento) else 409), {"aceptado": False, "motivo": turno.motor.ultimo_motivo}
            self.manejar(procesar)

    return ThreadingHTTPServer(("127.0.0.1", puerto), Handler)


def no_json(valor):
    raise ValueError(f"{valor} no es JSON estándar")


def hora_local(valor):
    try:
        if fecha(valor).tzinfo is None:
            return valor
    except ValueError:
        pass
    raise argparse.ArgumentTypeError(f"{valor!r} no es una hora local ISO, p. ej. 2026-12-16T12:00")


def leer_linea(linea):
    """Una línea que no es JSON pasa como texto y el motor la rechaza con motivo."""
    try:
        return json.loads(linea, parse_constant=no_json)
    except (ValueError, RecursionError):
        return linea


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--eventos", type=Path, default=Path(__file__).with_name("eventos.jsonl"))
    parser.add_argument("--corte", type=hora_local, default="2026-12-16T12:00", help="Fecha y hora local ISO")
    parser.add_argument("--asignar", metavar="URL", help="Solicitar un box para el primero")
    parser.add_argument("--detalle", action="store_true", help="Incluir historial de cambios")
    parser.add_argument("--servir", type=int, metavar="PUERTO", help="Levantar la API HTTP local")
    parser.add_argument("--diario", type=Path, metavar="ARCHIVO",
                        help="Persistir lo recibido por la API y recuperarlo al reiniciar")
    args = parser.parse_args()
    if args.servir is not None and not os.environ.get("URGENCIA_TOKEN", "").isascii():
        parser.error("URGENCIA_TOKEN debe ser ASCII")  # la cabecera HTTP llega como latin-1: solo ASCII es inequívoco
    try:
        with args.eventos.open(encoding="utf-8") as archivo:
            motor = reproducir((leer_linea(linea) for linea in archivo if linea.strip()), args.corte)
    except (OSError, UnicodeDecodeError) as error:
        parser.error(f"no se puede leer {args.eventos}: {error}")
    if args.diario:
        try:
            cargar_diario(motor, args.diario, args.corte)
        except (OSError, ValueError) as error:  # en uso por otro proceso, sin permiso o de otro --corte
            parser.error(f"no se puede usar el diario {args.diario}: {error}")
        if motor.diario_ilegibles:
            print(f"aviso: {motor.diario_ilegibles} líneas ilegibles del diario ignoradas", file=sys.stderr)
    turno = Turno(motor, Conector(args.asignar or "http://127.0.0.1:8080"))
    if args.servir:
        token = os.environ.get("URGENCIA_TOKEN")
        servidor = crear_api(turno, args.servir, args.corte, token)
        print(f"API de urgencia en http://127.0.0.1:{args.servir}/informe"
              + ("" if token else "  (sin URGENCIA_TOKEN: cualquiera en esta máquina puede usarla)"))
        return servidor.serve_forever()
    resultado = turno.asignar_siguiente(args.corte) if args.asignar else None
    informe = turno.informe(args.corte)
    if args.asignar:
        informe["asignacion"] = resultado
    if not args.detalle:
        informe.pop("historial", None)
    print(json.dumps(informe, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()

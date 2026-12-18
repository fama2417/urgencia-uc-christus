"""Conector HTTP al sistema de camas simulado (R5): POST /asignar con reintentos e idempotencia."""
import json
from http.client import HTTPConnection, HTTPException
import socket
import threading
import time
from urllib.parse import urlsplit
import uuid

MAX_TIMEOUT = 3.0
REINTENTOS_MAX = 2
MAX_RESPUESTA = 64 * 1024  # una respuesta legítima ocupa unos 50 bytes


class Conector:
    def __init__(self, url, timeout=3.0, umbral=3, enfriamiento=60.0):
        """Circuit breaker: tras `umbral` pacientes seguidos sin box, no llama al sistema de camas
        durante `enfriamiento` segundos (responde None al instante). Pasado ese tiempo prueba
        con un paciente: si funciona se cierra, si falla vuelve a abrirse."""
        self.base = url.rstrip("/")
        self.url = self.base + "/asignar"
        self.timeout = min(float(timeout), MAX_TIMEOUT)  # R5: nunca más de 3 s por intento
        if not self.timeout > 0:
            raise ValueError("El timeout debe ser positivo")
        self.intentos = 0
        self.reintentos = 0
        self.umbral = umbral
        self.enfriamiento = enfriamiento
        self.fallas_seguidas = 0
        self.abierto_hasta = 0.0
        self.cortocircuitos = 0  # llamadas que el circuito evitó

    @property
    def abierto(self):
        return time.monotonic() < self.abierto_hasta

    @staticmethod
    def clave(paciente_id):
        # Determinista: misma clave para el mismo paciente en cada reintento y entre llamadas/procesos.
        return str(uuid.uuid5(uuid.NAMESPACE_URL, "box:" + paciente_id))

    def asignar(self, paciente_id):
        """Devuelve el box (str) o None si fallan 1 intento + 2 reintentos o el circuito está abierto."""
        if self.abierto:
            self.cortocircuitos += 1
            return None
        cuerpo = json.dumps({"paciente_id": paciente_id, "clave": self.clave(paciente_id)}).encode()
        for n in range(1 + REINTENTOS_MAX):
            if n:
                self.reintentos += 1
            self.intentos += 1
            try:
                datos = json.loads(self._post(cuerpo))
            except (TypeError, ValueError, RecursionError):
                continue
            if not isinstance(datos, dict):
                continue
            box = datos.get("box")
            if datos.get("paciente_id") == paciente_id and isinstance(box, str) and box.strip():
                self.fallas_seguidas = 0
                return box.strip()
        self.fallas_seguidas += 1
        if self.fallas_seguidas >= self.umbral:
            self.abierto_hasta = time.monotonic() + self.enfriamiento
        return None

    def liberar(self, paciente_id):
        """Devuelve a camas el box de un paciente que ya no lo necesita. True si quedó liberado
        (o no había nada que liberar). False si camas no responde, no ofrece /liberar o el circuito está abierto."""
        if self.abierto:  # camas caído: no esperar otros 9 s; el box queda en boxes_por_liberar
            self.cortocircuitos += 1
            return False
        cuerpo = json.dumps({"paciente_id": paciente_id, "clave": self.clave(paciente_id)}).encode()
        for _ in range(1 + REINTENTOS_MAX):
            try:
                datos = json.loads(self._post(cuerpo, self.base + "/liberar"))
            except (TypeError, ValueError, RecursionError):
                continue
            if isinstance(datos, dict) and "liberado" in datos:
                return True
        return False

    def _post(self, cuerpo, url=None):
        """Cuerpo de una respuesta 200, o None. El timeout de socket es por operación: un servidor que
        gotea un byte cada tanto lo burlaría. Por eso el intento corre en un hilo con plazo total
        self.timeout y, si vence, se corta el socket para que el hilo termine en el acto."""
        u = urlsplit(url or self.url)
        conexion = HTTPConnection(u.hostname, u.port or 80, timeout=self.timeout)
        respuesta = []

        def pedir():
            try:
                conexion.request("POST", u.path, body=cuerpo, headers={"Content-Type": "application/json"})
                r = conexion.getresponse()
                datos = r.read(MAX_RESPUESTA + 1)
                if r.status == 200 and len(datos) <= MAX_RESPUESTA:
                    respuesta.append(datos)
            except (OSError, HTTPException):
                pass
            finally:
                conexion.close()

        hilo = threading.Thread(target=pedir, daemon=True)
        hilo.start()
        hilo.join(self.timeout)
        if hilo.is_alive() and conexion.sock:
            try:
                conexion.sock.shutdown(socket.SHUT_RDWR)  # el read() del hilo falla y el hilo sale
            except OSError:
                pass
        return respuesta[0] if respuesta else None

import json
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from conector import Conector


class Servidor:
    """Servidor local con respuestas guionizadas: cada elemento es 503, 'lento', 'basura' u 'ok'."""

    def __init__(self, guion):
        self.guion = list(guion)
        self.claves = []
        self.asignaciones = {}
        srv = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                datos = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                srv.claves.append(datos["clave"])
                paso = srv.guion.pop(0) if srv.guion else "ok"
                if paso == "lento":
                    time.sleep(0.5)
                if paso == 503:
                    self.send_response(503)
                    self.end_headers()
                    return
                if paso == "basura":
                    cuerpo = b"no-json"
                else:
                    box = srv.asignaciones.setdefault(datos["clave"], f"BOX-{len(srv.asignaciones) + 1}")
                    cuerpo = json.dumps({"paciente_id": datos["paciente_id"], "box": box}).encode()
                try:
                    self.send_response(200)
                    self.send_header("Content-Length", str(len(cuerpo)))
                    self.end_headers()
                    self.wfile.write(cuerpo)
                except OSError:
                    pass  # cliente ya cortó por timeout

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.httpd.server_port}"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def cerrar(self):
        self.httpd.shutdown()
        self.httpd.server_close()


class TestConector(unittest.TestCase):
    def servidor(self, guion):
        s = Servidor(guion)
        self.addCleanup(s.cerrar)
        return s

    def test_dos_503_y_exito(self):  # CA5
        s = self.servidor([503, 503, "ok"])
        c = Conector(s.url)
        self.assertEqual(c.asignar("PAC-201"), "BOX-1")
        self.assertEqual((c.intentos, c.reintentos), (3, 2))
        self.assertEqual(len(set(s.claves)), 1)
        self.assertEqual(len(s.asignaciones), 1)

    def test_timeout_y_luego_exito(self):
        s = self.servidor(["lento", "ok"])
        c = Conector(s.url, timeout=0.1)
        self.assertEqual(c.asignar("PAC-202"), "BOX-1")
        self.assertEqual((c.intentos, c.reintentos), (2, 1))
        self.assertEqual(len(s.asignaciones), 1)  # el intento lento y el reintento comparten clave

    def test_agotamiento_devuelve_none(self):  # CA6
        s = self.servidor([503, 503, 503, "ok"])
        c = Conector(s.url)
        self.assertIsNone(c.asignar("PAC-203"))
        self.assertEqual((c.intentos, c.reintentos), (3, 2))
        self.assertEqual(len(s.claves), 3)

    def test_respuesta_invalida_reintenta(self):
        s = self.servidor(["basura", "ok"])
        c = Conector(s.url)
        self.assertEqual(c.asignar("PAC-204"), "BOX-1")
        self.assertEqual(c.intentos, 2)

    def test_sin_servidor(self):
        s = self.servidor([])
        url = s.url
        s.cerrar()
        c = Conector(url, timeout=0.2)
        self.assertIsNone(c.asignar("PAC-205"))
        self.assertEqual((c.intentos, c.reintentos), (3, 2))

    def test_clave_estable_entre_llamadas_y_acumulado(self):
        s = self.servidor([503, "ok", "ok"])
        c = Conector(s.url + "/")
        b1 = c.asignar("PAC-206")
        b2 = c.asignar("PAC-206")
        self.assertEqual(b1, b2)
        self.assertEqual(len(set(s.claves)), 1)
        self.assertEqual((c.intentos, c.reintentos), (3, 1))
        self.assertNotEqual(Conector.clave("PAC-206"), Conector.clave("PAC-207"))

    def test_timeout_maximo_3s(self):
        self.assertEqual(Conector("http://x", timeout=10).timeout, 3.0)
        self.assertEqual(Conector("http://x").timeout, 3.0)


if __name__ == "__main__":
    unittest.main()


class TestCircuitBreaker(unittest.TestCase):
    def test_abre_tras_umbral_y_se_recupera(self):
        s = Servidor([503] * 6)
        self.addCleanup(s.cerrar)
        c = Conector(s.url, umbral=2, enfriamiento=0.3)
        self.assertIsNone(c.asignar("PAC-1"))
        self.assertFalse(c.abierto)
        self.assertIsNone(c.asignar("PAC-2"))
        self.assertTrue(c.abierto)
        llamadas = len(s.claves)
        self.assertIsNone(c.asignar("PAC-3"))  # abierto: no toca la red
        self.assertEqual((len(s.claves), c.cortocircuitos), (llamadas, 1))
        time.sleep(0.35)
        self.assertEqual(c.asignar("PAC-3"), "BOX-1")  # prueba tras enfriamiento: se cierra
        self.assertEqual(c.fallas_seguidas, 0)
        self.assertFalse(c.abierto)

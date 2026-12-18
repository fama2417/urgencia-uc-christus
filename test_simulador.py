import json
import socket
import threading
import unittest
import urllib.error
import urllib.request

from simulador import crear_servidor


class Base(unittest.TestCase):
    semilla = 42

    def setUp(self):
        self.srv = crear_servidor(puerto=0, semilla=self.semilla, rapido=True)
        self.url = "http://127.0.0.1:%d" % self.srv.server_address[1]
        self.hilo = threading.Thread(target=self.srv.serve_forever, daemon=True)
        self.hilo.start()

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()

    def post(self, cuerpo, timeout=5):
        datos = cuerpo if isinstance(cuerpo, bytes) else json.dumps(cuerpo).encode()
        req = urllib.request.Request(self.url + "/asignar", data=datos, method="POST",
                                     headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read())

    def asignar_hasta_exito(self, pid, clave, timeout=5):
        for _ in range(100):
            try:
                codigo, cuerpo = self.post({"paciente_id": pid, "clave": clave}, timeout)
            except (TimeoutError, socket.timeout, urllib.error.URLError, ConnectionError):
                continue
            if codigo == 200:
                return cuerpo
            self.assertEqual(codigo, 503)
        self.fail("nunca tuvo exito")

    def estado(self):
        with urllib.request.urlopen(self.url + "/estado", timeout=5) as r:
            return json.loads(r.read())


class TestContrato(Base):
    def test_asignar_y_estado(self):
        r = self.asignar_hasta_exito("PAC-201", "k-201")
        self.assertEqual(set(r), {"paciente_id", "box"})
        self.assertEqual(r["paciente_id"], "PAC-201")
        self.assertEqual(r["box"], "BOX-9")  # BOX-1..8 reservados a datos historicos
        self.assertEqual(self.estado(), [r])

    def test_misma_clave_mismo_box(self):
        a = self.asignar_hasta_exito("PAC-1", "k1")
        self.assertEqual(self.asignar_hasta_exito("PAC-1", "otra-clave"), a)
        for _ in range(5):
            self.assertEqual(self.asignar_hasta_exito("PAC-1", "k1"), a)
        b = self.asignar_hasta_exito("PAC-2", "k2")
        self.assertNotEqual(a["box"], b["box"])
        self.assertEqual(self.estado(), [a, b])

    def test_falla_503_aprox_1_de_5(self):
        codigos = [self.post({"paciente_id": "P%d" % i, "clave": "c%d" % i})[0] for i in range(40)]
        self.assertEqual(set(codigos), {200, 503})
        self.assertTrue(2 <= codigos.count(503) <= 16, codigos.count(503))

    def test_errores_de_entrada(self):
        self.assertEqual(self.post(b"no json")[0], 400)
        self.assertEqual(self.post({"paciente_id": "P"})[0], 400)
        self.assertEqual(self.post({"paciente_id": "", "clave": "x"})[0], 400)
        self.assertEqual(self.post({"paciente_id": 1, "clave": "x"})[0], 400)
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            urllib.request.urlopen(self.url + "/otra", timeout=5)
        self.assertEqual(ctx.exception.code, 404)
        self.assertEqual(self.estado(), [])

    def test_clave_de_otro_paciente_409(self):
        self.asignar_hasta_exito("PAC-1", "k")
        codigos = {self.post({"paciente_id": "PAC-2", "clave": "k"})[0] for _ in range(10)}
        self.assertIn(409, codigos)
        self.assertLessEqual(codigos, {409, 503})
        self.assertEqual(len(self.estado()), 1)


class TestSemilla(unittest.TestCase):
    def secuencia(self, semilla):
        t = Base("run")
        t.semilla = semilla
        t.setUp()
        try:
            return [t.post({"paciente_id": "P%d" % i, "clave": "c%d" % i})[0] for i in range(25)]
        finally:
            t.tearDown()

    def test_misma_semilla_misma_secuencia(self):
        self.assertEqual(self.secuencia(7), self.secuencia(7))


class TestConcurrencia(Base):
    def correr(self, objetivos):
        res, hilos = [], [threading.Thread(target=lambda a=a: res.append(self.asignar_hasta_exito(*a)))
                          for a in objetivos]
        for h in hilos:
            h.start()
        for h in hilos:
            h.join(30)
        self.assertEqual(len(res), len(objetivos))
        return res

    def test_reintentos_concurrentes_misma_clave(self):
        res = self.correr([("PAC-9", "k9")] * 30)
        self.assertEqual(len({r["box"] for r in res}), 1)
        self.assertEqual(self.estado(), [res[0]])

    def test_muchos_pacientes_boxes_unicos(self):
        objetivos = [("PAC-%d" % i, "k%d" % i) for i in range(20)] * 3  # cada uno 3 veces en paralelo
        self.correr(objetivos)
        est = self.estado()
        self.assertEqual(len(est), 20)
        self.assertEqual(len({a["paciente_id"] for a in est}), 20)
        self.assertEqual(len({a["box"] for a in est}), 20)

    def test_desconexion_y_reintento(self):
        # Cliente corta antes de la respuesta (timeout); el servidor puede haber asignado igual.
        for i in range(10):
            try:
                self.post({"paciente_id": "PAC-X", "clave": "kx"}, timeout=0.01)
            except (TimeoutError, socket.timeout, urllib.error.URLError, ConnectionError):
                pass
        r = self.asignar_hasta_exito("PAC-X", "kx")
        self.assertEqual(self.estado(), [r])


if __name__ == "__main__":
    unittest.main()

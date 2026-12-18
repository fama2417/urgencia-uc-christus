# Urgencia: quién sigue y a quién se le pasó el tiempo

Servicio en Python 3.12, solo biblioteca estándar, sin dependencias. Recibe los eventos de la urgencia (llegada, triage, inicio de atención, alta…), calcula en todo momento quién sigue en la cola, escala a quien esperó demasiado, emite alertas y pide box a un sistema de camas que falla. Incluye nuestro propio sistema de camas simulado.

**Demo:** https://urgencia.olfi.cl (se reinicia cada hora con el turno de ejemplo).

## Cómo se corre

```sh
python -m unittest -v                          # 102 pruebas (~80 s)
python urgencia.py --corte 2026-12-16T12:00    # cola, alertas, métricas y rechazos al corte
python simulador.py --rapido --semilla 42 --puerto 8080            # sistema de camas simulado
python urgencia.py --servir 8000 --diario turno.jsonl               # API + panel en http://127.0.0.1:8000/
```

Panel web en `/`: cola en vivo con escalamientos y tiempos excedidos, alertas, «Llamar al siguiente» (pide box a camas), «Avanzar 15 min», registrar eventos (con «Reenviar último» para ver un duplicado ignorado) y ver el turno a cualquier hora. El README trae el recorrido que muestra cada criterio.

API: `GET /informe`, `POST /eventos`, `POST /siguiente` (pide box para el primero de la cola) y `POST /reloj` (tic para alertas sin eventos nuevos).

## Modelo de estados

```
llegada --triage(C1..C5)--> espera --inicio_atencion(box)--> atencion --alta | hospitalizacion--> fin
                              └─ pendiente_box: sigue en espera y en la cola, con alerta
```

Cualquier otra transición se rechaza con su motivo.

## Criterios de aceptación

| CA | Prueba |
|---|---|
| CA1 orden de la cola | `test_motor.py::test_ca1_ca2` |
| CA2 escalamiento con motivo | `test_motor.py::test_ca1_ca2` |
| CA3 evento repetido | `test_motor.py::test_ca3_ca4` |
| CA4 alta antes del triage | `test_motor.py::test_ca3_ca4` |
| CA5 falla dos veces y luego asigna una sola vez | `test_urgencia.py::test_ca5_prioridad_y_asignacion_unica`, `test_conector.py` |
| CA6 camas no responde → pendiente de box y sigue en la cola | `test_urgencia.py::test_ca6_tres_timeouts_y_recuperacion` |

Con `eventos.jsonl` el resultado coincide exacto con `ejemplos_aceptacion.json`: 161 eventos, 5 duplicados, 4 rechazos, cola de 25 y 11 alertas de saturación.

## Puntos extra

- **Registro de cada cambio de estado:** `historial` en el informe y diario JSONL con `fsync` que recupera el estado idéntico tras reiniciar.
- **Eventos desordenados:** el estado se reconstruye ordenando por hora; una prueba ingiere en cualquier orden y compara.
- **Métricas:** eventos procesados, duplicados, rechazados, tiempos excedidos (ahora en la cola y acumulados en el turno), intentos y reintentos a camas, llamadas evitadas por el circuito.

## Decisiones clave

- Clave de idempotencia estable por paciente (`uuid5`): un reintento nunca da dos boxes.
- Timeout de 3 s, 1 intento + 2 reintentos; luego `pendiente de box` sin sacar al paciente de la cola.
- Circuit breaker: con camas caído deja de esperar 9 s por despacho y prueba de nuevo cada 60 s.
- Revisión de robustez con un agente dedicado a romper el sistema: cuatro rondas, cada falla corregida con su prueba de regresión.

## Uso de IA

Orquestado con Orca: GPT-6 (Astra) investigó, planificó e hizo el motor; Claude y Codex hicieron el simulador, el conector, la integración, la API y la revisión de robustez. Todo se validó con pruebas.

Fuera de alcance: el panel es un extra sobre la API; el conector sirve para un sistema de camas real con solo cambiar la URL; hay token opcional (`URGENCIA_TOKEN`) aunque la autenticación no se pedía.

Detalle completo (decisiones, tablas de robustez, pregunta de defensa): `README.md`.

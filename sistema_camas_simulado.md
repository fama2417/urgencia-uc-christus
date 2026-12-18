# Sistema de camas simulado
Es el contrato de una API ficticia. Tú construyes tu propio sistema simulado que lo cumpla y lo usas para probar tu conector.

- `POST /asignar` con `{"paciente_id": "PAC-201", "clave": "una-clave-por-paciente"}` devuelve `{"paciente_id": "PAC-201", "box": "BOX-3"}`.
- Tarda entre 0 y 6 segundos y falla (HTTP 503) 1 de cada 5 veces.
- Usa la misma `clave` en cada reintento: con una clave ya vista devuelve el mismo box y no asigna otro.
- `GET /estado` lista las asignaciones hechas. Sirve para comprobar que no hay dos boxes para la misma persona.
- Recomendado: que tu simulador acepte una semilla para repetir la misma secuencia de fallos y un modo rápido (esperas divididas por 10) para las pruebas.

Lo que pide el problema: tu conector espera como máximo 3 segundos, reintenta hasta 2 veces y no asigna dos veces.

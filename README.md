# Urgencia: quién sigue y a quién se le pasó el tiempo

Librería + CLI en Python 3.12, solo biblioteca estándar. Datos 100 % ficticios.

**Demo pública:** https://urgencia.olfi.cl (panel del turno sobre la API y el simulador de camas; se reinicia sola cada hora con el turno de ejemplo hasta las 12:00). Despliegue: `deploy/` (dos unidades systemd endurecidas, solo escuchan en 127.0.0.1, expuestas por Cloudflare Tunnel).

| Archivo | Rol |
|---|---|
| `motor.py` | Eventos, estados, cola, escalamiento, alertas, auditoría, métricas (R1–R4, R6, R7) |
| `simulador.py` | Sistema de camas simulado según `sistema_camas_simulado.md`, más `POST /liberar` (extensión) |
| `conector.py` | Cliente HTTP: timeout ≤ 3 s, 1 intento + 2 reintentos, clave de idempotencia (R5) y circuit breaker |
| `urgencia.py` | Integración `Turno` (cola → conector → motor), CLI y API HTTP local |
| `panel.html` | Panel web del turno, servido por la API en `/`: cola, alertas, llamar al siguiente, registrar eventos y viajar en el tiempo |
| `test_*.py` | 102 pruebas `unittest` (CA1–CA6, desorden, concurrencia, ejemplos del día completo, robustez y el escenario de la pregunta de defensa en `test_defensa.py`) |

## Uso

```sh
python -m unittest -v                          # todas las pruebas (~80 s, el simulador espera de verdad)
python urgencia.py --corte 2026-12-16T12:00    # cola, alertas, métricas y rechazos al corte
python simulador.py --rapido --semilla 42 --puerto 8080   # en otra terminal
python urgencia.py --corte 2026-12-16T12:00 --asignar http://127.0.0.1:8080 --detalle
python urgencia.py --servir 8000               # API local y panel en http://127.0.0.1:8000/ ; usa el simulador en :8080
URGENCIA_TOKEN=secreto python urgencia.py --servir 8000   # exige Authorization: Bearer secreto
python urgencia.py --servir 8000 --diario turno.jsonl      # persiste y recupera tras reiniciar (mismo --corte)
```

API local (`--servir`). Carga los eventos hasta `--corte` y luego recibe eventos nuevos:

| Método y ruta | Qué hace |
|---|---|
| `GET /` | Panel web (página estática; sin token, pero los datos los pide con el token) |
| `GET /informe?corte=ISO` | Cola, alertas, métricas, rechazos, historial y estado de camas |
| `POST /eventos` (evento JSON) | Procesa un evento: 200 aceptado, 409 rechazado, 400 inválido, 413 cuerpo de más de 64 KB, 507 sobre el tope |
| `POST /siguiente?ahora=ISO` | Pide box para el primero de la cola (o lo deja `pendiente de box`); 400 si `ahora` salta más de 24 h |
| `POST /reloj?ahora=ISO` | Tic del reloj: graba escalamientos, tiempos excedidos y saturación a esa hora aunque no lleguen eventos (p. ej. un cron cada minuto); 400 si salta más de 24 h, 507 sobre el tope |

Sin `ahora`/`corte` se usa la hora más reciente entre `--corte` y el último evento *aceptado* (los tics cuentan). Con `URGENCIA_TOKEN` (solo ASCII), toda ruta sin `Authorization: Bearer <token>` responde 401.

```sh
curl "http://127.0.0.1:8000/informe?corte=2026-12-16T12:00"
curl -X POST "http://127.0.0.1:8000/siguiente?ahora=2026-12-16T12:00"
```

## Panel (demo)

La interfaz gráfica está fuera de alcance según el enunciado del desafío; el panel es solo una vista sobre la misma API, sin lógica propia. Recorrido que muestra cada requisito:

| Acción en el panel | Qué demuestra |
|---|---|
| Mirar la cola | R3/CA1: orden por categoría y espera; R2: barra y minutos contra el objetivo; etiqueta «Tiempo excedido» |
| Etiqueta «Escalada desde C3» y su motivo | R4/CA2: escalamiento una sola vez, con el motivo registrado |
| «Avanzar 15 min» | Tic de reloj (`POST /reloj`): el tiempo corre sin eventos; quien pasa del doble del objetivo escala y se graban las alertas, incluida la de saturación (R7) |
| «Registrar evento» | El rol del sistema de triage (R1). Sugiere los pacientes a los que aplica cada tipo y un box libre |
| Registrar un alta para un ID que no existe | CA4: se rechaza con su motivo y queda en «Rechazos» |
| «Reenviar último» | CA3: mismo `event_id`; la API responde `duplicado: true`, el estado no cambia y sube «Duplicados» |
| «Llamar al siguiente» | R5/CA5: pide box al simulador con reintentos e idempotencia; «Reintentos a camas» muestra la métrica |
| Indicador «Camas» | R6/CA6 y circuit breaker: «Caído» con llamadas evitadas; el paciente queda «Pendiente de box» en la cola |
| «Historial de cambios» | Registro de cada cambio de estado (suma) |

La demo pública no tiene token, a propósito: cualquiera puede escribir. Se reinicia sola cada hora (`RuntimeMaxSec`), lo que limpia cualquier abuso (vaciar la cola, adelantar el reloj o llenar el tope de 20 000). Todo dato del servidor se pinta como texto, nunca como HTML: un ataque de inyección probado por el red team se ve como texto literal.

## Modelo de estados

```
llegada --triage(C1..C5)--> espera --inicio_atencion(box)--> atencion --alta | hospitalizacion--> fin
                              |  ^
                pendiente_box |  | (sigue en espera y en la cola; se alerta)
                              +--+
```

Cualquier otra transición se rechaza y queda en `rechazos` con su motivo (CA4). Un `event_id` repetido no tiene efecto y se cuenta en `duplicados_ignorados` (CA3).

## Decisiones

- **Desorden:** el motor guarda los eventos y reconstruye el estado ordenando por `(fecha_hora, event_id)`, así que el resultado no depende del orden de llegada. Si el evento llega en orden (lo normal) se aplica directo. Si llega atrasado, su aceptación depende solo de la historia de *su* paciente, así que se decide revisando esos pocos eventos; el estado global se reconstruye una sola vez, cuando alguien lo lee. Una prueba verifica que ingerir en cualquier orden da el mismo estado que `reproducir`.
- **Repetidos:** vale el *primero recibido* de cada `event_id`. Un reenvío idéntico se cuenta en `duplicados_ignorados`; uno con otro contenido se rechaza (`event_id repetido con otro contenido`) y no reescribe el pasado.
- **Box confirmado por camas:** un evento atrasado que invalidaría un `inicio_atencion` ya entregado por el sistema de camas se rechaza (`contradice un inicio_atencion ya confirmado`). Los demás eventos sí se reordenan libremente.
- **Reingreso:** una `llegada` de un paciente ya dado de alta u hospitalizado se rechaza e informa. Un nuevo episodio debe venir con otro `paciente_id` (identificador de episodio). Así no se mezclan esperas, alertas ni la clave de idempotencia de camas.
- **Escalamiento (R4):** se calcula sobre la categoría original con `>` estricto, una sola vez, y el motivo queda en la cola y en `historial` (CA2).
- **Saturación (R7) y reloj:** cuenta la categoría *efectiva* C3 (tras escalamiento, según `LEEME.txt`), como máximo una alerta cada 60 min. Se evalúa en cada evento (así cuadran las 11 alertas del ejemplo) y en cada tic de `POST /reloj` / `Motor.reloj(ahora)`. El tic es un evento interno (`tipo: reloj` con `event_id` `reloj-<hora>`; un evento externo con ese tipo o ese prefijo se rechaza, así nadie puede adelantarse a un tic), así que es determinista, va al diario y respeta el desorden. No cuenta en `eventos_procesados`, pero sí para el tope de 20 000 entradas por turno. Además `informe(ahora)` muestra, sin grabarla, la que correspondería a esa hora.
- **Boxes históricos vs. nuevos:** el dataset tiene boxes superpuestos y se aceptan como hechos ya ocurridos (así cuadran los 4 rechazos y la cola de 25 de `ejemplos_aceptacion.json`). Las *nuevas* reservas (`Motor.iniciar`) rechazan un box ocupado, y el simulador entrega boxes desde `BOX-9` sin reutilizarlos.
- **Idempotencia:** la clave es `uuid5("box:" + paciente_id)`. Se mantiene estable entre reintentos, llamadas y procesos, y el simulador devuelve el mismo box para la misma clave o el mismo paciente, también con reintentos concurrentes (CA5). Una clave devuelta con `/liberar` ya no asigna (409): un reintento atrasado no crea un box nuevo.
- **Falla de camas (R6):** cuando se agotan los reintentos el paciente pasa a `pendiente_box=True`, se emite una alerta y **sigue en la cola**. El siguiente despacho reutiliza la misma clave (CA6).
- **Circuit breaker:** después de 3 pacientes seguidos sin box, el conector deja de llamar al sistema de camas durante 60 s y responde "pendiente de box" al instante (`motivo: sistema de camas caído (circuito abierto)`). El despacho que agota sus intentos y abre el circuito dice `intentos agotados; se abre el circuito`, porque sí llamó. Pasado ese tiempo prueba con un solo paciente (con sus 3 intentos): si funciona, el circuito se cierra; si falla, se vuelve a abrir. El informe muestra `circuito_abierto` y `llamadas_evitadas`. Los valores se ajustan con `Conector(url, umbral=..., enfriamiento=...)`.
- **Un solo despacho a la vez:** `Turno` usa un lock de despacho, de modo que dos llamadas simultáneas no piden box para el mismo paciente. El motor tiene otro lock (`Turno.lock`, compartido con la API) que se suelta mientras se espera a camas.
- **Conflicto de box:** si camas entrega un box ocupado, el paciente queda `pendiente de box` y el despacho pasa al siguiente de la cola. Vuelve a ser elegible cuando ese box se libera.
- **Pedido de box sin carreras:** mientras se pide box para un paciente, los eventos de *ese* paciente que llegan por la API esperan a que termine el pedido (máximo 15 s); los de los demás pasan sin esperar. Así el paciente no puede cambiar de estado a mitad del pedido y el sistema de camas nunca queda con un box huérfano, con o sin `/liberar`.
- **Box no usado (respaldo para uso como librería):** si aun así el paciente cambia de estado mientras se le pide box, el box se devuelve con `POST /liberar`, con la misma clave (el simulador exige esa clave). Si lo registraron a mano justo en ese box, se conserva. El contrato de camas no trae esa operación, así que la agregamos a nuestro simulador. Si el sistema de camas no la ofrece, no responde o el circuito está abierto, el box queda en `camas.boxes_por_liberar` del informe para que el jefe de turno lo libere.
- **Alertas emitidas:** una alerta de saturación ya emitida no se borra aunque un evento atrasado deje de justificarla. Queda marcada con una `nota` y sigue contando para la regla de «máximo una por hora».
- **Persistencia (`--diario`):** antes de cambiar el estado se anota cada entrada en un archivo JSONL con `fsync`: eventos recibidos, eventos locales (box entregado por camas, pendiente de box), alertas de saturación emitidas y boxes por liberar. Cada entrada va envuelta (`{"evento": …}`, `{"local": …}`…), así que un evento enviado por la API nunca se confunde con un registro interno. Al reiniciar se repite en el mismo orden y, como el motor es determinista, el estado queda idéntico. Cada entrada empieza con salto de línea: una escritura a medias (caída o disco lleno) queda en su propia línea, se ignora y se avisa al arrancar. La primera línea guarda el `--corte`: un diario de otro arranque se rechaza. Solo un proceso puede usarlo a la vez (bloqueo del sistema operativo, que se suelta si el proceso muere).
- **Métricas:** `eventos_procesados`, `duplicados_ignorados`, `rechazados`, `tiempos_excedidos` (quienes están excedidos *ahora* en la cola), `tiempos_excedidos_acumulados` (todos los que excedieron en el turno, ya atendidos incluidos: uno por paciente), y en `camas` los `intentos`, `reintentos` y `llamadas_evitadas`.

## Robustez: casos que rompían el backend (`test_robustez.py`)

| Caso | Antes | Ahora |
|---|---|---|
| Evento malformado (fecha inválida, campos faltantes, zona horaria, no es objeto) | Quedaba guardado, la reconstrucción fallaba y la cola quedaba vacía para siempre | Se valida antes de guardarlo y se rechaza con motivo; el motor sigue intacto |
| Valores hostiles: box `"   "`, `123` o `[1]`; `" PAC-1 "`; `NaN`; listas anidadas | Se aceptaban: box basura, un segundo paciente fantasma, `/informe` con JSON inválido | Solo valores simples y sin espacios alrededor; si no, rechazo con motivo |
| Reenvío de un `event_id` con fecha anterior y otro contenido | El impostor ganaba y cambiaba el pasado (un triage C4 pasaba a C1) | Vale el primero recibido; el impostor se rechaza |
| Evento atrasado contra un box ya entregado por camas | Revertía en silencio la atención: camas con box asignado y el motor sin él | Se rechaza el evento atrasado; el box confirmado se mantiene |
| `GET /informe` con hora futura | Grababa alertas y escalamientos falsos que quedaban en el registro | Consultar no modifica el estado |
| Ingesta de muchos eventos | 1 200 eventos: 29 s en orden y 217 s al revés (reconstrucción por evento) | 0,4 s en cualquier orden: aplicación directa, cola con índice de espera, caché de fechas y reconstrucción diferida |
| Caída larga de camas | 500 despachos ≈ 20 s y 500 alertas `pendiente_box` | `pendiente` es idempotente: un evento y una alerta por paciente |
| Camas entrega un box ocupado | El mismo paciente encabezaba la cola y bloqueaba todos los despachos | Se salta hasta que el box se libere |
| Camas gotea bytes o responde un cuerpo gigante | El timeout de 3 s era por lectura: con timeout de 1 s tardó 30 s, el hilo quedaba vivo y leía 50 MB | Plazo total por intento; al vencer se corta el socket y el hilo termina; respuesta máxima de 64 KB |
| `POST /siguiente` con camas lentas | Bloqueaba `/informe` y `/eventos` hasta unos 9 s | La llamada a camas ocurre fuera del lock del motor |
| API: `NaN`, JSON anidado 50 000 niveles | 200 con informe inválido, o conexión cortada (`RecursionError`) | 400 con motivo |
| Cliente que abre la conexión y no envía nada (API y simulador) | Hilo retenido para siempre | Se cierra a los 10 s |
| API: `corte` inválida, cuerpo gigante, `Content-Length` negativo, error interno | Conexión cortada sin respuesta o servidor esperando | 400, 413 o 500 con JSON; el servicio sigue respondiendo |
| CLI: archivo inexistente, `--corte` inválida o con zona, línea no JSON | Traceback | Mensaje claro (código 2); la línea no JSON se rechaza con motivo |
| Saturación sin eventos nuevos | Cinco C4 que escalan a C3 con el paso del tiempo no generaban alerta hasta el siguiente evento | `informe(ahora)` la muestra (sin grabarla) |
| API abierta a cualquiera en la máquina | Inundar la memoria o fijar la hora `9999-…` como hora por defecto | Token opcional (`URGENCIA_TOKEN`, comparación en tiempo constante), tope de 20 000 eventos por turno (507) y rechazo de saltos de más de 24 h |
| 413 o 401 que a veces no llegaban | Responder sin leer el cuerpo hace que Windows corte con RST y el cliente pierde la respuesta (413: 5 de 200; 401: 1 de 200) | Se lee y descarta el cuerpo antes de responder; pruebas de 60 envíos seguidos |
| Cola consultada a una hora anterior, `event_id` igual a `local-N`, `/siguiente` sin `ahora` | Esperas negativas, box doble, hora vieja | Corregidos (ver pruebas) |

Bordes confirmados sin cambios: espera de exactamente 2× el objetivo no escala, C2 nunca escala, el escalamiento ocurre una sola vez, C1 a los 0 min aún no excede y la saturación se permite a los 60 min exactos.

Cierres de los últimos límites:

| Caso | Antes | Ahora |
|---|---|---|
| Paciente atendido por otra vía mientras se pedía su box | Box huérfano en el sistema de camas; había que liberarlo a mano | `POST /liberar` lo devuelve; si el sistema de camas no puede, queda en `boxes_por_liberar` (y en el diario) |
| Evento atrasado que deja sin justificación una alerta de saturación ya emitida | La alerta desaparecía o cambiaba de hora | Se conserva con `nota` y sigue contando para «una por hora» |
| Reinicio o caída de la API | Se perdía todo lo recibido | `--diario`: el estado se recupera idéntico; una prueba mata el proceso (TerminateProcess/SIGKILL) y compara |

Segunda ronda, contra lo agregado después:

| Caso | Antes | Ahora |
|---|---|---|
| `POST /eventos` con `{"_confirmado": …}` o `{"_por_liberar": …}` | Al reiniciar se leía como registro interno: confirmaciones y boxes falsos | Entradas envueltas por tipo; ese cuerpo es solo un evento malformado |
| Disco lleno a mitad de una línea del diario | La línea rota se pegaba a la siguiente: un evento aceptado (200) se perdía al reiniciar | Cada entrada empieza con salto de línea; la rota se ignora sola |
| Dos procesos con el mismo diario, o diario de otro `--corte` | Se mezclaban estados distintos en silencio | Bloqueo exclusivo y cabecera con el corte; error claro al arrancar |
| Alerta emitida tras una lectura, luego invalidada por un atrasado | Al reiniciar desaparecía (la lectura no quedaba en el diario) | Las alertas emitidas se anotan; tras reiniciar son idénticas |
| Eventos rechazados con fechas cada vez más lejanas | 50 altas imposibles llevaban el reloj a febrero de 2027; un motor vacío aceptaba el año 9999 | El reloj y el tope de 24 h usan solo eventos aceptados y parten del `--corte` |
| `POST /siguiente?ahora=9999-…` | Pedía box a camas y luego lo devolvía, con un motivo engañoso | 400 antes de llamar a camas |
| `fecha_hora` con 60 000 decimales | `fromisoformat` la acepta: la caché de 8 192 fechas podía retener ~512 MB | Máximo 32 caracteres, antes de la caché |
| `/liberar` con cualquier clave; `asignar` atrasado tras `/liberar` | Liberaba el box ajeno; el atrasado creaba un box nuevo (huérfano) | Exige la clave; la clave liberada responde 409 |
| Box registrado a mano igual al que entregó camas | Turno lo liberaba en camas aunque el paciente lo ocupaba | Se conserva |
| `liberar` con el circuito abierto | Llamaba a camas igual (hasta 9 s más) | Responde al instante; el box queda en `boxes_por_liberar` |
| Evento atrasado rechazado por contradecir un box confirmado | `eventos_procesados` contaba un evento que no existía | Cuenta corregida |
| `URGENCIA_TOKEN` no ASCII | Solo funcionaba con clientes que envían latin-1 | Error claro al arrancar |

Ronda 3: los últimos pendientes

| Caso | Antes | Ahora |
|---|---|---|
| Diario y memoria | Un evento malformado se anotaba con su cuerpo crudo: 100 000 de 64 KB eran ~6 GB de diario | Solo se anota el veredicto del rechazado; tope de 20 000 entradas por turno; un diario por `--corte` |
| Saturación sin eventos | Se mostraba al consultar pero no se grababa ni contaba para «una por hora» | `POST /reloj` la graba de forma determinista y persistente |
| Paciente que cambia de estado mientras se pide su box | Dependía de `/liberar`, que el contrato de camas no trae | Vía API la carrera ya no ocurre: los eventos de ese paciente esperan al pedido |
| Hora por defecto con atrasados pendientes | Podía usar un estado sin reconstruir | Se calcula sobre el estado reconstruido |

Tercera ronda de ataque:

| Caso | Antes | Ahora |
|---|---|---|
| Tamaño real de un evento «válido» | El límite de 200 *caracteres* no acotaba bytes: 16 campos con emoji (4 bytes) o enteros de 4 000 dígitos daban eventos de hasta 58 KB; medido: 2 000 de ellos = 105 MB de diario (≈ 1 GB con el tope) | Máximo 1 024 bytes por evento (JSON UTF-8); el dataset usa ~110 |
| Rechazo con `event_id` o nombre de campo de 60 KB | El veredicto guardaba ambos enteros, en memoria y en el diario | `event_id` y motivo recortados a 200 caracteres |
| `POST /reloj` | No respetaba el tope de 20 000: el diario crecía sin límite | 507 como `/eventos` |
| Evento externo con `event_id` `reloj-<hora>` | Ocupaba el id del tic: el tic de esa hora no hacía nada y la saturación no se grababa | Prefijo reservado: se rechaza |
| Tics en las métricas | Cada tic sumaba en `eventos_procesados` | No cuentan |

Peor caso medido con el tope completo (20 000 entradas, `fsync` en cada una): todo llegadas aceptadas de 1 024 bytes → **diario de 20,6 MB** y **37 MB** de memoria Python (`tracemalloc`, pico 44 MB); mezcla de válidos, malformados de 60 KB y tics → 15,8 MB de diario y 29 MB de memoria.

Comprobado sin cambios: la reserva de paciente se libera aunque el sistema de camas lance una excepción; `/informe` y `/reloj` no esperan durante un pedido de box; no hay deadlock entre `/siguiente` concurrentes (siempre se toma primero el lock de despacho y después el del motor); un evento del paciente reservado espera como máximo 15 s aunque haya despachos seguidos.

No quedan pendientes abiertos conocidos dentro del alcance. Lo que está fuera de alcance según el enunciado del desafío (interfaz gráfica, sistema de camas real) no se aborda.

## Pregunta de defensa: camas caídas dos horas de noche

`test_defensa.py` recorre este escenario de punta a punta por la API HTTP, con tiempos a escala (timeout de 0,2 s, enfriamiento de 0,5 s) y un sistema de camas que acepta la conexión pero nunca responde. La recuperación tras reiniciar la API está en `test_robustez.py`.

- **Ingesta y cola:** no dependen del sistema de camas y siguen funcionando.
- **Primeros despachos:** los 3 primeros despachos fallidos tardan como máximo unos 9 s cada uno: 1 intento y 2 reintentos de 3 s, sin pausas.
- **Circuit breaker:** después se abre el circuito y cada despacho responde al instante, sin llamar a camas, salvo uno por minuto. Pasado el enfriamiento de 60 s, el siguiente despacho vuelve a probar (hasta 9 s) y, si falla, reabre el circuito.
- **Pacientes:** cada despacho fallido deja al paciente en `pendiente_box`, con una sola alerta, y no lo saca de la cola.
- **Alertas durante la caída:** el escalamiento por tiempo y las alertas de tiempo excedido y de saturación se siguen grabando con los eventos que lleguen. Un cron que llame a `POST /reloj` cada minuto las graba aunque de noche no llegue ninguno (720 tics en 12 h, muy por debajo del tope de 20 000 entradas).
- **Box manual:** el jefe de turno puede asignar box a mano registrando `inicio_atencion` con el box. Ese box no queda registrado en camas: si camas lo entrega después a otro paciente, el motor lo detecta como conflicto y no lo asigna dos veces.
- **Cuando camas vuelve:** no hay reintento automático en segundo plano. El primer `POST /siguiente` después del enfriamiento (hasta 60 s después de la vuelta) pide box para el primero de la cola, que no perdió su lugar, con la misma clave de siempre, así que un pedido que alcanzó a llegar a camas devuelve el mismo box y nadie recibe dos.
- **Si además se cae la API:** con `--diario` se recuperan los eventos, los rechazos, las alertas y los boxes por liberar. Los contadores de camas, el estado del circuito y la lista de conflictos de box parten de cero.

## Fuera de alcance (según el enunciado del desafío)

No eran obligatorios; esto es lo que hicimos con cada uno:

| Punto | Qué hay |
|---|---|
| Interfaz gráfica | Lo pedido es la API, la CLI y las pruebas. El panel (`panel.html`) es un extra para la demo: solo muestra la API y no tiene lógica propia. |
| Sistema de camas real | No se integra. El conector habla con cualquier servicio que cumpla el contrato de `sistema_camas_simulado.md` (`--asignar URL`): conectar uno real sería cambiar la URL, con los mismos reintentos, idempotencia y circuit breaker. |
| Autenticación | No hay usuarios ni roles. Existe un token opcional (`URGENCIA_TOKEN`, apagado por defecto) para que el servicio no quede abierto si se expone; la demo pública no lo usa, a propósito. |

## Uso de IA

Lo orquestó Orca con varios agentes. GPT-6 Astra hizo la investigación, el plan (`PLAN.md`) y el motor con las pruebas CA1–CA4. Claude (Opus) hizo el simulador y el conector con sus pruebas. Codex y luego Claude se encargaron de la integración, CA5–CA6, el circuit breaker, la API local, la revisión de robustez, la revisión de los diffs y este README. Todo el código se revisó y se validó con las pruebas y contra `ejemplos_aceptacion.json`.

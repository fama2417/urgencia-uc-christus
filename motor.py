"""Motor determinista de eventos ficticios de urgencia."""
from datetime import datetime, timedelta
from functools import lru_cache
from copy import deepcopy
import json
import math
import os
import uuid
from pathlib import Path

OBJETIVOS = {int(k[1:]): v for k, v in json.loads(Path(__file__).with_name('tiempos_objetivo.json').read_text(encoding='utf-8-sig'))['objetivo'].items()}

MAX_FECHA = 32  # '2026-12-16T10:00:00.123456+00:00'; fromisoformat acepta decimales sin fin

def fecha(valor):
    if len(valor) > MAX_FECHA:  # antes de la caché: 8192 fechas de 64 KB serían 512 MB
        raise ValueError(f'fecha de más de {MAX_FECHA} caracteres')
    return _fecha(valor)

@lru_cache(maxsize=8192)  # las mismas fechas se comparan miles de veces al reconstruir
def _fecha(valor):
    return datetime.fromisoformat(valor)

MAX_CAMPOS, MAX_TEXTO = 16, 200  # motivos claros para los casos comunes
MAX_BYTES = 1024  # tope real por evento (JSON UTF-8): emoji de 4 bytes o enteros de 4 000 dígitos no lo burlan; el dataset usa ~110
MAX_SALTO = timedelta(hours=24)  # un evento más de 24 h después del último es un error o un ataque

def clave_orden(e):
    return fecha(e['fecha_hora']), e['event_id']

def validar(e):
    """Motivo por el que el evento es malformado, o None. Protege la reconstrucción de entradas basura."""
    if not isinstance(e, dict):
        return 'el evento debe ser un objeto JSON'
    for campo in ('event_id', 'paciente_id', 'tipo', 'fecha_hora'):
        if not isinstance(e.get(campo), str) or not e[campo].strip():
            return f'falta {campo} (texto no vacío)'
    if len(e) > MAX_CAMPOS:
        return f'más de {MAX_CAMPOS} campos'
    for campo, v in e.items():  # solo valores simples: sin NaN/Infinity ni anidamiento que rompa el JSON del informe
        if not (v is None or isinstance(v, (str, int)) or isinstance(v, float) and math.isfinite(v)):
            return f'{campo} debe ser texto, número finito o null'
        if len(str(campo)) > MAX_TEXTO or isinstance(v, str) and len(v) > MAX_TEXTO:
            return f'{str(campo)[:40]}: campo o valor de más de {MAX_TEXTO} caracteres'
        if isinstance(v, str) and v != v.strip():  # " PAC-1" sería otro paciente y " BOX-1" otro box
            return f'{campo} con espacios alrededor'
    if e.get('box') is not None and not isinstance(e['box'], str):
        return 'box debe ser texto'
    try:
        if len(json.dumps(e, ensure_ascii=False).encode('utf-8')) > MAX_BYTES:
            return f'evento de más de {MAX_BYTES} bytes'
    except ValueError:  # entero de más de 4 300 dígitos
        return f'evento de más de {MAX_BYTES} bytes'
    try:
        f = fecha(e['fecha_hora'])
    except ValueError:
        return 'fecha_hora no es ISO 8601 (máximo 32 caracteres)'
    if f.tzinfo:
        return 'fecha_hora debe ser hora local, sin zona horaria'
    return None

def reservado(e):
    """Los tics del reloj son del servicio: un evento externo no puede imitarlos ni adelantarse a su event_id."""
    if e['tipo'] == 'reloj' or e['event_id'].startswith('reloj-'):
        return 'tipo reloj y event_id reloj-… reservados para el servicio'
    return None

def veredicto(evento, motivo):
    """Rechazo sin el cuerpo y con textos acotados: así se guarda en memoria y en el diario."""
    eid = evento.get('event_id') if isinstance(evento, dict) else None
    return {'event_id': eid[:MAX_TEXTO] if isinstance(eid, str) else None, 'motivo': motivo[:MAX_TEXTO]}

def _vista(campo):
    """Atributo de solo lectura que primero pone al día el estado (la reconstrucción es diferida)."""
    return property(lambda self: self._al_dia() or getattr(self, campo))

class Motor:
    pacientes, alertas, historial, rechazos, metricas = map(_vista, ('_pacientes', '_alertas', '_historial', '_rechazos', '_metricas'))

    def __init__(self, diario=None):
        self.diario = diario   # archivo binario sin búfer, en modo 'a': persiste cada entrada (ver cargar_diario)
        self.eventos = []      # en orden de recepción, con duplicados
        self._tics = 0         # tics del reloj dentro de eventos: no cuentan como eventos procesados
        self.primero = {}      # event_id -> primer evento recibido con ese id: es el que vale
        self.desde = None      # hora mínima del reloj (el --corte de arranque): MAX_SALTO también vale para el primer evento
        self.descartados = []  # malformados o contradictorios: nunca entran a la reconstrucción
        self.confirmados = set()  # inicio_atencion locales con box ya entregado por camas
        self.ultimo_motivo = None  # por qué se rechazó el último evento procesado
        self._sucio = False    # hay eventos tardíos sin aplicar al estado global
        self.emitidas = {}     # fecha_hora -> alerta de saturación ya emitida: un evento atrasado no la borra
        self.por_liberar = []  # boxes entregados por camas que nadie usará y no se pudieron devolver
        self.diario_ilegibles = 0  # líneas del diario ignoradas al cargarlo
        self._reiniciar()

    def _reiniciar(self):
        self._pacientes, self._alertas, self._historial = {}, [], []
        self._espera = {}  # paciente_id -> paciente en espera: la cola no recorre a los ya atendidos
        self._rechazos = deepcopy(self.descartados)
        self._metricas = {'eventos_procesados': len(self.eventos) - self._tics, 'duplicados_ignorados': 0}
        self.aceptados, self._escalados, self._excedidos = set(), set(), set()
        self._ultimo = None  # clave de orden del último evento aplicado
        self._ultima_hora = None  # fecha_hora del evento ACEPTADO más reciente: un rechazado no mueve el reloj

    def _guardar(self, evento):
        e = deepcopy(evento)
        self.eventos.append(e)
        self.primero.setdefault(e['event_id'], e)
        self._tics += e['tipo'] == 'reloj'
        return e

    def _descartar(self, evento, motivo):
        self.descartados.append(veredicto(evento, motivo))
        self._rechazos.append(dict(self.descartados[-1]))  # sin _al_dia: la reconstrucción ya lo incluye
        self.ultimo_motivo = self.descartados[-1]['motivo']

    def _anotar(self, tipo, dato):
        """Escribe en el diario antes de cambiar el estado: si el proceso muere, al reiniciar no se pierde.
        Cada entrada va envuelta ({tipo: dato}): un evento recibido nunca se confunde con un registro interno.
        Empieza con salto de línea: si una escritura queda a medias (disco lleno), esa línea rota no se
        pega a la siguiente y al reiniciar se ignora sola."""
        if self.diario:
            datos = ('\n' + json.dumps({tipo: dato}, ensure_ascii=False)).encode('utf-8')
            if self.diario.write(datos) != len(datos):
                raise OSError('escritura incompleta en el diario')
            os.fsync(self.diario.fileno())

    def box_por_liberar(self, paciente_id, box, ahora):
        registro = {'paciente_id': paciente_id, 'box': box, 'fecha_hora': ahora}
        self._anotar('por_liberar', registro)
        self.por_liberar.append(registro)

    def hora_actual(self, exacta=False):
        """Fecha del evento aceptado más reciente (o el corte de arranque): la hora por defecto de la API.
        exacta=True reconstruye antes si hay atrasados pendientes; salto() usa la rápida (solo frena ataques)."""
        if exacta:
            self._al_dia()
        return max(filter(None, (self._ultima_hora, self.desde)), key=fecha, default=None)

    def salto(self, ahora):
        """Motivo si `ahora` está más de MAX_SALTO después de la hora actual (error o ataque), o None."""
        actual = self.hora_actual()
        if actual and fecha(ahora) - fecha(actual) > MAX_SALTO:
            return f'fecha_hora más de {MAX_SALTO.total_seconds() / 3600:g} h después del último evento'
        return None

    def procesar(self, evento, local=False):
        """True si el evento se aceptó. Si no, el motivo queda en ultimo_motivo y en rechazos.
        local=True: lo genera este servicio; un inicio_atencion local trae un box ya entregado por camas."""
        self.ultimo_motivo = None
        motivo = validar(evento) or (not local and reservado(evento))
        if motivo:  # al diario solo el veredicto: el cuerpo puede pesar 64 KB
            self._anotar('descartado', veredicto(evento, motivo))
        else:
            self._anotar('local' if local else 'evento', evento)
            motivo = self.salto(evento['fecha_hora'])
        if motivo:
            self._descartar(evento, motivo)  # sin copiar el cuerpo: puede ser enorme o estar anidado
            return False
        e = self._guardar(evento)
        self._metricas['eventos_procesados'] = len(self.eventos) - self._tics
        eid = e['event_id']
        if not self._sucio and (self._ultimo is None or clave_orden(e) >= self._ultimo):
            try:
                self._aplicar(e)  # llegó en orden: basta aplicarlo
            except BaseException:
                self._sucio = True  # quedó a medias (p. ej. falló el diario): la próxima lectura reconstruye
                raise
            return self._confirmar(e, local, self._resultado(eid, self.primero[eid] == e and eid in self.aceptados, self._rechazos))
        # Tardío: aceptarlo depende solo de la historia de su paciente. El estado global
        # se reconstruye una vez, al leerlo (una ráfaga de N tardíos cuesta O(N), no O(N²)).
        parcial = Motor()
        parcial.primero = self.primero
        parcial.eventos = [x for x in self.eventos if x['paciente_id'] == e['paciente_id']]
        parcial._reconstruir()
        if self.confirmados & {x['event_id'] for x in parcial.eventos} - parcial.aceptados:
            self.eventos.pop()  # un evento tardío no puede deshacer un box ya entregado por camas
            if self.primero.get(eid) is e:
                del self.primero[eid]
            self._metricas['eventos_procesados'] = len(self.eventos) - self._tics
            self._descartar(e, 'contradice un inicio_atencion ya confirmado por el sistema de camas')
            return False
        self._sucio = True
        aceptado = self.primero[eid] == e and eid in parcial.aceptados
        if aceptado and (self._ultima_hora is None or fecha(e['fecha_hora']) > fecha(self._ultima_hora)):
            self._ultima_hora = e['fecha_hora']
        return self._confirmar(e, local, self._resultado(eid, aceptado, parcial._rechazos))

    def _confirmar(self, e, local, aceptado):
        if aceptado and local and e['tipo'] == 'inicio_atencion':
            self.confirmados.add(e['event_id'])
        return aceptado

    def _resultado(self, eid, aceptado, rechazos):
        if not aceptado:
            self.ultimo_motivo = next((r['motivo'] for r in reversed(rechazos) if r['event_id'] == eid), 'rechazado')
        return aceptado

    def _al_dia(self):
        if self._sucio:
            self._sucio = False  # antes: _aplicar lee las propiedades, que vuelven a pasar por aquí
            try:
                self._reconstruir()
            except BaseException:
                self._sucio = True  # quedó a medias (p. ej. falló el diario): la próxima lectura reintenta
                raise

    def _reconstruir(self):
        self._reiniciar()
        for e in sorted(self.eventos, key=clave_orden):  # sort estable: a igual clave, orden de recepción
            self._aplicar(e)
        vigentes = {a['fecha_hora'] for a in self._alertas if a['tipo'] == 'saturacion'}
        faltan = [dict(a, nota='emitida antes de recibir eventos atrasados que hoy no la justifican')
                  for f, a in self.emitidas.items() if f not in vigentes]
        if faltan:  # lo notificado no se des-notifica: queda en el registro, marcado
            self._alertas = sorted(self._alertas + faltan, key=lambda a: fecha(a['fecha_hora']))

    def _aplicar(self, e):
        self._ultimo = clave_orden(e)
        eid, pid, tipo = e['event_id'], e['paciente_id'], e['tipo']
        if self.primero[eid] is not e:  # repetido: gana el primero recibido, no el de fecha más antigua
            if self.primero[eid] == e:
                self.metricas['duplicados_ignorados'] += 1
            else:
                self.rechazos.append({'event_id': eid, 'motivo': 'event_id repetido con otro contenido: vale el primero recibido', 'evento': deepcopy(e)})
            return
        if tipo == 'reloj':  # tic del reloj: graba lo que el paso del tiempo cambió, sin tocar pacientes
            self.aceptados.add(eid)
            if self._ultima_hora is None or fecha(e['fecha_hora']) > fecha(self._ultima_hora):
                self._ultima_hora = e['fecha_hora']
            self._auditar_esperas(e['fecha_hora'])
            self._saturacion(e['fecha_hora'])
            return
        p = self.pacientes.get(pid)
        estado = p['estado'] if p else None
        valido = ((tipo == 'llegada' and p is None) or
                  (tipo == 'triage' and estado == 'llegada' and type(e.get('categoria')) is int and e['categoria'] in OBJETIVOS) or
                  (tipo in ('inicio_atencion', 'pendiente_box') and estado == 'espera') or
                  (tipo in ('alta', 'hospitalizacion') and estado == 'atencion'))
        if tipo == 'inicio_atencion':
            valido = valido and bool(e.get('box'))
        if not valido:
            motivo = (f'{tipo} sin box' if tipo == 'inicio_atencion' and not e.get('box') and estado == 'espera'
                      else f'triage con categoría inválida: {e.get("categoria")!r}' if tipo == 'triage' and estado == 'llegada'
                      else f'{tipo} no permitido: paciente {"sin llegada" if p is None else "en estado " + estado}')
            self.rechazos.append({'event_id': eid, 'motivo': motivo, 'evento': deepcopy(e)})
            return
        self.aceptados.add(eid)
        if self._ultima_hora is None or fecha(e['fecha_hora']) > fecha(self._ultima_hora):
            self._ultima_hora = e['fecha_hora']
        self._auditar_esperas(e['fecha_hora'])
        if tipo == 'llegada':
            p = self.pacientes[pid] = {'paciente_id': pid, 'estado': 'llegada', 'pendiente_box': False}
        elif tipo == 'triage':
            p.update(estado='espera', categoria=e['categoria'], triage=e['fecha_hora'])
            self._espera[pid] = p
        elif tipo == 'inicio_atencion':
            p.update(estado='atencion', box=e['box'], pendiente_box=False)
            del self._espera[pid]
        elif tipo == 'pendiente_box':
            p['pendiente_box'] = True
            self.alertas.append({'tipo': 'pendiente_box', 'paciente_id': pid, 'fecha_hora': e['fecha_hora']})
        else:
            p['estado'] = tipo
        self.historial.append(deepcopy(e))
        self._saturacion(e['fecha_hora'])

    def cola(self, ahora):
        self._al_dia()
        salida, t = [], fecha(ahora)
        for p in self._espera.values():
            if fecha(p['triage']) > t:  # aún no triado a esa hora
                continue
            minutos = (t - fecha(p['triage'])).total_seconds() / 60
            c = p['categoria']
            escalada = c >= 3 and minutos > 2 * OBJETIVOS[c]
            motivo = f'escalada de C{c} a C{c-1}: espera {minutos:g} min > 2 x {OBJETIVOS[c]} min' if escalada else None
            salida.append(dict(p, categoria_efectiva=c-int(escalada), escalada=escalada, motivo=motivo, espera_min=minutos, excedido=minutos > OBJETIVOS[c]))
        return sorted(salida, key=lambda p: (p['categoria_efectiva'], -p['espera_min'], p['paciente_id']))

    def _saturada(self, ahora, cola):
        """R7: 5 o más en C3 efectiva y ninguna alerta de saturación en la hora previa."""
        t = fecha(ahora)
        previas = ([fecha(a['fecha_hora']) for a in self.alertas if a['tipo'] == 'saturacion' and fecha(a['fecha_hora']) <= t] +
                   [fecha(f) for f in self.emitidas if fecha(f) < t])  # las ya emitidas cuentan para "una por hora"
        return (sum(p['categoria_efectiva'] == 3 for p in cola) >= 5 and
                (not previas or (t - max(previas)).total_seconds() >= 3600))

    def _saturacion(self, ahora):
        if self._saturada(ahora, self.cola(ahora)):
            alerta = {'tipo': 'saturacion', 'fecha_hora': ahora}
            if ahora not in self.emitidas:
                self._anotar('saturacion', alerta)  # lo emitido depende de cuándo se leyó: al diario
                self.emitidas[ahora] = alerta
            self.alertas.append(alerta)

    def reloj(self, ahora):
        """R7 por reloj: graba escalamientos, tiempos excedidos y saturación a esa hora aunque no
        lleguen eventos. Es un evento interno más: determinista, va al diario y respeta el desorden."""
        eid = f'reloj-{ahora}'
        if eid in self.primero:
            return True  # el mismo tic dos veces no hace nada
        return self.procesar({'event_id': eid, 'paciente_id': '*', 'tipo': 'reloj', 'fecha_hora': ahora}, local=True)

    def pendiente(self, paciente_id, ahora):
        return self._accion(paciente_id, 'pendiente_box', ahora)

    def iniciar(self, paciente_id, box, ahora):
        return self._accion(paciente_id, 'inicio_atencion', ahora, box=box)

    def _accion(self, pid, tipo, ahora, **campos):
        if self.pacientes.get(pid, {}).get('estado') != 'espera':
            return False
        if tipo == 'pendiente_box' and self.pacientes[pid]['pendiente_box']:
            return True  # ya marcado: sin evento ni alerta nuevos (camas caídas no inflan el registro)
        if tipo == 'inicio_atencion' and any(p.get('box') == campos['box'] and p['estado'] == 'atencion' for p in self.pacientes.values()):
            return False
        return self.procesar(dict(event_id=f'local-{uuid.uuid4()}', paciente_id=pid, tipo=tipo, fecha_hora=ahora, **campos), local=True)

    def _auditar_esperas(self, ahora, grabar=True):
        """Escalamientos y tiempos excedidos nuevos a esa hora. Con grabar=False solo los devuelve (consultas)."""
        historial, alertas = [], []
        for p in self.cola(ahora):
            pid = p['paciente_id']
            if p['escalada'] and pid not in self._escalados:
                historial.append(dict(tipo='escalamiento', paciente_id=pid, motivo=p['motivo'], fecha_hora=ahora))
            if p['excedido'] and pid not in self._excedidos:
                alertas.append(dict(tipo='tiempo_excedido', paciente_id=pid, fecha_hora=ahora))
        if grabar:
            self.historial.extend(historial)
            self.alertas.extend(alertas)
            self._escalados.update(h['paciente_id'] for h in historial)
            self._excedidos.update(a['paciente_id'] for a in alertas)
        return historial, alertas

    def informe(self, ahora):
        historial, alertas = self._auditar_esperas(ahora, grabar=False)  # consultar no cambia el registro
        cola = self.cola(ahora)
        if self._saturada(ahora, cola):  # por reloj: aunque no lleguen eventos, la consulta la muestra
            alertas.append({'tipo': 'saturacion', 'fecha_hora': ahora})
        alertas = self.alertas + alertas
        metricas = dict(self.metricas, rechazados=len(self.rechazos),
                        tiempos_excedidos=sum(p['excedido'] for p in cola),  # ahora, en la cola
                        tiempos_excedidos_acumulados=sum(a['tipo'] == 'tiempo_excedido' for a in alertas))  # en el turno, ya atendidos incluidos
        return deepcopy(dict(cola=cola, alertas=alertas, metricas=metricas, rechazos=self.rechazos, historial=self.historial + historial))

def _bloquear(archivo):
    """Un solo proceso por diario: dos escribiendo a la vez mezclarían estados distintos.
    El sistema operativo suelta el bloqueo si el proceso muere (también con kill -9)."""
    try:
        try:
            import msvcrt
            archivo.seek(0)
            msvcrt.locking(archivo.fileno(), msvcrt.LK_NBLCK, 1)
        except ImportError:
            import fcntl
            fcntl.flock(archivo, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        archivo.close()
        raise OSError('está en uso por otro proceso (un solo proceso por diario)') from None

def cargar_diario(motor, ruta, corte):
    """Repite el diario (mismo orden de recepción) y deja el motor escribiendo en él.
    El motor es determinista: el estado tras reiniciar es idéntico al previo a la caída.
    El diario vale solo para el mismo --corte (la base de eventos.jsonl hasta esa hora)."""
    diario = open(ruta, 'a+b', buffering=0)
    try:
        _bloquear(diario)
        diario.seek(0)
        lineas = diario.read().decode('utf-8', errors='replace').splitlines()
        registros = []
        for linea in lineas:
            try:
                registros.append(json.loads(linea))
            except (ValueError, RecursionError):
                if linea.strip():
                    motor.diario_ilegibles += 1  # escritura a medias por una caída o disco lleno
        if not registros:
            motor.diario = diario
            motor._anotar('corte', corte)
            return motor
        if registros[0] != {'corte': corte}:
            raise ValueError(f'el diario {ruta} es de otro arranque ({registros[0]}), no de --corte {corte}')
        for registro in registros[1:]:
            if not (isinstance(registro, dict) and len(registro) == 1):
                motor.diario_ilegibles += 1
                continue
            (tipo, dato), = registro.items()
            if tipo == 'evento' or tipo == 'local':
                motor.procesar(dato, local=tipo == 'local')
            elif tipo == 'descartado':
                motor._descartar(dato, dato['motivo'])
            elif tipo == 'saturacion':
                motor.emitidas.setdefault(dato['fecha_hora'], dato)
            elif tipo == 'por_liberar':
                motor.por_liberar.append(dato)
    except BaseException:
        diario.close()
        raise
    motor.diario = diario
    return motor

def reproducir(eventos, corte):
    motor = Motor()
    motor.desde = corte
    for e in eventos:
        motivo = validar(e) or reservado(e)
        if motivo:
            motor._descartar(e, motivo)
        elif fecha(e['fecha_hora']) <= fecha(corte):
            motor._guardar(e)
    motor._reconstruir()
    return motor

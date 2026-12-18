import json
import unittest
from pathlib import Path
from motor import Motor, reproducir

BASE = Path(__file__).parent
EVENTOS = [json.loads(l) for l in (BASE/'eventos.jsonl').read_text(encoding='utf-8-sig').splitlines()]
EJEMPLOS = json.loads((BASE/'ejemplos_aceptacion.json').read_text(encoding='utf-8-sig'))

class MotorTests(unittest.TestCase):
    def test_ca1_ca2(self):
        caso = EJEMPLOS['criterios_1_y_2']
        m = reproducir([e for e in EVENTOS if e['paciente_id'] in ('PAC-101','PAC-102','PAC-103','PAC-104')], caso['corte'])
        self.assertEqual([{k:p[k] for k in esperado} for p,esperado in zip(m.cola(caso['corte']),caso['cola_esperada'])], caso['cola_esperada'])
        self.assertEqual(len(m.cola(caso['corte'])),4)
    def test_ca3_ca4(self):
        e = {'event_id':'x','paciente_id':'p','tipo':'alta','fecha_hora':'2026-12-16T00:00'}
        m=Motor(); self.assertFalse(m.procesar(e)); m.procesar(e)
        self.assertEqual(len(m.rechazos),1)
        self.assertEqual(m.metricas['duplicados_ignorados'],1)
    def test_desorden(self):
        self.assertEqual(reproducir(EVENTOS,'2026-12-16T12:00').informe('2026-12-16T12:00'), reproducir(reversed(EVENTOS),'2026-12-16T12:00').informe('2026-12-16T12:00'))
    def test_dia_con_integridad_boxes(self):
        caso=EJEMPLOS['dia_completo']; m=reproducir(EVENTOS,caso['corte'])
        self.assertEqual(m.metricas['eventos_procesados'],caso['eventos_hasta_el_corte'])
        self.assertEqual(m.metricas['duplicados_ignorados'],caso['duplicados_ignorados'])
        self.assertTrue(set(caso['rechazados']).issubset({r['event_id'] for r in m.rechazos}))
        self.assertEqual(set(caso['rechazados']), {r['event_id'] for r in m.rechazos})
        boxes=[p['box'] for p in m.pacientes.values() if p['estado']=='atencion']
        ocupado=next(p for p in m.pacientes.values() if p['estado']=='atencion')
        self.assertFalse(m.iniciar(m.cola(caso['corte'])[0]['paciente_id'],ocupado['box'],caso['corte']))
        json.dumps(m.informe(caso['corte']))
    def test_fixture_cola_incompatible_boxes(self):
        c=EJEMPLOS['dia_completo']; cola=reproducir(EVENTOS,c['corte']).cola(c['corte'])
        self.assertEqual([{k:p[k] for k in ('paciente_id','categoria_efectiva','escalada')} for p in cola],c['cola_esperada'])
    def test_fixture_alertas_incompatible_boxes(self):
        m=reproducir(EVENTOS,'2026-12-17')
        self.assertEqual([a['fecha_hora'] for a in m.alertas if a['tipo']=='saturacion'],EJEMPLOS['dia_completo']['alertas_saturacion_a_lo_largo_del_dia'])

    def test_auditoria_persistente(self):
        es=[dict(event_id=str(i),paciente_id='p',tipo=t,fecha_hora=h,**kw) for i,(t,h,kw) in enumerate([
            ('llegada','2026-12-16T00:00',{}),('triage','2026-12-16T00:01',{'categoria':3}),
            ('inicio_atencion','2026-12-16T03:00',{'box':'b'}),('alta','2026-12-16T04:00',{})])]
        r=reproducir(es,'2026-12-16T05:00').informe('2026-12-16T05:00')
        self.assertTrue(any(h['tipo']=='escalamiento' for h in r['historial']))
        self.assertTrue(any(a['tipo']=='tiempo_excedido' for a in r['alertas']))

if __name__=='__main__': unittest.main()

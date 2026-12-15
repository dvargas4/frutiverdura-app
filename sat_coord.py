"""Coordinación de agentes. Un bloqueo persistente, sin caducidad automática."""
import json
import secrets
import time
from datetime import datetime, timezone

HOJA = 'Sat_Agentes'
LOCK = 'Sat_Bloqueo_Activo'
ROLES = ('Windows', 'Mac')
TTL = 65
EVENTOS = {'ARRANCANDO':'Captura iniciada', 'PREGUNTA_SAT':'El SAT requiere una respuesta', 'DATOS_RECEPTOR':'Revisa los datos del receptor', 'REVISION_MOVIL':'Vista previa disponible: revisa en la app', 'SELLANDO_SAT':'Timbrado solicitado', 'XML_CONFIRMADO':'CFDI timbrado y XML verificado', 'FINALIZADO':'Factura finalizada', 'ERROR_PAUSADO':'Captura requiere revisión', 'ERROR_GRAVE':'Error: revisa la app', 'FALLO_FINAL':'Error de facturación: revisa la app', 'RESULTADO_SELLO':'Resultado de sellado disponible: revisa la app'}
DEFAULT = ['PREGUNTA_SAT','DATOS_RECEPTOR','REVISION_MOVIL','XML_CONFIRMADO','ERROR_PAUSADO','ERROR_GRAVE','FALLO_FINAL']

def hoja(ss):
    import gspread
    try: return ss.worksheet(HOJA)
    except gspread.WorksheetNotFound:
        try:
            # Creación y cabeceras en una única transacción.
            sid = secrets.randbelow(2**30)+1
            rows = [['Equipo','Instancia','UTC epoch','Estado','Trabajo','WhatsApp'],['Windows'],['Mac'],['Configuracion',json.dumps({'enabled':False,'number':'','events':DEFAULT})]]
            ss.batch_update({'requests':[{'addSheet':{'properties':{'sheetId':sid,'title':HOJA,'gridProperties':{'rowCount':20,'columnCount':6}}}}, {'updateCells':{'start':{'sheetId':sid,'rowIndex':0,'columnIndex':0},'rows':[{'values':[{'userEnteredValue':{'stringValue':x}} for x in r]} for r in rows],'fields':'userEnteredValue'}}]})
        except Exception:
            pass
        return ss.worksheet(HOJA)

def latido(ss, role, instance, state, job='', wa=''):
    row = ROLES.index(role)+2
    hoja(ss).update(range_name=f'B{row}:F{row}', values=[[instance, int(time.time()),state,job,wa]], value_input_option='RAW')

def estado(ss):
    rows = hoja(ss).get('A2:F3')
    result = []
    for i,role in enumerate(ROLES):
        r = ((rows[i] if i<len(rows) else [])+['']*6)[:6]
        try: age = max(0,time.time()-float(r[2])); active = age<=TTL and r[3] in ('DISPONIBLE','OCUPADO')
        except (ValueError,TypeError): age=None; active=False
        result.append(dict(role=role,active=active,age=age,state=r[3],job=r[4],wa=r[5]))
    return result

def config(ss):
    raw=hoja(ss).acell('B4').value
    return json.loads(raw) if raw else {'enabled':False,'number':'','events':DEFAULT}

def guardar_config(ss, cfg):
    import re
    if cfg['enabled'] and not re.fullmatch(r'[1-9][0-9]{7,14}',cfg['number']): raise ValueError('Número internacional inválido, sin + ni espacios.')
    if not set(cfg['events']) <= EVENTOS.keys(): raise ValueError('Evento inválido')
    hoja(ss).update_acell('B4',json.dumps(cfg,ensure_ascii=False))

def bloqueo(ss):
    import gspread
    try: ws=ss.worksheet(LOCK)
    except gspread.WorksheetNotFound: return None
    r=(ws.row_values(1)+['']*4)[:4]
    return dict(id=ws.id,role=r[0],instance=r[1],job=r[2],created=r[3])

def reservar(ss, role, instance, job):
    # Sheets exige títulos únicos. addSheet + metadatos es una transacción;
    # dos solicitudes concurrentes no pueden adquirir el mismo bloqueo.
    sid=secrets.randbelow(2**30)+1
    vals=[role,instance,job,datetime.now(timezone.utc).isoformat()]
    try:
        ss.batch_update({'requests':[{'addSheet':{'properties':{'sheetId':sid,'title':LOCK,'gridProperties':{'rowCount':2,'columnCount':4}}}}, {'updateCells':{'start':{'sheetId':sid,'rowIndex':0,'columnIndex':0},'rows':[{'values':[{'userEnteredValue':{'stringValue':v}} for v in vals]}],'fields':'userEnteredValue'}}]})
    except Exception:
        # Si el servidor sí creó la hoja pero se perdió la respuesta, no
        # procesar ni borrar a ciegas: queda para revisión manual.
        return None
    return sid

def liberar(ss, sid):
    # Identificador de la hoja adquirida, no el título reutilizable.
    ss.batch_update({'requests':[{'deleteSheet':{'sheetId':sid}}]})

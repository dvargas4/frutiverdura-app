"""Coordinación de agentes. Un bloqueo persistente, sin caducidad automática."""
import json
import secrets
import time
from datetime import datetime, timezone

HOJA = 'Sat_Agentes'
LOCK = 'Sat_Bloqueo_Activo'
REGISTRO = 'Sat_Equipos'
CABECERAS_EQUIPOS = ['ID','Nombre','Sistema','Prioridad','Instancia','UTC epoch','Estado','Trabajo','WhatsApp']
EQUIPOS_INICIALES = [('DIEGO-WIN','Windows de Diego','Windows',1),('DIEGO-MAC','Mac de Diego','Mac',2),('IVAN-WIN','Windows de Iván','Windows',3)]
TTL = 65
AUTORIZADOS_WA = {"525550562131":"Diego", "525534976860":"Iván"}
EVENTOS = {'ARRANCANDO':'Captura iniciada', 'PREGUNTA_SAT':'El SAT requiere una respuesta', 'DATOS_RECEPTOR':'Revisa los datos del receptor', 'REVISION_MOVIL':'Vista previa disponible: revisa en la app', 'SELLANDO_SAT':'Timbrado solicitado', 'XML_CONFIRMADO':'CFDI timbrado y XML verificado', 'FINALIZADO':'Factura finalizada', 'FINALIZADO_PDF_PENDIENTE':'XML confirmado, PDF pendiente', 'ERROR_PAUSADO':'Captura requiere revisión', 'ERROR_GRAVE':'Error: revisa la app', 'FALLO_FINAL':'Error de facturación: revisa la app', 'RESULTADO_SELLO':'Resultado de sellado disponible: revisa la app'}
DEFAULT = ['ARRANCANDO','SELLANDO_SAT','FINALIZADO','FINALIZADO_PDF_PENDIENTE','PREGUNTA_SAT','DATOS_RECEPTOR','REVISION_MOVIL','XML_CONFIRMADO','ERROR_PAUSADO','ERROR_GRAVE','FALLO_FINAL']

def hoja(ss):
    import gspread
    try: return ss.worksheet(HOJA)
    except gspread.WorksheetNotFound:
        try:
            # Creación y cabeceras en una única transacción.
            sid = secrets.randbelow(2**30)+1
            rows = [['Equipo','Instancia','UTC epoch','Estado','Trabajo','WhatsApp'],['Windows'],['Mac'],['Configuracion',json.dumps({'enabled':False,'number':'','group':'','destination_type':'number','events':DEFAULT})]]
            ss.batch_update({'requests':[{'addSheet':{'properties':{'sheetId':sid,'title':HOJA,'gridProperties':{'rowCount':20,'columnCount':6}}}}, {'updateCells':{'start':{'sheetId':sid,'rowIndex':0,'columnIndex':0},'rows':[{'values':[{'userEnteredValue':{'stringValue':x}} for x in r]} for r in rows],'fields':'userEnteredValue'}}]})
        except Exception:
            pass
        return ss.worksheet(HOJA)

def registro(ss):
    import gspread
    try:
        return ss.worksheet(REGISTRO)
    except gspread.WorksheetNotFound:
        sid = secrets.randbelow(2**30)+1
        rows = [CABECERAS_EQUIPOS] + [list(r) for r in EQUIPOS_INICIALES]
        def celda(v):
            return {'userEnteredValue': {'numberValue':v} if isinstance(v,int) else {'stringValue':v}}
        try:
            ss.batch_update({'requests': [{'addSheet': {'properties': {'sheetId':sid,'title':REGISTRO,'gridProperties':{'rowCount':100,'columnCount':9}}}}, {'updateCells': {'start':{'sheetId':sid,'rowIndex':0,'columnIndex':0},'rows':[{'values':[celda(v) for v in r]} for r in rows],'fields':'userEnteredValue'}}]})
        except Exception:
            pass
        return ss.worksheet(REGISTRO)


def equipos(ws):
    import re
    rows = ws.get('A1:I')
    if not rows or rows[0] != CABECERAS_EQUIPOS:
        raise ValueError('Encabezados inesperados en Sat_Equipos')
    result=[]; ids=set(); prioridades=set()
    for row, raw in enumerate(rows[1:],2):
        if not any(raw): continue
        r=(raw+['']*9)[:9]
        ident,nombre,sistema=r[:3]
        if not re.fullmatch(r'[A-Z0-9][A-Z0-9_-]{1,39}',ident) or not nombre.strip() or sistema not in ('Windows','Mac'):
            raise ValueError(f'Equipo inválido en fila {row}')
        prioridad=int(r[3])
        if prioridad < 1 or ident in ids or prioridad in prioridades:
            raise ValueError('IDs y prioridades deben ser únicos y positivos')
        ids.add(ident); prioridades.add(prioridad)
        try: age=max(0,time.time()-float(r[5])); active=age<=TTL and r[6] in ('DISPONIBLE','OCUPADO') and bool(r[4])
        except (ValueError,TypeError): age=None; active=False
        result.append(dict(row=row,role=ident,name=nombre,system=sistema,priority=prioridad,instance=r[4],active=active,age=age,state=r[6],job=r[7],wa=r[8]))
    return sorted(result,key=lambda r:r['priority'])


def estado(ss):
    return equipos(registro(ss))


def equipo(ss, ident, sistema=None):
    actual=next((r for r in estado(ss) if r['role']==ident),None)
    if actual is None or (sistema is not None and actual['system']!=sistema):
        raise ValueError('ID no registrado o sistema incorrecto: '+ident)
    return actual


def latido(ss, role, instance, state, job='', wa=''):
    ws=registro(ss)
    actual=next((r for r in equipos(ws) if r['role']==role),None)
    if actual is None: raise ValueError('Equipo no registrado')
    if actual['active'] and actual['instance']!=instance:
        raise RuntimeError('Otra instancia del mismo equipo sigue activa; esperando')
    row=actual['row']
    ws.update(range_name=f'E{row}:I{row}',values=[[instance,int(time.time()),state,job,wa]],value_input_option='RAW')


def puede_iniciar(ss, ident, instance):
    lista=estado(ss)
    actual=next((r for r in lista if r['role']==ident),None)
    return bool(actual and actual['active'] and actual['instance']==instance and not any(r['active'] and r['priority']<actual['priority'] for r in lista))

def normalizar_config(cfg):
    import re
    tipo = cfg.get('destination_type', 'number')
    if tipo not in ('number', 'group'):
        raise ValueError('Tipo de destinatario inválido')
    numero = str(cfg.get('number', '')).strip()
    grupo = str(cfg.get('group', '')).strip()
    eventos = cfg.get('events', DEFAULT)
    if not isinstance(eventos, list) or not set(eventos) <= EVENTOS.keys():
        raise ValueError('Evento inválido')
    activo = bool(cfg.get('enabled', False))
    if activo and tipo == 'number' and not re.fullmatch(r'[1-9][0-9]{7,14}', numero):
        raise ValueError('Número internacional inválido, sin + ni espacios.')
    if activo and tipo == 'group' and (not grupo or len(grupo) > 100 or any(ord(c) < 32 for c in grupo)):
        raise ValueError('Escribe el nombre exacto del grupo (1 a 100 caracteres).')
    return dict(enabled=activo, destination_type=tipo, number=numero, group=grupo, events=eventos, replies=bool(cfg.get("replies", False)), remote=bool(cfg.get("remote", False)))

def config(ss):
    raw=hoja(ss).acell('B4').value
    return normalizar_config(json.loads(raw) if raw else {})

def guardar_config(ss, cfg):
    hoja(ss).update_acell('B4',json.dumps(normalizar_config(cfg),ensure_ascii=False))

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


def reservar_mensaje(ss, mid):
    """Reserva permanente de un comando de WhatsApp entre equipos; falla cerrado."""
    import hashlib
    if not mid: return False
    nombre = 'WA_CMD_' + hashlib.sha256(mid.encode('utf-8')).hexdigest()
    ws = registro(ss)
    try:
        ss.batch_update({'requests':[{'addNamedRange':{'namedRange':{'name':nombre,'range':{'sheetId':ws.id,'startRowIndex':0,'endRowIndex':1,'startColumnIndex':0,'endColumnIndex':1}}}}]})
        return True
    except Exception:
        return False

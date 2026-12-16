"""
Frutiverdura a Domicilio - App Streamlit
Replica del flujo de Google Colab para captura y gestión de tickets.
"""
import streamlit as st
import pandas as pd
from PIL import Image, ImageDraw, ImageFont
from datetime import datetime
import pytz
import io
import zipfile
import os
from uuid import uuid4
from copy import deepcopy
import hmac
import json
from html import escape as escapar_html
import streamlit.components.v1 as components
import sat_cola
import sat_coord

# ============================
# Configuración de página
# ============================
st.set_page_config(
    page_title="Frutiverdura a Domicilio",
    page_icon="🥬",
    layout="wide",
    initial_sidebar_state="expanded",
)

# ============================
# Constantes
# ============================
COSTO_ENVIO = 35
# Descargas normales: ZIP/PNG y PDF con columnas COSTO, PRODUCTO y VENTA.
MOSTRAR_EXPORTACIONES_TICKETS = True
# La impresión térmica por Print Fast queda oculta, sin eliminar su código.
MOSTRAR_DESCARGAS_PRINT_FAST = False
UMBRAL_ENVIO_GRATIS_KG = 35
DIAS_SEMANA = ["Lunes", "Martes", "Miércoles", "Jueves", "Viernes", "Sábado", "Domingo"]
UTILIDAD_MINIMA_PCT = 0.25
MIN_PRODUCTOS_DESCUENTO = 5
ZONA_HORARIA = "America/Mexico_City"
DOMICILIO_EMISOR_PREDETERMINADO = {
    "nombre": "LAURA GONZALEZ ARGUELLO",
    "rfc": "GOAL7212217T2",
    "regimen": "RESICO",
    "domicilio": "Ghana núm. 36, colonia Residencial Chimali",
    "lugar": "Tlalpan, Ciudad de México",
    "cp": "14370",
}
DEST = dict(st.secrets.get("sheets_v8", {}))
GROUPS = {
    'CATALOGOS': ['PRECIOS','DOS V','NEGOCIOS','Sat','Clientes_Factura'],
    'COMERCIAL': ['HISTORICO_TICKETS','HISTORICO_PRODUCTOS'],
    'SAT': ['Sat_Cola','Sat_Vistas','Sat_Previas_PDF'],
    'AGENTES': ['Sat_Agentes','Sat_Equipos'],
}

if set(DEST) != set(GROUPS) or len(set(DEST.values())) != 4 or not all(DEST.values()):
    st.error("Configura los cuatro archivos distintos de sheets_v8 en Secrets.")
    st.stop()

class SheetsV8:
    """Abre cada libro bajo demanda. Nunca usa el original como respaldo."""
    def __init__(self, client):
        self.client = client
        self.books = {}

    def book(self, title):
        if title.startswith("Sat_R_") or title == "Sat_Archivos":
            title = "Sat_Cola"
        if title == "Sat_Bloqueo_Activo":
            title = "Sat_Equipos"
        for key, titles in GROUPS.items():
            if title in titles:
                if key not in self.books:
                    self.books[key] = self.client.open_by_key(DEST[key])
                return self.books[key]
        raise ValueError("Pestaña V8 desconocida: " + title)

    def worksheet(self, title):
        return self.book(title).worksheet(title)

    def add_worksheet(self, title, **kwargs):
        return self.book(title).add_worksheet(title=title, **kwargs)

    def del_worksheet(self, worksheet):
        return self.book(worksheet.title).del_worksheet(worksheet)

    def batch_update(self, body):
        first = body["requests"][0]
        if "addSheet" in first:
            target = first["addSheet"]["properties"]["title"]
        elif "deleteSheet" in first or "addNamedRange" in first:
            # Solo sat_coord libera bloqueos y reserva comandos.
            target = "Sat_Equipos"
        else:
            raise ValueError("Lote V8 sin destino")
        return self.book(target).batch_update(body)

    def values_get(self, rango):
        return self.book(rango.split("!")[0].strip("'")).values_get(rango)

    def values_update(self, rango, **kwargs):
        return self.book(rango.split("!")[0].strip("'")).values_update(rango, **kwargs)

    def values_batch_get(self, ranges):
        books = {self.book(r.split("!")[0].strip("'")).id for r in ranges}
        if len(books) != 1:
            raise ValueError("Lectura entre libros")
        return self.book(ranges[0].split("!")[0].strip("'")).values_batch_get(ranges)

    def fetch_sheet_metadata(self, **kwargs):
        return self.book("Sat_Equipos").fetch_sheet_metadata(**kwargs)



# Índices de columna desde cero. Cada modalidad consulta una sola pestaña.
CATALOGOS = {
    "MENUDEO": {"hoja": "PRECIOS", "producto": 1, "costo": 7, "precio": 8},
    "DOS V": {"hoja": "DOS V", "producto": 0, "costo": 5, "precio": 7},
    "MAYOREO": {"hoja": "NEGOCIOS", "producto": 0, "costo": 5, "precio": 7},
}
# El precio de las columnas originales sigue siendo por kg para las filas antiguas.
# Para filas con UNIDAD=pz/costal, esas mismas columnas expresan $/pz o $/costal.
UNIDADES_BASE = ("kg", "pz", "costal")
COLUMNAS_UNIDADES = ("UNIDAD", "GRAMOS_POR_UNIDAD")


class LineaProducto(tuple):
    """Compatible con las antiguas tuplas (nombre, gramos, costo, venta).

    El segundo valor conserva los gramos equivalentes, o 0 si se desconoce el
    peso de una pieza/costal. La cantidad vendida vive aparte y nunca se adivina.
    """
    def __new__(cls, nombre, gramos, costo, venta, unidad="g", cantidad=None):
        obj = super().__new__(cls, (nombre, float(gramos), float(costo), float(venta)))
        obj.unidad = unidad
        obj.cantidad = float(gramos if cantidad is None else cantidad)
        return obj

    def __getnewargs__(self):
        return tuple(self)


def unidad_base_producto(nombre, precios):
    return precios.get(nombre, {}).get("unidad_base", "kg")


def unidad_visual_linea(linea):
    return getattr(linea, "unidad", "g")


def cantidad_linea(linea):
    return getattr(linea, "cantidad", linea[1])


def cantidad_etiqueta(linea, termico=False):
    unidad = unidad_visual_linea(linea)
    cantidad = cantidad_linea(linea)
    if unidad in ("g", "kg"):
        return cantidad_ticket_kg(linea[1]) if termico else f"{cantidad:g} g"
    etiqueta = "pz" if unidad == "pz" else ("costal" if cantidad == 1 else "costales")
    return f"{cantidad:g} {etiqueta}"


def etiqueta_precio_unitario(linea):
    unidad = unidad_visual_linea(linea)
    if unidad in ("g", "kg"):
        cantidad = float(linea[1]) / 1000
        etiqueta = "kg"
    else:
        cantidad = cantidad_linea(linea)
        etiqueta = unidad
    return f"${linea[3] / cantidad:,.4f}/{etiqueta}" if cantidad else "Sin cantidad"


def cantidad_y_unidad_preview(prod, precios):
    nombre = prod.get("match")
    base = unidad_base_producto(nombre, precios)
    if base == "kg":
        return float(prod.get("gramos", 0)), "g"
    if prod.get("unidad_detectada") == base:
        return float(prod.get("cantidad", 0)), base
    return float(prod.get("cantidad", 0)), base


def peso_equivalente_preview(prod, precios):
    cantidad, unidad = cantidad_y_unidad_preview(prod, precios)
    if unidad == "g":
        return cantidad
    peso_unitario = float(precios[prod["match"]].get("gramos_por_unidad", 0))
    return peso_unitario * cantidad


def cantidad_valida_preview(prod, precios):
    return cantidad_y_unidad_preview(prod, precios)[0] > 0


DATOS_POR_CATALOGO = ("pedidos", "gastos_sesion", "historico_guardado_sesion")

CONTACTOS = {
    "IVAN": "55 3497 6860",
    "MINISUPER DOS V": "220 647 7892",
    "DIEGO": "55 5056 2131",
}

# ============================
# Fuentes (busca en el sistema, fallback a default)
# ============================
def encontrar_fuente(nombres_posibles):
    """Busca una fuente entre varias rutas comunes en Linux/Mac/Windows."""
    rutas_busqueda = [
        "/usr/share/fonts/truetype/dejavu/",
        "/usr/share/fonts/dejavu/",
        "/usr/share/fonts/TTF/",
        "/Library/Fonts/",
        "/System/Library/Fonts/",
        "C:/Windows/Fonts/",
        "fonts/",
    ]
    for ruta in rutas_busqueda:
        for nombre in nombres_posibles:
            full = os.path.join(ruta, nombre)
            if os.path.exists(full):
                return full
    return None


FUENTE_BOLD = encontrar_fuente([
    "DejaVuSans-Bold.ttf",
    "DejaVuSansBold.ttf",
    "LiberationSans-Bold.ttf",
])
FUENTE_REG = encontrar_fuente([
    "DejaVuSans.ttf",
    "LiberationSans-Regular.ttf",
])

# ============================
# Session state inicial
# ============================
if "pedidos" not in st.session_state:
    st.session_state.pedidos = []
if "productos_actuales" not in st.session_state:
    st.session_state.productos_actuales = []
if "precios_dict" not in st.session_state:
    st.session_state.precios_dict = {}
if "costos_dict" not in st.session_state:
    st.session_state.costos_dict = {}
if "gastos_sesion" not in st.session_state:
    # Lista de dicts: {"contacto": "IVAN", "concepto": "...", "monto": 0.0}
    st.session_state.gastos_sesion = []
if "pegar_reset_count" not in st.session_state:
    # Contador que se incrementa para forzar reset de los widgets del tab Pegar
    st.session_state.pegar_reset_count = 0

# ============================
# Carga exclusiva de la hoja seleccionada
# ============================
def limpiar_valor(valor):
    """Conserva la convención decimal original, pero nunca inventa un cero."""
    import math
    try:
        numero = float(str(valor).replace("$", "").replace(",", ".").strip())
    except (ValueError, TypeError):
        raise ValueError(f"Importe no válido: {valor!r}") from None
    if not math.isfinite(numero) or numero < 0:
        raise ValueError(f"Importe no válido: {valor!r}")
    return numero


def _indice_encabezado(encabezados, candidatos):
    valores = [str(x).strip().upper() for x in encabezados]
    return next((i for i, valor in enumerate(valores) if valor in candidatos), None)


def catalogo_desde_filas(filas, modalidad, encabezados=None):
    config = CATALOGOS[modalidad]
    encabezados = encabezados or []
    col_unidad = _indice_encabezado(encabezados, {"UNIDAD", "UNIDAD_VENTA"})
    col_peso = _indice_encabezado(encabezados, {"GRAMOS_POR_UNIDAD", "PESO_POR_UNIDAD_G"})
    precios, costos = {}, {}
    for numero_fila, fila in enumerate(filas, start=2):
        col_nombre = config["producto"]
        nombre = str(fila[col_nombre]).strip().lower() if len(fila) > col_nombre else ""
        if not nombre:
            continue
        contexto = f"Hoja {config['hoja']}, fila {numero_fila}, producto {nombre}"
        if nombre in precios:
            raise ValueError(f"{contexto}: nombre duplicado.")
        if len(fila) <= max(config["costo"], config["precio"]):
            raise ValueError(f"{contexto}: falta costo o precio.")
        try:
            costo = limpiar_valor(fila[config["costo"]])
            precio = limpiar_valor(fila[config["precio"]])
            raw_unidad = str(fila[col_unidad]).strip().lower() if col_unidad is not None and len(fila) > col_unidad else ""
            unidad = {"pieza": "pz", "piezas": "pz", "costales": "costal", "g": "kg"}.get(raw_unidad, raw_unidad or "kg")
            if unidad not in UNIDADES_BASE:
                raise ValueError("UNIDAD debe ser kg, pz o costal")
            raw_peso = fila[col_peso] if col_peso is not None and len(fila) > col_peso else ""
            gramos_por_unidad = (1000.0 if unidad == "kg" else 0.0) if raw_peso in ("", None) else limpiar_valor(raw_peso)
            if unidad == "kg":
                gramos_por_unidad = 1000.0
        except ValueError as error:
            raise ValueError(f"{contexto}: {error}") from error
        precios[nombre] = {"precio_venta_kg": precio, "precio_unitario": precio,
                           "unidad_base": unidad, "gramos_por_unidad": gramos_por_unidad}
        costos[nombre] = {"costo_kg": costo, "costo_unitario": costo, "unidad_base": unidad}
    if not precios:
        raise ValueError(f"La hoja {config['hoja']} no contiene productos válidos desde la fila 2.")
    return precios, costos


def cargar_catalogo_gsheets(modalidad):
    """Lee solamente la pestaña elegida, sin caché ni fuentes alternativas."""
    config = CATALOGOS[modalidad]
    import gspread
    from google.oauth2.service_account import Credentials
    creds = Credentials.from_service_account_info(
        dict(st.secrets["gcp_service_account"]),
        scopes=["https://www.googleapis.com/auth/spreadsheets.readonly"],
    )
    client = gspread.authorize(creds)
    sheet = SheetsV8(client).worksheet(config["hoja"])
    valores = sheet.get_all_values(value_render_option="UNFORMATTED_VALUE")
    return catalogo_desde_filas(valores[1:], modalidad, valores[0] if valores else [])


# Cada lista conserva su propia sesión. Nunca copiar claves de acceso,
# eventos de botones ni formularios de autorización entre modalidades.
_ESTADO_LISTA = set(DATOS_POR_CATALOGO) | {
    "precios_dict", "costos_dict", "productos_actuales", "catalogo_cargado",
    "pegar_reset_count", "factura_reset_count", "pegar_preview_revision",
    "preview_pedidos", "factura_preview_pedidos", "opcion_fecha_pedido",
    "fecha_pedido_custom", "pegar_contacto", "texto_compra", "lista_compra",
    "compra_revision", "catalogo_seleccionados", "costos_masivos_texto",
    "catalogo_generado", "catalogo_revision_rubros", "compra_exportacion",
    "ultima_lectura_catalogo", "error_catalogo",
}


def _es_borrador_lista(k):
    if k in _ESTADO_LISTA or k.startswith(("texto_pegado_", "rapido_cliente_", "rapido_envio_", "pegar_envio_multi_")):
        return True
    return k.startswith("factura_") and any(t in k for t in (
        "_texto_pegado_", "_rapido_cliente_", "_pegar_contacto", "_opcion_fecha_pedido",
        "_fecha_pedido_custom", "_incremento_default", "_envio_default", "_comision_default"
    ))


def cambiar_catalogo_activo():
    estado = st.session_state
    anterior, nuevo = estado.get("catalogo_activo"), estado["selector_catalogo"]
    if anterior == nuevo:
        return
    sesiones = estado.setdefault("sesiones_catalogo", {})
    if anterior in CATALOGOS:
        sesiones[anterior] = {k: deepcopy(estado[k]) for k in list(estado) if _es_borrador_lista(k)}
    conservar = {"selector_catalogo", "catalogo_activo", "sesiones_catalogo",
                 "emisor_remision", "config_envio_negocios", "bluefy_ids_ya_enviados", "bluefy_ids_trabajo", "sat_puente_autorizado",
                 "sat_puente_trabajo", "sat_control_remoto_trabajo"}
    for k in list(estado):
        if k not in conservar and not k.startswith(("remision_emisor_", "copia_bluefy_")):
            del estado[k]
    estado["catalogo_activo"] = nuevo
    estado.update(sesiones.pop(nuevo, {}))
    if estado.get("catalogo_cargado") == nuevo:
        estado["catalogo_restaurado"] = True


def recargar_catalogo_activo(confirmar=False):
    estado = st.session_state
    modalidad = estado["catalogo_activo"]
    estado.pop("confirmar_recarga", None)
    try:
        precios, costos = cargar_catalogo_gsheets(modalidad)
    except Exception as error:
        estado["error_catalogo"] = str(error)
        return
    estado.pop("error_catalogo", None)
    cambio = precios != estado.get("precios_dict") or costos != estado.get("costos_dict")
    if cambio and not confirmar and any(estado.get(k) for k in ("preview_pedidos", "factura_preview_pedidos")):
        estado["confirmar_recarga"] = True
        return
    if cambio:
        for k in ("preview_pedidos", "factura_preview_pedidos", "catalogo_generado",
                  "compra_exportacion", "costos_masivos_preview"):
            estado.pop(k, None)
    estado.update(precios_dict=precios, costos_dict=costos, catalogo_cargado=modalidad,
                  ultima_lectura_catalogo=datetime.now(pytz.timezone(ZONA_HORARIA)).strftime("%d/%m %H:%M"))
    estado.pop("catalogo_restaurado", None)


# ============================
# Persistencia: Histórico en Google Sheets
# ============================
HEADERS_TICKETS = [
    "fecha", "cliente", "contacto", "telefono", "lleva_envio", "num_productos",
    "subtotal_costo", "subtotal_venta", "costo_envio", "descuento",
    "total_final", "utilidad", "id_ticket",
]
HEADERS_PRODUCTOS = [
    "fecha", "cliente", "contacto", "producto", "gramos", "costo", "venta",
    "unidad", "cantidad", "peso_equivalente_g", "precio_unitario", "id_ticket", "id_linea",
]
# Gastos: bitácora independiente. NO se mezcla con tickets/productos ni
# afecta utilidad, análisis de clientes ni resultados. Es solo un registro
# de "le debo X a este contacto" para llevar control de reembolsos.
HEADERS_GASTOS = [
    "fecha", "contacto", "concepto", "monto", "pagado",
]


def _abrir_spreadsheet():
    """Abre el spreadsheet con permisos de escritura."""
    import gspread
    from google.oauth2.service_account import Credentials
    creds = Credentials.from_service_account_info(
        dict(st.secrets["gcp_service_account"]),
        scopes=["https://www.googleapis.com/auth/spreadsheets"],
    )
    client = gspread.authorize(creds)
    return SheetsV8(client)



def _asegurar_columnas_unidades(ws):
    """Agrega encabezados al final de la hoja sin mover columnas ni fórmulas existentes."""
    filas = ws.get_all_values(value_render_option="UNFORMATTED_VALUE")
    encabezados = [str(v).strip() for v in filas[0]] if filas else []
    if not encabezados:
        raise ValueError("La hoja debe tener encabezados en la primera fila.")
    existentes = {x.upper() for x in encabezados}
    faltantes = [x for x in COLUMNAS_UNIDADES if x not in existentes]
    if faltantes:
        from gspread.utils import rowcol_to_a1
        inicio = max([len(encabezados)] + [len(fila) for fila in filas]) + 1
        ws.update(range_name=f"{rowcol_to_a1(1, inicio)}:{rowcol_to_a1(1, inicio + len(faltantes) - 1)}",
                  values=[faltantes])
        encabezados.extend([""] * (inicio - 1 - len(encabezados)))
        encabezados.extend(faltantes)
    return encabezados


def preparar_columnas_tres_catalogos():
    ss = _abrir_spreadsheet()
    resultado = {}
    for conf in CATALOGOS.values():
        hoja = conf["hoja"]
        encabezados = _asegurar_columnas_unidades(ss.worksheet(hoja))
        resultado[hoja] = [[h.strip().upper() for h in encabezados].index(c) + 1 for c in COLUMNAS_UNIDADES]
    ws = _obtener_o_crear_pestaña(ss, "HISTORICO_PRODUCTOS", HEADERS_PRODUCTOS)
    _asegurar_encabezados_historico(ws, HEADERS_PRODUCTOS)
    return resultado


def guardar_producto_en_hoja(modalidad, nombre, costo, precio, unidad="kg", gramos_por_unidad=0):
    """Guarda en la pestaña elegida y sólo publica precios releídos de Sheets."""
    if (modalidad != st.session_state.get("catalogo_activo")
            or modalidad != st.session_state.get("selector_catalogo")):
        raise ValueError("Cambió la lista seleccionada. Vuelve a abrir el formulario.")
    config = CATALOGOS[modalidad]
    nombre = str(nombre).strip()
    clave = nombre.lower()
    if not nombre:
        raise ValueError("Escribe el nombre del producto.")
    costo, precio = limpiar_valor(costo), limpiar_valor(precio)
    if unidad not in UNIDADES_BASE:
        raise ValueError("La unidad debe ser kg, pz o costal.")
    gramos_por_unidad = 1000.0 if unidad == "kg" else limpiar_valor(gramos_por_unidad)
    ss = _abrir_spreadsheet()
    ws = ss.worksheet(config["hoja"])
    encabezados = _asegurar_columnas_unidades(ws)
    filas = ws.get_all_values(value_render_option="UNFORMATTED_VALUE")
    if not filas or not any(str(v).strip() for v in filas[0]):
        raise ValueError("La hoja necesita sus encabezados en la fila 1 antes de agregar productos.")
    col = config["producto"]
    for numero, fila in enumerate(filas[1:], start=2):
        if len(fila) > col and str(fila[col]).strip().lower() == clave:
            raise ValueError(f"{nombre} ya existe en {config['hoja']}, fila {numero}. "
                "No se duplicó ni se cambiaron sus precios. Recarga la lista para usarlo.")

    # appendCells determina la última fila ocupada en el servidor, incluso con
    # huecos o fórmulas. No calcula una fila local que pueda sobrescribir datos.
    celdas = [{} for _ in range(max(len(encabezados), config["producto"] + 1, config["costo"] + 1, config["precio"] + 1))]
    celdas[col] = {"userEnteredValue": {"stringValue": nombre}}
    celdas[config["costo"]] = {"userEnteredValue": {"numberValue": costo}}
    celdas[config["precio"]] = {"userEnteredValue": {"numberValue": precio}}
    indices_headers = [str(h).strip().upper() for h in encabezados]
    celdas[indices_headers.index("UNIDAD")] = {"userEnteredValue": {"stringValue": unidad}}
    celdas[indices_headers.index("GRAMOS_POR_UNIDAD")] = {"userEnteredValue": {"numberValue": gramos_por_unidad}}
    try:
        ss.book(config["hoja"]).batch_update({"requests": [{"appendCells": {
            "sheetId": ws.id, "rows": [{"values": celdas}], "fields": "userEnteredValue",
        }}]})
    except Exception as error:
        raise RuntimeError("No se pudo confirmar el guardado en Google Sheets. "
            "Revisa los permisos de edición y recarga la hoja antes de reintentar; "
            "no se agregó un precio local.") from error

    # La escritura ya fue confirmada. Una falla de lectura posterior no debe
    # presentarse como un guardado fallido ni invitar a duplicar el producto.
    resultado = {"clave": clave, "hoja": config["hoja"], "sincronizado": False}
    try:
        filas = ws.get_all_values(value_render_option="UNFORMATTED_VALUE")
        precios, costos = catalogo_desde_filas(filas[1:], modalidad, filas[0])
        if clave not in precios:
            raise ValueError("El producto guardado todavía no aparece en la lectura.")
        numero = next(i for i, fila in enumerate(filas[1:], start=2)
            if len(fila) > col and str(fila[col]).strip().lower() == clave)
    except Exception as error:
        st.session_state["precios_dict"] = {}
        st.session_state["costos_dict"] = {}
        st.session_state["catalogo_cargado"] = None
        st.session_state.pop("catalogo_generado", None)
        resultado["aviso"] = (f"Producto guardado en {config['hoja']}, pero no se pudo actualizar "
            f"el catálogo: {error}. Corrige el problema y pulsa Cargar / Recargar catálogo. "
            "No vuelvas a registrar este producto.")
        return resultado
    st.session_state["precios_dict"] = precios
    st.session_state["costos_dict"] = costos
    st.session_state["catalogo_cargado"] = modalidad
    st.session_state.pop("error_catalogo", None)
    st.session_state.pop("catalogo_generado", None)
    resultado.update(sincronizado=True, fila=numero)
    return resultado


def actualizar_producto_existente(modalidad, nombre, unidad, gramos_por_unidad, costo, precio):
    """Edita una única fila existente; no duplica productos ni mueve otras columnas."""
    if modalidad != st.session_state.get("catalogo_activo"):
        raise ValueError("Cambió el catálogo activo. Recarga antes de editar.")
    if unidad not in UNIDADES_BASE:
        raise ValueError("Unidad de venta no válida.")
    costo, precio = limpiar_valor(costo), limpiar_valor(precio)
    gramos_por_unidad = (1000.0 if unidad == "kg" else limpiar_valor(gramos_por_unidad))
    ss = _abrir_spreadsheet()
    conf = CATALOGOS[modalidad]
    ws = ss.worksheet(conf["hoja"])
    encabezados = _asegurar_columnas_unidades(ws)
    filas = ws.get_all_values(value_render_option="UNFORMATTED_VALUE")
    candidatas = [numero for numero, fila in enumerate(filas[1:], start=2)
                  if len(fila) > conf["producto"] and str(fila[conf["producto"]]).strip().lower() == nombre.lower()]
    if len(candidatas) != 1:
        raise ValueError("El producto no se encontró exactamente una vez. No se hizo ninguna modificación.")
    fila_n = candidatas[0]
    from gspread.utils import rowcol_to_a1
    headers_mayus = [str(h).strip().upper() for h in encabezados]
    nuevos_valores = {
        conf["costo"] + 1: costo,
        conf["precio"] + 1: precio,
        headers_mayus.index("UNIDAD") + 1: unidad,
        headers_mayus.index("GRAMOS_POR_UNIDAD") + 1: gramos_por_unidad,
    }
    ws.batch_update([{"range": rowcol_to_a1(fila_n, col), "values": [[valor]]}
                     for col, valor in nuevos_valores.items()], value_input_option="USER_ENTERED")
    # Lectura verificada: si la red falla tras escribir, no invita a guardar dos veces.
    try:
        nuevas_filas = ws.get_all_values(value_render_option="UNFORMATTED_VALUE")
        precios, costos = catalogo_desde_filas(nuevas_filas[1:], modalidad, nuevas_filas[0])
    except Exception as error:
        st.session_state["catalogo_cargado"] = None
        raise RuntimeError("Se enviaron los cambios a Sheets, pero falló la verificación. "
                           "Recarga el catálogo antes de intentar otra edición.") from error
    st.session_state["precios_dict"] = precios
    st.session_state["costos_dict"] = costos
    st.session_state["catalogo_cargado"] = modalidad
    for clave in ("preview_pedidos", "factura_preview_pedidos", "catalogo_generado"):
        st.session_state.pop(clave, None)
    return fila_n


def formulario_nuevo_producto(clave_formulario, sugerencia=""):
    modalidad = st.session_state["catalogo_activo"]
    config = CATALOGOS[modalidad]
    st.caption(f"Se guardará en {modalidad} · hoja {config['hoja']}, "
        "en una fila nueva al final de los datos.")
    with st.form(f"alta_{modalidad}_{clave_formulario}", clear_on_submit=False):
        nombre = st.text_input("Nombre del producto", value=sugerencia)
        unidad = st.selectbox("Unidad de venta", UNIDADES_BASE,
            format_func=lambda v: {"kg": "Kilogramo", "pz": "Pieza", "costal": "Costal"}[v])
        st.caption("Las columnas originales de costo y precio representan ahora la unidad seleccionada.")
        costo = st.number_input("Costo por unidad ($)", min_value=0.0, step=1.0, format="%.2f")
        precio = st.number_input("Precio de venta por unidad ($)", min_value=0.0, step=1.0, format="%.2f")
        gramos_por_unidad = (st.number_input("Peso estimado de cada pieza/costal (g), opcional",
            min_value=0.0, step=100.0) if unidad != "kg" else 1000.0)
        enviar = st.form_submit_button(f"Guardar producto en {config['hoja']}")
    if not enviar:
        return None
    try:
        resultado = guardar_producto_en_hoja(modalidad, nombre, costo, precio, unidad, gramos_por_unidad)
    except Exception as error:
        st.error(str(error))
        return None
    if not resultado["sincronizado"]:
        st.warning(resultado["aviso"])
        st.stop()
    st.session_state["aviso_producto_guardado"] = (
        f"{nombre.strip()} guardado en {resultado['hoja']}, fila {resultado['fila']}. "
        "Catálogo actualizado desde esa hoja.")
    return resultado["clave"]


def formulario_producto_preview(prod, clave_formulario, clave_selector):
    sugerencia = re.sub(r"^\s*\d+(?:[.,]\d+)?\s*(?:costales?|piezas?|pzas?|pz)?\s*(?:de\s+)?", "", prod["descripcion_original"], flags=re.I).strip()
    nuevo = formulario_nuevo_producto(clave_formulario, sugerencia)
    if nuevo:
        prod["match"] = nuevo
        prod["omitido"] = False
        # El widget ya se dibujó en esta pasada; recrearlo evita un valor anterior.
        st.session_state.pop(clave_selector, None)
        st.rerun()


def _asegurar_encabezados_historico(ws, headers):
    primera_fila = ws.row_values(1)
    if not primera_fila:
        ws.update("A1", [headers])
        return list(headers)
    faltantes = [c for c in headers if c not in primera_fila]
    if faltantes:
        from gspread.utils import rowcol_to_a1
        if ws.col_count < len(primera_fila) + len(faltantes):
            ws.add_cols(len(primera_fila) + len(faltantes) - ws.col_count)
        pos = len(primera_fila) + 1
        ws.update(range_name=rowcol_to_a1(1, pos), values=[faltantes])
        primera_fila.extend(faltantes)
    return primera_fila


def _ordenar_fila_historico(headers_reales, headers, valores):
    datos = dict(zip(headers, valores))
    return [datos.get(h, "") for h in headers_reales]


def _obtener_o_crear_pestaña(spreadsheet, nombre, headers):
    """Devuelve la pestaña; si no existe la crea con los headers indicados."""
    try:
        ws = spreadsheet.worksheet(nombre)
    except __import__("gspread").exceptions.WorksheetNotFound:
        ws = spreadsheet.add_worksheet(title=nombre, rows=1000, cols=len(headers))
        ws.append_row(headers)
    return ws


def _filas_historico_pendientes(ws, columnas, headers, esperadas, clave):
    """Lectura directa, sin caché: verifica identidad, valores y duplicados."""
    from math import isclose
    filas = ws.get_all_values(value_render_option="UNFORMATTED_VALUE")
    if not filas or filas[0] != columnas:
        raise RuntimeError(f"Cambió la estructura de {ws.title}; no se puede verificar.")
    idx = columnas.index(clave)
    esperadas_por_id = {f[headers.index(clave)]: f for f in esperadas}
    if len(esperadas_por_id) != len(esperadas):
        raise RuntimeError("Identificadores repetidos en los pedidos locales.")
    vistas = {}
    for fila in filas[1:]:
        identificador = fila[idx] if len(fila) > idx else ""
        if identificador in esperadas_por_id:
            if identificador in vistas:
                raise RuntimeError(f"Duplicado detectado en {ws.title}: {identificador}.")
            vistas[identificador] = fila
    pendientes = []
    def iguales(a, b):
        if isinstance(b, (int, float)):
            try:
                return isclose(float(a), float(b), rel_tol=0, abs_tol=0.0000001)
            except (TypeError, ValueError):
                return False
        return str(a) == str(b)
    for identificador, esperada in esperadas_por_id.items():
        if identificador not in vistas:
            pendientes.append(_ordenar_fila_historico(columnas, headers, esperada))
            continue
        real = vistas[identificador]
        for header, valor in zip(headers, esperada):
            i = columnas.index(header)
            if not iguales(real[i] if i < len(real) else "", valor):
                raise RuntimeError(f"Registro existente distinto en {ws.title} ({identificador}, {header}). No se duplicó ni sobrescribió.")
    # Detecta líneas sobrantes de un ticket conocido (por ejemplo, si se editó).
    if clave == "id_linea":
        ids_ticket = {f[headers.index("id_ticket")] for f in esperadas}
        j = columnas.index("id_ticket")
        for fila in filas[1:]:
            if len(fila) > j and fila[j] in ids_ticket and (len(fila) <= idx or fila[idx] not in esperadas_por_id):
                raise RuntimeError(f"Línea adicional inesperada en {ws.title}. Revisa el ticket antes de continuar.")
    return pendientes


def guardar_pedidos_en_historico(pedidos):
    """Escritura atómica en ambas hojas y comprobación posterior sin caché."""
    if not pedidos:
        return 0, 0
    try:
        ss = _abrir_spreadsheet()
        ws_tickets = _obtener_o_crear_pestaña(ss, "HISTORICO_TICKETS", HEADERS_TICKETS)
        ws_productos = _obtener_o_crear_pestaña(ss, "HISTORICO_PRODUCTOS", HEADERS_PRODUCTOS)
        cols_tickets = _asegurar_encabezados_historico(ws_tickets, HEADERS_TICKETS)
        cols_productos = _asegurar_encabezados_historico(ws_productos, HEADERS_PRODUCTOS)
        fecha_ahora = datetime.now(pytz.timezone(ZONA_HORARIA)).strftime("%Y-%m-%d %H:%M")

        filas_tickets = []
        filas_productos = []

        for p in pedidos:
            # Si el pedido fue marcado con fecha pasada, usar esa. Si no, usar ahora.
            fecha_p = p.setdefault("_historico_fecha", p.get("fecha_custom") or fecha_ahora)
            id_ticket = p.setdefault("_historico_id", uuid4().hex)

            filas_tickets.append([
                fecha_p,
                p["cliente"],
                p["contacto"],
                p.get("telefono", ""),
                "Sí" if p["lleva_envio"] else "No",
                len(p["productos"]),
                round(p["subtotal_costo"], 2),
                round(p["subtotal_venta"], 2),
                round(p["costo_envio"], 2),
                round(p.get("descuento", 0.0), 2),
                round(p["nuevo_total"], 2),
                round(p["utilidad"], 2), id_ticket,
            ])

            for numero, linea in enumerate(p["productos"], 1):
                nombre, gramos, costo, venta = linea
                unidad = unidad_visual_linea(linea)
                cantidad = cantidad_linea(linea)
                cantidad_tarifa = gramos / 1000 if unidad in ("g", "kg") else cantidad
                filas_productos.append([
                    fecha_p, p["cliente"], p["contacto"], nombre,
                    round(gramos, 4), round(costo, 2), round(venta, 2),
                    unidad, cantidad, round(gramos, 4),
                    round(venta / cantidad_tarifa, 4) if cantidad_tarifa else 0,
                    id_ticket, f"{id_ticket}:{numero}",
                ])

        grupos = [(ws_tickets, cols_tickets, HEADERS_TICKETS, filas_tickets, "id_ticket"),
                  (ws_productos, cols_productos, HEADERS_PRODUCTOS, filas_productos, "id_linea")]
        def comprobar():
            return [_filas_historico_pendientes(*grupo) for grupo in grupos]
        def celda(v):
            return {"userEnteredValue": {"numberValue": v} if isinstance(v, (int, float)) else {"stringValue": str(v)}} if v != "" else {}
        pendientes = comprobar()
        solicitudes = [{"appendCells": {"sheetId": grupo[0].id,
                         "rows": [{"values": [celda(v) for v in fila]} for fila in faltantes],
                         "fields": "userEnteredValue"}}
                        for grupo, faltantes in zip(grupos, pendientes) if faltantes]
        error_escritura = None
        if solicitudes:
            try:
                ss.book("HISTORICO_TICKETS").batch_update({"requests": solicitudes})
            except Exception as error:
                error_escritura = error
        # Incluso si la respuesta de escritura se perdió, intentar confirmar leyendo.
        try:
            faltan_t, faltan_p = comprobar()
        except Exception as error:
            raise RuntimeError(f"No se pudo verificar el guardado: {error}. Conserva la sesión y vuelve a verificar.") from error
        if faltan_t or faltan_p:
            raise RuntimeError(f"Guardado no confirmado: faltan {len(faltan_t)} tickets y {len(faltan_p)} líneas de productos. "
                               "Conserva la sesión y pulsa nuevamente para comprobar y completar únicamente lo faltante."
                               + (f" Detalle: {error_escritura}" if error_escritura else ""))
        return len(filas_tickets), len(filas_productos)
    except Exception as e:
        return None, str(e)


@st.cache_data(ttl=120, show_spinner="Cargando histórico...")
def cargar_historico():
    """Carga el histórico completo desde Google Sheets.
    Devuelve (df_tickets, df_productos) como pandas DataFrames."""

    def parsear_dinero(valor):
        """Parsea un valor monetario que puede venir en varios formatos:
        - float Python: 1154.42 → 1154.42
        - int Python: 1154 → 1154.0
        - string '1154.42' (punto decimal) → 1154.42
        - string '1,154.42' (coma miles + punto decimal) → 1154.42
        - string '$1,154.42' (con prefijo) → 1154.42
        - string '1154,42' (coma decimal estilo MX, sin separador miles) → 1154.42
        - vacío / None → 0.0
        """
        if valor is None or valor == "":
            return 0.0
        # Si ya es número, regresar directo
        if isinstance(valor, (int, float)):
            return float(valor)
        # Es string
        s = str(valor).replace("$", "").strip()
        if not s:
            return 0.0
        # Caso 1: contiene tanto coma como punto → coma es separador de miles
        if "," in s and "." in s:
            s = s.replace(",", "")
            try:
                return float(s)
            except ValueError:
                return 0.0
        # Caso 2: solo coma → es separador decimal estilo MX
        if "," in s and "." not in s:
            s = s.replace(",", ".")
            try:
                return float(s)
            except ValueError:
                return 0.0
        # Caso 3: solo punto o solo dígitos
        try:
            return float(s)
        except ValueError:
            return 0.0

    try:
        ss = _abrir_spreadsheet()

        def hoja_a_df(ws_name, headers_default):
            """Lee una pestaña como strings literales (sin parseo automático)."""
            try:
                ws = ss.worksheet(ws_name)
                valores = ws.get_all_values()
            except Exception:
                return pd.DataFrame(columns=headers_default)
            if not valores or len(valores) < 2:
                return pd.DataFrame(columns=headers_default)
            headers = list(valores[0])
            filas = [list(f) for f in valores[1:]]
            ancho = max([len(headers)] + [len(f) for f in filas])
            headers += [f"columna_extra_{i}" for i in range(len(headers) + 1, ancho + 1)]
            filas = [fila + [""] * (ancho - len(fila)) for fila in filas]
            return pd.DataFrame(filas, columns=headers)

        df_t = hoja_a_df("HISTORICO_TICKETS", HEADERS_TICKETS)
        df_p = hoja_a_df("HISTORICO_PRODUCTOS", HEADERS_PRODUCTOS)

        # Normalizar montos del histórico de tickets
        columnas_dinero_t = [
            "subtotal_costo", "subtotal_venta", "costo_envio",
            "descuento", "total_final", "utilidad",
        ]
        for col in columnas_dinero_t:
            if col in df_t.columns:
                df_t[col] = df_t[col].apply(parsear_dinero)

        # num_productos es entero
        if "num_productos" in df_t.columns:
            df_t["num_productos"] = pd.to_numeric(
                df_t["num_productos"], errors="coerce"
            ).fillna(0).astype(int)

        # Productos: costo y venta son dinero, gramos es entero
        for col in ["costo", "venta"]:
            if col in df_p.columns:
                df_p[col] = df_p[col].apply(parsear_dinero)
        if "gramos" in df_p.columns:
            df_p["gramos"] = pd.to_numeric(df_p["gramos"], errors="coerce").fillna(0)
        if "unidad" not in df_p.columns:
            df_p["unidad"] = "g"
        else:
            df_p["unidad"] = df_p["unidad"].replace("", "g").fillna("g")
        if "cantidad" not in df_p.columns:
            df_p["cantidad"] = df_p["gramos"]
        else:
            df_p["cantidad"] = pd.to_numeric(df_p["cantidad"], errors="coerce").fillna(df_p["gramos"])
        if "peso_equivalente_g" not in df_p.columns:
            df_p["peso_equivalente_g"] = df_p["gramos"]

        if "fecha" in df_t.columns:
            df_t["fecha_dt"] = pd.to_datetime(df_t["fecha"], errors="coerce")
        if "fecha" in df_p.columns:
            df_p["fecha_dt"] = pd.to_datetime(df_p["fecha"], errors="coerce")

        return df_t, df_p
    except Exception as e:
        return None, str(e)



# ============================
# Cálculo de totales
# ============================
def calcular_linea_catalogo(nombre, cantidad, precios, costos, unidad=None):
    """Tarifa siempre por unidad BASE; los gramos no se convierten a piezas."""
    from decimal import Decimal, ROUND_HALF_UP
    base = unidad_base_producto(nombre, precios)
    unidad = unidad or ("g" if base == "kg" else base)
    if (base == "kg" and unidad not in ("g", "kg")) or (base != "kg" and unidad != base):
        raise ValueError(f"{nombre}: la hoja define {base}, no {unidad}.")
    cantidad_dec = Decimal(str(cantidad))
    factor = (cantidad_dec / 1000 if unidad == "g" else cantidad_dec)
    venta = Decimal(str(precios[nombre]["precio_unitario"]))
    costo = Decimal(str(costos[nombre]["costo_unitario"]))
    if any(not x.is_finite() or x < 0 for x in (cantidad_dec, venta, costo)):
        raise ValueError("Cantidad, costo y precio deben ser finitos y no negativos.")
    gramos_equivalentes = (cantidad_dec if unidad == "g" else
        cantidad_dec * 1000 if unidad == "kg" else
        cantidad_dec * Decimal(str(precios[nombre].get("gramos_por_unidad", 0))))
    def redondear(x):
        return float(x.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))
    return LineaProducto(nombre.title(), float(gramos_equivalentes), redondear(factor * costo),
                         redondear(factor * venta), unidad=unidad, cantidad=float(cantidad_dec))


def lineas_desde_preview(productos, precios, costos):
    lineas = []
    for p in productos:
        if not p.get("omitido") and p.get("match") in precios and p.get("match") in costos:
            cantidad, unidad = cantidad_y_unidad_preview(p, precios)
            if cantidad > 0:
                lineas.append(calcular_linea_catalogo(p["match"], cantidad, precios, costos, unidad))
    return lineas


def producto_pendiente_preview(prod, precios, costos):
    return not prod.get("omitido", False) and (
        prod.get("match") not in precios or prod.get("match") not in costos
        or not cantidad_valida_preview(prod, precios))


def seleccionar_producto_preview(prod, opciones, clave):
    if clave not in st.session_state:
        st.session_state[clave] = ("(omitir)" if prod.get("omitido") else
            prod["match"] if prod["match"] in opciones else "Producto no encontrado")
    return st.selectbox("Mapear a", opciones, key=clave, label_visibility="collapsed")


def editar_cantidad_preview(prod, clave, precios):
    nombre = prod.get("match")
    base = unidad_base_producto(nombre, precios)
    unidad = "g" if base == "kg" else base
    widget_key = f"{clave}_{unidad}"
    if widget_key not in st.session_state:
        # Al cambiar el producto mapeado a otra unidad, rescatar el valor original
        # de los paréntesis, nunca convertir el peso estimado en piezas.
        if prod.get("cantidad_parentesis", 0) > 0:
            inicial = float(prod["cantidad_parentesis"])
        elif unidad == "g":
            inicial = float(prod.get("gramos", 0))
        else:
            inicial = float(prod.get("cantidad_explicita", 0) or prod.get("cantidad", 0))
        st.session_state[widget_key] = inicial
    nueva = st.number_input(unidad, min_value=0.0,
        step=10.0 if unidad == "g" else 1.0, key=widget_key, label_visibility="collapsed")
    prod["unidad"] = unidad
    if unidad == "g":
        prod["gramos"] = nueva
    else:
        prod["cantidad"] = nueva
        prod["gramos"] = float(precios.get(nombre, {}).get("gramos_por_unidad", 0)) * nueva
    return nueva


def preview_texto_cantidad(prod, precios):
    cantidad, unidad = cantidad_y_unidad_preview(prod, precios)
    return f"{cantidad:g} {unidad}"


def construir_producto_preview(desc, gramos, catalogo_keys, precios, origen_cantidad="parentesis"):
    """Interpreta el número recibido según la UNIDAD del producto en Sheets.

    El parser anterior extrae el valor entre paréntesis (o los gramos finales).
    Esa cantidad NO es necesariamente un peso: para pz/costal es el número de
    unidades; para kg representa gramos. La descripción sirve para encontrar
    el producto, no para decidir en qué unidad se cobra.
    """
    original = str(desc).strip()
    limpio = original
    unidad_detectada = None
    cantidad_explicita = 0.0

    # Ejemplos: "5pz de lechuga", "2 costales de papa", "1 pieza apio".
    # El nombre de producto se limpia antes de buscar coincidencias.
    expresion_unidad = re.match(
        r"^\s*(\d+(?:[.,]\d+)?)\s*(costales?|piezas?|pzas?|pz)\b\s*(?:de\s+)?",
        limpio, flags=re.I)
    if expresion_unidad:
        unidad_detectada = ("costal" if expresion_unidad.group(2).lower().startswith("costal") else "pz")
        cantidad_explicita = float(expresion_unidad.group(1).replace(",", "."))
        limpio = limpio[expresion_unidad.end():].strip()
    else:
        # "1 de papa (500)" y "2 de jitomate (2000)".
        # El número inicial no sustituye los gramos de un producto por kg.
        expresion_numero = re.match(r"^\s*(\d+(?:[.,]\d+)?)\s+de\s+", limpio, flags=re.I)
        if expresion_numero:
            cantidad_explicita = float(expresion_numero.group(1).replace(",", "."))
            limpio = limpio[expresion_numero.end():].strip()

    # Se respeta tanto el catálogo exacto como los aliases ya conocidos.
    # Evita que un alias "papa blanca" impida encontrar una fila llamada "papa".
    match = resolver_clave_catalogo(limpio, catalogo_keys) or buscar_match_catalogo(limpio, catalogo_keys)
    cantidad_parentesis = float(gramos or 0) if origen_cantidad == "parentesis" else 0.0
    cantidad = 0.0
    # Un número final SIN paréntesis sigue siendo un peso legacy, no piezas.
    gramos_efectivos = float(gramos or 0)
    aviso = None

    if match in precios:
        base = unidad_base_producto(match, precios)
        if base == "kg":
            # Compatibilidad: 2 kg de jitomate sin paréntesis => 2000 g.
            if not gramos_efectivos:
                peso = re.search(r"(?:^|\s)(\d+(?:[.,]\d+)?)\s*(kg|kilos?|g|gramos?)\b", original, flags=re.I)
                if peso:
                    medida = peso.group(2).lower()
                    gramos_efectivos = float(peso.group(1).replace(",", ".")) * (1000 if medida.startswith("k") else 1)
        else:
            # Prioridad absoluta al número entre paréntesis. Si no existe,
            # se usa la cantidad escrita antes de "pz" o "costal".
            cantidad = cantidad_parentesis if cantidad_parentesis > 0 else cantidad_explicita
        if unidad_detectada is not None and unidad_detectada != base:
            aviso = (f"El pedido dice {unidad_detectada}, pero el producto en Google Sheets "
                     f"está registrado por {base}. Se utilizará la unidad de la hoja.")
        elif (base != "kg" and cantidad_parentesis > 0 and cantidad_explicita > 0
              and abs(cantidad_parentesis - cantidad_explicita) > 0.000001):
            aviso = (f"Hay dos cantidades distintas ({cantidad_explicita:g} en el texto y "
                     f"{cantidad_parentesis:g} entre paréntesis). Se utilizará "
                     f"({cantidad_parentesis:g}) conforme al catálogo.")

    return {"descripcion_original": original, "gramos": gramos_efectivos,
            "cantidad": cantidad, "cantidad_parentesis": cantidad_parentesis,
            "cantidad_explicita": cantidad_explicita, "unidad_detectada": unidad_detectada,
            "match": match, "aviso_unidad": aviso}


def tarifa_envio_actual():
    if st.session_state.get("catalogo_activo") == "MAYOREO":
        return float(st.session_state.get("config_envio_negocios", COSTO_ENVIO))
    return float(COSTO_ENVIO)


def resolver_envio(gramos, lleva_envio, modalidad, tarifa):
    """El límite es estricto: 35 kg pagan; más de 35 kg no pagan en negocios."""
    from decimal import Decimal, ROUND_HALF_UP
    peso = sum((Decimal(str(g)) for g in gramos), Decimal(0)) / 1000
    importe = Decimal(str(tarifa))
    if not peso.is_finite() or peso < 0 or not importe.is_finite() or importe < 0:
        raise ValueError("Peso y tarifa de envío deben ser finitos y no negativos.")
    gratis = bool(lleva_envio and modalidad == "MAYOREO" and peso > UMBRAL_ENVIO_GRATIS_KG)
    cobro = importe if lleva_envio and not gratis else Decimal(0)
    return float(cobro.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)), gratis, float(peso)


def totales_pedido(pedido, descuento=None):
    """Usa la tarifa guardada del pedido, aunque se cambie la configuración."""
    return calcular_totales(pedido["productos"],
        pedido["lleva_envio"] and pedido.get("tipo") != "factura",
        pedido.get("descuento", 0.0) if descuento is None else descuento,
        modalidad=pedido.get("catalogo_origen", "MENUDEO"),
        tarifa_envio=pedido.get("tarifa_envio", COSTO_ENVIO))


def calcular_totales(productos, lleva_envio, descuento=0.0, modalidad=None, tarifa_envio=None):
    from decimal import Decimal, ROUND_HALF_UP
    def dinero(valor):
        return Decimal(str(valor)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    subtotal_costo = sum((dinero(p[2]) for p in productos), Decimal(0))
    subtotal_venta = sum((dinero(p[3]) for p in productos), Decimal(0))
    modalidad = modalidad or st.session_state.get("catalogo_activo", "MENUDEO")
    tarifa_envio = tarifa_envio_actual() if tarifa_envio is None else tarifa_envio
    importe_envio, envio_gratis, peso_kg = resolver_envio(
        (p[1] for p in productos), lleva_envio, modalidad, tarifa_envio)
    costo_envio = dinero(importe_envio)
    total_venta = subtotal_venta + costo_envio
    nuevo_total = total_venta - dinero(descuento)
    utilidad = nuevo_total - subtotal_costo
    utilidad_pct = float(utilidad / subtotal_costo * 100) if subtotal_costo > 0 else 0
    subtotal_costo, subtotal_venta, costo_envio, total_venta, nuevo_total, utilidad = map(
        float, (subtotal_costo, subtotal_venta, costo_envio, total_venta, nuevo_total, utilidad))
    return {
        "subtotal_costo": subtotal_costo,
        "subtotal_venta": subtotal_venta,
        "costo_envio": costo_envio,
        "tarifa_envio": float(tarifa_envio),
        "catalogo_origen": modalidad,
        "envio_gratis": envio_gratis,
        "peso_kg": peso_kg,
        "total_venta": total_venta,
        "nuevo_total": nuevo_total,
        "utilidad": utilidad,
        "utilidad_pct": utilidad_pct,
    }


# ============================
# Generación del ticket PNG (en memoria, sin escribir a disco)
# ============================

# Factura: importes internos, integrados en las líneas de producto.
def calcular_productos_factura(lineas, envio=0.0, comision=0.0, modalidad=None):
    """Costo y venta unitarios; prorratea envío/comisión sin deformar unidades."""
    from decimal import Decimal, ROUND_HALF_UP, ROUND_FLOOR
    def numero(v):
        x = Decimal(str(v))
        if not x.is_finite() or x < 0:
            raise ValueError("Importes y cantidades deben ser finitos y no negativos.")
        return x
    def centavos(x):
        return int((x * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
    bases, costos, pesos, cantidades, unidades = [], [], [], [], []
    for linea in lineas:
        unidad = linea.get("unidad", "g")
        cantidad = numero(linea.get("cantidad", linea.get("gramos", 0)))
        if cantidad <= 0:
            raise ValueError("Cada producto requiere una cantidad mayor que cero.")
        factor = cantidad / 1000 if unidad == "g" else cantidad
        gramos = (cantidad if unidad == "g" else cantidad * 1000 if unidad == "kg"
            else cantidad * numero(linea.get("gramos_por_unidad", 0)))
        tasa = numero(linea.get("incremento_pct", 0)) / 100
        if tasa >= 1:
            raise ValueError("Impuestos deben ser menores que 100%.")
        costo_base = factor * numero(linea.get("costo_kg", 0))
        ajustado = centavos(costo_base / (1 - tasa))
        aumento = ajustado - centavos(costo_base)
        costos.append(ajustado)
        bases.append(centavos(factor * numero(linea.get("precio_kg", 0))) + aumento)
        pesos.append(gramos)
        cantidades.append(cantidad)
        unidades.append(unidad)
    modalidad = modalidad or st.session_state.get("catalogo_activo", "MENUDEO")
    envio_aplicado, _, _ = resolver_envio(pesos, True, modalidad, numero(envio))
    extras = centavos(numero(envio_aplicado)) + centavos(numero(comision))
    if not lineas:
        if extras:
            raise ValueError("Agrega productos antes de distribuir cargos.")
        return []
    cuotas = [Decimal(extras) / len(lineas)] * len(lineas)
    reparto = [int(x.to_integral_value(rounding=ROUND_FLOOR)) for x in cuotas]
    for i in range(extras - sum(reparto)):
        reparto[i] += 1
    return [LineaProducto(linea["nombre"], float(pesos[i]), costos[i] / 100,
            (bases[i] + reparto[i]) / 100, unidad=unidades[i], cantidad=float(cantidades[i]))
            for i, linea in enumerate(lineas)]


def mostrar_resumen_factura(productos):
    st.dataframe(pd.DataFrame([{
        "Producto": p[0], "Cantidad": cantidad_linea(p), "Unidad": unidad_visual_linea(p),
        "Costo ajustado ($)": p[2], "Precio unitario final": etiqueta_precio_unitario(p),
        "Venta final ($)": p[3], "Utilidad ($)": round(p[3] - p[2], 2)}
        for p in productos]), use_container_width=True, hide_index=True)
    totales = calcular_totales(productos, False)
    a, b, c = st.columns(3)
    a.metric("Costo ajustado", f"${totales['subtotal_costo']:,.2f}")
    b.metric("Venta final", f"${totales['nuevo_total']:,.2f}")
    c.metric("Utilidad", f"${totales['utilidad']:,.2f}")


def _hora_ticket_cdmx(fecha, ahora=None):
    zona = pytz.timezone(ZONA_HORARIA)
    instante = (ahora or datetime.now(zona)).astimezone(zona)
    return {"fecha_custom": f"{fecha:%Y-%m-%d} {instante:%H:%M}",
            "fecha_emision": instante.strftime("%Y-%m-%d %H:%M")}


def _fecha_solicitud_mx(valor):
    try:
        origen = datetime.strptime(valor, "%Y-%m-%dT%H:%M:%SZ")
        return pytz.utc.localize(origen).astimezone(pytz.timezone(ZONA_HORARIA)).strftime("%d/%m/%Y %H:%M CDMX")
    except (ValueError, TypeError):
        return str(valor or "")


def _alta_cliente_fiscal(ss, datos):
    ws = ss.worksheet(CLIENTES_FACTURA_HOJA)
    tabla = ws.get_all_values(value_render_option="FORMATTED_VALUE")
    actuales = _cf_parsear_filas(tabla)
    fila = [str(v).strip() for v in datos]
    if len(fila) != 9 or not all(fila) or any(v.startswith(("=", "+", "-", "@")) or "\n" in v for v in fila):
        raise ValueError("Completa los datos del cliente. No se admiten fórmulas.")
    fila[1] = fila[1].upper()
    nuevo = _cf_parsear_filas([tabla[0], fila])[0]
    if nuevo["errores"]:
        raise ValueError(" · ".join(nuevo["errores"]))
    def coincide(r):
        return r["rfc"] == nuevo["rfc"] and r["normalizado"] == nuevo["normalizado"]
    if any(coincide(r) for r in actuales):
        raise ValueError("Este nombre y RFC ya existen. Selecciona el registro existente.")
    _cf_leer_base.clear()
    try:
        ws.append_row(fila, value_input_option="RAW", insert_data_option="INSERT_ROWS", table_range="A:I")
        verificados = _cf_parsear_filas(ws.get_all_values(value_render_option="FORMATTED_VALUE"))
        filas = [r for r in verificados if coincide(r)]
        if len(filas) != 1 or _cf_datos_para_robot(filas[0]) != _cf_datos_para_robot(nuevo):
            raise ValueError("Lectura distinta")
    except Exception as exc:
        raise RuntimeError("Alta sin confirmar. Consulta Clientes_Factura antes de reintentar.") from exc
    finally:
        _cf_leer_base.clear()


def _form_cliente_sat():
    with st.expander("Registrar cliente fiscal", expanded=_ruta_sat=="cliente"):
        st.caption("Se guarda en Clientes_Factura. Verifica los datos con el cliente antes de guardar.")
        with st.form("alta_cliente_fiscal_v81", clear_on_submit=False):
            nombre = st.text_input("Cliente o nombre comercial")
            rfc = st.text_input("RFC del receptor", max_chars=13)
            razon = st.text_input("Nombre o razón social fiscal")
            cp = st.text_input("Código postal fiscal", max_chars=5)
            regimen = st.text_input("Régimen fiscal del receptor")
            forma = st.text_input("Forma de pago")
            metodo = st.selectbox("Método de pago", ["", "PUE", "PPD"])
            uso = st.text_input("Uso del CFDI")
            st.caption("Moneda MXN")
            guardar = st.form_submit_button("Guardar cliente en el catálogo")
        if guardar:
            try:
                _alta_cliente_fiscal(_abrir_spreadsheet(), [nombre,rfc,razon,cp,regimen,forma,metodo,"MXN",uso])
            except Exception as exc:
                st.error(str(exc))
            else:
                st.success("Cliente registrado. Selecciona el receptor en Nueva factura.")


def _zip_cfdi(documentos, trabajo):
    salida = io.BytesIO()
    with zipfile.ZipFile(salida, "w", zipfile.ZIP_DEFLATED) as z:
        for tipo in ("XML", "PDF"):
            datos = documentos[tipo]["bytes"]
            sat_cola._validar_archivo_fiscal(tipo, datos)
            if tipo == "PDF" and b"%%EOF" not in datos[-2048:]:
                raise ValueError("PDF incompleto")
            z.writestr(f"CFDI_{trabajo[:12]}.{tipo.lower()}", datos)
    return salida.getvalue()


def _entregar_documentos(documentos, trabajo):
    if not {"XML","PDF"} <= documentos.keys():
        return
    try:
        contenido = _zip_cfdi(documentos, trabajo)
    except Exception:
        st.warning("Documentos incompletos. Revisa los archivos en el SAT.")
        return
    st.download_button("Descargar XML y PDF juntos", contenido, file_name=f"CFDI_{trabajo[:12]}.zip",
                       mime="application/zip",key="zip_cfdi_"+trabajo)
    st.caption("Los agentes V8.1 solo adjuntan documentos al grupo CA configurado. Verifica la entrega en WhatsApp antes de reenviar.")
    with st.expander("Reenviar al grupo CA"):
        st.caption("Con el agente conectado, envía este comando desde el grupo CA. No vuelvas a timbrar.")
        st.code(f"!reenviar {trabajo[:12]} CONFIRMAR",language=None)


def control_vista(ss, jid, accion):
    """Dos transiciones reversibles. No emite, elimina ni libera reservas."""
    import re
    import sat_coord
    if not re.fullmatch('[0-9a-f]{32}',jid) or accion not in ('PAUSAR','REANUDAR'):
        raise ValueError("Acción no permitida.")
    lock = sat_coord.bloqueo(ss)
    if not lock or lock['job'] != jid:
        raise ValueError("No hay sesión reservada para esta solicitud.")
    if not any(r['active'] and r['instance']==lock['instance'] and r['role']==lock['role']
               and r['job']==jid for r in sat_coord.estado(ss)):
        raise ValueError("El equipo propietario no tiene una sesión activa confirmada.")
    ws=ss.worksheet("Sat_Cola")
    celda=ws.find(jid,in_column=1)
    if not celda: raise ValueError("No existe la solicitud.")
    fila=ws.row_values(celda.row)
    origen='REVISION_MOVIL' if accion=='PAUSAR' else 'VISTA_PAUSADA'
    if len(fila)<8 or fila[0]!=jid or fila[2]!=origen or fila[4] or "V8.1" not in fila[6]:
        raise ValueError("Actualiza el estado. Acción incompatible, pendiente o agente anterior.")
    ws.update_cell(celda.row,5,accion)


def _solicitudes_filtradas(historial, texto):
    q = texto.strip().casefold()
    return [r for r in historial if r.get("id") and (not q or
        any(q in str(r.get(k,"")).casefold() for k in ("folio","cliente","id","estado")) or
        q in _fecha_solicitud_mx(r.get("creado")).casefold())]


def _evitar_duplicado_sat(ss, paquete):
    folio = paquete["pedido"].get("folio_remision","").strip()
    if not folio:
        raise ValueError("Falta el folio de remisión.")
    for fila in sat_cola.recientes(ss,maximo=2**31-1):
        if fila["folio"]==folio and fila["estado"]!="CANCELADO":
            raise ValueError("Ya existe la solicitud "+fila["id"][:12]+" para este folio. Abre Seguimiento y verifica su estado antes de continuar.")


def _panel_solicitud_v81(estado, jid):
    fase = estado["estado"]
    st.caption(f"Solicitud {jid[:12]} · Actualizada {_fecha_solicitud_mx(estado.get('actualizado'))}")
    if fase in ("BORRADOR_GUARDADO_REINICIO","CERRADO_SIN_BORRAR","CERRADO_SIN_XML","FINALIZADO_PDF_PENDIENTE","CANCELACION_NO_CONFIRMADA"):
        st.warning("Revisa primero el portal SAT. No crees otra captura ni repitas el sellado sin verificar el estado.")
    if fase in ("BORRADOR_GUARDADO_REINICIO","CERRADO_SIN_BORRAR"):
        st.info("La sesión original terminó. Retoma el borrador en Comprobantes no certificados con el mismo emisor y verifica su ID.")
    if fase in ("FINALIZADO","FINALIZADO_PDF_PENDIENTE","CERRADO_SIN_XML","RESULTADO_SELLO","BORRADOR_GUARDADO_REINICIO","CERRADO_SIN_BORRAR","CANCELACION_NO_CONFIRMADA"):
        with st.expander("Recuperación y cancelación en el SAT"):
            st.write("Para recuperar un CFDI emitido, consulta su UUID en el portal. Para cancelarlo, solicita la cancelación con el motivo correspondiente y conserva el acuse. Comprueba el estado final antes de darlo por cancelado.")
            st.link_button("Abrir Factura electrónica del SAT", "https://www.sat.gob.mx/portal/public/tramites/factura-electronica")
    if fase == "VISTA_PAUSADA":
        st.info("Para borrar este borrador, reanuda la vista y confirma el identificador en Eliminar. La pausa no cancela el pedido.")
    if fase in ("REVISION_MOVIL","VISTA_PAUSADA") and "V8.1" in estado.get("paso",""):
        pausada = fase=="VISTA_PAUSADA"
        st.caption("La pausa mantiene ocupado el equipo y depende de que la sesión del SAT siga abierta. No cierres el navegador.")
        if st.button("Reanudar vista previa" if pausada else "Pausar vista previa",
                     key="pausa_"+jid+fase,disabled=bool(estado.get("comando"))):
            control_vista(_abrir_spreadsheet(),jid,"REANUDAR" if pausada else "PAUSAR")
            _sat_limpiar_cache_control()
            st.rerun()


def preparar_remision(pedido):
    """Folio y fecha estables; los datos del emisor quedan en cada pedido."""
    if pedido.get("tipo") != "factura":
        return
    pedido.setdefault("folio_remision", "REM-" + uuid4().hex[:12].upper())
    pedido.setdefault("fecha_emision", datetime.now(pytz.timezone(ZONA_HORARIA)).strftime("%Y-%m-%d %H:%M"))
    # Permite completar documentos previos que todavía no tenían emisor.
    if not pedido.get("emisor_remision") or not all(pedido["emisor_remision"].values()):
        pedido["emisor_remision"] = dict(st.session_state.get("emisor_remision", {}))
    pedido.setdefault("estado_pago", "Por confirmar")


def generar_ticket_png(pedido):
    if pedido.get("tipo") == "factura":
        return generar_remision_png(pedido)
    return generar_ticket_normal_png(pedido)


def cantidad_ticket_kg(gramos):
    """Solo cambia la presentación; el pedido conserva su cantidad original."""
    from decimal import Decimal, ROUND_HALF_UP
    cantidad = Decimal(str(gramos)) / Decimal("1000")
    return f"{cantidad.quantize(Decimal('0.001'), rounding=ROUND_HALF_UP):.3f} kg"


class _DibujoTicketImpreso:
    """Captura el diseño del ticket sin modificar el lienzo ni el estado global."""
    def __init__(self, dibujo, operaciones, origen_guia=None):
        self.origen_guia = origen_guia
        self.dibujo = dibujo
        self.operaciones = operaciones

    def guia_horizontal(self, y, fuente):
        if self.origen_guia is None:
            return y
        # Medir el ancho imprimible completo, sin margen de calibración.
        inicio = self.origen_guia
        fin = inicio + 330
        self.line([(inicio, y + 7), (fin, y + 7)], fill="black", width=2)
        for indice in range(10):
            x = inicio + (fin - inicio) * indice / 9
            self.line([(x, y), (x, y + 8)], fill="black", width=2)
            numero = str(indice + 1)
            ancho = self.dibujo.textlength(numero, font=fuente)
            x_texto = max(inicio, min(x - ancho / 2, fin - ancho))
            self.text((x_texto, y + 10), numero, font=fuente, fill="black")
        return y + 38

    def __getattr__(self, nombre):
        return getattr(self.dibujo, nombre)

    def text(self, xy, texto, font=None, fill=None, **kwargs):
        self.operaciones.append(("texto", xy, texto, font))
        return self.dibujo.text(xy, texto, font=font, fill=fill, **kwargs)

    def line(self, xy, fill=None, width=1, **kwargs):
        self.operaciones.append(("linea", xy, width))
        return self.dibujo.line(xy, fill=fill, width=width, **kwargs)


def operaciones_ticket_impreso(pedido, origen_guia=None):
    """Un único diseño para PDF vectorial y PNG nativo de la MP210."""
    operaciones = []
    generador = generar_remision_png if pedido.get("tipo") == "factura" else generar_ticket_normal_png
    generador(pedido, _para_impresion=True, _operaciones=operaciones, _origen_guia=origen_guia)
    ultimo_pixel = 0
    for op in operaciones:
        if op[0] == "texto":
            ultimo_pixel = max(ultimo_pixel, op[1][1] + op[3].getbbox(op[2])[3])
        else:
            ultimo_pixel = max(ultimo_pixel, max(p[1] for p in op[1]))
    return operaciones, max(40, int(ultimo_pixel + 20))


def _componer_ticket_mp210(pedido, mostrar_guia=False):
    """Diseño final aprobado para la MP210.

    - Encabezado grande «FRUTI VERDURA / A DOMICILIO».
    - Letra más grande y más delgada.
    - Separadores gruesos y más visibles.
    - Mismo estilo para tickets sin factura y con factura/remisión.
    - La guía 1..10 es opcional y solo para pruebas de impresión.
    """
    ANCHO_PX = 384  # 48 mm útiles a 203 dpi
    try:
        from pathlib import Path as _Path
        _font_dir = _Path('/usr/share/fonts/truetype/lato')
        _ruta_light = str(_font_dir / 'Lato-Light.ttf')
        _ruta_regular = str(_font_dir / 'Lato-Regular.ttf')
        _ruta_medium = str(_font_dir / 'Lato-Medium.ttf')
        _ruta_semibold = str(_font_dir / 'Lato-Semibold.ttf')
        _ruta_bold = str(_font_dir / 'Lato-Bold.ttf')
    except Exception:
        _ruta_light = FUENTE_REG or 'DejaVuSans.ttf'
        _ruta_regular = FUENTE_REG or 'DejaVuSans.ttf'
        _ruta_medium = FUENTE_BOLD or 'DejaVuSans-Bold.ttf'
        _ruta_semibold = FUENTE_BOLD or 'DejaVuSans-Bold.ttf'
        _ruta_bold = FUENTE_BOLD or 'DejaVuSans-Bold.ttf'

    def cargar_fuente(ruta, tam):
        try:
            return ImageFont.truetype(ruta, tam)
        except OSError:
            try:
                return ImageFont.truetype(FUENTE_REG or 'DejaVuSans.ttf', tam)
            except OSError:
                return ImageFont.load_default(size=tam)

    medidor = ImageDraw.Draw(Image.new('L', (ANCHO_PX, 10), 255))

    def ancho(texto, font):
        try:
            return float(medidor.textlength(str(texto), font=font))
        except Exception:
            caja = medidor.textbbox((0, 0), str(texto), font=font)
            return float(caja[2] - caja[0])

    def alto(font, muestra='ÁgM0123'):
        caja = font.getbbox(muestra)
        return int(caja[3] - caja[1])

    # Tipografías base del diseño aprobado.
    f_body = cargar_fuente(_ruta_regular, 30)
    f_qty = cargar_fuente(_ruta_regular, 25)  # misma escala que DATOS DEL CLIENTE
    f_meta = cargar_fuente(_ruta_regular, 25)
    f_label = cargar_fuente(_ruta_medium, 23)
    f_head = cargar_fuente(_ruta_medium, 23)  # igual que el encabezado DATOS DEL CLIENTE
    f_total = cargar_fuente(_ruta_semibold, 39)  # conserva el TOTAL destacado aprobado
    f_producto = f_meta  # productos, cantidades, precios y precio unitario: 25 px
    f_small = cargar_fuente(_ruta_light, 21)
    f_footer = cargar_fuente(_ruta_regular, 23)
    f_rule = cargar_fuente(_ruta_medium, 14)
    f_notice = cargar_fuente(_ruta_light, 19)
    f_notice_bold = cargar_fuente(_ruta_medium, 21)

    def fuente_que_ajusta(texto, ruta, tam_inicial, minimo=18, ancho_max=None):
        ancho_max = ancho_max if ancho_max is not None else ANCHO_PX - 4
        tam = tam_inicial
        font = cargar_fuente(ruta, tam)
        while tam > minimo and ancho(texto, font) > ancho_max:
            tam -= 1
            font = cargar_fuente(ruta, tam)
        return font

    def envolver(texto, font, limite):
        texto = str(texto or '').strip()
        if not texto:
            return []
        lineas, linea = [], ''
        for palabra in texto.split():
            prueba = (linea + ' ' + palabra).strip()
            if ancho(prueba, font) <= limite:
                linea = prueba
                continue
            if linea:
                lineas.append(linea)
            linea = palabra
            if ancho(linea, font) > limite:
                buffer = ''
                for ch in linea:
                    if buffer and ancho(buffer + ch, font) > limite:
                        lineas.append(buffer)
                        buffer = ''
                    buffer += ch
                linea = buffer
        if linea:
            lineas.append(linea)
        return lineas

    ops = []
    y = 16

    def poner_texto(x, py, contenido, font):
        ops.append(('texto', int(round(max(0, x))), int(round(py)), str(contenido), font))

    def izquierda(s, font=f_body, yy=None):
        poner_texto(0, y if yy is None else yy, s, font)

    def derecha(s, font=f_body, yy=None):
        poner_texto(ANCHO_PX - ancho(s, font), y if yy is None else yy, s, font)

    def centro(s, font=f_body, yy=None):
        poner_texto((ANCHO_PX - ancho(s, font)) / 2, y if yy is None else yy, s, font)

    def avanzar(font, despues=0):
        nonlocal y
        y += alto(font) + despues

    def separador(grueso=5, antes=12, despues=18):
        nonlocal y
        y += antes
        ops.append(('rect', 0, y, ANCHO_PX - 1, y + grueso - 1))
        y += grueso + despues

    def bloque_etiqueta_valor(etiqueta, valor, font_izq=None, font_der=None, gap=10):
        nonlocal y
        font_izq = font_izq or f_meta
        font_der = font_der or f_body
        valor = str(valor)
        limite = max(70, ANCHO_PX - ancho(valor, font_der) - gap)
        lineas = envolver(str(etiqueta), font_izq, limite)
        if not lineas:
            lineas = ['']
        base_y = y
        for idx, linea in enumerate(lineas):
            izquierda(linea, font_izq, base_y + idx * (alto(font_izq) + 2))
        derecha(valor, font_der, base_y)
        y = max(base_y + len(lineas) * (alto(font_izq) + 2), base_y + alto(font_der)) + 8

    def guia_ancho():
        nonlocal y
        separador(3, antes=4, despues=13)
        centro('GUÍA DE ANCHO DE IMPRESIÓN', f_small)
        avanzar(f_small, 13)
        rule_y = y + 10
        ops.append(('linea_ancha', 0, rule_y, ANCHO_PX - 1, rule_y, 2))
        for n in range(1, 11):
            x = int(round((n - 1) * (ANCHO_PX - 1) / 9))
            ops.append(('linea_ancha', x, rule_y - 6, x, rule_y + 7, 2))
            s = str(n)
            w = ancho(s, f_rule)
            x_t = max(0, min(ANCHO_PX - w, x - w / 2))
            poner_texto(x_t, rule_y + 11, s, f_rule)
        y = rule_y + 41

    # Encabezado principal
    font_brand = fuente_que_ajusta('FRUTI VERDURA', _ruta_medium, 46, minimo=28, ancho_max=ANCHO_PX - 5)
    font_sub = fuente_que_ajusta('A DOMICILIO', _ruta_medium, 60, minimo=32, ancho_max=ANCHO_PX - 5)
    centro('FRUTI VERDURA', font_brand)
    avanzar(font_brand, 6)
    centro('A DOMICILIO', font_sub)
    avanzar(font_sub, 13)
    fecha_ref = pedido.get('fecha_custom') or pedido.get('fecha_emision') or datetime.now(pytz.timezone(ZONA_HORARIA)).strftime('%d/%m/%Y')
    fecha_txt = str(fecha_ref).split()[0]
    centro(fecha_txt, f_meta)
    avanzar(f_meta, 11)

    # La ubicación del establecimiento aparece SIEMPRE: en tickets con y sin factura.
    # Si el documento ya tenía datos del emisor, esos datos tienen prioridad.
    emisor_configurado = dict(DOMICILIO_EMISOR_PREDETERMINADO)
    emisor_configurado.update({k: v for k, v in st.session_state.get('emisor_remision', {}).items() if v})
    emisor_configurado.update({k: v for k, v in (pedido.get('emisor_remision') or {}).items() if v})
    domicilio_emisor = str(emisor_configurado.get('domicilio', '')).strip()
    lugar_cp = ' '.join(v for v in [str(emisor_configurado.get('lugar', '')).strip(),
                                ('C.P. ' + str(emisor_configurado.get('cp', '')).strip()
                                 if emisor_configurado.get('cp') else '')] if v)
    if domicilio_emisor or lugar_cp:
        # Mostrar la dirección directamente, sin el rótulo «DOMICILIO».
        for dato in (domicilio_emisor, lugar_cp):
            for segmento in envolver(dato, f_meta, ANCHO_PX - 4):
                centro(segmento, f_meta)
                avanzar(f_meta, 3)
        y += 7

    separador(6, antes=6, despues=19)

    es_remision = pedido.get('tipo') == 'factura'

    if es_remision:
        preparar_remision(pedido)
        izquierda('DATOS DEL CLIENTE', f_label)
        avanzar(f_label, 7)
        for linea in envolver(pedido.get('cliente', ''), f_body, ANCHO_PX - 2):
            izquierda(linea, f_body)
            avanzar(f_body, 2)
        if pedido.get('domicilio_entrega'):
            y += 6
            izquierda('DOMICILIO DE ENTREGA', f_label)
            avanzar(f_label, 6)
            for linea in envolver(str(pedido['domicilio_entrega']), f_body, ANCHO_PX - 2):
                izquierda(linea, f_body)
                avanzar(f_body, 2)
        y += 7
        izquierda('DETALLE', f_label)
        avanzar(f_label, 7)
        bloque_etiqueta_valor('Folio', str(pedido.get('folio_remision', '')), f_meta, f_meta)
        bloque_etiqueta_valor('Expedición', str(pedido.get('fecha_emision', fecha_txt)), f_meta, f_meta)
        if pedido.get('contacto'):
            bloque_etiqueta_valor('Contacto', str(pedido.get('contacto', '')), f_meta, f_meta)
        if pedido.get('telefono'):
            bloque_etiqueta_valor('Teléfono', str(pedido['telefono']), f_meta, f_meta)
    else:
        izquierda('PEDIDO', f_label)
        avanzar(f_label, 7)
        for linea in envolver(str(pedido.get('cliente', '')).upper(), f_body, ANCHO_PX - 2):
            izquierda(linea, f_body)
            avanzar(f_body, 2)
        y += 7
        izquierda('CONTACTO', f_label)
        avanzar(f_label, 7)
        contacto = str(pedido.get('contacto', ''))
        if pedido.get('telefono'):
            contacto = (contacto + ' · ' if contacto else '') + str(pedido['telefono'])
        for linea in envolver(contacto or 'SIN CONTACTO', f_body, ANCHO_PX - 2):
            izquierda(linea, f_body)
            avanzar(f_body, 2)
        if pedido.get('domicilio_entrega'):
            y += 9
            izquierda('DOMICILIO DE ENTREGA', f_label)
            avanzar(f_label, 6)
            for linea in envolver(str(pedido['domicilio_entrega']), f_meta, ANCHO_PX - 2):
                izquierda(linea, f_meta)
                avanzar(f_meta, 2)

    separador(6, antes=5, despues=15)
    izquierda('PRODUCTO', f_head)
    derecha('VENTA', f_head)
    avanzar(f_head, 9)
    separador(3, antes=2, despues=13)

    productos = sorted(pedido.get('productos', []), key=lambda p: p[3], reverse=True)
    for idx, linea in enumerate(productos):
        nombre, gramos, _costo, venta = linea
        precio = f'${float(venta):,.2f}'
        disponible = max(80, ANCHO_PX - ancho(precio, f_producto) - 17)
        for j, segmento in enumerate(envolver(str(nombre).title(), f_producto, disponible) or [str(nombre).title()]):
            izquierda(segmento, f_producto)
            if j == 0:
                derecha(precio, f_producto)
            avanzar(f_producto, 3)
        izquierda(cantidad_etiqueta(linea, termico=True), f_qty)
        avanzar(f_qty, 9 if es_remision and cantidad_linea(linea) > 0 else 13)
        if es_remision and cantidad_linea(linea) > 0:
            for seg in envolver(f'Precio unitario: {etiqueta_precio_unitario(linea)}', f_producto, ANCHO_PX - 2):
                izquierda(seg, f_producto)
                avanzar(f_producto, 3)
            y += 9
        if idx < len(productos) - 1:
            separador(2, antes=1, despues=14)

    totales = totales_pedido(pedido)
    separador(6, antes=3, despues=18)
    bloque_etiqueta_valor('Productos', str(len(productos)), f_producto, f_producto)
    bloque_etiqueta_valor('Subtotal', f'${totales["subtotal_venta"]:,.2f}', f_producto, f_producto)
    if totales.get('costo_envio', 0) > 0:
        bloque_etiqueta_valor('Envío', f'${totales["costo_envio"]:,.2f}', f_producto, f_producto)
    if pedido.get('descuento', 0) > 0:
        bloque_etiqueta_valor('Descuento', f'-${pedido["descuento"]:,.2f}', f_producto, f_producto)
    separador(7, antes=0, despues=17)
    izquierda('TOTAL', f_total)
    derecha(f'${totales["nuevo_total"]:,.2f}', f_total)
    avanzar(f_total, 10)
    separador(5, antes=0, despues=22)

    if es_remision:
        izquierda('PAGO', f_label)
        avanzar(f_label, 8)
        bloque_etiqueta_valor('Estado', str(pedido.get('estado_pago', 'Por confirmar')), f_meta, f_meta)
        if pedido.get('medio_pago'):
            bloque_etiqueta_valor('Medio', str(pedido['medio_pago']), f_meta, f_meta)
        if pedido.get('cfdi_referencia'):
            bloque_etiqueta_valor('CFDI', str(pedido['cfdi_referencia']), f_meta, f_meta)
        separador(4, antes=4, despues=14)
        izquierda('RECEPCIÓN DE MERCANCÍA', f_label)
        avanzar(f_label, 8)
        if pedido.get('observaciones_remision'):
            for linea in envolver('Observaciones: ' + str(pedido['observaciones_remision']), f_meta, ANCHO_PX - 2):
                izquierda(linea, f_meta)
                avanzar(f_meta, 2)
            y += 4
        for s in ['Recibió: ____________________', 'Firma: _____________________', 'Fecha y hora: _____________']:
            izquierda(s, f_meta)
            avanzar(f_meta, 8)
        separador(4, antes=3, despues=16)
        centro('Este documento no es un CFDI.', f_notice_bold)
        avanzar(f_notice_bold, 5)
        centro('La recepción no acredita el pago.', f_notice)
        avanzar(f_notice, 12)
    else:
        centro('GRACIAS POR TU COMPRA', f_footer)
        avanzar(f_footer, 8)
        centro('Solo informativo. No es comprobante fiscal.', f_notice)
        avanzar(f_notice, 10)

    if mostrar_guia:
        guia_ancho()

    alto_final = max(70, y + 10)
    img = Image.new('L', (ANCHO_PX, alto_final), 255)
    d = ImageDraw.Draw(img)
    for op in ops:
        if op[0] == 'texto':
            _, x, py, contenido, font = op
            d.text((x, py), contenido, font=font, fill=0)
        elif op[0] == 'rect':
            _, x1, y1, x2, y2 = op
            d.rectangle((x1, y1, x2, y2), fill=0)
        elif op[0] == 'linea_ancha':
            _, x1, y1, x2, y2, width = op
            d.line((x1, y1, x2, y2), fill=0, width=width)
    return img



# MP210, formato físico idéntico al PDF de prueba aprobado:
# hoja 58 mm = 464 puntos a 203 dpi; campo de impresión 48 mm = 384 puntos.
# Los 5 mm laterales = 40 puntos por lado. En el papel, el 1 cae en x=5 mm
# y el 10 en x=53 mm. Evita que Print Fast amplíe la versión PNG al
# ancho completo del papel y cambie la escala respecto del PDF probado.
MP210_PAPEL_MM = 58
MP210_AREA_MM = 48
MP210_DPI = 203
MP210_PAPEL_PX = 464
MP210_AREA_PX = 384
MP210_MARGEN_PX = (MP210_PAPEL_PX - MP210_AREA_PX) // 2


def _imagen_ticket_mp210_en_papel(pedido, mostrar_guia=False):
    """Ráster completo del rollo: misma escala para PNG y PDF."""
    interior = _componer_ticket_mp210(pedido, mostrar_guia)
    if interior.width != MP210_AREA_PX:
        raise ValueError('El ticket térmico debe medir exactamente 384 píxeles útiles.')
    papel = Image.new('L', (MP210_PAPEL_PX, interior.height), 255)
    papel.paste(interior, (MP210_MARGEN_PX, 0))
    return papel


def generar_ticket_termico_png(pedido, mostrar_guia=False):
    """PNG nativo de la MP210: exactamente 384 puntos de ancho útil.

    El PNG anterior era de 464 px (58 mm incluyendo márgenes de 5 mm),
    pero Print Fast podía reducirlo a los 384 puntos del cabezal térmico,
    provocando letras pequeñas y márgenes extra. Para enviar la IMAGEN
    directamente a la impresora no se debe añadir el lienzo de 464 px.
    El PDF, por separado, sí conserva su página física de 58 mm.
    """
    imagen = _componer_ticket_mp210(pedido, mostrar_guia)
    if imagen.width != MP210_AREA_PX:
        raise ValueError('La imagen de la MP210 debe medir 384 píxeles de ancho.')
    # Blanco y negro puro, sin tramado: evita que el controlador térmico
    # convierta tonos de gris en un patrón de puntos que haga ver mal la letra.
    imagen = imagen.point(lambda nivel: 0 if nivel < 195 else 255, mode='1')
    b = io.BytesIO()
    imagen.save(b, format='PNG', dpi=(MP210_DPI, MP210_DPI), optimize=True)
    return b.getvalue()


def generar_ticket_termico_pdf(pedido, mostrar_guia=False):
    """PDF de 58 mm; contenido centrado en los 48 mm de la prueba aprobada."""
    from reportlab.pdfgen import canvas
    from reportlab.lib.utils import ImageReader
    from reportlab.lib.units import mm
    imagen = _imagen_ticket_mp210_en_papel(pedido, mostrar_guia)
    alto_mm = imagen.height / 8  # escala nominal de 203 dpi usada en la prueba
    b = io.BytesIO()
    pdf = canvas.Canvas(b, pagesize=(MP210_PAPEL_MM * mm, alto_mm * mm))
    pdf.setTitle('Ticket MP210, escala del 1 al 10 - ' + str(pedido.get('cliente', '')))
    pdf.setAuthor('Frutiverdura a Domicilio')
    pdf.drawImage(ImageReader(imagen), 0, 0,
                  width=MP210_PAPEL_MM * mm, height=alto_mm * mm, mask='auto')
    pdf.showPage()
    pdf.save()
    return b.getvalue()


def compartir_ticket_impreso(contenido, nombre, mime):
    """Compartir archivo desde un gesto del usuario; descarga normal como alternativa."""
    import base64
    import json
    import streamlit.components.v1 as components
    formato = "PNG" if mime == "image/png" else "PDF"
    datos = json.dumps({"nombre": nombre, "mime": mime, "formato": formato,
                        "base64": base64.b64encode(contenido).decode("ascii")})
    datos = datos.replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026")
    html = '''<!doctype html><html lang="es"><meta charset="utf-8">
    <style>body{margin:0;font:14px system-ui;color:#555}button{padding:10px 14px;
    background:#fff;border:1px solid #aaa;border-radius:8px;cursor:pointer;font:inherit;color:#222}
    p{margin:6px 0}</style><button id="compartir" type="button">Compartir para imprimir</button>
    <p id="estado" role="status" aria-live="polite"></p><script>
    const datos = DATOS_TICKET;
    const bytes = Uint8Array.from(atob(datos.base64), c => c.charCodeAt(0));
    const archivo = new File([bytes], datos.nombre, {type: datos.mime});
    const boton = document.getElementById('compartir');
    const estado = document.getElementById('estado');
    boton.textContent = 'Compartir ' + datos.formato + ' para imprimir';
    const alternativa = 'Descarga el ' + datos.formato + ' y ábrelo. Luego usa Compartir → Print Fast.';
    boton.addEventListener('click', async () => {
      if (!navigator.share || !navigator.canShare || !navigator.canShare({files:[archivo]})) {
        estado.textContent = alternativa; return;
      }
      boton.disabled = true;
      try { await navigator.share({files:[archivo]});
        estado.textContent = 'Archivo compartido. Confirma la impresión en Print Fast.';
      } catch(error) {
        estado.textContent = error.name === 'AbortError' ? 'Compartir cancelado.' : alternativa;
      } finally { boton.disabled = false; }
    });
    </script></html>'''.replace("DATOS_TICKET", datos)
    components.html(html, height=110, scrolling=False)


def nombre_archivo_ticket_termico(pedido, indice):
    import re
    cliente = re.sub(r"[^\w-]+", "_", pedido["cliente"], flags=re.UNICODE).strip("_")[:60]
    return f"ticket_termico_{indice + 1:03d}_{cliente or 'cliente'}.png"


def generar_zip_tickets_termicos(pedidos):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as archivo:
        for indice, pedido in enumerate(pedidos):
            archivo.writestr(nombre_archivo_ticket_termico(pedido, indice), generar_ticket_termico_png(pedido))
    return buf.getvalue()





# ============================
# Puente Bluefy MP210 (totalmente aislado de Google Sheets y Sat_Cola)
# ============================
# Sólo realiza un POST HTTPS cuando se genera o envía un ticket.
# El receptor Bluefy consulta Apps Script cada 60 segundos; NO lee Google Sheets.


def _bluefy_configuracion():
    # El token privado no debe publicarse en el repositorio ni en el navegador.
    try:
        cfg = st.secrets.get("bluefy_bridge", {})
        url = str(cfg.get("url", "")).strip()
        token = str(cfg.get("token", "")).strip()
    except Exception:
        url, token = "", ""
    if not url.startswith("https://script.google.com/macros/s/") or not url.endswith("/exec"):
        raise ValueError("Falta configurar bluefy_bridge.url en Secrets de Streamlit.")
    if len(token) != 4 or not token.isascii() or not token.isdigit():
        raise ValueError("Configura bluefy_bridge.token con exactamente 4 números (0000 a 9999).")
    return url, token


def _bluefy_trabajo_desde_pedido(pedido):
    """Recoge sólo campos imprimibles, nunca costos internos ni datos SAT."""
    emisor = dict(DOMICILIO_EMISOR_PREDETERMINADO)
    emisor.update({k: v for k, v in st.session_state.get("emisor_remision", {}).items() if v})
    emisor.update({k: v for k, v in (pedido.get("emisor_remision") or {}).items() if v})
    if pedido.get("tipo") == "factura":
        preparar_remision(pedido)
    resumen = totales_pedido(pedido)
    fecha = pedido.get("fecha_custom") or pedido.get("fecha_emision") or datetime.now(
        pytz.timezone(ZONA_HORARIA)).strftime("%Y-%m-%d %H:%M")
    productos = sorted(pedido.get("productos", []), key=lambda p: p[3], reverse=True)
    return {
        "version": 1,
        "tipo": "remision" if pedido.get("tipo") == "factura" else "pedido",
        "fecha": str(fecha),
        "domicilio_emisor": str(emisor.get("domicilio", "")),
        "lugar_emisor": str(emisor.get("lugar", "")),
        "cp_emisor": str(emisor.get("cp", "")),
        "cliente": str(pedido.get("cliente", "")),
        "contacto": str(pedido.get("contacto", "")),
        "telefono": str(pedido.get("telefono", "")),
        "domicilio_entrega": str(pedido.get("domicilio_entrega", "")),
        "folio_remision": str(pedido.get("folio_remision", "")),
        "fecha_emision": str(pedido.get("fecha_emision", "")),
        "estado_pago": str(pedido.get("estado_pago", "Por confirmar")),
        "medio_pago": str(pedido.get("medio_pago", "")),
        "cfdi_referencia": str(pedido.get("cfdi_referencia", "")),
        "observaciones_remision": str(pedido.get("observaciones_remision", "")),
        "productos": [
            {
                "nombre": str(linea[0]),
                "cantidad": cantidad_etiqueta(linea, termico=True),
                "venta": f"${float(linea[3]):,.2f}",
                "precio_unitario": etiqueta_precio_unitario(linea),
            } for linea in productos
        ],
        "total_productos": len(productos),
        "subtotal": f"${resumen['subtotal_venta']:,.2f}",
        "envio": f"${resumen['costo_envio']:,.2f}" if resumen['costo_envio'] > 0 else "",
        "descuento": f"-${pedido.get('descuento', 0):,.2f}" if pedido.get('descuento', 0) > 0 else "",
        "total": f"${resumen['nuevo_total']:,.2f}",
    }


def _bluefy_enviar_seleccionados(pedidos, indices):
    """POST a Apps Script: cero lecturas/escrituras Google Sheets, cero reintentos automáticos."""
    from urllib.parse import urlencode
    from urllib.request import Request, urlopen
    if not indices:
        return 0, "Selecciona al menos un ticket."
    url, token = _bluefy_configuracion()
    registrados = st.session_state.setdefault("bluefy_ids_ya_enviados", {})
    identificadores = st.session_state.setdefault("bluefy_ids_trabajo", {})
    pendientes = []
    versiones = []
    for i in indices:
        pedido = pedidos[i]
        pedido.setdefault("_ui_id", uuid4().hex)
        version = f"{pedido['_ui_id']}:{pedido.get('_ui_revision', 0)}"
        if version in registrados:
            continue
        identificador = identificadores.setdefault(version, uuid4().hex)
        pendientes.append({"id": identificador, "datos": _bluefy_trabajo_desde_pedido(pedido)})
        versiones.append((version, identificador))
    if not pendientes:
        return 0, "Los tickets seleccionados ya se enviaron en esta sesión."
    body = urlencode({
        "accion": "encolar", "token": token,
        "trabajos": json.dumps(pendientes, ensure_ascii=False, separators=(",", ":")),
    }).encode("utf-8")
    solicitud = Request(url, data=body, headers={"Content-Type": "application/x-www-form-urlencoded; charset=UTF-8"}, method="POST")
    # Una llamada HTTPS por lote, sin tocar ni consultar las hojas del agente SAT.
    with urlopen(solicitud, timeout=20) as respuesta:
        resultado = json.loads(respuesta.read().decode("utf-8"))
    if not resultado.get("ok"):
        raise RuntimeError(str(resultado.get("error", "El puente no confirmó el envío")))
    for version, identificador in versiones:
        registrados[version] = identificador
    cantidad = int(resultado.get("agregados", 0))
    return cantidad, "Recibido por el puente Bluefy. Se imprimirá cuando Bluefy esté abierto y conectado."


def _bluefy_widget_envio(pedidos, indices):
    st.markdown("**Imprimir en Bluefy (MP210)**")
    st.caption("Selecciona tickets arriba. Se envían los datos, no PDF ni PNG. "
               "El puente NO consulta Google Sheets ni el agente SAT.")
    if st.button("🖨️ Enviar tickets seleccionados a Bluefy", type="primary",
                 key="bluefy_enviar_tickets", use_container_width=True,
                 disabled=not indices):
        try:
            n, mensaje = _bluefy_enviar_seleccionados(pedidos, indices)
            (st.success if n else st.info)(f"{n} ticket(s). {mensaje}" if n else mensaje)
        except Exception as e:
            st.error("No se pudo confirmar el envío: " + str(e) +
                     ". Comprueba el estado en Bluefy antes de reintentar. "
                     "El identificador del ticket se conserva para evitar duplicados.")


def seleccionar_tickets_impresos(pedidos):
    """Checklist por tipo; la selección pertenece al ticket, no a su posición."""
    seleccionados = set()
    for con_factura, titulo in ((False, "Sin factura"), (True, "Con factura")):
        st.markdown(f"**{titulo}**")
        grupo = [(i, pedido) for i, pedido in enumerate(pedidos)
                 if (pedido.get("tipo") == "factura") == con_factura]
        if not grupo:
            st.caption("No hay tickets en este grupo.")
        for indice, pedido in grupo:
            pedido.setdefault("_ui_id", uuid4().hex)
            if st.checkbox(pedido["cliente"], key=f"imprimir_ticket_{pedido['_ui_id']}"):
                seleccionados.add(indice)
    return [i for i in range(len(pedidos)) if i in seleccionados]


def descargar_tickets_impresos(pedidos, indices):
    """PDF y PNG a la misma escala física, solo de tickets marcados."""
    if not indices:
        st.caption("Marca los clientes cuyos tickets quieres imprimir.")
        return
    try:
        import reportlab
        pdf_disponible = True
    except ImportError:
        pdf_disponible = False
        st.warning("Para habilitar PDF, añade reportlab>=4.0,<5 a requirements.txt y reinicia la app. Puedes descargar PNG mientras tanto.")
    mostrar_guia = st.checkbox("Mostrar guía de ancho 1–10 (solo prueba)", value=False, key="guia_ancho_mp210")
    archivos = []
    for indice in indices:
        pedido = pedidos[indice]
        nombre = nombre_archivo_ticket_termico(pedido, indice)
        png = generar_ticket_termico_png(pedido, mostrar_guia)
        pdf = generar_ticket_termico_pdf(pedido, mostrar_guia) if pdf_disponible else None
        archivos.append((pedido, nombre, png, pdf))
    zip_buf = io.BytesIO()
    with zipfile.ZipFile(zip_buf, "w", compression=zipfile.ZIP_DEFLATED) as archivo:
        for _, nombre, png, pdf in archivos:
            archivo.writestr("PNG/" + nombre, png)
            if pdf is not None:
                archivo.writestr("PDF/" + nombre[:-4] + ".pdf", pdf)
    st.markdown("**Descargar tickets seleccionados**")
    st.caption("MP210: el PNG se genera en 384 píxeles nativos (sin márgenes blancos extra), para que Print Fast no reduzca la imagen. El PDF conserva papel de 58 mm y el área imprimible de 48 mm centrada. El domicilio aparece en ambos. Evita opciones de ampliar, ajustar o recortar si Print Fast las muestra.")
    st.download_button(
        f"📦 Descargar seleccionados ({len(archivos)}) · ZIP",
        data=zip_buf.getvalue(), file_name="tickets_impresos_seleccionados.zip",
        mime="application/zip", key="descargar_zip_impresos_seleccionados",
        use_container_width=True,
    )
    for pedido, nombre, png, pdf in archivos:
        st.markdown("**" + pedido["cliente"].replace("*", "") + "**")
        if pdf is not None:
            nombre_pdf = nombre[:-4] + ".pdf"
            st.download_button(
                "📄 PDF de 58 mm · escala original (alternativa)",
                data=pdf, file_name=nombre_pdf,
                mime="application/pdf", key=f"descargar_pdf_impreso_{pedido['_ui_id']}",
                use_container_width=True,
            )
            compartir_ticket_impreso(pdf, nombre_pdf, "application/pdf")
        st.download_button(
            "🖼️ PNG nativo MP210 · 384 px (para imprimir imagen)", data=png, file_name=nombre,
            mime="image/png", key=f"descargar_impreso_{pedido['_ui_id']}",
            use_container_width=True,
        )
        compartir_ticket_impreso(png, nombre, "image/png")


def fuentes_ticket_mp210():
    """Tamaños fijos para título, encabezado, detalle, total y notas del rollo."""
    regular = FUENTE_REG or "DejaVuSans.ttf"
    negrita = FUENTE_BOLD or "DejaVuSans-Bold.ttf"
    def cargar(ruta, tamano):
        try:
            return ImageFont.truetype(ruta, tamano)
        except OSError:
            return ImageFont.load_default(size=tamano)
    # La escala nativa de la MP210 convierte estos tamaños a 33, 20 y 16 px.
    return (cargar(negrita, 28), cargar(negrita, 17), cargar(regular, 14),
            cargar(negrita, 28), cargar(regular, 14))


def generar_ticket_normal_png(pedido, _para_pdf=False, _para_impresion=False, _operaciones=None, _origen_guia=None):
    """Genera la imagen del ticket y devuelve los bytes PNG.
    Layout estilo Imagen 2: header centrado, 3 columnas (COSTO | PRODUCTO | VENTA),
    totales abajo a la derecha.
    """
    productos = pedido["productos"]
    totales = totales_pedido(pedido)

    # ---- Configuración de fuentes ----
    try:
        if FUENTE_REG and FUENTE_BOLD:
            f_titulo = ImageFont.truetype(FUENTE_BOLD, 16)
            f_header = ImageFont.truetype(FUENTE_BOLD, 13)
            f_reg = ImageFont.truetype(FUENTE_REG, 13)
            f_total_bold = ImageFont.truetype(FUENTE_BOLD, 14)
            f_compacta = ImageFont.truetype(FUENTE_REG, 10)  # para COSTO/DIF en zona estrecha
        else:
            raise IOError("Fuentes no encontradas")
    except (IOError, OSError):
        default = ImageFont.load_default()
        f_titulo = default
        f_header = default
        f_reg = default
        f_total_bold = default
        f_compacta = default

    if _para_impresion:
        f_titulo, f_header, f_reg, f_total_bold, f_compacta = fuentes_ticket_mp210()

    f_producto = f_header if _para_impresion else f_reg
    f_subtotal = f_header if _para_impresion else f_total_bold

    # ---- Dimensiones ----
    ancho = 440
    margen_x = 20
    interlinea = 32 if _para_impresion else 26
    interlinea_pequena = 22

    # Medir y envolver cada descripción dentro de su columna, sin mover importes.
    medidor = ImageDraw.Draw(Image.new("RGB", (1, 1)))
    def medir(texto):
        bbox = medidor.textbbox((0, 0), texto, font=f_producto)
        return bbox[2] - bbox[0]

    productos_ord = sorted(productos, key=lambda p: p[3], reverse=True)
    ancho_venta = max([medir(f"${p[3]:,.2f}") for p in productos_ord] + [medir("VENTA")])
    ancho_producto = max(1, ancho - margen_x - ancho_venta - 12 - 130)
    filas_producto = []
    paso_texto = max(18, f_producto.getbbox("Ágj")[3] - f_producto.getbbox("Ágj")[1] + 4)
    for producto_linea in productos_ord:
        nombre, gramos, costo, venta = producto_linea
        lineas, linea = [], ""
        cantidad = cantidad_etiqueta(producto_linea, termico=_para_impresion)
        palabras = [*nombre.split(), cantidad] if _para_impresion else f"{nombre} {cantidad}".split()
        for palabra in palabras:
            candidato = f"{linea} {palabra}".strip()
            if medir(candidato) <= ancho_producto:
                linea = candidato
                continue
            if linea:
                lineas.append(linea)
                linea = ""
            # También soportar nombres largos sin espacios.
            for caracter in palabra:
                if linea and medir(linea + caracter) > ancho_producto:
                    lineas.append(linea)
                    linea = ""
                linea += caracter
        if linea:
            lineas.append(linea)
        filas_producto.append((costo, venta, lineas, max(interlinea, len(lineas) * paso_texto + 8)))

    # Calcular altura dinámicamente
    alto = 50  # margen superior + título
    alto += interlinea  # fecha
    alto += interlinea  # PEDIDO
    alto += interlinea + 12  # CONTACTO + espacio antes de la línea
    alto += interlinea  # línea separadora
    alto += interlinea  # header columnas
    alto += 10  # espacio
    alto += sum(fila[3] for fila in filas_producto)  # nombres largos
    alto += 18  # línea separadora
    alto += 70  # bloque compacto COSTO + DIF (5 líneas pequeñas)
    alto += interlinea  # Número de productos en zona cliente
    alto += interlinea  # Subtotal venta
    if totales["costo_envio"] > 0:
        alto += interlinea
    if pedido["descuento"] > 0:
        alto += interlinea
    alto += interlinea  # línea + total
    alto += 30  # GRACIAS
    alto += 20  # margen inferior

    # ---- Colores ----
    c_fondo = (255, 255, 255)
    c_titulo = (0, 0, 0)
    c_venta = (0, 0, 0) if _para_impresion else (0, 102, 204)
    c_costo = (204, 0, 0)
    c_sec = (0, 0, 0) if _para_impresion else (120, 120, 120)

    img = Image.new("RGB", (ancho, alto), c_fondo)
    draw = ImageDraw.Draw(img)
    if _operaciones is not None:
        draw = _DibujoTicketImpreso(draw, _operaciones, _origen_guia)

    # Helper: medir ancho de texto (compatible con varias versiones de PIL)
    def text_width(texto, fuente):
        try:
            bbox = draw.textbbox((0, 0), texto, font=fuente)
            return bbox[2] - bbox[0]
        except AttributeError:
            return draw.textlength(texto, font=fuente)

    # ---- Posiciones de columnas ----
    col_costo_x = margen_x  # alineado izquierda
    col_producto_x = 130  # alineado izquierda, cabe a partir de aquí
    col_venta_x = ancho - margen_x  # alineado derecha

    # ---- Encabezado ----
    # El centro de los textos para el cliente es la zona entre col_producto_x y borde derecho.
    # Esto es porque el ticket se recorta en col_producto_x (línea de corte): la izquierda
    # es info para el contacto/proveedor, la derecha es lo que ve el cliente.
    centro_cliente = (col_producto_x + (ancho - margen_x)) // 2

    y = 18
    titulos = ("FRUTIVERDURA", "A DOMICILIO") if _para_impresion else ("FRUTIVERDURA A DOMICILIO",)
    for titulo in titulos:
        tw = text_width(titulo, f_titulo)
        draw.text((centro_cliente - tw // 2, y), titulo, font=f_titulo, fill=c_titulo)
        y += interlinea + 4

    mx_time = datetime.now(pytz.timezone(ZONA_HORARIA))
    fecha = mx_time.strftime("%d/%m/%Y")
    tw = text_width(fecha, f_reg)
    draw.text((centro_cliente - tw // 2, y), fecha, font=f_reg, fill=c_titulo)
    y += interlinea + 4

    pedido_txt = f"PEDIDO : {pedido['cliente'].upper()}"
    contacto_txt = f"CONTACTO : {pedido['contacto']} ({pedido['telefono']})"
    for etiqueta in (pedido_txt, contacto_txt):
        lineas = [etiqueta]
        if _para_impresion and text_width(etiqueta, f_reg) > col_venta_x - col_producto_x:
            # El nombre o teléfono largo debe permanecer dentro del rollo.
            lineas = []
            resto = etiqueta
            while resto:
                corte = len(resto)
                while corte > 1 and text_width(resto[:corte], f_reg) > col_venta_x - col_producto_x:
                    corte -= 1
                if corte < len(resto) and " " in resto[:corte]:
                    corte = resto.rfind(" ", 0, corte) + 1
                lineas.append(resto[:corte].rstrip())
                resto = resto[corte:].lstrip()
        for linea in lineas:
            tw = text_width(linea, f_reg)
            draw.text((ancho - margen_x - tw, y), linea, font=f_reg, fill=c_titulo)
            y += interlinea
    y += 4

    # Línea separadora
    draw.line([(margen_x, y), (ancho - margen_x, y)], fill=c_titulo, width=1)
    y += 12

    if _operaciones is not None:
        y = draw.guia_horizontal(y, f_compacta)

    # Headers de columna
    if not _para_impresion:
        draw.text((col_costo_x, y), "COSTO", font=f_header, fill=c_sec)
    draw.text((col_producto_x, y), "PRODUCTO", font=f_header, fill=c_titulo)
    venta_h = "VENTA"
    tw = text_width(venta_h, f_header)
    draw.text((col_venta_x - tw, y), venta_h, font=f_header, fill=c_titulo)
    y += interlinea

    inicio_productos = y
    cortes_pdf = [y]

    # ---- Productos (ordenados por venta descendente) ----
    for costo, venta, lineas, alto_fila in filas_producto:
        if not _para_impresion:
            draw.text((col_costo_x, y), f"${costo:,.2f}", font=f_reg, fill=c_costo)
        for indice_linea, linea in enumerate(lineas):
            texto, fuente = linea if isinstance(linea, tuple) else (linea, f_producto)
            draw.text((col_producto_x, y + indice_linea * paso_texto), texto,
                      font=fuente, fill=c_titulo)
        venta_txt = f"${venta:,.2f}"
        tw = text_width(venta_txt, f_producto)
        draw.text((col_venta_x - tw, y), venta_txt, font=f_producto, fill=c_venta)
        y += alto_fila
        cortes_pdf.append(y)

    y += 4
    draw.line([(margen_x, y), (ancho - margen_x, y)], fill=c_titulo, width=1)
    y += 10

    # ---- Totales ----
    # Zona del PROVEEDOR (izquierda de la línea de corte en col_producto_x):
    # COSTO y DIF compactos, sobre dos líneas cada uno para no rebasar la línea
    # de corte. La imagen se recorta por col_producto_x al entregar al cliente.
    y_izq_inicio = y
    ancho_zona_izq = col_producto_x - col_costo_x - 8  # 8px de margen interno

    def dibujar_compacto_izq(y_local, label, valor, color):
        """Dibuja label y valor en la zona estrecha izquierda. Si no caben en una
        sola línea las pone en dos líneas."""
        linea_completa = f"{label} {valor}"
        if text_width(linea_completa, f_compacta) <= ancho_zona_izq:
            draw.text((col_costo_x, y_local), linea_completa, font=f_compacta, fill=color)
            return y_local + 14
        # No cabe: poner label arriba y valor abajo
        draw.text((col_costo_x, y_local), label, font=f_compacta, fill=color)
        draw.text((col_costo_x, y_local + 12), valor, font=f_compacta, fill=color)
        return y_local + 26

    if not _para_impresion:
        y_izq = y_izq_inicio
        y_izq = dibujar_compacto_izq(
            y_izq, "COSTO:", f"${totales['subtotal_costo']:,.2f}", c_sec
        )
        y_izq = dibujar_compacto_izq(
            y_izq,
            "DIF:",
            f"${totales['utilidad']:,.2f} ({totales['utilidad_pct']:.1f}%)",
            c_sec,
        )

    # Zona del CLIENTE (derecha de la línea de corte): Productos / Subtotal / Envío / Descuento / TOTAL
    # Se cuentan renglones del pedido completo, incluidos productos repetidos.
    productos_txt = f"Productos: {len(productos)}"
    tw = text_width(productos_txt, f_reg)
    draw.text((col_venta_x - tw, y), productos_txt, font=f_reg, fill=c_titulo)
    y += interlinea

    sub_txt = f"Subtotal Venta : ${totales['subtotal_venta']:,.2f}"
    tw = text_width(sub_txt, f_subtotal)
    draw.text((col_venta_x - tw, y), sub_txt, font=f_subtotal, fill=c_venta)
    y += interlinea

    if totales["costo_envio"] > 0:
        env_txt = f"Envio : ${totales['costo_envio']:,.2f}"
        tw = text_width(env_txt, f_reg)
        draw.text((col_venta_x - tw, y), env_txt, font=f_reg, fill=c_titulo)
        y += interlinea

    if pedido["descuento"] > 0:
        desc_txt = f"Descuento : -${pedido['descuento']:,.2f}"
        tw = text_width(desc_txt, f_reg)
        draw.text((col_venta_x - tw, y), desc_txt, font=f_reg, fill=c_sec)
        y += interlinea

    # Línea fina antes del total (solo en zona cliente)
    draw.line([(col_producto_x, y), (ancho - margen_x, y)], fill=c_titulo, width=1)
    y += 8

    total_txt = f"TOTAL : ${totales['nuevo_total']:,.2f}"
    if _para_impresion and text_width(total_txt, f_total_bold) > col_venta_x - col_producto_x:
        draw.text((col_producto_x, y), "TOTAL", font=f_total_bold, fill=c_venta)
        y += f_total_bold.size + 8
        total_txt = f"${totales['nuevo_total']:,.2f}"
    tw = text_width(total_txt, f_total_bold)
    draw.text((col_venta_x - tw, y), total_txt, font=f_total_bold, fill=c_venta)
    y += interlinea + 8

    # Asegurar que el ticket no termine antes de que acabe la zona izquierda
    if not _para_impresion:
        y = max(y, y_izq + 4)

    gracias = "GRACIAS POR TU COMPRA"
    tw = text_width(gracias, f_subtotal)
    # Centrado en zona cliente (entre col_producto_x y borde derecho), no en ancho total
    draw.text((centro_cliente - tw // 2, y), gracias, font=f_subtotal, fill=c_titulo)

    if _para_pdf:
        # Solo el PDF elimina el espacio vacío sobrante del pie.
        fin = min(img.height, y + 40)
        imagen_pdf = img.crop((0, 0, ancho, fin))
        return imagen_pdf, cortes_pdf + [fin], inicio_productos, imagen_pdf.crop((0, 0, ancho, inicio_productos))

    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def generar_remision_png(pedido, _para_pdf=False, _para_impresion=False, _operaciones=None, _origen_guia=None):
    """Genera la imagen del ticket y devuelve los bytes PNG.
    Layout estilo Imagen 2: header centrado, 3 columnas (COSTO | PRODUCTO | VENTA),
    totales abajo a la derecha.
    """
    preparar_remision(pedido)
    productos = pedido["productos"]
    totales = totales_pedido(pedido)

    # ---- Configuración de fuentes ----
    try:
        if FUENTE_REG and FUENTE_BOLD:
            f_titulo = ImageFont.truetype(FUENTE_BOLD, 16)
            f_header = ImageFont.truetype(FUENTE_BOLD, 13)
            f_reg = ImageFont.truetype(FUENTE_REG, 13)
            f_total_bold = ImageFont.truetype(FUENTE_BOLD, 14)
            f_compacta = ImageFont.truetype(FUENTE_REG, 10)  # para COSTO/DIF en zona estrecha
        else:
            raise IOError("Fuentes no encontradas")
    except (IOError, OSError):
        default = ImageFont.load_default()
        f_titulo = default
        f_header = default
        f_reg = default
        f_total_bold = default
        f_compacta = default

    if _para_impresion:
        f_titulo, f_header, f_reg, f_total_bold, f_compacta = fuentes_ticket_mp210()

    f_producto = f_header if _para_impresion else f_reg
    f_subtotal = f_header if _para_impresion else f_total_bold

    # ---- Dimensiones ----
    ancho = 440
    margen_x = 20
    interlinea = 32 if _para_impresion else 26
    interlinea_pequena = 22

    # Medir y envolver cada descripción dentro de su columna, sin mover importes.
    medidor = ImageDraw.Draw(Image.new("RGB", (1, 1)))
    def medir(texto):
        bbox = medidor.textbbox((0, 0), texto, font=f_producto)
        return bbox[2] - bbox[0]

    def envolver(texto, fuente=f_reg, limite=290):
        lineas, linea = [], ""
        for palabra in str(texto).split():
            candidato = (linea + " " + palabra).strip()
            if medidor.textbbox((0, 0), candidato, font=fuente)[2] <= limite:
                linea = candidato
            else:
                if linea:
                    lineas.append(linea)
                linea = ""
                for caracter in palabra:
                    if linea and medidor.textbbox((0, 0), linea + caracter, font=fuente)[2] > limite:
                        lineas.append(linea)
                        linea = ""
                    linea += caracter
        if linea:
            lineas.append(linea)
        return lineas

    emisor = pedido.get("emisor_remision", {})
    campos_emisor = ("domicilio", "lugar", "cp") if _para_impresion else ("nombre", "rfc", "regimen", "domicilio", "lugar", "cp")
    faltantes = [k for k in campos_emisor if not emisor.get(k)]
    # Bloques visuales medidos en el ancho que conserva el cliente al recortar.
    lineas_encabezado = []
    lineas_pie = []
    def agregar_texto(destino, texto, fuente=f_reg, centrado=False):
        for linea in envolver(texto, fuente):
            destino.append((linea, fuente, centrado))
    def separar(destino):
        destino.append((None, None, False))

    if _para_impresion:
        for titulo in ("FRUTIVERDURA", "A DOMICILIO"):
            agregar_texto(lineas_encabezado, titulo, f_titulo, True)
    else:
        agregar_texto(lineas_encabezado, emisor.get("nombre") or "NOMBRE DEL NEGOCIO", f_titulo, True)
    agregar_texto(lineas_encabezado, emisor.get("domicilio") or "Domicilio: pendiente", centrado=True)
    agregar_texto(lineas_encabezado,
                  (emisor.get("lugar") or "Lugar: pendiente") + " · C.P. " + (emisor.get("cp") or "pendiente"), centrado=True)
    if not _para_impresion:
        agregar_texto(lineas_encabezado, "RFC: " + (emisor.get("rfc") or "pendiente"), centrado=True)
    if not _para_impresion:
        agregar_texto(lineas_encabezado, "Régimen fiscal: " + (emisor.get("regimen") or "pendiente"), centrado=True)
    if faltantes:
        agregar_texto(lineas_encabezado, "BORRADOR: completar datos del emisor", centrado=True)
    separar(lineas_encabezado)
    agregar_texto(lineas_encabezado, "DATOS DEL CLIENTE", f_header, True)
    agregar_texto(lineas_encabezado, pedido["cliente"], centrado=True)
    if pedido.get("domicilio_entrega"):
        agregar_texto(lineas_encabezado, "Entrega: " + pedido["domicilio_entrega"], centrado=True)
    separar(lineas_encabezado)
    agregar_texto(lineas_encabezado, "NOTA DE REMISIÓN", f_header if _para_impresion else f_titulo, True)
    agregar_texto(lineas_encabezado, "Folio: " + pedido["folio_remision"], centrado=True)
    agregar_texto(lineas_encabezado, "Expedición: " + pedido["fecha_emision"], centrado=True)
    if pedido.get("fecha_custom"):
        agregar_texto(lineas_encabezado, "Fecha del pedido: " + pedido["fecha_custom"].split()[0], centrado=True)
    agregar_texto(lineas_encabezado, "Contacto de venta: " + pedido["contacto"], centrado=True)
    agregar_texto(lineas_encabezado, "Tel.: " + pedido.get("telefono", ""), centrado=True)
    agregar_texto(lineas_encabezado, "Importes en MXN", centrado=True)

    separar(lineas_pie)
    agregar_texto(lineas_pie, "PAGO", f_header)
    agregar_texto(lineas_pie, "Estado: " + pedido.get("estado_pago", "Por confirmar"))
    if pedido.get("medio_pago"):
        agregar_texto(lineas_pie, "Medio: " + pedido["medio_pago"])
    if pedido.get("cfdi_referencia"):
        agregar_texto(lineas_pie, "CFDI relacionado: " + pedido["cfdi_referencia"])
    separar(lineas_pie)
    agregar_texto(lineas_pie, "RECEPCIÓN DE MERCANCÍA", f_header)
    if pedido.get("observaciones_remision"):
        agregar_texto(lineas_pie, "Observaciones: " + pedido["observaciones_remision"])
    for texto in ["Recibió: __________________________", "Firma: ___________________________",
                  "Fecha y hora: _____________________"]:
        agregar_texto(lineas_pie, texto)
    separar(lineas_pie)
    agregar_texto(lineas_pie, "GRACIAS POR TU COMPRA", f_subtotal, True)
    agregar_texto(lineas_pie, "Este documento no es un CFDI.", f_compacta, True)
    agregar_texto(lineas_pie, "La recepción no acredita el pago.", f_compacta, True)

    productos_ord = sorted(productos, key=lambda p: p[3], reverse=True)
    ancho_venta = max([medir(f"${p[3]:,.2f}") for p in productos_ord] + [medir("VENTA")])
    ancho_producto = max(1, ancho - margen_x - ancho_venta - 12 - 130)
    filas_producto = []
    paso_texto = max(18, f_producto.getbbox("Ágj")[3] - f_producto.getbbox("Ágj")[1] + 4)
    for producto_linea in productos_ord:
        nombre, gramos, costo, venta = producto_linea
        lineas, linea = [], ""
        cantidad = cantidad_etiqueta(producto_linea, termico=_para_impresion)
        palabras = [*nombre.split(), cantidad] if _para_impresion else f"{nombre} {cantidad}".split()
        for palabra in palabras:
            candidato = f"{linea} {palabra}".strip()
            if medir(candidato) <= ancho_producto:
                linea = candidato
                continue
            if linea:
                lineas.append(linea)
                linea = ""
            # También soportar nombres largos sin espacios.
            for caracter in palabra:
                if linea and medir(linea + caracter) > ancho_producto:
                    lineas.append(linea)
                    linea = ""
                linea += caracter
        if linea:
            lineas.append(linea)
        if cantidad_linea(producto_linea) > 0:
            detalle = f"P. unitario: {etiqueta_precio_unitario(producto_linea)}"
            for renglon in envolver(detalle, limite=290 if _para_impresion else ancho_producto):
                lineas.append((renglon, f_reg))
        filas_producto.append((costo, venta, lineas, max(interlinea, len(lineas) * paso_texto + 8)))

    # Calcular altura dinámicamente
    alto = 50 + len(lineas_encabezado) * 22 + len(lineas_pie) * 22 + 60  # datos y firmas
    alto += interlinea  # fecha
    alto += interlinea  # PEDIDO
    alto += interlinea + 12  # CONTACTO + espacio antes de la línea
    alto += interlinea  # línea separadora
    alto += interlinea  # header columnas
    alto += 10  # espacio
    alto += sum(fila[3] for fila in filas_producto)  # filas con altura variable
    alto += 18  # línea separadora
    alto += 70  # bloque compacto COSTO + DIF (5 líneas pequeñas)
    alto += interlinea  # Número de productos en zona cliente
    alto += interlinea  # Subtotal venta
    if totales["costo_envio"] > 0:
        alto += interlinea
    if pedido["descuento"] > 0:
        alto += interlinea
    alto += interlinea  # línea + total
    alto += 30  # GRACIAS
    alto += 20  # margen inferior

    # ---- Colores ----
    c_fondo = (255, 255, 255)
    c_titulo = (0, 0, 0)
    c_venta = (0, 0, 0) if _para_impresion else (0, 102, 204)
    c_costo = (204, 0, 0)
    c_sec = (0, 0, 0) if _para_impresion else (120, 120, 120)

    img = Image.new("RGB", (ancho, alto), c_fondo)
    draw = ImageDraw.Draw(img)
    if _operaciones is not None:
        draw = _DibujoTicketImpreso(draw, _operaciones, _origen_guia)

    # Helper: medir ancho de texto (compatible con varias versiones de PIL)
    def text_width(texto, fuente):
        try:
            bbox = draw.textbbox((0, 0), texto, font=fuente)
            return bbox[2] - bbox[0]
        except AttributeError:
            return draw.textlength(texto, font=fuente)

    # ---- Posiciones de columnas ----
    col_costo_x = margen_x  # alineado izquierda
    col_producto_x = 130  # alineado izquierda, cabe a partir de aquí
    col_venta_x = ancho - margen_x  # alineado derecha

    # ---- Encabezado ----
    # El centro de los textos para el cliente es la zona entre col_producto_x y borde derecho.
    # Esto es porque el ticket se recorta en col_producto_x (línea de corte): la izquierda
    # es info para el contacto/proveedor, la derecha es lo que ve el cliente.
    centro_cliente = (col_producto_x + (ancho - margen_x)) // 2

    y = 18
    def dibujar_bloques(lineas, y_actual):
        for texto, fuente, centrado in lineas:
            if texto is None:
                draw.line([(col_producto_x, y_actual + 8), (col_venta_x, y_actual + 8)], fill=c_sec, width=1)
            else:
                x = centro_cliente - text_width(texto, fuente) / 2 if centrado else col_producto_x
                draw.text((x, y_actual), texto, font=fuente, fill=c_titulo)
            y_actual += (max(26, fuente.size + 8) if fuente else 26) if _para_impresion else 22
        return y_actual

    y = dibujar_bloques(lineas_encabezado, y)
    y += 8

    # Línea separadora
    draw.line([(margen_x, y), (ancho - margen_x, y)], fill=c_titulo, width=1)
    y += 12

    if _operaciones is not None:
        y = draw.guia_horizontal(y, f_compacta)

    # Headers de columna
    if not _para_impresion:
        draw.text((col_costo_x, y), "COSTO", font=f_header, fill=c_sec)
    draw.text((col_producto_x, y), "PRODUCTO", font=f_header, fill=c_titulo)
    venta_h = "VENTA"
    tw = text_width(venta_h, f_header)
    draw.text((col_venta_x - tw, y), venta_h, font=f_header, fill=c_titulo)
    y += interlinea

    inicio_productos = y
    cortes_pdf = [y]

    # ---- Productos (ordenados por venta descendente) ----
    for costo, venta, lineas, alto_fila in filas_producto:
        if not _para_impresion:
            draw.text((col_costo_x, y), f"${costo:,.2f}", font=f_reg, fill=c_costo)
        for indice_linea, linea in enumerate(lineas):
            texto, fuente = linea if isinstance(linea, tuple) else (linea, f_producto)
            draw.text((col_producto_x, y + indice_linea * paso_texto), texto,
                      font=fuente, fill=c_titulo)
        venta_txt = f"${venta:,.2f}"
        tw = text_width(venta_txt, f_producto)
        draw.text((col_venta_x - tw, y), venta_txt, font=f_producto, fill=c_venta)
        y += alto_fila
        cortes_pdf.append(y)

    y += 4
    draw.line([(margen_x, y), (ancho - margen_x, y)], fill=c_titulo, width=1)
    y += 10

    # ---- Totales ----
    # Zona del PROVEEDOR (izquierda de la línea de corte en col_producto_x):
    # COSTO y DIF compactos, sobre dos líneas cada uno para no rebasar la línea
    # de corte. La imagen se recorta por col_producto_x al entregar al cliente.
    y_izq_inicio = y
    ancho_zona_izq = col_producto_x - col_costo_x - 8  # 8px de margen interno

    def dibujar_compacto_izq(y_local, label, valor, color):
        """Dibuja label y valor en la zona estrecha izquierda. Si no caben en una
        sola línea las pone en dos líneas."""
        linea_completa = f"{label} {valor}"
        if text_width(linea_completa, f_compacta) <= ancho_zona_izq:
            draw.text((col_costo_x, y_local), linea_completa, font=f_compacta, fill=color)
            return y_local + 14
        # No cabe: poner label arriba y valor abajo
        draw.text((col_costo_x, y_local), label, font=f_compacta, fill=color)
        draw.text((col_costo_x, y_local + 12), valor, font=f_compacta, fill=color)
        return y_local + 26

    if not _para_impresion:
        y_izq = y_izq_inicio
        y_izq = dibujar_compacto_izq(
            y_izq, "COSTO:", f"${totales['subtotal_costo']:,.2f}", c_sec
        )
        y_izq = dibujar_compacto_izq(
            y_izq,
            "DIF:",
            f"${totales['utilidad']:,.2f} ({totales['utilidad_pct']:.1f}%)",
            c_sec,
        )

    # Zona del CLIENTE (derecha de la línea de corte): Productos / Subtotal / Envío / Descuento / TOTAL
    # Se cuentan renglones del pedido completo, incluidos productos repetidos.
    productos_txt = f"Productos: {len(productos)}"
    tw = text_width(productos_txt, f_reg)
    draw.text((col_venta_x - tw, y), productos_txt, font=f_reg, fill=c_titulo)
    y += interlinea

    sub_txt = f"Subtotal Venta : ${totales['subtotal_venta']:,.2f}"
    tw = text_width(sub_txt, f_subtotal)
    draw.text((col_venta_x - tw, y), sub_txt, font=f_subtotal, fill=c_venta)
    y += interlinea

    if totales["costo_envio"] > 0:
        env_txt = f"Envio : ${totales['costo_envio']:,.2f}"
        tw = text_width(env_txt, f_reg)
        draw.text((col_venta_x - tw, y), env_txt, font=f_reg, fill=c_titulo)
        y += interlinea

    if pedido["descuento"] > 0:
        desc_txt = f"Descuento : -${pedido['descuento']:,.2f}"
        tw = text_width(desc_txt, f_reg)
        draw.text((col_venta_x - tw, y), desc_txt, font=f_reg, fill=c_sec)
        y += interlinea

    # Línea fina antes del total (solo en zona cliente)
    draw.line([(col_producto_x, y), (ancho - margen_x, y)], fill=c_titulo, width=1)
    y += 8

    total_txt = f"TOTAL : ${totales['nuevo_total']:,.2f}"
    if _para_impresion and text_width(total_txt, f_total_bold) > col_venta_x - col_producto_x:
        draw.text((col_producto_x, y), "TOTAL", font=f_total_bold, fill=c_venta)
        y += f_total_bold.size + 8
        total_txt = f"${totales['nuevo_total']:,.2f}"
    tw = text_width(total_txt, f_total_bold)
    draw.text((col_venta_x - tw, y), total_txt, font=f_total_bold, fill=c_venta)
    y += interlinea + 8

    # Asegurar que el ticket no termine antes de que acabe la zona izquierda
    if not _para_impresion:
        y = max(y, y_izq + 4)

    y = dibujar_bloques(lineas_pie, y + 8)
    img = img.crop((0, 0, ancho, min(alto, y + 20)))

    if _para_pdf:
        # Solo el PDF elimina el espacio vacío sobrante del pie.
        fin = min(img.height, y + 40)
        imagen_pdf = img.crop((0, 0, ancho, fin))
        # Repetir TODOS los datos de remisión en un encabezado compacto,
        # usando también la zona izquierda para dejar espacio a los productos.
        f_pdf = ImageFont.truetype(FUENTE_REG, 12) if FUENTE_REG else f_reg
        encabezado_pdf = Image.new("RGB", (ancho, 18 + len(lineas_encabezado) * 14 + 36), "white")
        d_pdf = ImageDraw.Draw(encabezado_pdf)
        y_pdf = 10
        for texto, _, _ in lineas_encabezado:
            if texto is None:
                d_pdf.line((20, y_pdf + 7, ancho - 20, y_pdf + 7), fill=c_sec)
            else:
                d_pdf.text((20, y_pdf), texto, font=f_pdf, fill=c_titulo)
            y_pdf += 14
        encabezado_pdf.paste(img.crop((0, inicio_productos - 26, ancho, inicio_productos)), (0, y_pdf + 8))
        return imagen_pdf, cortes_pdf + [fin], inicio_productos, encabezado_pdf

    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def preparar_bloques_ticket_pdf(pedido):
    """Recorta solo espacios blancos; conserva textos, colores y orden del PNG."""
    from PIL import ImageChops
    generador = generar_remision_png if pedido.get("tipo") == "factura" else generar_ticket_normal_png
    imagen, cortes, inicio_productos, _ = generador(pedido, _para_pdf=True)
    encabezado = imagen.crop((0, 0, imagen.width, inicio_productos))
    bloques = []
    for indice, (inicio, fin) in enumerate(zip(cortes, cortes[1:])):
        recorte = imagen.crop((0, inicio, imagen.width, fin))
        caja = ImageChops.difference(recorte, Image.new("RGB", recorte.size, "white")).getbbox()
        # En el pie se conservan todos los espacios internos de totales y firmas.
        es_pie = indice == len(cortes) - 2
        altura = min(recorte.height, (caja[3] + (10 if es_pie else 5)) if caja else 10)
        recorte = recorte.crop((0, 0, recorte.width, altura))
        bloques.append({"imagen": recorte, "indice": indice, "es_pie": es_pie})
    return encabezado, bloques


def encabezado_continuacion_pdf(pedido, encabezado_original):
    """Identificación breve; los datos completos ya están en el primer recuadro."""
    fuente = ImageFont.truetype(FUENTE_REG, 13) if FUENTE_REG else ImageFont.load_default()
    medidor = ImageDraw.Draw(Image.new("RGB", (1, 1)))
    lineas = []
    textos = ["PEDIDO: " + str(pedido["cliente"]).upper()]
    if pedido.get("folio_remision"):
        textos.append("Folio: " + str(pedido["folio_remision"]))
    for texto in textos:
        linea = ""
        for caracter in texto:
            if linea and medidor.textlength(linea + caracter, font=fuente) > 290:
                lineas.append(linea)
                linea = ""
            linea += caracter
        if linea:
            lineas.append(linea)
    alto = 8 + len(lineas) * 18 + 34
    imagen = Image.new("RGB", (440, alto), "white")
    draw = ImageDraw.Draw(imagen)
    for i, linea in enumerate(lineas):
        draw.text((130, 4 + i * 18), linea, font=fuente, fill="black")
    y = 8 + len(lineas) * 18
    draw.line((20, y, 420, y), fill=(120, 120, 120))
    imagen.paste(encabezado_original.crop((0, encabezado_original.height - 26, 440, encabezado_original.height)), (0, y + 8))
    return imagen


def componer_tickets_pdf(pedidos, _con_traza=False):
    """Carta horizontal, dos columnas, escala fija de 100 dpi y margen >= 1 cm.

    Cada recuadro es una parte del ticket y tiene el mismo tamaño de corte.
    No se reordenan pedidos ni productos.
    Datos completos solo al inicio; encabezados breves en las continuaciones.
    """
    from collections import deque
    ancho_hoja, alto_hoja = 1100, 850
    margen_superior, fondo_columna = 40, 774
    margen_x, separacion, ancho_ticket = 90, 40, 440
    alto_etiqueta = 24
    fuente = ImageFont.truetype(FUENTE_REG, 12) if FUENTE_REG else ImageFont.load_default()
    paginas, registros = [], []
    columna, y = 0, margen_superior

    def nueva_hoja():
        imagen = Image.new("RGB", (ancho_hoja, alto_hoja), "white")
        paginas.append(imagen)
        return imagen

    pagina = nueva_hoja()
    for indice_pedido, pedido in enumerate(pedidos):
        encabezado_inicial, originales = preparar_bloques_ticket_pdf(pedido)
        encabezado_breve = encabezado_continuacion_pdf(pedido, encabezado_inicial)
        capacidad_breve = fondo_columna - margen_superior - alto_etiqueta - encabezado_breve.height
        capacidad_inicial = fondo_columna - margen_superior - alto_etiqueta - encabezado_inicial.height
        if min(capacidad_inicial, capacidad_breve) <= 0:
            raise ValueError("Los datos del encabezado son demasiado extensos para el PDF. Acorta esos datos.")
        bloques, partes = deque(originales), []
        while bloques:
            encabezado = encabezado_breve if partes else encabezado_inicial
            capacidad = fondo_columna - margen_superior - alto_etiqueta - encabezado.height
            espacio = fondo_columna - y - alto_etiqueta - encabezado.height
            # Un recuadro por columna, incluso si el pedido es corto.
            # El espacio sobrante permanece en blanco para recortar parejo.
            if y > margen_superior:
                columna += 1
                y = margen_superior
                if columna == 2:
                    columna = 0
                    pagina = nueva_hoja()
                continue
            elegidos = []
            while bloques and bloques[0]["imagen"].height <= espacio:
                bloque = bloques.popleft()
                elegidos.append(bloque)
                espacio -= bloque["imagen"].height
            if not elegidos:
                # Excepción: una sola descripción o pie mayor que la columna.
                # Cortar solo en un renglón blanco, sin perder contenido.
                bloque = bloques.popleft()
                imagen = bloque["imagen"]
                gris = imagen.convert("L")
                corte = min(espacio, imagen.height)
                while corte > 0 and gris.crop((0, corte - 1, imagen.width, corte)).getextrema()[0] < 250:
                    corte -= 1
                if corte <= 0:
                    raise ValueError("No se encontró un salto seguro para este ticket.")
                elegidos.append(dict(bloque, imagen=imagen.crop((0, 0, 440, corte))))
                if corte < imagen.height:
                    bloques.appendleft(dict(bloque, imagen=imagen.crop((0, corte, 440, imagen.height))))
            x = margen_x + columna * (ancho_ticket + separacion)
            etiqueta_y = y
            y += alto_etiqueta
            pagina.paste(encabezado, (x, y))
            y += encabezado.height
            contenido_y = y
            for bloque in elegidos:
                pagina.paste(bloque["imagen"], (x, y))
                y += bloque["imagen"].height
            registro = {"pedido": indice_pedido, "hoja": len(paginas), "columna": columna,
                        "x": x, "etiqueta_y": etiqueta_y, "abajo": y,
                        "marco_abajo": fondo_columna + 6,
                        "encabezado": encabezado.height, "contenido_y": contenido_y,
                        "bloques": [(b["indice"], b["imagen"].height) for b in elegidos]}
            partes.append(registro)
            registros.append(registro)
            y = fondo_columna + 1
        for numero, parte in enumerate(partes, 1):
            draw = ImageDraw.Draw(paginas[parte["hoja"] - 1])
            parte["pagina_ticket"] = numero
            parte["paginas_ticket"] = len(partes)
            draw.rectangle((parte["x"] + 4, parte["etiqueta_y"],
                            parte["x"] + ancho_ticket - 4, parte["marco_abajo"]),
                           outline=(190, 190, 190), width=1)
            draw.text((parte["x"] + 130, parte["etiqueta_y"] + 5),
                      f"Parte {numero} de {len(partes)}", font=fuente, fill=(90, 90, 90))
    if not registros:
        raise ValueError("Agrega al menos un pedido para descargar el PDF.")
    return (paginas, registros) if _con_traza else paginas

def generar_tickets_pdf(pedidos):
    """Descarga conjunta o individual con el mismo acomodo automático."""
    paginas = componer_tickets_pdf(pedidos)
    buf = io.BytesIO()
    paginas[0].save(buf, format="PDF", save_all=True, append_images=paginas[1:],
                    resolution=100.0, quality=95, subsampling=0)
    return buf.getvalue()

# ============================
# Sidebar: catálogo y status
# ============================
with st.sidebar:
    st.title("🥬 Frutiverdura")

    with st.expander("Datos del establecimiento para tickets y factura / remisión", expanded=False):
        st.caption("Los datos del emisor están precargados. Puedes revisarlos o corregirlos; se conservan en esta sesión y en los tickets generados.")
        emisor_config = dict(st.session_state.get("emisor_remision", {}))
        for campo, valor in DOMICILIO_EMISOR_PREDETERMINADO.items():
            if not emisor_config.get(campo):
                emisor_config[campo] = valor
            widget_key = f"remision_emisor_{campo}"
            if not st.session_state.get(widget_key):
                st.session_state[widget_key] = emisor_config[campo]
        emisor_nuevo = {}
        for campo, etiqueta in [("nombre", "Nombre completo o razón social"), ("rfc", "RFC del emisor"),
                                ("regimen", "Régimen fiscal"), ("domicilio", "Domicilio del establecimiento"),
                                ("lugar", "Municipio y estado de expedición"), ("cp", "Código postal de expedición")]:
            emisor_nuevo[campo] = st.text_input(etiqueta, value=emisor_config.get(campo, ""),
                                               key=f"remision_emisor_{campo}").strip()
        emisor_nuevo["rfc"] = emisor_nuevo["rfc"].upper()
        st.session_state["emisor_remision"] = emisor_nuevo
        if not all(emisor_nuevo.values()):
            st.info("El documento mostrará BORRADOR mientras falten datos del emisor.")
        st.caption("La nota de remisión no sustituye la factura fiscal (CFDI).")

    st.subheader("Catálogo")
    if "catalogo_activo" not in st.session_state:
        st.session_state["catalogo_activo"] = "MENUDEO"
        st.session_state["selector_catalogo"] = "MENUDEO"
        # Una sesión anterior a esta versión no tiene procedencia verificada.
        st.session_state["precios_dict"] = {}
        st.session_state["costos_dict"] = {}
        st.session_state["catalogo_cargado"] = None
    modalidad = st.selectbox(
        "Lista de precios",
        list(CATALOGOS),
        key="selector_catalogo",
        on_change=cambiar_catalogo_activo,
        help="Cada lista usa exclusivamente su propia hoja del mismo archivo.",
    )
    if modalidad == "MAYOREO":
        st.subheader("Envío para negocios")
        st.session_state["config_envio_negocios"] = st.number_input(
            "Tarifa de envío ($)", min_value=0.0,
            value=float(st.session_state.get("config_envio_negocios", COSTO_ENVIO)),
            step=1.0, format="%.2f", key="tarifa_envio_negocios_widget")
        st.caption("Envío gratis en pedidos de más de 35 kg. Con 35 kg o menos se cobra esta tarifa. "
                   "Aplica al catálogo y a los pedidos nuevos. Se conserva durante esta sesión.")
    config_catalogo = CATALOGOS[modalidad]
    st.caption("Precio/costo: por kg si UNIDAD=kg; por pieza si UNIDAD=pz; por costal si UNIDAD=costal.")
    st.caption(f"Hoja: {config_catalogo['hoja']} · "
        f"Producto: {chr(65 + config_catalogo['producto'])} · "
        f"Costo por unidad: {chr(65 + config_catalogo['costo'])} · "
        f"Venta por unidad: {chr(65 + config_catalogo['precio'])}")
    st.button("🔄 Cargar / Recargar catálogo", on_click=recargar_catalogo_activo)
    if st.session_state.get("error_catalogo"):
        st.error(st.session_state["error_catalogo"])
        if st.session_state.get("catalogo_cargado") == modalidad:
            st.warning("No se pudo actualizar. Conservas los precios anteriores y tus borradores.")
        else:
            st.info("Revisa los permisos de la hoja y vuelve a cargar.")
    if st.session_state.get("confirmar_recarga"):
        st.warning("Hay cambios de catálogo. Si actualizas, tendrás que volver a procesar las vistas previas. Se conservan el texto y los tickets.")
        st.button("Actualizar y descartar vistas previas", on_click=recargar_catalogo_activo, args=(True,))
        st.button("Conservar precios anteriores", on_click=st.session_state.pop, args=("confirmar_recarga", None))
    if st.session_state.get("catalogo_restaurado"):
        st.caption("Lista recuperada de esta sesión. Pulsa Recargar catálogo para consultar precios nuevos.")
    if st.session_state.get("catalogo_cargado") == modalidad:
        st.success(f"{modalidad}: {len(st.session_state.precios_dict)} productos cargados")
    else:
        st.info(f"Carga {modalidad} para usar las funciones de precios. Facturación SAT está disponible sin cargarlo.")
    with st.expander("➕ Agregar producto nuevo"):
        nuevo_guardado = formulario_nuevo_producto("panel_lateral")
        if nuevo_guardado:
            st.rerun()
    with st.expander("✏️ Cambiar unidad y precios de un producto existente"):
        st.caption("Selecciona una fila ya registrada. Al cambiar de kg a pz o costal, "
                   "especifica el costo y precio por esa NUEVA unidad. Se actualizará Google Sheets.")
        if st.session_state.get("catalogo_cargado") == modalidad and st.session_state.precios_dict:
            opciones_editar = sorted(st.session_state.precios_dict)
            producto_editar = st.selectbox("Producto a modificar", opciones_editar, key=f"editor_unidad_prod_{modalidad}")
            datos = st.session_state.precios_dict[producto_editar]
            datos_costo = st.session_state.costos_dict[producto_editar]
            with st.form(f"editor_presentacion_{modalidad}_{producto_editar}"):
                base_anterior = datos["unidad_base"]
                unidad_editar = st.selectbox("Unidad de venta", UNIDADES_BASE,
                    index=UNIDADES_BASE.index(base_anterior),
                    format_func=lambda x: {"kg": "Kg", "pz": "Pieza", "costal": "Costal"}[x])
                costo_editar = st.number_input("Costo por unidad ($)", min_value=0.0,
                    value=float(datos_costo["costo_unitario"]), format="%.2f")
                venta_editar = st.number_input("Precio de venta por unidad ($)", min_value=0.0,
                    value=float(datos["precio_unitario"]), format="%.2f")
                peso_editar = st.number_input("Gramos por pieza/costal (0 si no se conoce)",
                    min_value=0.0, value=float(datos["gramos_por_unidad"] if base_anterior != "kg" else 0),
                    step=100.0, help="Cuando UNIDAD es kg, este campo se fija automáticamente en 1,000 g.")
                confirmar = st.form_submit_button("Guardar cambios en Google Sheets")
            if confirmar:
                try:
                    fila_editada = actualizar_producto_existente(modalidad, producto_editar,
                        unidad_editar, peso_editar, costo_editar, venta_editar)
                    st.success(f"Actualizado {producto_editar.title()} en fila {fila_editada}.")
                    st.rerun()
                except Exception as error:
                    st.error(str(error))
        else:
            st.info("Carga el catálogo antes de editar un producto.")

    if st.session_state.get("aviso_producto_guardado"):
        st.success(st.session_state.pop("aviso_producto_guardado"))
    if st.session_state.get("ultima_lectura_catalogo"):
        st.caption("Última carga de la lista · " + st.session_state.ultima_lectura_catalogo)
    st.caption("Horarios de CDMX · Cada lista conserva sus tickets, gastos y textos de pedido durante esta sesión.")

    st.divider()
    st.subheader("Sesión")
    st.metric("Tickets generados", len(st.session_state.pedidos))
    with st.expander("Limpiar la lista activa"):
        st.caption("Se borrarán los tickets, gastos y pedidos en preparación de esta lista. El histórico de Sheets se conserva.")
        _confirmar_limpieza = st.button("Borrar datos de " + modalidad, type="secondary")
    if _confirmar_limpieza:
        st.session_state.pop("confirmar_recarga", None)
        st.session_state.pop("respaldo_v81", None)
        st.session_state.pedidos = []
        st.session_state.productos_actuales = []
        st.session_state.gastos_sesion = []
        st.session_state["historico_guardado_sesion"] = False
        st.session_state.pop("preview_pedidos", None)
        st.session_state.pop("factura_preview_pedidos", None)
        st.session_state.pegar_reset_count += 1
        st.session_state["factura_reset_count"] = st.session_state.get("factura_reset_count", 0) + 1
        st.rerun()


# ============================
# Main: tabs
# ============================
st.title("Frutiverdura a Domicilio")
st.caption(f"V8.1 · Lista activa: {st.session_state['catalogo_activo']} · "
    f"Hoja: {CATALOGOS[st.session_state['catalogo_activo']]['hoja']}")

catalogo_disponible = (st.session_state.get("catalogo_cargado") == st.session_state["catalogo_activo"]
                      and bool(st.session_state.precios_dict)
                      and set(st.session_state.precios_dict) == set(st.session_state.costos_dict))

def _pestanas_v81(lista, destino=None):
    import inspect
    if destino in lista and "default" in inspect.signature(st.tabs).parameters:
        return st.tabs(lista, default=destino)
    return st.tabs(lista)


_ruta_sat = str(st.query_params.get("sat","")).lower()
_rutas_sat = {"cliente":"Nueva factura","nueva":"Nueva factura","productos":"Productos","seguimiento":"Seguimiento"}
tab_pegar, tab_factura, tab_modificar, tab_resumen, tab_analisis, tab_mayoreo, tab_catalogo, tab_sat, tab_costos_masivos = _pestanas_v81(
    ["Tickets sin factura", "Factura", "✏️ Modificar", "📊 Resumen y Descarga",
     "📈 Análisis de clientes", "🛒 Lista de compra", "🛍️ Catálogo", "🧾 Facturación SAT", "💲 Actualizar costos"],
    "🧾 Facturación SAT" if _ruta_sat in _rutas_sat else None
)


# ============================
# Tab 2: Pegar pedido (parseo masivo)
# ============================
import re
import difflib


def leer_numero_pedido(numero):
    """Admite (500), (2,000), (2.000) y (1.5) sin multiplicar decimales."""
    valor = str(numero).strip().replace(" ", "")
    if not re.fullmatch(r"\d[\d.,]*", valor):
        raise ValueError(f"Cantidad no válida: {numero!r}")
    if re.fullmatch(r"\d{1,3}(?:[.,]\d{3})+", valor):
        return float(valor.replace(",", "").replace(".", ""))
    if "," in valor and "." in valor:
        # Se toma el separador que aparece al final como decimal.
        decimal = "," if valor.rfind(",") > valor.rfind(".") else "."
        miles = "." if decimal == "," else ","
        valor = valor.replace(miles, "").replace(decimal, ".")
    else:
        valor = valor.replace(",", ".")
    resultado = float(valor)
    if not (0 <= resultado <= 1_000_000):
        raise ValueError("Cantidad fuera de rango (0 a 1,000,000).")
    return resultado


def parsear_bloque_pedido(texto):
    """Extrae (cliente, [(descripcion, numero, origen), ...]).

    Soporta formatos variados:
      Abue Lucero
      * 1k dominico (1130)
      * 6 manzanas golden (772)

    También:
      Tienda Tamp
      - [x] Caja huevo 17,100
      - [ ] Pollo 2,500

    Y mezclas. Las viñetas válidas son: *, -, •, [x], [ ], 1., 1), etc.
    Los gramos pueden venir entre () o como número final, con o sin coma de miles.
    """
    lineas = [l.strip() for l in texto.strip().split("\n") if l.strip()]
    if not lineas:
        return None, []

    # El valor entre paréntesis se entrega sin asignarle unidad todavía.
    # La UNIDAD de la fila en Google Sheets decide si son g, pz o costales.
    # Regex para detectar viñetas, incluyendo checkboxes tipo Markdown [x] [ ] [X]
    patron_viñeta = r"^(?:(?:[\*\-\u2022]|\d+[\.\)])\s*(?:\[\s*[xX]?\s*\]\s*)?|\[\s*[xX]?\s*\]\s*)"

    cliente = None
    productos_raw = []
    for linea in lineas:
        es_viñeta = bool(re.match(patron_viñeta, linea))
        if not es_viñeta and cliente is None:
            cliente = linea
            continue
        # Quitar la viñeta y el checkbox
        contenido = re.sub(patron_viñeta, "", linea).strip()
        if not contenido:
            continue

        # Estrategia 1: número entre paréntesis al final, ej: "apio (1)"
        # Su unidad se resuelve DESPUÉS de encontrar el producto en el catálogo.
        gramos = None  # nombre heredado para conservar compatibilidad
        origen_cantidad = None
        m = re.search(r"\(\s*([\d.,]+)\s*\)\s*$", contenido)
        if m:
            gramos = leer_numero_pedido(m.group(1))
            origen_cantidad = "parentesis"
            contenido = contenido[:m.start()].strip()

        # Estrategia 2: gramos como número final sin paréntesis, ej: "Caja huevo 17,100"
        if gramos is None:
            m = re.search(r"([\d]{1,3}(?:[,.]\d{3})+|\d{3,6})\s*g?\s*$", contenido)
            if m:
                num_str = m.group(1).replace(",", "").replace(".", "")
                if num_str.isdigit():
                    posibles_gramos = int(num_str)
                    # Validar que sea un número razonable (10g a 100kg)
                    if 10 <= posibles_gramos <= 100000:
                        gramos = posibles_gramos
                        origen_cantidad = "peso_final"
                        contenido = contenido[: m.start()].strip()

        # Conservar la línea para que se corrija el peso en la vista previa.
        if gramos is None:
            gramos = 0

        # Limpiar descripción: quitar precios ($X), emojis, normalizar espacios
        desc = re.sub(r"\$\s*[\d.,]+", "", contenido)
        desc = "".join(c for c in desc if c.isascii() or c.isalpha() or c.isspace() or c in "/.")
        desc = re.sub(r"\s+", " ", desc).strip()
        # Quitar puntos sueltos al final
        desc = re.sub(r"[\.\,]+$", "", desc).strip()

        productos_raw.append((desc or contenido or linea, gramos, origen_cantidad))

    return cliente, productos_raw


# Aliases manuales: descripción literal o palabra clave -> nombre exacto en catálogo.
# Se aplican ANTES del matcher general. Las claves se buscan como palabra completa
# o como substring si tienen 4+ caracteres.
ALIASES_PRODUCTOS = {
    # Variantes de escritura del mismo queso, con y sin prefijo.
    **{
        f"{prefijo}{variante}": "queso mozzarella"
        for prefijo in ("", "queso ", "queso tipo ", "quesos ")
        for variante in ("mozzarella", "mozarella", "mozarela", "mozzarela",
                         "muzzarella", "muzzarela", "mosarela", "mozarrella")
    },
    # Sandía sin semilla
    "sandia sin semilla": "sandia",
    "sandía sin semilla": "sandia",
    "sandias sin semilla": "sandia",
    "sandías sin semilla": "sandia",
    "sandia sin semillas": "sandia",
    "sandía sin semillas": "sandia",
    "sandias sin semillas": "sandia",
    "sandías sin semillas": "sandia",
    "sandia s/s": "sandia",
    "sandía s/s": "sandia",

    "papa": "papa blanca",
    "papas": "papa blanca",
    "tomate": "tomate",
    "tomates": "tomate",
    "jitomate bola": "jitomate bola",
    "jitomates bola": "jitomate bola",
    "jito bola": "jitomate bola",
    "jitomate cherry": "jitomate cherry",
    "jitomates cherry": "jitomate cherry",
    "jito cherry": "jitomate cherry",
    "cherry": "jitomate cherry",
    "cherrys": "jitomate cherry",
    "cherries": "jitomate cherry",
    "jitomate saladet": "jitomate saladet",
    "jitomates saladet": "jitomate saladet",
    "jito saladet": "jitomate saladet",
    "jito": "jitomate",
    "jitos": "jitomate",
    "jitomate": "jitomate",
    "jitomates": "jitomate",
    "gouda": "queso gouda",
    "panela": "queso panela",
    "oaxaca": "queso oaxaca",
    "manchego": "queso manchego",
    "caja huevo": "caja huevo",
    "caja de huevo": "caja huevo",
    "cajas de huevo": "caja huevo",
    "cajas huevo": "caja huevo",
    "huevo": "huevo",
    "huevos": "huevo",
    "cartón de huevo": "huevo",
    "cartones de huevo": "huevo",
    "papas fritas": "papas fritas",
    # Aliases en inglés / nombres alternativos
    "blue berries": "mora azul",
    "blueberries": "mora azul",
    "blueberry": "mora azul",
    "blue berry": "mora azul",
    "raspberry": "frambuesa",
    "raspberries": "frambuesa",
    "blackberry": "zarzamora",
    "blackberries": "zarzamora",
    "strawberry": "fresa",
    "strawberries": "fresa",
    # Variantes de manzana (golden = amarilla)
    "manzana golden": "manzana amarilla",
    "manzanas golden": "manzana amarilla",
    "golden": "manzana amarilla",
    "manzana red": "manzana roja",
    "manzanas red": "manzana roja",
    # Churritos / churros
    "churritos": "churros",
    "churrito": "churros",
    # Limón amarillo (eureka) vs limón verde común
    "limon amarillo": "limon eureka",
    "limones amarillos": "limon eureka",
    "limón amarillo": "limon eureka",
    "limones amarillos": "limon eureka",
    "limon eureka": "limon eureka",
    "eureka": "limon eureka",
    # Cebolla morada (separada de cebolla blanca)
    "cebolla morada": "cebolla morada",
    "cebollas moradas": "cebolla morada",
    "cebolla blanca": "cebolla",
    "cebollas blancas": "cebolla",
    # Productos empacados en bolsa (distintos del fresco a granel)
    "bolsa espinaca": "bolsa espinaca",
    "bolsa de espinaca": "bolsa espinaca",
    "bolsas de espinaca": "bolsa espinaca",
    "espinaca en bolsa": "bolsa espinaca",
    "espinacas en bolsa": "bolsa espinaca",
    "bolsa apio": "bolsa apio",
    "bolsa de apio": "bolsa apio",
    "bolsas de apio": "bolsa apio",
    "apio en bolsa": "bolsa apio",
    "apios en bolsa": "bolsa apio",
    "bolsa lechuga": "bolsa lechuga",
    "bolsa de lechuga": "bolsa lechuga",
    "bolsas de lechuga": "bolsa lechuga",
    "lechuga en bolsa": "bolsa lechuga",
    "lechugas en bolsa": "bolsa lechuga",
        # Chile verde = chile de arbol verde
    "chile verde": "chile de arbol verde",
    "chiles verdes": "chile de arbol verde",
    "ch verde": "chile de arbol verde",
    "ch. verde": "chile de arbol verde",
    "chile v": "chile de arbol verde",
    "verde": "chile de arbol verde",

    # Plátano Tabasco
    "platano tabasco": "platano",
    "plátano tabasco": "platano",
    "platano tabasco": "platano",
    "platanos tabasco": "platano",
    "plátanos tabasco": "platano",
    "plat tabasco": "platano",
    "tabasco": "platano",

    # Naranja Valencia
    "naranja sin semilla": "naranja valencia",
    "naranjas sin semilla": "naranja valencia",
    "naranja sin semillas": "naranja valencia",
    "naranjas sin semillas": "naranja valencia",
    "naranja s/s": "naranja valencia",
    "naranjas s/s": "naranja valencia",
    "naranja ss": "naranja valencia",
    "naranjas ss": "naranja valencia",

    # Chile morrón = pimiento
    "chile morron": "pimiento",
    "chile morrón": "pimiento",
    "chiles morron": "pimiento",
    "chiles morrón": "pimiento",
    "morron": "pimiento",
    "morrón": "pimiento",
    "ch morron": "pimiento",
    "ch morrón": "pimiento",
    "ch. morron": "pimiento",
    "ch. morrón": "pimiento",
    "morron rojo": "pimiento",
    "morrón rojo": "pimiento",
    "morron verde": "pimiento",
    "morrón verde": "pimiento",
    "morron amarillo": "pimiento",
    "morrón amarillo": "pimiento",

    # Nuez de Brasil
    "nuez de brasil": "nuez de brasil",
    "nuez brasil": "nuez de brasil",
    "nuez brasileña": "nuez de brasil",
    "nuez brasilera": "nuez de brasil",
    "nuez brasilero": "nuez de brasil",
    "nuez brasil": "nuez de brasil",
    "nueces de brasil": "nuez de brasil",
    "nueces brasil": "nuez de brasil",
    "brasil": "nuez de brasil",

    # Papas botana
    "papas botana": "papas botana",
    "papa botana": "papas botana",
    "papas para botana": "papas botana",
    "papa para botana": "papas botana",
    "papa botanera": "papas botana",
    "papas botaneras": "papas botana",
    "botana": "papas botana",

    # Plátano macho
    "platano macho": "platano macho",
    "plátano macho": "platano macho",
    "platano macho": "platano macho",
    "platanos macho": "platano macho",
    "plátanos macho": "platano macho",
    "plat macho": "platano macho",
    "plat. macho": "platano macho",
    "macho": "platano macho",

    # Ajonjolí garapiñado
    "ajonjoli garapiñado": "AJONJOLI GARP",
    "ajonjolí garapiñado": "AJONJOLI GARP",
    "ajonjoli garapinado": "AJONJOLI GARP",
    "ajonjolí garapinado": "AJONJOLI GARP",
    "ajonjolis garapiñados": "AJONJOLI GARP",
    "ajonjolís garapiñados": "AJONJOLI GARP",
    "ajonjolis garapinados": "AJONJOLI GARP",
    "ajonjolís garapinados": "AJONJOLI GARP",
    "garapiñado de ajonjoli": "AJONJOLI GARP",
    "garapiñado de ajonjolí": "AJONJOLI GARP",
    "garapiñado ajonjoli": "AJONJOLI GARP",
    "garapiñado ajonjolí": "AJONJOLI GARP",
    "ajonjoli g": "AJONJOLI GARP",
    "ajonjolí g": "AJONJOLI GARP",
    "ajonjoli garap": "AJONJOLI GARP",
    "ajonjolí garap": "AJONJOLI GARP",
    "garapiñado": "AJONJOLI GARP",

        # Queso Manchego Rallado Nochebuena
    "queso manchego rallado nochebuena": "Queso Manchego Rallado Nochebuena",
    "queso manchego rallado noche buena": "Queso Manchego Rallado Nochebuena",
    "manchego rallado nochebuena": "Queso Manchego Rallado Nochebuena",
    "manchego rallado noche buena": "Queso Manchego Rallado Nochebuena",
    "queso manchego nochebuena rallado": "Queso Manchego Rallado Nochebuena",
    "queso manchego noche buena rallado": "Queso Manchego Rallado Nochebuena",

    # Almendra en hojuela
    "almendra en hojuela": "Almendra En Hojuela",
    "almendra en hojuelas": "Almendra En Hojuela",
    "almendras en hojuela": "Almendra En Hojuela",
    "almendras en hojuelas": "Almendra En Hojuela",
    "almendra hojuela": "Almendra En Hojuela",
    "almendra hojuelas": "Almendra En Hojuela",
    "almendra laminada": "Almendra En Hojuela",
    "almendras laminadas": "Almendra En Hojuela",

    # Pistaches sin cáscara
    "pistaches sin cascara": "Pistaches Sin Cascara",
    "pistaches sin cáscara": "Pistaches Sin Cascara",
    "pistache sin cascara": "Pistaches Sin Cascara",
    "pistache sin cáscara": "Pistaches Sin Cascara",
    "pistachos sin cascara": "Pistaches Sin Cascara",
    "pistachos sin cáscara": "Pistaches Sin Cascara",
    "pistaches pelados": "Pistaches Sin Cascara",
    "pistache pelado": "Pistaches Sin Cascara",
    "pistaches s/c": "Pistaches Sin Cascara",

    # Calabaza de Castilla
    "calabaza de castilla": "Calabaza De Castilla",
    "calabazas de castilla": "Calabaza De Castilla",
    "calabaza castilla": "Calabaza De Castilla",
    "calabazas castilla": "Calabaza De Castilla",
    "calab. de castilla": "Calabaza De Castilla",

    # Uva pasa
    "uva pasa": "Uva Pasa",
    "uvas pasas": "Uva Pasa",
    "uva pasas": "Uva Pasa",
    "uvas pasa": "Uva Pasa",
    "pasa": "Uva Pasa",
    "pasas": "Uva Pasa",

    # Mango niño
    "mango niño": "Mango Niño",
    "mangos niño": "Mango Niño",
    "mangos niños": "Mango Niño",
    "mango nino": "Mango Niño",
    "mangos nino": "Mango Niño",
    "mangos ninos": "Mango Niño",

    # Papa cambray
    "papa cambray": "Papa Cambray",
    "papas cambray": "Papa Cambray",
    "papita cambray": "Papa Cambray",
    "papitas cambray": "Papa Cambray",
    "papa de cambray": "Papa Cambray",
    "papas de cambray": "Papa Cambray",

    # Mango petacón
    "mango petacon": "Mango Petacon",
    "mango petacón": "Mango Petacon",
    "mangos petacon": "Mango Petacon",
    "mangos petacón": "Mango Petacon",
    "mangos petacones": "Mango Petacon",
    "mango petacones": "Mango Petacon",
    "petacon": "Mango Petacon",
    "petacón": "Mango Petacon",

    # Azúcar blanca
    "azucar": "Azucar Blanca",
    "azúcar": "Azucar Blanca",
    "azucar blanca": "Azucar Blanca",
    "azúcar blanca": "Azucar Blanca",
    "azucar blanco": "Azucar Blanca",
    "azúcar blanco": "Azucar Blanca",

    # Domo de fresas
    "domo fresas": "Fresas",
    "domo fresa": "Fresas",
    "domo de fresas": "Fresas",
    "domo de fresa": "Fresas",
    "domos de fresas": "Fresas",
    "domos de fresa": "Fresas",
    "fresas en domo": "Fresas",
    "fresa en domo": "Fresas",

    # Ajo morado
    "ajo morado": "Ajo Morado",
    "ajos morados": "Ajo Morado",
    "ajos morado": "Ajo Morado",
    "ajo morados": "Ajo Morado",

    # Queso Manchego Noche Buena
    "queso manchego noche buena": "Queso Manchego Noche Buena",
    "queso manchego nochebuena": "Queso Manchego Noche Buena",
    "manchego noche buena": "Queso Manchego Noche Buena",
    "manchego nochebuena": "Queso Manchego Noche Buena",
    "queso tipo manchego noche buena": "Queso Manchego Noche Buena",
    "queso tipo manchego nochebuena": "Queso Manchego Noche Buena",

    # Queso Parmesano Kraft
    "queso parmesano kraft": "Queso Parmesano Kraft",
    "parmesano kraft": "Queso Parmesano Kraft",
    "queso kraft parmesano": "Queso Parmesano Kraft",
    "queso parmesan kraft": "Queso Parmesano Kraft",
    "parmesan kraft": "Queso Parmesano Kraft",

    # Queso Crema Philadelphia
    "queso crema philadelphia": "Queso Crema Philadelphia",
    "queso philadelphia": "Queso Crema Philadelphia",
    "philadelphia": "Queso Crema Philadelphia",
    "queso crema filadelfia": "Queso Crema Philadelphia",
    "queso filadelfia": "Queso Crema Philadelphia",
    "filadelfia": "Queso Crema Philadelphia",
    "queso crema philadelfia": "Queso Crema Philadelphia",
    "queso philadelfia": "Queso Crema Philadelphia",
    "philadelfia": "Queso Crema Philadelphia",

    # Flor de calabaza
    "flor de calabaza": "Flor De Calabaza",
    "flores de calabaza": "Flor De Calabaza",
    "flor calabaza": "Flor De Calabaza",
    "flores calabaza": "Flor De Calabaza",
    "flor de calabazas": "Flor De Calabaza",

    # Hierbabuena
    "hierbabuena": "Hierbabuena",
    "hierba buena": "Hierbabuena",
    "yerbabuena": "Hierbabuena",
    "yerba buena": "Hierbabuena",

    # Hierba de olor
    "hierba de olor": "Hierba De Olor",
    "hierbas de olor": "Hierba De Olor",
    "yerba de olor": "Hierba De Olor",
    "yerbas de olor": "Hierba De Olor",
    "hierba olor": "Hierba De Olor",
    "hierbas olor": "Hierba De Olor",

    # Fresa de granel
    "fresa granel": "Fresa de Granel",
    "fresas granel": "Fresa de Granel",
    "fresa de granel": "Fresa de Granel",
    "fresas de granel": "Fresa de Granel",
    "fresa a granel": "Fresa de Granel",
    "fresas a granel": "Fresa de Granel",

    # Queso Panela Los Volcanes
    "queso panela los volcanes": "Queso Panela Los Volcanes",
    "panela los volcanes": "Queso Panela Los Volcanes",
    "queso panela volcanes": "Queso Panela Los Volcanes",
    "panela volcanes": "Queso Panela Los Volcanes",
    "queso tipo panela los volcanes": "Queso Panela Los Volcanes",

    # Mantequilla sin sal La Gloria
    "mantequilla sin sal la gloria": "Mantequilla Sin Sal La Gloria",
    "mantequilla la gloria sin sal": "Mantequilla Sin Sal La Gloria",
    "mantequilla sin sal gloria": "Mantequilla Sin Sal La Gloria",
    "mantequilla gloria sin sal": "Mantequilla Sin Sal La Gloria",
    "mantequilla s/s la gloria": "Mantequilla Sin Sal La Gloria",
    "mantequilla la gloria s/s": "Mantequilla Sin Sal La Gloria",

    # La marca explícita conserva su destino específico y tiene prioridad.
    **{
        descripcion: "Queso Tipo Mozzarella Bonswiss"
        for prefijo in ("", "queso ", "queso tipo ", "quesos ")
        for variante in ("mozzarella", "mozarella", "mozarela", "mozzarela",
                         "muzzarella", "muzzarela", "mosarela", "mozarrella")
        for marca in ("bonswiss", "bon swiss")
        for descripcion in (f"{prefijo}{variante} {marca}", f"{prefijo}{marca} {variante}")
    },

    # Pepperoni Peñaranda
    "pepperoni peñaranda": "Pepperoni Peñaranda",
    "peperoni peñaranda": "Pepperoni Peñaranda",
    "pepperonni peñaranda": "Pepperoni Peñaranda",
    "pepperoni penaranda": "Pepperoni Peñaranda",
    "peperoni penaranda": "Pepperoni Peñaranda",
    "pepperonni penaranda": "Pepperoni Peñaranda",
}

# Palabras que cuando aparecen indican que el producto viene EN BOLSA o EMPACADO,
# lo cual lo hace un producto distinto al fresco/granel. La app no asigna alias
# automático en estos casos: tú decides en la vista previa si crear nuevo o mapear.
INDICADORES_EMPAQUE = [
    "en bolsa",
    "en bolsita",
    "en bolsitas",
    "bolsa de",
    "bolsas de",
    "bolsita de",
    "bolsitas de",
    "empacado",
    "empacada",
    "envasado",
    "envasada",

]


def tiene_indicador_empaque(descripcion):
    """Devuelve True si la descripción menciona bolsa/empaque,
    sugiriendo que es un producto distinto al fresco."""
    desc = descripcion.lower()
    return any(ind in desc for ind in INDICADORES_EMPAQUE)


# Productos base que tienen una versión "bolsa <producto>" en el catálogo.
# Si la descripción contiene "bolsa" Y uno de estos productos (en cualquier orden,
# por ejemplo "espinaca bolsa", "1 bolsa espinaca", "2 bolsas de apio", "apio en bolsa"),
# se mapea a "bolsa <producto>".
PRODUCTOS_CON_VERSION_BOLSA = ["espinaca", "apio", "lechuga"]


def detectar_bolsa_flexible(descripcion, catalogo_keys):
    """Si la descripción contiene la palabra 'bolsa' (o variantes) Y alguno de los
    productos base, devuelve 'bolsa <producto>' si está en el catálogo.
    Detecta cualquier orden: 'bolsa espinaca', 'espinaca bolsa', 'espinaca en bolsa',
    'bolsa de espinaca', '2 bolsas de apio', etc."""
    desc = descripcion.lower()
    # Buscar palabras tipo "bolsa", "bolsas", "bolsita", "bolsitas"
    palabras = desc.split()
    tiene_bolsa = any(
        p.rstrip(".,;:").startswith("bolsa") or p.rstrip(".,;:").startswith("bolsit")
        for p in palabras
    )
    if not tiene_bolsa:
        return None

    # Buscar si alguno de los productos base aparece en la descripción
    for base in PRODUCTOS_CON_VERSION_BOLSA:
        # Aceptar singular y plural simple
        if base in desc or (base + "s") in desc:
            target = f"bolsa {base}"
            if target in catalogo_keys:
                return target

    return None


def normalizar_producto(texto):
    import unicodedata
    texto = unicodedata.normalize("NFKD", str(texto).casefold())
    texto = "".join(c for c in texto if not unicodedata.combining(c))
    return " ".join(texto.split())


def resolver_clave_catalogo(nombre, catalogo_keys):
    if nombre in catalogo_keys:
        return nombre
    normalizado = normalizar_producto(nombre)
    coincidencias = [k for k in catalogo_keys if normalizar_producto(k) == normalizado]
    return coincidencias[0] if len(coincidencias) == 1 else None



EQUIVALENCIAS_CATALOGO = [['limon xxx', 'limon normal', 'limon', 'limones', 'limon verde'], ['cebolla blanca', 'cebolla', 'cebollas', 'cebollas blancas'], ['papa blanca', 'papa', 'papas', 'papas blancas', 'papa grande', 'papas grandes'], ['zanahoria normal', 'zanahoria', 'zanahorias'], ['espinacas', 'espinaca'], ['fresas', 'fresa', 'strawberry', 'strawberries'], ['champinones seleccionados', 'champinon', 'champinones', 'champiñón', 'champiñones'], ['nopal cambray', 'nopal baby', 'nopales baby', 'nopalito', 'nopalitos'], ['nopal', 'nopales', 'nopal grande', 'nopales grandes'], ['jitomate', 'jitomates', 'jitomate guaje', 'jitomates guaje', 'jito', 'jitos', 'jitomate saladet'], ['poblano grande', 'chile poblano grande', 'poblanos grandes'], ['poblano mediano', 'chile poblano mediano', 'poblanos medianos'], ['chile habanero', 'habanero', 'habaneros'], ['chile serrano', 'serrano', 'serranos'], ['lechuga larga', 'lechugas largas'], ['lechuga romana', 'lechugas romanas'], ['brote de betabel domo', 'brote de betabel', 'brotes de betabel', 'domo brote de betabel'], ['frambuesa', 'frambuesas', 'domo frambuesa', 'domo de frambuesa'], ['mora azul', 'blue berry', 'blueberry', 'blueberries', 'blue berries', 'domo blue berry', 'domo blueberry', 'domo mora azul'], ['zarzamora', 'zarzamoras', 'domo zarzamora', 'domo de zarzamora'], ['pimiento mixto', 'pimiento morron naranja', 'pimiento morron amarillo', 'pimiento morron verde', 'pimiento morron rojo', 'chile morron naranja', 'chile morron amarillo', 'chile morron verde', 'chile morron rojo', 'pimiento naranja', 'pimiento amarillo', 'pimiento verde', 'pimiento rojo', 'morron naranja', 'morron amarillo', 'morron verde', 'morron rojo', 'pimiento morron'], ['calabaza', 'calabazas', 'calabaza italiana', 'calabazas italianas'], ['platano tabasco', 'platano', 'platanos', 'penca de platano'], ['uva', 'uvas', 'uva verde', 'uvas verdes', 'bolsita de uvas'], ['germen de alfalfa', 'germen', 'germen alfalfa'], ['rabano', 'rabanos', 'rabano sin rabo', 'rabanos sin rabo'], ['papaya', 'papaya mini', 'papaya chica', 'papaya pequena'], ['ajo italiano', 'ajos italianos'], ['ajo mexicano', 'ajos mexicanos'], ['limon eureka', 'limon amarillo', 'limones amarillos'], ['limon sin semilla', 'limones sin semilla'], ['manzana amarilla', 'manzanas amarillas', 'manzana golden', 'golden'], ['manzana gala', 'manzanas gala'], ['manzana verde', 'manzanas verdes'], ['manzana roja', 'manzanas rojas'], ['pepino', 'pepinos'], ['chayote', 'chayotes'], ['betabel', 'betabeles'], ['elote', 'elotes'], ['grano de elote', 'granos de elote'], ['cebollin', 'cebollines'], ['cebolla morada', 'cebollas moradas'], ['cebolla cambray sin rabo', 'cebollas cambray sin rabo'], ['cebolla cambray mediana', 'cebollas cambray medianas'], ['arandano deshidratado', 'arandanos deshidratados', 'arandano seco', 'arandanos secos'], ['uva pasa nacional', 'uvas pasas nacionales', 'uva pasa', 'pasas'], ['almendra fileteada', 'almendras fileteadas'], ['nuez quebrada', 'nueces quebradas'], ['nuez entera', 'nueces enteras'], ['nuez pedazo', 'nuez en pedazos'], ['chile guajillo 1ra', 'chile guajillo', 'guajillo'], ['chile ancho', 'ancho'], ['chile pasilla', 'pasilla'], ['aguacate jumbo', 'aguacates jumbo'], ['aguacate extra', 'aguacates extra'], ['romero limpio', 'romero'], ['huevo', 'huevos', 'huevo san juan', 'cono de huevo', 'conos de huevo', 'como huevo san juan', 'carton de huevo'], ['queso oaxaca', 'oaxaca', 'queso oaxaca'], ['queso panela', 'panela', 'queso panela los volcanes'], ['garrafon e pura', 'garrafones e pura', 'garrafon epura', 'garrafones epura'], ['pan bimbo blanco', 'pan blanco bimbo'], ['pechuga de pavo', 'pechuga pavo'], ['tocino ahumado', 'tocino'], ['churros', 'churritos', 'churros chipotle de amaranto'], ['pepita verde tostada', 'pepitas verdes tostadas'], ['platano macho despejado', 'platanos macho despejados'], ['platano macho en rama', 'platanos macho en rama'], ['papa cambray', 'papas cambray'], ['papa cambray roja', 'papas cambray rojas'], ['zanahoria lena', 'zanahorias lena'], ['epazote verde', 'epazote verde fresco'], ['epazote morado', 'epazote morado fresco'], ['frijol negro', 'frijoles negros'], ['frijol flor de mayo', 'frijoles flor de mayo']]

EQUIVALENCIAS_CATALOGO.extend([
    ['tomate', 'tomate verde', 'tomates verdes'],
    ['brote de betabel domo', 'brote betabel', 'domo brote betabel', 'brote betabel domo'],
    ['brocoli', 'brocolis'], ['apio', 'apios'], ['poro', 'poros'],
    ['portobello', 'portobellos'], ['ejote', 'ejotes'], ['berros', 'berro'],
    ['albahaca', 'albahaca fresca'], ['camote', 'camotes'],
])

def equivalencia_catalogo(descripcion, catalogo_keys):
    desc = normalizar_producto(descripcion).strip(" .,:;")
    exacto = resolver_clave_catalogo(desc, catalogo_keys)
    if exacto:
        return exacto
    if "morron" in desc or desc.startswith("pimiento "):
        for color in ("rojo", "verde", "amarillo", "naranja"):
            if color in desc.split():
                for variante in (f"pimiento morron {color}", f"chile morron {color}", f"pimiento {color}", f"morron {color}"):
                    clave = resolver_clave_catalogo(variante, catalogo_keys)
                    if clave:
                        return clave
        if any(color in desc.split() for color in ("rojo", "verde", "amarillo", "naranja")):
            return resolver_clave_catalogo("pimiento mixto", catalogo_keys)
    for grupo in EQUIVALENCIAS_CATALOGO:
        if desc in grupo:
            for variante in grupo:
                clave = resolver_clave_catalogo(variante, catalogo_keys)
                if clave:
                    return clave
    return None

def detectar_alias(descripcion):
    """Devuelve el destino más específico, exista o no en el catálogo."""
    desc = normalizar_producto(descripcion)
    candidatos = sorted(ALIASES_PRODUCTOS.items(),
        key=lambda item: (len(normalizar_producto(item[0]).split()),
                          len(normalizar_producto(item[0]))), reverse=True)
    for alias, destino in candidatos:
        patron = r"(?<!\w)" + re.escape(normalizar_producto(alias)) + r"(?!\w)"
        if re.search(patron, desc):
            return destino
    return None


def aplicar_alias(descripcion, catalogo_keys):
    destino = detectar_alias(descripcion)
    return resolver_clave_catalogo(destino, catalogo_keys) if destino else None


def buscar_match_catalogo(descripcion, catalogo_keys, umbral=0.7):
    """Busca el mejor match. Prioriza coincidencia de la PRIMERA palabra significativa.

    Orden de prioridad:
    1. Detección flexible de "bolsa" (espinaca/apio/lechuga en cualquier orden).
    2. Aliases manuales.
    3. Si hay indicador de empaque sin match específico, retorna None.
    4. Matching general por palabras y difflib.
    """
    # 1. PRIORIDAD: detectar "bolsa" + producto base en cualquier orden
    bolsa_match = detectar_bolsa_flexible(descripcion, catalogo_keys)
    if bolsa_match:
        return bolsa_match

    # 2. Primero coincidencia exacta en el catálogo ACTIVO.
    # Así un alias global no desvía "papa" si en DOS V existe "papa".
    exacto = resolver_clave_catalogo(descripcion, catalogo_keys)
    if exacto:
        return exacto

    equivalente = equivalencia_catalogo(descripcion, catalogo_keys)
    if equivalente:
        return equivalente

    # 3. Alias común a PRECIOS, DOS V y NEGOCIOS, usado por ambos tickets.
    destino_alias = detectar_alias(descripcion)
    if destino_alias is not None:
        destino = resolver_clave_catalogo(destino_alias, catalogo_keys)
        if destino:
            return destino
        # No inventar un producto ni usar precios de OTRA hoja.
        return None

    # 3. Si menciona empaque pero no había match específico, forzar revisión manual
    if tiene_indicador_empaque(descripcion):
        return None

    desc = descripcion.lower().strip()
    desc = re.sub(r"^[\d\.\,/]+\s*(kg|kilo|kilos|k|gr|gramos|g|pz|pza|piezas|pieza|domo|domos|cabeza|manojo|ramo|ramos|penca|cartón|cartones|carton|bolsa|de)\s*", "", desc)
    desc = re.sub(r"^[\d\.\,/]+\s+", "", desc)
    desc = re.sub(r"^de\s+", "", desc)  # "de plátano" -> "plátano"

    # Quitar adjetivos de tamaño/cualidad que no son parte del nombre del producto
    palabras_adjetivos = {
        "mediana", "medianas", "mediano", "medianos",
        "chica", "chicas", "chico", "chicos", "pequeña", "pequeño", "pequeñas", "pequeños",
        "grande", "grandes",
        "mini", "minis",
        "extra",
        "fresca", "fresco", "frescas", "frescos",
        "madura", "maduro", "maduras", "maduros",
        "verde", "verdes",  # solo como adjetivo, no como variedad (manzana verde es alias propio)
    }
    palabras_filtradas = [p for p in desc.split() if p not in palabras_adjetivos]
    desc = " ".join(palabras_filtradas) if palabras_filtradas else desc

    palabras = desc.split()
    palabras_norm = []
    for p in palabras:
        if p.endswith("es") and len(p) > 4:
            palabras_norm.append(p[:-2])
        elif p.endswith("s") and len(p) > 3:
            palabras_norm.append(p[:-1])
        else:
            palabras_norm.append(p)

    # La primera palabra significativa es la más importante (define qué es)
    primera = palabras_norm[0] if palabras_norm else ""

    mejor = None
    mejor_score = 0
    for key in catalogo_keys:
        key_palabras = key.lower().split()
        key_primera = key_palabras[0]

        # Score base: cuántas palabras del catálogo aparecen
        compartidas = 0
        for kp in key_palabras:
            for p in palabras_norm:
                if kp == p:
                    compartidas += 2  # match exacto pesa más
                    break
                elif (len(kp) > 3 and kp in p) or (len(p) > 3 and p in kp):
                    compartidas += 1
                    break

        if compartidas == 0:
            continue

        score = compartidas / len(key_palabras)

        # BONO grande si la primera palabra del catálogo coincide con la primera significativa de la descripción
        if primera and (primera == key_primera or
                        (len(primera) > 3 and primera in key_primera) or
                        (len(key_primera) > 3 and key_primera in primera)):
            score += 2.0

        # BONO si TODAS las palabras del catálogo aparecen
        if compartidas >= len(key_palabras) * 2:
            score += 0.5

        if score > mejor_score:
            mejor_score = score
            mejor = key

    if mejor and mejor_score >= 0.8:
        return mejor

    matches = difflib.get_close_matches(desc, catalogo_keys, n=1, cutoff=umbral)
    if matches:
        return matches[0]

    for p in palabras_norm:
        if len(p) < 3:
            continue
        matches = difflib.get_close_matches(p, catalogo_keys, n=1, cutoff=0.6)
        if matches:
            return matches[0]
    return None


with tab_pegar:
    if not catalogo_disponible:
        st.warning("Primero carga el catálogo desde el panel lateral para utilizar esta sección.")
    else:
        # Sufijo dinámico para los keys de los widgets. Al incrementar el contador
        # (después de generar tickets), los widgets se reinstancian vacíos.
        rk = st.session_state.pegar_reset_count
        revision_preview = st.session_state.get("pegar_preview_revision", 0)

        st.subheader("Tickets sin factura")
        st.caption(
            "Pega solo la lista de productos. El nombre del cliente y el contacto los pones aquí arriba. "
            "Si pegas varios clientes, sepáralos con línea en blanco y pon el nombre arriba de cada lista."
        )

        # Selector de fecha del pedido (para registrar pedidos pasados al histórico)
        col_f1, col_f2 = st.columns([1, 2])
        with col_f1:
            opcion_fecha = st.radio(
                "Fecha del pedido",
                ["Hoy", "Fecha anterior"],
                horizontal=True,
                key="opcion_fecha_pedido",
            )
        with col_f2:
            hoy_mx = datetime.now(pytz.timezone(ZONA_HORARIA)).date()
            if opcion_fecha == "Fecha anterior":
                fecha_pedido = st.date_input(
                    "Selecciona la fecha",
                    value=hoy_mx,
                    max_value=hoy_mx,
                    key="fecha_pedido_custom",
                )
                st.caption("⚠️ Los tickets se guardarán con esta fecha en el histórico.")
            else:
                fecha_pedido = hoy_mx
                st.caption(f"📅 Usando fecha actual: {hoy_mx.strftime('%d/%m/%Y')}")

        # Campos rápidos arriba
        col_n, col_c, col_e = st.columns([2, 1, 1])
        with col_n:
            nombre_rapido = st.text_input(
                "Nombre del cliente (si pegas un solo pedido)",
                key=f"rapido_cliente_{rk}",
                placeholder="ej: Abue Lucero",
            )
        with col_c:
            contacto_default = st.selectbox(
                "Contacto",
                list(CONTACTOS.keys()),
                key="pegar_contacto",
            )
        with col_e:
            envio_rapido = st.checkbox("Lleva envío", key=f"rapido_envio_{rk}", value=False)

        ejemplo_simple = """-[x] 1 de papa (500)
-[x] 5 pz de lechuga (5)
-[x] 2 de jitomate (2000)
-[x] bolsa de apio (1)"""

        ejemplo_multi = """Abue Lucero
* 1k dominico (1130)
* 4 zanahorias (529)

Laura Canales
* 2 Kg Limón (2029)
* 1 Kg Jitomate (1025)"""

        with st.expander("Ver formatos aceptados"):
            st.markdown("**Un solo pedido (escribe el nombre arriba):**")
            st.code(ejemplo_simple, language="text")
            st.markdown("**Varios pedidos (nombres dentro del texto):**")
            st.code(ejemplo_multi, language="text")

        texto_pegado = st.text_area(
            "Pega aquí",
            height=300,
            placeholder=ejemplo_simple,
            key=f"texto_pegado_{rk}",
        )

        clientes_con_envio = st.text_input(
            "Si pegaste varios pedidos, lista aquí los clientes con envío (separados por coma)",
            placeholder="ej: Laura, Macry",
            key=f"pegar_envio_multi_{rk}",
        )

        # Auto-procesar en cuanto haya texto suficiente
        procesar = st.button("🔍 Procesar pedido(s)", type="primary")

        if procesar:
            if not texto_pegado.strip():
                st.warning("Pega al menos un pedido.")
            else:
                texto = texto_pegado.strip()
                envios_set = {
                    e.strip().lower() for e in clientes_con_envio.split(",") if e.strip()
                }
                catalogo_keys = list(st.session_state.precios_dict.keys())
                preview = []

                # Detectar formato: ¿empieza con viñeta? -> es un solo cliente y el nombre está arriba
                primera_linea = texto.split("\n", 1)[0].strip()
                es_pedido_unico = bool(nombre_rapido.strip()) or bool(re.match(r"^(?:(?:[\*\-\u2022]|\d+[\.\)])\s*(?:\[\s*[xX]?\s*\]\s*)?|\[\s*[xX]?\s*\]\s*)", primera_linea))

                if es_pedido_unico:
                    # Modo simple: un solo cliente, nombre del campo de arriba
                    cliente_final = nombre_rapido.strip() or "Cliente"
                    # Inyectar el nombre al inicio para que el parser funcione igual
                    bloque = f"{cliente_final}\n{texto}"
                    cliente, productos_raw = parsear_bloque_pedido(bloque)
                    if cliente and productos_raw:
                        productos_match = []
                        for desc, gramos, origen_cantidad in productos_raw:
                            productos_match.append(construir_producto_preview(
                                desc, gramos, catalogo_keys, st.session_state.precios_dict,
                                origen_cantidad=origen_cantidad))
                        preview.append({
                            "cliente": cliente,
                            "lleva_envio": envio_rapido,
                            "productos": productos_match,
                        })
                else:
                    # Modo multi: separar por línea en blanco, primera línea de cada bloque es el nombre
                    bloques = [b for b in re.split(r"\n\s*\n", texto) if b.strip()]
                    for bloque in bloques:
                        cliente, productos_raw = parsear_bloque_pedido(bloque)
                        if not cliente or not productos_raw:
                            continue
                        lleva_envio = any(e in cliente.lower() for e in envios_set)
                        productos_match = []
                        for desc, gramos, origen_cantidad in productos_raw:
                            productos_match.append(construir_producto_preview(
                                desc, gramos, catalogo_keys, st.session_state.precios_dict,
                                origen_cantidad=origen_cantidad))
                        preview.append({
                            "cliente": cliente,
                            "lleva_envio": lleva_envio,
                            "productos": productos_match,
                        })

                if not preview:
                    st.error("No se pudieron detectar productos. Escribe (cantidad) según la UNIDAD registrada en Google Sheets.")
                else:
                    revision_preview += 1
                    st.session_state["pegar_preview_revision"] = revision_preview
                    st.session_state["preview_pedidos"] = preview
                    # Si TODO matcheó perfecto, mostrar mensaje verde
                    total_prods = sum(len(p["productos"]) for p in preview)
                    no_match = sum(
                        1 for p in preview for prod in p["productos"]
                        if producto_pendiente_preview(prod, st.session_state.precios_dict, st.session_state.costos_dict)
                    )
                    if no_match == 0:
                        st.success(
                            f"✅ {total_prods} productos detectados, todos con producto y cantidad. "
                            "Revisa abajo y dale 'Generar' si todo está bien."
                        )
                    else:
                        st.warning(
                            f"⚠️ {total_prods - no_match}/{total_prods} productos completos. "
                            f"Faltan {no_match} por revisar (corrige abajo)."
                        )

        # Mostrar y editar preview
        if "preview_pedidos" in st.session_state and st.session_state["preview_pedidos"]:
            st.divider()
            st.markdown("### Vista previa - corrige los matches incorrectos")
            st.caption(
                "Si algún producto quedó mal asignado, cámbialo del dropdown. "
                "Producto no encontrado: asígnalo, créalo o elige (omitir). "
                "Los paréntesis son gramos si UNIDAD=kg, piezas si UNIDAD=pz o costales si UNIDAD=costal."
            )

            catalogo_keys = sorted(st.session_state.precios_dict.keys())

            for i, ped in enumerate(st.session_state["preview_pedidos"]):
                no_match = sum(producto_pendiente_preview(p, st.session_state.precios_dict, st.session_state.costos_dict) for p in ped["productos"])
                con_match = sum(not p.get("omitido") for p in ped["productos"]) - no_match

                label = f"**{ped['cliente']}** — {con_match} productos OK"
                if no_match > 0:
                    label += f", ⚠️ {no_match} por revisar"
                if ped["lleva_envio"]:
                    label += " 🚚 envío"

                with st.expander(label, expanded=(no_match > 0)):
                    # Toggle de envío
                    ped["lleva_envio"] = st.checkbox(
                        "Lleva envío",
                        value=ped["lleva_envio"],
                        key=f"pegar_{rk}_{revision_preview}_prev_envio_{i}",
                    )

                    for j, prod in enumerate(ped["productos"]):
                        col1, col2, col3 = st.columns([3, 3, 1])
                        with col1:
                            etiqueta = str(prod["descripcion_original"])
                            if tiene_indicador_empaque(prod["descripcion_original"]):
                                etiqueta = "📦 " + etiqueta
                            st.text(etiqueta)
                        with col2:
                            opciones = ["Producto no encontrado", "(omitir)", "➕ Crear nuevo producto"] + catalogo_keys
                            nuevo_match = seleccionar_producto_preview(prod, opciones, f"pegar_{rk}_{revision_preview}_prev_match_{i}_{j}")
                            prod["omitido"] = nuevo_match == "(omitir)"
                            if nuevo_match in ("(omitir)", "Producto no encontrado"):
                                prod["match"] = None
                            elif nuevo_match == "➕ Crear nuevo producto":
                                prod["match"] = "__nuevo__"
                            else:
                                prod["match"] = nuevo_match
                        with col3:
                            editar_cantidad_preview(prod, f"pegar_{rk}_{revision_preview}_prev_cant_{i}_{j}", st.session_state.precios_dict)
                        if not prod.get("omitido"):
                            if prod.get("aviso_unidad"):
                                st.warning(prod["aviso_unidad"])
                            if prod["match"] is None:
                                st.error("Producto no encontrado en esta lista. Asígnalo o crea uno nuevo.")
                            if not cantidad_valida_preview(prod, st.session_state.precios_dict):
                                st.warning("Cantidad pendiente. Introduce gramos, piezas o costales según la unidad de la hoja.")
                        if prod["match"] in st.session_state.precios_dict and prod["match"] in st.session_state.costos_dict:
                            cant, unidad = cantidad_y_unidad_preview(prod, st.session_state.precios_dict)
                            linea_base = calcular_linea_catalogo(prod["match"], cant,
                                st.session_state.precios_dict, st.session_state.costos_dict, unidad)
                            tarifa = st.session_state.precios_dict[prod["match"]]["precio_unitario"]
                            divisor = 1000 if unidad == "g" else 1
                            st.caption(f"{cant:g} {unidad} × ${tarifa:,.2f}/{st.session_state.precios_dict[prod['match']]['unidad_base']}" +
                                       (" ÷ 1,000" if divisor == 1000 else "") +
                                       f" = ${linea_base[3]:,.2f} de venta base")
                        if prod["match"] == "__nuevo__":
                            formulario_producto_preview(prod, f"pegar_{rk}_{revision_preview}_nuevo_{i}_{j}",
                                f"pegar_{rk}_{revision_preview}_prev_match_{i}_{j}")

                    ped["productos_calculados"] = lineas_desde_preview(ped["productos"],
                        st.session_state.precios_dict, st.session_state.costos_dict)

                    # ---- Descuento (solo si tiene MIN_PRODUCTOS_DESCUENTO+ productos válidos) ----
                    productos_validos = [
                        p for p in ped["productos"]
                        if p["match"]
                        and p["match"] in st.session_state.precios_dict
                        and p["match"] in st.session_state.costos_dict
                        and cantidad_valida_preview(p, st.session_state.precios_dict)
                    ]

                    if len(productos_validos) >= MIN_PRODUCTOS_DESCUENTO:
                        # Calcular subtotales con productos válidos para saber el descuento máximo
                        subtotal_costo_prev = sum(p[2] for p in ped["productos_calculados"])
                        subtotal_venta_prev = sum(p[3] for p in ped["productos_calculados"])
                        costo_envio_prev = calcular_totales(
                            ped["productos_calculados"], ped["lleva_envio"])["costo_envio"]
                        utilidad_prev = subtotal_venta_prev + costo_envio_prev - subtotal_costo_prev
                        util_min = subtotal_costo_prev * UTILIDAD_MINIMA_PCT
                        max_descuento = utilidad_prev - util_min

                        if max_descuento > 0:
                            st.markdown(
                                f"💰 Elegible a descuento ({len(productos_validos)} productos). "
                                f"Máximo aplicable: **${max_descuento:,.2f}**"
                            )
                            clave_desc = f"pegar_{rk}_{revision_preview}_prev_desc_{i}"
                            st.session_state[clave_desc] = min(float(max_descuento), max(0.0,
                                float(st.session_state.get(clave_desc, ped.get("descuento", 0.0)))))
                            ped["descuento"] = st.number_input(
                                "Descuento a aplicar", min_value=0.0,
                                max_value=float(max_descuento), step=5.0, key=clave_desc)

                        else:
                            ped["descuento"] = 0.0
                    else:
                        # No elegible: ni se muestra ni se aplica
                        ped["descuento"] = 0.0

                    resumen = calcular_totales(ped["productos_calculados"],
                        ped["lleva_envio"], ped.get("descuento", 0.0))
                    st.metric("Total del pedido", f"${resumen['nuevo_total']:,.2f}")
                    if ped["lleva_envio"]:
                        if any(unidad_visual_linea(p) in ("pz", "costal") and p[1] <= 0 for p in ped["productos_calculados"]):
                            st.warning("Hay piezas/costales sin peso equivalente. No contarán para alcanzar 35 kg de envío gratis.")
                        st.caption(f"Peso conocido del pedido: {resumen['peso_kg']:g} kg · " +
                            ("Envío gratis por superar 35 kg" if resumen["envio_gratis"] else
                             f"Envío: ${resumen['costo_envio']:,.2f}"))

            st.divider()

            # Detectar productos sin asignar ANTES de mostrar botón de generar
            productos_sin_asignar = []
            for ped in st.session_state["preview_pedidos"]:
                for prod in ped["productos"]:
                    if producto_pendiente_preview(prod, st.session_state.precios_dict,
                                                   st.session_state.costos_dict):
                        productos_sin_asignar.append({
                            "cliente": ped["cliente"],
                            "descripcion": prod["descripcion_original"],
                            "cantidad_txt": preview_texto_cantidad(prod, st.session_state.precios_dict),
                        })

            if productos_sin_asignar:
                st.error(
                    f"⚠️ Hay {len(productos_sin_asignar)} productos pendientes de revisar. "
                    "Asigna o crea cada producto y verifica su cantidad. "
                    "Para excluirlo, selecciona (omitir) en esa línea."
                )
                with st.expander("Ver productos pendientes", expanded=True):
                    for sa in productos_sin_asignar:
                        st.markdown(
                            f"- **{sa['cliente']}**: `{sa['descripcion']}` ({sa['cantidad_txt']})"
                        )

            col_g1, col_g2 = st.columns(2)
            with col_g1:
                puede_generar = not productos_sin_asignar
                if st.button(
                    "✅ Generar todos los tickets",
                    type="primary",
                    use_container_width=True,
                    disabled=not puede_generar,
                ):
                    generados = 0
                    for ped in st.session_state["preview_pedidos"]:
                        productos_finales = lineas_desde_preview(ped["productos"],
                            st.session_state.precios_dict, st.session_state.costos_dict)

                        if not productos_finales:
                            continue

                        descuento_aplicar = float(ped.get("descuento", 0.0))
                        totales = calcular_totales(productos_finales, ped["lleva_envio"], descuento_aplicar)
                        pedido = {
                            "cliente": ped["cliente"],
                            "contacto": contacto_default,
                            "telefono": CONTACTOS[contacto_default],
                            "lleva_envio": ped["lleva_envio"],
                            "descuento": descuento_aplicar,
                            "productos": productos_finales,
                            **_hora_ticket_cdmx(fecha_pedido),
                            **totales,
                        }
                        preparar_remision(pedido)
                        pedido["catalogo_origen"] = st.session_state["catalogo_activo"]
                        st.session_state.pedidos.append(pedido)
                        generados += 1

                    del st.session_state["preview_pedidos"]
                    # Forzar reset de los widgets del tab Pegar incrementando el contador.
                    # Esto cambia los keys de los widgets, así que se recrean vacíos.
                    if generados > 0:
                        st.session_state.pegar_reset_count += 1
                    msg = f"✅ Se generaron {generados} tickets."
                    st.success(msg)
                    st.rerun()
            with col_g2:
                if st.button("🚫 Descartar vista previa", use_container_width=True):
                    del st.session_state["preview_pedidos"]
                    st.rerun()


def actualizar_cargo_factura(rk, campo, prefijo, origen):
    """Sincroniza el monto general con los pedidos que ya están en vista previa."""
    monto = float(st.session_state.get(origen, 0.0))
    for i, pedido in enumerate(st.session_state.get("factura_preview_pedidos", [])):
        pedido[campo] = monto
        st.session_state[f"factura_{rk}_{prefijo}_{i}"] = monto


with tab_factura:
    if not catalogo_disponible:
        st.warning("Primero carga el catálogo desde el panel lateral para utilizar esta sección.")
    else:
        # Sufijo dinámico para los keys de los widgets. Al incrementar el contador
        # (después de generar tickets), los widgets se reinstancian vacíos.
        if "factura_reset_count" not in st.session_state:
            st.session_state.factura_reset_count = 0
        rk = st.session_state.factura_reset_count

        st.subheader("Factura")
        st.markdown("**Cómo se factura**")
        st.caption("Costo ajustado = costo base ÷ (1 − impuestos/100). La diferencia se suma también a la venta. "
                   "El adicional a la venta y la comisión son montos separados por pedido: "
                   "se reparten en partes iguales entre los productos y aumentan la utilidad.")
        incremento_default = st.number_input(
            "1. Impuestos sobre el total (%)", min_value=0.0, max_value=99.99, value=0.0,
            step=1.0, key=f"factura_{rk}_incremento_default",
            help="Ejemplo: $8,400 ÷ (1 − 16%) = $10,000. Se aplica a todos los productos del pedido.")
        envio_default = st.number_input(
            "2. Envío a integrar en los precios ($)", min_value=0.0,
            value=tarifa_envio_actual() if st.session_state["catalogo_activo"] == "MAYOREO" else 0.0, step=1.0,
            key=f"factura_{rk}_envio_default", on_change=actualizar_cargo_factura,
            args=(rk, "envio_integrado", "prev_envio", f"factura_{rk}_envio_default"))
        comision_default = st.number_input(
            "3. Comisión a integrar en los precios ($)", min_value=0.0, value=0.0, step=1.0,
            key=f"factura_{rk}_comision_default", on_change=actualizar_cargo_factura,
            args=(rk, "comision_integrada", "prev_comision", f"factura_{rk}_comision_default"))
        st.caption("Envío y comisión pueden ser $0. Los montos se aplican a cada pedido y se reparten "
                   "en partes iguales entre sus productos, aumentando venta y utilidad. Puedes ajustarlos por cliente en la vista previa.")
        st.caption(
            "Pega solo la lista de productos. El nombre del cliente y el contacto los pones aquí arriba. "
            "Si pegas varios clientes, sepáralos con línea en blanco y pon el nombre arriba de cada lista."
        )

        # Selector de fecha del pedido (para registrar pedidos pasados al histórico)
        col_f1, col_f2 = st.columns([1, 2])
        with col_f1:
            opcion_fecha = st.radio(
                "Fecha del pedido",
                ["Hoy", "Fecha anterior"],
                horizontal=True,
                key=f"factura_{rk}_opcion_fecha_pedido",
            )
        with col_f2:
            hoy_mx = datetime.now(pytz.timezone(ZONA_HORARIA)).date()
            if opcion_fecha == "Fecha anterior":
                fecha_pedido = st.date_input(
                    "Selecciona la fecha",
                    value=hoy_mx,
                    max_value=hoy_mx,
                    key=f"factura_{rk}_fecha_pedido_custom",
                )
                st.caption("⚠️ Los tickets se guardarán con esta fecha en el histórico.")
            else:
                fecha_pedido = hoy_mx
                st.caption(f"📅 Usando fecha actual: {hoy_mx.strftime('%d/%m/%Y')}")

        # Campos rápidos arriba
        col_n, col_c, col_e = st.columns([2, 1, 1])
        with col_n:
            nombre_rapido = st.text_input(
                "Nombre del cliente (si pegas un solo pedido)",
                key=f"factura_{rk}_rapido_cliente_{rk}",
                placeholder="ej: Abue Lucero",
            )
        with col_c:
            contacto_default = st.selectbox(
                "Contacto",
                list(CONTACTOS.keys()),
                key=f"factura_{rk}_pegar_contacto",
            )
        with col_e:
            envio_rapido = False

        ejemplo_simple = """-[x] 1 de papa (500)
-[x] 5 pz de lechuga (5)
-[x] 2 de jitomate (2000)
-[x] bolsa de apio (1)"""

        ejemplo_multi = """Abue Lucero
* 1k dominico (1130)
* 4 zanahorias (529)

Laura Canales
* 2 Kg Limón (2029)
* 1 Kg Jitomate (1025)"""

        with st.expander("Ver formatos aceptados"):
            st.markdown("**Un solo pedido (escribe el nombre arriba):**")
            st.code(ejemplo_simple, language="text")
            st.markdown("**Varios pedidos (nombres dentro del texto):**")
            st.code(ejemplo_multi, language="text")

        texto_pegado = st.text_area(
            "Pega aquí",
            height=300,
            placeholder=ejemplo_simple,
            key=f"factura_{rk}_texto_pegado_{rk}",
        )

        clientes_con_envio = ""

        # Auto-procesar en cuanto haya texto suficiente
        procesar = st.button("🔍 Procesar pedido(s)", type="primary", key=f"factura_{rk}_procesar")

        if procesar:
            if not texto_pegado.strip():
                st.warning("Pega al menos un pedido.")
            else:
                texto = texto_pegado.strip()
                envios_set = {
                    e.strip().lower() for e in clientes_con_envio.split(",") if e.strip()
                }
                catalogo_keys = list(st.session_state.precios_dict.keys())
                preview = []

                # Detectar formato: ¿empieza con viñeta? -> es un solo cliente y el nombre está arriba
                primera_linea = texto.split("\n", 1)[0].strip()
                es_pedido_unico = bool(nombre_rapido.strip()) or bool(re.match(r"^(?:(?:[\*\-\u2022]|\d+[\.\)])\s*(?:\[\s*[xX]?\s*\]\s*)?|\[\s*[xX]?\s*\]\s*)", primera_linea))

                if es_pedido_unico:
                    # Modo simple: un solo cliente, nombre del campo de arriba
                    cliente_final = nombre_rapido.strip() or "Cliente"
                    # Inyectar el nombre al inicio para que el parser funcione igual
                    bloque = f"{cliente_final}\n{texto}"
                    cliente, productos_raw = parsear_bloque_pedido(bloque)
                    if cliente and productos_raw:
                        productos_match = []
                        for desc, gramos, origen_cantidad in productos_raw:
                            productos_match.append(construir_producto_preview(
                                desc, gramos, catalogo_keys, st.session_state.precios_dict,
                                origen_cantidad=origen_cantidad))
                        preview.append({
                            "cliente": cliente,
                            "lleva_envio": envio_rapido,
                            "productos": productos_match,
                        })
                else:
                    # Modo multi: separar por línea en blanco, primera línea de cada bloque es el nombre
                    bloques = [b for b in re.split(r"\n\s*\n", texto) if b.strip()]
                    for bloque in bloques:
                        cliente, productos_raw = parsear_bloque_pedido(bloque)
                        if not cliente or not productos_raw:
                            continue
                        lleva_envio = any(e in cliente.lower() for e in envios_set)
                        productos_match = []
                        for desc, gramos, origen_cantidad in productos_raw:
                            productos_match.append(construir_producto_preview(
                                desc, gramos, catalogo_keys, st.session_state.precios_dict,
                                origen_cantidad=origen_cantidad))
                        preview.append({
                            "cliente": cliente,
                            "lleva_envio": lleva_envio,
                            "productos": productos_match,
                        })

                if not preview:
                    st.error("No se pudieron detectar productos. Escribe (cantidad) según la UNIDAD registrada en Google Sheets.")
                else:
                    for ped in preview:
                        ped["envio_integrado"] = envio_default
                        ped["comision_integrada"] = comision_default
                        for prod in ped["productos"]:
                            prod["incremento_pct"] = incremento_default
                    # Limpiar editores anteriores al procesar un texto nuevo.
                    for widget_key in list(st.session_state):
                        if widget_key.startswith(f"factura_{rk}_prev_") or widget_key.startswith(f"factura_{rk}_new_"):
                            del st.session_state[widget_key]
                    # Cada nueva captura empieza con sus propios valores, sin omisiones anteriores.
                    for clave_preview in list(st.session_state):
                        if str(clave_preview).startswith(f"factura_{rk}_prev_"):
                            del st.session_state[clave_preview]
                    st.session_state["factura_preview_pedidos"] = preview
                    # Si TODO matcheó perfecto, mostrar mensaje verde
                    total_prods = sum(len(p["productos"]) for p in preview)
                    no_match = sum(
                        1 for p in preview for prod in p["productos"]
                        if producto_pendiente_preview(prod, st.session_state.precios_dict, st.session_state.costos_dict)
                    )
                    if no_match == 0:
                        st.success(
                            f"✅ {total_prods} productos detectados, todos con producto y cantidad. "
                            "Revisa abajo y dale 'Generar' si todo está bien."
                        )
                    else:
                        st.warning(
                            f"⚠️ {total_prods - no_match}/{total_prods} productos completos. "
                            f"Faltan {no_match} por revisar (corrige abajo)."
                        )

        # Mostrar y editar preview
        if "factura_preview_pedidos" in st.session_state and st.session_state["factura_preview_pedidos"]:
            st.divider()
            st.markdown("### Vista previa - corrige los matches incorrectos")
            st.caption(
                "Si algún producto quedó mal asignado, cámbialo del dropdown. "
                "Producto no encontrado: asígnalo, créalo o elige (omitir). "
                "Los paréntesis son gramos si UNIDAD=kg, piezas si UNIDAD=pz o costales si UNIDAD=costal."
            )

            catalogo_keys = sorted(st.session_state.precios_dict.keys())

            for i, ped in enumerate(st.session_state["factura_preview_pedidos"]):
                no_match = sum(producto_pendiente_preview(p, st.session_state.precios_dict, st.session_state.costos_dict) for p in ped["productos"])
                con_match = sum(not p.get("omitido") for p in ped["productos"]) - no_match

                label = f"**{ped['cliente']}** — {con_match} productos OK"
                if no_match > 0:
                    label += f", ⚠️ {no_match} por revisar"
                if ped["lleva_envio"]:
                    label += " 🚚 envío"

                with st.expander(label, expanded=True):
                    ce, cc = st.columns(2)
                    with ce:
                        ped["envio_integrado"] = st.number_input(
                            "Envío de este pedido ($)", min_value=0.0, value=float(ped.get("envio_integrado", envio_default)), step=1.0,
                            key=f"factura_{rk}_prev_envio_{i}")
                    with cc:
                        ped["comision_integrada"] = st.number_input(
                            "Comisión de este pedido ($)", min_value=0.0, value=float(ped.get("comision_integrada", comision_default)), step=1.0,
                            key=f"factura_{rk}_prev_comision_{i}")
                    st.caption("Ambos importes pueden ser $0. Se reparten en partes iguales entre las líneas de producto, sin aumentar el costo.")

                    for j, prod in enumerate(ped["productos"]):
                        col1, col2, col3 = st.columns([3, 3, 1])
                        with col1:
                            etiqueta = str(prod["descripcion_original"])
                            if tiene_indicador_empaque(prod["descripcion_original"]):
                                etiqueta = "📦 " + etiqueta
                            st.text(etiqueta)
                        with col2:
                            opciones = ["Producto no encontrado", "(omitir)", "➕ Crear nuevo producto"] + catalogo_keys
                            nuevo_match = seleccionar_producto_preview(prod, opciones, f"factura_{rk}_prev_match_{i}_{j}")
                            prod["omitido"] = nuevo_match == "(omitir)"
                            if nuevo_match in ("(omitir)", "Producto no encontrado"):
                                prod["match"] = None
                            elif nuevo_match == "➕ Crear nuevo producto":
                                prod["match"] = "__nuevo__"
                            else:
                                prod["match"] = nuevo_match
                        with col3:
                            editar_cantidad_preview(prod, f"factura_{rk}_prev_cant_{i}_{j}", st.session_state.precios_dict)
                        if not prod.get("omitido"):
                            if prod.get("aviso_unidad"):
                                st.warning(prod["aviso_unidad"])
                            if prod["match"] is None:
                                st.error("Producto no encontrado en esta lista. Asígnalo o crea uno nuevo.")
                            if not cantidad_valida_preview(prod, st.session_state.precios_dict):
                                st.warning("Cantidad pendiente. Introduce gramos, piezas o costales según la unidad de la hoja.")
                        if prod["match"] in st.session_state.precios_dict and prod["match"] in st.session_state.costos_dict:
                            cant, unidad = cantidad_y_unidad_preview(prod, st.session_state.precios_dict)
                            linea_base = calcular_linea_catalogo(prod["match"], cant,
                                st.session_state.precios_dict, st.session_state.costos_dict, unidad)
                            tarifa = st.session_state.precios_dict[prod["match"]]["precio_unitario"]
                            divisor = 1000 if unidad == "g" else 1
                            st.caption(f"{cant:g} {unidad} × ${tarifa:,.2f}/{st.session_state.precios_dict[prod['match']]['unidad_base']}" +
                                       (" ÷ 1,000" if divisor == 1000 else "") +
                                       f" = ${linea_base[3]:,.2f} de venta base")
                        if prod["match"] == "__nuevo__":
                            formulario_producto_preview(prod, f"factura_{rk}_nuevo_{i}_{j}",
                                f"factura_{rk}_prev_match_{i}_{j}")

                    lineas_factura = []
                    for prod in ped["productos"]:
                        nombre = prod["match"]
                        if nombre in st.session_state.precios_dict and cantidad_valida_preview(prod, st.session_state.precios_dict):
                            if nombre not in st.session_state.costos_dict:
                                st.error(f"Falta el costo de {nombre}. Carga o corrige el catálogo.")
                                continue
                            cant, unidad = cantidad_y_unidad_preview(prod, st.session_state.precios_dict)
                            lineas_factura.append({
                                "nombre": nombre.title(), "gramos": peso_equivalente_preview(prod, st.session_state.precios_dict),
                                "cantidad": cant, "unidad": unidad,
                                "gramos_por_unidad": st.session_state.precios_dict[nombre]["gramos_por_unidad"],
                                "costo_kg": st.session_state.costos_dict[nombre]["costo_unitario"],
                                "precio_kg": st.session_state.precios_dict[nombre]["precio_unitario"],
                                "incremento_pct": prod["incremento_pct"],
                            })
                    ped["lineas_factura"] = lineas_factura
                    ped["productos_calculados"] = []
                    ped["error_calculo"] = False
                    try:
                        ped["productos_calculados"] = calcular_productos_factura(
                            lineas_factura, ped["envio_integrado"], ped["comision_integrada"])
                        if ped["productos_calculados"]:
                            mostrar_resumen_factura(ped["productos_calculados"])
                            envio_cobrado, envio_gratis, peso_kg = resolver_envio(
                                ((p["cantidad"] if p["unidad"] == "g" else p["cantidad"] *
                                  (1000 if p["unidad"] == "kg" else p["gramos_por_unidad"]))
                                 for p in lineas_factura), True,
                                st.session_state["catalogo_activo"], ped["envio_integrado"])
                            st.caption(f"Peso: {peso_kg:g} kg · " +
                                ("Envío gratis por superar 35 kg" if envio_gratis else
                                 f"Envío integrado: ${envio_cobrado:,.2f}"))
                    except ValueError as error:
                        ped["error_calculo"] = True
                        st.error(str(error))

            st.divider()

            # Detectar productos sin asignar ANTES de mostrar botón de generar
            productos_sin_asignar = []
            for ped in st.session_state["factura_preview_pedidos"]:
                for prod in ped["productos"]:
                    if producto_pendiente_preview(prod, st.session_state.precios_dict,
                                                   st.session_state.costos_dict):
                        productos_sin_asignar.append({
                            "cliente": ped["cliente"],
                            "descripcion": prod["descripcion_original"],
                            "cantidad_txt": preview_texto_cantidad(prod, st.session_state.precios_dict),
                        })

            if productos_sin_asignar:
                st.error(
                    f"⚠️ Hay {len(productos_sin_asignar)} productos pendientes de revisar. "
                    "Asigna o crea cada producto y verifica su cantidad. "
                    "Para excluirlo, selecciona (omitir) en esa línea."
                )
                with st.expander("Ver productos pendientes", expanded=True):
                    for sa in productos_sin_asignar:
                        st.markdown(
                            f"- **{sa['cliente']}**: `{sa['descripcion']}` ({sa['cantidad_txt']})"
                        )

            col_g1, col_g2 = st.columns(2)
            with col_g1:
                puede_generar = (not productos_sin_asignar) and not any(
                    p.get("error_calculo") for p in st.session_state["factura_preview_pedidos"])
                puede_generar = puede_generar and any(
                    p.get("productos_calculados") for p in st.session_state["factura_preview_pedidos"])
                if st.button(
                    "✅ Generar todos los tickets",
                    type="primary",
                    use_container_width=True,
                    disabled=not puede_generar,
                    key=f"factura_{rk}_generar",
                ):
                    generados = 0
                    for ped in st.session_state["factura_preview_pedidos"]:
                        productos_finales = ped["productos_calculados"]
                        if not productos_finales:
                            continue
                        descuento_aplicar = 0.0
                        totales = calcular_totales(productos_finales, False)
                        pedido = {
                            "tipo": "factura",
                            "lineas_factura": ped["lineas_factura"],
                            "envio_integrado": ped["envio_integrado"],
                            "comision_integrada": ped["comision_integrada"],
                            "cliente": ped["cliente"],
                            "contacto": contacto_default,
                            "telefono": CONTACTOS[contacto_default],
                            "lleva_envio": ped["lleva_envio"],
                            "descuento": descuento_aplicar,
                            "productos": productos_finales,
                            **_hora_ticket_cdmx(fecha_pedido),
                            **totales,
                        }
                        preparar_remision(pedido)
                        pedido["catalogo_origen"] = st.session_state["catalogo_activo"]
                        st.session_state.pedidos.append(pedido)
                        generados += 1

                    del st.session_state["factura_preview_pedidos"]
                    # Forzar reset de los widgets del tab Pegar incrementando el contador.
                    # Esto cambia los keys de los widgets, así que se recrean vacíos.
                    if generados > 0:
                        st.session_state.factura_reset_count += 1
                    msg = f"✅ Se generaron {generados} tickets."
                    st.success(msg)
                    st.rerun()
            with col_g2:
                if st.button("🚫 Descartar vista previa", use_container_width=True, key=f"factura_{rk}_descartar"):
                    del st.session_state["factura_preview_pedidos"]
                    st.rerun()



# ============================
# Tab 3: Modificar
# ============================
with tab_modificar:
    if not catalogo_disponible:
        st.warning("Primero carga el catálogo desde el panel lateral para utilizar esta sección.")
    else:
        if not st.session_state.pedidos:
            st.info("Aún no hay tickets para modificar.")
        else:
            st.subheader("Modificar ticket existente")

            for ticket in st.session_state.pedidos:
                ticket.setdefault("_ui_id", uuid4().hex)
            indices_tickets = {ticket["_ui_id"]: i for i, ticket in enumerate(st.session_state.pedidos)}
            etiquetas_tickets = {
                ticket["_ui_id"]: (
                    f"{i+1}. {ticket['cliente']} ({ticket['contacto']}) - ${ticket['nuevo_total']:,.2f}"
                ) for i, ticket in enumerate(st.session_state.pedidos)
            }
            ticket_seleccionado = st.selectbox(
                "Selecciona el ticket",
                list(indices_tickets),
                key="modificar_ticket_seleccionado",
                format_func=etiquetas_tickets.get,
            )

            idx_sel = indices_tickets[ticket_seleccionado]
            pedido = st.session_state.pedidos[idx_sel]
            if pedido.get("catalogo_origen", "MENUDEO") != st.session_state["catalogo_activo"]:
                st.error("Este ticket pertenece a otra lista. Selecciona su modalidad para modificarlo.")
                st.stop()
            edit_key = f"{pedido['_ui_id']}_{pedido.get('_ui_revision', 0)}"

            col_vista, col_edit = st.columns([1, 1])

            with col_vista:
                st.markdown("**Vista actual**")
                png_bytes = generar_ticket_png(pedido)
                st.image(png_bytes, width=380)

            with col_edit:
                st.markdown("**Acciones**")

                if pedido.get("tipo") == "factura":
                    with st.expander("Datos de la remisión y entrega"):
                        with st.form(f"remision_datos_{edit_key}"):
                            folio_edit = st.text_input("Folio interno", value=pedido["folio_remision"])
                            direccion_edit = st.text_input("Domicilio de entrega (opcional)", value=pedido.get("domicilio_entrega", ""))
                            estados_pago = ["Por confirmar", "Pendiente", "Pagado", "Pago parcial"]
                            estado_edit = st.selectbox("Estado de pago", estados_pago,
                                index=estados_pago.index(pedido.get("estado_pago", "Por confirmar")))
                            medio_edit = st.text_input("Medio de pago (opcional)", value=pedido.get("medio_pago", ""))
                            cfdi_edit = st.text_input("Folio fiscal del CFDI relacionado (opcional)", value=pedido.get("cfdi_referencia", ""))
                            observaciones_edit = st.text_area("Observaciones de entrega (opcional)", value=pedido.get("observaciones_remision", ""))
                            if st.form_submit_button("Guardar datos de remisión"):
                                if not folio_edit.strip():
                                    st.error("El folio no puede estar vacío.")
                                elif any(p is not pedido and p.get("folio_remision") == folio_edit.strip() for p in st.session_state.pedidos):
                                    st.error("Ese folio ya existe en otro pedido de esta sesión.")
                                else:
                                    pedido.update(folio_remision=folio_edit.strip(), domicilio_entrega=direccion_edit.strip(),
                                        estado_pago=estado_edit, medio_pago=medio_edit.strip(), cfdi_referencia=cfdi_edit.strip(),
                                        observaciones_remision=observaciones_edit.strip())
                                    st.rerun()


                # Cambiar contacto asignado
                contactos_list = list(CONTACTOS.keys())
                idx_contacto_actual = (
                    contactos_list.index(pedido["contacto"])
                    if pedido["contacto"] in contactos_list else 0
                )
                nuevo_contacto = st.selectbox(
                    "Contacto asignado",
                    contactos_list,
                    index=idx_contacto_actual,
                    key=f"contacto_mod_{edit_key}",
                )
                if nuevo_contacto != pedido["contacto"]:
                    pedido["contacto"] = nuevo_contacto
                    pedido["telefono"] = CONTACTOS[nuevo_contacto]
                    pedido["_ui_revision"] = pedido.get("_ui_revision", 0) + 1
                    st.rerun()

                if pedido.get("tipo") == "factura":
                    st.caption("Costo ajustado = costo base ÷ (1 − impuestos/100). La diferencia sube también la venta; adicional y comisión aumentan la utilidad.")
                    rev_factura = pedido.get("revision_factura", 0)
                    with st.form(f"editar_factura_{edit_key}_{rev_factura}"):
                        envio_edit = st.number_input("2. Envío a integrar en los precios ($)", min_value=0.0,
                            value=float(pedido["envio_integrado"]), key=f"fe_env_{edit_key}_{rev_factura}")
                        comision_edit = st.number_input("3. Comisión ($)", min_value=0.0,
                            value=float(pedido["comision_integrada"]), key=f"fe_com_{edit_key}_{rev_factura}")
                        pct_edit = st.number_input("Impuestos sobre el total (%)", min_value=0.0, max_value=99.99,
                            value=min(99.99, float(pedido["lineas_factura"][0]["incremento_pct"])),
                            key=f"fe_pct_{edit_key}_{rev_factura}")
                        lineas_edit = []
                        faltan_precios_edit = False
                        for j, linea in enumerate(pedido["lineas_factura"]):
                            opciones_edit = sorted(st.session_state.precios_dict)
                            clave_actual = resolver_clave_catalogo(linea["nombre"], opciones_edit)
                            if clave_actual is None:
                                opciones_edit = [linea["nombre"]] + opciones_edit
                                clave_actual = linea["nombre"]
                            nombre_edit = st.selectbox("Producto", opciones_edit,
                                index=opciones_edit.index(clave_actual),
                                key=f"fe_prod_{edit_key}_{rev_factura}_{j}")
                            base = unidad_base_producto(nombre_edit, st.session_state.precios_dict)
                            unidad_edit = "g" if base == "kg" else base
                            cantidad_original = float(linea.get("cantidad", linea.get("gramos", 0)))
                            if unidad_edit != linea.get("unidad", "g"):
                                cantidad_original = 0.0
                            cantidad_edit = st.number_input(f"Cantidad ({unidad_edit}, 0 para quitar)", min_value=0.0,
                                value=cantidad_original, step=10.0 if unidad_edit == "g" else 1.0,
                                key=f"fe_cant_{edit_key}_{rev_factura}_{j}")
                            if cantidad_edit > 0 and nombre_edit not in st.session_state.precios_dict:
                                faltan_precios_edit = True
                                st.error("Producto ausente del catálogo actual.")
                            elif cantidad_edit > 0:
                                peso_unit = st.session_state.precios_dict[nombre_edit]["gramos_por_unidad"]
                                peso = cantidad_edit if unidad_edit == "g" else cantidad_edit * peso_unit
                                lineas_edit.append({**linea, "nombre": nombre_edit.title(),
                                    "gramos": peso, "cantidad": cantidad_edit, "unidad": unidad_edit,
                                    "gramos_por_unidad": peso_unit, "incremento_pct": pct_edit,
                                    "precio_kg": st.session_state.precios_dict[nombre_edit]["precio_unitario"],
                                    "costo_kg": st.session_state.costos_dict[nombre_edit]["costo_unitario"]})
                        if st.form_submit_button("Guardar cambios de factura"):
                            if faltan_precios_edit:
                                st.error("No se guardaron cambios: faltan precios en la hoja seleccionada.")
                            elif not lineas_edit:
                                st.error("Conserva al menos un producto o elimina el ticket completo.")
                            else:
                                try:
                                    productos_edit = calcular_productos_factura(lineas_edit, envio_edit, comision_edit,
                                        modalidad=pedido.get("catalogo_origen", "MENUDEO"))
                                except ValueError as error:
                                    st.error(str(error))
                                else:
                                    pedido.update(lineas_factura=lineas_edit, productos=productos_edit,
                                        envio_integrado=envio_edit, comision_integrada=comision_edit,
                                        lleva_envio=False, descuento=0.0)
                                    pedido["revision_factura"] = rev_factura + 1
                                    pedido.update(totales_pedido(pedido, descuento=0.0))
                                    pedido["_ui_revision"] = pedido.get("_ui_revision", 0) + 1
                                    st.rerun()
                    mostrar_resumen_factura(pedido["productos"])
                else:
                    # Cambiar envío
                    nuevo_envio = st.checkbox(
                        "Lleva envío", value=pedido["lleva_envio"], key=f"envio_{edit_key}"
                    )
                    if nuevo_envio != pedido["lleva_envio"]:
                        pedido["lleva_envio"] = nuevo_envio
                        totales = totales_pedido(pedido, descuento=0.0)
                        pedido.update(totales)
                        pedido["descuento"] = 0.0
                        pedido["_ui_revision"] = pedido.get("_ui_revision", 0) + 1
                        st.rerun()

                    resumen_envio = totales_pedido(pedido)
                    st.caption(f"Peso: {resumen_envio['peso_kg']:g} kg · " +
                        ("Envío gratis por superar 35 kg" if resumen_envio["envio_gratis"] else
                         f"Envío: ${resumen_envio['costo_envio']:,.2f}"))
                    st.markdown("**Productos del ticket**")
                    if pedido["productos"]:
                        for i, (nombre, gr, cto, vta) in enumerate(pedido["productos"]):
                            col_p, col_g, col_b = st.columns([3, 2, 1])
                            opciones_edit = sorted(st.session_state.precios_dict)
                            clave_actual = resolver_clave_catalogo(nombre, opciones_edit)
                            if clave_actual is None:
                                opciones_edit = [nombre] + opciones_edit
                                clave_actual = nombre
                            nombre_edit = col_p.selectbox("Producto", opciones_edit,
                                index=opciones_edit.index(clave_actual), key=f"prod_{edit_key}_{i}")
                            with col_g:
                                base_edit = unidad_base_producto(nombre_edit, st.session_state.precios_dict)
                                unidad_edit = "g" if base_edit == "kg" else base_edit
                                previa = cantidad_linea(pedido["productos"][i])
                                if unidad_edit != unidad_visual_linea(pedido["productos"][i]):
                                    previa = 0.0
                                nuevos_gr = st.number_input(unidad_edit, min_value=0.0,
                                    value=float(previa), step=50.0 if unidad_edit == "g" else 1.0,
                                    key=f"gr_{edit_key}_{i}_{unidad_edit}", label_visibility="collapsed")
                            with col_b:
                                if st.button("🗑️", key=f"del_{edit_key}_{i}"):
                                    pedido["productos"].pop(i)
                                    totales = totales_pedido(pedido, descuento=0.0)
                                    pedido.update(totales)
                                    pedido["descuento"] = 0.0
                                    if not pedido["productos"]:
                                        st.session_state.pedidos.pop(idx_sel)
                                    pedido["_ui_revision"] = pedido.get("_ui_revision", 0) + 1
                                    st.rerun()

                            if (nuevos_gr != cantidad_linea(pedido["productos"][i]) or nombre_edit != clave_actual) and nuevos_gr > 0:
                                key = nombre_edit
                                if key not in st.session_state.precios_dict:
                                    st.error("Producto ausente de la hoja actual. Selecciona uno disponible o elimina la línea.")
                                else:
                                    pedido["productos"][i] = calcular_linea_catalogo(
                                        key, nuevos_gr, st.session_state.precios_dict,
                                        st.session_state.costos_dict, unidad_edit)
                                    totales = totales_pedido(pedido, descuento=0.0)
                                    pedido.update(totales)
                                    pedido["descuento"] = 0.0
                                    pedido["_ui_revision"] = pedido.get("_ui_revision", 0) + 1
                                    st.rerun()

                    # Agregar producto
                    st.markdown("**Agregar producto**")
                    col_np, col_ng, col_nb = st.columns([3, 1, 1])
                    with col_np:
                        opciones_prod = ["", "➕ Crear nuevo producto"] + sorted(st.session_state.precios_dict.keys())
                        nuevo_prod = st.selectbox(
                            "Producto",
                            opciones_prod,
                            format_func=lambda x: x.title() if x and not x.startswith("➕") else (x or "-- selecciona --"),
                            key=f"nuevo_prod_{edit_key}",
                            label_visibility="collapsed",
                        )
                    with col_ng:
                        unidad_nuevo = ("g" if unidad_base_producto(nuevo_prod, st.session_state.precios_dict) == "kg"
                                        else unidad_base_producto(nuevo_prod, st.session_state.precios_dict))
                        nuevos_g = st.number_input(unidad_nuevo, min_value=0.0,
                            value=500.0 if unidad_nuevo == "g" else 1.0,
                            step=50.0 if unidad_nuevo == "g" else 1.0,
                            key=f"nuevo_g_{edit_key}_{unidad_nuevo}", label_visibility="collapsed")
                    with col_nb:
                        if st.button("➕", key=f"add_{edit_key}"):
                            if nuevo_prod and nuevo_prod != "➕ Crear nuevo producto" and nuevos_g > 0:
                                pedido["productos"].append(calcular_linea_catalogo(
                                    nuevo_prod, nuevos_g, st.session_state.precios_dict,
                                    st.session_state.costos_dict, unidad_nuevo))
                                totales = totales_pedido(pedido, descuento=0.0)
                                pedido.update(totales)
                                pedido["descuento"] = 0.0
                                pedido["_ui_revision"] = pedido.get("_ui_revision", 0) + 1
                                st.rerun()

                    if nuevo_prod == "➕ Crear nuevo producto":
                        if nuevos_g <= 0:
                            st.warning("Captura los gramos antes de crear y agregar el producto.")
                        else:
                            clave_nueva = formulario_nuevo_producto(f"modificar_{edit_key}")
                            if clave_nueva:
                                pedido["productos"].append(calcular_linea_catalogo(
                                    clave_nueva, nuevos_g if unidad_nuevo == "g" else 1,
                                    st.session_state.precios_dict, st.session_state.costos_dict,
                                    "g" if unidad_base_producto(clave_nueva, st.session_state.precios_dict) == "kg"
                                        else unidad_base_producto(clave_nueva, st.session_state.precios_dict)))
                                pedido.update(totales_pedido(pedido, descuento=0.0))
                                pedido["descuento"] = 0.0
                                pedido["_ui_revision"] = pedido.get("_ui_revision", 0) + 1
                                st.rerun()

                st.divider()
                if st.button("🗑️ Eliminar ticket completo", key=f"del_ticket_{edit_key}"):
                    st.session_state.pedidos.pop(idx_sel)
                    pedido["_ui_revision"] = pedido.get("_ui_revision", 0) + 1
                    st.rerun()


# ============================
# Tab 4: Resumen
# ============================
def _respaldo_impresion(pedidos, indices):
    import hashlib
    if not 1 <= len(indices) <= 60:
        raise ValueError("Selecciona entre 1 y 60 tickets por respaldo.")
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for i in indices:
            p = deepcopy(pedidos[i])
            tipo = "remision" if p.get("tipo")=="factura" else "ticket"
            base = f"{i+1:04d}_{tipo}"
            for nombre, generar in (("original.png",generar_ticket_png),
                                     ("termico.png",generar_ticket_termico_png),
                                     ("termico.pdf",generar_ticket_termico_pdf)):
                datos = generar(p)
                if len(datos)>12_000_000 or buf.tell()+len(datos)>45_000_000:
                    raise ValueError("Selecciona menos tickets para este respaldo.")
                z.writestr(f"{base}_{hashlib.sha256(datos).hexdigest()[:16]}_{nombre}",datos)
    return buf.getvalue()


def _leer_respaldo(contenido):
    """Lee solo imágenes y PDF en memoria. No extrae rutas ni importa pedidos."""
    import hashlib, re
    if len(contenido)>46_000_000:
        raise ValueError("Archivo demasiado grande.")
    with zipfile.ZipFile(io.BytesIO(contenido)) as z:
        infos = z.infolist()
        if not 1 <= len(infos)<=180 or sum(x.file_size for x in infos)>80_000_000:
            raise ValueError("El respaldo supera el límite.")
        docs={}
        for item in infos:
            m=re.fullmatch(r"(\d{4}_(?:ticket|remision))_([0-9a-f]{16})_(original\.png|termico\.(?:png|pdf))",item.filename)
            if not m or item.file_size>12_000_000 or item.flag_bits & 1:
                raise ValueError("El ZIP no corresponde a un respaldo V8.1.")
            nombre=m[1]+"_"+m[3]
            data=z.read(item)
            if nombre in docs or hashlib.sha256(data).hexdigest()[:16]!=m[2]:
                raise ValueError("Copia incompleta o repetida.")
            if nombre.endswith(".png"):
                if not data.startswith(b"\x89PNG\r\n\x1a\n"):
                    raise ValueError("PNG incorrecto.")
                with Image.open(io.BytesIO(data)) as im:
                    if im.width*im.height>25_000_000: raise ValueError("Imagen demasiado grande.")
                    im.verify()
            elif not data.startswith(b"%PDF-") or b"%%EOF" not in data[-2048:]:
                raise ValueError("PDF incompleto.")
            docs[nombre]=data
        return docs


def _recuperar_impresiones():
    with st.expander("Recuperar tickets de un respaldo"):
        st.caption("Usa un ZIP de respaldo generado aquí. Las copias se recuperan sin recalcular, registrar ventas ni enviar nada a la impresora.")
        fichero=st.file_uploader("Respaldo de impresión V8.1",type=["zip"],key="ticket_importar_v81")
        if fichero is not None:
            try:
                docs=_leer_respaldo(fichero.getvalue())
            except Exception:
                st.error("No pude validar el ZIP. Usa el archivo de respaldo original, sin modificar.")
                return
            nombre=st.selectbox("Copia a recuperar",list(docs))
            mime="image/png" if nombre.endswith(".png") else "application/pdf"
            if mime=="image/png":
                st.image(docs[nombre],width=320)
            st.download_button("Descargar copia exacta",docs[nombre],nombre,mime,key="copia_v81")


def _panel_impresion(pedidos, indices):
    with st.expander("Respaldar o reimprimir la selección"):
        st.caption("El ZIP incluye el original con costos y las copias térmicas. Guárdalo en privado. Para reimprimir sin Bluefy usa el PDF térmico.")
        if st.button("Preparar respaldo",disabled=not indices,key="preparar_zip_v81"):
            try:
                st.session_state["respaldo_v81"] = (_respaldo_impresion(pedidos,indices),datetime.now(pytz.timezone(ZONA_HORARIA)).strftime("%Y%m%d_%H%M%S"))
            except Exception as exc:
                st.session_state.pop("respaldo_v81",None)
                st.error(str(exc))
        if "respaldo_v81" in st.session_state:
            datos,fecha=st.session_state["respaldo_v81"]
            st.download_button("Descargar respaldo preparado · "+fecha,datos,"tickets_"+fecha+".zip","application/zip")
        enviados=st.session_state.get("bluefy_ids_ya_enviados",{})
        candidatos=[i for i in indices if f"{pedidos[i].get('_ui_id')}:{pedidos[i].get('_ui_revision',0)}" in enviados]
        if not candidatos:
            return
        elegido=st.selectbox("Reimprimir un ticket enviado",candidatos,format_func=lambda i:f"{i+1} · {pedidos[i]['cliente']}")
        origen=pedidos[elegido]
        version=f"{origen['_ui_id']}:{origen.get('_ui_revision',0)}"
        st.caption("La recepción en Bluefy no confirma la salida en papel. Revisa la impresora antes de pedir otra copia.")
        clave="copia_bluefy_"+version
        if st.button("Preparar otra copia en Bluefy",key="preparar_"+version):
            st.session_state.setdefault(clave,uuid4().hex)
        if clave in st.session_state:
            copia=deepcopy(origen)
            copia["_ui_id"]=st.session_state[clave]
            if st.button("Confirmar una copia adicional",key="confirmar_"+copia["_ui_id"]):
                try:
                    n,msg=_bluefy_enviar_seleccionados([copia],[0])
                except Exception:
                    st.warning("Sin confirmación. Comprueba Bluefy antes de reintentar. Se conserva el identificador de copia.")
                else:
                    st.session_state.pop(clave,None)
                    st.info(msg)
            if st.button("Cerrar sin otro envío",key="cerrar_"+version):
                st.session_state.pop(clave,None)
                st.rerun()


with tab_resumen:
    _recuperar_impresiones()
    if not catalogo_disponible:
        st.warning("Primero carga el catálogo desde el panel lateral para utilizar esta sección.")
    else:
        pedidos = st.session_state.pedidos
        # El envío a Bluefy es exclusivamente MANUAL: se seleccionan tickets abajo.
        # No hay casilla ni envío automático al generar nuevos pedidos.
        if not pedidos:
            st.info("Aún no hay tickets generados.")
        else:
            st.divider()
            st.subheader("📥 Descargar")

            # Conserva ZIP/PNG, pero evita procesar imágenes mientras esté oculto.
            zip_buf = io.BytesIO()
            if MOSTRAR_EXPORTACIONES_TICKETS:
                with zipfile.ZipFile(zip_buf, "w") as zf:
                    for p in pedidos:
                        png = generar_ticket_png(p)
                        zf.writestr(f"{p['cliente'].replace(' ', '_')}.png", png)
                zip_buf.seek(0)

            # ---- Gastos extra para el CSV (independiente de tickets/utilidad/análisis) ----
            st.divider()
            st.subheader("💸 Gastos adicionales")
            st.caption(
                "Registra gastos como gasolina, empaques, etc. Se sumarán como filas extra "
                "en el CSV descargable, asignados al contacto que pagó. **No afectan los tickets, "
                "la utilidad, ni el análisis de clientes.**"
            )

            with st.expander("➕ Agregar gasto", expanded=False):
                cg1, cg2, cg3, cg4 = st.columns([1, 2, 1, 1])
                with cg1:
                    gasto_contacto = st.selectbox(
                        "Contacto",
                        list(CONTACTOS.keys()),
                        key="gasto_contacto",
                    )
                with cg2:
                    gasto_concepto = st.text_input(
                        "Concepto",
                        placeholder="ej: Gasolina, Bolsas, Estacionamiento",
                        key="gasto_concepto",
                    )
                with cg3:
                    gasto_monto = st.number_input(
                        "Monto",
                        min_value=0.0,
                        step=10.0,
                        key="gasto_monto",
                    )
                with cg4:
                    st.write("")
                    st.write("")
                    if st.button("Agregar", use_container_width=True):
                        if gasto_monto > 0:
                            st.session_state.gastos_sesion.append({
                                "contacto": gasto_contacto,
                                "concepto": gasto_concepto.strip() or "Gasto",
                                "monto": float(gasto_monto),
                            })
                            st.rerun()
                        else:
                            st.error("El monto debe ser mayor a 0")

            if st.session_state.gastos_sesion:
                st.markdown("**Gastos registrados en esta sesión:**")
                for idx, g in enumerate(st.session_state.gastos_sesion):
                    gc1, gc2, gc3, gc4 = st.columns([1, 2, 1, 1])
                    gc1.text(g["contacto"])
                    gc2.text(g["concepto"])
                    gc3.text(f"${g['monto']:,.2f}")
                    with gc4:
                        if st.button("🗑️", key=f"del_gasto_{idx}"):
                            st.session_state.gastos_sesion.pop(idx)
                            st.rerun()

                # Resumen rápido por contacto
                total_por_contacto = {}
                for g in st.session_state.gastos_sesion:
                    total_por_contacto[g["contacto"]] = total_por_contacto.get(g["contacto"], 0) + g["monto"]
                resumen_gastos = "  |  ".join(
                    f"{c}: ${m:,.2f}" for c, m in total_por_contacto.items()
                )
                st.caption(f"Total gastos: {resumen_gastos}")

            # ---- CSV de resumen (incluye gastos como filas extra con cliente='GASTO') ----
            data = {nombre: [] for nombre in CONTACTOS.keys()}
            costos = {nombre: [] for nombre in CONTACTOS.keys()}
            # 1. Filas de clientes (pedidos normales)
            for p in pedidos:
                data[p["contacto"]].append(p["cliente"])
                costos[p["contacto"]].append(f"{p['subtotal_costo']:.2f}")
            # 2. Filas de gastos (independientes, marcadas como 'GASTO')
            for g in st.session_state.gastos_sesion:
                etiqueta = f"GASTO: {g['concepto']}" if g["concepto"] else "GASTO"
                data[g["contacto"]].append(etiqueta)
                costos[g["contacto"]].append(f"{g['monto']:.2f}")

            max_p = max((len(v) for v in data.values()), default=0)
            for key in data:
                while len(data[key]) < max_p:
                    data[key].append("")
                    costos[key].append("")
            merged = []
            for i in range(max_p):
                row = []
                for key in data:
                    row.append(data[key][i])
                    row.append(costos[key][i])
                merged.append(row)
            columnas = []
            for key in data:
                columnas.append(key)
                columnas.append("COSTO")
            df_csv = pd.DataFrame(merged, columns=columnas)
            csv_bytes = df_csv.to_csv(index=False).encode("utf-8")

            st.divider()
            st.subheader("TICKET IMPRESO")
            st.caption("Marca los clientes que quieres imprimir directamente desde Bluefy.")
            indices_impresos = seleccionar_tickets_impresos(pedidos)
            _bluefy_widget_envio(pedidos, indices_impresos)
            _panel_impresion(pedidos, indices_impresos)

            # Exportaciones de 58 mm para Print Fast: conservar funciones, ocultar UI.
            if MOSTRAR_DESCARGAS_PRINT_FAST:
                st.divider()
                descargar_tickets_impresos(pedidos, indices_impresos)

            # Descargas normales: preservar el ZIP y PDF originales con costos.
            if MOSTRAR_EXPORTACIONES_TICKETS:
                st.divider()
                st.markdown("**Descargas habituales (incluyen costos)**")
                col_zip, col_pdf = st.columns(2)
                with col_zip:
                    st.download_button(
                        "📦 Descargar ZIP con tickets",
                        data=zip_buf.getvalue(),
                        file_name="tickets_generados.zip",
                        mime="application/zip",
                        use_container_width=True,
                    )
                with col_pdf:
                    st.download_button(
                        "📄 Descargar tickets en PDF",
                        data=generar_tickets_pdf(pedidos),
                        file_name="tickets_para_imprimir.pdf",
                        mime="application/pdf",
                        use_container_width=True,
                        key="descargar_tickets_pdf",
                    )
                st.caption("PDF en carta horizontal: dos recuadros del mismo tamaño por hoja, listos para recortar y engrapar. Cada recuadro indica Parte 1 de 2, Parte 2 de 2, etc. Datos completos al inicio y encabezado breve en continuaciones; márgenes de al menos 1 cm. "
                           "Lee primero el recuadro izquierdo y después el derecho. Al imprimir, usa tamaño real (100%) y una página por hoja.")
            st.download_button(
                "📄 Descargar CSV de pedidos",
                data=csv_bytes,
                file_name="pedidos_resumen.csv",
                mime="text/csv",
                use_container_width=True,
            )

            st.divider()
            st.subheader("Resumen global de la sesión")

            total_costo = sum(p["subtotal_costo"] for p in pedidos)
            total_venta_bruta = sum(p["subtotal_venta"] for p in pedidos)
            total_envios = sum(p["costo_envio"] for p in pedidos)
            total_descuentos = sum(p["descuento"] for p in pedidos)
            total_cobrado = sum(p["nuevo_total"] for p in pedidos)
            utilidad_total = sum(p["utilidad"] for p in pedidos)
            utilidad_pct = (utilidad_total / total_costo * 100) if total_costo > 0 else 0

            c1, c2, c3, c4 = st.columns(4)
            c1.metric("Tickets", len(pedidos))
            c2.metric("Costo total", f"${total_costo:,.2f}")
            c3.metric("Total cobrado", f"${total_cobrado:,.2f}")
            c4.metric("Utilidad", f"${utilidad_total:,.2f}", f"{utilidad_pct:.2f}%")

            c5, c6, c7 = st.columns(3)
            c5.metric("Venta bruta productos", f"${total_venta_bruta:,.2f}")
            c6.metric("Envíos cobrados", f"${total_envios:,.2f}")
            c7.metric("Descuentos", f"${total_descuentos:,.2f}")

            st.divider()
            st.subheader("👤 Desglose por persona")

            cols_personas = st.columns(len(CONTACTOS))
            for idx, nombre_contacto in enumerate(CONTACTOS.keys()):
                pc = [p for p in pedidos if p["contacto"] == nombre_contacto]
                envios = sum(p["costo_envio"] for p in pc)
                num_env = sum(1 for p in pc if p["costo_envio"] > 0)
                costo_c = sum(p["subtotal_costo"] for p in pc)
                util_c = sum(p["utilidad"] for p in pc)
                util_pct_c = (util_c / costo_c * 100) if costo_c > 0 else 0

                with cols_personas[idx]:
                    st.markdown(f"### {nombre_contacto}")
                    st.metric("Tickets", f"{len(pc)} ({num_env} con envío)")
                    st.metric("Envíos cobrados", f"${envios:,.2f}")
                    st.metric("Costo", f"${costo_c:,.2f}")
                    st.metric("Utilidad", f"${util_c:,.2f}", f"{util_pct_c:.2f}%")

            st.divider()
            st.subheader("⚖️ Cantidad consumida por producto y unidad")
            cantidades_prod = {}
            for p in pedidos:
                for linea in p["productos"]:
                    clave = (linea[0], unidad_visual_linea(linea))
                    cantidades_prod[clave] = cantidades_prod.get(clave, 0) + cantidad_linea(linea)
            if cantidades_prod:
                st.dataframe(pd.DataFrame([
                    {"Producto": nombre, "Unidad": unidad, "Cantidad": cantidad}
                    for (nombre, unidad), cantidad in sorted(cantidades_prod.items())
                ]), use_container_width=True, hide_index=True)

            st.divider()
            st.subheader("💾 Guardar al histórico")
            st.caption(
                "Guarda permanentemente estos pedidos en Google Sheets para análisis futuros. "
                "Los datos quedan en las pestañas HISTORICO_TICKETS y HISTORICO_PRODUCTOS."
            )

            if st.session_state.get("historico_guardado_sesion", False) and not any(p.get("_historico_id") for p in pedidos):
                st.warning("Esta sesión incluye tickets guardados con la versión anterior, sin identificadores. No vuelvas a guardarlos sin revisar ambas hojas para evitar duplicados.")
            else:
                if st.button("💾 Guardar / verificar todos los tickets al histórico", type="primary"):
                    with st.spinner("Comprobando, guardando y verificando ambas hojas de Google Sheets..."):
                        tickets_g, productos_g = guardar_pedidos_en_historico(pedidos)
                    if tickets_g is None:
                        st.session_state["historico_guardado_sesion"] = False
                        st.error(f"Guardado no confirmado: {productos_g}")
                    else:
                        st.success(f"✅ Guardado verificado: {tickets_g} tickets y {productos_g} líneas de productos confirmados en ambas hojas de Google Sheets.")
                        st.session_state["historico_guardado_sesion"] = True
                        cargar_historico.clear()

            st.divider()
            if MOSTRAR_EXPORTACIONES_TICKETS:
                with st.expander("Ver imágenes de los tickets", expanded=False):
                    cols_gal = st.columns(3)
                    for i, p in enumerate(pedidos):
                        with cols_gal[i % 3]:
                            png = generar_ticket_png(p)
                            st.image(png, caption=f"{p['cliente']} - ${p['nuevo_total']:,.2f}", use_container_width=True)
                            st.download_button(
                                "📄 Descargar este ticket en PDF",
                                data=generar_tickets_pdf([p]),
                                file_name=f"ticket_{i+1}.pdf",
                                mime="application/pdf",
                                key=f"pdf_ticket_galeria_{i}",
                                use_container_width=True,
                            )


# ============================
# Tab 5: Análisis de clientes
# ============================
def mostrar_analisis_clientes():
    st.subheader("📈 Análisis de clientes")
    st.caption(
        "Datos acumulados de todos los pedidos guardados al histórico. "
        "Usa esta vista para identificar clientes fieles, productos más vendidos y oportunidades."
    )

    col_recargar, col_info = st.columns([1, 3])
    with col_recargar:
        if st.button("🔄 Recargar histórico"):
            cargar_historico.clear()
            st.rerun()

    resultado = cargar_historico()
    if resultado is None or (isinstance(resultado[0], type(None))):
        st.error(f"No se pudo cargar el histórico: {resultado[1]}")
        return

    df_tickets, df_productos = resultado

    if df_tickets is None or df_tickets.empty:
        st.info(
            "Aún no hay datos en el histórico. Genera tickets en Tickets sin factura o "
            "Factura, y dale 'Guardar al histórico' en la pestaña Resumen."
        )
        return

    # ---- Filtros temporales ----
    st.markdown("### Filtros")
    col_f1, col_f2, col_f3 = st.columns(3)

    fecha_min = df_tickets["fecha_dt"].min()
    fecha_max = df_tickets["fecha_dt"].max()

    with col_f1:
        rango = st.selectbox(
            "Período",
            ["Todo el histórico", "Últimos 30 días", "Últimos 90 días", "Este año"],
            key="rango_analisis",
        )
    with col_f2:
        contacto_filter = st.selectbox(
            "Contacto",
            ["Todos"] + sorted(df_tickets["contacto"].unique().tolist()),
            key="contacto_analisis",
        )
    with col_f3:
        st.metric(
            "Período total",
            f"{(fecha_max - fecha_min).days if pd.notna(fecha_min) else 0} días",
        )

    # Aplicar filtros
    df_t = df_tickets.copy()
    df_p = df_productos.copy()

    hoy = pd.Timestamp.now()
    if rango == "Últimos 30 días":
        corte = hoy - pd.Timedelta(days=30)
        df_t = df_t[df_t["fecha_dt"] >= corte]
        df_p = df_p[df_p["fecha_dt"] >= corte]
    elif rango == "Últimos 90 días":
        corte = hoy - pd.Timedelta(days=90)
        df_t = df_t[df_t["fecha_dt"] >= corte]
        df_p = df_p[df_p["fecha_dt"] >= corte]
    elif rango == "Este año":
        df_t = df_t[df_t["fecha_dt"].dt.year == hoy.year]
        df_p = df_p[df_p["fecha_dt"].dt.year == hoy.year]

    if contacto_filter != "Todos":
        df_t = df_t[df_t["contacto"] == contacto_filter]
        df_p = df_p[df_p["contacto"] == contacto_filter]

    if df_t.empty:
        st.warning("No hay datos para los filtros seleccionados.")
        return

    # ---- KPIs globales ----
    st.divider()
    st.markdown("### Resumen del período")

    k1, k2, k3, k4 = st.columns(4)
    k1.metric("Tickets totales", len(df_t))
    k2.metric("Clientes únicos", df_t["cliente"].nunique())
    k3.metric("Ingresos", f"${df_t['total_final'].sum():,.2f}")
    k4.metric("Utilidad total", f"${df_t['utilidad'].sum():,.2f}")

    k5, k6, k7, k8 = st.columns(4)
    k5.metric("Ticket promedio", f"${df_t['total_final'].mean():,.2f}")
    k6.metric("Productos vendidos", int(df_t["num_productos"].sum()))
    k7.metric("Kg equivalentes conocidos", f"{df_p['gramos'].sum() / 1000:,.2f}")
    if not df_p.empty:
        k_piezas, k_costales = st.columns(2)
        k_piezas.metric("Piezas vendidas", f"{df_p.loc[df_p['unidad'] == 'pz', 'cantidad'].sum():,.0f}")
        k_costales.metric("Costales vendidos", f"{df_p.loc[df_p['unidad'] == 'costal', 'cantidad'].sum():,.0f}")
    margen_pct = (df_t['utilidad'].sum() / df_t['subtotal_costo'].sum() * 100) if df_t['subtotal_costo'].sum() > 0 else 0
    k8.metric("Margen sobre costo", f"{margen_pct:.1f}%")

    # ---- Ranking de clientes fieles ----
    st.divider()
    st.markdown("### 🏆 Top clientes")

    df_clientes = (
        df_t.groupby("cliente")
        .agg(
            tickets=("cliente", "count"),
            total_gastado=("total_final", "sum"),
            ticket_promedio=("total_final", "mean"),
            utilidad_generada=("utilidad", "sum"),
            ultima_visita=("fecha_dt", "max"),
            primera_visita=("fecha_dt", "min"),
        )
        .reset_index()
    )
    df_clientes["dias_sin_comprar"] = (hoy - df_clientes["ultima_visita"]).dt.days
    df_clientes = df_clientes.sort_values("total_gastado", ascending=False)

    # Score de fidelidad simple: tickets * 10 + frecuencia (tickets / dias_activo)
    df_clientes["dias_activo"] = (df_clientes["ultima_visita"] - df_clientes["primera_visita"]).dt.days.clip(lower=1)
    df_clientes["frecuencia"] = (df_clientes["tickets"] / df_clientes["dias_activo"] * 30).round(2)  # tickets por mes

    col_ranking_a, col_ranking_b = st.columns(2)
    with col_ranking_a:
        st.markdown("**Por monto gastado**")
        df_show = df_clientes.head(10)[["cliente", "tickets", "total_gastado", "ticket_promedio"]].copy()
        df_show["total_gastado"] = df_show["total_gastado"].apply(lambda x: f"${x:,.2f}")
        df_show["ticket_promedio"] = df_show["ticket_promedio"].apply(lambda x: f"${x:,.2f}")
        df_show.columns = ["Cliente", "Tickets", "Total gastado", "Promedio"]
        st.dataframe(df_show, use_container_width=True, hide_index=True)

    with col_ranking_b:
        st.markdown("**Por frecuencia (más recurrentes)**")
        df_freq = df_clientes.sort_values("tickets", ascending=False).head(10).copy()
        df_freq_show = df_freq[["cliente", "tickets", "frecuencia", "dias_sin_comprar"]].copy()
        df_freq_show["frecuencia"] = df_freq_show["frecuencia"].apply(lambda x: f"{x:.1f}/mes")
        df_freq_show["dias_sin_comprar"] = df_freq_show["dias_sin_comprar"].astype(int).astype(str) + " días"
        df_freq_show.columns = ["Cliente", "Tickets", "Frecuencia", "Última compra hace"]
        st.dataframe(df_freq_show, use_container_width=True, hide_index=True)

    # ---- Clientes que se están perdiendo ----
    st.divider()
    st.markdown("### ⚠️ Clientes en riesgo de pérdida")
    st.caption("Clientes que solían comprar pero no han vuelto en 14+ días.")

    df_riesgo = df_clientes[
        (df_clientes["dias_sin_comprar"] >= 14)
        & (df_clientes["tickets"] >= 2)
    ].sort_values("total_gastado", ascending=False).head(15)

    if df_riesgo.empty:
        st.success("Ningún cliente recurrente en riesgo. ¡Bien!")
    else:
        df_riesgo_show = df_riesgo[["cliente", "tickets", "total_gastado", "ultima_visita", "dias_sin_comprar"]].copy()
        df_riesgo_show["total_gastado"] = df_riesgo_show["total_gastado"].apply(lambda x: f"${x:,.2f}")
        df_riesgo_show["ultima_visita"] = df_riesgo_show["ultima_visita"].dt.strftime("%Y-%m-%d")
        df_riesgo_show["dias_sin_comprar"] = df_riesgo_show["dias_sin_comprar"].astype(int).astype(str) + " días"
        df_riesgo_show.columns = ["Cliente", "Tickets", "Total gastado", "Última compra", "Hace"]
        st.dataframe(df_riesgo_show, use_container_width=True, hide_index=True)

    # ---- Productos top ----
    st.divider()
    st.markdown("### 🥬 Productos más vendidos")

    if not df_p.empty:
        df_prods = (
            df_p.groupby("producto")
            .agg(
                veces_pedido=("producto", "count"),
                total_gramos=("gramos", "sum"),
                ingresos=("venta", "sum"),
            )
            .reset_index()
            .sort_values("ingresos", ascending=False)
        )
        df_prods["total_kg"] = (df_prods["total_gramos"] / 1000).round(2)
        df_prods_show = df_prods.head(15)[["producto", "veces_pedido", "total_kg", "ingresos"]].copy()
        df_prods_show["ingresos"] = df_prods_show["ingresos"].apply(lambda x: f"${x:,.2f}")
        df_prods_show.columns = ["Producto", "Veces pedido", "Kg vendidos", "Ingresos"]
        st.dataframe(df_prods_show, use_container_width=True, hide_index=True)

    # ---- Evolución de costos de productos ----
    st.divider()
    st.markdown("### 💵 Evolución de costos por producto")
    st.caption(
        "Una sola línea con el promedio de costo por kilo en el tiempo. "
        "Selecciona un producto específico para ver solo su evolución."
    )

    if df_p.empty:
        st.info("No hay datos de productos suficientes para graficar costos.")
    else:
        # Solo productos vendidos realmente por peso para el precio por kg.
        df_costos = df_p.copy()
        df_costos = df_costos[(df_costos["gramos"] > 0) & (df_costos["unidad"].isin(["g", "kg"]))].copy()
        if df_costos.empty:
            st.info("No hay ventas por peso en este período. Las piezas y costales se conservan en el histórico, pero no se mezclan con los precios por kg.")
        df_costos["costo_por_kg"] = df_costos["costo"] / (df_costos["gramos"] / 1000)
        df_costos["venta_por_kg"] = df_costos["venta"] / (df_costos["gramos"] / 1000)
        df_costos["fecha_dia"] = df_costos["fecha_dt"].dt.date

        productos_disponibles = sorted(df_costos["producto"].unique().tolist())
        producto_filtro = st.selectbox(
            "Producto",
            ["📊 Todos (promedio general)"] + productos_disponibles,
            key="producto_costo_filtro",
        )

        if producto_filtro == "📊 Todos (promedio general)":
            # DOS líneas: costo promedio y venta promedio por día
            df_general = df_costos.groupby("fecha_dia").agg(
                costo_promedio=("costo_por_kg", "mean"),
                venta_promedio=("venta_por_kg", "mean"),
            ).reset_index()
            df_general = df_general.set_index("fecha_dia").sort_index()
            df_general.columns = ["Costo por kg (nosotros)", "Precio venta por kg"]
            st.line_chart(df_general, height=400)

            # KPIs generales con costo y venta
            costo_prom = df_costos["costo_por_kg"].mean()
            venta_prom = df_costos["venta_por_kg"].mean()
            margen_gral = ((venta_prom - costo_prom) / costo_prom * 100) if costo_prom > 0 else 0

            k1, k2, k3, k4 = st.columns(4)
            k1.metric("Productos distintos", len(productos_disponibles))
            k2.metric("Costo promedio", f"${costo_prom:,.2f}/kg")
            k3.metric("Venta promedio", f"${venta_prom:,.2f}/kg")
            k4.metric("Margen promedio", f"{margen_gral:.1f}%")

        else:
            # Solo la línea del producto seleccionado: costo y venta
            df_pp = df_costos[df_costos["producto"] == producto_filtro].sort_values("fecha_dt")

            if df_pp.empty:
                st.warning("No hay datos para este producto.")
            else:
                df_grafica = df_pp.groupby("fecha_dia").agg(
                    costo_kg=("costo_por_kg", "mean"),
                    venta_kg=("venta_por_kg", "mean"),
                ).reset_index()
                df_grafica = df_grafica.set_index("fecha_dia").sort_index()
                df_grafica.columns = [
                    f"Costo {producto_filtro.title()} (nosotros)",
                    f"Precio venta {producto_filtro.title()}",
                ]
                st.line_chart(df_grafica, height=400)

                # KPIs del producto
                k1, k2, k3, k4 = st.columns(4)
                k1.metric("Veces vendido", len(df_pp))
                k2.metric("Total kg", f"{df_pp['gramos'].sum() / 1000:.2f} kg")
                margen_prom = (
                    (df_pp["venta_por_kg"].mean() - df_pp["costo_por_kg"].mean())
                    / df_pp["costo_por_kg"].mean() * 100
                ) if df_pp["costo_por_kg"].mean() > 0 else 0
                k3.metric("Margen promedio", f"{margen_prom:.1f}%")
                cambio = (
                    (df_pp.iloc[-1]["costo_por_kg"] - df_pp.iloc[0]["costo_por_kg"])
                    / df_pp.iloc[0]["costo_por_kg"] * 100
                ) if df_pp.iloc[0]["costo_por_kg"] > 0 else 0
                k4.metric("Δ costo", f"{cambio:+.1f}%")

                # Línea adicional: costo y venta promedio
                k5, k6 = st.columns(2)
                k5.metric("Costo promedio", f"${df_pp['costo_por_kg'].mean():,.2f}/kg")
                k6.metric("Venta promedio", f"${df_pp['venta_por_kg'].mean():,.2f}/kg")

                # Tabla histórica
                with st.expander("Historial detallado"):
                    df_hist = df_pp[["fecha", "cliente", "gramos", "costo", "venta", "costo_por_kg", "venta_por_kg"]].copy()
                    df_hist.columns = ["Fecha", "Cliente", "Gramos", "Costo total", "Venta total", "Costo/kg", "Venta/kg"]
                    for col in ["Costo total", "Venta total", "Costo/kg", "Venta/kg"]:
                        df_hist[col] = df_hist[col].apply(lambda x: f"${x:,.2f}")
                    st.dataframe(df_hist, use_container_width=True, hide_index=True)

    # ---- Tendencia (gráfica de línea estilo mercado) ----
    st.divider()
    st.markdown("### 📈 Tendencia")

    col_t1, col_t2 = st.columns([1, 3])
    with col_t1:
        granularidad = st.selectbox(
            "Agrupar por",
            ["Día", "Semana", "Mes"],
            index=0,
            key="granularidad_tendencia",
        )
    with col_t2:
        metricas_sel = st.multiselect(
            "Métricas a mostrar",
            ["Ingresos", "Utilidad", "Tickets"],
            default=["Ingresos", "Utilidad"],
            key="metricas_tendencia",
        )

    df_t_temp = df_t.copy()
    if granularidad == "Día":
        df_t_temp["periodo"] = df_t_temp["fecha_dt"].dt.strftime("%Y-%m-%d")
    elif granularidad == "Semana":
        df_t_temp["periodo"] = df_t_temp["fecha_dt"].dt.to_period("W").apply(
            lambda p: p.start_time.strftime("%Y-%m-%d")
        )
    else:  # Mes
        df_t_temp["periodo"] = df_t_temp["fecha_dt"].dt.to_period("M").astype(str)

    df_tendencia = df_t_temp.groupby("periodo").agg(
        tickets=("cliente", "count"),
        ingresos=("total_final", "sum"),
        utilidad=("utilidad", "sum"),
        clientes_unicos=("cliente", "nunique"),
    ).reset_index()
    df_tendencia = df_tendencia.sort_values("periodo")

    if len(df_tendencia) > 0:
        # Gráfica de línea (estilo mercado: línea horizontal con variaciones verticales)
        mapeo_metricas = {"Ingresos": "ingresos", "Utilidad": "utilidad", "Tickets": "tickets"}
        cols_graficar = [mapeo_metricas[m] for m in metricas_sel if m in mapeo_metricas]

        if cols_graficar:
            df_chart = df_tendencia.set_index("periodo")[cols_graficar]
            # Renombrar para que la leyenda salga en español capitalizado
            renombre = {v: k for k, v in mapeo_metricas.items()}
            df_chart = df_chart.rename(columns=renombre)
            st.line_chart(df_chart, height=350)
        else:
            st.info("Selecciona al menos una métrica para graficar.")

        # Tabla con los mismos datos
        df_mes_show = df_tendencia.copy()
        df_mes_show["ingresos"] = df_mes_show["ingresos"].apply(lambda x: f"${x:,.2f}")
        df_mes_show["utilidad"] = df_mes_show["utilidad"].apply(lambda x: f"${x:,.2f}")
        df_mes_show.columns = ["Período", "Tickets", "Ingresos", "Utilidad", "Clientes únicos"]
        with st.expander(f"Ver datos por {granularidad.lower()}"):
            st.dataframe(df_mes_show, use_container_width=True, hide_index=True)

    # ---- Ficha individual de cliente ----
    st.divider()
    st.markdown("### 🔍 Ficha individual de cliente")

    cliente_buscar = st.selectbox(
        "Selecciona un cliente",
        [""] + sorted(df_t["cliente"].unique().tolist()),
        key="ficha_cliente",
    )

    if cliente_buscar:
        df_c_t = df_tickets[df_tickets["cliente"] == cliente_buscar]
        df_c_p = df_productos[df_productos["cliente"] == cliente_buscar]

        fc1, fc2, fc3, fc4 = st.columns(4)
        fc1.metric("Tickets", len(df_c_t))
        fc2.metric("Total gastado", f"${df_c_t['total_final'].sum():,.2f}")
        fc3.metric("Ticket promedio", f"${df_c_t['total_final'].mean():,.2f}")
        ult = df_c_t["fecha_dt"].max()
        dias_ult = (hoy - ult).days if pd.notna(ult) else 0
        fc4.metric("Hace", f"{dias_ult} días")

        col_hist, col_top = st.columns(2)

        with col_hist:
            st.markdown("**Histórico de tickets**")
            df_c_show = df_c_t.sort_values("fecha_dt", ascending=False).head(10)[
                ["fecha", "num_productos", "total_final", "lleva_envio"]
            ].copy()
            df_c_show["total_final"] = df_c_show["total_final"].apply(lambda x: f"${x:,.2f}")
            df_c_show.columns = ["Fecha", "# Productos", "Total", "Envío"]
            st.dataframe(df_c_show, use_container_width=True, hide_index=True)

        with col_top:
            st.markdown("**Productos favoritos**")
            if not df_c_p.empty:
                df_c_top = (
                    df_c_p.groupby("producto")
                    .agg(veces=("producto", "count"), total_g=("gramos", "sum"))
                    .reset_index()
                    .sort_values("veces", ascending=False)
                    .head(10)
                )
                df_c_top["total_kg"] = (df_c_top["total_g"] / 1000).round(2)
                df_c_top_show = df_c_top[["producto", "veces", "total_kg"]].copy()
                df_c_top_show.columns = ["Producto", "Veces", "Kg total"]
                st.dataframe(df_c_top_show, use_container_width=True, hide_index=True)

    # ---- Descargar histórico completo ----
    st.divider()
    st.markdown("### 📥 Exportar histórico")
    col_exp1, col_exp2 = st.columns(2)
    with col_exp1:
        st.download_button(
            "Descargar tickets (CSV)",
            data=df_tickets.to_csv(index=False).encode("utf-8"),
            file_name="historico_tickets.csv",
            mime="text/csv",
            use_container_width=True,
        )
    with col_exp2:
        st.download_button(
            "Descargar productos (CSV)",
            data=df_productos.to_csv(index=False).encode("utf-8"),
            file_name="historico_productos.csv",
            mime="text/csv",
            use_container_width=True,
        )


with tab_analisis:
    if not catalogo_disponible:
        st.warning("Primero carga el catálogo desde el panel lateral para utilizar esta sección.")
    else:
        mostrar_analisis_clientes()


# ============================
# Tab 6: Lista de compra
# ============================
UNIDADES_COMPRA = {
    "kg": "kg", "kgs": "kg", "k": "kg", "kilo": "kg", "kilos": "kg",
    "g": "g", "gr": "g", "grs": "g", "gramo": "g", "gramos": "g",
    "l": "L", "lt": "L", "lts": "L", "litro": "L", "litros": "L",
    "ml": "ml", "mililitro": "ml", "mililitros": "ml",
    "pz": "pieza", "pza": "pieza", "pzas": "pieza", "pieza": "pieza", "piezas": "pieza",
    "costal": "costal", "costales": "costal",
    # Abreviaturas frecuentes en listas de proveedores.
    "paq": "paquete", "paqs": "paquete", "pqt": "paquete", "pqts": "paquete",
    "mjo": "manojo", "mjos": "manojo", "mjo.": "manojo",
    "ps": "pieza", "pzs": "pieza",
    **{variante: unidad for unidad, variantes in {
        "bolsa": ("bolsa", "bolsas"), "bolsita": ("bolsita", "bolsitas"),
        "domo": ("domo", "domos"), "domito": ("domito", "domitos"),
        "caja": ("caja", "cajas"), "cajita": ("cajita", "cajitas"),
        "cartón": ("carton", "cartones"), "cono": ("cono", "conos"),
        "manojo": ("manojo", "manojos"), "ramo": ("ramo", "ramos"),
        "cabeza": ("cabeza", "cabezas"), "penca": ("penca", "pencas"),
        "lata": ("lata", "latas"), "frasco": ("frasco", "frascos"),
        "paquete": ("paquete", "paquetes"), "atado": ("atado", "atados"),
        "racimo": ("racimo", "racimos"), "charola": ("charola", "charolas"),
    }.items() for variante in variantes},
}
PATRON_VINETA_COMPRA = r"^(?:(?:[*•\-]|\d+[.)](?=\s))\s*(?:\[\s*[xX]?\s*\]\s*)?|\[\s*[xX]?\s*\]\s*)"

# Reconoce cantidades al inicio, al final o en medio del nombre,
# además de anotaciones auxiliares entre paréntesis, p. ej. "Apio 2pz (2)".
_PATRON_UNIDADES_FINALES_COMPRA = "|".join(
    sorted((re.escape(unidad) for unidad in UNIDADES_COMPRA if not unidad.endswith(".")), key=len, reverse=True)
)
_PATRON_NUMERO_COMPRA = r"(?:\d+\s+\d+/\d+|\d+/\d+|\d+(?:[.,]\d+)?)"
PATRON_CANTIDAD_FINAL_COMPRA = re.compile(
    rf"^(?P<producto>.+?)\s+(?P<cantidad>{_PATRON_NUMERO_COMPRA})"
    rf"\s*(?P<unidad>{_PATRON_UNIDADES_FINALES_COMPRA})\s*\.?$",
    flags=re.I,
)
PATRON_CANTIDAD_INTERMEDIA_COMPRA = re.compile(
    rf"(?<![\w/])(?P<cantidad>{_PATRON_NUMERO_COMPRA})"
    rf"\s*(?P<unidad>{_PATRON_UNIDADES_FINALES_COMPRA})(?!\w)",
    flags=re.I,
)
PATRON_ANOTACION_PARENTESIS_COMPRA = re.compile(
    r"\s*\(\s*\d[\d.,]*(?:\s*(?:kg|kgs?|g|gr|grs|gramos?|pz|pza|pzas))?\s*\)\s*$",
    flags=re.I,
)



def nombre_producto_compra(descripcion, catalogo_keys):
    """Equivalencias confirmadas y plurales inequívocos, sin adivinar otra variedad."""
    limpio = normalizar_producto(descripcion).strip(" .,:;")
    exacto = resolver_clave_catalogo(limpio, catalogo_keys)
    if exacto:
        return exacto
    equivalente = equivalencia_catalogo(limpio, catalogo_keys)
    if equivalente:
        return equivalente
    destino = next((v for k, v in ALIASES_PRODUCTOS.items() if normalizar_producto(k) == limpio), None)
    if destino:
        resuelto = resolver_clave_catalogo(destino, catalogo_keys)
        if resuelto:
            return resuelto
        # Mantener descripción original para revisión en el catálogo activo.
        return limpio
    def singular(palabra):
        if palabra.endswith("ces"):
            return palabra[:-3] + "z"
        if palabra.endswith(("ones", "anes", "ales", "ores")):
            return palabra[:-2]
        if palabra.endswith("s") and len(palabra) > 3:
            return palabra[:-1]
        return palabra
    singularizado = " ".join(singular(p) for p in limpio.split())
    coincidencias = [k for k in catalogo_keys
        if " ".join(singular(p) for p in normalizar_producto(k).split()) == singularizado]
    # Sólo usamos un plural si identifica un único producto de la lista activa.
    return coincidencias[0] if len(coincidencias) == 1 else limpio


def parsear_linea_compra(linea, catalogo_keys=None, conservar_original=False):
    """Reconoce "5kg de apio", "Apio 5kg (5000)", "Enoki 1 paq (1)".

    Los valores entre paréntesis son referencias y no se vuelven a sumar.
    Si una cantidad va seguida de una presentación y su peso (1 mjo 300gr),
    conserva 1 manojo como cantidad y los 300 g como capacidad de la presentación.
    """
    from fractions import Fraction
    s = re.sub(PATRON_VINETA_COMPRA, "", str(linea).strip()).strip()
    s = s.translate(str.maketrans({"½": " 1/2", "¼": " 1/4", "¾": " 3/4"})).strip()
    # "5kg (5000)" significa 5 kg, NO 5000 artículos ni 5005 kg.
    # Conservar, en cambio, "Zanahoria (500 g)" cuando esa es la única medida.
    sin_anotacion = PATRON_ANOTACION_PARENTESIS_COMPRA.sub("", s)
    if (PATRON_CANTIDAD_INTERMEDIA_COMPRA.search(sin_anotacion)
            or re.match(rf"^{_PATRON_NUMERO_COMPRA}(?!\w)", sin_anotacion)
            or re.search(r"\s\d+$", sin_anotacion)):
        s = sin_anotacion
    else:
        s = re.sub(
            rf"\(\s*({_PATRON_NUMERO_COMPRA})\s*({_PATRON_UNIDADES_FINALES_COMPRA})\s*\)$",
            r"\1 \2", s, flags=re.I)
    s = re.sub(r"\$\s*[\d.,]+", "", s)
    s = re.sub(r"\b(?:lunes|martes|mi[eé]rcoles|jueves|viernes|s[aá]bado|domingo)\b", "", s, flags=re.I)
    s = re.sub(r"^una?\s+", "1 ", s, flags=re.I)
    s = re.sub(r"(?i)\bcomo huevo\b", "cono de huevo", s)
    s = re.sub(r"(?<=\d)\./(?=\d)", "/", s)
    s = re.sub(r"(?<=\d)\\(?=\d)", "/", s)
    s = "".join(c for c in s if c.isalnum() or c.isspace() or c in "/.,()-")
    s = " ".join(s.split())

    explicita = False
    m_inicio = re.match(rf"^({_PATRON_NUMERO_COMPRA})\s*(.*)$", s)
    if m_inicio:
        numero, resto = m_inicio.groups()
        palabras = resto.split(maxsplit=1)
        primera = normalizar_producto(palabras[0]).rstrip(".") if palabras else ""
        unidad = UNIDADES_COMPRA.get(primera)
        explicita = unidad is not None
        if explicita:
            resto = palabras[1] if len(palabras) > 1 else ""
        else:
            # Lista antigua: cantidad inicial sin unidad = piezas.
            unidad = "kg" if "/" in numero else "pieza"
    else:
        # Priorizar la PRIMERA cantidad con unidad. Es fundamental para
        # "Cebollín 1 mjo 300gr", donde 300gr es una anotación de capacidad.
        encontrados = list(PATRON_CANTIDAD_INTERMEDIA_COMPRA.finditer(s))
        if not encontrados:
            final = re.fullmatch(r"(.+?)\s+(\d+(?:[.,]\d+)?)", s)
            if final:
                nombre_final, cantidad_final = final.groups()
                return parsear_linea_compra(f"{cantidad_final} {nombre_final}", catalogo_keys, conservar_original)
            return None
        match = encontrados[0]
        numero = match.group("cantidad")
        unidad = UNIDADES_COMPRA[normalizar_producto(match.group("unidad"))]
        explicita = True
        antes = s[:match.start()].strip()
        despues = s[match.end():].strip()
        if not antes:
            return None
        # La cantidad de una presentación no es otra línea de pedido.
        # Si queda "300gr" y se pidieron manojos, conservar ese peso
        # como detalle, sin multiplicarlo ni mezclarlo con la cantidad.
        capacidad_posterior = re.fullmatch(
            rf"(?P<valor>{_PATRON_NUMERO_COMPRA})\s*"
            r"(?P<medida>kg|kgs|g|gr|grs|gramo|gramos|ml|l|lt|pza|pzas|pz)",
            despues, flags=re.I)
        if capacidad_posterior and unidad not in ("kg", "g", "L", "ml", "pieza"):
            medida = UNIDADES_COMPRA.get(normalizar_producto(capacidad_posterior.group("medida")),
                                          capacidad_posterior.group("medida").lower())
            unidad += f" de {capacidad_posterior.group('valor').replace(',', '.')} {medida}"
            despues = ""
        resto = (antes + " " + despues).strip()

    try:
        cantidad = float(sum(Fraction(p.replace(",", ".")) for p in numero.split()))
    except (ValueError, ZeroDivisionError, OverflowError):
        return None
    if cantidad <= 0 or not resto:
        return None
    if unidad == "g":
        cantidad, unidad = cantidad / 1000, "kg"
    elif unidad == "ml":
        cantidad, unidad = cantidad / 1000, "L"
    resto = re.sub(r"^de\s+", "", resto, flags=re.I).strip()

    # Compatibilidad con "2 bolsas de 500 g espinaca" y "2 cajas de 12 pz huevo".
    if unidad not in ("kg", "L", "pieza") and " de " not in unidad:
        capacidad = re.match(
            rf"^({_PATRON_NUMERO_COMPRA})\s*(kg|kgs|g|gr|grs|ml|l|lt|piezas?|pzas?|pz)\b\s*(?:de\s+)?(.+)$",
            resto, re.I)
        if capacidad:
            valor, medida, resto = capacidad.groups()
            medida = UNIDADES_COMPRA.get(medida.lower(), medida.lower())
            unidad += f" de {valor.replace(',', '.')} {medida}"
    sufijo = re.search(
        r"\s+en\s+(bolsas?|bolsitas?|domos?|domitos?|cajas?|cartones?|manojos?|paquetes?|charolas?)\s*$",
        resto, re.I)
    if sufijo and not explicita:
        unidad = UNIDADES_COMPRA[normalizar_producto(sufijo.group(1))]
        resto = resto[:sufijo.start()].strip()
    if not resto or not any(c.isalpha() for c in resto):
        return None
    if catalogo_keys is None:
        catalogo_keys = list(st.session_state.get("precios_dict", {}))
    nombre = nombre_producto_compra(resto, catalogo_keys)
    if unidad.split(" de ")[0] in ("bolsa", "domo", "caja", "cartón", "manojo", "paquete"):
        prefijo = normalizar_producto(unidad.split(" de ")[0]) + " "
        if normalizar_producto(nombre).startswith(prefijo):
            nombre = nombre_producto_compra(nombre[len(prefijo):], catalogo_keys)
    # El original de la lista nunca se sustituye por el nombre del catálogo.
    # El cuarto valor sólo se solicita desde Lista de compra, para no cambiar
    # el contrato de la función usado por otras integraciones.
    if conservar_original:
        return nombre, cantidad, unidad, resto.strip()
    return nombre, cantidad, unidad


def construir_lista_compra(texto, catalogo_keys, modalidad):
    """Agrupa por el nombre ORIGINAL y presentación; vincula catálogo por separado.

    El matcher es el mismo de Tickets, pero nunca renombra ni reinterpreta la
    entrada. Una relación sugerida puede corregirse desde el selector de UI.
    """
    from decimal import Decimal
    grupos, pendientes, relaciones = {}, [], {}
    cliente = "Sin cliente indicado"
    for numero, linea in enumerate(texto.splitlines(), 1):
        linea = linea.strip()
        if not linea:
            continue
        tiene_vineta = bool(re.match(PATRON_VINETA_COMPRA, linea))
        if re.fullmatch(r"\*\*[^*]+\*\*", linea):
            tiene_vineta = False
        resultado = parsear_linea_compra(linea, catalogo_keys, conservar_original=True)
        if resultado is None:
            if not tiene_vineta and (not re.search(r"\d", linea) or re.fullmatch(r"[A-ZÑ&]{3,4}\d{6}[A-Z0-9]{3}", linea.strip("* "), re.I)):
                encabezado = re.sub(r"^(?:cliente|pedido)\s*:\s*", "", linea, flags=re.I)
                cliente = encabezado.strip(" #*:_ \t") or "Sin cliente indicado"
            else:
                pendientes.append({"linea": numero, "cliente": cliente, "texto": linea})
            continue
        nombre_interpretado, cantidad, unidad, original = resultado
        nombre_original = original.strip()
        clave_nombre = normalizar_producto(nombre_original)
        if clave_nombre not in relaciones:
            # Misma búsqueda y aliases que usa el ticket. El resultado se
            # guarda aparte y no se usa para renombrar el producto original.
            # Cuando el original es una sola palabra, preferir la primera
            # palabra exacta del catálogo antes de una coincidencia aproximada.
            # Así "Cebollín" no se confunde con "Cebolla" cuando existe
            # "Cebollín fresco" en la hoja activa.
            sugerido = (equivalencia_catalogo(nombre_original, catalogo_keys)
                or resolver_clave_catalogo(nombre_interpretado, catalogo_keys))
            relaciones[clave_nombre] = sugerido if sugerido in catalogo_keys else None
        clave = (clave_nombre, unidad)
        item = grupos.setdefault(clave, {"producto": nombre_original, "nombre_original": nombre_original,
            "clave_nombre": clave_nombre, "unidad": unidad, "cantidad": Decimal(0),
            "clientes": {}, "lineas": []})
        item["cantidad"] += Decimal(str(cantidad))
        clave_cliente = normalizar_producto(cliente)
        detalle = item["clientes"].setdefault(clave_cliente,
            {"cliente": cliente, "cantidad": Decimal(0)})
        detalle["cantidad"] += Decimal(str(cantidad))
        item["lineas"].append({"cliente": cliente, "texto": linea, "linea": numero})
    items = []
    for item in grupos.values():
        item["cantidad"] = float(item["cantidad"])
        item["clientes"] = [{"cliente": c["cliente"], "cantidad": float(c["cantidad"])}
            for c in item["clientes"].values()]
        items.append(item)
    return {"version": 4, "modalidad": modalidad, "texto": texto,
            "items": items, "relaciones": relaciones, "no_parseables": pendientes}


def cantidad_compra_texto(cantidad, unidad):
    if unidad == "kg" and 0 < cantidad < 1:
        return f"{cantidad * 1000:g} g"
    plurales = {"pieza": "piezas", "costal": "costales", "bolsa": "bolsas", "bolsita": "bolsitas", "domo": "domos",
        "domito": "domitos", "caja": "cajas", "cajita": "cajitas", "cartón": "cartones", "cono": "conos",
        "manojo": "manojos", "cabeza": "cabezas", "penca": "pencas", "lata": "latas", "frasco": "frascos",
        "paquete": "paquetes", "ramo": "ramos", "atado": "atados", "racimo": "racimos", "charola": "charolas"}
    base, sep, detalle = unidad.partition(" de ")
    etiqueta = plurales.get(base, base) if cantidad != 1 else base
    return f"{cantidad:g} {etiqueta}{sep}{detalle}"


def nombre_relacionado_compra(lista, item):
    """Sólo consulta la relación seleccionada; jamás altera el nombre original."""
    return lista.get("relaciones", {}).get(item.get("clave_nombre", normalizar_producto(item["producto"])))


def filas_exportar_compra(lista):
    filas = [{"Producto original": i["producto"],
        "Producto en catálogo": nombre_relacionado_compra(lista, i) or "Sin relacionar",
        "Presentación": i["unidad"], "Cantidad solicitada": i["cantidad"],
        "Clientes": " | ".join(c["cliente"] + ": " + cantidad_compra_texto(c["cantidad"], i["unidad"])
            for c in i["clientes"])} for i in lista["items"]]
    for pendiente in lista["no_parseables"]:
        filas.append({"Producto original": pendiente["texto"], "Producto en catálogo": "Sin interpretar",
            "Presentación": "Sin interpretar", "Cantidad solicitada": "",
            "Clientes": pendiente["cliente"]})
    return filas


def texto_checklist_compra(lista):
    """Resumen sin checks ni seguimiento de compras realizadas."""
    lineas = ["LISTA DE COMPRA - " + lista["modalidad"], ""]
    for item in lista["items"]:
        lineas.append(f"{item['producto']}: " + cantidad_compra_texto(item["cantidad"], item["unidad"]))
        for cliente in item["clientes"]:
            lineas.append("  " + cliente["cliente"] + ": " + cantidad_compra_texto(cliente["cantidad"], item["unidad"]))
        lineas.append("")
    if lista["no_parseables"]:
        lineas.append("PENDIENTES DE INTERPRETAR (no incluidos en los totales)")
        for pendiente in lista["no_parseables"]:
            lineas.append(f"Línea {pendiente['linea']} - {pendiente['cliente']}: {pendiente['texto']}")
    return "\n".join(lineas).rstrip()


def productos_solo_nombres_compra(lista):
    """Respeta el nombre ORIGINAL y su ortografía, sin unidades o precios."""
    nombres = dict.fromkeys(normalizar_producto(i["producto"]) for i in lista["items"])
    originals = {normalizar_producto(i["producto"]): i["producto"] for i in reversed(lista["items"])}
    return "\n".join(originals[n] for n in nombres)


def precio_numero_compra(valor):
    """Mostrar la cifra original por unidad, sin forzar centavos innecesarios."""
    return f"{float(valor):,.2f}".rstrip("0").rstrip(".")


def tabla_precios_lista_compra(lista, precios, costos):
    """Conserva el nombre original y cobra según el producto relacionado."""
    filas, sin_precio = [], []
    visto = set()
    for item in lista["items"]:
        nombre = item["producto"]
        clave_original = item.get("clave_nombre", normalizar_producto(nombre))
        if clave_original in visto:
            continue
        visto.add(clave_original)
        clave = nombre_relacionado_compra(lista, item)
        if clave not in precios or clave not in costos:
            sin_precio.append(nombre)
            continue
        unidad = unidad_base_producto(clave, precios)
        if unidad not in ("kg", "pz", "costal"):
            sin_precio.append(nombre)
            continue
        costo = costos[clave]["costo_unitario"]
        precio = precios[clave]["precio_unitario"]
        filas.append(f"{nombre} {precio_numero_compra(costo)} < {precio_numero_compra(precio)} {unidad}")
    mitad = (len(filas) + 1) // 2
    izquierda, derecha = filas[:mitad], filas[mitad:]
    matriz = [(izquierda[i], derecha[i] if i < len(derecha) else "") for i in range(mitad)]
    return matriz, sin_precio


def tabla_para_pegar_notas(lista, precios, costos):
    """HTML copiable como tabla nativa en Notes, más texto simple de respaldo."""
    nombres = productos_solo_nombres_compra(lista)
    matriz, faltantes = tabla_precios_lista_compra(lista, precios, costos)
    estilo_tabla = 'border-collapse:collapse;width:100%;font-family:Arial,sans-serif;font-size:15px;'
    estilo_celda = 'border:1px solid #999;padding:9px 8px;vertical-align:top;'
    cuerpo = "".join(
        f'<tr><td style="{estilo_celda}">{escapar_html(izq)}</td>'
        f'<td style="{estilo_celda}">{escapar_html(der)}</td></tr>'
        for izq, der in matriz
    )
    html_tabla = f'<table id="precios-compra" style="{estilo_tabla}"><tbody>{cuerpo}</tbody></table>'
    tsv = "\n".join(f"{izq}\t{der}" for izq, der in matriz)
    # JSON escapado para no permitir que nombres del catálogo rompan el script.
    data_nombres = json.dumps(nombres, ensure_ascii=True).replace("<", "\\u003c")
    data_tabla = json.dumps(tsv, ensure_ascii=True).replace("<", "\\u003c")
    documento = r"""<!doctype html>
<html lang="es"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<style>
:root{color-scheme:light dark} body{margin:0;font-family:Arial,sans-serif;background:transparent;color:inherit}
.acciones{display:flex;flex-wrap:wrap;gap:8px;margin:0 0 10px}
button{border:0;border-radius:7px;background:#27734d;color:white;padding:11px 13px;font-weight:600;cursor:pointer;font-size:14px}
button:disabled{opacity:.45;cursor:not-allowed}
#estado{min-height:18px;font-size:12px;margin-bottom:9px}
#precios-compra{table-layout:fixed;width:100%}
#precios-compra td{overflow-wrap:anywhere;width:50%}
details{margin:10px 0;font-size:13px}
pre{white-space:pre-wrap;overflow-wrap:anywhere;font-family:Arial,sans-serif;font-size:13px}
</style></head><body>
<div class="acciones">
  <button type="button" id="copiar-nombres">Copiar solo nombres</button>
  <button type="button" id="copiar-tabla" __DISABLED__>Copiar tabla de costos y venta</button>
</div>
<div id="estado" role="status" aria-live="polite"></div>
__TABLA__
<details><summary>Ver lista de solo nombres</summary><pre id="nombres-vista">__NOMBRES_VISIBLES__</pre></details>
<script>
const nombres = __NOMBRES_JSON__;
const textoTabla = __TABLA_JSON__;
const elementoTabla = document.getElementById('precios-compra');
const estado = document.getElementById('estado');
function copiarAlternativa(esTabla) {
  if (esTabla) {
    const seleccion = window.getSelection();
    const rango = document.createRange();
    rango.selectNode(elementoTabla);
    seleccion.removeAllRanges();
    seleccion.addRange(rango);
    const resultado = document.execCommand('copy');
    seleccion.removeAllRanges();
    return resultado;
  }
  const area = document.createElement('textarea');
  area.value = nombres;
  area.style.position = 'fixed';
  area.style.top = '-10000px';
  document.body.appendChild(area);
  area.focus(); area.select();
  area.setSelectionRange(0, area.value.length);
  const resultado = document.execCommand('copy');
  area.remove();
  return resultado;
}
async function copiar(esTabla) {
  estado.textContent = '';
  try {
    if (esTabla && navigator.clipboard && navigator.clipboard.write && window.ClipboardItem) {
      await navigator.clipboard.write([new ClipboardItem({
        'text/html': new Blob([elementoTabla.outerHTML], {type:'text/html'}),
        'text/plain': new Blob([textoTabla], {type:'text/plain'})
      })]);
    } else if (!esTabla && navigator.clipboard && navigator.clipboard.writeText) {
      await navigator.clipboard.writeText(nombres);
    } else if (!copiarAlternativa(esTabla)) {
      throw new Error('No se pudo acceder al portapapeles');
    }
    estado.textContent = esTabla ? 'Tabla copiada. Pégala en Notas.' : 'Nombres copiados. Pégalos en Notas.';
  } catch (error) {
    try {
      if (copiarAlternativa(esTabla)) {
        estado.textContent = 'Copiado. Pégalo en Notas.';
        return;
      }
    } catch (_) {}
    estado.textContent = 'El navegador bloqueó la copia directa. Usa la opción de copia manual debajo.';
  }
}
document.getElementById('copiar-nombres').addEventListener('click',()=>copiar(false));
document.getElementById('copiar-tabla').addEventListener('click',()=>copiar(true));
</script></body></html>"""
    documento = (documento.replace("__TABLA__", html_tabla)
        .replace("__DISABLED__", "" if matriz else "disabled")
        .replace("__NOMBRES_VISIBLES__", escapar_html(nombres))
        .replace("__NOMBRES_JSON__", data_nombres)
        .replace("__TABLA_JSON__", data_tabla))
    return documento, nombres, tsv, faltantes, len(matriz)


def generar_paginas_compra(lista):
    """Páginas Carta para imprimir y compartir, con texto envuelto sin recortes."""
    ancho, alto, margen = 1275, 1650, 80
    tinta, verde, gris = (35, 45, 40), (36, 88, 60), (95, 105, 100)
    def fuente(tam, bold=False):
        ruta = FUENTE_BOLD if bold else FUENTE_REG
        return ImageFont.truetype(ruta, tam) if ruta else ImageFont.load_default()
    normal, negrita, pequena = fuente(23), fuente(25, True), fuente(20)
    paginas, y = [], 0
    def nueva():
        nonlocal draw, y
        imagen = Image.new("RGB", (ancho, alto), "white")
        paginas.append(imagen); draw = ImageDraw.Draw(imagen)
        draw.text((margen, 55), "LISTA DE COMPRA", font=fuente(36, True), fill=verde)
        draw.text((margen, 108), f"Lista: {lista['modalidad']}  |  {len(lista['items'])} productos/presentaciones", font=pequena, fill=gris)
        draw.line((margen, 150, ancho - margen, 150), fill=verde, width=2)
        y = 175
    draw = None
    nueva()
    def envolver_compra(valor, font, sangria=45):
        limite = ancho - 2 * margen - sangria
        lineas, linea = [], ""
        # Ajustar por caracteres también soporta nombres largos sin espacios.
        for palabra in str(valor).split():
            candidato = (linea + " " + palabra).strip()
            if draw.textlength(candidato, font=font) <= limite:
                linea = candidato
                continue
            if linea: lineas.append(linea)
            linea = ""
            for caracter in palabra:
                if linea and draw.textlength(linea + caracter, font=font) > limite:
                    lineas.append(linea); linea = ""
                linea += caracter
        if linea: lineas.append(linea)
        return lineas
    def texto(valor, font=normal, color=tinta, sangria=45):
        nonlocal y
        lineas = envolver_compra(valor, font, sangria)
        for linea in lineas:
            if y + 38 > alto - 95:
                nueva()
            draw.text((margen + sangria, y), linea, font=font, fill=color)
            y += 34
    for item in lista["items"]:
        bloques = [(item["producto"] + " | " + cantidad_compra_texto(item["cantidad"], item["unidad"]), negrita, verde)]
        vinculado = nombre_relacionado_compra(lista, item)
        if vinculado:
            bloques.append(("Catálogo: " + vinculado, pequena, gris))
        for cliente in item["clientes"]:
            bloques.append((cliente["cliente"] + ": " + cantidad_compra_texto(cliente["cantidad"], item["unidad"]), normal, tinta))
        altura_item = sum(len(envolver_compra(valor, font)) * 34 for valor, font, _ in bloques) + 12
        if y + min(altura_item, alto - 95 - 175) > alto - 95:
            nueva()
        for valor, font, color in bloques:
            texto(valor, font, color)
        y += 12
    if lista["no_parseables"]:
        texto("PENDIENTES DE INTERPRETAR (no incluidos en los totales)", negrita, (150, 65, 25), sangria=0)
        for pendiente in lista["no_parseables"]:
            texto(f"Línea {pendiente['linea']} - {pendiente['cliente']}: {pendiente['texto']}")
    for numero, imagen in enumerate(paginas, 1):
        d = ImageDraw.Draw(imagen)
        d.text((margen, alto - 60), f"Página {numero} de {len(paginas)}", font=pequena, fill=gris)
    return paginas


with tab_mayoreo:
    if not catalogo_disponible:
        st.warning("Primero carga el catálogo desde el panel lateral para utilizar esta sección.")
    else:
        st.subheader("🛒 Lista de compra")
        modalidad_compra = st.session_state["catalogo_cargado"]
        precios_compra = st.session_state["precios_dict"]
        costos_compra = st.session_state["costos_dict"]
        st.caption(f"Fuente exclusiva de costos, venta y unidades: {modalidad_compra} · hoja {CATALOGOS[modalidad_compra]['hoja']} cargada en el panel lateral.")
        st.caption("Pega pedidos por cliente. Las cantidades pueden aparecer al inicio o al final. "
            "El nombre original se conserva y se relaciona por separado con el catálogo del ticket.")
        ejemplo = """Laura
* 1 kg cebolla blanca
* 2 bolsas de espinaca
* 1 caja de huevo

Lulú
* 2 kg cebolla
* 1 kg espinaca
* 1 cartón de huevo

Macry
* Cebolla 500 g
* Cebolla 4 piezas
* Espinaca 1 bolsa"""
        with st.expander("Ver ejemplo de formato"):
            st.code(ejemplo, language="text")
            st.caption("También: Hacienda Tlalpan / - Apio 2pz (2) / - Romero limpio 5kg (5000) / "
                "- Cebollín 1 mjo 300gr (300) / - 20 kg de zanahoria (20000). "
                "Los números entre paréntesis no se suman dos veces.")
        texto_compra = st.text_area("Pega los pedidos completos aquí", height=330,
            placeholder=ejemplo, key="texto_compra")
        if st.button("🧮 Calcular lista de compra", type="primary"):
            if not texto_compra.strip():
                st.warning("Pega al menos un pedido.")
            else:
                st.session_state["lista_compra"] = construir_lista_compra(texto_compra,
                    list(precios_compra), modalidad_compra)
                st.session_state["compra_revision"] = st.session_state.get("compra_revision", 0) + 1
                st.session_state.pop("compra_exportacion", None)
        lc = st.session_state.get("lista_compra")
        if lc and (lc.get("version") != 4 or lc.get("modalidad") != st.session_state.get("catalogo_cargado")):
            st.info("Vuelve a calcular la lista para activar la relación con el catálogo y conservar los nombres originales.")
        elif lc:
            if texto_compra != lc["texto"]:
                st.info("Cambiaste el texto. Pulsa Calcular lista de compra para aplicar los cambios.")
            items = lc["items"]
            if lc["no_parseables"]:
                with st.expander(f"⚠️ {len(lc['no_parseables'])} líneas pendientes, sin incluir en los totales", expanded=True):
                    for pendiente in lc["no_parseables"]:
                        st.write(f"Línea {pendiente['linea']} · {pendiente['cliente']}: {pendiente['texto']}")
                    st.caption("Corrige las líneas en el texto y vuelve a calcular.")
            if not items:
                st.warning("No se detectaron productos con cantidades válidas.")
            else:
                revision = st.session_state.get("compra_revision", 0)
                st.metric("Productos", len({i["clave_nombre"] for i in items}))
                st.caption("Relaciona los productos con el catálogo activo usando el selector con búsqueda, "
                    "igual que en Tickets. El nombre de la lista nunca cambia. "
                    "La relación sólo se usa para consultar costo, precio y unidad.")
                por_producto = {}
                for item in items:
                    por_producto.setdefault(item["clave_nombre"], []).append(item)
                opciones_catalogo = ["(Sin relacionar)"] + sorted(
                    nombre for nombre in precios_compra
                    if nombre in costos_compra)
                for indice, (clave_original, registros) in enumerate(por_producto.items()):
                    original = registros[0]["producto"]
                    resumen = " + ".join(cantidad_compra_texto(i["cantidad"], i["unidad"]) for i in registros)
                    with st.expander(f"{original} · {resumen}", expanded=False):
                        clave_widget = f"compra_match_{revision}_{indice}"
                        if clave_widget not in st.session_state:
                            sugerido = lc["relaciones"].get(clave_original)
                            st.session_state[clave_widget] = sugerido if sugerido in opciones_catalogo else "(Sin relacionar)"
                        elegido = st.selectbox("Relacionar con producto del catálogo", opciones_catalogo,
                            key=clave_widget, help="Puedes escribir para buscar. No modifica el nombre original.")
                        vinculado = None if elegido == "(Sin relacionar)" else elegido
                        lc["relaciones"][clave_original] = vinculado
                        if vinculado:
                            p = precios_compra[vinculado]
                            c = costos_compra[vinculado]
                            st.caption(f"Costo: ${precio_numero_compra(c['costo_unitario'])}  ·  "
                                f"Venta: ${precio_numero_compra(p['precio_unitario'])}  ·  "
                                f"Unidad: {unidad_base_producto(vinculado, precios_compra)}")
                        else:
                            st.warning("Sin relación en el catálogo. Aparecerá en los nombres, "
                                "pero no en la tabla de precios hasta seleccionarlo.")
                        for item in registros:
                            st.write("**Solicitado:** " + cantidad_compra_texto(item["cantidad"], item["unidad"]))
                            st.dataframe(pd.DataFrame([{"Cliente": d["cliente"],
                                "Cantidad": cantidad_compra_texto(d["cantidad"], item["unidad"])}
                                for d in item["clientes"]]), use_container_width=True, hide_index=True)
                if st.button("🗑️ Limpiar lista de compra", key="compra_limpiar"):
                    st.session_state.pop("lista_compra", None)
                    st.session_state.pop("compra_exportacion", None)
                    st.rerun()
                st.divider()
                st.markdown("**📋 Copiar y pegar en Notas del iPhone**")
                st.caption("Primer botón: nombres originales, uno por renglón. Segundo botón: tabla de dos "
                    "columnas con costo < venta y unidad del producto vinculado, no de la cantidad pedida.")
                html_copia, nombres_copia, texto_tabla_copia, faltantes_precio, numero_filas = tabla_para_pegar_notas(
                    lc, precios_compra, costos_compra)
                components.html(html_copia, height=min(850, max(180, numero_filas * 50 + 125)), scrolling=True)
                if faltantes_precio:
                    st.warning("Sin relación o precio válido en el catálogo activo: " + ", ".join(faltantes_precio) +
                        ". Sí aparecen en la lista de nombres; no se inventaron importes.")
                with st.expander("Copia manual si Safari bloquea los botones"):
                    st.caption("Solo nombres originales:")
                    st.code(nombres_copia, language="text", wrap_lines=True)
                    st.caption("Tabla de dos columnas separadas por tabulaciones:")
                    st.code(texto_tabla_copia, language="text", wrap_lines=False)
                with st.expander("📋 Copiar lista completa con cantidades y clientes"):
                    st.code(texto_checklist_compra(lc), language="text", wrap_lines=True)
                filas = filas_exportar_compra(lc)
                for fila in filas:
                    clave = fila["Producto en catálogo"]
                    fila["Hoja de precios"] = CATALOGOS[modalidad_compra]["hoja"]
                    fila["Costo unitario"] = costos_compra[clave]["costo_unitario"] if clave in costos_compra else ""
                    fila["Precio de venta unitario"] = precios_compra[clave]["precio_unitario"] if clave in precios_compra else ""
                    fila["Unidad de tarifa"] = unidad_base_producto(clave, precios_compra) if clave in precios_compra else ""
                st.download_button("Descargar CSV", pd.DataFrame(filas).to_csv(index=False).encode("utf-8-sig"),
                    "lista_compra.csv", "text/csv", key="compra_csv")
                firma = repr((filas, lc["no_parseables"], lc["modalidad"]))
                exportacion = st.session_state.get("compra_exportacion")
                if exportacion and exportacion["firma"] != firma:
                    st.session_state.pop("compra_exportacion", None)
                    exportacion = None
                if st.button("Preparar PDF e imágenes", key="compra_preparar"):
                    paginas = generar_paginas_compra(lc)
                    pdf, imagenes_zip = io.BytesIO(), io.BytesIO()
                    paginas[0].save(pdf, format="PDF", resolution=150, save_all=True, append_images=paginas[1:])
                    pngs = []
                    with zipfile.ZipFile(imagenes_zip, "w", zipfile.ZIP_DEFLATED) as archivo:
                        for i, pagina in enumerate(paginas, 1):
                            buf = io.BytesIO()
                            pagina.save(buf, format="PNG")
                            pngs.append(buf.getvalue())
                            archivo.writestr(f"lista_compra_{i}.png", buf.getvalue())
                    exportacion = {"firma": firma, "pdf": pdf.getvalue(), "pngs": pngs, "zip": imagenes_zip.getvalue()}
                    st.session_state["compra_exportacion"] = exportacion
                if exportacion:
                    d1, d2 = st.columns(2)
                    d1.download_button("PDF para imprimir", exportacion["pdf"], "lista_compra.pdf",
                        "application/pdf", key="compra_pdf")
                    if len(exportacion["pngs"]) == 1:
                        d2.download_button("Imagen para WhatsApp", exportacion["pngs"][0],
                            "lista_compra.png", "image/png", key="compra_png")
                    else:
                        d2.download_button("Imágenes para WhatsApp (ZIP)", exportacion["zip"],
                            "lista_compra_imagenes.zip", "application/zip", key="compra_zip")
                    st.caption("PDF en tamaño Carta. Incluye los nombres originales y el desglose por cliente.")


# ============================
# Tab 7: Catálogo (genera PNG / PDF para enviar a clientes)
# ============================

# Frases organizadas por categoría
FRASES_CATALOGO = {
    "🌿 Calidad / Frescura": [
        "Del mercado a tu puerta, fresco como debe ser.",
        "Seleccionado a mano. Entregado el mismo día.",
        "Lo bueno del mercado, sin las filas.",
    ],
    "🛵 Servicio / Comodidad": [
        "Tu mercado, sin filas ni estacionamiento.",
        "Pide hoy. Recibe mañana. Disfruta toda la semana.",
        "Frutas y verduras frescas en la comodidad de tu casa.",
    ],
    "💛 Personal / Cercana": [
        "Te llevamos lo mejor del mercado cada sábado.",
        "Como ir al mercado, pero sin moverte de tu casa.",
        "Cosechado el viernes, en tu mesa el sábado.",
    ],
    "🥗 Saludable / Aspiracional": [
        "Comer fresco es comer bien.",
        "Lo natural sabe mejor.",
        "Salud que se nota desde el primer bocado.",
    ],
    "⚡ Con personalidad": [
        "No vendemos verdura. Llevamos mercado a tu casa.",
        "Hacemos las filas por ti.",
        "Madrugamos para que tú no tengas que hacerlo.",
    ],
}


def emoji_para_producto(nombre):
    """Asigna un emoji solo si existe uno que corresponda fielmente al producto.
    Si no hay emoji correcto, devuelve cadena vacía (sin emoji)."""
    n = nombre.lower()
    # Solo emojis verificados que coinciden con el producto.
    # Si no hay uno correcto, prefiero no poner nada.
    mapa = {
        # Frutas con emoji exacto
        ("manzana",): "🍎",
        ("plátano", "platano"): "🍌",
        ("uva",): "🍇",
        ("naranja",): "🍊",
        ("mandarina",): "🍊",
        ("limón", "limon"): "🍋",
        ("piña", "pina"): "🍍",
        ("mango",): "🥭",
        ("pera",): "🍐",
        ("durazno",): "🍑",
        ("fresa",): "🍓",
        ("sandía", "sandia"): "🍉",
        ("melón", "melon"): "🍈",
        ("cereza", "cherry"): "🍒",
        ("kiwi",): "🥝",
        ("aguacate",): "🥑",
        ("coco",): "🥥",
        ("mora azul", "blueberry", "blueberries"): "🫐",
        # Verduras con emoji exacto
        ("jitomate", "tomate"): "🍅",
        ("zanahoria",): "🥕",
        ("papa", "patata"): "🥔",
        ("camote", "batata"): "🍠",
        ("brócoli", "brocoli"): "🥦",
        ("lechuga",): "🥬",
        ("espinaca",): "🥬",
        ("cebolla",): "🧅",
        ("ajo",): "🧄",
        ("pepino",): "🥒",
        ("elote", "maíz", "maiz"): "🌽",
        ("chile",): "🌶️",
        ("jalapeño", "jalapeno"): "🌶️",
        # Otros con emoji exacto
        ("huevo",): "🥚",
        ("queso",): "🧀",
        ("leche",): "🥛",
        ("pan",): "🍞",
        ("miel",): "🍯",
    }
    for claves, emoji in mapa.items():
        for k in claves:
            if k in n:
                return emoji
    return ""  # Sin emoji si no hay uno fiel al producto


def detectar_unidad_producto(nombre):
    """Detecta si un producto se vende por kg o por unidad fija (pieza/bolsa/litro/etc).
    Devuelve la etiqueta de unidad que debe mostrarse en el catálogo y un flag
    indicando si admite fracciones (1/4, 1/2, 1).

    Returns:
        (etiqueta_unidad, admite_fracciones)
    """
    n = normalizar_categoria_nombre(nombre)
    if es_garrafon_catalogo(nombre):
        capacidad = re.search(r"(\d+(?:[.,]\d+)?)\s*(?:litros?|lts?|l)\b", n)
        return ((f"{capacidad.group(1)} L" if capacidad else "Garrafón"), False)
    if re.search(r"\barandanos?\b", n):
        return ("Kg", True)

    # 1. Aceites siempre por Lt (aunque no diga "lt" en el nombre)
    if "aceite" in n:
        return ("Lt", False)

    # 2. Berries pequeños se venden por canastilla de 170g
    if any(re.search(rf"\b{k}\b", n) for k in [
        "frambuesa", "frambuesas", "zarzamora", "zarzamoras",
        "blueberry", "blueberries", "blue berry", "blue berries",
        "mora azul", "moras azules"
    ]):
        return ("170g", False)

    # 3. Litros / mililitros explícitos
    if any(re.search(rf"\b{k}\b", n) for k in ["lt", "litro", "litros", "ml"]):
        return ("Lt", False)
    if re.search(r"\d+\s*(lt|ml|litro|litros)", n):
        return ("Lt", False)

    # 4. Productos en bolsa (la bolsa es unidad fija)
    if "bolsa" in n or "bolsit" in n:
        return ("Bolsa", False)

    # 5. Productos en lata / frasco
    if any(re.search(rf"\b{k}\b", n) for k in ["lata", "latas", "frasco", "frascos"]):
        return ("Pieza", False)

    # 6. Domo (otros berries / fresas en canastilla)
    if any(re.search(rf"\b{k}\b", n) for k in ["domo", "domos", "domito", "domitos"]):
        return ("Domo", False)

    # 7. Productos que claramente son por pieza
    if any(re.search(rf"\b{k}\b", n) for k in ["pieza", "piezas", "pz", "pza", "pzas",
                                                 "unidad", "unidades"]):
        return ("Pieza", False)

    # Default: kg con fracciones permitidas
    return ("Kg", True)


def unidad_default_producto(nombre):
    """La unidad declarada en Sheets manda, incluso si el nombre dice 'bolsa'."""
    base = unidad_base_producto(nombre, st.session_state.get("precios_dict", {}))
    if base == "pz":
        return "1 pz"
    if base == "costal":
        return "1 costal"
    return "1/2 kg" if "fresa" in nombre.lower() else "1 kg"


CATEGORIAS_CATALOGO = [
    "FRUTAS", "VERDURAS", "CHILES", "HIERBAS Y AROMÁTICOS",
    "LÁCTEOS Y HUEVO", "CARNES Y EMBUTIDOS", "PESCADOS Y MARISCOS",
    "GRANOS, LEGUMBRES Y SEMILLAS", "ABARROTES Y REPOSTERÍA", "ESPECIAS Y CONDIMENTOS",
    "PAN Y TORTILLAS", "BEBIDAS",
]


# Rubros confirmados por el usuario; prevalecen sobre reglas por ingredientes.
CATEGORIAS_CONFIRMADAS = {
    "aderezo cesar": "ABARROTES Y REPOSTERÍA",
    "pepinillos": "VERDURAS",
    "alcachofa": "VERDURAS",
    "germen de alfalfa": "VERDURAS",
    "germen de soya": "VERDURAS",
    "plato verduras": "VERDURAS",
    "cebollin": "HIERBAS Y AROMÁTICOS",
    "hinojo": "HIERBAS Y AROMÁTICOS",
    "lima": "FRUTAS",
    "lychee": "FRUTAS",
    "canela importada": "ESPECIAS Y CONDIMENTOS",
    "canela natural polvo": "ESPECIAS Y CONDIMENTOS",
    "canela sintetica polvo": "ESPECIAS Y CONDIMENTOS",
    "paprika": "ESPECIAS Y CONDIMENTOS",
    "pimienta blanca molido": "ESPECIAS Y CONDIMENTOS",
    "pimienta negra": "ESPECIAS Y CONDIMENTOS",
    "bicarbonato de sodio": "ABARROTES Y REPOSTERÍA",
    "cocoa": "ABARROTES Y REPOSTERÍA",
    "grenetina": "ABARROTES Y REPOSTERÍA",
    "tajin a granel": "ABARROTES Y REPOSTERÍA",
    "maizena": "ABARROTES Y REPOSTERÍA",
    "panko": "ABARROTES Y REPOSTERÍA",
    "piloncillo": "ABARROTES Y REPOSTERÍA",
    "alpiste": "GRANOS, LEGUMBRES Y SEMILLAS",
    "quinoa": "GRANOS, LEGUMBRES Y SEMILLAS",
    "alegrias": "ABARROTES Y REPOSTERÍA",
    "tortillinas": "PAN Y TORTILLAS",
    "bimbo blanco grande": "PAN Y TORTILLAS",
    "japones enchilado": "GRANOS, LEGUMBRES Y SEMILLAS",
    "fruta mixta": "GRANOS, LEGUMBRES Y SEMILLAS",
    "canela natural en polvo": "ESPECIAS Y CONDIMENTOS",
    "canela sintetica en polvo": "ESPECIAS Y CONDIMENTOS",
    "pimienta blanca molida": "ESPECIAS Y CONDIMENTOS",
    "pimienta blanca molida en polvo": "ESPECIAS Y CONDIMENTOS",
    "cacahuate japones enchilado": "GRANOS, LEGUMBRES Y SEMILLAS",
    "fruta deshidratada": "GRANOS, LEGUMBRES Y SEMILLAS",
    "plato de verduras": "VERDURAS"
}

def normalizar_categoria_nombre(nombre):
    import unicodedata
    return " ".join("".join(c for c in unicodedata.normalize("NFD", str(nombre).lower())
                            if unicodedata.category(c) != "Mn").split())



def producto_visible_catalogo(nombre):
    """Exclusiones de venta solicitadas, aplicadas solo al catálogo público."""
    n = normalizar_categoria_nombre(nombre)
    if re.search(r"\b(pesaje|bonswiss|pepperoni|peperoni|pepperonni|nupec|mascotas?|servicios?)\b", n):
        return False
    if re.search(r"\b(envio|entrega a domicilio|flete)\b", n):
        return False
    if re.search(r"\b(camaron|camarones)\b", n) and re.search(r"\b(polvo|pulpa)\b", n):
        return False
    if n == "pulpa":
        return False
    return True


def nombre_visible_catalogo(nombre, mostrar_precios=True):
    n = normalizar_categoria_nombre(nombre)
    cambios = {
        "pepinillo": "Pepinillo Persa", "pepinillos": "Pepinillo Persa",
        "canela importada": "Canela Ceylán Completa",
        "jalapeno": "Chile Jalapeño", "jalapenos": "Chile Jalapeño",
        "chile jalapeno": "Chile Jalapeño",
        "churro": "Churros de Amaranto", "churros": "Churros de Amaranto",
        "churrito": "Churros de Amaranto", "churritos": "Churros de Amaranto",
    }
    cambios.update({
        "ajonjoli garap": "Ajonjolí Garapiñado",
        "ajonjoli garap.": "Ajonjolí Garapiñado",
        "germen de alfalfa con amaranto san francisco": "Germen de Alfalfa",
    })
    visible = cambios.get(n, nombre)
    if re.fullmatch(r"almendras?\s+(?:c\s*/?\s*|con\s+)choc(?:olate)?\.?", n):
        visible = "Almendra con Chocolate"
    if re.fullmatch(r"(?:arandando|arandanos?)\s+(?:c\s*/?\s*|con\s+)choc(?:olate)?\.?", n):
        visible = "Arándano con Chocolate"
    if not mostrar_precios and categorizar_producto(visible)[0] == "LÁCTEOS Y HUEVO":
        # Solo el nombre comercial del catálogo sin precios pierde la marca.
        philadelphia = r"(?:philadelphia|philadelfia|filadelfia)"
        if re.fullmatch(philadelphia, normalizar_categoria_nombre(visible)):
            visible = "Queso Crema"
        else:
            visible = re.sub(r"\bqueso\s+" + philadelphia + r"\b", "Queso Crema", visible, flags=re.I)
        marcas = [r"noche\s*buena", r"kraft", philadelphia, r"(?:los\s+)?volcanes",
                  r"(?:la\s+)?gloria", r"lala", r"alpura", r"danone", r"yoplait",
                  r"nestl[eé]", r"santa\s+clara", r"san\s+marcos", r"lactel",
                  r"liconsa", r"nutri(?:leche)?", r"sello\s+rojo", r"caperucita",
                  r"fud", r"esmeralda", r"chen", r"san\s+juan", r"bachoco",
                  r"el\s+calvario"]
        visible = re.sub(r"\b(?:" + "|".join(marcas) + r")\b", "", visible, flags=re.I)
        visible = re.sub(r"\s+", " ", visible).strip(" -/,.")
    return visible


def opciones_unidad_catalogo(nombre):
    """Sólo ofrece presentaciones que corresponden al precio de Google Sheets."""
    base = unidad_base_producto(nombre, st.session_state.get("precios_dict", {}))
    if base == "pz":
        return ["1 pz"]
    if base == "costal":
        return ["1 costal"]
    return ["1/4 kg", "1/2 kg", "1 kg"]


def precio_unidad_catalogo(precio_kg, unidad):
    """Una pieza usa el precio completo de la hoja; sólo se fraccionan los kg."""
    from decimal import Decimal, ROUND_HALF_UP
    factor = {"1/4 kg": "0.25", "1/2 kg": "0.5"}.get(unidad, "1")
    return float((Decimal(str(precio_kg)) * Decimal(factor)).quantize(
        Decimal("0.01"), rounding=ROUND_HALF_UP))


def unidad_corregida_catalogo(nombre, unidad):
    """Evita publicar un precio por kilo como si fuera una pieza/costal."""
    base = unidad_base_producto(nombre, st.session_state.get("precios_dict", {}))
    permitidas = opciones_unidad_catalogo(nombre)
    if unidad in permitidas:
        return unidad
    if base == "kg":
        return unidad_default_producto(nombre)
    return "1 pz" if base == "pz" else "1 costal"


def es_garrafon_catalogo(nombre):
    n = normalizar_categoria_nombre(nombre)
    return bool(re.search(r"\bgarrafon(?:es)?\b", n) or
                (re.search(r"\b(agua|epura|e pura)\b", n) and
                 re.search(r"\b(?:19|20)\s*(?:l|lt|lts|litros?)\b", n)))


def categorizar_producto(nombre):
    """Clasifica un producto en una categoría visible.
    Devuelve (categoria, orden_categoria) donde orden_categoria sirve para mostrar primero
    las categorías más importantes."""
    n = normalizar_categoria_nombre(nombre_visible_catalogo(nombre))
    if not producto_visible_catalogo(nombre):
        return None, 99
    def rubro(c):
        return c, CATEGORIAS_CATALOGO.index(c) + 1
    # Preparación y presentación prevalecen sobre el ingrediente principal.
    if re.search(r"\b(consome|caldo)\b", n) or (
            re.search(r"\b(polvo|molido|molida)\b", n) and
            re.search(r"\b(ajo|ajos|cebolla|cebollas|curcuma|jengibre|jenjibre|chile|chiles|pimienta|canela)\b", n)):
        return rubro("ESPECIAS Y CONDIMENTOS")
    if re.search(r"\bcoco\b", n) and re.search(r"\brallado\b", n):
        return rubro("ABARROTES Y REPOSTERÍA")
    if re.search(r"\bcerezas?\b", n) and re.search(r"\b(frasco|almibar|conserva)\b", n):
        return rubro("ABARROTES Y REPOSTERÍA")
    if re.search(r"\b(cana|hinojo)\b", n):
        return rubro("HIERBAS Y AROMÁTICOS")
    if re.search(r"\b(arandanos?|pasas?|datiles?|datil|frutos secos|frutas? deshidratad[ao]s?)\b", n):
        return rubro("GRANOS, LEGUMBRES Y SEMILLAS")
    if re.search(r"\b(nueces|nuez|almendras?|cacahuates?|pistaches?|avellanas?|fruta mixta|japones enchilado)\b", n) and not re.search(r"\b(crema|leche|aceite|harina)\b", n):
        return rubro("GRANOS, LEGUMBRES Y SEMILLAS")
    if re.search(r"\b(churros?|churritos?)\b", n):
        return rubro("ABARROTES Y REPOSTERÍA")
    if re.search(r"\bpepinillos?(?: persas?)?\b", n):
        return rubro("VERDURAS")
    if "canela ceylan" in n:
        return rubro("ESPECIAS Y CONDIMENTOS")
    if re.search(r"\baguacates?\b", n) and not re.search(r"\b(aceite|aderezo)\b", n):
        return rubro("FRUTAS")
    if n in CATEGORIAS_CONFIRMADAS:
        cat = CATEGORIAS_CONFIRMADAS[n]
        return cat, CATEGORIAS_CATALOGO.index(cat) + 1
    # Reutilizar equivalencias ya confirmadas del catálogo, solo coincidencia exacta.
    alias = {normalizar_categoria_nombre(k): normalizar_categoria_nombre(v)
             for k, v in ALIASES_PRODUCTOS.items()}
    n = alias.get(n, n)
    def contiene(palabras):
        return any(re.search(r"\b" + re.escape(k) + r"\b", n) for k in palabras)
    def categoria(valor):
        return valor, CATEGORIAS_CATALOGO.index(valor) + 1
    # El tipo de producto prevalece sobre sabores o ingredientes en el nombre.
    # Rubro confirmado: churros y churritos son botana salada.
    if contiene(["churro", "churros", "churrito", "churritos"]):
        return categoria("GRANOS, LEGUMBRES Y SEMILLAS")
    if contiene(["agua", "refresco", "refrescos", "jugo", "jugos", "bebida", "bebidas", "epura", "e pura"]):
        return categoria("BEBIDAS")
    if contiene(["papas fritas", "miel", "pan", "azucar", "tortilla", "tortillas", "crema de cacahuate", "crema de almendra", "crema de coco", "granola", "avena", "cereal", "cereales", "maiz palomero",
                 "palomitas", "mermelada", "conserva", "conservas", "salsa", "salsas", "aceite",
                 "vinagre", "harina", "galleta", "galletas", "pasta", "arroz", "chocolate", "cafe"]):
        return categoria("ABARROTES Y REPOSTERÍA")
    if contiene(["leche de almendra", "leche de coco", "leche de avena", "bebida vegetal"]):
        return categoria("BEBIDAS")
    if contiene(["queso", "quesos", "leche", "yogur", "yogurt", "yoghurt", "crema", "huevo", "huevos"]):
        return categoria("LÁCTEOS Y HUEVO")
    if contiene(["pollo", "pavo", "pechuga", "res", "cerdo", "jamon", "salchicha", "salchichas",
                 "chorizo", "tocino", "longaniza", "salami", "pepperoni", "peperoni", "carne", "carnes"]):
        return categoria("CARNES Y EMBUTIDOS")
    if contiene(["pescado", "salmon", "atun", "tilapia", "mojarra", "camaron", "camarones", "marisco", "mariscos"]):
        return categoria("PESCADOS Y MARISCOS")
    if contiene(["jitomate", "tomate", "tomatillo", "ejote", "ejotes", "chicharo", "chicharos"]):
        return categoria("VERDURAS")
    if contiene(["platano manzano", "cana"]):
        return categoria("FRUTAS")
    if contiene(["hierba de olor", "hierbas de olor", "hierbas finas"]):
        return categoria("HIERBAS Y AROMÁTICOS")
    if n == "manzano":
        return None, 99  # Puede referirse a chile o plátano: confirmar.

    # 1. Hierbas y aromáticos (específicas)
    if any(re.search(rf"\b{k}\b", n) for k in [
        "cilantro", "perejil", "hierbabuena", "yerbabuena", "epazote",
        "menta", "romero", "tomillo", "laurel", "orégano", "oregano",
        "albahaca", "ruda", "borraja", "jamaica", "hierba santa"
    ]):
        return ("HIERBAS Y AROMÁTICOS", 4)

    # 2. Chiles (la palabra "chile" o variedad específica)
    if re.search(r"\bchile\b", n) or any(re.search(rf"\b{k}\b", n) for k in [
        "jalapeño", "jalapeno", "serrano", "habanero",
        "poblano", "guajillo", "ancho", "pasilla",
        "morita", "chipotle", "árbol", "arbol",
        "cascabel", "manzano",
    ]):
        return ("CHILES", 3)

    # 3. Frutas (palabras completas para evitar falsos positivos)
    frutas = ["manzana", "manzanas", "plátano", "platano", "plátanos", "platanos",
              "uva", "uvas", "naranja", "naranjas", "mandarina", "mandarinas",
              "limón", "limon", "limones", "limón sin semilla",
              "piña", "pina", "piñas", "pinas", "mango", "mangos",
              "pera", "peras", "durazno", "duraznos", "fresa", "fresas",
              "sandía", "sandia", "melón", "melon", "melones",
              "cereza", "cerezas", "cherry", "kiwi", "kiwis", "coco", "cocos",
              "mora", "moras", "blueberry", "blueberries", "zarzamora", "zarzamoras",
              "frambuesa", "frambuesas", "papaya", "papayas", "guayaba", "guayabas",
              "granada", "granadas", "mamey", "chicozapote", "chicopazote", "zapote",
              "tuna", "tunas", "xoconostle", "tejocote", "tejocotes",
              "ciruela", "ciruelas", "membrillo", "níspero", "nispero",
              "carambola", "maracuyá", "maracuya", "lichi", "lichis",
              "rambután", "rambutan", "pitahaya", "tamarindo", "tamarindos",
              "higo", "higos", "datil", "dátil", "dátiles", "datiles",
              "arándano", "arandano", "arándanos", "arandanos",
              "toronja", "toronjas", "pomelo", "pomelos"]
    if any(re.search(rf"\b{k}\b", n) for k in frutas):
        return ("FRUTAS", 1)

    # 4. Lácteos y huevo
    if any(re.search(rf"\b{k}\b", n) for k in [
        "queso", "quesos", "leche", "crema", "yogurt",
        "mantequilla", "huevo", "huevos"
    ]):
        return ("LÁCTEOS Y HUEVO", 5)

    # 5. Legumbres y semillas
    if any(re.search(rf"\b{k}\b", n) for k in [
        "frijol", "frijoles", "lenteja", "lentejas", "garbanzo", "garbanzos",
        "haba", "habas", "alubia", "alubias", "alverjón", "alverjon",
        "ejote", "ejotes", "chícharo", "chicharo", "chícharos", "chicharos",
        "cacahuate", "cacahuates", "nuez", "nueces", "almendra", "almendras",
        "pistache", "pistaches", "semilla", "semillas", "pepita", "pepitas",
        "ajonjolí", "ajonjoli", "chía", "chia", "linaza", "amaranto"
    ]):
        return ("GRANOS, LEGUMBRES Y SEMILLAS", 6)

    # 6. Abarrotes (productos específicos, no por substring)
    if any(re.search(rf"\b{k}\b", n) for k in [
        "miel", "tortilla", "tortillas", "pan", "salsa", "salsas",
        "aceite", "vinagre", "azúcar", "azucar", "café", "cafe",
        "chocolate", "harina", "arroz", "pasta"
    ]):
        return ("ABARROTES Y REPOSTERÍA", 7)

    # 7. Verduras (cualquier vegetal restante)
    verduras = ["jitomate", "jitomates", "tomate", "tomates", "tomatillo", "tomatillos",
                "aguacate", "aguacates", "elote", "elotes",
                "zanahoria", "zanahorias", "papa", "papas", "patata", "patatas",
                "camote", "camotes", "batata", "brócoli", "brocoli",
                "lechuga", "lechugas", "espinaca", "espinacas", "acelga", "acelgas",
                "cebolla", "cebollas", "ajo", "ajos", "pepino", "pepinos",
                "calabaza", "calabazas", "calabacita", "calabacitas",
                "calabacín", "calabacin", "chayote", "chayotes",
                "betabel", "betabeles", "remolacha", "rábano", "rabano", "rábanos", "rabanos",
                "nabo", "nabos", "nopal", "nopales",
                "hongo", "hongos", "champiñón", "champinon", "champiñones", "champinones",
                "seta", "setas", "portobello", "apio",
                "espárrago", "esparrago", "espárragos", "esparragos",
                "coliflor", "col", "repollo", "kale", "berro", "berros",
                "arúgula", "arugula", "pimiento", "pimientos", "morrón", "morron",
                "puerro", "poro", "berenjena", "berenjenas", "okra",
                "germinado", "germinados", "jengibre", "jenjibre",
                "cúrcuma", "curcuma", "yuca", "jícama", "jicama",
                "verdolaga", "verdolagas", "huauzontle", "huauzontles",
                "quelite", "quelites", "romerito", "romeritos",
                "flor de calabaza", "huitlacoche", "cuitlacoche", "maíz", "maiz","enoki"]
    if any(re.search(rf"\b{k}\b", n) for k in verduras):
        return ("VERDURAS", 2)

    return (None, 99)  # Pedir categoría; nunca publicar una sección genérica.


def generar_catalogo_imagen(productos, contacto_nombre, contacto_tel, dia_entrega, frase, ancho=900, mostrar_precios=True, dos_columnas=None, tarifa_envio=COSTO_ENVIO, es_negocios=False):
    """Genera el catálogo en una o más páginas con diseño elegante por categorías.
    Compacta automáticamente: 1 columna si hay pocos productos, 2 columnas si hay muchos."""

    # Paleta elegante
    BG = (252, 250, 245)              # crema muy suave
    NEGRO = (35, 35, 35)
    GRIS_OSCURO = (90, 90, 90)
    GRIS_CLARO = (180, 180, 180)
    VERDE_PROFUNDO = (40, 70, 45)     # verde elegante
    VERDE_HOJA = (110, 150, 90)
    DORADO = (175, 130, 60)           # acento dorado/marrón cálido
    BLANCO = (255, 255, 255)

    def font(size, bold=False, italic=False):
        candidatos_bold = [
            "/usr/share/fonts/truetype/dejavu/DejaVuSerif-Bold.ttf",
            "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
            "/Library/Fonts/Georgia Bold.ttf",
            "C:/Windows/Fonts/georgiab.ttf",
        ]
        candidatos_italic = [
            "/usr/share/fonts/truetype/dejavu/DejaVuSerif-Italic.ttf",
            "/usr/share/fonts/truetype/dejavu/DejaVuSans-Oblique.ttf",
        ]
        candidatos_reg = [
            "/usr/share/fonts/truetype/dejavu/DejaVuSerif.ttf",
            "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
            "/Library/Fonts/Georgia.ttf",
            "C:/Windows/Fonts/georgia.ttf",
        ]
        if italic:
            candidatos = candidatos_italic + candidatos_reg
        elif bold:
            candidatos = candidatos_bold
        else:
            candidatos = candidatos_reg
        for c in candidatos:
            try:
                return ImageFont.truetype(c, size)
            except (OSError, IOError):
                continue
        return ImageFont.load_default()

    f_titulo = font(54, italic=True)       # "Servicio de entrega"
    f_subtitulo = font(22, bold=True)      # "FRUTAS Y VERDURAS A DOMICILIO"
    f_categoria = font(16, bold=True)      # Separadores de sección
    f_producto = font(15)                  # Nombre del producto
    f_precio = font(15, bold=True)         # Precio
    f_frase = font(13, bold=True)          # Frase pegadora
    f_envio_big = font(18, bold=True)      # "ENTREGA DÍAS / SÁBADOS"
    f_envio_circ = font(20, bold=True)     # "$35 envío" del círculo
    f_contacto = font(17, italic=True)     # Contacto al final
    f_buscar = font(13, bold=True)         # Mensaje "si tu producto no está"
    f_footer = font(11)                    # Footer chiquito

    # Las categorías confirmadas por el usuario prevalecen sobre las reglas.
    productos_con_cat = []
    lacteos_vistos = set()
    for prod in productos:
        if not producto_visible_catalogo(prod["nombre"]):
            continue
        prod = dict(prod)
        cat = categorizar_producto(prod["nombre"])[0] or prod.get("categoria")
        clave_catalogo = prod.get("clave_catalogo", prod["nombre"])
        prod["unidad"] = unidad_corregida_catalogo(clave_catalogo, prod["unidad"])
        precio_origen = st.session_state.get("precios_dict", {}).get(clave_catalogo)
        if precio_origen:
            # Recalcular con la tarifa real para no mostrar precios viejos/incorrectos
            # cuando el producto cambió de kg a pieza o costal.
            prod["precio"] = precio_unidad_catalogo(precio_origen["precio_unitario"], prod["unidad"])
        prod["nombre"] = nombre_visible_catalogo(prod["nombre"], mostrar_precios=mostrar_precios)
        if cat not in CATEGORIAS_CATALOGO:
            raise ValueError("Confirma la categoría de: " + prod["nombre"])
        if not mostrar_precios and cat == "LÁCTEOS Y HUEVO":
            clave = normalizar_categoria_nombre(prod["nombre"])
            if clave in lacteos_vistos:
                continue
            lacteos_vistos.add(clave)
        productos_con_cat.append((CATEGORIAS_CATALOGO.index(cat), cat, prod["nombre"], prod))
    productos_con_cat.sort(key=lambda x: (x[0], x[2].lower()))

    # Agrupar por categoría preservando orden
    categorias_orden = []
    productos_por_cat = {}
    for orden, cat, nombre, prod in productos_con_cat:
        if cat not in productos_por_cat:
            productos_por_cat[cat] = []
            categorias_orden.append(cat)
        productos_por_cat[cat].append(prod)

    # Decidir columnas: 1 si pocos productos, 2 si muchos
    total = len(productos_con_cat)
    usar_2_columnas = total > 22 if dos_columnas is None else dos_columnas

    # Alturas de elementos
    pad_lateral = 60
    header_h = 200
    espacio_top_lista = 30
    alto_fila = 28 if usar_2_columnas else 32
    alto_separador_cat = 50
    bloque_envio_h = 600 if es_negocios else 240
    footer_h = 60

    # Calcular cuántos productos caben por página
    if usar_2_columnas:
        alto_disponible = 1100  # altura útil de zona productos
        filas_disponibles = alto_disponible // alto_fila
        # Estimación: distribuir categorías en 2 columnas
        prods_por_pagina = filas_disponibles * 2 - 8  # margen para separadores
    else:
        alto_disponible = 1100
        filas_disponibles = alto_disponible // alto_fila
        prods_por_pagina = filas_disponibles - 5

    # Una sola imagen larga: meter todos los productos en una sola "página"
    items_unica_pagina = []
    for cat in categorias_orden:
        items_unica_pagina.append(("cat", cat))
        for p in productos_por_cat[cat]:
            items_unica_pagina.append(("prod", p))

    paginas = [items_unica_pagina] if items_unica_pagina else [[]]

    imagenes = []
    DIAS_MAYUS = dia_entrega.upper()

    for idx_pag, items_pagina in enumerate(paginas):
        # Calcular altura: como es UNA sola imagen larga, el alto depende del contenido total
        es_ultima = True  # siempre es última: solo hay una
        h_productos = sum(
            alto_separador_cat if t == "cat" else alto_fila
            for t, _ in items_pagina
        )
        alto = header_h + espacio_top_lista + h_productos + 60 + bloque_envio_h + footer_h
        if alto < 1200:
            alto = 1200

        img = Image.new("RGB", (ancho, alto), BG)
        draw = ImageDraw.Draw(img)

        # ---- HEADER ELEGANTE ----
        # Título "Servicio de entrega" en cursiva grande
        titulo = "Servicio de entrega"
        bbox = draw.textbbox((0, 0), titulo, font=f_titulo)
        tw = bbox[2] - bbox[0]
        draw.text(((ancho - tw) // 2, 50), titulo, fill=NEGRO, font=f_titulo)

        # Subtítulo en versalitas
        subtitulo = "FRUTAS Y VERDURAS A DOMICILIO"
        bbox = draw.textbbox((0, 0), subtitulo, font=f_subtitulo)
        tw = bbox[2] - bbox[0]
        # Letra-espaciado manual: dibujar carácter por carácter
        spacing = 4
        total_w = sum(draw.textbbox((0, 0), c, font=f_subtitulo)[2] for c in subtitulo) + spacing * (len(subtitulo) - 1)
        x_letra = (ancho - total_w) // 2
        for c in subtitulo:
            draw.text((x_letra, 130), c, fill=NEGRO, font=f_subtitulo)
            x_letra += draw.textbbox((0, 0), c, font=f_subtitulo)[2] + spacing

        # Línea decorativa delgada bajo el header
        linea_y = 175
        draw.line([(ancho // 2 - 100, linea_y), (ancho // 2 + 100, linea_y)], fill=DORADO, width=2)
        # Punto central
        draw.ellipse([ancho // 2 - 4, linea_y - 4, ancho // 2 + 4, linea_y + 4], fill=DORADO)

        # Número de página (si hay varias)
        if len(paginas) > 1:
            pag_txt = f"Página {idx_pag + 1} de {len(paginas)}"
            draw.text((ancho - 150, 20), pag_txt, fill=GRIS_CLARO, font=f_footer)

        y = header_h + espacio_top_lista

        # ---- LISTADO POR CATEGORÍAS ----
        if usar_2_columnas:
            # Dividir items_pagina en dos columnas balanceadas
            mitad = len(items_pagina) // 2 + (1 if len(items_pagina) % 2 else 0)
            # Ajustar para que la división no parta una categoría sin productos
            for i in range(mitad - 1, min(mitad + 3, len(items_pagina))):
                if items_pagina[i][0] == "cat":
                    mitad = i
                    break
            col1_items = items_pagina[:mitad]
            col2_items = items_pagina[mitad:]
            if dos_columnas is not None:
                # En impresión, ningún rubro queda solo al pie de la columna.
                if col1_items and col1_items[-1][0] == "cat":
                    col2_items.insert(0, col1_items.pop())
                if col2_items and col2_items[0][0] == "prod":
                    ultimo_rubro = next((item for item in reversed(col1_items) if item[0] == "cat"), None)
                    if ultimo_rubro:
                        col2_items.insert(0, ultimo_rubro)
            col_ancho = (ancho - pad_lateral * 2 - 40) // 2
            x_col1 = pad_lateral
            x_col2 = pad_lateral + col_ancho + 40

            def dibujar_columna(items, x_inicio, y_inicio, ancho_col):
                y_local = y_inicio
                for tipo, cont in items:
                    if tipo == "cat":
                        # Separador de categoría
                        cat_w = draw.textbbox((0, 0), cont, font=f_categoria)[2]
                        # Línea izquierda
                        draw.line([(x_inicio, y_local + 20), (x_inicio + 20, y_local + 20)], fill=DORADO, width=1)
                        # Texto centrado
                        draw.text((x_inicio + 28, y_local + 11), cont, fill=VERDE_PROFUNDO, font=f_categoria)
                        # Línea derecha
                        draw.line([(x_inicio + 28 + cat_w + 8, y_local + 20),
                                   (x_inicio + ancho_col, y_local + 20)], fill=DORADO, width=1)
                        y_local += alto_separador_cat
                    else:
                        prod = cont
                        nombre = prod["nombre"].title()
                        precio_txt = f"${prod['precio']:.2f}"
                        unidad_raw = prod["unidad"]
                        # Transformar etiquetas
                        if unidad_raw == "1 kg":
                            precio_completo = f"{precio_txt} Kg"
                        elif unidad_raw == "1/4 kg":
                            precio_completo = f"{precio_txt} ¼ Kg"
                        elif unidad_raw == "1/2 kg":
                            precio_completo = f"{precio_txt} ½ Kg"
                        elif unidad_raw.startswith("1 "):
                            # ej "1 bolsa", "1 lt" -> "Bolsa", "Lt"
                            etiq = "pz" if unidad_raw == "1 pz" else unidad_raw[2:].capitalize()
                            precio_completo = f"{precio_txt} {etiq}"
                        elif unidad_raw and unidad_raw[0].isdigit():
                            # ej "170g" -> tal cual
                            precio_completo = f"{precio_txt} {unidad_raw}"
                        else:
                            precio_completo = f"{precio_txt} {unidad_raw}"

                        if not mostrar_precios:
                            precio_completo = ""

                        # Truncar nombre si es muy largo
                        max_nombre_w = ancho_col - draw.textbbox((0, 0), precio_completo, font=f_precio)[2] - 20
                        while draw.textbbox((0, 0), nombre, font=f_producto)[2] > max_nombre_w and len(nombre) > 3:
                            nombre = nombre[:-1]
                        if draw.textbbox((0, 0), nombre, font=f_producto)[2] > max_nombre_w:
                            nombre = nombre[:-3] + "..."

                        draw.text((x_inicio, y_local), nombre, fill=NEGRO, font=f_producto)
                        # Precio alineado a la derecha
                        p_w = draw.textbbox((0, 0), precio_completo, font=f_precio)[2]
                        draw.text((x_inicio + ancho_col - p_w, y_local), precio_completo, fill=NEGRO, font=f_precio)
                        y_local += alto_fila
                return y_local

            y1 = dibujar_columna(col1_items, x_col1, y, col_ancho)
            y2 = dibujar_columna(col2_items, x_col2, y, col_ancho)
            y = max(y1, y2) + 30

        else:
            # Una sola columna centrada
            col_ancho = ancho - pad_lateral * 2
            x_col = pad_lateral

            for tipo, cont in items_pagina:
                if tipo == "cat":
                    cat_w = draw.textbbox((0, 0), cont, font=f_categoria)[2]
                    # Línea decorativa antes del texto
                    line_inicio_x = x_col + (col_ancho - cat_w - 80) // 2
                    draw.line([(line_inicio_x, y + 20), (line_inicio_x + 30, y + 20)], fill=DORADO, width=1)
                    draw.text((line_inicio_x + 40, y + 11), cont, fill=VERDE_PROFUNDO, font=f_categoria)
                    draw.line([(line_inicio_x + 40 + cat_w + 10, y + 20),
                               (line_inicio_x + 80 + cat_w, y + 20)], fill=DORADO, width=1)
                    y += alto_separador_cat
                else:
                    prod = cont
                    nombre = prod["nombre"].title()
                    precio_txt = f"${prod['precio']:.2f}"
                    unidad_raw = prod["unidad"]
                    if unidad_raw == "1 kg":
                        precio_completo = f"{precio_txt} Kg"
                    elif unidad_raw == "1/4 kg":
                        precio_completo = f"{precio_txt} ¼ Kg"
                    elif unidad_raw == "1/2 kg":
                        precio_completo = f"{precio_txt} ½ Kg"
                    elif unidad_raw.startswith("1 "):
                        etiq = "pz" if unidad_raw == "1 pz" else unidad_raw[2:].capitalize()
                        precio_completo = f"{precio_txt} {etiq}"
                    elif unidad_raw and unidad_raw[0].isdigit():
                        precio_completo = f"{precio_txt} {unidad_raw}"
                    else:
                        precio_completo = f"{precio_txt} {unidad_raw}"

                    if not mostrar_precios:
                        precio_completo = ""

                    draw.text((x_col + 100, y), nombre, fill=NEGRO, font=f_producto)
                    p_w = draw.textbbox((0, 0), precio_completo, font=f_precio)[2]
                    draw.text((x_col + col_ancho - p_w - 100, y), precio_completo, fill=NEGRO, font=f_precio)
                    y += alto_fila

            y += 30

        # ---- BLOQUE FINAL (solo en última página) ----
        if es_ultima:
            # Frase pegadora en versalitas centrada
            frase_upper = frase.upper()
            # Wrap
            palabras = frase_upper.split()
            lineas_frase = []
            linea_actual = ""
            for w in palabras:
                test = (linea_actual + " " + w).strip()
                if draw.textbbox((0, 0), test, font=f_frase)[2] > ancho - 160:
                    if linea_actual:
                        lineas_frase.append(linea_actual)
                    linea_actual = w
                else:
                    linea_actual = test
            if linea_actual:
                lineas_frase.append(linea_actual)

            for ln in lineas_frase:
                bbox = draw.textbbox((0, 0), ln, font=f_frase)
                tw = bbox[2] - bbox[0]
                draw.text(((ancho - tw) // 2, y), ln, fill=NEGRO, font=f_frase)
                y += 22
            y += 30

            if es_negocios:
                textos_entrega = [
                    ("ENTREGAS: " + DIAS_MAYUS, f_envio_big, NEGRO),
                    (f"ENVÍO: ${tarifa_envio:,.2f}", f_envio_big, NEGRO),
                    ("ENVÍO GRATIS EN PEDIDOS DE MÁS DE 35 KG", f_envio_big, VERDE_PROFUNDO),
                ]
                for texto, fuente, color in textos_entrega:
                    lineas = []
                    linea = ""
                    for palabra in texto.split():
                        propuesta = (linea + " " + palabra).strip()
                        if draw.textbbox((0, 0), propuesta, font=fuente)[2] > ancho - 120 and linea:
                            lineas.append(linea)
                            linea = palabra
                        else:
                            linea = propuesta
                    if linea:
                        lineas.append(linea)
                    for linea in lineas:
                        bbox = draw.textbbox((0, 0), linea, font=fuente)
                        draw.text(((ancho - bbox[2] + bbox[0]) // 2, y), linea, fill=color, font=fuente)
                        y += 28
                    y += 12
                y += 8
            else:
                # Bloque "ENTREGA DÍAS + $35 envío"
                bloque_y = y
                # Lado izquierdo: ENTREGA DÍAS
                entrega_x = ancho // 2 - 180
                draw.text((entrega_x, bloque_y), "ENTREGA", fill=NEGRO, font=f_envio_big)
                draw.text((entrega_x, bloque_y + 30), "DÍAS", fill=NEGRO, font=f_envio_big)
                draw.text((entrega_x, bloque_y + 60), DIAS_MAYUS, fill=NEGRO, font=f_envio_big)
    
                # Signo "+" en medio
                draw.text((ancho // 2 - 15, bloque_y + 30), "+", fill=NEGRO, font=f_titulo)
    
                # Lado derecho: círculo con "$35 de envío"
                circulo_cx = ancho // 2 + 130
                circulo_cy = bloque_y + 55
                circulo_r = 55
                draw.ellipse(
                    [circulo_cx - circulo_r, circulo_cy - circulo_r,
                     circulo_cx + circulo_r, circulo_cy + circulo_r],
                    fill=NEGRO,
                )
                # Texto blanco centrado en el círculo
                envio_l1 = f"${tarifa_envio:g}" if mostrar_precios else "Envío"
                envio_l2 = "de envío" if mostrar_precios else "Consultar"
                bbox1 = draw.textbbox((0, 0), envio_l1, font=f_envio_circ)
                bbox2 = draw.textbbox((0, 0), envio_l2, font=font(13, bold=True))
                draw.text(
                    (circulo_cx - (bbox1[2] - bbox1[0]) // 2, circulo_cy - 22),
                    envio_l1, fill=BLANCO, font=f_envio_circ
                )
                draw.text(
                    (circulo_cx - (bbox2[2] - bbox2[0]) // 2, circulo_cy + 8),
                    envio_l2, fill=BLANCO, font=font(13, bold=True)
                )
    
                y = bloque_y + 130

            # Pago
            pago_txt = "Efectivo · Transferencia · Tarjeta débito o crédito"
            bbox = draw.textbbox((0, 0), pago_txt, font=font(13))
            tw = bbox[2] - bbox[0]
            draw.text(((ancho - tw) // 2, y), pago_txt, fill=GRIS_OSCURO, font=font(13))
            y += 30

            # Mensaje "Si tu producto no está..."
            buscar_txt = "SI TU PRODUCTO NO ESTÁ EN EL CATÁLOGO, NOSOTROS TE LO CONSEGUIMOS"
            bbox = draw.textbbox((0, 0), buscar_txt, font=f_buscar)
            tw = bbox[2] - bbox[0]
            if tw > ancho - 80:
                # Dividir
                l1 = "SI TU PRODUCTO NO ESTÁ EN EL CATÁLOGO,"
                l2 = "NOSOTROS TE LO CONSEGUIMOS"
                b1 = draw.textbbox((0, 0), l1, font=f_buscar)
                b2 = draw.textbbox((0, 0), l2, font=f_buscar)
                draw.text(((ancho - (b1[2] - b1[0])) // 2, y), l1, fill=NEGRO, font=f_buscar)
                draw.text(((ancho - (b2[2] - b2[0])) // 2, y + 20), l2, fill=NEGRO, font=f_buscar)
                y += 50
            else:
                draw.text(((ancho - tw) // 2, y), buscar_txt, fill=NEGRO, font=f_buscar)
                y += 30

            # Contacto con ícono WhatsApp simulado
            contacto_completo = f"  {contacto_nombre.title()}  -  {contacto_tel}"
            # Ícono WhatsApp simple: círculo verde con check
            ico_x = ancho // 2 - 150
            ico_y = y + 5
            draw.ellipse([ico_x, ico_y, ico_x + 24, ico_y + 24], outline=VERDE_HOJA, width=2)
            # "tail" del bocadillo
            draw.polygon([(ico_x + 4, ico_y + 22), (ico_x + 10, ico_y + 18), (ico_x + 4, ico_y + 14)],
                         fill=VERDE_HOJA)
            # Texto contacto
            draw.text((ico_x + 30, ico_y - 2), contacto_completo, fill=NEGRO, font=f_contacto)

        # Ajustar el lienzo al contenido real, especialmente con dos columnas.
        alto_final = max(720, y + 90)
        if alto_final != alto:
            ajustada = Image.new("RGB", (ancho, alto_final), BG)
            ajustada.paste(img, (0, 0))
            img, alto = ajustada, alto_final
            draw = ImageDraw.Draw(img)

        # ---- Footer ----
        fecha_gen = datetime.now(pytz.timezone(ZONA_HORARIA)).strftime("%d/%m/%Y")
        footer_txt = f"Catálogo generado el {fecha_gen}"
        bbox = draw.textbbox((0, 0), footer_txt, font=f_footer)
        tw = bbox[2] - bbox[0]
        draw.text(((ancho - tw) // 2, alto - 25), footer_txt, fill=GRIS_CLARO, font=f_footer)

        imagenes.append(img)

    return imagenes


def generar_catalogo_impresion(productos, contacto_nombre, contacto_tel, dia_entrega,
                                mostrar_precios=True, frase="Del mercado a tu puerta.",
                                tarifa_envio=COSTO_ENVIO, es_negocios=False):
    """Usa el diseño original en páginas carta, sin cortar filas ni reducir la letra."""
    ancho_hoja, alto_hoja, margen, dpi = 1275, 1650, 75, 150
    ancho_diseno = 900
    ancho_util = ancho_hoja - 2 * margen
    alto_util = alto_hoja - 2 * margen - 32  # Reserva para el número de página.
    escala = ancho_util / ancho_diseno
    alto_maximo = int(alto_util / escala)

    ordenados, vistos = [], set()
    for original in productos:
        if not producto_visible_catalogo(original["nombre"]):
            continue
        cat = categorizar_producto(original["nombre"])[0]
        if cat not in CATEGORIAS_CATALOGO:
            raise ValueError("Confirma la categoría de: " + original["nombre"])
        nombre = nombre_visible_catalogo(original["nombre"], mostrar_precios=mostrar_precios)
        if not mostrar_precios and cat == "LÁCTEOS Y HUEVO":
            clave = normalizar_categoria_nombre(nombre)
            if clave in vistos:
                continue
            vistos.add(clave)
        ordenados.append((CATEGORIAS_CATALOGO.index(cat), nombre.lower(), original))
    ordenados.sort(key=lambda fila: (fila[0], fila[1]))
    lista = [fila[2] for fila in ordenados]
    if not lista:
        raise ValueError("Selecciona al menos un producto para imprimir.")

    dos_columnas = len(lista) > 22
    disenos, inicio = [], 0
    while inicio < len(lista):
        cache = {}

        def dibujar(cantidad):
            if cantidad not in cache:
                cache[cantidad] = generar_catalogo_imagen(
                    lista[inicio:inicio + cantidad], contacto_nombre, contacto_tel,
                    dia_entrega, frase, ancho=ancho_diseno, mostrar_precios=mostrar_precios,
                    dos_columnas=dos_columnas, tarifa_envio=tarifa_envio, es_negocios=es_negocios)[0]
            return cache[cantidad]

        # Buscar una cantidad que quepa usando la altura real del diseño completo,
        # incluyendo encabezado, rubros, frase, entrega y contacto.
        minimo, maximo = 1, min(len(lista) - inicio, 80 if dos_columnas else 40)
        cantidad_elegida = 0
        while minimo <= maximo:
            candidato = (minimo + maximo) // 2
            if dibujar(candidato).height <= alto_maximo:
                cantidad_elegida = candidato
                minimo = candidato + 1
            else:
                maximo = candidato - 1
        if not cantidad_elegida:
            raise ValueError("El encabezado o la frase son demasiado largos para una hoja carta. Acorta la frase del catálogo.")
        disenos.append(dibujar(cantidad_elegida))
        inicio += cantidad_elegida

    try:
        fuente_pagina = ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSerif.ttf", 17)
    except OSError:
        fuente_pagina = ImageFont.load_default()
    paginas = []
    for numero, diseno in enumerate(disenos, 1):
        hoja = Image.new("RGB", (ancho_hoja, alto_hoja), "white")
        alto_destino = round(diseno.height * escala)
        diseno = diseno.resize((ancho_util, alto_destino), Image.Resampling.LANCZOS)
        hoja.paste(diseno, (margen, margen))
        draw = ImageDraw.Draw(hoja)
        numeracion = f"{numero} de {len(disenos)}"
        w = draw.textlength(numeracion, font=fuente_pagina)
        draw.text(((ancho_hoja - w) / 2, alto_hoja - margen - 24), numeracion,
                  font=fuente_pagina, fill=(95, 95, 95))
        paginas.append(hoja)
    salida = io.BytesIO()
    paginas[0].save(salida, format="PDF", resolution=dpi, save_all=True, append_images=paginas[1:])
    return salida.getvalue()


def generar_promocion_negocios(contacto_nombre, contacto_tel, marca="MINI SÚPER DOS V"):
    """Modelo comercial sin tarifas ni promesas de entrega no confirmadas."""
    ancho, alto = 1000, 1250
    crema, verde, tinta, gris = "#F6F4EC", "#234B3B", "#203B31", "#607269"
    imagen = Image.new("RGB", (ancho, alto), crema)
    draw = ImageDraw.Draw(imagen)
    def fuente(tam, bold=False):
        ruta = FUENTE_BOLD if bold else FUENTE_REG
        return ImageFont.truetype(ruta, tam) if ruta else ImageFont.load_default()
    def texto_envuelto(texto, x, y, ancho_max, tam, color=tinta, bold=False):
        f = fuente(tam, bold)
        lineas, linea = [], ""
        for palabra in str(texto).split():
            candidato = (linea + " " + palabra).strip()
            if draw.textlength(candidato, font=f) <= ancho_max:
                linea = candidato
            else:
                if linea:
                    lineas.append(linea)
                linea = ""
                for caracter in palabra:
                    if linea and draw.textlength(linea + caracter, font=f) > ancho_max:
                        lineas.append(linea)
                        linea = ""
                    linea += caracter
        if linea:
            lineas.append(linea)
        for linea in lineas:
            draw.text((x, y), linea, font=f, fill=color)
            y += tam + 10
        return y
    draw.rectangle((0, 0, ancho, 18), fill=verde)
    y = texto_envuelto(marca.strip().upper(), 70, 65, 860, 29, bold=True)
    draw.line((70, y + 18, 930, y + 18), fill="#B7C6B8", width=2)
    y = texto_envuelto("FRUTAS, VERDURAS E INSUMOS", 70, y + 53, 850, 22, gris, True)
    y = texto_envuelto("Tu próxima compra,\ncon nosotros.", 70, y + 20, 850, 64, verde, True)
    y = texto_envuelto("Para restaurantes, cafeterías, fondas y comedores.", 70, y + 20, 800, 28)
    y += 42
    for num, titulo, detalle in [
        ("01", "Comparte tu lista", "Indícanos productos, cantidades y la ubicación de tu negocio."),
        ("02", "Recibe tu cotización", "Consulta disponibilidad, presentaciones y precios para tu pedido."),
        ("03", "Coordinemos la entrega", "Acordamos contigo la fecha, la zona de entrega y las condiciones."),
    ]:
        draw.text((70, y), num, font=fuente(22, True), fill="#829A86")
        texto_envuelto(titulo, 130, y - 4, 780, 27, verde, True)
        yy = texto_envuelto(detalle, 130, y + 38, 760, 22, gris)
        y = yy + 28
    y = texto_envuelto("FACTURACIÓN DISPONIBLE", 70, y + 3, 850, 20, verde, True)
    y = texto_envuelto("Cotización según productos, cantidades y zona. Disponibilidad por confirmar.",
                       70, y + 8, 860, 18, gris)
    caja_y = y + 30
    # Altura dinámica para conservar nombres largos sin cortar el contacto.
    bloque_h = 210
    if caja_y + bloque_h + 60 > imagen.height:
        ampliada = Image.new("RGB", (ancho, caja_y + bloque_h + 60), crema)
        ampliada.paste(imagen, (0, 0)); imagen = ampliada; draw = ImageDraw.Draw(imagen)
    draw.rounded_rectangle((70, caja_y, 930, caja_y + bloque_h), radius=18, fill=verde)
    yy = texto_envuelto("Envíanos tu lista de compras", 100, caja_y + 28, 800, 29, "white", True)
    yy = texto_envuelto(f"WhatsApp: {contacto_tel}", 100, yy + 9, 800, 32, "white", True)
    texto_envuelto(str(contacto_nombre), 100, yy + 7, 800, 21, "#DFE9DF")
    return imagen.crop((0, 0, ancho, caja_y + bloque_h + 60))


with tab_catalogo:
    if not catalogo_disponible:
        st.warning("Primero carga el catálogo desde el panel lateral para utilizar esta sección.")
    else:
        st.subheader("🛍️ Generar catálogo para clientes")
        st.caption("Los precios y las unidades se toman de la hoja activa de Google Sheets. "
                   "Las filas por kg admiten 1/4, 1/2 o 1 kg; las filas por pieza o costal muestran su precio completo.")

        with st.expander("Modelo para promocionarnos a restaurantes y negocios"):
            marca_negocios = st.text_input("Nombre del negocio en la promoción", value="MINI SÚPER DOS V", max_chars=60)
            contacto_negocios = st.selectbox("Contacto comercial", list(CONTACTOS), key="contacto_negocios")
            st.caption("Modelo sin precios, con solicitud de cotización y entrega a coordinar. Puedes compartirlo junto con el catálogo sin precios.")
            if st.button("Generar promoción para negocios"):
                st.session_state["promocion_negocios"] = generar_promocion_negocios(
                    contacto_negocios, CONTACTOS[contacto_negocios], marca_negocios or "MINI SÚPER DOS V")
            if "promocion_negocios" in st.session_state:
                promo = st.session_state["promocion_negocios"]
                st.image(promo, caption="Promoción para restaurantes y negocios", width=600)
                png_promo, pdf_promo = io.BytesIO(), io.BytesIO()
                promo.save(png_promo, format="PNG")
                promo.save(pdf_promo, format="PDF", resolution=150)
                a_promo, b_promo = st.columns(2)
                a_promo.download_button("Descargar promoción PNG", png_promo.getvalue(), "promocion_negocios.png", "image/png")
                b_promo.download_button("Descargar promoción PDF", pdf_promo.getvalue(), "promocion_negocios.pdf", "application/pdf")

        if not st.session_state.precios_dict:
            st.warning("⚠️ Carga primero la hoja seleccionada desde el panel lateral.")
        else:
            # ---- CONFIGURACIÓN GENERAL ----
            st.markdown("### ⚙️ Configuración del catálogo")
            col_c1, col_c2 = st.columns(2)
            with col_c1:
                cat_contacto = st.selectbox(
                    "Contacto que aparece en el catálogo",
                    list(CONTACTOS.keys()),
                    key="cat_contacto",
                )
            with col_c2:
                es_negocios = st.session_state["catalogo_activo"] == "MAYOREO"
                opciones_entrega = DIAS_SEMANA + (["Toda la semana", "Elegir varios días"] if es_negocios else [])
                opcion_entrega = st.selectbox(
                    "Días de entrega" if es_negocios else "Día de entrega",
                    opciones_entrega, index=7 if es_negocios else 5, key="cat_dia_entrega")
                if opcion_entrega == "Elegir varios días":
                    dias_elegidos = st.multiselect("Selecciona los días de entrega", DIAS_SEMANA,
                        default=["Lunes", "Miércoles", "Viernes"], key="cat_dias_negocios")
                    dias_ordenados = [dia for dia in DIAS_SEMANA if dia in dias_elegidos]
                    dia_entrega_str = "Toda la semana" if len(dias_ordenados) == 7 else ", ".join(dias_ordenados)
                    if not dia_entrega_str:
                        st.warning("Selecciona al menos un día de entrega.")
                else:
                    dia_entrega_str = opcion_entrega
            if es_negocios:
                st.info(f"Envío: ${tarifa_envio_actual():,.2f}. Gratis en pedidos de más de 35 kg. "
                        "Puedes cambiar la tarifa en el panel lateral.")

            st.markdown("### 💬 Frase del catálogo")
            st.caption("Elige una categoría para ver opciones de frase, o escribe la tuya.")

            # Opción de escribir frase propia
            usar_propia = st.checkbox("✍️ Escribir mi propia frase", key="usar_frase_propia")
            if usar_propia:
                frase_seleccionada = st.text_input(
                    "Tu frase",
                    value="",
                    placeholder="ej: Sabor del mercado, directo a tu casa.",
                    key="frase_propia",
                )
            else:
                # Mostrar todas las categorías como expanders
                frase_seleccionada = ""
                categoria_elegida = st.session_state.get("cat_categoria_elegida", None)

                for categoria, frases in FRASES_CATALOGO.items():
                    with st.expander(categoria, expanded=(categoria == categoria_elegida)):
                        for i, fr in enumerate(frases):
                            key_btn = f"frase_{categoria}_{i}"
                            is_selected = (st.session_state.get("frase_actual", "") == fr)
                            label = f"{'✅ ' if is_selected else ''}{fr}"
                            if st.button(label, key=key_btn, use_container_width=True):
                                st.session_state["frase_actual"] = fr
                                st.session_state["cat_categoria_elegida"] = categoria
                                st.rerun()

                frase_seleccionada = st.session_state.get("frase_actual", "")
                if frase_seleccionada:
                    st.success(f"Frase seleccionada: *{frase_seleccionada}*")
                else:
                    st.info("Haz click en una frase para elegirla.")

            # ---- SELECCIÓN DE PRODUCTOS ----
            st.markdown("### 🥬 Productos a incluir")

            # Inicializar lista de productos seleccionados (formato: dict con nombre -> unidad)
            if "catalogo_seleccionados" not in st.session_state:
                st.session_state.catalogo_seleccionados = {}

            # Sincronizar la selección con el catálogo actual.
            seleccionados = st.session_state.catalogo_seleccionados
            precios = st.session_state.precios_dict

            for producto in list(seleccionados):
                if not producto_visible_catalogo(producto):
                    del seleccionados[producto]
                else:
                    unidad = unidad_corregida_catalogo(producto, seleccionados[producto])
                    if unidad != seleccionados[producto]:
                        seleccionados[producto] = unidad
                        st.session_state.pop(f"sel_unit_{producto}", None)
            if st.session_state.get("catalogo_revision_rubros") != 7:
                st.session_state.pop("catalogo_generado", None)
                st.session_state["catalogo_revision_rubros"] = 7

            faltantes = [
                producto
                for producto in seleccionados
                if producto not in precios
                or "precio_venta_kg" not in precios[producto]
            ]

            if faltantes:
                for producto in faltantes:
                    del seleccionados[producto]

                st.warning(
                    "Se quitaron de la selección productos sin precio "
                    "en el catálogo actual: "
                    + ", ".join(faltantes)
                    + ". Revisa sus nombres y precios antes de agregarlos."
                )
            # Toggle URL de fotos (preparado pero apagado)
            st.checkbox(
                "🖼️ Incluir foto del producto desde URL (próximamente)",
                value=False,
                disabled=True,
                key="usar_fotos_url",
            )

            productos_ordenados = sorted(p for p in precios if producto_visible_catalogo(p))

            # ---- Botones de selección masiva ----
            col_b1, col_b2, col_b3 = st.columns([1.5, 1.5, 1])
            with col_b1:
                if st.button("✅ Seleccionar TODO el catálogo", use_container_width=True, type="primary"):
                    # Llenar el dict respetando el tipo y unidad por default de cada producto
                    nuevo_sel = {}
                    for prod in productos_ordenados:
                        nuevo_sel[prod] = unidad_default_producto(prod)
                    st.session_state.catalogo_seleccionados = nuevo_sel
                    st.rerun()
            with col_b2:
                if st.button("❌ Deseleccionar todos", use_container_width=True):
                    st.session_state.catalogo_seleccionados = {}
                    st.rerun()
            with col_b3:
                st.metric(
                    "Seleccionados",
                    f"{len(st.session_state.catalogo_seleccionados)} / {len(productos_ordenados)}"
                )

            # ---- Buscador ----
            st.markdown("**🔎 Buscar y agregar producto**")
            col_busq, col_unidad = st.columns([3, 1])
            with col_busq:
                # Filtrar productos ya seleccionados
                disponibles = [p for p in productos_ordenados if p not in st.session_state.catalogo_seleccionados]
                opciones_busqueda = [""] + disponibles
                producto_a_agregar = st.selectbox(
                    "Escribe para buscar...",
                    opciones_busqueda,
                    format_func=lambda x: (
                        f"{(emoji_para_producto(x) + ' ') if emoji_para_producto(x) else ''}{nombre_visible_catalogo(x).title()} (${st.session_state.precios_dict[x]['precio_unitario']:.2f}/{unidad_base_producto(x, st.session_state.precios_dict)})"
                        if x else "Selecciona un producto..."
                    ),
                    key="busqueda_producto",
                    label_visibility="collapsed",
                )
            with col_unidad:
                unidad_nueva = "1 kg"
                if producto_a_agregar:
                    opciones_unidad = opciones_unidad_catalogo(producto_a_agregar)
                    predeterminada = unidad_corregida_catalogo(
                        producto_a_agregar, unidad_default_producto(producto_a_agregar))
                    indice = opciones_unidad.index(predeterminada) if predeterminada in opciones_unidad else 0
                    unidad_nueva = st.selectbox("Unidad de venta", opciones_unidad, index=indice,
                        format_func=lambda u: "pz" if u == "1 pz" else u,
                        key=f"unidad_nueva_{producto_a_agregar}")

            if producto_a_agregar and unidad_nueva in ("1 pz", "1 costal"):
                precio_pieza = precio_unidad_catalogo(
                    st.session_state.precios_dict[producto_a_agregar]["precio_venta_kg"], unidad_nueva)
                st.caption(f"${precio_pieza:,.2f} por {unidad_nueva.replace('1 ', '')}. Se utiliza el precio de la hoja para esta presentación.")

            if producto_a_agregar:
                if st.button(f"➕ Agregar {nombre_visible_catalogo(producto_a_agregar).title()}", use_container_width=True):
                    st.session_state.catalogo_seleccionados[producto_a_agregar] = unidad_nueva
                    st.rerun()

            # ---- Lista compacta de seleccionados ----
            if st.session_state.catalogo_seleccionados:
                st.markdown(f"**🛒 Productos en el catálogo ({len(st.session_state.catalogo_seleccionados)})**")

                seleccionados_ordenados = sorted(st.session_state.catalogo_seleccionados.keys())

                for prod in seleccionados_ordenados:
                    precio_kg = st.session_state.precios_dict[prod]["precio_venta_kg"]
                    unidad_actual = st.session_state.catalogo_seleccionados[prod]
                    precio_final = precio_unidad_catalogo(precio_kg, unidad_actual)

                    col_n, col_u, col_p, col_x = st.columns([3, 1.5, 1.5, 0.5])
                    with col_n:
                        em = emoji_para_producto(prod)
                        st.write(f"{em + ' ' if em else ''}{nombre_visible_catalogo(prod).title()}")
                    with col_u:
                        opciones_unidad = opciones_unidad_catalogo(prod)
                        idx = opciones_unidad.index(unidad_actual) if unidad_actual in opciones_unidad else 0
                        nueva_u = st.selectbox("Unidad de venta", opciones_unidad, index=idx,
                            format_func=lambda u: "pz" if u == "1 pz" else u,
                            key=f"sel_unit_{prod}", label_visibility="collapsed")
                        if nueva_u != unidad_actual:
                            st.session_state.catalogo_seleccionados[prod] = nueva_u
                            st.rerun()
                    with col_p:
                        sufijo = (" / pz" if unidad_actual == "1 pz" else
                                  " / costal" if unidad_actual == "1 costal" else "")
                        st.write(f"**${precio_final:,.2f}{sufijo}**")
                    with col_x:
                        if st.button("🗑️", key=f"del_{prod}", help="Quitar del catálogo"):
                            del st.session_state.catalogo_seleccionados[prod]
                            st.rerun()
            else:
                st.info("Aún no has agregado productos. Usa el buscador arriba o el botón 'Seleccionar TODO'.")

            # ---- GENERAR CATÁLOGO ----
            st.markdown("### 📤 Generar catálogo")
            productos_incluidos = []
            for prod in sorted(st.session_state.catalogo_seleccionados.keys()):
                unidad = st.session_state.catalogo_seleccionados[prod]
                unidad = unidad_corregida_catalogo(prod, unidad)
                precio_kg = st.session_state.precios_dict[prod]["precio_venta_kg"]
                precio_final = precio_unidad_catalogo(precio_kg, unidad)
                productos_incluidos.append({
                    "nombre": nombre_visible_catalogo(prod),
                    "clave_catalogo": prod,
                    "unidad": unidad,
                    "precio": precio_final,
                    "emoji": emoji_para_producto(prod),
                    "categoria": categorizar_producto(prod)[0],
                })

            pendientes_cat = [p["nombre"] for p in productos_incluidos if not p.get("categoria")]
            if not productos_incluidos:
                st.warning("Selecciona al menos un producto.")
            elif pendientes_cat:
                st.warning("Confirma la categoría de estos productos antes de generar: " + ", ".join(pendientes_cat))
                st.caption("Comparte estos nombres en el chat para dejar su rubro incorporado. Ningún producto se publicará como Otros.")
            elif not frase_seleccionada:
                st.warning("Elige o escribe una frase para el catálogo.")
            else:
                st.success(f"Listo para generar con {len(productos_incluidos)} productos.")

                if st.button("🎨 Generar catálogo", type="primary", use_container_width=True):
                    with st.spinner("Generando versiones con precios y sin precios..."):
                        if not dia_entrega_str:
                            st.error("Selecciona al menos un día de entrega antes de generar el catálogo.")
                            st.stop()
                        versiones = {}
                        imprimibles = {}
                        for con_precios in (True, False):
                            versiones[con_precios] = generar_catalogo_imagen(productos_incluidos,
                                cat_contacto, CONTACTOS[cat_contacto], dia_entrega_str,
                                frase_seleccionada, ancho=900, mostrar_precios=con_precios,
                                tarifa_envio=tarifa_envio_actual(), es_negocios=es_negocios)
                            imprimibles[con_precios] = generar_catalogo_impresion(productos_incluidos,
                                cat_contacto, CONTACTOS[cat_contacto], dia_entrega_str,
                                mostrar_precios=con_precios, frase=frase_seleccionada,
                                tarifa_envio=tarifa_envio_actual(), es_negocios=es_negocios)
                        st.session_state["catalogo_generado"] = {"versiones": versiones, "imprimibles": imprimibles,
                            "dia": dia_entrega_str.lower().replace(", ", "_").replace(" ", "_"),
                            "fecha": datetime.now(pytz.timezone(ZONA_HORARIA)).strftime("%Y%m%d")}

                resultado_catalogo = st.session_state.get("catalogo_generado")
                if isinstance(resultado_catalogo, dict) and "versiones" in resultado_catalogo:
                    ver_precios = st.radio("Vista previa", ["Con precios", "Sin precios"], horizontal=True) == "Con precios"
                    st.image(resultado_catalogo["versiones"][ver_precios][0], caption="Catálogo", use_container_width=True)
                    st.caption("Las descargas corresponden al último catálogo generado. Genera de nuevo después de cambiar productos, categorías, contacto, días de entrega o tarifa de envío.")
                    for con_precios, etiqueta in [(True, "con precios"), (False, "sin precios")]:
                        imagenes = resultado_catalogo["versiones"][con_precios]
                        base = f"catalogo_{etiqueta.replace(' ', '_')}_{resultado_catalogo['dia']}_{resultado_catalogo['fecha']}"
                        col_png, col_pdf, col_imprimir = st.columns(3)
                        buf_png, buf_pdf = io.BytesIO(), io.BytesIO()
                        imagenes[0].save(buf_png, format="PNG")
                        imagenes[0].save(buf_pdf, format="PDF", resolution=100, save_all=True, append_images=imagenes[1:])
                        col_png.download_button(f"Descargar PNG {etiqueta}", buf_png.getvalue(), base + ".png", "image/png")
                        col_pdf.download_button(f"Descargar PDF {etiqueta}", buf_pdf.getvalue(), base + ".pdf", "application/pdf")
                        if "imprimibles" in resultado_catalogo:
                            col_imprimir.download_button(f"PDF carta para imprimir {etiqueta}",
                                resultado_catalogo["imprimibles"][con_precios], base + "_imprimir_carta.pdf", "application/pdf")
                    st.caption("Para imprimir: papel Carta, orientación vertical, tamaño real (100%). El PDF deja márgenes de 1.27 cm y distribuye los productos sin cortar filas.")
                    if st.button("Limpiar catálogo generado"):
                        del st.session_state["catalogo_generado"]
                        st.rerun()


# ============================================================
# FACTURACIÓN SAT: hoja "Sat" del MISMO Google Sheets
# A = Producto | B = Clave SAT | C = Unidad
# No almacenamos e.firma, contraseña ni archivos de sello en la app.
# ============================================================

# Base de datos fiscal, administrada por el usuario en el MISMO Sheets.
# No guarda contraseñas, certificados ni otra información de e.firma.
CLIENTES_FACTURA_HOJA = "Clientes_Factura"
CLIENTES_FACTURA_CABECERAS = [
    "Cliente", "RFC", "Nombre o Razón Social", "Código Postal", "Régimen Fiscal",
    "Forma de Pago", "Método de Pago", "Moneda", "Uso del CFDI",
]


def _cf_normalizar(valor):
    import unicodedata
    v = unicodedata.normalize("NFKD", str(valor or "").casefold())
    return " ".join("".join(c for c in v if not unicodedata.combining(c)).split())


def _cf_parsear_filas(valores):
    """La estructura se fija en A:I. Detecta registros incompletos sin inventar datos."""
    import re
    if not valores:
        raise ValueError("Clientes_Factura no tiene encabezados.")
    recibidos = [_cf_normalizar(v) for v in (list(valores[0][:9]) + [""]*9)[:9]]
    requeridos = [_cf_normalizar(v) for v in CLIENTES_FACTURA_CABECERAS]
    nombres_uso = {"uso del cfdi", "uso de cfdi", "uso cfdi", "uso de la factura", "uso de factura"}
    if recibidos[:8] != requeridos[:8] or recibidos[8] not in nombres_uso:
        raise ValueError("Clientes_Factura requiere columnas A:I en este orden: " +
                         ", ".join(CLIENTES_FACTURA_CABECERAS) +
                         ". La columna I debe titularse USO DEL CFDI. "
                         "No se modificaron los datos existentes.")
    lista = []
    for nro, fila in enumerate(valores[1:], 2):
        c = [str(v).strip() for v in (list(fila[:9]) + [""]*9)[:9]]
        if not any(c):
            continue
        nombre, rfc, razon, cp, regimen, forma, metodo, moneda, uso_cfdi = c
        # Puede haber nombres comerciales repetidos o distintos para el mismo RFC.
        # La selección del receptor se hará por razón social + RFC, NO por el ticket.
        if not nombre:
            raise ValueError(f"Clientes_Factura!A{nro}: falta el nombre identificador del cliente.")
        clave = _cf_normalizar(nombre)
        errores = []
        if not re.fullmatch(r"[A-ZÑ&]{3,4}[0-9]{6}[A-Z0-9]{3}", rfc.upper()):
            errores.append("RFC incompleto o inválido")
        if not razon:
            errores.append("Nombre o razón social faltante")
        if not re.fullmatch(r"[0-9]{5}", cp):
            errores.append("Código postal: escribe cinco dígitos como TEXTO en Sheets")
        if not regimen:
            errores.append("Régimen fiscal faltante")
        if not forma:
            errores.append("Forma de pago faltante")
        if not metodo:
            errores.append("Método de pago faltante")
        if not uso_cfdi:
            errores.append("Uso del CFDI faltante en columna I")
        # Todos los CFDI se emitirán en MXN, sin enviar tipo de cambio.
        if moneda and _cf_normalizar(moneda) not in ("mxn", "peso mexicano", "pesos mexicanos"):
            errores.append("Moneda debe ser MXN o Peso Mexicano")
        lista.append({
            "cliente": nombre, "rfc": rfc.upper(), "nombre_razon_social": razon,
            "codigo_postal": cp, "regimen_fiscal": regimen, "forma_pago": forma,
            "metodo_pago": metodo, "moneda": "MXN", "uso_cfdi": uso_cfdi, "fila": nro,
            "errores": errores, "normalizado": clave,
        })
    return lista


def _cf_leer_directo():
    """Una sola lectura cacheada de la hoja que el usuario creó manualmente.

    Nunca crea ni modifica Clientes_Factura. La lectura se guarda hasta 5 minutos.
    """
    import gspread
    ss = _abrir_spreadsheet()
    try:
        ws = ss.worksheet(CLIENTES_FACTURA_HOJA)
    except gspread.WorksheetNotFound:
        raise FileNotFoundError('Crea manualmente la hoja Clientes_Factura con '
                                'las columnas A:I indicadas. No se creó otra hoja.') from None
    filas = ws.get_all_values(value_render_option="FORMATTED_VALUE")
    return _cf_parsear_filas(filas)


@st.cache_data(ttl=300, show_spinner=False)
def _cf_leer_base():
    return _cf_leer_directo()


def _cf_version_clientes(registros):
    """Cambia la identidad del selector si varían las filas o su orden."""
    import hashlib
    datos = json.dumps(registros, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(datos.encode("utf-8")).hexdigest()


def _cf_confirmar_receptor(seleccion):
    """Comprueba el receptor visible contra Sheets justo antes de encolar."""
    esperado = _cf_datos_para_robot(seleccion)
    actuales = _cf_leer_directo()
    for registro in actuales:
        if not registro.get("errores") and _cf_datos_para_robot(registro) == esperado:
            return esperado
    _cf_leer_base.clear()
    raise ValueError("Los datos del receptor cambiaron. Actualiza Clientes_Factura y vuelve a seleccionar el RFC.")


def _cf_datos_para_robot(registro):
    """Valores validados que viajarán una sola vez con los datos del ticket."""
    if not registro or registro.get("errores"):
        raise ValueError("Faltan datos fiscales válidos del cliente en Clientes_Factura")
    return {campo: registro[campo] for campo in (
        "cliente", "rfc", "nombre_razon_social", "codigo_postal", "regimen_fiscal",
        "forma_pago", "metodo_pago", "moneda", "uso_cfdi")}


SAT_HOJA = "Sat"
SAT_CABECERAS = ["Producto", "Clave SAT", "Unidad"]
SAT_UNIDADES_VALIDAS = ("KGM", "H87")


def _sat_normalizar_producto(nombre):
    """Comparación sin diferencias por mayúsculas ni espacios repetidos."""
    return " ".join(str(nombre).split()).casefold()


def _sat_unidad_venta_a_sat(unidad_origen):
    """El costal se factura como pieza, igual que pz."""
    unidad = str(unidad_origen).strip().lower()
    if unidad in ("g", "kg"):
        return "KGM"
    if unidad in ("pz", "costal"):
        return "H87"
    raise ValueError(f"Unidad de venta desconocida: {unidad_origen!r}")


def _sat_decimal(valor):
    from decimal import Decimal
    dato = Decimal(str(valor))
    if not dato.is_finite():
        raise ValueError("Importe o cantidad no finita.")
    return dato


def _sat_parsear_registros(valores):
    """Valida Sat!A:C sin adivinar claves, unidades o duplicados."""
    encabezados = [str(v).strip().casefold() for v in (valores[0][:3] if valores else [])]
    if encabezados != ["producto", "clave sat", "unidad"]:
        raise ValueError('La hoja "Sat" debe tener A1=Producto, B1=Clave SAT y C1=Unidad. '
                         "No se modificó ningún dato.")
    import re
    registros, nombres = [], set()
    for fila_n, fila in enumerate(valores[1:], start=2):
        columnas = list(fila[:3]) + [""] * max(0, 3 - len(fila))
        producto, clave, unidad = (str(x).strip() for x in columnas[:3])
        if not (producto or clave or unidad):
            continue
        if not producto:
            raise ValueError(f"Sat!A{fila_n}: hay clave o unidad sin producto.")
        normalizado = _sat_normalizar_producto(producto)
        if normalizado in nombres:
            raise ValueError(f"Sat!A{fila_n}: producto duplicado: {producto!r}.")
        nombres.add(normalizado)
        if clave and not re.fullmatch(r"[0-9]{8}", clave):
            raise ValueError(f"Sat!B{fila_n}: {producto} tiene una clave inválida. "
                             "Debe contener 8 dígitos o estar en blanco.")
        if unidad and unidad.upper() not in SAT_UNIDADES_VALIDAS:
            raise ValueError(f"Sat!C{fila_n}: {producto} tiene unidad {unidad!r}. "
                             "Usa KGM o H87.")
        registros.append({
            "fila": fila_n, "producto": producto, "clave": clave,
            "unidad": unidad.upper(), "normalizado": normalizado,
        })
    return registros


def _sat_firma_hoja(valores):
    """Detecta ediciones externas antes de modificar la base."""
    import hashlib
    import json
    matriz = [list(fila[:3]) for fila in valores]
    return hashlib.sha256(json.dumps(matriz, ensure_ascii=False).encode("utf-8")).hexdigest()


def _sat_leer_hoja_directo():
    import gspread
    ss = _abrir_spreadsheet()
    try:
        ws = ss.worksheet(SAT_HOJA)
    except gspread.exceptions.WorksheetNotFound:
        raise FileNotFoundError('Aún no existe la hoja "Sat". '
                                'Pulsa "Crear y sincronizar hoja Sat".') from None
    valores = ws.get_all_values(value_render_option="FORMATTED_VALUE")
    registros = _sat_parsear_registros(valores)
    return {"registros": registros, "firma": _sat_firma_hoja(valores)}


@st.cache_data(ttl=90, show_spinner=False)
def _sat_leer_base():
    """Evita consultar Sheets en cada rerun de Streamlit."""
    return _sat_leer_hoja_directo()


def _sat_detectar_catalogo_para_base(ss):
    """Importa únicamente NOMBRE y UNIDAD de los 3 catálogos, sin tocar precios."""
    nuevos = {}
    conflictos = {}
    for modalidad, conf in CATALOGOS.items():
        ws = ss.worksheet(conf["hoja"])
        valores = ws.get_all_values(value_render_option="FORMATTED_VALUE")
        encabezados = valores[0] if valores else []
        col_unidad = _indice_encabezado(encabezados, {"UNIDAD", "UNIDAD_VENTA"})
        for fila_n, fila in enumerate(valores[1:], start=2):
            if len(fila) <= conf["producto"]:
                continue
            nombre = str(fila[conf["producto"]]).strip()
            if not nombre:
                continue
            raw = (str(fila[col_unidad]).strip().casefold()
                   if col_unidad is not None and len(fila) > col_unidad else "kg")
            raw = {"": "kg", "g": "kg", "pieza": "pz", "piezas": "pz",
                   "costales": "costal"}.get(raw, raw)
            if raw not in UNIDADES_BASE:
                raise ValueError(f"{conf['hoja']} fila {fila_n}: unidad {raw!r} inválida.")
            unidad = "H87" if raw in ("pz", "costal") else "KGM"
            key = _sat_normalizar_producto(nombre)
            if key in nuevos and nuevos[key][1] != unidad:
                conflictos.setdefault(key, set()).update((nuevos[key][1], unidad))
            else:
                nuevos.setdefault(key, (nombre, unidad))
    return nuevos, conflictos


def _sat_sincronizar_catalogos():
    """Crea Sat si falta y agrega los productos nuevos, nunca pisa claves existentes."""
    import gspread
    ss = _abrir_spreadsheet()
    nuevos, conflictos = _sat_detectar_catalogo_para_base(ss)
    try:
        ws = ss.worksheet(SAT_HOJA)
        valores = ws.get_all_values(value_render_option="FORMATTED_VALUE")
        if not valores or not any(str(v).strip() for v in valores[0]):
            ws.update(range_name="A1:C1", values=[SAT_CABECERAS], value_input_option="RAW")
            valores = [SAT_CABECERAS]
        registros = _sat_parsear_registros(valores)
        creada = False
    except gspread.exceptions.WorksheetNotFound:
        ws = ss.add_worksheet(title=SAT_HOJA, rows=1000, cols=3)
        ws.update(range_name="A1:C1", values=[SAT_CABECERAS], value_input_option="RAW")
        registros = []
        creada = True
    existentes = {r["normalizado"] for r in registros}
    agregar = [[nombre, "", unidad] for key, (nombre, unidad) in nuevos.items()
              if key not in existentes and key not in conflictos]
    if agregar:
        ws.append_rows(agregar, value_input_option="RAW", insert_data_option="INSERT_ROWS")
    # En la columna B se preservan claves de ocho dígitos como TEXTO.
    # El formato se aplica después de insertar, por si la hoja se amplió.
    try:
        ws.format("B:C", {"numberFormat": {"type": "TEXT"}})
    except Exception:
        # La escritura RAW ya preserva las claves como texto.
        # No declarar fallo si los productos ya se insertaron.
        pass
    _sat_leer_base.clear()
    return {"creada": creada, "agregados": len(agregar), "conflictos": {
        nuevos[k][0]: sorted(v) for k, v in conflictos.items()
    }}


def _sat_guardar_cambios(registros_editados, base_original):
    """Escribe exclusivamente B y C, si nadie editó la hoja desde su lectura."""
    import re
    datos_previos = base_original["registros"]
    previos = {r["normalizado"]: r for r in datos_previos}
    if len(registros_editados) != len(datos_previos):
        raise ValueError("Cambió el número de productos. Actualiza desde Sheets.")
    cambios = []
    vistos = set()
    for fila in registros_editados:
        producto = str(fila["Producto"]).strip()
        key = _sat_normalizar_producto(producto)
        if key in vistos or key not in previos:
            raise ValueError("Los nombres de producto no se pueden cambiar aquí. "
                             "Actualiza desde Sheets.")
        vistos.add(key)
        clave = str(fila["Clave SAT"]).strip()
        unidad = str(fila["Unidad"]).strip().upper()
        if clave.casefold() == "nan":
            clave = ""
        if not (clave == "" or re.fullmatch(r"[0-9]{8}", clave)):
            raise ValueError(f"{producto}: la clave SAT debe tener 8 dígitos o quedar vacía.")
        if unidad not in SAT_UNIDADES_VALIDAS:
            raise ValueError(f"{producto}: la unidad debe ser KGM o H87.")
        anterior = previos[key]
        if clave != anterior["clave"] or unidad != anterior["unidad"]:
            cambios.append({"range": f"B{anterior['fila']}:C{anterior['fila']}",
                            "values": [[clave, unidad]]})
    if not cambios:
        return 0
    ss = _abrir_spreadsheet()
    ws = ss.worksheet(SAT_HOJA)
    valores_actuales = ws.get_all_values(value_render_option="FORMATTED_VALUE")
    if _sat_firma_hoja(valores_actuales) != base_original["firma"]:
        raise RuntimeError("Alguien cambió la hoja Sat desde que la abriste. "
                           "Pulsa Actualizar desde Sheets y vuelve a revisar los cambios.")
    # RAW asegura que no se conviertan las claves SAT a números.
    ws.batch_update(cambios, value_input_option="RAW")
    _sat_leer_base.clear()
    return len(cambios)



def _sat_pendientes_del_ticket(pedido, registros_sat):
    """Pide claves solo para los productos del ticket, no para todo el catálogo."""
    pendientes = {}
    for linea in pedido.get("productos", []):
        nombre = str(linea[0]).strip()
        normalizado = _sat_normalizar_producto(nombre)
        esperada = _sat_unidad_venta_a_sat(unidad_visual_linea(linea))
        registro = registros_sat.get(normalizado)
        if registro and registro["unidad"] and registro["unidad"] != esperada:
            # La incongruencia no se corrige silenciosamente cambiando la base.
            continue
        if not registro or not registro["clave"] or not registro["unidad"]:
            pendientes[normalizado] = {
                "producto": nombre,
                "unidad": esperada,
                "clave_actual": str(registro["clave"]) if registro else "",
            }
    return list(pendientes.values())


def _sat_guardar_claves_ticket(pendientes, claves_ingresadas):
    """Guarda A=producto, B=clave, C=unidad directamente en la hoja Sat existente.

    Vuelve a leer Sheets antes de escribir para no sobrescribir una clave que
    otro usuario haya asignado desde que se abrió el formulario. La escritura
    es repetible: si el primer intento sí se guardó, el segundo no duplica filas.
    """
    import re
    datos = {}
    for item in pendientes:
        nombre = str(item["producto"]).strip()
        k = _sat_normalizar_producto(nombre)
        clave = str(claves_ingresadas.get(k, "")).strip()
        unidad = str(item["unidad"]).upper().strip()
        if not re.fullmatch(r"[0-9]{8}", clave):
            raise ValueError(f"{nombre}: escribe los 8 dígitos de la clave SAT.")
        if unidad not in SAT_UNIDADES_VALIDAS:
            raise ValueError(f"{nombre}: unidad fiscal inválida: {unidad}.")
        if k in datos:
            raise ValueError(f"Producto repetido: {nombre}.")
        datos[k] = {"producto": nombre, "clave": clave, "unidad": unidad}
    if not datos:
        return 0

    ss = _abrir_spreadsheet()
    # La hoja ya fue creada por el usuario: no crear otra ni tocar las de precios.
    ws = ss.worksheet(SAT_HOJA)
    valores = ws.get_all_values(value_render_option="FORMATTED_VALUE")
    actuales = _sat_parsear_registros(valores)
    indice = {r["normalizado"]: r for r in actuales}
    actualizaciones, nuevos = [], []
    for k, dato in datos.items():
        anterior = indice.get(k)
        if anterior:
            if anterior["clave"] and anterior["clave"] != dato["clave"]:
                raise RuntimeError(f"{dato['producto']}: otra persona registró la clave "
                                   f"{anterior['clave']}. Actualiza y revisa antes de reemplazarla.")
            if anterior["unidad"] and anterior["unidad"] != dato["unidad"]:
                raise RuntimeError(f"{dato['producto']}: Sat indica {anterior['unidad']} y el ticket "
                                   f"requiere {dato['unidad']}. Revisa la unidad en Sat.")
            if anterior["clave"] != dato["clave"] or anterior["unidad"] != dato["unidad"]:
                actualizaciones.append({"range": f"B{anterior['fila']}:C{anterior['fila']}",
                                        "values": [[dato["clave"], dato["unidad"]]]})
        else:
            nuevos.append([dato["producto"], dato["clave"], dato["unidad"]])

    if actualizaciones:
        ws.batch_update(actualizaciones, value_input_option="RAW")
    if nuevos:
        ws.append_rows(nuevos, value_input_option="RAW", insert_data_option="INSERT_ROWS")

    _sat_leer_base.clear()
    confirmado = _sat_leer_hoja_directo()
    mapa = {r["normalizado"]: r for r in confirmado["registros"]}
    for k, dato in datos.items():
        comprobado = mapa.get(k)
        if not comprobado or (comprobado["clave"], comprobado["unidad"]) != (dato["clave"], dato["unidad"]):
            raise RuntimeError(f"No se pudo verificar el registro de {dato['producto']} en Sat. "
                               "Actualiza desde Sheets antes de intentar guardar otra vez.")
    return len(actualizaciones) + len(nuevos)


def _sat_datos_linea_ticket(linea):
    """Cantidad, precio y gramos salen exclusivamente de la línea del ticket."""
    from decimal import Decimal, ROUND_HALF_UP
    origen = unidad_visual_linea(linea)
    cantidad_original = _sat_decimal(cantidad_linea(linea))
    gramos_ticket = _sat_decimal(linea[1])
    if origen == "g":
        cantidad_sat = gramos_ticket / Decimal("1000")
    elif origen == "kg":
        cantidad_sat = cantidad_original
    elif origen in ("pz", "costal"):
        cantidad_sat = cantidad_original
    else:
        raise ValueError(f"Unidad de ticket desconocida: {origen!r}")
    if cantidad_sat <= 0:
        raise ValueError(f"Cantidad inválida de {linea[0]} en el ticket.")
    if origen in ("pz", "costal") and cantidad_sat != cantidad_sat.to_integral_value():
        raise ValueError(f"{linea[0]}: piezas y costales deben ser enteros.")
    importe = _sat_decimal(linea[3]).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    if importe < 0:
        raise ValueError(f"Importe negativo para {linea[0]}.")
    precio = (importe / cantidad_sat).quantize(Decimal("0.000001"), rounding=ROUND_HALF_UP)
    return {
        "origen": origen,
        "cantidad": cantidad_sat,
        "gramos": gramos_ticket,
        "importe": importe,
        "precio_unitario": precio,
        "unidad_esperada": _sat_unidad_venta_a_sat(origen),
    }

def _sat_exportar_pedido(pedido, registros_sat, retener_isr, permitir_faltantes=False):
    """El JSON toma claves y unidades de Sat!A:C, no del navegador."""
    import json
    import re
    from decimal import Decimal, ROUND_HALF_UP

    centavo = Decimal("0.01")
    conceptos = []
    for i, linea in enumerate(pedido["productos"], 1):
        nombre = str(linea[0]).strip()
        registro = registros_sat.get(_sat_normalizar_producto(nombre))
        if not registro and not permitir_faltantes:
            raise ValueError(f"{nombre}: no está registrado en la hoja Sat.")
        registro = registro or {"clave": "", "unidad": ""}
        clave = str(registro["clave"]).strip()
        unidad_sat = str(registro["unidad"]).strip().upper()
        unidad_origen = unidad_visual_linea(linea)
        unidad_esperada = _sat_unidad_venta_a_sat(unidad_origen)
        falta = not clave or not unidad_sat
        if clave and not re.fullmatch(r"[0-9]{8}", clave):
            raise ValueError(f"{nombre}: clave SAT inválida.")
        if falta and not permitir_faltantes:
            raise ValueError(f"{nombre}: faltan datos en Sat!B:C.")
        if falta:
            unidad_sat = unidad_sat or unidad_esperada
        if unidad_sat != unidad_esperada:
            raise ValueError(f"{nombre}: la hoja Sat indica {unidad_sat or '(vacío)'}, "
                             f"pero esta venta requiere {unidad_esperada}. Revisa Sat!C "
                             "y la unidad del producto en el catálogo. No se exportó.")
        datos_ticket = _sat_datos_linea_ticket(linea)
        cantidad_sat = datos_ticket["cantidad"]
        importe = datos_ticket["importe"]
        valor_unitario = datos_ticket["precio_unitario"]
        calculado = (valor_unitario * cantidad_sat).quantize(
            centavo, rounding=ROUND_HALF_UP)
        if abs(calculado - importe) > centavo:
            raise ValueError(f"{nombre}: diferencia mayor a un centavo al calcular "
                             "el valor unitario. Revisa el precio.")
        fmt = lambda x: format(x, "f")
        conceptos.append({
            "numero": i,
            "descripcion": (f"{nombre} (costal)" if unidad_origen == "costal" else nombre),
            "clave_producto": clave,
            "clave_pendiente": falta,
            "producto_catalogo": nombre,
            "unidad": unidad_sat,
            "cantidad": fmt(cantidad_sat),
            "valor_unitario": fmt(valor_unitario),
            "importe": fmt(importe),
            "unidad_origen": unidad_origen,
        })
    suma = sum((_sat_decimal(x["importe"]) for x in conceptos), Decimal("0"))
    total_pedido = _sat_decimal(pedido["nuevo_total"]).quantize(
        centavo, rounding=ROUND_HALF_UP)
    if suma != total_pedido:
        raise ValueError(f"Diferencia con el ticket: conceptos ${suma} vs pedido ${total_pedido}. "
                         "Revisa descuentos, envíos y cualquier modificación antes de facturar.")
    paquete = {
        "schema": "frutiverdura_sat_v1",
        "pedido": {
            "folio_remision": pedido.get("folio_remision", ""),
            "cliente": pedido["cliente"],
            "fecha_pedido": pedido.get("fecha_custom", ""),
            "total_venta_antes_de_retenciones": format(total_pedido, "f"),
        },
        "impuestos": {
            "objeto_imp": "02",
            "iva_tasa": "0",
            "retencion_isr_tasa": "1.25" if retener_isr else "0",
        },
        "conceptos": conceptos,
    }
    return json.dumps(paquete, indent=2, ensure_ascii=False).encode("utf-8")


# Lecturas compartidas entre sesiones Streamlit: evitan saturar la API de Sheets.
# La caché se invalida al pulsar Actualizar y al emitir una orden al robot.
@st.cache_data(ttl=35, show_spinner=False)
def _sat_historial_control_cache():
    return sat_cola.recientes(_abrir_spreadsheet(), maximo=2**31-1)


@st.cache_data(ttl=15, show_spinner=False)
def _sat_estado_control_cache(id_trabajo):
    return sat_cola.consultar(_abrir_spreadsheet(), id_trabajo)


@st.cache_data(ttl=60, show_spinner=False)
def _sat_vista_control_cache(id_trabajo):
    return sat_cola.consultar_vista(_abrir_spreadsheet(), id_trabajo)


@st.cache_data(ttl=45, show_spinner=False)
def _sat_pdf_previa_control_cache(id_trabajo):
    return sat_cola.consultar_pdf_previa(_abrir_spreadsheet(), id_trabajo)


@st.cache_data(ttl=90, show_spinner=False)
def _sat_archivos_control_cache(id_trabajo):
    return sat_cola.consultar_archivos(_abrir_spreadsheet(), id_trabajo)


def _sat_limpiar_cache_control():
    _sat_historial_control_cache.clear()
    _sat_estado_control_cache.clear()
    _sat_vista_control_cache.clear()
    _sat_pdf_previa_control_cache.clear()
    _sat_archivos_control_cache.clear()


with tab_sat:
    _sat_resumen = st.container()
    _sat_alertas = st.container()
    _seguimiento, _preparar, _productos, _ajustes = _pestanas_v81(
        ["Seguimiento", "Nueva factura", "Productos", "Ajustes"],
        _rutas_sat.get(_ruta_sat) if st.session_state.get("sat_puente_autorizado") else "Seguimiento"
    )
    with _seguimiento:
        try:
            _pin_sat = str(st.secrets.get("sat_access_pin", ""))
        except Exception:
            _pin_sat = ""
        try:
            _pin_timbrado = str(st.secrets.get("sat_timbrado_pin", ""))
        except Exception:
            _pin_timbrado = ""
        if not _pin_sat:
            st.error("Configura sat_access_pin en los Secrets de Streamlit para usar el robot.")
        elif not st.session_state.get("sat_puente_autorizado", False):
            with st.form("sat_acceso_control_remoto"):
                _pin_introducido = st.text_input("Clave para controlar el robot SAT", type="password")
                _acceder = st.form_submit_button("Desbloquear control SAT")
            if _acceder:
                if hmac.compare_digest(_pin_introducido, _pin_sat):
                    st.session_state["sat_puente_autorizado"] = True
                    _sat_limpiar_cache_control(); st.rerun()
                else:
                    st.error("Clave de acceso incorrecta")
        else:
            _actualizar_sat, _cerrar_sat = st.columns([2, 1])
            if _cerrar_sat.button("Bloquear control", key="sat_volver_a_bloquear", use_container_width=True,
                                  help="Cierra el acceso en esta sesión. La captura en el equipo continúa."):
                st.session_state["sat_puente_autorizado"] = False
                _sat_limpiar_cache_control()
                st.rerun()
            with _ajustes:
                with st.expander("Comandos de WhatsApp · agentes V8.1"):
                    st.write("Usa !resumen, !facturas o !factura ID. Para un trabajo activo usa !vista ID, !pausar ID, !reanudar ID o !recuperar ID. Para los documentos usa !archivos ID.")
                    st.caption("!cliente, !nueva y !productos abren la app. !reenviar ID CONFIRMAR reenvía al grupo CA los archivos oficiales recuperados. !clave usa el ID de pregunta. La autorización para sellar, los datos del cliente y el borrado se confirman fuera del grupo.")
                st.markdown("**Equipos y prioridad**")
                try:
                    _ss_ag = _abrir_spreadsheet()
                    _agentes = sat_coord.estado(_ss_ag)
                    _bloqueo = sat_coord.bloqueo(_ss_ag)
                    _activos = sum(bool(a["active"]) for a in _agentes)
                    _sat_resumen.markdown(
                        f"**{_activos} de {len(_agentes)} equipos en línea** · "
                        + ("Hay una reserva" if _bloqueo else "Sin reserva activa")
                    )
                    for _ag in _agentes:
                        with st.container():
                            st.markdown(f"**{_ag['name']}** · Prioridad {_ag['priority']} · " + ("Disponible / conectado" if _ag['active'] else ("Sin señal reciente" if _ag['instance'] else "Aún no instalado")))
                            if _ag['active']: st.caption(_ag['state'] + (" · " + _ag['job'][:8] if _ag['job'] else ""))
                            st.caption("WhatsApp: " + (_ag['wa'] or "Sin información"))
                    st.caption("Asignación automática por prioridad. Un agente que ya inició conserva el trabajo.")
                    if _bloqueo:
                        _sat_alertas.info(f"Trabajo reservado: {_bloqueo['job'][:8]} · {_bloqueo['role']}")
                        if not any(a['active'] and a['role']==_bloqueo['role'] and a['instance']==_bloqueo['instance'] for a in _agentes):
                            _sat_alertas.warning("El propietario no reporta actividad. Por seguridad no se retomará ni se liberará automáticamente. Detén todos los agentes y verifica en SAT antes de liberar el bloqueo.")
                    st.divider()
                    st.markdown("**Avisos de WhatsApp**")
                    _cfg_wa = sat_coord.config(_ss_ag)
                    with st.form("sat_config_wa"):
                        _wa_on=st.checkbox("Activar mensajes por WhatsApp",value=bool(_cfg_wa.get('enabled')))
                        _wa_tipo=st.radio("Tipo de destinatario",["number","group"],index=1 if _cfg_wa.get('destination_type')=='group' else 0,format_func=lambda t: "Grupo de WhatsApp" if t=='group' else "Número telefónico")
                        _wa_num=st.text_input("Número destinatario internacional (solo dígitos; si elegiste número)",value=_cfg_wa.get('number',''))
                        _wa_grupo=st.text_input("Nombre exacto del grupo (si elegiste grupo)",value=_cfg_wa.get('group',''))
                        st.caption("Usa un nombre único y una cuenta que pertenezca al grupo. Solo se enviará al tipo de destinatario seleccionado.")
                        _wa_replies=st.checkbox("Aceptar respuestas a preguntas SAT desde el grupo (Diego e Iván)",value=_cfg_wa.get("replies",False))
                        st.caption("Respuestas numeradas con código único. Solo se aceptan remitentes cuyo teléfono se pueda verificar. Los datos fiscales del receptor y el timbrado permanecen en la app.")
                        _wa_remote=st.checkbox("Permitir comandos de estado, vista y recuperación en el grupo (incluye reinicio donde esté disponible)",value=_cfg_wa.get("remote",False))
                        st.caption("Reinicio del equipo conectado si está libre o en Vista Previa, previa verificación del borrador SAT. Nunca durante captura o timbrado. Ejemplo: !reiniciar DIEGO-MAC")
                        _wa_events=st.multiselect("Eventos a notificar",list(sat_coord.EVENTOS),default=[e for e in _cfg_wa.get('events',[]) if e in sat_coord.EVENTOS],format_func=lambda e:sat_coord.EVENTOS[e])
                        if st.form_submit_button("Guardar configuración WhatsApp"):
                            sat_coord.guardar_config(_ss_ag,{'enabled':_wa_on,'destination_type':_wa_tipo,'number':_wa_num.strip(),'group':_wa_grupo.strip(),'events':_wa_events,'replies':_wa_replies,'remote':_wa_remote})
                            st.success("Configuración guardada. Se aplicará en el próximo ciclo del agente.")
                    st.caption("Los archivos fiscales se limitan al grupo CA configurado. Los avisos usan mensajes conversacionales del agente identificado por equipo y propietario. Selecciona Captura iniciada para recibir el saludo inicial. WhatsApp Web no es obligatorio para facturar. La entrega no se garantiza.")
                except Exception as _err_ag:
                    _sat_alertas.warning(f"Panel de agentes no disponible: {_err_ag}. El control SAT continúa.")
            if _actualizar_sat.button("Actualizar estado", key="sat_control_remoto_refrescar", use_container_width=True):
                _sat_limpiar_cache_control(); st.rerun()
            try:
                _historial_sat = _sat_historial_control_cache()
            except Exception as _exc:
                _historial_sat = []
                st.warning(f"No se pudo consultar Sat_Cola: {_exc}")
            if st.session_state.pop("sat_mostrar_nuevo",False):
                st.session_state.pop("busca_sat_v81",None)
                st.session_state.pop("sat_control_remoto_trabajo",None)
            if "busca_sat_v81" not in st.session_state and _ruta_sat=="seguimiento":
                _ref_url = str(st.query_params.get("ref",""))
                if re.fullmatch("[a-fA-F0-9]{12}",_ref_url):
                    st.session_state["busca_sat_v81"] = _ref_url
            _busca_sat = st.text_input("Buscar solicitud", placeholder="ID, cliente, folio, estado o fecha CDMX", key="busca_sat_v81")
            _historial_sat = _solicitudes_filtradas(_historial_sat, _busca_sat)
            if _busca_sat and not _historial_sat:
                st.info("No hay coincidencias. Borra el filtro para ver todas las solicitudes.")
            elif not _historial_sat:
                st.info("Sin solicitudes disponibles en este momento. Si hubo un error 429, espera un minuto y pulsa Actualizar estado.")
            else:
                _por_id = {r["id"]: r for r in _historial_sat}
                _ids_sat = list(_por_id)
                if len(_por_id)!=len(_historial_sat):
                    st.error("Hay identificadores duplicados. Revisa Sat_Cola antes de continuar.")
                    st.stop()
                def _etiqueta_solicitud(jid):
                    h = _por_id[jid]
                    return f"{jid[:12]} · {h['folio'] or h['cliente']} · {h['estado']} · {_fecha_solicitud_mx(h['creado'])}"
                _id_act_sat = st.session_state.get("sat_puente_trabajo")
                if _id_act_sat not in _ids_sat:
                    _id_act_sat = _ids_sat[0]
                _id_act_sat = st.selectbox(
                    "Selecciona una solicitud", _ids_sat,
                    index=_ids_sat.index(_id_act_sat),
                    format_func=_etiqueta_solicitud,
                    key="sat_control_remoto_trabajo",
                )
                st.session_state["sat_puente_trabajo"] = _id_act_sat
                try:
                    _estado_sat = _sat_estado_control_cache(_id_act_sat)
                    _panel_solicitud_v81(_estado_sat, _id_act_sat)
                    if _estado_sat["estado"]=="ERROR_PAUSADO" and _estado_sat["paso"]=="PDF Vista Previa":
                        st.warning("Problema al obtener o verificar el PDF. No repitas el guardado ni autorices el sellado.")
                    if _estado_sat["estado"] == "PREGUNTA_SAT":
                        _sat_alertas.warning("El SAT necesita una respuesta. Abre Seguimiento.")
                    elif _estado_sat["estado"] == "REVISION_MOVIL":
                        _sat_alertas.info("Vista previa disponible en Seguimiento. Revisa los datos antes de autorizar.")
                    st.write(f"**Estado:** {_estado_sat['estado']}")
                    if _estado_sat["paso"]:
                        st.caption(f"Paso: {_estado_sat['paso']}")
                    if _estado_sat["mensaje"]:
                        st.info(_estado_sat["mensaje"])
                    if _estado_sat["comando"]:
                        st.caption(f"Esperando respuesta del agente: {_estado_sat['comando']}")

                    # La captura del SAT es distinta del ticket calculado localmente.
                    # La contraseña de timbrado se verifica EXCLUSIVAMENTE en Streamlit.
                    _vista_sat = None
                    if _estado_sat["estado"] in ("REVISION_MOVIL", "RESULTADO_SELLO", "FINALIZADO", "FINALIZADO_PDF_PENDIENTE", "CERRADO_SIN_XML", "BORRADOR_GUARDADO_REINICIO", "CERRADO_SIN_BORRAR", "VISTA_PAUSADA", "CANCELACION_NO_CONFIRMADA"):
                        st.markdown("#### Vista previa del SAT")
                        try:
                            _vista_sat = _sat_vista_control_cache(_id_act_sat)
                        except Exception as exc:
                            st.warning(f"Todavía no se pudo consultar la vista previa: {exc}")
                        if _vista_sat:
                            st.caption("Captura real del navegador SAT, obtenida: " + _vista_sat["fecha"])
                            st.image(_vista_sat["jpeg"], caption="Pantalla del SAT. Amplía la imagen para revisar los datos.", use_container_width=True)
                            with st.expander("Texto visible en el SAT", expanded=False):
                                st.text(_vista_sat["texto"])
                        else:
                            st.warning("La vista SAT no está disponible. No se puede autorizar un timbrado sin revisarla.")
                        if _estado_sat["estado"] in ("REVISION_MOVIL", "RESULTADO_SELLO"):
                            if st.button("🔄 Actualizar captura real del SAT",
                                key=f"sat_actualizar_vista_{_id_act_sat}",
                                disabled=bool(_estado_sat["comando"]),use_container_width=True):
                                try:
                                    sat_cola.enviar_comando(_abrir_spreadsheet(), _id_act_sat, "ACTUALIZAR_VISTA")
                                    _sat_limpiar_cache_control(); st.rerun()
                                except Exception as exc: st.error(str(exc))
                        # PDF original descargado al pulsar Vista Previa en el SAT.
                        # Distinto del PDF oficial posterior al timbrado.
                        _pdf_previa = None
                        if _estado_sat["estado"] in ("REVISION_MOVIL", "RESULTADO_SELLO", "FINALIZADO", "FINALIZADO_PDF_PENDIENTE", "BORRADOR_GUARDADO_REINICIO", "CERRADO_SIN_BORRAR", "VISTA_PAUSADA", "CANCELACION_NO_CONFIRMADA"):
                            try:
                                _pdf_previa = _sat_pdf_previa_control_cache(_id_act_sat)
                            except Exception as exc:
                                st.warning(f"No pude consultar el PDF de borrador: {exc}")
                            if _pdf_previa:
                                st.markdown("**PDF original de Vista Previa del SAT (sin timbrar)**")
                                st.caption("Descargado por el robot. Si el SAT no indicó .pdf, se corrigió el nombre. No es el CFDI oficial emitido.")
                                try:
                                    if hasattr(st, 'pdf'):
                                        st.pdf(_pdf_previa['bytes'], height=650, key=f"pdf_previa_{_id_act_sat}")
                                except Exception as exc:
                                    st.info('El visor PDF no está disponible aquí; abre el documento con el botón de descarga.')
                                st.download_button(
                                    '📄 Abrir / descargar PDF de Vista Previa',
                                    data=_pdf_previa['bytes'], file_name='Vista_Previa_SAT.pdf',
                                    mime='application/pdf', key=f'pdf_sat_real_{_id_act_sat}',
                                    use_container_width=True)
                            else:
                                st.warning('El PDF original de Vista Previa aún no está disponible. No se habilita Sellar.')
                        if _estado_sat["estado"] == "REVISION_MOVIL":
                            st.markdown("#### Sellar factura (solo después de Guardar y Vista Previa)")
                            st.caption("El robot pulsó Guardar y Vista Previa antes de habilitar Sellar. Verifica RFC, razón social, CP, régimen fiscal, conceptos, impuestos y total. "
                                       "La clave de timbrado es distinta de la clave para iniciar la captura. "
                                       "La misma clave debe haberse configurado UNA VEZ en el agente del equipo activo.")
                            if not _pin_timbrado:
                                st.error("Falta sat_timbrado_pin en Streamlit Secrets. No se permite timbrar.")
                            elif len(_pin_timbrado) < 16:
                                st.error("sat_timbrado_pin debe tener al menos 16 caracteres.")
                            elif hmac.compare_digest(_pin_timbrado, _pin_sat):
                                st.error("La contraseña de timbrado NO puede ser igual a sat_access_pin.")
                            elif _vista_sat and _pdf_previa:
                                with st.form(f"sat_confirmar_timbrado_{_id_act_sat}_{_vista_sat['hash']}_{_pdf_previa['hash']}", clear_on_submit=True):
                                    _comprobado = st.checkbox("Revisé la vista previa real del SAT y verifico que todos los datos son correctos")
                                    _clave_sellado = st.text_input("Segunda contraseña: autorización de timbrado", type="password")
                                    _confirmacion_sellado = st.text_input("Escribe SELLAR para confirmar")
                                    _autorizar = st.form_submit_button(
                                        "🔐 SELLAR factura con segunda contraseña", type="primary",
                                        disabled=bool(_estado_sat["comando"]), use_container_width=True)
                                if _autorizar:
                                    if not _comprobado:
                                        st.error("Primero debes marcar que revisaste la factura.")
                                    elif not hmac.compare_digest(_clave_sellado, _pin_timbrado):
                                        st.error("Contraseña exclusiva de timbrado incorrecta. No se envió ninguna orden.")
                                    elif _confirmacion_sellado.strip().upper() != "SELLAR":
                                        st.error("Escribe SELLAR para autorizar la emisión.")
                                    else:
                                        try:
                                            _ss_sellado = _abrir_spreadsheet()
                                            _actual_pdf = sat_cola.consultar_pdf_previa(_ss_sellado, _id_act_sat)
                                            if not _actual_pdf or _actual_pdf["hash"] != _pdf_previa["hash"]:
                                                _sat_limpiar_cache_control()
                                                raise ValueError("El PDF cambió. Actualiza y revisa el documento de nuevo.")
                                            sat_cola.enviar_comando(
                                                _ss_sellado, _id_act_sat, "TIMBRAR",
                                                vista_hash=_vista_sat["hash"], confirmacion="TIMBRAR",
                                                firma=sat_cola.firmar_timbrado(
                                                    sat_cola.derivar_clave_timbrado(_pin_timbrado),
                                                    _id_act_sat, _vista_sat["hash"]))
                                            st.success("Autorización enviada. El robot realizará un único intento de sellado.")
                                            _sat_limpiar_cache_control(); st.rerun()
                                        except Exception as exc:
                                            st.error(f"No se autorizó el timbrado: {exc}")
                        if _estado_sat["estado"] in ("RESULTADO_SELLO", "FINALIZADO", "FINALIZADO_PDF_PENDIENTE", "CERRADO_SIN_XML"):
                            st.markdown("#### XML y PDF de la factura")
                            if _estado_sat["estado"] == "RESULTADO_SELLO":
                                if st.button("📥 Volver a intentar recuperar XML y PDF (sin volver a timbrar)",
                                        key=f"sat_recuperar_docs_{_id_act_sat}",
                                        disabled=bool(_estado_sat["comando"]), use_container_width=True):
                                    try:
                                        sat_cola.enviar_comando(_abrir_spreadsheet(), _id_act_sat, "RECUPERAR_ARCHIVOS")
                                        _sat_limpiar_cache_control(); st.rerun()
                                    except Exception as exc: st.error(str(exc))
                            try:
                                _archivos_sat = _sat_archivos_control_cache(_id_act_sat)
                            except Exception as exc:
                                st.error(f"No pude consultar los documentos fiscales: {exc}")
                                _archivos_sat = {}
                            if "XML" in _archivos_sat:
                                st.success("XML timbrado disponible. UUID: " + _archivos_sat["XML"]["uuid"])
                            else:
                                st.warning("No hay XML timbrado recuperado. No consideres confirmada la emisión.")
                            _entregar_documentos(_archivos_sat, _id_act_sat)
                            _colxml, _colpdf = st.columns(2)
                            for _col,_tipo,_mime in ((_colxml,"XML","application/xml"),(_colpdf,"PDF","application/pdf")):
                                with _col:
                                    if _tipo in _archivos_sat:
                                        _arc = _archivos_sat[_tipo]
                                        st.download_button(
                                            f"📥 Descargar {_tipo} oficial",
                                            data=_arc["bytes"], file_name=_arc["nombre"],
                                            mime=_mime, key=f"sat_desc_{_id_act_sat}_{_tipo}",
                                            use_container_width=True)
                                    else:
                                        st.info(f"{_tipo} todavía no disponible desde el SAT")
                            st.caption("Los documentos descargados desde el SAT también se guardan automáticamente "
                                "en una carpeta nueva del Escritorio del equipo activo, con nombre del cliente y fecha. "
                                "Si facturas varias veces al mismo cliente en el día, se agrega (2), (3), etc. "
                                "La transferencia a la app usa Sat_Archivos. No se generan comprobantes simulados.")

                    _preg_sat = _estado_sat.get("pregunta")
                    if _estado_sat["estado"] == "PREGUNTA_SAT" and _preg_sat:
                        st.markdown(f"#### {_preg_sat['titulo']}")
                        _concepto_pregunta = _preg_sat.get("concepto")
                        if isinstance(_concepto_pregunta, dict) and _concepto_pregunta.get("descripcion"):
                            st.info(
                                f"**Producto del ticket ({_concepto_pregunta.get('indice', '?')}/"
                                f"{_concepto_pregunta.get('total', '?')}):** "
                                f"{_concepto_pregunta['descripcion']}  |  "
                                f"**Cantidad:** {_concepto_pregunta.get('cantidad', '')} "
                                f"{_concepto_pregunta.get('unidad', '')}  |  "
                                f"**Clave SAT buscada:** {_concepto_pregunta.get('clave_producto', '')}"
                            )
                        if _preg_sat.get("ayuda"):
                            st.caption(_preg_sat["ayuda"])
                        _op_sat = _preg_sat.get("opciones", [])
                        _qid = _preg_sat["id"]
                        _tipo = _preg_sat["tipo"]
                        _bloqueado = bool(_estado_sat["comando"])
                        _operacion_sat = None
                        _valor_sat = ""
                        with st.form(f"sat_responder_{_id_act_sat}_{_qid}"):
                            if _tipo in ("seleccion", "autocompletar"):
                                if _op_sat:
                                    _seleccion_sat = st.selectbox(
                                        "Opciones que encontró el robot en el SAT", _op_sat)
                                    _elegir_sat = st.form_submit_button(
                                        "✅ Elegir esta opción y continuar", disabled=_bloqueado,
                                        use_container_width=True)
                                else:
                                    st.warning("El SAT no mostró opciones con la búsqueda actual.")
                                    _elegir_sat = False
                                    _seleccion_sat = ""
                                _buscar_sat = st.text_input(
                                    "Buscar otras opciones en el SAT", value="",
                                    placeholder="Por ejemplo: efectivo, Peso, RFC o Personas Morales")
                                _hacer_busqueda = st.form_submit_button(
                                    "🔎 Buscar en el SAT", disabled=_bloqueado,
                                    use_container_width=True)
                                # Receptor no registrado: elegir Otro en el SAT y
                                # preguntar sus cuatro datos obligatorios después.
                                if _preg_sat.get("campo") == "rfc":
                                    _seleccionar_otro_sat = st.form_submit_button(
                                        "➕ No aparece mi cliente: elegir Otro",
                                        disabled=_bloqueado, use_container_width=True)
                                else:
                                    _seleccionar_otro_sat = False
                                _enviar_directo_sat = False
                                _directo_sat = ""
                                if _hacer_busqueda:
                                    _operacion_sat, _valor_sat = "buscar", _buscar_sat
                                elif _elegir_sat:
                                    _operacion_sat, _valor_sat = "seleccionar", _seleccion_sat
                                elif _seleccionar_otro_sat:
                                    _operacion_sat, _valor_sat = "otro", "Otro"
                            elif _tipo == "texto":
                                _dato_sat = st.text_input(
                                    "Tu respuesta", placeholder="Escribe el dato solicitado",
                                    max_chars=40,
                                )
                                if st.form_submit_button("✅ Enviar y continuar", disabled=_bloqueado,
                                                         use_container_width=True):
                                    _operacion_sat, _valor_sat = "escribir", _dato_sat
                            else:
                                st.error("El robot solicitó un tipo de dato no reconocido")
                            if st.form_submit_button("⚠️ No encuentro la opción, pausar para revisar",
                                                     disabled=_bloqueado, use_container_width=True):
                                _operacion_sat, _valor_sat = "revisar", ""
                        if _operacion_sat:
                            try:
                                sat_cola.enviar_respuesta(
                                    _abrir_spreadsheet(), _id_act_sat, _qid, _operacion_sat, _valor_sat)
                                _sat_limpiar_cache_control(); st.rerun()
                            except Exception as _exc:
                                st.error(f"No se pudo enviar la respuesta: {_exc}")
                        st.caption("Si no aparece la pregunta siguiente, pulsa Actualizar estado.")
                    else:
                        _controles_sat = {
                            "DATOS_RECEPTOR": [
                                ("CONTINUAR", "✅ Revisé los datos generales, capturar productos")],
                            "ERROR_PAUSADO": [
                                ("REINTENTAR", "🔁 Reintentar este paso"),
                                ("OMITIR_PASO", "✅ Ya corregí este campo directamente en el SAT"),
                                ("GUARDADO", "📋 Ya guardé este concepto")],
                            "REVISION_MOVIL": [("CERRAR", "🗑️ Cancelar: borrar borrador SAT y cerrar navegador")],
                            "CANCELACION_NO_CONFIRMADA": [
                                ("REINTENTAR_BORRADO", "🔁 Volver a comprobar y borrar el borrador SAT"),
                                ("CERRAR_SIN_BORRAR", "Cerrar navegador SIN borrar el borrador del SAT")],
                            "RESULTADO_SELLO": [("CERRAR", "Cerrar navegador después de revisar el resultado")],
                            "REVISION_SAT": [("CERRAR", "Cerrar navegador después de revisar y timbrar")],
                            "ERROR_GRAVE": [("CERRAR", "Cerrar navegador tras revisar error")],
                        }
                        if _estado_sat["estado"]=="ERROR_PAUSADO" and _estado_sat["paso"]=="PDF Vista Previa":
                            _controles_sat["ERROR_PAUSADO"] = [] if "no se enviará otro sellado" in _estado_sat["mensaje"] else [("REINTENTAR","Volver a abrir PDF sin guardar de nuevo")]
                        for _com_sat, _etq_sat in _controles_sat.get(_estado_sat["estado"], []):
                            if _com_sat == "GUARDADO" and "Concepto " not in _estado_sat.get("paso", ""):
                                continue
                            if (_com_sat == "CERRAR" and _estado_sat["estado"]=="REVISION_MOVIL") or _com_sat=="REINTENTAR_BORRADO":
                                with st.expander("Eliminar este borrador sin timbrar"):
                                    _confirmar_id = st.text_input(f"Para eliminar el borrador escribe BORRAR {_id_act_sat[:12]}", key="borrar_"+_id_act_sat+_com_sat)
                                if _confirmar_id.strip() != "BORRAR "+_id_act_sat[:12]:
                                    continue
                            if st.button(_etq_sat, key=f"sat_control_{_id_act_sat}_{_com_sat}",
                                         disabled=bool(_estado_sat["comando"]), use_container_width=True):
                                try:
                                    _ss_cmd = _abrir_spreadsheet()
                                    _ahora_sat = sat_cola.consultar(_ss_cmd, _id_act_sat)
                                    if _ahora_sat["estado"] != _estado_sat["estado"] or _ahora_sat["actualizado"] != _estado_sat["actualizado"]:
                                        raise ValueError("Cambió la solicitud. Actualiza su estado antes de continuar.")
                                    sat_cola.enviar_comando(_ss_cmd, _id_act_sat, _com_sat)
                                    _sat_limpiar_cache_control(); st.rerun()
                                except Exception as _exc:
                                    st.error(f"No se pudo enviar el comando: {_exc}")
                    if _estado_sat["estado"] == "PENDIENTE":
                        st.caption("El robot aún no recoge el trabajo. Revisa que Windows o Mac y su agente estén activos.")
                except Exception as _exc:
                    st.error(f"No se pudo controlar la factura: {_exc}")


    if not st.session_state.get("sat_puente_autorizado", False) or not _pin_sat:
        _ajustes.info("Desbloquea el control en Seguimiento para configurar equipos y WhatsApp.")

    with _productos:
        col_sync_sat, col_refresh_sat = st.columns(2)
        with col_sync_sat:
            sincronizar_sat = st.button("➕ Sincronizar productos nuevos en Sat", use_container_width=True,
                                       help="Agrega productos nuevos de los catálogos sin modificar las claves ya guardadas.")
        with col_refresh_sat:
            refrescar_sat = st.button("🔄 Actualizar desde Sheets", use_container_width=True)
        if sincronizar_sat:
            try:
                with st.spinner('Sincronizando productos con la hoja Sat...'):
                    resultado_sync = _sat_sincronizar_catalogos()
                st.session_state["sat_ultimo_sync"] = resultado_sync
                st.rerun()
            except Exception as exc:
                st.error(f"No se pudo sincronizar la hoja Sat: {exc}")
        if refrescar_sat:
            _sat_leer_base.clear()
            st.rerun()

        resultado_sync = st.session_state.pop("sat_ultimo_sync", None)
        if resultado_sync:
            st.success(f'Hoja Sat sincronizada. Productos agregados: {resultado_sync["agregados"]}. '
                       'Las claves existentes se conservaron.')
            if resultado_sync["conflictos"]:
                st.warning('Hay productos con el mismo nombre, pero distinta unidad entre catálogos. '
                           'No se agregaron automáticamente: ' + ', '.join(resultado_sync['conflictos']))
                st.caption('Distingue esos productos por presentación en el catálogo para asignarles '
                           'claves y unidades sin confundir KGM con H87.')

    try:
        sat_base = _sat_leer_base()
        sat_registros = {r["normalizado"]: r for r in sat_base["registros"]}
        sat_listo = True
    except Exception as exc:
        # Fallar cerrado: no exportar con datos fiscales desactualizados o inventados.
        sat_base, sat_registros, sat_listo = None, {}, False
        st.warning(f"La base Sat no está disponible: {exc}")
        st.info('Comprueba la pestaña Sat en Catálogos y pulsa Actualizar desde Sheets en Productos.')

    if not sat_listo:
        _preparar.warning("No se pudo leer la base fiscal. Actualiza los datos en Productos.")
    with _productos:
        if sat_listo:
            total_sat = len(sat_base["registros"])
            validados_sat = sum(1 for r in sat_base["registros"]
                               if len(r["clave"]) == 8 and r["unidad"] in SAT_UNIDADES_VALIDAS)
            st.caption(f"Base Sat: {total_sat} productos | {validados_sat} con clave y unidad | "
                       f"{total_sat - validados_sat} pendientes")
            st.caption("La hoja Sat guarda producto (A), clave (B), unidad (C) y opción automática (F). Los certificados permanecen en el equipo activo.")
            with st.expander("✏️ Administrar claves y unidades de la hoja Sat", expanded=total_sat < 12):
                st.caption('Los cambios se guardan **solo** al pulsar Guardar. '
                           'KGM = kilogramo; H87 = pieza, incluyendo costales. '
                           'La clave debe ser de 8 dígitos; puedes dejarla vacía hasta verificarla.')
                tabla_base = pd.DataFrame([{
                    "Producto": r["producto"], "Clave SAT": r["clave"], "Unidad": r["unidad"]
                } for r in sat_base["registros"]], columns=["Producto", "Clave SAT", "Unidad"])
                editor_base = st.data_editor(
                    tabla_base, hide_index=True, use_container_width=True,
                    disabled=["Producto"], num_rows="fixed",
                    column_config={
                        "Producto": st.column_config.TextColumn("Producto"),
                        "Clave SAT": st.column_config.TextColumn("Clave SAT (8 dígitos)"),
                        "Unidad": st.column_config.SelectboxColumn("Unidad", options=list(SAT_UNIDADES_VALIDAS)),
                    },
                    key=f"sat_base_editor_{sat_base['firma'][:16]}",
                )
                if st.button("💾 Guardar cambios en hoja Sat", type="primary", use_container_width=True):
                    try:
                        with st.spinner('Guardando en Google Sheets...'):
                            n_guardados = _sat_guardar_cambios(
                                editor_base.to_dict(orient="records"), sat_base)
                        st.session_state["sat_guardados_aviso"] = n_guardados
                        st.rerun()
                    except Exception as exc:
                        st.error(f"No se guardaron los cambios: {exc}")
                if st.session_state.get("sat_guardados_aviso") is not None:
                    st.success(f"Registros actualizados en Sat: {st.session_state.pop('sat_guardados_aviso')}")


    with _preparar:
        if _pin_sat and st.session_state.get("sat_puente_autorizado", False):
            _form_cliente_sat()
        if sat_listo:
            st.markdown("**Preparar factura**")
            st.caption("Revisa el cliente y los productos antes de iniciar la captura.")
            facturables = [(i, p) for i, p in enumerate(st.session_state.pedidos)
                          if p.get("tipo") == "factura" and p.get("productos")]
            if not facturables:
                st.info("Primero genera un pedido desde la pestaña Factura.")
            else:
                indices = [i for i, _ in facturables]
                indice_pedido_sat = st.selectbox(
                    "Selecciona el pedido a facturar", indices,
                    format_func=lambda i: (
                        f"{st.session_state.pedidos[i].get('folio_remision','Pedido '+str(i+1))} · "
                        f"{st.session_state.pedidos[i]['cliente']} · "
                        f"${st.session_state.pedidos[i]['nuevo_total']:,.2f}"
                    ), key="sat_indice_pedido",
                )
                pedido_sat = st.session_state.pedidos[indice_pedido_sat]
                pedido_sat.setdefault("_ui_id", uuid4().hex)
                st.write(f"**Cliente:** {pedido_sat['cliente']}")
                st.write(f"**Venta base para facturar:** ${pedido_sat['nuevo_total']:,.2f}")
                st.markdown("#### Datos fiscales del cliente")
                st.caption("El nombre del ticket puede ser diferente a la razón social fiscal. "
                           "Elige siempre el RFC que recibirá esta factura. Los datos se cargan "
                           "desde Sheets y el robot usa 'Otro' si no está en los receptores del SAT.")
                _cf_actualizar = st.button("🔄 Actualizar Clientes_Factura desde Sheets",
                                          key="sat_actualizar_clientes", use_container_width=True)
                if _cf_actualizar:
                    _cf_leer_base.clear()
                    st.rerun()
                registro_cliente_sat = None
                error_cliente_sat = ""
                try:
                    clientes_fiscales = _cf_leer_base()
                    if not clientes_fiscales:
                        error_cliente_sat = ("La hoja Clientes_Factura está creada pero sin clientes. "
                                             "Agrega una fila completa en Sheets y pulsa Actualizar.")
                    else:
                        # Preguntar expresamente en CADA pedido, sin inferir por el nombre
                        # del ticket. Las opciones identifican al receptor por RFC y razón social.
                        opciones_fiscales = [None] + list(range(len(clientes_fiscales)))
                        _cf_key = f"sat_cliente_fiscal_{pedido_sat['_ui_id']}_{_cf_version_clientes(clientes_fiscales)}"
                        seleccionado_fiscal = st.selectbox(
                            "¿A qué RFC deseas emitir esta factura?", opciones_fiscales,
                            format_func=lambda i: (
                                "Selecciona razón social y RFC (obligatorio)" if i is None else
                                f"{clientes_fiscales[i]['nombre_razon_social']}  |  "
                                f"{clientes_fiscales[i]['rfc']}  |  "
                                f"{clientes_fiscales[i]['cliente']}"
                            ),
                            index=0, key=_cf_key,
                            help="El nombre del ticket puede ser distinto al del receptor fiscal. "
                                 "Elige expresamente el RFC; la app no supone ninguno.",
                        )
                        registro_cliente_sat = (clientes_fiscales[seleccionado_fiscal]
                                                if seleccionado_fiscal is not None else None)
                        if registro_cliente_sat:
                            st.dataframe(pd.DataFrame([{
                                "RFC": registro_cliente_sat["rfc"],
                                "Razón social": registro_cliente_sat["nombre_razon_social"],
                                "Código postal": registro_cliente_sat["codigo_postal"],
                                "Régimen fiscal": registro_cliente_sat["regimen_fiscal"],
                                "Forma de pago": registro_cliente_sat["forma_pago"],
                                "Método de pago": registro_cliente_sat["metodo_pago"],
                                "Moneda": "MXN",
                                "Uso del CFDI": registro_cliente_sat["uso_cfdi"],
                            }]), hide_index=True, use_container_width=True)
                            if registro_cliente_sat["errores"]:
                                error_cliente_sat = ("Clientes_Factura fila " +
                                    str(registro_cliente_sat["fila"]) + ": " +
                                    "; ".join(registro_cliente_sat["errores"]))
                        else:
                            error_cliente_sat = "Elige el cliente fiscal antes de iniciar la factura."
                except Exception as exc:
                    error_cliente_sat = f"No pude leer Clientes_Factura: {exc}"
                if error_cliente_sat:
                    st.warning(error_cliente_sat)
                st.caption("Usa Registrar cliente fiscal para un receptor nuevo. Si cambiaste los datos en Sheets, actualiza antes de elegirlo.")
                tabla_factura = []
                pendientes = [error_cliente_sat] if error_cliente_sat else []
                for linea in pedido_sat["productos"]:
                    nombre = str(linea[0]).strip()
                    dato_ticket = _sat_datos_linea_ticket(linea)
                    esperada = dato_ticket["unidad_esperada"]
                    origen = dato_ticket["origen"]
                    reg = sat_registros.get(_sat_normalizar_producto(nombre))
                    clave = str(reg["clave"]) if reg else ""
                    unidad = str(reg["unidad"]) if reg else ""
                    if not reg:
                        pendientes.append(f"{nombre}: no registrado en Sat")
                    elif len(clave) != 8:
                        pendientes.append(f"{nombre}: clave SAT faltante")
                    if reg and not unidad:
                        pendientes.append(f"{nombre}: unidad SAT faltante")
                    if reg and unidad not in ("", esperada):
                        pendientes.append(f"{nombre}: unidad Sat {unidad} ≠ {esperada}")
                    tabla_factura.append({
                        "Producto": nombre,
                        "Gramos del ticket": float(dato_ticket["gramos"]) if origen in ("g", "kg") else None,
                        "Cantidad SAT": float(dato_ticket["cantidad"]),
                        "Unidad SAT": unidad or esperada,
                        "Presentación": "Costal" if origen == "costal" else
                                         ("Pieza" if origen == "pz" else "Peso"),
                        "Precio unitario del ticket": float(dato_ticket["precio_unitario"]),
                        "Importe del ticket": float(dato_ticket["importe"]),
                        "Clave SAT": clave,
                    })
                st.dataframe(pd.DataFrame(tabla_factura), hide_index=True, use_container_width=True)
                st.caption("Cantidad en gramos y precio unitario calculados desde el ticket generado. "
                           "No hay que volver a capturarlos ni editarlos para facturar.")

                claves_faltantes = _sat_pendientes_del_ticket(pedido_sat, sat_registros)
                if claves_faltantes:
                    st.warning(f"Faltan claves SAT de {len(claves_faltantes)} producto(s) de este ticket.")
                    st.markdown("**¿Cuál es la clave SAT de cada producto pendiente?** "
                                "Las respuestas se guardarán directamente en Sat!A:C.")
                    with st.form(f"sat_faltantes_{pedido_sat['_ui_id']}_{sat_base['firma'][:12]}"):
                        codigos = {}
                        for item in claves_faltantes:
                            key = _sat_normalizar_producto(item["producto"])
                            codigos[key] = st.text_input(
                                f"{item['producto']} · Unidad {item['unidad']}",
                                value=item["clave_actual"], max_chars=8,
                                placeholder="Clave oficial de 8 dígitos",
                                key=f"sat_clave_pendiente_{pedido_sat['_ui_id']}_{key}")
                        guardar_faltantes = st.form_submit_button(
                            "💾 Registrar claves faltantes en hoja Sat", type="primary",
                            use_container_width=True)
                    if guardar_faltantes:
                        try:
                            with st.spinner("Guardando y verificando claves en Google Sheets..."):
                                guardados = _sat_guardar_claves_ticket(claves_faltantes, codigos)
                            st.session_state["sat_aviso_claves_pedido"] = (
                                f"Claves verificadas en hoja Sat: {len(claves_faltantes)} "
                                f"({guardados} nuevos registros o cambios).")
                            _sat_leer_base.clear()
                            st.rerun()
                        except Exception as exc:
                            st.error(f"No se guardaron las claves: {exc}")
                if st.session_state.get("sat_aviso_claves_pedido"):
                    st.success(st.session_state.pop("sat_aviso_claves_pedido"))
                if any("unidad Sat" in p for p in pendientes):
                    st.info("Si una unidad no coincide, corrígela en Administrar claves y unidades "
                            "o en la columna C de Sat antes de facturar.")
                aplicar_retencion_sat = st.checkbox(
                    "Aplicar retención ISR de 1.25% en los conceptos", value=False,
                    key=f"sat_retencion_{pedido_sat['_ui_id']}",
                    help="Solo cuando corresponda legalmente; no todas las operaciones llevan retención.")
                st.warning("Configuración actual del robot: ObjetoImp 02 e IVA 0%, como el script original. "
                           "Verifica la clasificación fiscal y las retenciones de CADA concepto antes de emitir el CFDI.")
                bloqueantes = [p for p in pendientes if not p.endswith((": no registrado en Sat", ": clave SAT faltante", ": unidad SAT faltante"))]
                if claves_faltantes:
                    st.info("También puedes iniciar sin estas claves: el agente las solicitará por WhatsApp o en Seguimiento y verificará la selección antes de registrarla.")
                if bloqueantes:
                    st.error("No se puede preparar la factura: " + " | ".join(sorted(set(bloqueantes))))
                else:
                    try:
                        contenido_sat = _sat_exportar_pedido(
                            pedido_sat, sat_registros, aplicar_retencion_sat, permitir_faltantes=True)
                        st.markdown("**Iniciar captura desde la app**")
                        st.caption("Al iniciar, el agente tomará los datos del ticket y del "
                                   "cliente seleccionado. Antes de enviar se verificará el receptor en Sheets. "
                                   "Los certificados se leen solo desde el equipo activo.")
                        if not _pin_sat or not st.session_state.get("sat_puente_autorizado", False):
                            st.info("Desbloquea el control en Seguimiento "
                                    "para iniciar la captura desde esta app.")
                        elif st.button("▶ Iniciar captura en SAT desde esta app",
                                       type="primary", use_container_width=True,
                                       disabled=bool(error_cliente_sat or not registro_cliente_sat),
                                       key=f"sat_enviar_{pedido_sat['_ui_id']}"):
                            try:
                                paquete = json.loads(contenido_sat.decode("utf-8"))
                                paquete["receptor"] = _cf_confirmar_receptor(registro_cliente_sat)
                                _libro_solicitud = _abrir_spreadsheet()
                                _evitar_duplicado_sat(_libro_solicitud,paquete)
                                id_nuevo = sat_cola.solicitar(_libro_solicitud, paquete)
                                st.session_state["sat_puente_trabajo"] = id_nuevo
                                st.session_state["sat_mostrar_nuevo"] = True
                                _sat_limpiar_cache_control()
                                st.success(f"Solicitud {id_nuevo[:12]} enviada.  El robot llenará los datos fiscales "
                                           "desde Clientes_Factura. Si el SAT cambia o falla, "
                                           "podrás recuperarlo desde Seguimiento.")
                            except Exception as exc:
                                st.error(f"No se pudo enviar el trabajo al robot: {exc}")
                        st.caption("La captura no equivale al timbrado. El robot puede necesitar "
                                   "revisión si un dato guardado no coincide con las opciones del SAT. "
                                   "Revisa importe, impuestos y receptor antes de autorizar el CFDI.")
                    except (ValueError, ArithmeticError) as exc:
                        st.error(str(exc))


# Actualización masiva de costos a partir de la tabla de compras.
COLUMNAS_COSTOS_MASIVOS = {'MENUDEO': ('D', 'E'), 'MAYOREO': ('C', 'D')}


def parsear_tabla_costos(texto, claves):
    """Acepta tablas de Notes, Markdown, TSV y listas con importes $ y unidades."""
    filas, errores, vistos = [], [], set()
    importe = r'(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?'
    unidad = r'(?:kg|kilos?|pz|pzas?|piezas?|costales?|domos?)'
    # Notes puede entregar TSV, espacios de alineación o espacios simples.
    # Separar después de un importe completo cuando empieza otro nombre,
    # sin separar dos importes alternativos del mismo producto ($25kg $32pz).
    import unicodedata
    texto = unicodedata.normalize('NFKC', texto)
    patron_importe = re.compile(r'\$\s*'+importe+r'(?:[ \t]*'+unidad+r'\b)?', re.I)
    def separar_linea(linea):
        for bloque in re.split(r'\t|\|', linea):
            # Eliminar emojis antes de localizar los límites.
            bloque = re.sub(r'[^\w\s$.,<>/+-]', ' ', bloque)
            cortes = [0]
            for m in patron_importe.finditer(bloque):
                resto = bloque[m.end():]
                if re.match(r'\s+[^\W\d_]', resto) and not re.match(r'\s+(?:'+unidad+r')\b', resto, re.I):
                    cortes.append(m.end())
            cortes.append(len(bloque))
            for a,b in zip(cortes,cortes[1:]):
                parte = bloque[a:b].strip()
                # Una celda sin precio a la izquierda de otra con precio.
                if '$' in parte:
                    prefijo = parte.split('$', 1)[0]
                    hueco = re.search(r' {2,}(?=[^\W\d_])', prefijo)
                    if hueco:
                        yield parte[:hueco.start()]
                        parte = parte[hueco.end():]
                yield parte
    for linea in texto.splitlines():
        for celda in separar_linea(linea):
            celda = re.sub(r'[^\w\s$.,<>/+-]', ' ', celda).strip(' *- ')
            if not celda or re.fullmatch(r'[-: ]+', celda):
                continue
            if normalizar_producto(celda) in ('ahora kg', 'kg', 'producto', 'costo', 'productos', 'producto costo', 'lista de compras'):
                continue
            izquierda = celda.partition('<')[0].strip()
            m = re.search(r'\$\s*'+importe, izquierda)
            if m:
                nombre = izquierda[:m.start()].strip()
                resto = izquierda[m.start():]
                matches = list(re.finditer(r'\$\s*('+importe+r')\s*('+unidad+r')?', resto, re.I))
                sobrante = resto
                for x in reversed(matches):
                    sobrante = sobrante[:x.start()] + sobrante[x.end():]
                if sobrante.strip(' /,;'):
                    errores.append(celda); continue
                valores = [(float(x.group(1).replace(',', '')), (x.group(2) or '').lower()) for x in matches]
            else:
                m = re.fullmatch(r'(.+?)\s+('+importe+r')\s*('+unidad+r')?', izquierda, re.I)
                if not m:
                    errores.append(celda); continue
                nombre = m.group(1).strip()
                valores = [(float(m.group(2).replace(',', '')), (m.group(3) or '').lower())]
            if not nombre:
                errores.append(celda); continue
            firma = (normalizar_producto(nombre), tuple(valores))
            if firma in vistos:
                continue
            vistos.add(firma)
            # No elegir variedades por similitud cuando se van a sobrescribir costos.
            producto = equivalencia_catalogo(nombre, claves)
            filas.append({'original': nombre, 'producto': producto, 'costo': valores[0][0], 'alternativas': valores})
    return filas, errores


def escribir_costos_masivos(modalidad, cambios):
    if modalidad not in COLUMNAS_COSTOS_MASIVOS or any(st.session_state.get(k) != modalidad for k in ('catalogo_activo', 'catalogo_cargado', 'selector_catalogo')):
        raise ValueError('El catálogo activo cambió o no está habilitado.')
    if not cambios or len({p for p, c in cambios}) != len(cambios):
        raise ValueError('Selecciona productos únicos antes de guardar.')
    conf = CATALOGOS[modalidad]
    ws = _abrir_spreadsheet().worksheet(conf['hoja'])
    valores = ws.get_all_values(value_render_option='UNFORMATTED_VALUE')
    col_g, col_c = COLUMNAS_COSTOS_MASIVOS[modalidad]
    operaciones = []
    for producto, costo in cambios:
        if producto not in st.session_state['costos_dict']:
            raise ValueError(f'{producto}: no pertenece al catálogo cargado.')
        costo = limpiar_valor(costo)
        filas = [i for i, fila in enumerate(valores[1:], 2) if len(fila) > conf['producto'] and str(fila[conf['producto']]).strip().lower() == producto]
        if len(filas) != 1:
            raise ValueError(f'{producto}: no se encontró una fila única en Sheets.')
        i = filas[0]
        operaciones.append({'range': f'{col_g}{i}:{col_c}{i}', 'values': [[1000, costo]]})
    ws.batch_update(operaciones, value_input_option='RAW')
    # No volver a escribir si falla únicamente la lectura posterior.
    try:
        precios, costos = cargar_catalogo_gsheets(modalidad)
    except Exception as exc:
        st.session_state['catalogo_cargado'] = None
        st.session_state['precios_dict'] = {}
        st.session_state['costos_dict'] = {}
        return f'Escritura confirmada; no se pudo recargar el catálogo: {exc}. Recarga manualmente, no repitas el guardado.'
    st.session_state['precios_dict'] = precios
    st.session_state['costos_dict'] = costos
    for clave in ('preview_pedidos', 'factura_preview_pedidos', 'catalogo_generado', 'compra_exportacion'):
        st.session_state.pop(clave, None)
    return None


def panel_costos_masivos():
    st.subheader('Actualizar costos desde tabla')
    modalidad = st.session_state.get('catalogo_cargado')
    if not catalogo_disponible:
        st.info('Carga el catálogo desde el panel lateral.')
        return
    if modalidad not in COLUMNAS_COSTOS_MASIVOS:
        st.info('Disponible para MENUDEO y MAYOREO. DOS V no tiene columnas autorizadas para esta operación.')
        return
    hoja = CATALOGOS[modalidad]['hoja']
    cg, cc = COLUMNAS_COSTOS_MASIVOS[modalidad]
    st.caption(f'Hoja exclusiva: {hoja}. {cg}: 1000 siempre; {cc}: costo capturado. No se escribe el precio de venta ni la unidad.')
    if st.session_state.get('costos_masivos_aviso'):
        st.success(st.session_state.pop('costos_masivos_aviso'))
    texto = st.text_area('Pega la tabla de costos editada', placeholder='Apio $20 pz\tPapa $22\nPapaya $25kg $32pz\nJitomate $49', height=280, key='costos_masivos_texto')
    claves = sorted(st.session_state['precios_dict'])
    if st.button('Detectar productos y revisar costos', key='costos_masivos_detectar'):
        filas, errores = parsear_tabla_costos(texto, claves)
        st.session_state['costos_masivos_preview'] = (modalidad, texto, filas, errores)
        st.session_state['costos_masivos_rev'] = st.session_state.get('costos_masivos_rev', 0) + 1
    preview = st.session_state.get('costos_masivos_preview')
    if not preview or preview[:2] != (modalidad, texto):
        return
    _, _, filas, errores = preview
    if errores:
        st.warning('Sin costo o formato no reconocido (no se actualizarán): ' + ' | '.join(errores))
    if not filas:
        st.info('No se detectaron filas válidas.')
        return
    rev = st.session_state['costos_masivos_rev']
    cambios, vista, pendientes = [], [], False
    opciones = ['(sin seleccionar)', '(omitir)'] + claves
    for i, fila in enumerate(filas):
        a,b,c,d = st.columns([2,3,1,2])
        a.write(fila['original'])
        producto = b.selectbox('Producto detectado', opciones, index=opciones.index(fila['producto']) if fila['producto'] in claves else 0, key=f'cm_{rev}_{i}_prod')
        c.write('1000 g')
        alternativas = fila.get('alternativas', [(fila['costo'], '')])
        if len(alternativas) > 1:
            elegido = d.selectbox('Elige el costo indicado', [None] + list(range(len(alternativas))), format_func=lambda j: 'Elegir kg o pieza' if j is None else f'${alternativas[j][0]:g} {alternativas[j][1]}', key=f'cm_{rev}_{i}_alt')
            if elegido is None and producto != '(omitir)':
                pendientes = True
            inicial = alternativas[elegido or 0][0]
        else:
            elegido = 0
            inicial = alternativas[0][0]
        costo = d.number_input('Costo nuevo ($)', min_value=0.0, value=inicial, step=0.5, format='%.2f', key=f'cm_{rev}_{i}_costo_{elegido}')
        if producto == '(sin seleccionar)':
            pendientes = True
        elif producto != '(omitir)':
            cambios.append((producto, costo))
            vista.append({'Producto': producto, 'Gramos': 1000, 'Unidad comercial': unidad_base_producto(producto, st.session_state['precios_dict']), 'Costo actual': st.session_state['costos_dict'][producto]['costo_unitario'], 'Costo nuevo': costo})
    if vista:
        st.dataframe(pd.DataFrame(vista), hide_index=True, use_container_width=True)
    duplicados = len({p for p,c in cambios}) != len(cambios)
    if duplicados:
        st.error('Hay productos repetidos. Omite o corrige las filas duplicadas.')
    confirmar = st.checkbox(f'Confirmo los costos para {hoja}', key=f'cm_{rev}_confirmar')
    if st.button(f'Guardar costos en {hoja}', type='primary', disabled=not confirmar or pendientes or duplicados or not cambios, key=f'cm_{rev}_guardar'):
        try:
            aviso = escribir_costos_masivos(modalidad, cambios)
        except Exception as exc:
            st.error(f'No se pudo confirmar la escritura: {exc}. Revisa Sheets antes de reintentar.')
        else:
            st.session_state.pop('costos_masivos_preview', None)
            if aviso:
                st.warning(aviso)
            else:
                st.session_state['costos_masivos_aviso'] = f'{len(cambios)} costos guardados en {hoja}. Catálogo recargado.'
                st.rerun()


with tab_costos_masivos:
    panel_costos_masivos()


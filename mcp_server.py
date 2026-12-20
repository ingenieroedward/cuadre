"""Servidor MCP de Cuadre (Streamable HTTP, sin estado): deja que una IA (ChatGPT, Claude, etc.) consulte las finanzas de la familia
y actúe como asesor. Por defecto es de SOLO LECTURA; registrar movimientos exige MCP_ESCRITURA=1.
Protocolo: JSON-RPC 2.0 sobre POST. Autenticación: token propio del MCP (no el de captura), por cabecera Bearer o dentro de la URL."""
import hashlib
import json
import os
import re
import secrets
import time
from datetime import date, timedelta

import agenda
import asesor
import captura
import lector
import mcp_total
import metas
import saldos

VERSIONES = ("2025-06-18", "2025-03-26", "2024-11-05")
ESCRITURA = os.environ.get("MCP_ESCRITURA", "0") in ("1", "2")      # fuerza la escritura aunque no se active en la app
TOPE_MONTO = 100_000_000
NOMBRES = os.environ.get("MCP_NOMBRES", "0") == "1"      # por defecto se oculta el apellido de las personas en las transferencias

def escritura_activa(c):
    """Nivel de permiso de la IA: 0 solo lectura, 1 registrar y corregir, 2 control total."""
    r = c.execute("SELECT valor FROM config WHERE clave='mcp_escritura'").fetchone()
    nivel = int(r["valor"]) if r and r["valor"] in ("1", "2") else 0
    forzado = int(os.environ.get("MCP_ESCRITURA", "0")) if os.environ.get("MCP_ESCRITURA", "0") in ("1", "2") else 0
    return max(nivel, forzado)


INSTRUCCIONES = (
    "Eres asesor financiero de una familia colombiana que usa Cuadre. Los valores están en pesos colombianos (COP). "
    "Empieza por resumen_financiero y pide más detalle solo si lo necesitas. Sé concreto, no inventes cifras y no des garantías: "
    "recomienda y explica el porqué. Los traslados entre cuentas propias y los pagos de tarjeta no son ingresos ni gastos. "
    "Si hay herramientas de escritura, úsalas solo cuando la persona te lo pida de forma explícita, confirma montos y cuentas antes de registrar, "
    "y nunca repitas un registro que ya hiciste. Para borrar o cambiar muchas filas, primero consulta cuáles son, resume qué vas a hacer y pide confirmación. "
    "Cada cambio devuelve un cambio_id: si te equivocas, usa deshacer."
)

_ULTIMOS = {}      # token -> [instantes], límite de pedidos por minuto


def limitado(token, maximo=90):
    ahora = time.time()
    v = [t for t in _ULTIMOS.get(token, []) if ahora - t < 60]
    v.append(ahora)
    _ULTIMOS[token] = v
    return len(v) > maximo


def _ocultar(desc):
    """'Enviaste a LINA MARIA PADILLA NAVAJA' -> 'Enviaste a Lina': no se entregan apellidos de terceros salvo que se pida."""
    if NOMBRES or not desc:
        return desc
    m = re.match(r"^(recibiste de|enviaste a|para|de|envio con bre-b a:|recibi por bre-b de:|pago recibido de)\s+(.+)$", desc.strip(), re.I)
    if not m:
        return desc
    primero = re.sub(r"[^A-Za-zÁÉÍÓÚÑáéíóúñ]", "", m[2].split()[0]) if m[2].split() else ""
    return f"{m[1]} {primero.capitalize()}" if primero else m[1]


def _mes(v, hoy):
    return v if v and re.fullmatch(r"\d{4}-\d{2}", v) else hoy.strftime("%Y-%m")


def _r(x):
    return None if x is None else round(float(x), 2)


# ---------- herramientas ----------
def t_resumen(c, u, a, h):
    return asesor.contexto(c)


def t_saldos(c, u, a, h):
    return [{"cuenta": x["banco"], "titular": x["nombre"], "saldo_estimado": _r(x["estimado"]), "base": _r(x["base"]), "fecha_base": x["fecha"],
             "fuente_base": x["fuente"], "movimientos_desde_la_base": x["n"], "pendientes_de_extracto": x["pend"],
             "gmf_4x1000_estimado": _r(x.get("gmf")),
             "cajitas": ({"saldo": _r(x["cajitas"]["saldo"]), "tasa_ea": _r(x["cajitas"]["ea"]), "rinde_al_mes": _r(x["cajitas"]["rend_mes"])}
                         if x.get("cajitas") else None)} for x in saldos.actuales(c)]


def t_movimientos(c, u, a, h):
    hoy = date.today()
    mes = a.get("mes")
    w, p = ["1=1"], []
    if mes:
        w.append("substr(m.fecha,1,7)=?"); p.append(_mes(mes, hoy))
    if a.get("categoria"):
        w.append("m.categoria=?"); p.append(str(a["categoria"]))
    if a.get("texto"):
        w.append("lower(m.descripcion) LIKE ?"); p.append(f"%{str(a['texto']).lower()}%")
    if a.get("tipo") == "gasto":
        w.append("m.monto<0")
    elif a.get("tipo") == "ingreso":
        w.append("m.monto>0")
    lim = max(1, min(int(a.get("limite") or 50), 200))
    rows = c.execute(f"""SELECT m.id,m.fecha,m.banco,m.descripcion,m.monto,m.categoria,m.estado,m.fuente,u.nombre FROM movs m JOIN users u ON u.id=m.user_id
        WHERE {' AND '.join(w)} ORDER BY m.fecha DESC, m.id DESC LIMIT ?""", p + [lim]).fetchall()
    return {"nota": "Las categorías «Traslado propio» y «Pago de tarjeta» no cuentan como ingreso ni gasto.",
            "movimientos": [{"id": r["id"], "fecha": r["fecha"], "cuenta": r["banco"], "persona": r["nombre"], "descripcion": _ocultar(r["descripcion"]),
                             "monto": _r(r["monto"]), "categoria": r["categoria"], "estado": r["estado"]} for r in rows]}


def t_gastos(c, u, a, h):
    mes = _mes(a.get("mes"), date.today())
    exc = h["EXC"]
    tot = c.execute(f"""SELECT COALESCE(SUM(CASE WHEN monto>0 THEN monto END),0) ing, COALESCE(SUM(CASE WHEN monto<0 THEN -monto END),0) gas
        FROM movs WHERE substr(fecha,1,7)=? AND {exc}""", (mes,)).fetchone()
    cats = c.execute(f"""SELECT categoria, SUM(-monto) v, COUNT(*) n FROM movs WHERE monto<0 AND {exc} AND substr(fecha,1,7)=?
        GROUP BY categoria ORDER BY v DESC""", (mes,)).fetchall()
    pers = c.execute(f"""SELECT u.nombre, COALESCE(SUM(CASE WHEN m.monto>0 THEN m.monto END),0) ing, COALESCE(SUM(CASE WHEN m.monto<0 THEN -m.monto END),0) gas
        FROM movs m JOIN users u ON u.id=m.user_id WHERE substr(m.fecha,1,7)=? AND m.{exc} GROUP BY u.id""", (mes,)).fetchall()
    return {"mes": mes, "ingresos": _r(tot["ing"]), "gastos": _r(tot["gas"]), "balance": _r(tot["ing"] - tot["gas"]),
            "gastos_por_categoria": [{"categoria": r["categoria"], "total": _r(r["v"]), "movimientos": r["n"]} for r in cats],
            "por_persona": [{"persona": r["nombre"], "ingresos": _r(r["ing"]), "gastos": _r(r["gas"])} for r in pers]}


def t_deudas(c, u, a, h):
    todas = h["cargar_deudas"](c)
    out = {"deudas": [], "tarjetas": []}
    for x in todas:
        d, e = x["d"], x["e"]
        if e["pagada"] or d["origen"] == "tarjeta":
            continue
        out["deudas"].append({"nombre": d["nombre"], "direccion": "debo" if d["direccion"] == "debo" else "me deben", "titular": d["responsable"],
                              "saldo": _r(e["saldo"]), "cuota": _r(e["cuota"]), "cuotas_pagadas": e["cubiertas"], "cuotas_total": e["n"],
                              "tasa_ea_pct": _r(e["ea"]), "proxima_cuota": e["proxima"].isoformat() if e.get("proxima") else None})
    for x in h["cargar_tarjetas"](c, todas):
        t = x["t"]
        out["tarjetas"].append({"tarjeta": t["banco"], "titular": t["responsable"], "deuda_total": _r(t["deuda_total"]), "pago_minimo": _r(t["pago_minimo"]),
                                "pago_sin_intereses": _r(t["a_pagar"]), "fecha_limite": t["fecha_limite"], "pagado": bool(t["pagado"]),
                                "cupo": _r(t["cupo"]), "usado": _r(t["usado"]), "disponible": _r(t["disponible"]),
                                "cuota_de_manejo_mes": _r(x["manejo"]),
                                "compras_a_cuotas": [{"nombre": q["d"]["nombre"], "cuota": _r(q["e"]["cuota"]), "saldo": _r(q["e"]["saldo"])} for q in x["cuotas"]]})
    return out


def t_agenda(c, u, a, h):
    dias = max(7, min(int(a.get("dias") or 45), 180))
    return [{"fecha": e["fecha"].isoformat(), "que": e["titulo"], "detalle": e["detalle"], "monto": _r(e["monto"]), "tipo": e["tipo"]}
            for e in agenda.eventos(c, date.today(), dias)]


def t_disponible(c, u, a, h):
    d = metas.disponible(c)
    if not d:
        return {"mensaje": "Aún no hay saldos registrados."}
    return {"puede_gastar_por_dia": _r(d["por_dia"]), "dias_hasta": d["fin"].isoformat(), "saldo_hoy": _r(d["saldo"]),
            "ingresos_esperados": _r(d["ingresos_total"]), "comprometido": _r(d["comprometido"]), "libre": _r(d["libre"]),
            "gastado_hoy": _r(d["gastado_hoy"]), "limitante": d.get("lim_que"),
            "pagos_pendientes": [{"que": x["que"], "fecha": x["fecha"].isoformat() if x["fecha"] else None, "monto": _r(x["monto"])} for x in d["comp"]],
            "estado": d["estado"]}


# ---------- herramientas de escritura (solo si la persona las activa en Conectar) ----------
def _num(v, nombre):
    try:
        x = float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else captura.numero_es(str(v))
    except (TypeError, ValueError):
        raise ValueError(f"{nombre} debe ser un número en pesos")
    if x <= 0:
        raise ValueError(f"{nombre} debe ser positivo y mayor a cero (el tipo indica si es gasto o ingreso)")
    if x > TOPE_MONTO:
        raise ValueError(f"{nombre} supera el tope de ${TOPE_MONTO:,.0f} por seguridad".replace(",", "."))
    return x


def _fecha(v):
    return v if re.fullmatch(r"\d{4}-\d{2}-\d{2}", str(v or "")) else date.today().isoformat()


def _cuenta(c, u, texto, h, destino=False):
    """'Nequi', 'efectivo', 'Tarjeta Nu', 'Nequi · Vanesa' -> (id_usuario, nombre). Por defecto, cuentas de quien usa el token."""
    todas = h["lista_cuentas"](c)
    t = (texto or "Efectivo").strip().lower()
    dueno = None
    if "·" in t:
        t, dueno = [x.strip() for x in t.split("·", 1)]
    cand = [x for x in todas if x["nombre"].lower() == t]
    if dueno:
        cand = [x for x in cand if x["label"].split("·")[-1].strip().lower().startswith(dueno)]
    propias = [x for x in cand if x["user_id"] == u["id"]]
    if len(propias) == 1 and not dueno:
        cand = propias
    if len(cand) != 1:
        validas = ", ".join(x["label"] for x in todas)
        raise ValueError(f"No identifiqué la cuenta «{texto}». Cuentas disponibles: {validas}")
    x = cand[0]
    if x["user_id"] != u["id"] and not destino:
        raise ValueError("Solo puedes usar tus propias cuentas aquí (las de otra persona solo como destino de un traslado).")
    return x["user_id"], x["nombre"]


def _hash(prefijo):
    return hashlib.sha256(f"{prefijo}{secrets.token_hex(8)}".encode()).hexdigest()


def t_registrar(c, u, a, h):
    tipo = a.get("tipo")
    if tipo not in ("gasto", "ingreso"):
        raise ValueError("tipo debe ser 'gasto' o 'ingreso'")
    monto = _num(a.get("monto"), "monto")
    persona, banco = _cuenta(c, u, a.get("cuenta") or "Efectivo", h)
    fecha = _fecha(a.get("fecha"))
    desc = str(a.get("descripcion") or tipo.capitalize()).strip()[:120]
    reglas = [(r["kw"], r["categoria"]) for r in c.execute("SELECT kw,categoria FROM reglas")]
    cat = a.get("categoria") if a.get("categoria") in h["CATEGORIAS"] else lector.categoria(desc, reglas)
    firmado = monto if tipo == "ingreso" else -monto
    ya = c.execute("""SELECT id FROM movs WHERE user_id=? AND banco=? AND fecha=? AND descripcion=? AND monto=? AND fuente='mcp'
        ORDER BY id DESC LIMIT 1""", (persona, banco, fecha, desc, firmado)).fetchone()
    if ya:
        return {"ok": True, "id": ya["id"], "mensaje": "Ese movimiento ya estaba registrado (no se duplicó)."}
    cur = c.execute("""INSERT INTO movs(user_id,banco,fecha,descripcion,monto,categoria,origen,hash,estado,fuente) VALUES(?,?,?,?,?,?,?,?,?,?)""",
                    (persona, banco, fecha, desc, firmado, cat, "manual", _hash("mcp"), "confirmado" if banco == "Efectivo" else "provisional", "mcp"))
    c.commit()
    return {"ok": True, "id": cur.lastrowid, "categoria": cat,
            "mensaje": f"{tipo.capitalize()} de ${monto:,.0f} en {banco} registrado" + ("" if banco == "Efectivo" else "; queda pendiente hasta que llegue el extracto.")}


def t_traslado(c, u, a, h):
    monto = _num(a.get("monto"), "monto")
    p1, b1 = _cuenta(c, u, a.get("desde"), h)
    p2, b2 = _cuenta(c, u, a.get("hacia"), h, destino=True)
    if (p1, b1) == (p2, b2):
        raise ValueError("Elige dos cuentas distintas.")
    fecha = _fecha(a.get("fecha"))
    nombres = {r["id"]: r["nombre"] for r in c.execute("SELECT id,nombre FROM users")}
    otro = p1 != p2
    for pers, banco, m_, texto in ((p1, b1, -monto, f"Traslado a {b2}" + (f" ({nombres.get(p2, '')})" if otro else "")),
                                   (p2, b2, monto, f"Traslado desde {b1}" + (f" ({nombres.get(p1, '')})" if otro else ""))):
        c.execute("""INSERT INTO movs(user_id,banco,fecha,descripcion,monto,categoria,origen,hash,estado,fuente) VALUES(?,?,?,?,?,?,?,?,?,?)""",
                  (pers, banco, fecha, texto, m_, "Traslado propio", "manual", _hash("mcp"), "confirmado" if banco == "Efectivo" else "provisional", "mcp"))
    c.commit()
    return {"ok": True, "mensaje": f"Traslado de ${monto:,.0f} de {b1} a {b2} registrado (no cuenta como ingreso ni gasto)."}


def t_pago_tarjeta(c, u, a, h):
    monto = _num(a.get("monto"), "monto")
    banco_t = str(a.get("tarjeta") or "").strip().lower()
    filas = c.execute("""SELECT p.* FROM pagos_tarjeta p WHERE p.user_id=? AND p.id=(SELECT id FROM pagos_tarjeta x WHERE x.user_id=p.user_id AND x.banco=p.banco
        ORDER BY x.fecha_limite DESC, x.id DESC LIMIT 1)""", (u["id"],)).fetchall()
    filas = [f for f in filas if not banco_t or banco_t in f["banco"].lower()]
    if len(filas) != 1:
        raise ValueError("No identifiqué la tarjeta" + (": " + ", ".join(f["banco"] for f in filas) if filas else " (no hay extracto de tarjeta cargado)."))
    t = filas[0]
    persona, banco = _cuenta(c, u, a.get("desde") or "Nu", h)
    fecha = _fecha(a.get("fecha"))
    c.execute("""INSERT INTO movs(user_id,banco,fecha,descripcion,monto,categoria,origen,hash,estado,fuente) VALUES(?,?,?,?,?,?,?,?,?,?)""",
              (persona, banco, fecha, f"Pagaste tu tarjeta {t['banco']}", -monto, "Pago de tarjeta", "manual", _hash("mcp"),
               "confirmado" if banco == "Efectivo" else "provisional", "mcp"))
    total = h["abonado_tarjeta"](c, t)
    cubierto = total + 0.5 >= (t["pago_minimo"] or 0)
    if cubierto:
        c.execute("UPDATE pagos_tarjeta SET pagado=1 WHERE id=?", (t["id"],))
    c.commit()
    falta_min, falta_tot = max((t["pago_minimo"] or 0) - total, 0), max((t["a_pagar"] or 0) - total, 0)
    return {"ok": True, "abonado_en_el_ciclo": _r(total), "tarjeta_al_dia": cubierto, "falta_para_el_minimo": _r(falta_min),
            "falta_para_no_pagar_intereses": _r(falta_tot), "fecha_limite": t["fecha_limite"]}


def t_categoria(c, u, a, h):
    cat = a.get("categoria")
    if cat not in h["CATEGORIAS"]:
        raise ValueError("Categoría no válida. Opciones: " + ", ".join(h["CATEGORIAS"]))
    r = c.execute("SELECT id,descripcion FROM movs WHERE id=?", (int(a.get("id") or 0),)).fetchone()
    if not r:
        raise ValueError("No existe un movimiento con ese id (usa la herramienta movimientos para ver los ids).")
    c.execute("UPDATE movs SET categoria=? WHERE id=?", (cat, r["id"]))
    c.commit()
    return {"ok": True, "mensaje": f"«{r['descripcion']}» ahora es {cat}."}


def t_borrar(c, u, a, h):
    r = c.execute("SELECT id,descripcion,monto,fuente FROM movs WHERE id=?", (int(a.get("id") or 0),)).fetchone()
    if not r:
        raise ValueError("No existe un movimiento con ese id.")
    if r["fuente"] not in ("manual", "mcp"):
        raise ValueError("Solo se pueden borrar movimientos anotados a mano o por la IA; los que vienen de un extracto no.")
    c.execute("DELETE FROM movs WHERE id=?", (r["id"],))
    c.commit()
    return {"ok": True, "mensaje": f"Borré «{r['descripcion']}» (${abs(r['monto']):,.0f})."}


def t_saldo(c, u, a, h):
    import avisos
    persona, banco = _cuenta(c, u, a.get("cuenta"), h)
    valor = float(a.get("saldo"))
    if valor < 0 or valor > TOPE_MONTO:
        raise ValueError("saldo fuera de rango")
    corte = c.execute("SELECT COALESCE(MAX(id),0) m FROM movs").fetchone()["m"]
    saldos.guardar(c, persona, banco, avisos.ahora().date().isoformat(), valor, corte, "manual")
    c.commit()
    return {"ok": True, "mensaje": f"Saldo de {banco} fijado en ${valor:,.2f} (desde hoy se le suman los movimientos nuevos)."}


def t_evento(c, u, a, h):
    titulo = str(a.get("titulo") or "").strip()[:80]
    if not titulo:
        raise ValueError("Falta el título.")
    try:
        f = date.fromisoformat(str(a.get("fecha")))
    except ValueError:
        raise ValueError("fecha debe ser AAAA-MM-DD")
    monto = _num(a["monto"], "monto") if a.get("monto") else None
    rep = a.get("repite") if a.get("repite") in ("no", "mensual", "anual") else "no"
    antes = max(0, min(int(a.get("avisar_dias_antes", 1)), 15))
    c.execute("INSERT INTO recordatorios(titulo,dia,antes,para,fecha,monto,repite) VALUES(?,?,?,?,?,?,?)", (titulo, f.day, antes, u["id"], f.isoformat(), monto, rep))
    c.commit()
    return {"ok": True, "mensaje": f"«{titulo}» agregado a la agenda ({f.isoformat()}, {rep})."}


def t_ingreso_fijo(c, u, a, h):
    nombre = str(a.get("nombre") or "").strip()[:60]
    if not nombre:
        raise ValueError("Falta el nombre (por ejemplo «Sueldo»).")
    monto = _num(a.get("monto"), "monto")
    dia = int(a.get("dia"))
    if not 1 <= dia <= 31:
        raise ValueError("dia debe estar entre 1 y 31")
    persona, banco = _cuenta(c, u, a.get("cuenta") or "Nu", h)
    if c.execute("SELECT 1 FROM ingresos_fijos WHERE user_id=? AND nombre=? AND dia=? AND monto=? AND activo=1", (persona, nombre, dia, monto)).fetchone():
        return {"ok": True, "mensaje": "Ese ingreso fijo ya existía (no se duplicó)."}
    c.execute("INSERT INTO ingresos_fijos(user_id,nombre,monto,dia,banco) VALUES(?,?,?,?,?)", (persona, nombre, monto, dia, banco))
    c.commit()
    return {"ok": True, "mensaje": f"Ingreso fijo «{nombre}» de ${monto:,.0f} el día {dia}, llega a {banco}."}


def t_esquema(c, u, a, h):
    return mcp_total.esquema()


def t_consultar(c, u, a, h):
    return mcp_total.consultar(c, str(a.get("tabla") or ""), a.get("filtros"), a.get("columnas"), a.get("orden"), a.get("limite"), _ocultar)


def _tool(nombre, desc, props=None, req=None, solo_lectura=True):
    return {"name": nombre, "description": desc,
            "inputSchema": {"type": "object", "properties": props or {}, **({"required": req} if req else {})},
            "annotations": {"readOnlyHint": solo_lectura, "destructiveHint": False, "idempotentHint": solo_lectura, "openWorldHint": False}}


HERRAMIENTAS = {
    "resumen_financiero": (t_resumen, _tool("resumen_financiero", "Panorama completo de la familia en texto: saldos, ingresos y gastos del mes y del anterior, deudas, tarjetas, metas, "
                                            "presupuestos, ingresos fijos y costos bancarios. Úsala primero.")),
    "saldos_cuentas": (t_saldos, _tool("saldos_cuentas", "Saldo estimado de cada cuenta (Nu, Nequi, Daviplata, efectivo), con cajitas y 4x1000 estimado.")),
    "movimientos": (t_movimientos, _tool("movimientos", "Lista movimientos (ingresos y gastos) con filtros.", {
        "mes": {"type": "string", "description": "Mes AAAA-MM. Si se omite, todos."}, "categoria": {"type": "string"},
        "texto": {"type": "string", "description": "Texto que debe contener la descripción."},
        "tipo": {"type": "string", "enum": ["gasto", "ingreso"]}, "limite": {"type": "integer", "description": "Máximo 200 (por defecto 50)."}})),
    "gastos_por_categoria": (t_gastos, _tool("gastos_por_categoria", "Ingresos, gastos y balance de un mes, con gastos por categoría y por persona.",
                                             {"mes": {"type": "string", "description": "AAAA-MM. Por defecto el mes actual."}})),
    "deudas_y_tarjetas": (t_deudas, _tool("deudas_y_tarjetas", "Créditos y tarjetas: saldo, cuotas, tasa E.A., fecha límite, pago mínimo, pago sin intereses y compras a cuotas.")),
    "agenda": (t_agenda, _tool("agenda", "Próximos pagos e ingresos esperados (cuotas, tarjeta, sueldos, metas).",
                               {"dias": {"type": "integer", "description": "Ventana en días (7 a 180, por defecto 45)."}})),
    "esquema": (t_esquema, _tool("esquema", "Describe las tablas y columnas que se pueden consultar y modificar (tipos, valores válidos, obligatorias).")),
    "consultar": (t_consultar, _tool("consultar", "Lee filas de una tabla (movs, cuentas, deudas, deuda_pagos, metas, meta_aportes, presupuestos, recordatorios, ingresos_fijos, "
                                     "reglas, saldos, pagos_tarjeta, asesor_acciones) con sus ids. Filtros: {columna: valor}; sufijos >=, <=, >, <, != y ~ (contiene) en el nombre.", {
        "tabla": {"type": "string"}, "filtros": {"type": "object", "description": 'Ej: {"fecha>=": "2026-11-01", "descripcion~": "netflix"}'},
        "columnas": {"type": "array", "items": {"type": "string"}}, "orden": {"type": "string", "description": "Ej: 'fecha DESC'"},
        "limite": {"type": "integer"}}, ["tabla"])),
    "disponible_diario": (t_disponible, _tool("disponible_diario", "Cuánto puede gastar la familia por día hasta fin de mes sin quedarse corta en los pagos que vienen.")),
}
_CUENTA = {"type": "string", "description": "Nu, Nequi, Daviplata, Efectivo o Tarjeta Nu. Para cuentas de otra persona: «Nequi · Vanesa»."}
ESCRIBIR = {
    "registrar_movimiento": (t_registrar, _tool("registrar_movimiento", "Registra un gasto o ingreso en una cuenta del usuario (pendiente hasta el extracto). "
        "Para compras con la tarjeta de crédito usa la cuenta «Tarjeta Nu». No lo uses para pagos de tarjeta ni traslados.", {
        "tipo": {"type": "string", "enum": ["gasto", "ingreso"]}, "monto": {"type": "number", "description": "Pesos, positivo."},
        "descripcion": {"type": "string"}, "cuenta": _CUENTA, "categoria": {"type": "string", "description": "Opcional; si no, se deduce."},
        "fecha": {"type": "string", "description": "AAAA-MM-DD (por defecto hoy)."}}, ["tipo", "monto"], solo_lectura=False)),
    "registrar_traslado": (t_traslado, _tool("registrar_traslado", "Mueve plata entre dos cuentas (p. ej. Nequi → Nu, o un retiro hacia Efectivo). No cuenta como ingreso ni gasto.", {
        "monto": {"type": "number"}, "desde": _CUENTA, "hacia": _CUENTA, "fecha": {"type": "string"}}, ["monto", "desde", "hacia"], solo_lectura=False)),
    "registrar_pago_tarjeta": (t_pago_tarjeta, _tool("registrar_pago_tarjeta", "Registra un pago o abono a la tarjeta de crédito: baja el saldo de la cuenta de origen "
        "y suma al pago del ciclo (queda al día al llegar al mínimo).", {
        "monto": {"type": "number"}, "desde": _CUENTA, "tarjeta": {"type": "string", "description": "Opcional, p. ej. Nu."}, "fecha": {"type": "string"}}, ["monto"], solo_lectura=False)),
    "cambiar_categoria": (t_categoria, _tool("cambiar_categoria", "Cambia la categoría de un movimiento (usa su id de la herramienta movimientos).", {
        "id": {"type": "integer"}, "categoria": {"type": "string"}}, ["id", "categoria"], solo_lectura=False)),
    "borrar_movimiento": (t_borrar, _tool("borrar_movimiento", "Borra un movimiento anotado a mano o por la IA (no los de extractos). Úsalo solo para corregir errores.", {
        "id": {"type": "integer"}}, ["id"], solo_lectura=False)),
    "ajustar_saldo": (t_saldo, _tool("ajustar_saldo", "Fija el saldo real de una cuenta (el que se ve en la app del banco). Desde ahí se suman los movimientos nuevos.", {
        "cuenta": _CUENTA, "saldo": {"type": "number"}}, ["cuenta", "saldo"], solo_lectura=False)),
    "agregar_evento_agenda": (t_evento, _tool("agregar_evento_agenda", "Agrega un pago o recordatorio a la agenda, con aviso push.", {
        "titulo": {"type": "string"}, "fecha": {"type": "string", "description": "AAAA-MM-DD"}, "monto": {"type": "number"},
        "repite": {"type": "string", "enum": ["no", "mensual", "anual"]}, "avisar_dias_antes": {"type": "integer"}}, ["titulo", "fecha"], solo_lectura=False)),
    "agregar_ingreso_fijo": (t_ingreso_fijo, _tool("agregar_ingreso_fijo", "Registra un ingreso fijo mensual (sueldo, quincena) para proyectar el flujo de caja.", {
        "nombre": {"type": "string"}, "monto": {"type": "number"}, "dia": {"type": "integer", "description": "Día del mes (1-31)."}, "cuenta": _CUENTA},
        ["nombre", "monto", "dia"], solo_lectura=False)),
}
def t_crear(c, u, a, h):
    return mcp_total.crear(c, u, h, str(a.get("tabla") or ""), a.get("datos"))


def t_actualizar(c, u, a, h):
    return mcp_total.actualizar(c, u, h, str(a.get("tabla") or ""), a.get("id"), a.get("cambios"), a.get("filtros"), bool(a.get("confirmar")))


def t_borrar_total(c, u, a, h):
    return mcp_total.borrar(c, u, h, str(a.get("tabla") or ""), a.get("ids", a.get("id")), bool(a.get("confirmar")))


def t_deshacer(c, u, a, h):
    r = c.execute("SELECT * FROM mcp_log WHERE id=?", (int(a.get("cambio_id") or 0),)).fetchone()
    if not r or not r["deshacer"]:
        raise ValueError("Ese cambio no existe o no se puede deshacer.")
    if r["deshecho"]:
        raise ValueError("Ese cambio ya se deshizo.")
    texto = mcp_total.deshacer_foto(c, json.loads(r["deshacer"]))
    c.execute("UPDATE mcp_log SET deshecho=1 WHERE id=?", (r["id"],))
    c.commit()
    return {"ok": True, "mensaje": texto}


def t_config(c, u, a, h):
    return mcp_total.configurar(c, str(a.get("clave") or ""), a.get("valor"))


def t_cajitas(c, u, a, h):
    persona, banco = _cuenta(c, u, a.get("cuenta"), h)
    return mcp_total.configurar_cajitas(c, persona, banco, a.get("tasa_ea"), a.get("en_cajitas"))


TOTAL = {
    "crear": (t_crear, _tool("crear", "Crea filas en una tabla (consulta esquema para columnas y valores válidos). datos puede ser un objeto o una lista (máx. 50). "
                             "Para gastos e ingresos del día a día prefiere registrar_movimiento.", {
        "tabla": {"type": "string"}, "datos": {"type": ["object", "array"]}}, ["tabla", "datos"], solo_lectura=False)),
    "actualizar": (t_actualizar, _tool("actualizar", "Cambia columnas de una fila (id) o de varias (filtros + confirmar=true, máx. 200). "
                                       "Cambiar el nombre de una cuenta actualiza también sus movimientos y saldos.", {
        "tabla": {"type": "string"}, "id": {"type": "integer"}, "cambios": {"type": "object"}, "filtros": {"type": "object"}, "confirmar": {"type": "boolean"}},
        ["tabla", "cambios"], solo_lectura=False)),
    "borrar": (t_borrar_total, _tool("borrar", "Borra filas por id (máx. 50). Exige confirmar=true, y solo después de que la persona lo confirme. Borra también lo que depende "
                                     "(pagos de una deuda, aportes de una meta). Una cuenta con historial se archiva en vez de borrarse. Se puede deshacer.", {
        "tabla": {"type": "string"}, "ids": {"type": "array", "items": {"type": "integer"}}, "confirmar": {"type": "boolean"}}, ["tabla", "ids", "confirmar"], solo_lectura=False)),
    "deshacer": (t_deshacer, _tool("deshacer", "Revierte un cambio hecho con crear, actualizar o borrar usando su cambio_id.", {"cambio_id": {"type": "integer"}},
                                   ["cambio_id"], solo_lectura=False)),
    "configurar": (t_config, _tool("configurar", "Ajustes: nombres_familia (nombres de la familia en los bancos, uno por línea), hora_aviso (0-23), dia_extracto (1-28).", {
        "clave": {"type": "string"}, "valor": {}}, ["clave", "valor"], solo_lectura=False)),
    "configurar_cajitas": (t_cajitas, _tool("configurar_cajitas", "Fija la tasa E.A. de las cajitas y/o cuánto del saldo está en cajitas (cuenta Nu).", {
        "cuenta": _CUENTA, "tasa_ea": {"type": "number"}, "en_cajitas": {"type": "number"}}, ["cuenta"], solo_lectura=False)),
}
_ESCRITURAS = {}      # usuario -> instantes (límite de escrituras)


def _escribe_demasiado(uid, maximo=40, ventana=600):
    ahora = time.time()
    v = [t for t in _ESCRITURAS.get(uid, []) if ahora - t < ventana]
    v.append(ahora)
    _ESCRITURAS[uid] = v
    return len(v) > maximo


def _log(c, uid, nombre, args, texto, ok, foto=None):
    try:
        cur = c.execute("INSERT INTO mcp_log(creado,user_id,herramienta,args,resultado,ok,deshacer) VALUES(?,?,?,?,?,?,?)",
                        (time.strftime("%Y-%m-%d %H:%M:%S"), uid, nombre, json.dumps(args, ensure_ascii=False)[:600], str(texto)[:300], 1 if ok else 0,
                         json.dumps(foto, ensure_ascii=False, default=str) if foto else None))
        c.commit()
        return cur.lastrowid
    except Exception:
        return None


def _resp(i, resultado=None, error=None):
    r = {"jsonrpc": "2.0", "id": i}
    if error:
        r["error"] = error
    else:
        r["result"] = resultado
    return r


def procesar(msg, db, usuario, helpers):
    """Atiende un mensaje JSON-RPC. Devuelve la respuesta (dict) o None si es una notificación."""
    if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0":
        return _resp(None, error={"code": -32600, "message": "Solicitud inválida"})
    metodo, i, p = msg.get("method"), msg.get("id"), msg.get("params") or {}
    if i is None and metodo and metodo.startswith("notifications/"):
        return None
    if metodo == "initialize":
        pedida = p.get("protocolVersion")
        return _resp(i, {"protocolVersion": pedida if pedida in VERSIONES else VERSIONES[1], "capabilities": {"tools": {"listChanged": False}},
                         "serverInfo": {"name": "cuadre", "title": "Cuadre · finanzas de la familia", "version": "1.0.0"}, "instructions": INSTRUCCIONES})
    if metodo == "ping":
        return _resp(i, {})
    if metodo == "tools/list":
        n = helpers.get("escritura") or 0
        return _resp(i, {"tools": [t for _, t in HERRAMIENTAS.values()] + ([t for _, t in ESCRIBIR.values()] if n >= 1 else []) +
                         ([t for _, t in TOTAL.values()] if n >= 2 else [])})
    if metodo == "tools/call":
        nombre, args = p.get("name"), p.get("arguments") or {}
        args = args if isinstance(args, dict) else {}
        nivel_t = 2 if nombre in TOTAL else (1 if nombre in ESCRIBIR else 0)
        escribe = nivel_t > 0
        if nombre not in HERRAMIENTAS and not escribe:
            return _resp(i, error={"code": -32602, "message": f"Herramienta desconocida: {nombre}"})
        if (helpers.get("escritura") or 0) < nivel_t:
            msg = ("El control total está desactivado" if nivel_t == 2 else "La escritura está desactivada") + ". La persona puede activarlo en Cuadre → Conectar con una IA."
            return _resp(i, {"content": [{"type": "text", "text": msg}], "isError": True})
        if escribe and _escribe_demasiado(usuario["id"]):
            return _resp(i, {"content": [{"type": "text", "text": "Demasiadas escrituras seguidas; espera unos minutos."}], "isError": True})
        c = db()
        try:
            fn = TOTAL[nombre][0] if nombre in TOTAL else (ESCRIBIR[nombre][0] if nombre in ESCRIBIR else HERRAMIENTAS[nombre][0])
            datos = fn(c, usuario, args, helpers)
            foto = datos.pop("__deshacer__", None) if isinstance(datos, dict) else None
            if escribe:
                cid = _log(c, usuario["id"], nombre, args, json.dumps(datos, ensure_ascii=False) if not isinstance(datos, str) else datos, True, foto)
                if foto and cid and isinstance(datos, dict):
                    datos["cambio_id"] = cid
            texto = datos if isinstance(datos, str) else json.dumps(datos, ensure_ascii=False)
            return _resp(i, {"content": [{"type": "text", "text": texto}], "isError": False})
        except Exception as e:                       # el error se devuelve a la IA para que pueda corregir su llamada
            if escribe:
                _log(c, usuario["id"], nombre, args, f"Error: {e}", False)
            return _resp(i, {"content": [{"type": "text", "text": f"Error: {e}"}], "isError": True})
        finally:
            c.close()
    return _resp(i, error={"code": -32601, "message": f"Método no soportado: {metodo}"})

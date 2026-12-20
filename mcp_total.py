"""Control total para la IA (nivel 2 del MCP): lectura, creación, edición y borrado de los datos de Cuadre con guardas de seguridad.
Solo opera sobre una lista cerrada de tablas y columnas. Nunca toca usuarios, claves, passkeys, tokens ni claves de API.
Todo cambio se registra con una foto del estado anterior, así que se puede deshacer (herramienta `deshacer` o botón en Conectar)."""
import hashlib
import json
import secrets
from datetime import date

import captura
import lector
import saldos

MAX_FILAS = 50          # filas por llamada de crear/borrar
MAX_MASIVO = 200        # filas por actualización masiva
TOPE = 100_000_000

# tipo de cada columna: int, num (positivo), numneg (puede ser negativo), text, fecha, bool, user, cat, enum:a|b
TABLAS = {
    "movs": {"desc": "Movimientos (ingresos y gastos). monto negativo = gasto, positivo = ingreso. Los de extracto llevan fuente='extracto'.",
             "cols": {"user_id": "user", "banco": "text", "fecha": "fecha", "descripcion": "text", "monto": "numneg", "categoria": "cat",
                      "estado": "enum:confirmado|provisional"},
             "solo_lectura": ["id", "origen", "fuente", "archivo"], "req": ["descripcion", "monto"]},
    "cuentas": {"desc": "Cuentas (Nu, Nequi, Daviplata, tarjetas). nombre es la llave de sus movimientos y saldos.",
                "cols": {"user_id": "user", "nombre": "text", "entidad": "text", "tipo": "enum:ahorros|corriente|bajo_monto|tarjeta", "exenta": "bool",
                         "ultimos4": "text", "activa": "bool", "cuota_manejo": "num0", "manejo_cond": "enum:siempre|sin_uso"},
                "solo_lectura": ["id"], "req": ["nombre"]},
    "deudas": {"desc": "Deudas: direccion 'debo' o 'me_deben'. origen='tarjeta' son compras a cuotas que se sincronizan solas con el extracto.",
               "cols": {"user_id": "user", "nombre": "text", "tipo": "text", "direccion": "enum:debo|me_deben", "principal": "num", "n_cuotas": "int",
                        "cuota": "num0", "tasa_ea": "num0", "primera_cuota": "fecha", "palabra_clave": "text", "notas": "text", "activo": "bool",
                        "restante": "num0", "cuotas_fact": "int"},
               "solo_lectura": ["id", "origen", "tasa_mv", "clave_ext"], "req": ["nombre", "principal", "n_cuotas", "primera_cuota"]},
    "deuda_pagos": {"desc": "Pagos hechos a una deuda. tipo 'cuota' o 'abono' (abono extra a capital).",
                    "cols": {"deuda_id": "int", "fecha": "fecha", "monto": "num", "tipo": "enum:cuota|abono", "nota": "text"},
                    "solo_lectura": ["id", "mov_id"], "req": ["deuda_id", "monto"]},
    "metas": {"desc": "Metas de ahorro. periodo 'total' (con fecha_limite) o 'mensual'.",
              "cols": {"user_id": "user", "nombre": "text", "objetivo": "num", "periodo": "enum:total|mensual", "fecha_limite": "fecha",
                       "bono_ea": "num0", "banco": "text", "avisar": "bool", "activa": "bool"},
              "solo_lectura": ["id"], "req": ["nombre", "objetivo"]},
    "meta_aportes": {"desc": "Aportes a una meta (monto negativo = retiro).",
                     "cols": {"meta_id": "int", "fecha": "fecha", "monto": "numneg", "nota": "text"}, "solo_lectura": ["id"], "req": ["meta_id", "monto"]},
    "presupuestos": {"desc": "Límite mensual de gasto por categoría.", "cols": {"categoria": "cat", "limite": "num"}, "solo_lectura": ["id"], "req": ["categoria", "limite"]},
    "recordatorios": {"desc": "Eventos de la agenda y recordatorios con aviso push. repite: no|mensual|anual.",
                      "cols": {"titulo": "text", "dia": "int", "antes": "int", "para": "int", "activo": "bool", "fecha": "fecha", "monto": "num0",
                               "repite": "enum:no|mensual|anual"}, "solo_lectura": ["id"], "req": ["titulo", "fecha"]},
    "ingresos_fijos": {"desc": "Ingresos que llegan cada mes (sueldo, quincenas), para proyectar el flujo.",
                       "cols": {"user_id": "user", "nombre": "text", "monto": "num", "dia": "int", "banco": "text", "activo": "bool"},
                       "solo_lectura": ["id"], "req": ["nombre", "monto", "dia"]},
    "reglas": {"desc": "Reglas de categorización: si la descripción contiene kw, la categoría es categoria.", "cols": {"kw": "text", "categoria": "cat"},
               "solo_lectura": ["id"], "req": ["kw", "categoria"]},
    "saldos": {"desc": "Saldos de partida de cada cuenta (el estimado se calcula sumando los movimientos posteriores).",
               "cols": {"user_id": "user", "banco": "text", "fecha": "fecha", "saldo": "numneg", "fuente": "enum:manual|extracto"},
               "solo_lectura": ["id", "corte_id"], "req": ["banco", "saldo"]},
    "pagos_tarjeta": {"desc": "Pago de la tarjeta de crédito por ciclo (del extracto).",
                      "cols": {"user_id": "user", "banco": "text", "fecha_limite": "fecha", "pago_minimo": "num0", "a_pagar": "num0", "deuda_total": "num0",
                               "pagado": "bool", "corte": "fecha", "cupo": "num0", "usado": "num0", "disponible": "num0"},
                      "solo_lectura": ["id"], "req": ["user_id", "banco", "fecha_limite"]},
    "asesor_acciones": {"desc": "Plan de acción del asesor. estado: pendiente|hecha.", "cols": {"texto": "text", "estado": "enum:pendiente|hecha"},
                        "solo_lectura": ["id", "user_id", "hist_id", "creado"], "req": ["texto"]},
}
HIJOS = {"deudas": [("deuda_pagos", "deuda_id")], "metas": [("meta_aportes", "meta_id")]}
CONFIG_PERMITIDA = {"nombres_familia": "texto", "hora_aviso": "0-23", "dia_extracto": "1-28"}


def esquema():
    out = {}
    for t, d in TABLAS.items():
        out[t] = {"descripcion": d["desc"], "columnas": {**{c: tp for c, tp in d["cols"].items()}, **{c: "solo lectura" for c in d["solo_lectura"]}},
                  "obligatorias_al_crear": d["req"]}
    return {"tablas": out, "config": CONFIG_PERMITIDA,
            "notas": ["Fechas AAAA-MM-DD. Montos en pesos. bool = 0 o 1.", "Excluido por seguridad: usuarios, claves, passkeys, tokens y claves de API.",
                      "borrar y actualizar masivo exigen confirmar=true; cada cambio devuelve cambio_id para poder usar deshacer."]}


def _valor(tipo, v, nombre, h, c):
    if tipo == "int":
        return int(v)
    if tipo in ("num", "num0", "numneg"):
        x = float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else captura.numero_es(str(v))
        if tipo == "num" and x <= 0:
            raise ValueError(f"{nombre} debe ser mayor a cero")
        if tipo == "num0" and x < 0:
            raise ValueError(f"{nombre} no puede ser negativo")
        if abs(x) > TOPE:
            raise ValueError(f"{nombre} supera el tope de seguridad")
        return x
    if tipo == "bool":
        return 1 if str(v).lower() in ("1", "true", "si", "sí", "yes") else 0
    if tipo == "fecha":
        if v in (None, ""):
            return None
        return date.fromisoformat(str(v)).isoformat()
    if tipo == "user":
        if not c.execute("SELECT 1 FROM users WHERE id=?", (int(v),)).fetchone():
            raise ValueError(f"{nombre}: no existe ese usuario (ids: " + ", ".join(f"{r['id']}={r['nombre']}" for r in c.execute("SELECT id,nombre FROM users")) + ")")
        return int(v)
    if tipo == "cat":
        if v not in h["CATEGORIAS"]:
            raise ValueError(f"{nombre} no válida. Opciones: " + ", ".join(h["CATEGORIAS"]))
        return v
    if tipo.startswith("enum:"):
        if v not in tipo[5:].split("|"):
            raise ValueError(f"{nombre} debe ser uno de: " + ", ".join(tipo[5:].split("|")))
        return v
    return str(v)[:500] if v is not None else None


def _spec(tabla):
    if tabla not in TABLAS:
        raise ValueError(f"Tabla no permitida: {tabla}. Permitidas: " + ", ".join(TABLAS))
    return TABLAS[tabla]


def _limpiar(tabla, datos, h, c, parcial=False):
    sp = _spec(tabla)
    if not isinstance(datos, dict) or not datos:
        raise ValueError("datos debe ser un objeto con columnas y valores")
    malas = [k for k in datos if k not in sp["cols"]]
    if malas:
        raise ValueError(f"Columnas no permitidas en {tabla}: {', '.join(malas)}. Escribibles: {', '.join(sp['cols'])}")
    out = {}
    for k, v in datos.items():
        try:
            out[k] = _valor(sp["cols"][k], v, k, h, c)
        except (ValueError, TypeError) as e:
            raise ValueError(f"{k}: {e}")
    if not parcial:
        faltan = [k for k in sp["req"] if k not in out]
        if faltan:
            raise ValueError(f"Faltan columnas obligatorias: {', '.join(faltan)}")
    return out


def _fila(r):
    return {k: r[k] for k in r.keys()}


# ---------- lectura ----------
_OPS = (">=", "<=", "!=", ">", "<", "~")


def consultar(c, tabla, filtros=None, columnas=None, orden=None, limite=50, ocultar=lambda x: x):
    sp = _spec(tabla)
    todas = ["id"] + list(sp["cols"]) + sp["solo_lectura"][1:]
    cols = [x for x in (columnas or todas) if x in todas] or todas
    w, p = ["1=1"], []
    for k, v in (filtros or {}).items():
        op = next((o for o in _OPS if k.endswith(o)), "=")
        col = k[:-len(op)] if op != "=" else k
        if col not in todas:
            raise ValueError(f"Filtro con columna desconocida: {col}")
        if op == "~":
            w.append(f"lower({col}) LIKE ?"); p.append(f"%{str(v).lower()}%")
        else:
            w.append(f"{col}{op}?"); p.append(v)
    col_o, desc = (orden or "id DESC").rsplit(" ", 1) if orden and " " in orden else ((orden or "id"), "DESC" if not orden else "ASC")
    if col_o not in todas:
        col_o, desc = "id", "DESC"
    lim = max(1, min(int(limite or 50), 200))
    rows = c.execute(f"SELECT {', '.join(cols)} FROM {tabla} WHERE {' AND '.join(w)} ORDER BY {col_o} {'DESC' if desc.upper() == 'DESC' else 'ASC'} LIMIT ?", p + [lim]).fetchall()
    out = [_fila(r) for r in rows]
    if tabla == "movs":
        for r in out:
            if "descripcion" in r:
                r["descripcion"] = ocultar(r["descripcion"])
    return {"tabla": tabla, "filas": out, "total_devuelto": len(out)}


# ---------- escritura ----------
def _insertar(c, tabla, d, u, h):
    if tabla == "movs":
        d.setdefault("user_id", u["id"]); d.setdefault("banco", "Efectivo"); d.setdefault("fecha", date.today().isoformat())
        if not d.get("categoria"):
            reglas = [(r["kw"], r["categoria"]) for r in c.execute("SELECT kw,categoria FROM reglas")]
            d["categoria"] = lector.categoria(d["descripcion"], reglas)
        d.setdefault("estado", "confirmado" if d["banco"] == "Efectivo" else "provisional")
        d.update(origen="manual", fuente="mcp", hash=hashlib.sha256(f"mcp{secrets.token_hex(8)}".encode()).hexdigest())
    elif tabla == "saldos":
        d.setdefault("user_id", u["id"]); d.setdefault("fecha", date.today().isoformat()); d.setdefault("fuente", "manual")
        d["corte_id"] = c.execute("SELECT COALESCE(MAX(id),0) m FROM movs").fetchone()["m"]
        ya = c.execute("SELECT id FROM saldos WHERE user_id=? AND banco=? AND fecha=? AND fuente=?", (d["user_id"], d["banco"], d["fecha"], d["fuente"])).fetchone()
        if ya:
            raise ValueError(f"Ya hay un saldo de esa cuenta en esa fecha (id {ya['id']}); actualízalo.")
    elif tabla == "cuentas":
        d.setdefault("user_id", u["id"]); d.setdefault("entidad", d["nombre"]); d.setdefault("tipo", "ahorros")
    elif tabla in ("deudas", "metas", "ingresos_fijos"):
        d.setdefault("user_id", u["id"])
    elif tabla == "recordatorios":
        d.setdefault("para", u["id"]); d["dia"] = date.fromisoformat(d["fecha"]).day; d.setdefault("repite", "no"); d.setdefault("antes", 1)
    elif tabla == "asesor_acciones":
        d["user_id"] = u["id"]; d["creado"] = date.today().isoformat()
    cols = list(d)
    cur = c.execute(f"INSERT INTO {tabla}({','.join(cols)}) VALUES({','.join('?' * len(cols))})", [d[k] for k in cols])
    return cur.lastrowid


def crear(c, u, h, tabla, datos):
    filas = datos if isinstance(datos, list) else [datos]
    if len(filas) > MAX_FILAS:
        raise ValueError(f"Máximo {MAX_FILAS} filas por llamada")
    ids = []
    try:
        for d in filas:
            ids.append(_insertar(c, tabla, _limpiar(tabla, d, h, c), u, h))
    except Exception:
        c.rollback()
        raise
    c.commit()
    return {"ok": True, "creadas": ids, "mensaje": f"{len(ids)} fila(s) creadas en {tabla}.", "__deshacer__": {"accion": "crear", "tabla": tabla, "ids": ids}}


def _renombrar_cuenta(c, viejo, nuevo_nombre):
    if nuevo_nombre != viejo["nombre"]:
        for t in ("movs", "saldos", "pagos_tarjeta"):
            c.execute(f"UPDATE {t} SET banco=? WHERE user_id=? AND banco=?", (nuevo_nombre, viejo["user_id"], viejo["nombre"]))


def actualizar(c, u, h, tabla, id_, cambios, filtros=None, confirmar=False):
    _spec(tabla)
    if filtros:
        if not confirmar:
            raise ValueError("Una actualización masiva exige confirmar=true. Revisa primero con consultar qué filas afecta.")
        ids = _ids_por_filtro(c, tabla, filtros)
        if len(ids) > MAX_MASIVO:
            raise ValueError(f"Afecta a más de {MAX_MASIVO} filas; acota el filtro.")
    else:
        ids = [int(id_)]
    nuevo = _limpiar(tabla, cambios, h, c, parcial=True)
    antes = []
    try:
        for i in ids:
            r = c.execute(f"SELECT * FROM {tabla} WHERE id=?", (i,)).fetchone()
            if not r:
                raise ValueError(f"No existe {tabla} con id {i}")
            antes.append({"id": i, "cols": {k: r[k] for k in nuevo}, "cuenta": (_fila(r) if tabla == "cuentas" else None)})
            c.execute(f"UPDATE {tabla} SET {', '.join(k + '=?' for k in nuevo)} WHERE id=?", [*nuevo.values(), i])
            if tabla == "cuentas" and "nombre" in nuevo:
                _renombrar_cuenta(c, r, nuevo["nombre"])
    except Exception:
        c.rollback()
        raise
    c.commit()
    return {"ok": True, "actualizadas": ids, "mensaje": f"{len(ids)} fila(s) de {tabla} actualizadas.", "__deshacer__": {"accion": "actualizar", "tabla": tabla, "antes": antes}}


def _ids_por_filtro(c, tabla, filtros):
    sp = _spec(tabla)
    todas = ["id"] + list(sp["cols"]) + sp["solo_lectura"][1:]
    w, p = [], []
    for k, v in filtros.items():
        op = next((o for o in _OPS if k.endswith(o)), "=")
        col = k[:-len(op)] if op != "=" else k
        if col not in todas:
            raise ValueError(f"Filtro con columna desconocida: {col}")
        if op == "~":
            w.append(f"lower({col}) LIKE ?"); p.append(f"%{str(v).lower()}%")
        else:
            w.append(f"{col}{op}?"); p.append(v)
    return [r["id"] for r in c.execute(f"SELECT id FROM {tabla} WHERE {' AND '.join(w)} LIMIT {MAX_MASIVO + 1}", p).fetchall()]


def borrar(c, u, h, tabla, ids, confirmar):
    _spec(tabla)
    if not confirmar:
        raise ValueError("Borrar exige confirmar=true. Pídele a la persona que lo confirme antes de enviarlo.")
    ids = [int(x) for x in (ids if isinstance(ids, list) else [ids])]
    if not ids or len(ids) > MAX_FILAS:
        raise ValueError(f"Indica entre 1 y {MAX_FILAS} ids")
    foto, archivadas = [], []
    try:
        for i in ids:
            r = c.execute(f"SELECT * FROM {tabla} WHERE id=?", (i,)).fetchone()
            if not r:
                raise ValueError(f"No existe {tabla} con id {i}")
            if tabla == "cuentas" and c.execute("SELECT 1 FROM movs WHERE user_id=? AND banco=? LIMIT 1", (r["user_id"], r["nombre"])).fetchone():
                archivadas.append({"id": i, "activa": r["activa"]})        # con historial: se archiva, como en la app
                c.execute("UPDATE cuentas SET activa=0 WHERE id=?", (i,))
                continue
            hijos = {}
            for ht, fk in HIJOS.get(tabla, []):
                hijos[ht] = [_fila(x) for x in c.execute(f"SELECT * FROM {ht} WHERE {fk}=?", (i,)).fetchall()]
                c.execute(f"DELETE FROM {ht} WHERE {fk}=?", (i,))
            foto.append({"fila": _fila(r), "hijos": hijos})
            c.execute(f"DELETE FROM {tabla} WHERE id=?", (i,))
    except Exception:
        c.rollback()
        raise
    c.commit()
    msg = f"{len(foto)} fila(s) borradas de {tabla}" + (f" y {len(archivadas)} cuenta(s) archivadas por tener historial" if archivadas else "") + "."
    return {"ok": True, "mensaje": msg, "__deshacer__": {"accion": "borrar", "tabla": tabla, "foto": foto, "archivadas": archivadas}}


def deshacer_foto(c, d):
    """Revierte un cambio a partir de su foto. Devuelve un texto."""
    acc, tabla = d["accion"], d["tabla"]
    _spec(tabla)
    if acc == "crear":
        for i in d["ids"]:
            c.execute(f"DELETE FROM {tabla} WHERE id=?", (i,))
        txt = f"Quité {len(d['ids'])} fila(s) creadas en {tabla}."
    elif acc == "actualizar":
        for a in d["antes"]:
            cols = a["cols"]
            actual = c.execute("SELECT nombre,user_id FROM cuentas WHERE id=?", (a["id"],)).fetchone() if (tabla == "cuentas" and "nombre" in cols) else None
            if cols:
                c.execute(f"UPDATE {tabla} SET {', '.join(k + '=?' for k in cols)} WHERE id=?", [*cols.values(), a["id"]])
            if actual and actual["nombre"] != cols["nombre"]:         # devolver también el nombre en los movimientos y saldos de la cuenta
                for t in ("movs", "saldos", "pagos_tarjeta"):
                    c.execute(f"UPDATE {t} SET banco=? WHERE user_id=? AND banco=?", (cols["nombre"], actual["user_id"], actual["nombre"]))
        txt = f"Devolví {len(d['antes'])} fila(s) de {tabla} a su estado anterior."
    elif acc == "borrar":
        for x in d["foto"]:
            cols = list(x["fila"])
            c.execute(f"INSERT OR REPLACE INTO {tabla}({','.join(cols)}) VALUES({','.join('?' * len(cols))})", [x["fila"][k] for k in cols])
            for ht, filas in x["hijos"].items():
                for f in filas:
                    cs = list(f)
                    c.execute(f"INSERT OR REPLACE INTO {ht}({','.join(cs)}) VALUES({','.join('?' * len(cs))})", [f[k] for k in cs])
        for a in d.get("archivadas", []):
            c.execute("UPDATE cuentas SET activa=? WHERE id=?", (a["activa"], a["id"]))
        txt = f"Restauré {len(d['foto']) + len(d.get('archivadas', []))} fila(s) de {tabla}."
    else:
        raise ValueError("Cambio desconocido")
    c.commit()
    return txt


def configurar(c, clave, valor):
    import avisos
    if clave not in CONFIG_PERMITIDA:
        raise ValueError("Clave no permitida. Permitidas: " + ", ".join(CONFIG_PERMITIDA))
    antes = c.execute("SELECT valor FROM config WHERE clave=?", (clave,)).fetchone()
    if clave == "nombres_familia":
        v = "\n".join(x.strip() for x in str(valor).replace(",", "\n").split("\n") if x.strip())[:600]
        lector.set_nombres(v)
    elif clave == "hora_aviso":
        v = str(max(0, min(23, int(valor))))
    else:
        v = str(max(1, min(28, int(valor))))
    c.execute("INSERT OR REPLACE INTO config(clave,valor) VALUES(?,?)", (clave, v))
    c.commit()
    return {"ok": True, "mensaje": f"{clave} = {v}", "antes": antes["valor"] if antes else None}


def configurar_cajitas(c, persona, banco, ea=None, en_cajitas=None):
    import avisos
    if ea is not None:
        c.execute("""INSERT INTO rend_cfg(user_id,banco,ea_actual) VALUES(?,?,?) ON CONFLICT(user_id,banco) DO UPDATE SET ea_actual=excluded.ea_actual""",
                  (persona, banco, float(ea)))
    if en_cajitas is not None:
        c.execute("""INSERT INTO rend_cfg(user_id,banco,cajitas_base,base_fecha) VALUES(?,?,?,?)
            ON CONFLICT(user_id,banco) DO UPDATE SET cajitas_base=excluded.cajitas_base, base_fecha=excluded.base_fecha""",
                  (persona, banco, float(en_cajitas), avisos.ahora().date().isoformat()))
    c.commit()
    return {"ok": True, "mensaje": f"Cajitas de {banco} actualizadas."}

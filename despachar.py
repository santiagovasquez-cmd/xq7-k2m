"""Despacho automático (corre en GitHub Actions cada ~5 min; también local con EFFI_AUTH).
Orden de Effi en «En alistamiento» (el cliente confirmó por WhatsApp) -> remisión -> guía con la transportadora favorita de la ciudad.
Seguro por diseño: idempotency_key fijo por orden/remisión (reintentar nunca duplica) y no imprime datos de clientes.
Uso: python despachar.py [--dry] [--orden SUCURAL:ID --forzar]"""
import json, os, re, sys, urllib.request, urllib.error, datetime as dt
sys.stdout.reconfigure(encoding="utf8")
DRY = "--dry" in sys.argv
URL = "https://effi.com.co/mcp"
SES = {}
SUC, CC, REM_TIPO = 1, 1, 4            # sucursal Principal, centro de costos 1, tipo 4 = remisión de venta
FORMA_PAGO = 2                          # «Contado a 1 día» (deja el recaudo pendiente)
PESO, VOL, ALTO, ANCHO, LARGO = 1, 1, 20, 20, 20   # paquete estándar (1 kg, 20x20x20)
PRUEBA = ("PRUEBA", "NO ENVIAR", "NO DESPACHAR")

def rpc(metodo, params=None, nid=1):
    h = {"Authorization": os.environ["EFFI_AUTH"], "Content-Type": "application/json",
         "Accept": "application/json, text/event-stream", "User-Agent": "mcp-client"}; h.update(SES)
    b = {"jsonrpc": "2.0", "method": metodo}
    if params is not None: b["params"] = params
    if nid: b["id"] = nid
    r = urllib.request.urlopen(urllib.request.Request(URL, json.dumps(b).encode(), h), timeout=90)
    if r.headers.get("mcp-session-id"): SES["Mcp-Session-Id"] = r.headers["mcp-session-id"]
    t = r.read().decode("utf8")
    if t.lstrip().startswith(("event:", "data:")): t = [l[5:] for l in t.splitlines() if l.startswith("data:")][-1]
    return json.loads(t) if t.strip() else {}

def llamar(herramienta, args):
    """Devuelve (ok, datos|texto). Nunca lanza por errores de negocio."""
    try:
        r = rpc("tools/call", {"name": herramienta, "arguments": args}, nid=abs(hash(json.dumps(args, sort_keys=True))) % 10**6 + 10)
    except urllib.error.HTTPError as e:
        return False, f"HTTP {e.code}: {e.read().decode('utf8', 'ignore')[:300]}"
    res = r.get("result", r); txt = "".join(c.get("text", "") for c in res.get("content", [])) if isinstance(res, dict) else str(r)
    try: dato = json.loads(txt)
    except Exception: dato = txt
    malo = bool(res.get("isError")) if isinstance(res, dict) else True
    if isinstance(dato, dict) and ("error" in dato or dato.get("status") in (400, 401, 403, 404, 409, 422, 500)): malo = True
    return (not malo), dato

def limpio(x, secretos=()):
    s = x if isinstance(x, str) else json.dumps(x, ensure_ascii=False)
    for t in secretos:
        if t and len(str(t)) > 3: s = s.replace(str(t), "***")
    return re.sub(r"\d{7,}", "#", s)[:350]

def id_de(dato):
    """Saca el id de la transacción creada (o ya creada, en un 409)."""
    if isinstance(dato, dict):
        for k in ("id", "id_transaccion"):
            if str(dato.get(k, "")).isdigit(): return int(dato[k])
        for k in ("data", "registro", "remision", "transaccion"):
            if k in dato:
                r = id_de(dato[k]);
                if r: return r
        if isinstance(dato.get("data"), list) and dato["data"]: return id_de(dato["data"][0])
    m = re.search(r"(?:transacci[oó]n|id)[^\d]{0,25}(\d+)", json.dumps(dato, ensure_ascii=False)) if dato else None
    return int(m.group(1)) if m else None

def guia(rem_id, o, remitentes, fallos):
    """Crea la guía de una remisión. Prueba los remitentes hasta que el de la dirección del convenio acepte."""
    secretos = [o.get("nombre_cliente"), o.get("telefono_cliente"), o.get("direccion_cliente"), o.get("id_cliente")]
    for rem in remitentes:
        datos = {"idempotency_key": f"gui-{rem_id}-r{rem}", "sucursal": SUC, "transportadora": None, "recaudo": 1,
                 "cant_paquetes": 1, "peso_total": PESO, "volumen_total": VOL, "alto": ALTO, "ancho": ANCHO, "largo": LARGO,
                 "contenido": "Pedido en linea", "contenido_check": True, "valor_declarado": float(o["total"]), "valor_declarado_check": True,
                 "recibe_sabado": 1, "nota_guia": f"Pedido {o.get('name_venta_ecommerce') or ''}".strip(),
                 "t_trans_ref": [REM_TIPO], "sucursal_ref": [SUC], "id_ref": [rem_id], "centro_costos": [CC], "remitente": [int(rem)],
                 "destinatario": [int(o["cliente"])], "id_pais_destinatario": [int(o["pais_cliente"])],
                 "id_provincia_destinatario": [int(o["provincia_cliente"])], "id_ciudad_destinatario": [int(o["ciudad_cliente"])],
                 "direccion_destinatario": [o["direccion_cliente"].strip(" -") or "Sin dirección"], "referencia_destinatario": [""]}
        if DRY: print(f"  [dry] guía remisión {rem_id} remitente {rem}: {len(json.dumps(datos))} bytes"); return True
        ok, r = llamar("crear_recurso", {"recurso": "guia_transporte", "datos": datos})
        txt = limpio(r, secretos)
        if ok: print(f"  GUÍA creada (remisión {rem_id}, remitente {rem}): {txt[:200]}"); return True
        if "409" in txt[:12] or "ya fue creada" in txt.lower() or "idempotency" in txt.lower() or "ya tiene una gu" in txt.lower():
            print(f"  guía ya existía (remisión {rem_id})"); return True
        if "remitente" in txt.lower() and ("diferente" in txt.lower() or "dirección" in txt.lower() or "direccion" in txt.lower()):
            continue                      # remitente equivocado: probar el siguiente (falla antes de cobrar nada)
        fallos.append(f"guía remisión {rem_id}: {txt}"); print("  FALLO guía:", txt); return False
    fallos.append(f"guía remisión {rem_id}: ningún remitente aceptado"); print("  FALLO guía: ningún remitente aceptado"); return False

def main():
    if "EFFI_AUTH" not in os.environ: sys.exit("falta EFFI_AUTH")
    rpc("initialize", {"protocolVersion": "2025-03-26", "capabilities": {}, "clientInfo": {"name": "despacho", "version": "1"}})
    rpc("notifications/initialized", nid=None)
    hoy = dt.datetime.now(dt.timezone(dt.timedelta(hours=-6))).date(); desde = (hoy - dt.timedelta(days=4)).isoformat(); hasta = hoy.isoformat()
    ok, r = llamar("consultar_recurso", {"recurso": "remitente", "filtros": {}})
    remitentes = [x["codigo"] for x in r["data"] if x.get("vigente") == "1"] if ok else []
    if not remitentes: sys.exit(f"sin remitentes: {limpio(r)}")
    fallos = []; hechos = 0
    # 1) órdenes confirmadas (estado 2 = En alistamiento) -> remisión -> guía
    filtros = {"desde": desde, "hasta": hasta, "vigente": 1, "est_orden_v": 2, "por_pagina": 100}
    if "--orden" in sys.argv:
        s, i = sys.argv[sys.argv.index("--orden") + 1].split(":"); filtros = {"desde": "2026-12-01", "hasta": hasta, "id": i, "sucursal": s}
    ok, r = llamar("consultar_recurso", {"recurso": "orden_v", "filtros": filtros})
    if not ok: sys.exit(f"no pude leer órdenes: {limpio(r)}")
    ordenes = [o for o in r["data"] if "--forzar" in sys.argv or (o.get("vigente") == "1" and o.get("est_orden_v") == "2" and not o.get("id_remision_v"))]
    print(f"{hoy}: {len(ordenes)} orden(es) confirmada(s) por despachar")
    for o in ordenes:
        oid, nombre = o["id"], o.get("name_venta_ecommerce") or o["id"]
        if not os.environ.get("PRUEBA_OK") and any(k in (o.get("nombre_cliente", "") + " " + (o.get("observacion") or "")).upper() for k in PRUEBA):
            print(f"- orden {oid} ({nombre}): es de prueba, la salto"); continue
        print(f"- orden {oid} ({nombre}) total {o['total']}")
        det = o["lista_detalles"]; conv = re.search(r"Dropshipping:\s*(\w+)", o.get("observacion") or "")
        rem = {"idempotency_key": f"rem-{o['sucursal']}-{oid}", "action": 3, "json_ref": json.dumps([{"sucursal": int(o["sucursal"]), "id": int(oid)}]),
               "sucursal": int(o["sucursal"]), "bodega": int(o["bodega"]), "centro_costos": int(o["centro_costos"]),
               "fecha_entrega": hoy.isoformat(), "divisa": "CRC", "trm": 1, "cliente": int(o["cliente"]),
               "id_pais_cliente": int(o["pais_cliente"]), "id_provincia_cliente": int(o["provincia_cliente"]), "id_ciudad_cliente": int(o["ciudad_cliente"]),
               "direccion_cliente": o["direccion_cliente"].strip(" -") or "Sin dirección", "observacion": f"AUTO-DESPACHO Shopify {nombre}",
               "articulo": [int(d["articulo"]) for d in det], "descripcion": [d["descripcion"] for d in det], "cantidad": [float(d["cantidad"]) for d in det],
               "precio": [float(d["p_venta"]) for d in det], "descuento": [float(d["descuento"] or 0) for d in det], "gift": [int(d.get("gift") or 0) for d in det],
               "t_forma_pago": [FORMA_PAGO], "valor_forma_pago": [float(o["total"])]}
        if conv: rem["convenio_dropshipping"] = conv.group(1)
        if DRY: print(f"  [dry] remisión: {limpio(rem, [o.get('direccion_cliente')])[:200]}"); guia(0, o, remitentes, fallos); continue
        ok, r = llamar("crear_recurso", {"recurso": "remision_v", "datos": rem}); txt = limpio(r, [o.get("nombre_cliente"), o.get("telefono_cliente"), o.get("direccion_cliente")])
        rid = id_de(r) if (ok or "409" in txt[:12] or "ya fue creada" in txt.lower()) else None
        if not rid: fallos.append(f"remisión orden {oid}: {txt}"); print("  FALLO remisión:", txt); continue
        print(f"  remisión {rid} lista"); hechos += guia(rid, o, remitentes, fallos)
    # 2) remisiones de este sistema que se quedaron sin guía (reintento seguro por idempotency_key)
    ok, r = llamar("consultar_recurso", {"recurso": "remision_v", "filtros": {"desde": desde, "hasta": hasta, "vigente": 1, "por_pagina": 100}})
    if ok:
        for m in r.get("data", []):
            if not (m.get("observacion") or "").startswith("AUTO-DESPACHO") or any(k in (m.get("nombre_cliente", "")).upper() for k in PRUEBA): continue
            if DRY: continue
            guia(int(m["id"]), m, remitentes, fallos)
    if fallos:
        print("\nFALLOS:"); [print(" *", f) for f in fallos]; sys.exit(1)
    print("Listo.")
main()

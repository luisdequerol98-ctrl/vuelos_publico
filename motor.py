"""Motor de revisiones: consulta las fuentes, combina ida y vuelta, propone
alternativas más baratas, analiza la hora de búsqueda y decide si avisar."""
from __future__ import annotations

import json
import logging
import math
import queue
import random
import threading
from collections import defaultdict
from datetime import date, datetime, timedelta
from statistics import mean

import avisos
import db
import fuentes

log = logging.getLogger("buscador.motor")

EXTENSION = 5   # días antes y después de tu rango que también se exploran
FLEX_ALT = 2    # días de duración de más y de menos que también se exploran
RT_TOP = 12     # combinaciones que se comprueban como billete de ida y vuelta en Google
CORTE_GOOGLE = 8   # fallos seguidos (cada uno ya con su reintento) tras los que se deja descansar a Google
ESPERA_GOOGLE = (180, 300)   # segundos de ese descanso; si luego vuelve a cortar, se deja para otra revisión

# Cuantas más consultas, más rechaza Google. Dos veces al día se miran todas las fechas; el resto
# de revisiones son rápidas: solo las fechas más baratas, y lo demás se hereda de la anterior.
COMPLETAS_DIA = 2
SEPARACION_COMPLETAS = timedelta(hours=8)
MEMORIA = timedelta(hours=24)   # antigüedad máxima de un precio heredado
RAPIDA_FECHAS = 8     # fechas más baratas de cada tramo
RAPIDA_HUECOS = 8     # fechas sin precio reciente (al azar) que se vuelven a probar
RAPIDA_RT = 8         # combinaciones que se comprueban como billete de ida y vuelta
SEPARACION_SERPAPI = timedelta(hours=20)   # la reserva, como mucho una vez al día por alerta (250 al mes gratis)
FRANJAS = [("Madrugada", 0, 6), ("Mañana", 6, 12), ("Tarde", 12, 18), ("Noche", 18, 24)]
DIAS_SEMANA = ["lunes", "martes", "miércoles", "jueves", "viernes", "sábado", "domingo"]

ESTADO = {"ocupado": False, "texto": "", "paso": 0, "total": 0, "alerta_id": None,
          "ultima_fin": None}
_cola: "queue.Queue[tuple[int | None, str]]" = queue.Queue()


def _d(iso: str) -> date:
    return date.fromisoformat(iso)


def ahora_iso() -> str:
    return datetime.now().isoformat(timespec="seconds")


# ---------------------------------------------------------------- alcance de búsqueda

def alcance(a: dict) -> dict | None:
    """Fechas que se consultan: tu rango ± EXTENSION días y duraciones ± FLEX_ALT."""
    manana = date.today() + timedelta(days=1)
    desde, hasta = _d(a["fecha_desde"]), _d(a["fecha_hasta"])
    n_min = max(1, a["dias"] - a["flex"] - FLEX_ALT)
    n_max = a["dias"] + a["flex"] + FLEX_ALT
    ida_desde = max(manana, desde - timedelta(days=EXTENSION))
    ida_hasta = hasta + timedelta(days=EXTENSION - n_min)
    vuelta_desde = ida_desde + timedelta(days=n_min)
    vuelta_hasta = hasta + timedelta(days=EXTENSION)
    if ida_hasta < ida_desde:
        return None
    return {"n_min": n_min, "n_max": n_max, "ida_desde": ida_desde, "ida_hasta": ida_hasta,
            "vuelta_desde": vuelta_desde, "vuelta_hasta": vuelta_hasta}


def caducada(a: dict) -> bool:
    ultima_salida = _d(a["fecha_hasta"]) - timedelta(days=max(1, a["dias"] - a["flex"]))
    return ultima_salida <= date.today()


def _rango(desde: date, hasta: date) -> list[str]:
    return [(desde + timedelta(days=i)).isoformat() for i in range((hasta - desde).days + 1)]


# ---------------------------------------------------------------- combinaciones

def max_minutos(a: dict) -> int | None:
    return int(round(a["max_horas"] * 60)) if a.get("max_horas") else None


def personas_de(a: dict) -> int:
    """Adultos que viajan. Los precios se comparan y guardan siempre por persona."""
    return max(1, int(a.get("personas") or 1))


def _supera(minutos, limite) -> bool:
    """Si no se conoce la duración (algunas tarifas de Aviasales), no se descarta."""
    return bool(limite and minutos and minutos > limite)


def combinaciones(a: dict, al: dict, tarifas: list[dict], fuentes_ok: set[str] | None = None,
                  solo_directos: bool = False, max_min: int | None = None) -> list[dict]:
    """Todas las parejas ida/vuelta posibles con su precio más barato.

    Para cada pareja se queda con lo más barato entre sumar dos billetes de solo ida
    (pueden ser de webs distintas) o un billete de ida y vuelta. Con max_min se descartan
    los trayectos que tardan más de ese tiempo (con escalas incluidas).
    """
    ida, vuelta, iv = {}, {}, {}

    def guardar(dic, clave, t):
        if clave not in dic or t["precio"] < dic[clave]["precio"]:
            dic[clave] = t

    for t in tarifas:
        if fuentes_ok and t["fuente"] not in fuentes_ok:
            continue
        if solo_directos and (t.get("escalas") or 0) > 0:
            continue
        if _supera(t.get("duracion_min"), max_min) or _supera(t.get("duracion_vuelta_min"), max_min):
            continue
        if t["tramo"] == "ida":
            guardar(ida, t["fecha"], t)
        elif t["tramo"] == "vuelta":
            guardar(vuelta, t["fecha"], t)
        elif t.get("fecha_vuelta"):
            guardar(iv, (t["fecha"], t["fecha_vuelta"]), t)

    pares = set()
    for di in ida:
        for n in range(al["n_min"], al["n_max"] + 1):
            r = (_d(di) + timedelta(days=n)).isoformat()
            if r in vuelta:
                pares.add((di, r))
    pares |= {k for k in iv if al["n_min"] <= (_d(k[1]) - _d(k[0])).days <= al["n_max"]}

    lo, hi = a["dias"] - a["flex"], a["dias"] + a["flex"]
    salida = []
    for di, r in pares:
        opciones = []
        if di in ida and r in vuelta:
            opciones.append({"tipo": "separados",
                             "precio": round(ida[di]["precio"] + vuelta[r]["precio"], 2),
                             "tramo_ida": ida[di], "tramo_vuelta": vuelta[r]})
        if (di, r) in iv:
            opciones.append({"tipo": "ida_vuelta", "precio": iv[(di, r)]["precio"],
                             "tramo_ida": iv[(di, r)], "tramo_vuelta": None})
        mejor = min(opciones, key=lambda o: o["precio"])
        n = (_d(r) - _d(di)).days
        mejor.update(ida=di, vuelta=r, dias=n,
                     en_rango=a["fecha_desde"] <= di and r <= a["fecha_hasta"] and lo <= n <= hi)
        salida.append(mejor)
    salida.sort(key=lambda c: (c["precio"], c["ida"], c["dias"]))
    return salida


def _mas_barata(combos: list[dict], filtro=lambda c: True) -> dict | None:
    candidatos = [c for c in combos if filtro(c)]
    return min(candidatos, key=lambda c: c["precio"]) if candidatos else None


def analizar(a: dict, al: dict, tarifas: list[dict]) -> dict:
    directos, limite = bool(a["solo_directos"]), max_minutos(a)
    combos = combinaciones(a, al, tarifas, solo_directos=directos, max_min=limite)
    mejor = _mas_barata(combos, lambda c: c["en_rango"])
    por_fuente = {}
    for f in fuentes.NOMBRES:
        m = _mas_barata(combinaciones(a, al, tarifas, {f}, directos, limite), lambda c: c["en_rango"])
        if m:
            por_fuente[f] = m["precio"]
    con_escalas = combinaciones(a, al, tarifas, solo_directos=False, max_min=limite) if directos else None
    sin_limite = combinaciones(a, al, tarifas, solo_directos=directos) if limite else None
    return {"combos": combos, "mejor": mejor, "por_fuente": por_fuente, "con_escalas": con_escalas,
            "sin_limite": sin_limite}


def duraciones(c: dict) -> tuple[int | None, int | None]:
    """(minutos de la ida, minutos de la vuelta) de una combinación."""
    if c["tipo"] == "separados":
        return c["tramo_ida"].get("duracion_min"), c["tramo_vuelta"].get("duracion_min")
    return c["tramo_ida"].get("duracion_min"), c["tramo_ida"].get("duracion_vuelta_min")


# ---------------------------------------------------------------- alternativas

def _texto_fechas(c: dict) -> str:
    return f"{avisos.fecha_corta(c['ida'])} → {avisos.fecha_corta(c['vuelta'])} · {c['dias']} días"


def alternativas(a: dict, res: dict, horario: dict | None = None) -> list[dict]:
    combos, mejor = res["combos"], res["mejor"]
    if not combos:
        return []
    base = mejor["precio"] if mejor else None
    umbral = max(5.0, base * 0.03) if base else 0

    def ahorra(c):
        return c is not None and (base is None or base - c["precio"] >= umbral)

    def alt(tipo, titulo, c, texto=None):
        return {"tipo": tipo, "titulo": titulo, "precio": c["precio"],
                "ahorro": round(base - c["precio"], 2) if base else None,
                "texto": texto or _texto_fechas(c), "combo": c}

    desde, hasta = a["fecha_desde"], a["fecha_hasta"]
    lo, hi = a["dias"] - a["flex"], a["dias"] + a["flex"]
    en_fechas = lambda c: desde <= c["ida"] and c["vuelta"] <= hasta
    en_duracion = lambda c: lo <= c["dias"] <= hi
    salida = []

    # 1. Otra duración, dentro de tus fechas
    for filtro in (lambda c: c["dias"] < lo, lambda c: c["dias"] > hi):
        c = _mas_barata(combos, lambda c, f=filtro: en_fechas(c) and f(c))
        if ahorra(c):
            salida.append(alt("duracion", f"Quedarte {c['dias']} días en vez de {a['dias']}", c))

    # 2. Mover el viaje unos días, con tu duración
    c = _mas_barata(combos, lambda c: en_duracion(c) and c["ida"] < desde)
    if ahorra(c):
        salida.append(alt("fechas", f"Salir {(_d(desde) - _d(c['ida'])).days} días antes de tu rango", c))
    c = _mas_barata(combos, lambda c: en_duracion(c) and c["vuelta"] > hasta)
    if ahorra(c):
        salida.append(alt("fechas", f"Volver {(_d(c['vuelta']) - _d(hasta)).days} días después de tu rango", c))

    # 3. Las dos cosas a la vez
    c = _mas_barata(combos)
    if ahorra(c) and not c["en_rango"] and all(c["precio"] < s["precio"] - 1 for s in salida):
        salida.append(alt("libre", "Moviendo fechas y duración a la vez", c))

    # 4. Aceptar escalas
    if res.get("con_escalas"):
        c = _mas_barata(res["con_escalas"], lambda c: c["en_rango"])
        if ahorra(c):
            salida.append(alt("escalas", "Aceptar vuelos con escala", c))

    # 5. Aceptar trayectos más largos que tu límite de horas
    if res.get("sin_limite"):
        c = _mas_barata(res["sin_limite"], lambda c: c["en_rango"])
        if ahorra(c):
            mas_largo = max((m for m in duraciones(c) if m), default=None)
            horas = math.ceil(mas_largo / 60) if mas_largo else None
            titulo = (f"Aceptar trayectos de hasta {horas} h (tu límite: {a['max_horas']:g} h)"
                      if horas else "Quitar el límite de horas")
            salida.append(alt("horas", titulo, c))

    # 6. Día de la semana de salida
    en = [c for c in combos if c["en_rango"]]
    por_dia = defaultdict(list)
    for c in en:
        por_dia[_d(c["ida"]).weekday()].append(c["precio"])
    if len(por_dia) >= 3 and base:
        medias = {d: mean(v) for d, v in por_dia.items() if len(v) >= 2}
        dia, media_dia = min(medias.items(), key=lambda x: x[1]) if len(medias) >= 2 else (None, None)
        media_total = mean(c["precio"] for c in en)
        if dia is not None and media_total - media_dia >= umbral:
            ejemplo = _mas_barata(en, lambda c: _d(c["ida"]).weekday() == dia)
            salida.append({"tipo": "dia_semana", "titulo": f"Salir en {DIAS_SEMANA[dia]}",
                           "precio": round(media_dia, 2), "ahorro": None,
                           "texto": f"Saliendo en {DIAS_SEMANA[dia]} pagas de media "
                                    f"{avisos.euros(round(media_dia))}, frente a "
                                    f"{avisos.euros(round(media_total))} de media en tus fechas.",
                           "combo": ejemplo})

    # 7. Hora de búsqueda
    if horario and horario.get("fiable") and horario.get("mejor_franja"):
        f = horario["mejor_franja"]
        if f["desviacion"] <= -1.5:
            pct = f"{abs(f['desviacion']):.1f}".replace(".", ",")
            salida.append({"tipo": "hora", "titulo": f"Buscar por la {f['nombre'].lower()}",
                           "precio": None, "ahorro": None, "combo": None,
                           "texto": f"En tus revisiones, los precios de la {f['nombre'].lower()} han "
                                    f"salido un {pct} % por debajo de la media de ese mismo día "
                                    f"({f['revisiones']} revisiones)."})

    salida.sort(key=lambda s: -(s["ahorro"] or 0))
    return salida


# ---------------------------------------------------------------- hora de búsqueda

def analisis_horario(alerta_id: int) -> dict:
    """¿Cambia el precio según la hora a la que se busca?

    Para cada vuelo concreto (fuente + tramo + fecha) se compara su precio en cada
    revisión con la media de ese mismo vuelo en las revisiones del mismo día. Así
    se separa el efecto de la hora del de la tendencia de fondo.
    """
    filas = db.q(
        "SELECT r.id AS rev, r.inicio, t.fuente, t.tramo, t.fecha, IFNULL(t.fecha_vuelta,'') AS fv, "
        "MIN(t.precio) AS precio FROM tarifas t JOIN revisiones r ON r.id = t.revision_id "
        "WHERE r.alerta_id = ? AND r.fin IS NOT NULL AND t.visto IS NULL "
        "GROUP BY r.id, t.fuente, t.tramo, t.fecha, t.fecha_vuelta", (alerta_id,))
    por_dia_clave = defaultdict(list)
    for f in filas:
        por_dia_clave[(f["inicio"][:10], f["fuente"], f["tramo"], f["fecha"], f["fv"])].append(f)

    desv = defaultdict(list)   # franja -> desviaciones %
    revs_franja = defaultdict(set)
    dias = set()
    for (dia, *_), obs in por_dia_clave.items():
        if len({o["rev"] for o in obs}) < 2:
            continue
        m = mean(o["precio"] for o in obs)
        if m <= 0:
            continue
        dias.add(dia)
        for o in obs:
            hora = int(o["inicio"][11:13])
            nombre = next(n for n, h0, h1 in FRANJAS if h0 <= hora < h1)
            desv[nombre].append((o["precio"] / m - 1) * 100)
            revs_franja[nombre].add(o["rev"])

    franjas = []
    for nombre, h0, h1 in FRANJAS:
        v = desv.get(nombre, [])
        franjas.append({"nombre": nombre, "desde": h0, "hasta": h1,
                        "desviacion": round(mean(v), 2) if v else None,
                        "observaciones": len(v), "revisiones": len(revs_franja.get(nombre, ()))})

    revisiones = db.q("SELECT id, inicio, motivo, mejor_precio FROM revisiones "
                      "WHERE alerta_id=? AND fin IS NOT NULL ORDER BY inicio", (alerta_id,))
    con_datos = [f for f in franjas if f["desviacion"] is not None and f["revisiones"] >= 3]
    fiable = len(dias) >= 4 and len(con_datos) >= 2
    mejor = min(con_datos, key=lambda f: f["desviacion"]) if con_datos else None
    return {"franjas": franjas, "dias_comparables": len(dias), "fiable": fiable,
            "mejor_franja": mejor,
            "revisiones": [{"inicio": r["inicio"], "motivo": r["motivo"],
                            "mejor_precio": r["mejor_precio"]} for r in revisiones]}


# ---------------------------------------------------------------- revisión

def _paso(texto: str | None = None) -> None:
    ESTADO["paso"] += 1
    if texto:
        ESTADO["texto"] = texto


def firma_busqueda(a: dict) -> str:
    """Todo lo que cambia los precios que se piden. Solo se heredan entre revisiones con la misma firma."""
    return "|".join(str(a.get(k) or "") for k in ("origen", "destino", "fecha_desde", "fecha_hasta", "dias",
                                                  "flex", "max_horas", "personas", "solo_directos"))


def toca_completa(a: dict, motivo: str, firma: str) -> bool:
    """¿Se miran todas las fechas? Siempre si la pides tú; si no, dos veces cada 24 h."""
    if motivo == "manual":
        return True
    hace_un_dia = (datetime.now() - timedelta(hours=24)).isoformat(timespec="seconds")
    completas = db.q("SELECT inicio FROM revisiones WHERE alerta_id=? AND firma=? AND tipo='completa' "
                     "AND fin IS NOT NULL AND inicio>=? ORDER BY inicio DESC", (a["id"], firma, hace_un_dia))
    if len(completas) >= COMPLETAS_DIA:
        return False
    return not completas or datetime.now() - datetime.fromisoformat(completas[0]["inicio"]) >= SEPARACION_COMPLETAS


def _clave_google(t: dict) -> tuple:
    return ("iv", t["fecha"], t["fecha_vuelta"]) if t["tramo"] == "iv" else (t["tramo"], t["fecha"])


def memoria_google(a: dict, firma: str) -> dict[tuple, list[dict]]:
    """Los precios de Google de la revisión anterior que tienen menos de MEMORIA."""
    rev = db.uno("SELECT id, inicio FROM revisiones WHERE alerta_id=? AND firma=? AND fin IS NOT NULL "
                 "ORDER BY id DESC LIMIT 1", (a["id"], firma))
    if not rev:
        return {}
    limite = (datetime.now() - MEMORIA).isoformat(timespec="seconds")
    recordadas = defaultdict(list)
    for t in db.q("SELECT fuente, tramo, fecha, fecha_vuelta, precio, aerolinea, escalas, hora, enlace, "
                  "duracion_min, duracion_vuelta_min, IFNULL(visto, ?) AS visto FROM tarifas "
                  "WHERE revision_id=? AND fuente='google'", (rev["inicio"], rev["id"])):
        if t["visto"] >= limite:
            recordadas[_clave_google(t)].append(t)
    return dict(recordadas)


def fechas_rapidas(a: dict, al: dict, conocidas: list[dict], posibles: list[tuple]) -> list[tuple]:
    """Las fechas que se miran en una revisión rápida: las de las combinaciones más baratas y
    algunas de las que no se sabe el precio."""
    combos = combinaciones(a, al, conocidas, solo_directos=bool(a["solo_directos"]), max_min=max_minutos(a)) \
        or combinaciones(a, al, conocidas)
    elegidas = {"ida": [], "vuelta": []}
    for c in [c for c in combos if c["en_rango"]] + [c for c in combos if not c["en_rango"]]:
        for tramo in elegidas:
            if c[tramo] not in elegidas[tramo] and len(elegidas[tramo]) < RAPIDA_FECHAS:
                elegidas[tramo].append(c[tramo])
    sabidas = {(t["tramo"], t["fecha"]) for t in conocidas if t["fuente"] == "google"}
    huecos = [k for k in posibles if k not in sabidas]
    quiero = {(tramo, f) for tramo, fechas in elegidas.items() for f in fechas}
    quiero |= set(random.sample(huecos, min(RAPIDA_HUECOS, len(huecos))))
    return [k for k in posibles if k in quiero]


def _consultar_google(tareas: list[tuple]) -> tuple[dict, list, bool]:
    """Hace las consultas [(clave, texto, función)]. Las que fallan se repiten una vez al final.

    Si Google rechaza muchas seguidas se espera unos minutos y se sigue; si vuelve a pasar, se deja.
    Devuelve ({clave: tarifas}, claves sin respuesta, si se ha dejado a medias).
    """
    hechas, pendientes, descansos = {}, list(tareas), 0
    for vuelta in range(2):
        fallidas, seguidos = [], 0
        for i, tarea in enumerate(pendientes):
            clave, texto, consulta = tarea
            if vuelta == 0:
                _paso(texto)
            try:
                hechas[clave] = consulta()
                seguidos = 0
            except Exception as e:
                log.info("Google no contestó (%s): %s", clave, str(e)[:200])
                fallidas.append(tarea)
                seguidos += 1
                if seguidos >= CORTE_GOOGLE:
                    if descansos:
                        return hechas, [t[0] for t in fallidas + pendientes[i + 1:]], True
                    descansos += 1
                    seguidos = 0
                    fuentes.pausa(*ESPERA_GOOGLE)
            fuentes.pausa()
        pendientes = fallidas
        if not pendientes:
            break
        if vuelta == 0:
            fuentes.pausa(20, 40)
    return hechas, [t[0] for t in pendientes], False


def toca_reserva(a: dict) -> bool:
    desde = (datetime.now() - SEPARACION_SERPAPI).isoformat(timespec="seconds")
    return not db.q("SELECT 1 FROM revisiones WHERE alerta_id=? AND serpapi>0 AND inicio>=?", (a["id"], desde))


def reserva_serpapi(a: dict, clave: str) -> tuple[list[dict], list[dict], int]:
    """Google no ha contestado lo suficiente: se pide a SerpApi el calendario de tu duración exacta
    y, si hace falta, se comprueba el viaje más barato.

    Devuelve (tarifas comprobadas, tarifas orientativas, búsquedas gastadas). Las orientativas son
    para 1 persona: se enseñan, pero no se avisa de ellas.
    """
    desde = max(date.today() + timedelta(days=1), _d(a["fecha_desde"]))
    hasta = _d(a["fecha_hasta"]) - timedelta(days=a["dias"])
    if hasta < desde:
        return [], [], 0
    directos, personas, limite = bool(a["solo_directos"]), personas_de(a), max_minutos(a)
    gastadas = 1
    precios = fuentes.serpapi_calendario(clave, a["origen"], a["destino"], desde, hasta, a["dias"], directos)
    precios = [p for p in precios if p[1] <= a["fecha_hasta"]]
    if not precios:
        return [], [], gastadas
    comprobadas = []
    sin_horas = bool(limite and not directos)   # el calendario no filtra por horas: hay que comprobarlo
    ida, vuelta, precio = min(precios, key=lambda p: p[2])
    if sin_horas or precio <= a["precio_objetivo"]:
        try:
            comprobadas, n = fuentes.serpapi_ida_vuelta(clave, a["origen"], a["destino"], ida, vuelta, precio,
                                                        directos, limite, personas)
            gastadas += n
            precios = [p for p in precios if p[:2] != (ida, vuelta)]   # ya se sabe lo que cuesta de verdad
        except Exception as e:
            log.info("SerpApi no comprobó el viaje: %s", str(e)[:150])
            gastadas += 1
    orientativas = [] if sin_horas else [
        fuentes.tarifa("google", "iv", i, p, escalas=0 if directos else None, fecha_vuelta=v,
                       enlace=fuentes.google_url_ida_vuelta(a["origen"], a["destino"], i, v, personas))
        for i, v, p in precios]
    return comprobadas, orientativas, gastadas


def revisar_alerta(a: dict, motivo: str) -> int | None:
    if caducada(a):
        db.ex("UPDATE alertas SET activa=0 WHERE id=?", (a["id"],))
        log.info("Alerta %s caducada: se desactiva", a["id"])
        return None
    al = alcance(a)
    if not al:
        return None
    o, dst = a["origen"], a["destino"]
    fechas_ida = _rango(al["ida_desde"], al["ida_hasta"])
    fechas_vuelta = _rango(al["vuelta_desde"], al["vuelta_hasta"])
    token_av = db.ajuste("aviasales_token", "")
    limite = max_minutos(a)
    personas = personas_de(a)
    directos = bool(a["solo_directos"])
    firma = firma_busqueda(a)
    completa = toca_completa(a, motivo, firma)
    memoria = memoria_google(a, firma)
    completa = completa or not memoria      # sin precios recientes no se sabe cuáles son las baratas

    ESTADO.update(ocupado=True, alerta_id=a["id"], paso=0,
                  total=4 + (2 if token_av else 0) + RT_TOP
                  + (len(fechas_ida) + len(fechas_vuelta) if completa else 2 * RAPIDA_FECHAS + RAPIDA_HUECOS),
                  texto=f"{o} → {dst}: empezando")
    rev_id = db.ex("INSERT INTO revisiones(alerta_id, inicio, motivo, firma) VALUES(?,?,?,?)",
                   (a["id"], ahora_iso(), motivo, firma))
    tarifas: list[dict] = []
    errores: list[str] = []

    # Ryanair: una consulta por mes y tramo
    for tramo, (oo, dd, f1, f2) in (("ida", (o, dst, al["ida_desde"], al["ida_hasta"])),
                                     ("vuelta", (dst, o, al["vuelta_desde"], al["vuelta_hasta"]))):
        _paso(f"{o} → {dst}: Ryanair ({tramo})")
        try:
            tarifas += fuentes.ryanair_tramo(oo, dd, f1, f2, tramo, personas)
        except Exception as e:
            log.info("Ryanair no contestó (%s): %s", tramo, str(e)[:200])
            errores.append(f"Ryanair no contestó ({tramo}).")

    # Wizz Air: una consulta por bloque de 30 días y tramo
    for tramo, (oo, dd, f1, f2) in (("ida", (o, dst, al["ida_desde"], al["ida_hasta"])),
                                     ("vuelta", (dst, o, al["vuelta_desde"], al["vuelta_hasta"]))):
        _paso(f"{o} → {dst}: Wizz Air ({tramo})")
        try:
            tarifas += fuentes.wizz_tramo(oo, dd, f1, f2, tramo, personas)
        except Exception as e:
            log.info("Wizz Air no contestó (%s): %s", tramo, str(e)[:200])
            errores.append(f"Wizz Air no contestó ({tramo}).")

    # Aviasales (si hay token)
    if token_av:
        _paso(f"{o} → {dst}: Aviasales (solo ida)")
        try:
            tarifas += fuentes.aviasales_tramo(token_av, o, dst, al["ida_desde"], al["ida_hasta"], "ida", limite)
            tarifas += fuentes.aviasales_tramo(token_av, dst, o, al["vuelta_desde"], al["vuelta_hasta"], "vuelta", limite)
        except Exception as e:
            log.info("Aviasales no contestó (solo ida): %s", str(e)[:200])
            errores.append("Aviasales no contestó (solo ida).")
        _paso(f"{o} → {dst}: Aviasales (ida y vuelta)")
        try:
            tarifas += fuentes.aviasales_ida_vuelta(token_av, o, dst, al["ida_desde"], al["ida_hasta"],
                                                    al["n_min"], al["n_max"])
        except Exception as e:
            log.info("Aviasales no contestó (ida y vuelta): %s", str(e)[:200])
            errores.append("Aviasales no contestó (ida y vuelta).")

    # Google Flights: una consulta por día y tramo (todos, o solo los más baratos si es rápida)
    posibles = [("ida", f) for f in fechas_ida] + [("vuelta", f) for f in fechas_vuelta]
    recordadas = [t for lista in memoria.values() for t in lista]
    elegidas = posibles if completa else fechas_rapidas(a, al, tarifas + recordadas, posibles)

    def tarea_tramo(tramo, f):
        oo, dd = (o, dst) if tramo == "ida" else (dst, o)
        return ((tramo, f), f"{o} → {dst}: Google Flights ({tramo} {avisos.fecha_corta(f)})",
                lambda: fuentes.google_tramo(oo, dd, f, tramo, limite, personas))

    tareas = [tarea_tramo(*k) for k in elegidas]
    hechas, sin_respuesta, cortada = _consultar_google(tareas)
    n_consultas = len(tareas)

    # Google Flights: las combinaciones más prometedoras, como billete de ida y vuelta. Se eligen
    # también con los precios heredados: así la más barata de antes siempre se vuelve a comprobar.
    def heredadas():
        return [t for k, lista in memoria.items() if k not in hechas for t in lista]

    nuevas = tarifas + [t for lista in hechas.values() for t in lista]
    previas = combinaciones(a, al, nuevas + heredadas(), solo_directos=directos, max_min=limite)
    if not previas and not directos:
        previas = combinaciones(a, al, nuevas + heredadas())
    n_rt, n_rango = (RT_TOP, 8) if completa else (RAPIDA_RT, 6)
    pares = [c for c in previas if c["en_rango"]][:n_rango]
    pares += [c for c in previas if c not in pares][:n_rt - len(pares)]
    tareas_rt = [(("iv", c["ida"], c["vuelta"]), f"{o} → {dst}: Google Flights (ida y vuelta {i + 1}/{len(pares)})",
                  lambda c=c: fuentes.google_ida_vuelta(o, dst, c["ida"], c["vuelta"], directos, limite, personas))
                 for i, c in enumerate(pares)]
    n_consultas += len(tareas_rt)
    if cortada:   # Google lo está rechazando todo: mejor no insistir
        sin_respuesta += [t[0] for t in tareas_rt]
    else:
        hechas_rt, sin_rt, cortada = _consultar_google(tareas_rt)
        hechas.update(hechas_rt)
        sin_respuesta += sin_rt

    # Un billete de ida y vuelta sin respuesta no deja un hueco: queda la suma de los dos sueltos.
    sin_precio = [k for k in sin_respuesta if k not in memoria and k[0] != "iv"]
    if sin_respuesta:
        cubiertas = sum(1 for k in sin_respuesta if k in memoria)
        partes = [f"Google Flights no contestó en {len(sin_respuesta)} de {n_consultas} consultas."]
        if cubiertas:
            partes.append(f"En {cubiertas} se usa el último precio visto (de hace menos de 24 h).")
        if sin_precio:
            partes.append(f"Fechas que quedan sin precio: {len(sin_precio)}.")
        if cortada:
            partes.append("Las rechazaba todas, así que el resto se deja para la próxima revisión.")
        errores.append(" ".join(partes))
    incompleta = cortada or len(sin_precio) > 0.1 * max(1, n_consultas)

    # La reserva: solo si Google ha dejado la revisión coja
    orientativas, n_serpapi = [], 0
    clave_serpapi = db.ajuste("serpapi_key", "")
    if incompleta and clave_serpapi and toca_reserva(a):
        _paso(f"{o} → {dst}: SerpApi (reserva de Google)")
        try:
            comprobadas, orientativas, n_serpapi = reserva_serpapi(a, clave_serpapi)
            for t in comprobadas:
                hechas[_clave_google(t)] = [t]
            orientativas = [t for t in orientativas if not hechas.get(_clave_google(t))]
            n_precios = len(comprobadas) + len(orientativas)
            errores.append(f"SerpApi, la reserva, ha dado precio para {n_precios} viajes." if n_precios
                           else "SerpApi, la reserva, tampoco ha encontrado vuelos.")
        except Exception as e:
            log.info("SerpApi no contestó: %s", str(e)[:150])
            errores.append(f"SerpApi, la reserva, no ha funcionado: {str(e)[:100]}.")

    tarifas += [t for lista in hechas.values() for t in lista]
    frescas = list(tarifas)          # vistas ahora y comprobadas: son las que pueden dar un aviso
    tarifas += orientativas + heredadas()
    ESTADO["paso"] = ESTADO["total"]

    db.exmany("INSERT INTO tarifas(revision_id, fuente, tramo, fecha, fecha_vuelta, precio, "
              "aerolinea, escalas, hora, enlace, duracion_min, duracion_vuelta_min, visto) "
              "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
              [(rev_id, t["fuente"], t["tramo"], t["fecha"], t["fecha_vuelta"], t["precio"],
                t["aerolinea"], t["escalas"], t["hora"], t["enlace"], t.get("duracion_min"),
                t.get("duracion_vuelta_min"), t.get("visto")) for t in tarifas])

    res = analizar(a, al, tarifas)
    m = res["mejor"]
    db.ex("UPDATE revisiones SET fin=?, mejor_precio=?, mejor_json=?, por_fuente_json=?, "
          "n_tarifas=?, errores=?, tipo=?, serpapi=? WHERE id=?",
          (ahora_iso(), m["precio"] if m else None, json.dumps(m, ensure_ascii=False) if m else None,
           json.dumps(res["por_fuente"]), len(tarifas), "\n".join(errores) or None,
           "cortada" if cortada else "completa" if completa else "rapida", n_serpapi, rev_id))
    log.info("Revisión %s de la alerta %s: %s tarifas, mejor %s, errores: %s",
             rev_id, a["id"], len(tarifas), m["precio"] if m else None, errores or "ninguno")

    try:
        # Solo se avisa de precios vistos ahora mismo, no de los heredados.
        fresca = _mas_barata(combinaciones(a, al, frescas, solo_directos=directos, max_min=limite),
                             lambda c: c["en_rango"])
        comprobar_aviso(a, res, fresca, incompleta)
    except Exception:
        log.exception("Error al comprobar el aviso")
    return rev_id


def enlace_personal(chat: str | None) -> str | None:
    """Enlace a la página pública de esa persona (solo en GitHub, donde están el repositorio y la llave)."""
    import os
    import nube
    repo, clave = os.environ.get("GITHUB_REPOSITORY"), os.environ.get("CLAVE_DATOS")
    destino = chat or db.ajuste("telegram_chat_id", "")
    return nube.enlace_personal(repo, clave, destino) if repo and clave and destino else None


def comprobar_aviso(a: dict, res: dict, m: dict | None, incompleta: bool) -> None:
    """m = la combinación más barata vista en esta revisión (sin precios heredados)."""
    if not m or m["precio"] > a["precio_objetivo"]:
        # Volvió a subir: el próximo cruce avisará. Pero solo si es seguro: si faltan consultas, el
        # precio de antes puede seguir ahí, y avisar otra vez de lo mismo no aporta nada.
        sube = res["mejor"] and res["mejor"]["precio"] > a["precio_objetivo"]
        if sube and not incompleta and a["ultimo_aviso_precio"] is not None:
            db.ex("UPDATE alertas SET ultimo_aviso_precio=NULL WHERE id=?", (a["id"],))
        return
    if a["ultimo_aviso_precio"] is not None and m["precio"] >= a["ultimo_aviso_precio"] - 0.5:
        return   # ya avisado de este precio o de uno mejor
    alts = alternativas(a, res, analisis_horario(a["id"]))
    chat = a.get("chat_id") or None          # sin chat: la alerta es tuya
    texto = avisos.mensaje(a, m, alts, enlace_personal(chat))
    ok, detalle = avisos.enviar(texto, chat)
    if not ok:
        # No se marca como avisado: en cuanto Telegram funcione, la siguiente revisión lo enviará.
        previo = db.uno("SELECT ok, precio FROM avisos WHERE alerta_id=? ORDER BY id DESC LIMIT 1", (a["id"],))
        if previo and not previo["ok"] and previo["precio"] == m["precio"]:
            return   # mismo fallo y mismo precio: no se repite en el registro
    db.ex("INSERT INTO avisos(alerta_id, enviado, precio, mensaje, ok, detalle) VALUES(?,?,?,?,?,?)",
          (a["id"], ahora_iso(), m["precio"], texto, int(ok), detalle))
    if ok:
        db.ex("UPDATE alertas SET ultimo_aviso_precio=? WHERE id=?", (m["precio"], a["id"]))


# ---------------------------------------------------------------- resultados para la página

def detalle_ultima(a: dict) -> dict | None:
    rev = db.uno("SELECT * FROM revisiones WHERE alerta_id=? AND fin IS NOT NULL "
                 "ORDER BY inicio DESC LIMIT 1", (a["id"],))
    if not rev:
        return None
    al = alcance(a) or {"n_min": max(1, a["dias"] - a["flex"] - FLEX_ALT),
                        "n_max": a["dias"] + a["flex"] + FLEX_ALT}
    tarifas = db.q("SELECT fuente, tramo, fecha, fecha_vuelta, precio, aerolinea, escalas, hora, "
                   "enlace, duracion_min, duracion_vuelta_min, visto FROM tarifas WHERE revision_id=?", (rev["id"],))
    res = analizar(a, al, tarifas)
    horario = analisis_horario(a["id"])
    for c in res["combos"]:
        c["enlace_google_iv"] = fuentes.google_url_ida_vuelta(a["origen"], a["destino"], c["ida"], c["vuelta"],
                                                              personas_de(a))
    return {"revision": {k: rev[k] for k in ("id", "inicio", "fin", "motivo", "n_tarifas", "errores", "tipo")},
            "mejor": res["mejor"], "combos": res["combos"], "n_min": al["n_min"], "n_max": al["n_max"],
            "alternativas": alternativas(a, res, horario), "horario": horario,
            "fuentes_con_datos": sorted({t["fuente"] for t in tarifas})}


# ---------------------------------------------------------------- cola de trabajo

def encolar(alerta_id: int | None, motivo: str) -> None:
    _cola.put((alerta_id, motivo))


def pendientes() -> int:
    return _cola.qsize()


def _trabajador() -> None:
    while True:
        alerta_id, motivo = _cola.get()
        try:
            if alerta_id is None:
                lista = db.q("SELECT * FROM alertas WHERE activa=1 ORDER BY id")
            else:
                lista = db.q("SELECT * FROM alertas WHERE id=?", (alerta_id,))
            for a in lista:
                try:
                    revisar_alerta(a, motivo)
                except Exception:
                    log.exception("Fallo revisando la alerta %s", a["id"])
        finally:
            ESTADO.update(ocupado=False, texto="", paso=0, total=0, alerta_id=None,
                          ultima_fin=ahora_iso())
            _cola.task_done()


def arrancar() -> None:
    threading.Thread(target=_trabajador, name="revisiones", daemon=True).start()

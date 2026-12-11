"""Buscador de vuelos baratos: servidor local.

Arranque:  .venv\\Scripts\\python.exe app.py --abrir
Página:    http://127.0.0.1:5077

Dos modos:
- local: este PC revisa los precios (solo mientras está encendido);
- GitHub: las revisiones las hace GitHub Actions aunque el PC esté apagado, y esta
  página enseña los resultados y guarda allí las alertas (ver remoto.py y nube.py).
"""
from __future__ import annotations

import argparse
import json
import logging
import re
import threading
import webbrowser
from datetime import date, timedelta
from logging.handlers import RotatingFileHandler
from pathlib import Path

# En redes de empresa con inspección HTTPS (Netskope, Zscaler…) el proxy firma las webs
# con su propio certificado, que está en el almacén de Windows pero no en el de Python.
# truststore hace que Python use el almacén de Windows, como el navegador.
try:
    import truststore

    truststore.inject_into_ssl()
except ImportError:
    pass

from flask import Flask, jsonify, request, send_from_directory

import avisos
import db
import fuentes
import informe
import motor
import nube
import planificador
import remoto
from reglas import leer_max_horas, leer_personas, validar_alerta

PUERTO = 5077
CARPETA = Path(__file__).parent
app = Flask(__name__, static_folder=str(CARPETA / "static"), static_url_path="/static")


def error(texto: str, codigo: int = 400):
    return jsonify({"error": texto}), codigo


# ---------------------------------------------------------------- página

@app.get("/")
def portada():
    return send_from_directory(app.static_folder, "index.html")


# ---------------------------------------------------------------- alertas

@app.get("/api/alertas")
def listar():
    remoto.refrescar()
    return jsonify([informe.resumen(a) for a in db.q("SELECT * FROM alertas ORDER BY activa DESC, id DESC")])


@app.post("/api/alertas")
def crear():
    try:
        nueva = validar_alerta(request.get_json(force=True) or {})
    except ValueError as e:
        return error(str(e))
    if remoto.activo():
        def anadir(datos):
            # ultimo_id: el número de una alerta borrada no se repite (su historial se mezclaría)
            ids = [a["id"] for a in datos["alertas"]] + [a["id"] for a in db.q("SELECT id FROM alertas")]
            nueva["id"] = max(ids + [int(datos.get("ultimo_id") or 0)], default=0) + 1
            datos["ultimo_id"] = nueva["id"]
            datos["alertas"].append(nueva)
            return nueva["id"]
        try:
            # sin la ruta: en un repositorio público cualquiera lee los mensajes de los commits
            nuevo = remoto.modificar_alertas(anadir, "Alerta nueva")
        except Exception as e:
            return error(f"No se pudo guardar en GitHub: {e}")
        return jsonify({"id": nuevo})
    campos = [c for c in nube.CAMPOS]
    valores = [nueva.get(c) for c in campos]   # sin chat_id: avisa a tu chat
    nuevo = db.ex(f"INSERT INTO alertas({', '.join(campos)}) VALUES({', '.join('?' * len(campos))})",
                  tuple(int(v) if isinstance(v, bool) else v for v in valores))
    motor.encolar(nuevo, "manual")
    return jsonify({"id": nuevo})


@app.patch("/api/alertas/<int:alerta_id>")
def modificar(alerta_id: int):
    d = request.get_json(force=True) or {}
    cambios = {}
    if "activa" in d:
        cambios["activa"] = bool(d["activa"])
    if "precio_objetivo" in d:
        try:
            cambios["precio_objetivo"] = float(str(d["precio_objetivo"]).replace(",", "."))
        except ValueError:
            return error("Precio no válido.")
    if "max_horas" in d:
        try:
            cambios["max_horas"] = leer_max_horas(d["max_horas"])
        except ValueError as e:
            return error(str(e))
    if "personas" in d:
        try:
            cambios["personas"] = leer_personas(d["personas"])
        except ValueError as e:
            return error(str(e))
    if not cambios:
        return jsonify({"ok": True})

    if remoto.activo():
        def aplicar(datos):
            for a in datos["alertas"]:
                if int(a["id"]) == alerta_id:
                    a.update(cambios)
        # Solo hace falta revisar al momento si cambia lo que se busca; si no, se aplica en la
        # próxima revisión programada y no se gastan minutos de GitHub.
        revisar_ya = bool({"max_horas", "personas"} & set(cambios)) or cambios.get("activa") is True
        try:
            remoto.modificar_alertas(aplicar, f"Cambio en la alerta {alerta_id}"
                                              f"{'' if revisar_ya else ' [skip actions]'}")
        except Exception as e:
            return error(f"No se pudo guardar en GitHub: {e}")
        return jsonify({"ok": True})

    for campo, valor in cambios.items():
        reinicia = ", ultimo_aviso_precio=NULL" if campo in ("precio_objetivo", "max_horas", "personas") else ""
        db.ex(f"UPDATE alertas SET {campo}=?{reinicia} WHERE id=?",
              (int(valor) if isinstance(valor, bool) else valor, alerta_id))
    if {"max_horas", "personas"} & set(cambios):
        motor.encolar(alerta_id, "manual")   # cambian los vuelos y precios que se piden a las webs
    return jsonify({"ok": True})


@app.delete("/api/alertas/<int:alerta_id>")
def borrar(alerta_id: int):
    if remoto.activo():
        def quitar(datos):
            datos["alertas"] = [a for a in datos["alertas"] if int(a["id"]) != alerta_id]
        try:
            remoto.modificar_alertas(quitar, f"Alerta {alerta_id} borrada [skip actions]")
        except Exception as e:
            return error(f"No se pudo guardar en GitHub: {e}")
    db.ex("DELETE FROM alertas WHERE id=?", (alerta_id,))
    return jsonify({"ok": True})


@app.post("/api/alertas/<int:alerta_id>/revisar")
def revisar(alerta_id: int):
    if remoto.activo():
        try:
            remoto.revisar_ahora(alerta_id)
        except Exception as e:
            return error(f"GitHub no aceptó la petición: {e}")
        return jsonify({"ok": True, "nube": True})
    motor.encolar(alerta_id, "manual")
    return jsonify({"ok": True})


@app.get("/api/alertas/<int:alerta_id>")
def detalle(alerta_id: int):
    remoto.refrescar()
    a = db.uno("SELECT * FROM alertas WHERE id=?", (alerta_id,))
    if not a:
        return error("No existe esa alerta.", 404)
    return jsonify(informe.detalle(a))


# ---------------------------------------------------------------- estado y ajustes

@app.get("/api/estado")
def estado():
    if remoto.activo():
        info = remoto.estado()
        ultima = db.uno("SELECT MAX(fin) AS fin FROM revisiones")
        return jsonify({**info, "ultima_fin": ultima["fin"] if ultima else None,
                        "plan_hoy": planificador.hechas_hoy()})
    return jsonify({**motor.ESTADO, "modo": "local", "pendientes": motor.pendientes(),
                    "plan_hoy": planificador.plan_de_hoy(),
                    "telegram": avisos.configurado(),
                    "aviasales": bool(db.ajuste("aviasales_token", ""))})


def _mascara(valor: str) -> str:
    return (valor[:4] + "…" + valor[-4:]) if len(valor) > 10 else ("•" * len(valor))


@app.get("/api/ajustes")
def ver_ajustes():
    tg, av = db.ajuste("telegram_token", ""), db.ajuste("aviasales_token", "")
    conf = remoto.config()
    datos = {"telegram_token": _mascara(tg) if tg else "", "telegram_chat_id": db.ajuste("telegram_chat_id", ""),
             "aviasales_token": _mascara(av) if av else "",
             "serpapi_key": _mascara(db.ajuste("serpapi_key", "")),
             **{k: db.ajuste(k) for k in db.AJUSTES_POR_DEFECTO},
             "github": {"conectado": bool(conf), "repo": conf["repo"] if conf else ""},
             "compartir": remoto.compartir()}
    if conf:
        datos["revisiones_dia"] = remoto.estado()["revisiones_dia"]
    return jsonify(datos)


@app.post("/api/ajustes")
def guardar_ajustes():
    d = request.get_json(force=True) or {}
    secretos_cambian, serpapi = False, None
    nueva = str(d.get("serpapi_key", "")).strip()
    if nueva and "…" not in nueva and "•" not in nueva and nueva != db.ajuste("serpapi_key", ""):
        try:
            serpapi = fuentes.serpapi_cuenta(nueva)   # gratis: no gasta búsquedas
        except Exception as e:
            return error(f"SerpApi: {e}. No se ha guardado nada; revisa la clave y vuelve a probar.")
    for clave in ("telegram_token", "aviasales_token", "serpapi_key"):
        valor = str(d.get(clave, "")).strip()
        if valor and "…" not in valor and "•" not in valor and valor != db.ajuste(clave, ""):
            db.guardar_ajuste(clave, valor)
            secretos_cambian = True
    if "telegram_chat_id" in d and str(d["telegram_chat_id"]).strip() != db.ajuste("telegram_chat_id", ""):
        db.guardar_ajuste("telegram_chat_id", str(d["telegram_chat_id"]).strip())
        secretos_cambian = True
    try:
        n = int(d.get("revisiones_dia", db.ajuste("revisiones_dia")))
        h0 = int(d.get("hora_inicio", db.ajuste("hora_inicio")))
        h1 = int(d.get("hora_fin", db.ajuste("hora_fin")))
        sep = int(d.get("separacion_min", db.ajuste("separacion_min")))
    except ValueError:
        return error("Los valores de la planificación tienen que ser números enteros.")

    if remoto.activo():
        if not 1 <= n <= len(nube.HUECOS):
            return error(f"En GitHub se pueden hacer de 1 a {len(nube.HUECOS)} revisiones al día.")
        try:
            if secretos_cambian:
                remoto.subir_secretos(remoto.cliente())
            if n != remoto.estado()["revisiones_dia"]:
                remoto.modificar_alertas(lambda datos: datos.update(revisiones_dia=n),
                                         f"{n} revisiones al día [skip actions]")
        except Exception as e:
            return error(f"Guardado en este PC, pero no en GitHub: {e}")
        return jsonify({"ok": True, "serpapi": serpapi})

    if not (1 <= n <= 24 and 0 <= h0 < h1 <= 24 and 0 <= sep <= 600):
        return error("Planificación no válida: 1–24 revisiones, horas entre 0 y 24 y separación de 0 a 600 min.")
    cambia_plan = (n, h0, h1, sep) != tuple(int(db.ajuste(k)) for k in
                                            ("revisiones_dia", "hora_inicio", "hora_fin", "separacion_min"))
    for k, v in (("revisiones_dia", n), ("hora_inicio", h0), ("hora_fin", h1), ("separacion_min", sep)):
        db.guardar_ajuste(k, str(v))
    if cambia_plan:
        planificador.planificar(date.today(), forzar=True)
    return jsonify({"ok": True, "serpapi": serpapi})


@app.post("/api/ajustes/detectar-chat")
def detectar_chat():
    token = db.ajuste("telegram_token", "")
    if not token:
        return error("Primero guarda el token del bot.")
    try:
        chat = avisos.detectar_chat(token)
    except Exception as e:
        return error(f"Telegram no acepta el token: {e}")
    if not chat:
        return error("No hay mensajes: abre tu bot en Telegram, pulsa Iniciar, escríbele «hola» y vuelve a probar.")
    db.guardar_ajuste("telegram_chat_id", chat)
    if remoto.activo():
        try:
            remoto.subir_secretos(remoto.cliente())
        except Exception as e:
            return error(f"Chat detectado, pero no se pudo guardar en GitHub: {e}")
    return jsonify({"chat_id": chat})


@app.post("/api/ajustes/probar-aviso")
def probar_aviso():
    ok, detalle_envio = avisos.enviar("✅ <b>Buscador de vuelos</b>\nLos avisos llegan bien. "
                                      "Te escribiré cuando encuentre un vuelo a tu precio.")
    return (jsonify({"ok": True}) if ok else error(detalle_envio))


@app.post("/api/plan/resortear")
def resortear():
    if remoto.activo():
        return error("En modo GitHub las horas se sortean solas cada día.")
    planificador.planificar(date.today(), forzar=True)
    return jsonify({"plan_hoy": planificador.plan_de_hoy()})


@app.post("/api/github/conectar")
def github_conectar():
    d = request.get_json(force=True) or {}
    repo, token = str(d.get("repo", "")).strip(), str(d.get("token", "")).strip()
    # también vale la dirección copiada del navegador: https://github.com/usuario/nombre(.git)
    repo = re.sub(r"^(https?://)?(www\.)?github\.com/", "", repo, flags=re.I).strip("/")
    repo = re.sub(r"\.git$", "", repo, flags=re.I)
    if "/" not in repo:
        conf = remoto.config()
        repo = repo or (conf or {}).get("repo", "")
    if not token and remoto.config():
        token = remoto.config()["token"]   # actualizar el código con el token ya guardado
    if "/" not in repo or not token:
        return error("Indica el repositorio como usuario/nombre y el token.")
    if motor.ESTADO["ocupado"] or motor.pendientes():
        return error("Hay una revisión en curso en este PC: espera a que termine.")
    try:
        resultado = remoto.conectar(repo, token, aceptar_publico=bool(d.get("aceptar_publico")))
    except remoto.RepoPublico as e:
        return jsonify({"error": str(e), "codigo": "publico"}), 409
    except Exception as e:
        return error(str(e))
    return jsonify(resultado)


@app.post("/api/github/desconectar")
def github_desconectar():
    remoto.desconectar()
    return jsonify({"ok": True})


# ---------------------------------------------------------------- arranque

def configurar_log() -> None:
    manejador = RotatingFileHandler(CARPETA / "buscador.log", maxBytes=2_000_000, backupCount=3,
                                    encoding="utf-8")
    manejador.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    raiz = logging.getLogger()
    raiz.setLevel(logging.INFO)
    raiz.addHandler(manejador)
    for ruidoso in ("werkzeug", "primp", "fast_flights", "urllib3"):
        logging.getLogger(ruidoso).setLevel(logging.WARNING)


def main() -> None:
    p = argparse.ArgumentParser(description="Buscador de vuelos baratos")
    p.add_argument("--abrir", action="store_true", help="abre la página en el navegador")
    args = p.parse_args()
    configurar_log()
    db.iniciar()                      # base local: ajustes y, en modo local, también los datos
    if remoto.activo():
        remoto.usar_base_nube()
        threading.Thread(target=remoto.refrescar, kwargs={"forzar": True}, daemon=True).start()
    motor.arrancar()
    planificador.arrancar()           # no hace nada mientras el modo GitHub esté activo
    if args.abrir:
        threading.Timer(1.5, lambda: webbrowser.open(f"http://127.0.0.1:{PUERTO}")).start()
    app.run(host="127.0.0.1", port=PUERTO, debug=False, use_reloader=False, threaded=True)


if __name__ == "__main__":
    main()

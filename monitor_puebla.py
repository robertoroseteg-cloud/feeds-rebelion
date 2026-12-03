#!/usr/bin/env python3
"""
Fuentes del Monitor de Muertes Violentas y Ejecuciones en Puebla (IDHIE).

Usa la misma maquinaria que espejo.py, con su propio archivo de fuentes:

  1. Descarga cada fuente de monitor-puebla.json (búsquedas de Google News por tema y
     por región, medios locales y regionales, fuentes institucionales) y publica su RSS
     compacto en docs/monitor-puebla/<id>.xml, con estado.json e index.html.
  2. Reúne todo en docs/monitor-puebla/items.json: una sola lista de notas de los
     últimos días, sin duplicados, que lee la corrida diaria del monitor.

Las búsquedas de Google News ya vienen acotadas por palabras clave. De los medios y
las fuentes institucionales (feeds completos) solo pasan a items.json las notas cuyo
título o resumen coincide con el patrón "filtro" del archivo de fuentes.

items.json acumula: una nota que deja de salir en la búsqueda se conserva mientras
tenga menos de CONSERVAR_DIAS días, para que la corrida diaria no la pierda si Google
News o un medio fallan en una pasada.

Igual que el espejo, nunca termina en error por una fuente caída: el detalle queda en
docs/monitor-puebla/estado.json y en el tablero docs/monitor-puebla/index.html.
"""

from __future__ import annotations

import hashlib
import json
import re
import sys
import unicodedata
from datetime import datetime, timedelta, timezone
from pathlib import Path

import feedparser

import espejo

RAIZ = Path(__file__).resolve().parent
CONFIG = RAIZ / "monitor-puebla.json"
SALIDA = RAIZ / "docs" / "monitor-puebla"
ITEMS = SALIDA / "items.json"
BASE_PUBLICA = "https://robertoroseteg-cloud.github.io/feeds-rebelion/monitor-puebla/"
CONSERVAR_DIAS = 10


def normalizar(texto: str) -> str:
    """Minúsculas, sin acentos y con espacios simples: así se compara y se filtra."""
    t = unicodedata.normalize("NFKD", texto or "").encode("ascii", "ignore").decode("ascii")
    return re.sub(r"\s+", " ", t.lower()).strip()


def clave_titulo(titulo: str) -> str:
    return re.sub(r"[^a-z0-9 ]", "", normalizar(titulo))[:160]


def es_google_news(url: str) -> bool:
    return "news.google.com" in (url or "")


def leer_xml(ruta: Path) -> list[dict]:
    d = feedparser.parse(ruta.read_bytes())
    salida = []
    for e in d.entries:
        fecha_t = e.get("published_parsed") or e.get("updated_parsed")
        if not fecha_t:
            continue
        fuente = e.get("source") or {}
        salida.append({
            "titulo": espejo.limpiar(e.get("title", ""), 300),
            "enlace": (e.get("link") or "").strip(),
            "fecha": datetime(*fecha_t[:6], tzinfo=timezone.utc),
            "resumen": espejo.limpiar(e.get("summary", ""), 420),
            "medio": espejo.limpiar(fuente.get("title", ""), 120) if fuente else "",
            "medio_url": (fuente.get("href") or "") if fuente else "",
        })
    return salida


def reunir() -> dict:
    config = json.loads(CONFIG.read_text(encoding="utf-8"))
    filtro = re.compile(config["filtro"])
    ahora = espejo.ahora()
    limite = ahora - timedelta(days=CONSERVAR_DIAS)

    estado = {}
    ruta_estado = SALIDA / "estado.json"
    if ruta_estado.exists():
        try:
            estado = {r["id"]: r for r in json.loads(ruta_estado.read_text(encoding="utf-8"))["fuentes"]}
        except (ValueError, KeyError):
            estado = {}

    previos = {}
    if ITEMS.exists():
        try:
            previos = {i["id"]: i for i in json.loads(ITEMS.read_text(encoding="utf-8")).get("items", [])}
        except (ValueError, KeyError):
            previos = {}

    actuales: dict[str, dict] = {}
    for fuente in config["fuentes"]:
        ruta = SALIDA / f"{fuente['id']}.xml"
        if not ruta.exists():
            continue
        busqueda = fuente.get("tipo") == "gnews"
        for e in leer_xml(ruta):
            if not e["titulo"] or not e["enlace"] or e["fecha"] < limite:
                continue
            titulo = e["titulo"]
            medio = e["medio"] if busqueda else fuente["nombre"]
            if busqueda and medio and titulo.endswith(" - " + medio):
                titulo = titulo[: -len(" - " + medio)]
            if not busqueda and not filtro.search(normalizar(titulo + " " + e["resumen"])):
                continue
            iid = hashlib.sha1(e["enlace"].encode("utf-8")).hexdigest()[:12]
            item = actuales.get(iid)
            if not item:
                item = actuales[iid] = {
                    "id": iid,
                    "titulo": titulo,
                    "enlace": e["enlace"],
                    "enlaces_alternos": [],
                    "fecha": e["fecha"].isoformat(timespec="minutes"),
                    "medio": medio or "Google News",
                    "medio_url": e["medio_url"] if busqueda else fuente.get("sitio", ""),
                    "resumen": "" if busqueda else e["resumen"],
                    "origen": [],
                    "grupos": [],
                    "regiones": [],
                    "via_google_news": es_google_news(e["enlace"]),
                }
            for campo, valor in (("origen", fuente["id"]), ("grupos", fuente.get("grupo", "")),
                                 ("regiones", fuente.get("region", ""))):
                if valor and valor not in item[campo]:
                    item[campo].append(valor)

    # Una misma nota llega por Google News (enlace de news.google.com) y por el feed del
    # medio (enlace directo): se juntan por título y se prefiere el enlace directo.
    por_titulo: dict[str, str] = {}
    for iid in sorted(actuales, key=lambda k: actuales[k]["via_google_news"]):
        item = actuales[iid]
        clave = clave_titulo(item["titulo"])
        if len(clave) < 25:
            continue
        if clave in por_titulo and por_titulo[clave] in actuales:
            base = actuales[por_titulo[clave]]
            if item["enlace"] not in base["enlaces_alternos"]:
                base["enlaces_alternos"].append(item["enlace"])
            for campo in ("origen", "grupos", "regiones"):
                for valor in item[campo]:
                    if valor not in base[campo]:
                        base[campo].append(valor)
            if base["medio"] == "Google News" and item["medio"] != "Google News":
                base["medio"] = item["medio"]
            del actuales[iid]
        else:
            por_titulo[clave] = iid

    marca = ahora.isoformat(timespec="minutes")
    items = []
    for iid, item in actuales.items():
        previo = previos.get(iid, {})
        item["primera_vez"] = previo.get("primera_vez", marca)
        item["ultima_vez"] = marca
        items.append(item)
    vigentes = {i["id"] for i in items}
    alternos = {a for i in items for a in i["enlaces_alternos"]}
    for iid, previo in previos.items():
        if iid in vigentes or previo.get("enlace") in alternos:
            continue
        try:
            fecha = datetime.fromisoformat(previo["fecha"])
        except (KeyError, ValueError):
            continue
        if fecha >= limite:
            items.append(previo)      # ya no salió en esta pasada; se conserva hasta caducar

    items.sort(key=lambda i: (i["fecha"], i["id"]), reverse=True)
    fuentes = []
    for f in config["fuentes"]:
        r = estado.get(f["id"], {})
        fuentes.append({
            "id": f["id"], "nombre": f["nombre"], "tipo": f.get("tipo", "feed"),
            "grupo": f.get("grupo", ""), "region": f.get("region", ""),
            "ok": bool(r.get("ok")), "via": r.get("via") or "", "error": r.get("error") or "",
            "mas_reciente": r.get("mas_reciente") or "",
        })
    resultado = {
        "generado": marca,
        "ventana_dias": CONSERVAR_DIAS,
        "fuentes_ok": sum(1 for f in fuentes if f["ok"]),
        "fuentes_total": len(fuentes),
        "total": len(items),
        "fuentes": fuentes,
        "items": items,
    }
    ITEMS.write_text(json.dumps(resultado, ensure_ascii=False, indent=1), encoding="utf-8")
    return resultado


def main() -> int:
    espejo.configurar(
        CONFIG, SALIDA, BASE_PUBLICA,
        proposito="Monitor de muertes violentas en Puebla (IDHIE)",
        titulo_pagina="Fuentes del monitor · Puebla",
        titulo_tablero="Fuentes del Monitor de muertes violentas en Puebla",
    )
    espejo.main(sys.argv[1:])
    resultado = reunir()
    espejo.log(f"items.json: {resultado['total']} notas de {resultado['fuentes_ok']}"
               f"/{resultado['fuentes_total']} fuentes al día")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

#!/usr/bin/env python3
"""
Espejo de feeds para el Observatorio de protesta social.

El observatorio corre en el navegador y no puede leer feeds de otros sitios sin
un intermediario (CORS). Los intermediarios gratuitos (allorigins, corsproxy.io,
codetabs, rss2json) fallan seguido, así que este script descarga los feeds desde
GitHub Actions y los publica en docs/espejo/<id>.xml, que GitHub Pages sirve con
CORS abierto.

Para cada fuente de espejo.json:
  1. prueba la última URL que funcionó, luego las de "feeds", luego rutas comunes
     (/feed/, /rss, /rss.xml, ...) y por último los <link rel="alternate"> de la portada;
  2. si el sitio responde con un reto anti-bots, repite con un User-Agent de navegador;
  3. en WordPress junta hasta "paginas" páginas (?paged=N) mientras no cubra 7 días;
  4. escribe un RSS 2.0 compacto (sin texto completo) con las entradas de los últimos días.

Igual que generar_feeds.py: si una fuente falla, se conserva el XML anterior.
El script nunca termina en error por una fuente caída (el estado queda en
docs/espejo/estado.json y docs/espejo/index.html), para no llenar el correo de avisos.
"""

from __future__ import annotations

import json
import re
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from html import escape as html_escape, unescape
from pathlib import Path
from urllib.parse import quote, urljoin, urlparse
from xml.sax.saxutils import escape, quoteattr

import feedparser
import requests
from bs4 import BeautifulSoup

RAIZ = Path(__file__).resolve().parent
CONFIG = RAIZ / "espejo.json"
SALIDA = RAIZ / "docs" / "espejo"
ESTADO = SALIDA / "estado.json"
BASE_PUBLICA = "https://robertoroseteg-cloud.github.io/feeds-rebelion/espejo/"

# Sin "Mozilla": pasa el reto Anubis (Desinformémonos). Si un sitio lo rechaza,
# se repite con el de navegador, que es lo que esperan los cortafuegos comunes.
UA_BOT = "rebpodcast-feedbot/1.0 (+https://github.com/robertoroseteg-cloud)"
UA_NAVEGADOR = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36")
ACEPTA = "application/rss+xml, application/atom+xml, application/xml;q=0.9, text/xml;q=0.9, */*;q=0.8"

TIEMPO = 25            # segundos por petición
VENTANA_DIAS = 7       # lo que mira el observatorio
CONSERVAR_DIAS = 10    # margen para husos horarios y fechas tardías
MIN_ITEMS = 5          # aunque sean viejas, así se ve que el feed vive
MAX_ITEMS = 60
MAX_PAGINAS = 3
MAX_RSS2JSON = 8       # respaldo de último recurso, con cupo por corrida
HILOS = 6

RUTAS_COMUNES = ["feed/", "rss", "rss.xml", "feed", "feed.xml", "index.xml", "atom.xml", "?feed=rss2"]
RETO = re.compile(r"anubis|not a bot|just a moment|cf-browser-verification|captcha|"
                  r"checking your browser|enable javascript|attention required", re.I)

DIAS = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
MESES = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]

_cupo_rss2json = {"usados": 0}


def log(msg: str) -> None:
    sys.stdout.write(msg + "\n")   # una sola escritura: las líneas no se mezclan entre hilos
    sys.stdout.flush()


def ahora() -> datetime:
    return datetime.now(timezone.utc)


def rfc822(dt: datetime) -> str:
    dt = dt.astimezone(timezone.utc)
    return "%s, %02d %s %04d %02d:%02d:%02d +0000" % (
        DIAS[dt.weekday()], dt.day, MESES[dt.month - 1], dt.year, dt.hour, dt.minute, dt.second)


def limpiar(texto: str, limite: int) -> str:
    texto = re.sub(r"<(script|style)[\s\S]*?</\1>", " ", texto or "", flags=re.I)
    texto = re.sub(r"<[^>]+>", " ", texto)
    texto = unescape(texto)
    texto = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", " ", texto)
    texto = re.sub(r"\s+", " ", texto).strip()
    if len(texto) <= limite:
        return texto
    corte = texto[:limite]
    espacio = corte.rfind(" ")
    return (corte[:espacio] if espacio > limite * 0.6 else corte).rstrip(" ,;:.") + "…"


# --------------------------------------------------------------------------
# red
# --------------------------------------------------------------------------

def pedir(url: str, ua: str, acepta: str = ACEPTA) -> tuple[int, str, str, bytes]:
    """Devuelve (estado HTTP, texto, URL final, bytes). Estado 0 = error de red."""
    try:
        r = requests.get(url, timeout=TIEMPO, headers={
            "User-Agent": ua, "Accept": acepta, "Accept-Language": "es,en;q=0.8,pt;q=0.6"})
        return r.status_code, r.text, r.url, r.content
    except requests.RequestException as e:
        return 0, type(e).__name__, url, b""


def parece_feed(texto: str) -> bool:
    cabeza = (texto or "")[:5000]
    return bool(re.search(r"<(rss|feed|rdf:RDF)[\s>]", cabeza, re.I)) and bool(
        re.search(r"<(item|entry)[\s>]", texto or "", re.I))


def bajar_feed(url: str) -> tuple[list[dict] | None, str, str, str]:
    """Intenta con el UA de bot y, si hay reto o rechazo, con el de navegador.
    Devuelve (entradas o None, ua usado, motivo del fallo, generador del feed)."""
    motivo = ""
    for etiqueta, ua in (("bot", UA_BOT), ("navegador", UA_NAVEGADOR)):
        estado, texto, _, crudo = pedir(url, ua)
        if estado == 200 and parece_feed(texto):
            d = feedparser.parse(crudo)
            entradas = entradas_de(d)
            if entradas:
                return entradas, etiqueta, "", str(d.feed.get("generator", ""))
            motivo = "feed sin entradas con fecha"
            break
        if estado == 0:
            motivo = f"sin respuesta ({texto})"
        elif estado == 200:
            motivo = "reto anti-bots" if RETO.search(texto[:20000]) else "no es un feed"
        else:
            motivo = f"HTTP {estado}"
        if estado in (404, 410):
            break        # no existe: cambiar de UA no ayuda
    return None, "", motivo, ""


def entradas_de(d) -> list[dict]:
    salida = []
    for e in d.entries:
        fecha_t = e.get("published_parsed") or e.get("updated_parsed") or e.get("created_parsed")
        if not fecha_t:
            continue
        try:
            fecha = datetime(*fecha_t[:6], tzinfo=timezone.utc)
        except (TypeError, ValueError):
            continue
        if fecha > ahora() + timedelta(days=1):
            continue
        enlace = e.get("link") or ""
        if not enlace:
            for l in e.get("links", []):
                if l.get("href"):
                    enlace = l["href"]
                    break
        titulo = limpiar(e.get("title", ""), 300)
        if not titulo or not enlace:
            continue
        resumen = e.get("summary") or ""
        if not resumen and e.get("content"):
            resumen = e["content"][0].get("value", "")
        fuente = e.get("source") or {}
        salida.append({
            "titulo": titulo,
            "enlace": enlace.strip(),
            "fecha": fecha,
            "resumen": limpiar(resumen, 420),
            "fuente_nombre": limpiar(fuente.get("title", ""), 120) if fuente else "",
            "fuente_url": (fuente.get("href") or "") if fuente else "",
        })
    return salida


def es_wordpress(url: str, generador: str = "") -> bool:
    ruta = urlparse(url).path.rstrip("/")
    return ruta.endswith("/feed") or "feed=rss2" in url or "wordpress" in generador.lower()


def pagina(url: str, n: int) -> str:
    return url + ("&" if "?" in url else "?") + f"paged={n}"


def descubrir(sitio: str) -> list[str]:
    estado, texto, final, _ = pedir(sitio, UA_NAVEGADOR, "text/html,application/xhtml+xml,*/*;q=0.8")
    if estado != 200 or not texto:
        estado, texto, final, _ = pedir(sitio, UA_BOT, "text/html,application/xhtml+xml,*/*;q=0.8")
    if estado != 200 or not texto:
        return []
    sopa = BeautifulSoup(texto, "lxml")
    halladas = []
    for l in sopa.find_all("link", href=True):
        rel = " ".join(l.get("rel") or []).lower()
        tipo = (l.get("type") or "").lower()
        titulo = (l.get("title") or "").lower()
        if "alternate" in rel and ("rss" in tipo or "atom" in tipo) and not re.search(r"coment|comment", titulo):
            halladas.append(urljoin(final, l["href"]))
    return halladas


def via_rss2json(url: str) -> list[dict] | None:
    if _cupo_rss2json["usados"] >= MAX_RSS2JSON:
        return None
    _cupo_rss2json["usados"] += 1
    estado, texto, _, _ = pedir("https://api.rss2json.com/v1/api.json?rss_url=" + quote(url, safe=""),
                                UA_BOT, "application/json")
    if estado != 200:
        return None
    try:
        j = json.loads(texto)
    except ValueError:
        return None
    if j.get("status") != "ok":
        return None
    salida = []
    for it in j.get("items", []):
        try:
            fecha = datetime.strptime(it.get("pubDate", ""), "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
        except ValueError:
            continue
        if it.get("title") and it.get("link"):
            salida.append({"titulo": limpiar(it["title"], 300), "enlace": it["link"], "fecha": fecha,
                           "resumen": limpiar(it.get("description") or "", 420),
                           "fuente_nombre": "", "fuente_url": ""})
    return salida or None


# --------------------------------------------------------------------------
# tipos de fuente
# --------------------------------------------------------------------------

def candidatos(fuente: dict, previa: dict) -> list[str]:
    lista = []
    if previa.get("url"):
        lista.append(previa["url"])
    lista += fuente.get("feeds", [])
    if fuente.get("descubrir", True):
        base = fuente.get("sitio", "")
        if base:
            base = base if base.endswith("/") else base + "/"
            lista += [urljoin(base, r) if not r.startswith("?") else base + r for r in RUTAS_COMUNES]
    vistos, unicos = set(), []
    for u in lista:
        if u and u not in vistos:
            vistos.add(u)
            unicos.append(u)
    return unicos


def fuente_feed(fuente: dict, previa: dict) -> tuple[list[dict] | None, dict]:
    intentos = []
    probadas = candidatos(fuente, previa)
    descubiertas_ya = False
    i = 0
    while i < len(probadas):
        url = probadas[i]
        i += 1
        entradas, ua, motivo, generador = bajar_feed(url)
        if entradas:
            via = "feed"
            maximo = int(fuente.get("paginas", MAX_PAGINAS))
            if maximo > 1 and es_wordpress(url, generador):
                limite = ahora() - timedelta(days=VENTANA_DIAS)
                n = 2
                while n <= maximo and min(e["fecha"] for e in entradas) > limite:
                    mas = bajar_feed(pagina(url, n))[0]
                    if not mas:
                        break
                    conocidos = {e["enlace"] for e in entradas}
                    nuevas = [e for e in mas if e["enlace"] not in conocidos]
                    if not nuevas:
                        break
                    entradas += nuevas
                    via = f"feed ({n} páginas)"
                    n += 1
            return entradas, {"url": url, "via": via, "ua": ua, "intentos": intentos}
        intentos.append(f"{url} → {motivo}")
        if i == len(probadas) and not descubiertas_ya and fuente.get("descubrir", True) and fuente.get("sitio"):
            descubiertas_ya = True
            for u in descubrir(fuente["sitio"]):
                if u not in probadas:
                    probadas.append(u)
    # último recurso: rss2json con la primera URL configurada
    primera = (fuente.get("feeds") or [None])[0]
    if primera:
        entradas = via_rss2json(primera)
        if entradas:
            return entradas, {"url": primera, "via": "rss2json", "ua": "", "intentos": intentos}
        intentos.append(f"rss2json({primera}) → sin datos")
    return None, {"intentos": intentos}


def fuente_wp_rest(fuente: dict, previa: dict) -> tuple[list[dict] | None, dict]:
    base = fuente["sitio"].rstrip("/")
    url = f"{base}/wp-json/wp/v2/posts?per_page={int(fuente.get('por_pagina', 50))}&orderby=date&order=desc&_fields=link,date_gmt,title,excerpt"
    for etiqueta, ua in (("bot", UA_BOT), ("navegador", UA_NAVEGADOR)):
        estado, texto, _, _ = pedir(url, ua, "application/json")
        if estado != 200:
            continue
        try:
            posts = json.loads(texto)
        except ValueError:
            continue
        entradas = []
        for p in posts if isinstance(posts, list) else []:
            try:
                fecha = datetime.fromisoformat(p["date_gmt"]).replace(tzinfo=timezone.utc)
            except (KeyError, TypeError, ValueError):
                continue
            titulo = limpiar((p.get("title") or {}).get("rendered", ""), 300)
            if titulo and p.get("link"):
                entradas.append({"titulo": titulo, "enlace": p["link"], "fecha": fecha,
                                 "resumen": limpiar((p.get("excerpt") or {}).get("rendered", ""), 420),
                                 "fuente_nombre": "", "fuente_url": ""})
        if entradas:
            return entradas, {"url": url, "via": "api rest", "ua": etiqueta, "intentos": []}
    return None, {"intentos": [f"{url} → sin datos"]}


def fuente_gnews(fuente: dict, previa: dict) -> tuple[list[dict] | None, dict]:
    url = ("https://news.google.com/rss/search?q=" + quote(fuente["q"] + " when:7d", safe="")
           + "&hl=" + quote(fuente["hl"]) + "&gl=" + quote(fuente["gl"]) + "&ceid=" + quote(fuente["ceid"]))
    entradas, ua, motivo, _ = bajar_feed(url)
    if entradas:
        for e in entradas:
            e["resumen"] = ""   # el observatorio no usa la descripción de Google News
        return entradas, {"url": url, "via": "feed", "ua": ua, "intentos": []}
    return None, {"intentos": [f"Google News → {motivo}"]}


TIPOS = {"feed": fuente_feed, "wp-rest": fuente_wp_rest, "gnews": fuente_gnews}


# --------------------------------------------------------------------------
# salida
# --------------------------------------------------------------------------

def recortar(entradas: list[dict], maximo: int = MAX_ITEMS) -> list[dict]:
    unicas, vistos = [], set()
    for e in sorted(entradas, key=lambda e: (e["fecha"], e["enlace"]), reverse=True):
        if e["enlace"] in vistos:
            continue
        vistos.add(e["enlace"])
        unicas.append(e)
    limite = ahora() - timedelta(days=CONSERVAR_DIAS)
    recientes = [e for e in unicas if e["fecha"] >= limite]
    elegidas = recientes if len(recientes) >= MIN_ITEMS else unicas[:max(MIN_ITEMS, len(recientes))]
    return elegidas[:maximo]


def construir_rss(fuente: dict, entradas: list[dict]) -> str:
    """RSS 2.0 determinista: sin fecha de generación, para no commitear sin cambios reales."""
    enlace = fuente.get("sitio") or "https://news.google.com/"
    partes = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        '<rss version="2.0">',
        "  <channel>",
        f"    <title>{escape(fuente['nombre'])}</title>",
        f"    <link>{escape(enlace)}</link>",
        f"    <description>{escape(fuente['nombre'])} (espejo para el Observatorio de protesta social)</description>",
        "    <generator>fabrica-de-feeds/espejo</generator>",
    ]
    for e in entradas:
        partes += [
            "    <item>",
            f"      <title>{escape(e['titulo'])}</title>",
            f"      <link>{escape(e['enlace'])}</link>",
            f"      <guid isPermaLink=\"true\">{escape(e['enlace'])}</guid>",
            f"      <pubDate>{rfc822(e['fecha'])}</pubDate>",
        ]
        if e.get("resumen"):
            partes.append(f"      <description>{escape(e['resumen'])}</description>")
        if e.get("fuente_nombre"):
            partes.append(f"      <source url={quoteattr(e.get('fuente_url') or '')}>{escape(e['fuente_nombre'])}</source>")
        partes.append("    </item>")
    partes += ["  </channel>", "</rss>", ""]
    return "\n".join(partes)


def procesar(fuente: dict, previa: dict) -> dict:
    tipo = fuente.get("tipo", "feed")
    destino = SALIDA / f"{fuente['id']}.xml"
    inicio = time.time()
    try:
        entradas, info = TIPOS[tipo](fuente, previa)
    except Exception as e:                       # una fuente rota no tumba la corrida
        entradas, info = None, {"intentos": [f"error inesperado: {type(e).__name__}: {e}"]}
    marca = ahora().isoformat(timespec="seconds")
    resultado = {
        "id": fuente["id"], "nombre": fuente["nombre"], "tipo": tipo,
        "archivo": BASE_PUBLICA + destino.name, "revisado": marca,
        "segundos": round(time.time() - inicio, 1),
    }
    if entradas:
        elegidas = recortar(entradas, int(fuente.get("max_entradas", MAX_ITEMS)))
        destino.write_text(construir_rss(fuente, elegidas), encoding="utf-8")
        limite = ahora() - timedelta(days=VENTANA_DIAS)
        resultado.update({
            "ok": True, "entradas": len(elegidas),
            "ultimos_7_dias": sum(1 for e in elegidas if e["fecha"] >= limite),
            "mas_reciente": max(e["fecha"] for e in elegidas).isoformat(timespec="minutes"),
            "url": info.get("url"), "via": info.get("via"), "ua": info.get("ua"),
            "ultima_ok": marca, "error": "",
        })
        log(f"OK    {fuente['id']:<30} {len(elegidas):>3} entradas · {info.get('via')} · {info.get('url')}")
    else:
        intentos = info.get("intentos", [])
        resultado.update({
            "ok": False, "entradas": 0, "ultimos_7_dias": 0,
            "url": previa.get("url"), "via": previa.get("via"), "ua": previa.get("ua"),
            "ultima_ok": previa.get("ultima_ok"),
            "mas_reciente": previa.get("mas_reciente"),
            "conserva_previo": destino.exists(),
            "error": intentos[-1] if intentos else "sin datos",
            "intentos": intentos[-8:],
        })
        log(f"FALLO {fuente['id']:<30} {resultado['error']}")
    return resultado


def escribir_tablero(resultados: list[dict]) -> None:
    filas = []
    for r in resultados:
        estado = "OK" if r["ok"] else ("FALLO · se conserva el anterior" if r.get("conserva_previo") else "FALLO")
        filas.append(
            "<tr>"
            f"<td><a href='{html_escape(r['id'])}.xml'>{html_escape(r['id'])}</a></td>"
            f"<td>{html_escape(r['nombre'])}</td>"
            f"<td class='n'>{r.get('entradas', 0)}</td>"
            f"<td class='n'>{r.get('ultimos_7_dias', 0)}</td>"
            f"<td>{html_escape((r.get('mas_reciente') or '—')[:16].replace('T', ' '))}</td>"
            f"<td>{html_escape(r.get('via') or '—')}</td>"
            f"<td class='{'bien' if r['ok'] else 'mal'}'>{estado}"
            + ("" if r["ok"] else f"<br><small>{html_escape(r.get('error', ''))}</small>")
            + "</td></tr>")
    ok = sum(1 for r in resultados if r["ok"])
    html_doc = f"""<!doctype html>
<html lang="es"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Espejo de feeds · Observatorio</title>
<style>
 body{{font:15px/1.5 system-ui,sans-serif;max-width:72rem;margin:2.5rem auto;padding:0 1rem}}
 table{{border-collapse:collapse;width:100%}} th,td{{border-bottom:1px solid #ddd;padding:.4rem .5rem;text-align:left;vertical-align:top}}
 td.n{{text-align:right;font-variant-numeric:tabular-nums}} .bien{{color:#1b7a43}} .mal{{color:#b5172b}} small{{color:#555}}
</style></head><body>
<h1>Espejo de feeds para el Observatorio</h1>
<p>Última revisión: {ahora().strftime('%Y-%m-%d %H:%M UTC')} · {ok} de {len(resultados)} fuentes al día.
Cada archivo es un RSS compacto en <code>{html_escape(BASE_PUBLICA)}&lt;id&gt;.xml</code>; el detalle está en
<a href="estado.json">estado.json</a>. Se actualiza cada 2 horas con GitHub Actions.</p>
<table><tr><th>Archivo</th><th>Fuente</th><th>Entradas</th><th>Últimos 7 días</th><th>Más reciente (UTC)</th><th>Vía</th><th>Estado</th></tr>
{chr(10).join(filas)}
</table></body></html>
"""
    (SALIDA / "index.html").write_text(html_doc, encoding="utf-8")


def main() -> int:
    SALIDA.mkdir(parents=True, exist_ok=True)
    fuentes = json.loads(CONFIG.read_text(encoding="utf-8"))["fuentes"]
    solo = set(sys.argv[1:])
    if solo:
        fuentes = [f for f in fuentes if f["id"] in solo]
    previo = {}
    if ESTADO.exists():
        try:
            previo = {r["id"]: r for r in json.loads(ESTADO.read_text(encoding="utf-8")).get("fuentes", [])}
        except (ValueError, KeyError):
            previo = {}

    with ThreadPoolExecutor(max_workers=HILOS) as hilos:
        resultados = list(hilos.map(lambda f: procesar(f, previo.get(f["id"], {})), fuentes))

    if solo:   # corrida parcial: mezcla con el estado previo
        nuevos = {r["id"]: r for r in resultados}
        todos = json.loads(CONFIG.read_text(encoding="utf-8"))["fuentes"]
        resultados = [nuevos.get(f["id"]) or previo.get(f["id"]) for f in todos]
        resultados = [r for r in resultados if r]

    ESTADO.write_text(json.dumps({
        "generado": ahora().isoformat(timespec="seconds"),
        "ok": sum(1 for r in resultados if r["ok"]),
        "total": len(resultados),
        "fuentes": resultados,
    }, ensure_ascii=False, indent=1), encoding="utf-8")
    escribir_tablero(resultados)

    fallos = [r for r in resultados if not r["ok"]]
    log(f"\n{len(resultados) - len(fallos)}/{len(resultados)} fuentes al día en el espejo")
    for r in fallos:
        log(f"  FALLO {r['id']}: {r.get('error')}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

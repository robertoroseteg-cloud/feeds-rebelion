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
import threading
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
# Textos del RSS y del tablero. Otro conjunto de fuentes (monitor_puebla.py) los
# cambia con configurar(); por omisión son los del observatorio, sin cambios.
PROPOSITO = "Observatorio de protesta social"
TITULO_PAGINA = "Espejo de feeds · Observatorio"
TITULO_TABLERO = "Espejo de feeds para el Observatorio"


def configurar(config: Path, salida: Path, base_publica: str, proposito: str,
               titulo_pagina: str, titulo_tablero: str) -> None:
    """Usa la misma maquinaria con otro archivo de fuentes y otra carpeta de salida."""
    global CONFIG, SALIDA, ESTADO, BASE_PUBLICA, PROPOSITO, TITULO_PAGINA, TITULO_TABLERO
    CONFIG, SALIDA, ESTADO = config, salida, salida / "estado.json"
    BASE_PUBLICA, PROPOSITO = base_publica, proposito
    TITULO_PAGINA, TITULO_TABLERO = titulo_pagina, titulo_tablero

# Sin "Mozilla": pasa el reto Anubis (Desinformémonos). Si un sitio lo rechaza,
# se repite con el de navegador, que es lo que esperan los cortafuegos comunes.
UA_BOT = "rebpodcast-feedbot/1.0 (+https://github.com/robertoroseteg-cloud)"
UA_NAVEGADOR = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36")
ACEPTA = "application/rss+xml, application/atom+xml, application/xml;q=0.9, text/xml;q=0.9, */*;q=0.8"

TIEMPO = 20            # segundos por petición
VENTANA_DIAS = 7       # lo que mira el observatorio
CONSERVAR_DIAS = 10    # margen para husos horarios y fechas tardías
MIN_ITEMS = 5          # aunque sean viejas, así se ve que el feed vive
MAX_ITEMS = 60
MAX_PAGINAS = 3
MAX_RSS2JSON = 15      # respaldo de último recurso, con cupo por corrida
FRESCO_DIAS = 21       # un feed sin nada más nuevo que esto se considera congelado
TIEMPO_REST = 45       # la API REST de algunos sitios tarda
HILOS = 6

RUTAS_COMUNES = ["feed/", "rss", "rss.xml", "feed", "feed.xml", "index.xml", "atom.xml", "?feed=rss2"]
RETO = re.compile(r"anubis|not a bot|just a moment|cf-browser-verification|captcha|"
                  r"checking your browser|enable javascript|attention required", re.I)

DIAS = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
MESES = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]

_cupo_rss2json = {"usados": 0}

# Google News corta (429/503) si le llegan muchas búsquedas juntas desde la misma IP:
# se le pregunta de una en una, con pausa, y se reintenta una vez tras esperar.
_turno_google = threading.Lock()
_ultimo_google = [0.0]
PAUSA_GOOGLE = 4
ESPERA_GOOGLE = 25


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

def pedir(url: str, ua: str, acepta: str = ACEPTA, tiempo: int = TIEMPO) -> tuple[int, str, str, bytes]:
    """Devuelve (estado HTTP, texto, URL final, bytes). Estado 0 = error de red."""
    if urlparse(url).netloc == "news.google.com":
        with _turno_google:
            for intento in (1, 2):
                espera = _ultimo_google[0] + PAUSA_GOOGLE - time.time()
                if espera > 0:
                    time.sleep(espera)
                respuesta = _pedir(url, ua, acepta, tiempo)
                _ultimo_google[0] = time.time()
                if respuesta[0] not in (429, 503) or intento == 2:
                    return respuesta
                time.sleep(ESPERA_GOOGLE)
    return _pedir(url, ua, acepta, tiempo)


def _pedir(url: str, ua: str, acepta: str, tiempo: int) -> tuple[int, str, str, bytes]:
    try:
        r = requests.get(url, timeout=tiempo, headers={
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
            break        # caída de red o tiempo agotado: otro UA no cambia nada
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


def anticache(url: str, fuente: dict) -> str:
    """Desinformémonos sirve a los robots una copia congelada: un parámetro distinto en cada corrida la salta."""
    if not fuente.get("anticache"):
        return url
    return url + ("&" if "?" in url else "?") + f"_={int(time.time())}"


def fresca(entradas: list[dict] | None) -> bool:
    return bool(entradas) and max(e["fecha"] for e in entradas) >= ahora() - timedelta(days=FRESCO_DIAS)


def dominio_de(url: str) -> str:
    partes = urlparse(url).netloc.lower().split(".")
    if partes and partes[0] in ("www", "es", "beta", "m"):
        partes = partes[1:]
    return ".".join(partes)


def api_rest(fuente: dict) -> tuple[list[dict] | None, str]:
    """Entradas recientes por la API REST de WordPress (opcionalmente de una categoría)."""
    cfg = fuente.get("rest") or {}
    partes = urlparse(fuente["sitio"])
    base = f"{partes.scheme}://{partes.netloc}"
    params = f"per_page={int(cfg.get('por_pagina', fuente.get('por_pagina', 30)))}&orderby=date&order=desc&_fields=link,date_gmt,title,excerpt"
    motivo = ""
    for etiqueta, ua in (("bot", UA_BOT), ("navegador", UA_NAVEGADOR)):
        if cfg.get("categoria"):
            estado, texto, _, _ = pedir(anticache(f"{base}/wp-json/wp/v2/categories?slug={quote(cfg['categoria'])}&_fields=id", fuente),
                                        ua, "application/json", TIEMPO_REST)
            try:
                cat = json.loads(texto)[0]["id"] if estado == 200 else None
            except (ValueError, LookupError, TypeError):
                cat = None
            if not cat:
                motivo = f"categoría «{cfg['categoria']}»: " + (f"HTTP {estado}" if estado else "sin respuesta")
                continue
            url = f"{base}/wp-json/wp/v2/posts?categories={cat}&{params}"
        else:
            url = f"{base}/wp-json/wp/v2/posts?{params}"
        estado, texto, _, _ = pedir(anticache(url, fuente), ua, "application/json", TIEMPO_REST)
        if estado == 0:
            time.sleep(5)
            estado, texto, _, _ = pedir(anticache(url, fuente), ua, "application/json", TIEMPO_REST)
        if estado != 200:
            motivo = f"API REST: HTTP {estado}" if estado else f"API REST: sin respuesta ({texto})"
            if estado == 0:
                break
            continue
        try:
            posts = json.loads(texto)
        except ValueError:
            motivo = "API REST: no devolvió JSON" + (" (reto anti-bots)" if RETO.search(texto[:20000]) else "")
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
            return entradas, etiqueta
        motivo = "API REST: sin entradas"
    return None, motivo


GN_IDIOMAS = {"es": ("es-419", "MX", "MX:es-419"), "pt": ("pt-BR", "BR", "BR:pt-419"), "en": ("en-US", "US", "US:en")}


def google_news_sitio(fuente: dict) -> tuple[list[dict] | None, str]:
    """Respaldo para sitios sin feed o que bloquean robots: lo que Google News tiene de ese dominio."""
    dominio = fuente.get("gnews_sitio") or dominio_de(fuente.get("sitio", ""))
    if not dominio:
        return None, "sin dominio"
    hl, gl, ceid = GN_IDIOMAS.get(fuente.get("idioma", "es"), GN_IDIOMAS["es"])
    url = (f"https://news.google.com/rss/search?q={quote(f'site:{dominio} when:7d', safe='')}"
           f"&hl={hl}&gl={gl}&ceid={quote(ceid)}")
    entradas, _, motivo, _ = bajar_feed(url)
    if not entradas:
        return None, f"Google News site:{dominio} → " + ("sin notas en 7 días" if motivo == "no es un feed" else motivo or "sin notas")
    for e in entradas:
        sufijo = " - " + e["fuente_nombre"] if e["fuente_nombre"] else ""
        if sufijo and e["titulo"].endswith(sufijo):
            e["titulo"] = e["titulo"][: -len(sufijo)]
        e["resumen"] = ""
        e["fuente_nombre"] = e["fuente_nombre"] or fuente["nombre"]
        e["fuente_url"] = e["fuente_url"] or f"https://{dominio}"
    return entradas, ""


def fuente_feed(fuente: dict, previa: dict) -> tuple[list[dict] | None, dict]:
    intentos = []
    congeladas, info_congeladas = None, {}

    # 1. API REST de WordPress, si la fuente la pide (Desinformémonos: su feed para robots está congelado)
    if "rest" in fuente:
        entradas, ua = api_rest(fuente)
        if fresca(entradas):
            return entradas, {"url": fuente["sitio"], "via": "api rest", "ua": ua, "intentos": intentos}
        intentos.append(ua if not entradas else "API REST: solo entradas viejas")
        if entradas:
            congeladas, info_congeladas = entradas, {"url": fuente["sitio"], "via": "api rest (sin novedades)", "ua": ua}

    # 2. feeds: la última URL buena, las configuradas, rutas comunes y lo que anuncie la portada
    probadas = candidatos(fuente, previa)
    descubiertas_ya = False
    caidas = {}          # host -> caídas de red seguidas
    i = 0
    while i < len(probadas):
        url = probadas[i]
        i += 1
        host = urlparse(url).netloc
        if caidas.get(host, 0) >= 2:
            continue     # el host no responde: no tiene caso probar más rutas suyas
        entradas, ua, motivo, generador = bajar_feed(anticache(url, fuente))
        caidas[host] = caidas.get(host, 0) + 1 if motivo.startswith("sin respuesta") else 0
        if entradas:
            via = "feed"
            maximo = int(fuente.get("paginas", MAX_PAGINAS))
            if maximo > 1 and es_wordpress(url, generador):
                limite = ahora() - timedelta(days=VENTANA_DIAS)
                n = 2
                while n <= maximo and min(e["fecha"] for e in entradas) > limite:
                    mas = bajar_feed(anticache(pagina(url, n), fuente))[0]
                    if not mas:
                        break
                    conocidos = {e["enlace"] for e in entradas}
                    nuevas = [e for e in mas if e["enlace"] not in conocidos]
                    if not nuevas:
                        break
                    entradas += nuevas
                    via = f"feed ({n} páginas)"
                    n += 1
            if fresca(entradas):
                return entradas, {"url": url, "via": via, "ua": ua, "intentos": intentos}
            intentos.append(f"{url} → feed sin novedades desde {max(e['fecha'] for e in entradas):%Y-%m-%d}")
            if not congeladas:
                congeladas, info_congeladas = entradas, {"url": url, "via": "feed (sin novedades)", "ua": ua}
            break
        intentos.append(f"{url} → {motivo}")
        if (i == len(probadas) and not descubiertas_ya and fuente.get("descubrir", True) and fuente.get("sitio")
                and caidas.get(urlparse(fuente["sitio"]).netloc, 0) < 2):
            descubiertas_ya = True
            for u in descubrir(fuente["sitio"]):
                if u not in probadas:
                    probadas.append(u)

    # 3. rss2json con la primera URL configurada (sirve cuando el sitio bloquea al robot pero no a rss2json)
    primera = (fuente.get("feeds") or [None])[0]
    if primera and not congeladas:      # si el sitio entrega un feed viejo, rss2json no trae nada más nuevo
        entradas = via_rss2json(primera)
        if fresca(entradas):
            return entradas, {"url": primera, "via": "rss2json", "ua": "", "intentos": intentos}
        intentos.append(f"rss2json({primera}) → " + ("solo entradas viejas" if entradas else "sin datos"))

    # 4. Google News con site:dominio (sitios que bloquean robots, sin feed o con feed congelado)
    if fuente.get("gnews", True):
        entradas, motivo = google_news_sitio(fuente)
        if entradas:
            if congeladas:
                entradas = congeladas + entradas
            return entradas, {"url": fuente.get("sitio"), "via": "google news (site:)", "ua": "", "intentos": intentos}
        intentos.append(motivo)

    if congeladas:
        return congeladas, {**info_congeladas, "intentos": intentos}
    return None, {"intentos": intentos}


def fuente_wp_rest(fuente: dict, previa: dict) -> tuple[list[dict] | None, dict]:
    entradas, ua_o_motivo = api_rest(fuente)
    if entradas:
        return entradas, {"url": fuente["sitio"], "via": "api rest", "ua": ua_o_motivo, "intentos": []}
    return None, {"intentos": [ua_o_motivo or "API REST: sin datos"]}


def fuente_gnews(fuente: dict, previa: dict) -> tuple[list[dict] | None, dict]:
    cuando = fuente.get("cuando", "7d")   # ventana de la búsqueda (when:2d, when:7d...)
    url = ("https://news.google.com/rss/search?q=" + quote(fuente["q"] + f" when:{cuando}", safe="")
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
        f"    <description>{escape(fuente['nombre'])} (espejo para el {escape(PROPOSITO)})</description>",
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
        if info.get("intentos"):
            resultado["notas"] = info["intentos"][-4:]
        log(f"OK    {fuente['id']:<30} {len(elegidas):>3} entradas · {info.get('via')} · {info.get('url')}"
            + "".join(f"\n        · {x}" for x in info.get("intentos", [])[-4:]))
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
<title>{html_escape(TITULO_PAGINA)}</title>
<style>
 body{{font:15px/1.5 system-ui,sans-serif;max-width:72rem;margin:2.5rem auto;padding:0 1rem}}
 table{{border-collapse:collapse;width:100%}} th,td{{border-bottom:1px solid #ddd;padding:.4rem .5rem;text-align:left;vertical-align:top}}
 td.n{{text-align:right;font-variant-numeric:tabular-nums}} .bien{{color:#1b7a43}} .mal{{color:#b5172b}} small{{color:#555}}
</style></head><body>
<h1>{html_escape(TITULO_TABLERO)}</h1>
<p>Última revisión: {ahora().strftime('%Y-%m-%d %H:%M UTC')} · {ok} de {len(resultados)} fuentes al día.
Cada archivo es un RSS compacto en <code>{html_escape(BASE_PUBLICA)}&lt;id&gt;.xml</code>; el detalle está en
<a href="estado.json">estado.json</a>. Se actualiza cada 2 horas con GitHub Actions.</p>
<table><tr><th>Archivo</th><th>Fuente</th><th>Entradas</th><th>Últimos 7 días</th><th>Más reciente (UTC)</th><th>Vía</th><th>Estado</th></tr>
{chr(10).join(filas)}
</table></body></html>
"""
    (SALIDA / "index.html").write_text(html_doc, encoding="utf-8")


def main(ids: list[str] | None = None) -> int:
    SALIDA.mkdir(parents=True, exist_ok=True)
    fuentes = json.loads(CONFIG.read_text(encoding="utf-8"))["fuentes"]
    solo = set(sys.argv[1:] if ids is None else ids)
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

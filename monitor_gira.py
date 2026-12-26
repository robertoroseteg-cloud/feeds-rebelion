#!/usr/bin/env python3
"""
Fuentes del Observatorio de la Gira por la Vida, Capítulo México (EZLN).

El panel (un HTML hermano del Observatorio de protesta social) lee resumen.json y los
archivos de dias/ desde GitHub Pages.

Usa la misma maquinaria que espejo.py y monitor_puebla.py, con su propio archivo de
fuentes (monitor-gira.json) y su carpeta (docs/monitor-gira/). A los tipos del espejo
(feed, wp-rest, gnews) les suma dos:

  - "espejo": lee el XML que el espejo del observatorio ya publicó en docs/espejo/<id>.xml
    (Radio Zapatista, Avispa, Frayba...), para no descargar dos veces lo mismo. Si ese
    archivo no existe, descarga la fuente como un feed normal.
  - "gdelt": la API DOC 2.0 de GDELT (prensa de todo el mundo, en todos los idiomas).

Las búsquedas de Google News usan "cuando_inicial" (más días) la primera vez que corren,
para recuperar lo publicado desde el arranque de la gira.

Después lo reúne todo, sin duplicados, en docs/monitor-gira/:

  - dias/AAAA-MM-DD.json  las notas de cada día (hora del centro de México), acumuladas
                          desde "inicio": una nota que deja de salir en las fuentes se queda.
                          Un día con muchas notas se parte en AAAA-MM-DD-b.json, -c..., de
                          hasta 150 KB, para que el panel los cargue rápido.
  - items.json            las notas de las últimas 96 horas, para consultas rápidas.
  - resumen.json          conteos por día, eje, grupo, idioma y estado, y el estado de las fuentes.

Solo se queda una nota si su título o su resumen nombran al movimiento zapatista ("filtro"
en monitor-gira.json), venga de donde venga: las búsquedas de Google News y GDELT también
encuentran páginas que solo lo mencionan en un recuadro lateral. La excepción son las
fuentes con "filtro": false y los medios de "medios_sin_filtro" (Enlace Zapatista).

Cada nota lleva sus ejes (palabra zapatista, familias buscadoras, agenda...), los estados
de la República que menciona y "alerta": true si cae en el eje de seguridad. Una alerta es
una candidata para revisión humana, no un hecho verificado.

Igual que el espejo, nunca termina en error por una fuente caída: el detalle queda en
docs/monitor-gira/estado.json y en el tablero docs/monitor-gira/index.html.

Uso:
  python monitor_gira.py                 descarga todas las fuentes y reúne
  python monitor_gira.py gn-gira gdelt   solo esas fuentes, y reúne
  python monitor_gira.py --reunir        no descarga: solo reúne los XML que ya hay
  python monitor_gira.py --reclasificar  reúne y vuelve a etiquetar todos los días
"""

from __future__ import annotations

import hashlib
import json
import re
import sys
import time
import unicodedata
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import quote

import feedparser

import espejo

RAIZ = Path(__file__).resolve().parent
CONFIG = RAIZ / "monitor-gira.json"
SALIDA = RAIZ / "docs" / "monitor-gira"
DIAS = SALIDA / "dias"
ESPEJO = RAIZ / "docs" / "espejo"
BASE_PUBLICA = "https://robertoroseteg-cloud.github.io/feeds-rebelion/monitor-gira/"
BASE_ESPEJO = "https://robertoroseteg-cloud.github.io/feeds-rebelion/espejo/"
MX = timezone(timedelta(hours=-6))   # centro de México: sin horario de verano desde 2022
VENTANA_ITEMS_H = 96
MAX_BYTES_PARTE = 150_000            # archivos chicos: el panel los carga rápido
LETRAS = "abcdefghijklmnopqrstuvwxyz"

GDELT_IDIOMAS = {
    "spanish": "es", "english": "en", "italian": "it", "french": "fr", "german": "de",
    "portuguese": "pt", "catalan": "ca", "galician": "gl", "basque": "eu", "greek": "el",
    "dutch": "nl", "swedish": "sv", "norwegian": "no", "danish": "da", "finnish": "fi",
    "polish": "pl", "czech": "cs", "turkish": "tr", "russian": "ru", "ukrainian": "uk",
    "arabic": "ar", "hebrew": "he", "japanese": "ja", "korean": "ko", "chinese": "zh",
}

# Palabras frecuentes que solo (o casi solo) usa cada idioma: bastan para un título.
PALABRAS = {
    "es": {"el", "los", "las", "del", "y", "sus", "al", "lo", "como", "pero", "tras", "ante", "desde", "hacia"},
    "en": {"the", "and", "of", "to", "with", "from", "for", "their", "after", "against", "on", "is"},
    "it": {"il", "della", "degli", "delle", "gli", "nel", "nella", "che", "sono", "per", "dalla", "alla"},
    "fr": {"le", "les", "des", "du", "une", "dans", "avec", "est", "pour", "aux", "sur", "au"},
    "pt": {"os", "das", "dos", "não", "uma", "com", "em", "na", "no", "ao", "pelo", "pela"},
    "de": {"der", "die", "das", "und", "mit", "von", "für", "ist", "ein", "eine", "den", "auf"},
}


# --------------------------------------------------------------------------
# texto
# --------------------------------------------------------------------------

def normalizar(texto: str) -> str:
    """Minúsculas, sin acentos y con espacios simples: así se compara y se etiqueta."""
    t = unicodedata.normalize("NFKD", texto or "").encode("ascii", "ignore").decode("ascii")
    return re.sub(r"\s+", " ", t.lower()).strip()


def clave_titulo(titulo: str) -> str:
    return re.sub(r"[^a-z0-9 ]", "", normalizar(titulo))[:160]


def adivinar_idioma(texto: str, defecto: str = "es") -> str:
    palabras = re.findall(r"[a-zà-ÿ]+", (texto or "").lower())
    if len(palabras) < 4:
        return defecto
    puntos = {idioma: sum(1 for p in palabras if p in lista) for idioma, lista in PALABRAS.items()}
    mejor = max(puntos, key=puntos.get)
    if puntos[mejor] >= 2 and puntos[mejor] > puntos.get(defecto, 0):
        return mejor
    return defecto


def es_google_news(url: str) -> bool:
    return "news.google.com" in (url or "")


def dia_local(fecha: datetime) -> str:
    return fecha.astimezone(MX).strftime("%Y-%m-%d")


# --------------------------------------------------------------------------
# tipos de fuente propios
# --------------------------------------------------------------------------

def fuente_espejo_local(fuente: dict, previa: dict) -> tuple[list[dict] | None, dict]:
    """El XML que el espejo del observatorio ya publicó; si falta, se descarga la fuente."""
    nombre = f"{fuente.get('espejo', fuente['id'])}.xml"
    ruta = ESPEJO / nombre
    if ruta.exists():
        entradas = espejo.entradas_de(feedparser.parse(ruta.read_bytes()))
        if entradas:
            return entradas, {"url": BASE_ESPEJO + nombre, "via": "espejo del observatorio", "ua": "", "intentos": []}
        motivo = f"docs/espejo/{nombre} no tiene entradas con fecha"
    else:
        motivo = f"docs/espejo/{nombre} no existe"
    if not fuente.get("sitio"):
        return None, {"intentos": [motivo]}
    entradas, info = espejo.fuente_feed(fuente, previa)
    info["intentos"] = [motivo] + info.get("intentos", [])
    return entradas, info


def fuente_gdelt(fuente: dict, previa: dict) -> tuple[list[dict] | None, dict]:
    """API DOC 2.0 de GDELT: lista de artículos de los últimos días que mencionan la consulta."""
    primera = not (SALIDA / f"{fuente['id']}.xml").exists()
    lapso = fuente.get("lapso_inicial" if primera else "lapso", "3d")
    url = ("https://api.gdeltproject.org/api/v2/doc/doc?query=" + quote(fuente["q"], safe="")
           + f"&mode=artlist&format=json&sort=datedesc&maxrecords={int(fuente.get('max_entradas', 250))}"
           + f"&timespan={lapso}")
    motivo = ""
    for intento in (1, 2):
        estado, texto, _, _ = espejo.pedir(url, espejo.UA_BOT, "application/json", 60)
        if estado == 200 and texto.lstrip().startswith("{"):
            try:
                datos = json.loads(texto, strict=False)
            except ValueError:
                motivo = "GDELT devolvió JSON inválido"
            else:
                break
        elif estado == 200:
            motivo = "GDELT: " + espejo.limpiar(texto, 120)     # aviso de límite de consultas u otro texto
        else:
            motivo = f"GDELT: HTTP {estado}" if estado else f"GDELT: sin respuesta ({texto})"
        if intento == 1:
            time.sleep(7)          # GDELT pide no más de una consulta cada 5 segundos
    else:
        return None, {"intentos": [motivo]}

    entradas = []
    for a in datos.get("articles") or []:
        try:
            fecha = datetime.strptime(a.get("seendate", ""), "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc)
        except ValueError:
            continue
        titulo = espejo.limpiar(a.get("title", ""), 300)
        if not titulo or not a.get("url"):
            continue
        dominio = (a.get("domain") or "").strip()
        entradas.append({
            "titulo": titulo, "enlace": a["url"].strip(), "fecha": fecha,
            # El idioma y el país viajan en la descripción del RSS; reunir() los recupera.
            "resumen": f"GDELT · {a.get('language') or '?'} · {a.get('sourcecountry') or '?'}",
            "fuente_nombre": dominio, "fuente_url": f"https://{dominio}" if dominio else "",
        })
    if not entradas:
        return None, {"intentos": [f"GDELT: sin artículos en {lapso}"]}
    return entradas, {"url": url, "via": "api gdelt", "ua": "bot", "intentos": []}


def gnews_con_ventana_inicial(original):
    """La primera vez que corre una búsqueda usa 'cuando_inicial' para recuperar días atrás."""
    def tipo(fuente: dict, previa: dict):
        if not (SALIDA / f"{fuente['id']}.xml").exists() and fuente.get("cuando_inicial"):
            fuente = {**fuente, "cuando": fuente["cuando_inicial"]}
        return original(fuente, previa)
    return tipo


# --------------------------------------------------------------------------
# reunir
# --------------------------------------------------------------------------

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
        })
    return salida


def cargar_dias() -> dict[str, list[dict]]:
    """Notas ya guardadas, por día (las partes -b, -c... se juntan)."""
    dias: dict[str, list[dict]] = {}
    if not DIAS.exists():
        return dias
    for ruta in sorted(DIAS.glob("*.json")):
        try:
            datos = json.loads(ruta.read_text(encoding="utf-8"))
        except ValueError:
            espejo.log(f"AVISO {ruta.name} no es JSON válido: se ignora")
            continue
        dias.setdefault(datos["fecha"], []).extend(datos.get("notas", []))
    return dias


def etiquetar(item: dict, ejes, estados, ejes_fijos: dict[str, list[str]]) -> None:
    texto = normalizar(item["titulo"] + " " + item.get("resumen", ""))
    marcados = {eid for eid, patron in ejes if patron.search(texto)}
    for origen in item.get("origen", []):
        marcados.update(ejes_fijos.get(origen, []))
    if item.get("idioma") not in ("es", "?", ""):
        marcados.add("internacional")
    orden = [eid for eid, _ in ejes]
    item["ejes"] = [eid for eid in orden if eid in marcados]
    item["estados"] = [clave for clave, patron in estados if patron.search(texto)]
    item["alerta"] = "seguridad" in marcados


def compacta(item: dict) -> dict:
    """Lo que se guarda de cada nota en los archivos por día."""
    salida = {k: item[k] for k in ("id", "titulo", "enlace", "medio", "fecha", "grupos", "origen",
                                   "idioma", "ejes", "estados", "alerta", "primera_vez")}
    if item.get("resumen"):
        salida["resumen"] = espejo.limpiar(item["resumen"], 240)
    if item.get("enlaces_alternos"):
        salida["enlaces_alternos"] = item["enlaces_alternos"][:3]
    return salida


def escribir_dia(fecha: str, notas: list[dict]) -> list[str]:
    """Escribe el día en una o más partes de hasta MAX_BYTES_PARTE y borra partes sobrantes."""
    DIAS.mkdir(parents=True, exist_ok=True)
    notas = sorted(notas, key=lambda n: (n["fecha"], n["id"]), reverse=True)
    lineas = [json.dumps(compacta(n), ensure_ascii=False, separators=(",", ":")) for n in notas]
    grupos, actual, tam = [], [], 0
    for linea in lineas:
        peso = len(linea.encode("utf-8")) + 2
        if actual and tam + peso > MAX_BYTES_PARTE:
            grupos.append(actual)
            actual, tam = [], 0
        actual.append(linea)
        tam += peso
    grupos.append(actual)
    nombres = []
    for i, grupo in enumerate(grupos):
        nombre = f"{fecha}.json" if i == 0 else f"{fecha}-{LETRAS[i]}.json"
        cabeza = json.dumps({"fecha": fecha, "parte": LETRAS[i], "partes": len(grupos)}, ensure_ascii=False)[:-1]
        texto = cabeza + ',"notas":[\n' + ",\n".join(grupo) + "\n]}\n"
        ruta = DIAS / nombre
        if not ruta.exists() or ruta.read_text(encoding="utf-8") != texto:
            ruta.write_text(texto, encoding="utf-8")
        nombres.append(nombre)
    for sobrante in DIAS.glob(f"{fecha}-*.json"):
        if sobrante.name not in nombres:
            sobrante.unlink()
    return nombres


def reunir(reclasificar: bool = False) -> dict:
    config = json.loads(CONFIG.read_text(encoding="utf-8"))
    filtro = re.compile(config["filtro"])
    sin_filtro = {f["id"] for f in config["fuentes"] if f.get("filtro", True) is False}
    medios_libres_de_filtro = set(config.get("medios_sin_filtro", []))

    # Google News y GDELT ya exigen que la nota mencione al EZLN: de ahí pasan también los
    # títulos sobre familias buscadoras en la Ciudad de México, la marcha o el abrazo.
    busquedas = {f["id"] for f in config["fuentes"] if f.get("tipo") in ("gnews", "gdelt")}
    filtro_busquedas = re.compile(config["filtro_busquedas"]) if config.get("filtro_busquedas") else None

    def relevante(titulo: str, resumen: str, origen: list[str], medio: str) -> bool:
        if set(origen) & sin_filtro or medio in medios_libres_de_filtro:
            return True
        texto = normalizar(titulo + " " + resumen)
        if filtro.search(texto):
            return True
        return bool(filtro_busquedas and set(origen) & busquedas and filtro_busquedas.search(texto))
    ejes = [(e["id"], re.compile(e["patron"])) for e in config["ejes"]]
    estados = [(s["clave"], re.compile(s["patron"])) for s in config["estados"]]
    ejes_fijos = {f["id"]: f.get("ejes", []) for f in config["fuentes"]}
    grupo_de = {f["id"]: f.get("grupo", "") for f in config["fuentes"]}
    inicio = datetime.fromisoformat(config["inicio"] + "T00:00:00-06:00")
    ahora = espejo.ahora()
    marca = ahora.isoformat(timespec="minutes")

    # 1. lo que trae esta pasada, sin duplicados por enlace
    actuales: dict[str, dict] = {}
    for fuente in config["fuentes"]:
        ruta = SALIDA / f"{fuente['id']}.xml"
        if not ruta.exists():
            continue
        tipo = fuente.get("tipo", "feed")
        busqueda = tipo == "gnews"
        for e in leer_xml(ruta):
            if not e["titulo"] or not e["enlace"] or e["fecha"] < inicio or e["fecha"] > ahora + timedelta(hours=12):
                continue
            titulo, resumen, medio = e["titulo"], e["resumen"], e["medio"]
            idioma = fuente.get("idioma", "es")
            if busqueda:
                if medio and titulo.endswith(" - " + medio):
                    titulo = titulo[: -len(" - " + medio)]
                resumen = ""
            elif tipo == "gdelt":
                m = re.match(r"GDELT · ([^·]+) · ", resumen)
                lengua = (m.group(1).strip().lower() if m else "")
                idioma = GDELT_IDIOMAS.get(lengua, lengua[:2] or "?")
                resumen = ""
            else:
                medio = fuente["nombre"]
            if not relevante(titulo, resumen, [fuente["id"]], medio):
                continue
            if idioma == "auto":
                idioma = adivinar_idioma(titulo + " " + resumen)
            iid = hashlib.sha1(e["enlace"].encode("utf-8")).hexdigest()[:12]
            item = actuales.get(iid)
            if not item:
                item = actuales[iid] = {
                    "id": iid, "titulo": titulo, "enlace": e["enlace"], "enlaces_alternos": [],
                    "fecha": e["fecha"].isoformat(timespec="minutes"),
                    "medio": medio or ("Google News" if busqueda else fuente["nombre"]),
                    "resumen": resumen, "grupos": [], "origen": [], "idioma": idioma,
                }
            for campo, valor in (("origen", fuente["id"]), ("grupos", fuente.get("grupo", ""))):
                if valor and valor not in item[campo]:
                    item[campo].append(valor)

    # 2. contra lo ya guardado: mismo enlace o mismo titular → misma nota (se queda en su día)
    dias = cargar_dias()
    por_id: dict[str, dict] = {}
    dia_de: dict[str, str] = {}
    por_titulo: dict[str, str] = {}
    for fecha, notas in dias.items():
        for n in notas:
            por_id[n["id"]] = n
            dia_de[n["id"]] = fecha
            clave = clave_titulo(n["titulo"])
            if len(clave) >= 25:
                por_titulo.setdefault(clave, n["id"])

    tocados: set[str] = set()
    nuevas = 0
    # primero los enlaces directos: así, si una nota llega por un medio y por Google News,
    # se queda con el enlace del medio
    for item in sorted(actuales.values(), key=lambda i: es_google_news(i["enlace"])):
        clave = clave_titulo(item["titulo"])
        base_id = item["id"] if item["id"] in por_id else por_titulo.get(clave) if len(clave) >= 25 else None
        if base_id:
            base = por_id[base_id]
            if item["enlace"] != base["enlace"]:
                if es_google_news(base["enlace"]) and not es_google_news(item["enlace"]):
                    base.setdefault("enlaces_alternos", []).insert(0, base["enlace"])
                    base["enlace"] = item["enlace"]
                    if base.get("medio") in ("Google News", "") and item["medio"]:
                        base["medio"] = item["medio"]
                elif item["enlace"] not in base.setdefault("enlaces_alternos", []):
                    base["enlaces_alternos"].append(item["enlace"])
            for campo in ("origen", "grupos"):
                for valor in item[campo]:
                    if valor not in base.setdefault(campo, []):
                        base[campo].append(valor)
            if not base.get("resumen") and item["resumen"]:
                base["resumen"] = item["resumen"]
            tocados.add(dia_de[base_id])
        else:
            item["primera_vez"] = marca
            fecha = dia_local(datetime.fromisoformat(item["fecha"]))
            dias.setdefault(fecha, []).append(item)
            por_id[item["id"]] = item
            dia_de[item["id"]] = fecha
            if len(clave) >= 25:
                por_titulo[clave] = item["id"]
            tocados.add(fecha)
            nuevas += 1

    # 3. etiquetas y archivos por día (solo los días que cambiaron, o todos con --reclasificar).
    #    De paso se descartan las notas guardadas que ya no pasan el filtro (si se afinó).
    for fecha in (dias if reclasificar else tocados):
        dias[fecha] = [n for n in dias[fecha]
                       if relevante(n["titulo"], n.get("resumen", ""), n.get("origen", []), n.get("medio", ""))]
        for n in dias[fecha]:
            n.setdefault("grupos", sorted({grupo_de.get(o, "") for o in n.get("origen", [])} - {""}))
            etiquetar(n, ejes, estados, ejes_fijos)
    archivos = {}
    for fecha in sorted(dias):
        if reclasificar or fecha in tocados or not (DIAS / f"{fecha}.json").exists():
            archivos[fecha] = escribir_dia(fecha, dias[fecha])
        else:
            archivos[fecha] = sorted(p.name for p in DIAS.glob(f"{fecha}*.json"))

    # 4. items.json: las últimas 96 horas, con todo el detalle
    limite = ahora - timedelta(hours=VENTANA_ITEMS_H)
    recientes = [n for notas in dias.values() for n in notas if datetime.fromisoformat(n["fecha"]) >= limite]
    recientes.sort(key=lambda n: (n["fecha"], n["id"]), reverse=True)
    (SALIDA / "items.json").write_text(json.dumps({
        "generado": marca, "ventana_horas": VENTANA_ITEMS_H, "total": len(recientes),
        "items": [compacta(n) for n in recientes],
    }, ensure_ascii=False, indent=1), encoding="utf-8")

    # 5. resumen.json: conteos por día y estado de las fuentes
    estado = {}
    ruta_estado = SALIDA / "estado.json"
    if ruta_estado.exists():
        try:
            estado = {r["id"]: r for r in json.loads(ruta_estado.read_text(encoding="utf-8"))["fuentes"]}
        except (ValueError, KeyError):
            estado = {}
    fuentes = []
    for f in config["fuentes"]:
        r = estado.get(f["id"], {})
        fuentes.append({
            "id": f["id"], "nombre": f["nombre"], "tipo": f.get("tipo", "feed"), "grupo": f.get("grupo", ""),
            "idioma": f.get("idioma", "es"), "ok": bool(r.get("ok")), "via": r.get("via") or "",
            "error": r.get("error") or "", "mas_reciente": r.get("mas_reciente") or "",
            "entradas": r.get("entradas", 0),
        })

    def contar(notas: list[dict], campo: str) -> dict[str, int]:
        cuenta: dict[str, int] = {}
        for n in notas:
            valores = n.get(campo, [])
            for v in (valores if isinstance(valores, list) else [valores]):
                cuenta[v] = cuenta.get(v, 0) + 1
        return dict(sorted(cuenta.items(), key=lambda kv: (-kv[1], kv[0])))

    todas = [n for notas in dias.values() for n in notas]
    resumen = {
        "generado": marca,
        "inicio": config["inicio"], "fin": config["fin"], "zona_horaria": "-06:00",
        "fuentes_ok": sum(1 for f in fuentes if f["ok"]), "fuentes_total": len(fuentes),
        "total": len(todas), "nuevas_esta_pasada": nuevas,
        "ejes": [{"id": e["id"], "nombre": e["nombre"], "descripcion": e["descripcion"]} for e in config["ejes"]],
        "grupos": config.get("grupos", {}),
        "estados": [{"clave": s["clave"], "nombre": s["nombre"]} for s in config["estados"]],
        "menciones_estados": contar(todas, "estados"),
        "dias": [{
            "fecha": fecha, "total": len(notas), "alertas": sum(1 for n in notas if n.get("alerta")),
            "por_eje": contar(notas, "ejes"), "por_grupo": contar(notas, "grupos"),
            "por_idioma": contar(notas, "idioma"), "archivos": archivos[fecha],
        } for fecha, notas in sorted(dias.items())],
        "fuentes": fuentes,
    }
    (SALIDA / "resumen.json").write_text(json.dumps(resumen, ensure_ascii=False, indent=1), encoding="utf-8")
    return resumen


def main(argv: list[str]) -> int:
    reclasificar = "--reclasificar" in argv
    solo_reunir = "--reunir" in argv
    ids = [a for a in argv if not a.startswith("--")]
    espejo.configurar(
        CONFIG, SALIDA, BASE_PUBLICA,
        proposito="Monitor de la Gira por la Vida (EZLN)",
        titulo_pagina="Fuentes del monitor · Gira por la Vida",
        titulo_tablero="Fuentes del Monitor de la Gira por la Vida, Capítulo México",
    )
    espejo.CONSERVAR_DIAS = 30          # la primera pasada recupera semanas; las demás, días
    espejo.TIPOS["espejo"] = fuente_espejo_local
    espejo.TIPOS["gdelt"] = fuente_gdelt
    espejo.TIPOS["gnews"] = gnews_con_ventana_inicial(espejo.TIPOS["gnews"])
    if not solo_reunir:
        espejo.main(ids)
    resultado = reunir(reclasificar)
    espejo.log(f"monitor-gira: {resultado['total']} notas desde {resultado['inicio']} "
               f"({resultado['nuevas_esta_pasada']} nuevas en esta pasada) · "
               f"{resultado['fuentes_ok']}/{resultado['fuentes_total']} fuentes al día")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))

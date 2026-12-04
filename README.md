# Fábrica de feeds

Genera feeds RSS propios a partir de las páginas de categoría de
**rebelion.org** y los publica gratis en GitHub Pages.
Sustituye a PolitePaul: sin cuenta, sin cupos, sin feeds congelados.

Los repos de podcast no cambian de código: solo apuntan su `feeds.txt`
a la nueva URL y su `generar.py` (feedparser) sigue funcionando igual.

---

## Cómo funciona

Para cada fuente de `fuentes.json` el script intenta tres estrategias en orden
y se queda con la primera que devuelva entradas:

1. **Feed nativo de WordPress** — `<url_categoría>feed/`.
   Si existe, se copia tal cual (es la opción más fiel y con texto completo).
2. **API REST de WordPress** — `/wp-json/wp/v2/posts?categories=<id>`.
   Datos estructurados: título, enlace, fecha real y extracto.
3. **Raspado del HTML** de la página de categoría. Último recurso.

Regla de seguridad: **si una fuente falla, no se sobrescribe el XML anterior.**
Un feed viejo es inofensivo; un feed vacío haría que el pipeline no genere nada.

El estado de cada corrida queda en `docs/index.html` y `docs/estado.json`.

---

## Espejo para el Observatorio de protesta social

El observatorio corre en el navegador y no puede leer feeds de otros sitios sin
un intermediario (CORS). Los gratuitos (allorigins, corsproxy.io, codetabs,
rss2json) fallan seguido, así que `espejo.py` descarga esos feeds desde GitHub
Actions y los publica en `docs/espejo/<id>.xml`, que GitHub Pages sirve con CORS
abierto. El observatorio los lee directo de
`https://robertoroseteg-cloud.github.io/feeds-rebelion/espejo/`.

- **Fuentes:** `espejo.json` (51 sitios, las secciones de Desinformémonos, la
  portada de Rebelión por la API REST y las 8 búsquedas de Google News del panel).
- **Cada cuánto:** cada 2 horas (`.github/workflows/espejo.yml`), y también al
  subir cambios a `espejo.json` o `espejo.py`. Es independiente de *Generar
  feeds*: no toca los XML de los podcasts.
- **Cómo encuentra cada feed:** la última URL que funcionó, las de `feeds`,
  rutas comunes (`/feed/`, `/rss`, `/rss.xml`…) y los `<link rel="alternate">` de
  la portada. Si el sitio pone un reto anti-bots, repite con UA de navegador.
  En WordPress junta hasta 3 páginas (`?paged=N`) para cubrir 7 días.
- **Si una fuente falla** se conserva su XML anterior y la corrida no se marca
  como fallida (para no llenar el correo de avisos). El tablero está en
  `https://robertoroseteg-cloud.github.io/feeds-rebelion/espejo/` y el detalle en
  `docs/espejo/estado.json`.
- **Desinformémonos** está en pausa editorial desde el 17 de octubre de 2026 (su
  portada lo dice: «Archivo histórico»). Su feed y su API dan lo último que
  publicó; el espejo lo conserva por si retoma.
- **Agregar un sitio:** una línea más en `espejo.json` con `id`, `nombre`,
  `sitio` y, si la sabes, la URL del feed en `feeds`. El `id` es el nombre del
  archivo que leerá el observatorio.

---

## Fuentes del Monitor de muertes violentas (Puebla)

El Monitor de Muertes Violentas y Ejecuciones en Puebla (IDHIE) corre una vez al
día como tarea programada de Claude y deja su parte en un artefacto de claude.ai.
Esa corrida no puede leer feeds de otros sitios por sí misma, así que la fábrica
se los junta: `monitor_puebla.py` usa la maquinaria de `espejo.py` con su propio
archivo de fuentes y no toca el espejo del observatorio.

- **Fuentes:** `monitor-puebla.json`. Quince búsquedas de Google News (por tema:
  homicidios, ataques armados, hallazgos, agentes del Estado, custodia,
  feminicidios, linchamientos, personas desaparecidas halladas sin vida; y por
  región: Tehuacán y Sierra Negra, Texmelucan, Tepeaca–Tecamachalco–Serdán,
  Sierra Norte, Sierra Nororiental, Atlixco–Izúcar–Mixteca, zona metropolitana),
  medios locales y regionales, y la Fiscalía y la CDH de Puebla.
- **Salida:** `docs/monitor-puebla/<id>.xml`, el tablero `docs/monitor-puebla/index.html`,
  `estado.json` y **`items.json`**: todas las notas de los últimos 10 días en una
  sola lista, sin duplicados. De los medios solo pasan las notas cuyo título o
  resumen coincide con el patrón `filtro`; las búsquedas ya vienen acotadas.
  `items.json` acumula: una nota que deja de salir en una búsqueda se conserva
  hasta cumplir 10 días.
- **Cada cuánto:** cada 2 horas en el minuto 47 y una pasada extra a las 12:07 UTC
  (6:07 en Puebla), antes de la corrida diaria del monitor (6:41).
  Workflow: `.github/workflows/monitor-puebla.yml`.
- **Límite conocido:** buena parte de la cobertura regional de Puebla vive en
  páginas de Facebook y en radios comunitarias, que la fábrica no puede leer. Lo
  que no llega aquí no es un cero: el monitor lo trata como posible vacío de fuente.
- **Agregar un medio:** una línea más en `monitor-puebla.json` con `id`, `nombre`,
  `sitio`, `grupo` (`medio_local`, `medio_regional`, `medio_independiente`,
  `institucional`) y `region`.

---

## Fuentes del Monitor de la Gira por la Vida (EZLN)

El Monitor de la Gira por la Vida, Capítulo México, sigue la estancia de la delegación
zapatista en la Ciudad de México (del 26 de noviembre de 2026 al 4 de enero de 2027).
Lo lee el **Observatorio de la Gira por la Vida**, un panel HTML hermano del Observatorio
de protesta social: carga `resumen.json` y los archivos de `dias/` desde GitHub Pages y
completa con GDELT en vivo. `monitor_gira.py` usa la maquinaria de `espejo.py` con su
propio archivo de fuentes y no toca el espejo del observatorio ni el monitor de Puebla.

- **Fuentes:** `monitor-gira.json`. Diecinueve búsquedas de Google News (por tema: la gira,
  familias buscadoras, la delegación en la CDMX, marcha y aniversario, gobierno, seguridad,
  comunidades zapatistas en Chiapas, recorridos anunciados; por medio: La Jornada, Grupo
  Animal, Proceso, El Salto; y por idioma: España, inglés, italiano, francés, alemán y
  portugués), GDELT, Enlace Zapatista, medios independientes y de derechos humanos, y
  trece fuentes que ya baja el espejo del observatorio (tipo `espejo`: se leen de
  `docs/espejo/` sin volver a descargarlas).
- **Salida:** `docs/monitor-gira/`:
  - `dias/AAAA-MM-DD.json`: las notas de cada día (hora del centro de México), acumuladas
    desde `inicio` (20 de noviembre). Una nota que deja de salir en las fuentes se queda.
    Un día con muchas notas se parte en `-b`, `-c`… de hasta 150 KB, para que el panel
    los cargue rápido.
  - `items.json`: las notas de las últimas 96 horas, para consultas rápidas.
  - `resumen.json`: conteos por día, eje, grupo de fuente, idioma y estado, y el estado de
    cada fuente.
  - `<id>.xml`, `estado.json` y el tablero `index.html`, como en el espejo.
- **Etiquetas:** cada nota lleva sus ejes (palabra zapatista, familias buscadoras, agenda y
  movilización, respuesta del Estado, seguridad e incidentes, territorio zapatista, debate
  y tensiones, eco internacional) y los estados de la República que menciona. Las del eje
  de seguridad llevan `"alerta": true`: son candidatas para revisión humana, no hechos
  verificados. Los patrones están en `monitor-gira.json`; tras cambiarlos,
  `python monitor_gira.py --reunir --reclasificar` vuelve a etiquetar todos los días.
- **Cada cuánto:** cada 2 horas en el minuto 27. Workflow: `.github/workflows/monitor-gira.yml`.
- **Límite conocido:** buena parte de lo que circula sobre la gira vive en redes sociales,
  canales de mensajería y radios comunitarias, que la fábrica no puede leer.
- **Agregar una fuente:** una línea más en `monitor-gira.json` con `id`, `nombre`, `sitio`
  (o `q` para una búsqueda) y `grupo`.

---

## Puesta en marcha (una sola vez)

1. Crea un repo nuevo en tu cuenta llamado **`feeds-rebelion`** y sube estos archivos.
2. `Settings → Pages → Source: Deploy from a branch`, rama `main`, carpeta `/docs`.
3. `Settings → Actions → General → Workflow permissions`: marca **Read and write permissions**.
4. Ve a la pestaña *Actions*, ejecuta **Generar feeds** a mano (`Run workflow`).
5. Abre `https://robertoroseteg-cloud.github.io/feeds-rebelion/` y revisa la tabla:
   ahí ves cuántas entradas trajo cada feed y por cuál de las tres vías.
6. Cambia el `feeds.txt` de cada repo de podcast según la tabla de abajo.

A partir de ahí el cron corre solo a las **11:00 UTC**, una hora antes que los
crons de los repos de podcast (12:03–12:37 UTC), para que siempre encuentren
contenido fresco. Hay una segunda pasada a las 23:00 UTC.

---

## Qué poner en cada `feeds.txt`

Base: `https://robertoroseteg-cloud.github.io/feeds-rebelion/`

| Repo | Nueva URL en `feeds.txt` |
|---|---|
| rebconlib | `…/rebconlib.xml` |
| rebcultura | `…/rebcultura.xml` |
| rebecosoc | `…/rebecosoc.xml` |
| rebeconomia | `…/rebeconomia.xml` |
| rebfeminismo | `…/rebfeminismo.xml` |
| rebmedioslib | `…/rebmedioslib.xml` |
| reb-otro-mundo-es-posible | `…/rebotromundo.xml` |
| rebAL | `…/rebAL.xml` |
| rebargentina | `…/rebargentina.xml` |
| rebcolombia | `…/rebcolombia.xml` |
| rebcuba **y** reb-cuba | `…/rebcuba.xml` |
| rebecuador **y** reb-ecuador | `…/rebecuador.xml` |
| reb-mexico | `…/rebmexico.xml` |
| rebvenezuela | `…/rebvenezuela.xml` |

`desinfomex`, `desinfointerna` y `desinfo_columnas` no se tocan: sus feeds
funcionan bien y no dependen de PolitePaul.

`desinfoopinion` **tampoco se toca, por ahora**: desinformemonos.org está
detrás de Anubis y no se pudo generar su XML. Ver «Anubis» más abajo.

Los pares `rebcuba`/`reb-cuba` y `rebecuador`/`reb-ecuador` comparten fuente,
igual que antes en PolitePaul. Si te sobra uno, es buen momento para archivarlo.

---

## Probar en local antes de subir

```bash
pip install -r requirements.txt
python3 generar_feeds.py                 # todas las fuentes
python3 generar_feeds.py rebecuador.xml  # solo una
```

Comprobación rápida de qué vía funciona para una categoría, sin el script:

```bash
UA='rebpodcast-feedbot/1.0'
curl -sI -A "$UA" https://rebelion.org/categoria/territorios/america-latina-y-caribe/ecuador/feed/ | head -1
curl -s  -A "$UA" 'https://rebelion.org/wp-json/wp/v2/categories?slug=ecuador' | head -c 300
```

Si el `feed/` devuelve `200` y XML, no necesitas nada más para esa fuente:
puedes poner esa URL directamente en `feeds.txt` y saltarte la fábrica.
Si devuelve `410 Gone` (es lo que veo hoy en `https://rebelion.org/feed/`),
los feeds nativos están desactivados en el sitio y entran las vías 2 y 3.

---

## Notas de mantenimiento

**Anubis (desinformemonos.org) — sin resolver.** El sitio devuelve el reto de
proof-of-work en las tres puertas: el feed, la API REST y el HTML de la
categoría. La hipótesis es que Anubis solo desafía a los agentes que se
anuncian como navegador, y por eso el script se identifica como
`rebpodcast-feedbot/1.0`, *sin* la palabra "Mozilla" — pero **eso no se ha
comprobado con una petición real**. Hasta comprobarlo, `desinfoopinion` queda
fuera de `fuentes.json` y fuera de la migración. Para probarlo:

```
curl -A "rebpodcast-feedbot/1.0" -o /dev/null -w "%{http_code}\n" \
     "https://desinformemonos.org/categoria/opinion/feed/"
```

Si pasa, vuelve a añadir la fuente y su repo. Si tu `generar.py` usa un UA tipo
navegador, cámbialo también ahí (`feedparser.parse(url, agent="…")`).

**Si un feed sale con artículos que no son de la categoría**, añade un
`"selector"` CSS a esa fuente en `fuentes.json` para acotar el raspado:

```json
{ "salida": "rebcuba.xml", "…": "…", "selector": "main article" }
```

**Si un feed sale vacío**, revisa `docs/estado.json`: dice qué vía se intentó.
Lo más probable es que cambiara el HTML del sitio; ajusta el selector.

**PolitePaul**: una vez que los 14 feeds de aquí funcionen, puedes borrar los
feeds congelados de tu cuenta —o cancelar el plan— sin perder nada.

**Cuidado con la cortesía**: son ~14 peticiones dos veces al día a rebelion.org.
Es tráfico despreciable, pero no bajes el cron a cada hora sin necesidad.

---

## Verificado contra el sitio real (2026-09-07)

| Comprobación | Resultado |
|---|---|
| `…/categoria/tema/cultura/feed/` | **HTTP 410**. El feed nativo de WordPress está desactivado en todo rebelion.org: la estrategia 1 nunca va a servir. |
| `/wp-json/wp/v2/categories` | **Abierta**. Es la vía buena para las 14 fuentes. |
| `/wp-json/wp/v2/posts?categories=28` | Devuelve artículos reales y recientes. |
| desinformemonos.org | Anubis bloquea feed, REST y HTML. Sin resolver. |

`id` de categoría en rebelion.org (el script los deduce solo del slug; se anotan
por si algún día hace falta fijarlos a mano):

| slug | id | slug | id |
|---|---|---|---|
| conocimiento-libre | 37 | america-latina-y-caribe | 7 |
| cultura | 316 | argentina | 8 |
| ecologia-social | 3 | colombia | 12 |
| economia | 24 | cuba | 13 |
| feminismos | 29 | ecuador | 28 |
| mentiras-y-medios | 4 | mexico | 25 |
| otro-mundo-es-posible | 5 | venezuela | 18 |

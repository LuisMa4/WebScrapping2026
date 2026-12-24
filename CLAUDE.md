# SIVML — Sistema Inteligente de Vigilancia del Mercado Laboral

Scraper de portales de empleo peruanos para Alpamayo Consulting. Recolecta avisos
por keywords y ciudades, los guarda en SQLite, los deduplica y exporta Excel para
estudios de mercado de programas de maestría. Todo el código vive en `sivml/`.

## Comandos (correr desde `sivml/`)

- Tests: `python -m pytest -q --deselect tests/test_google_drive.py`
  (en esta PC no está instalado `googleapiclient`; esos tests fallan por entorno).
- Dashboard: `streamlit run dashboard/app.py` (o `SIVML.exe`, launcher PyInstaller).
- Corrida semanal real (4 plantillas + Drive): `python weekly_run.py`.
  La dispara la Tarea Programada de Windows (`scripts/install_weekly_task.py`).
  **No correrla en pruebas**: sube los Excel al Drive del cliente.
- CLI: `python main.py ...` (`cli/commands.py`).

## Arquitectura

- `scraping.py` — orquestador (`run_scraping`). Vive fuera de `cli/` a propósito:
  Streamlit cachea módulos y ejecutaría bytecode viejo. Un hilo/navegador por portal
  (portales en paralelo). `_scrape_keywords` es el loop único compartido por las
  estrategias de contexto; `_backfill_details` es la fase final de detalles.
- `scrapers/` — un módulo por portal + `base.py` (Playwright, `_goto_with_retry`,
  detección de páginas de bloqueo → `PortalBlocked`), `portal_info.py` (estado y
  `ACTIVE_PORTALS`/`INACTIVE_PORTALS`; los inactivos se saltan solos),
  `network_guard.py` (cortes de internet).
- `database/` — SQLAlchemy/SQLite (`sivml.db`). `session.py` hace migraciones
  livianas (agrega columnas faltantes). `repository.py` concentra el acceso a datos.
- `processing/` — normalizer, deduplicator, `consolidation.py` (registro de avisos
  únicos entre corridas `job_postings` + comparador), `relevance.py`, `requirements.py`.
- `exports/` — `excel_exporter.py` (Excel por estudio) y `consolidated_exporter.py`
  (Consolidado por maestría).
- `weekly_run.py` — automatización: lock de archivo, catch-up, una corrida por plantilla.
- `config/` — `settings.py` (dataclasses), `comparator_terms.yaml`, alias de ciudades/empresas.

## Estado de portales (dic 2026)

| Portal | Estado |
|---|---|
| computrabajo | Operacional, el que más aporta |
| bumeran | Operacional. URL de ciudad: `/en-{city}/empleos-busqueda-{slug}.html`; el botón "siguiente" es un ícono (se detecta por `aria-label`) |
| linkedin | Parcial: mucho volumen y ruido; agota el presupuesto por keyword en las primeras ciudades |
| talentoperu | Operacional (sector público). Recorre el departamento una vez y filtra keywords localmente; exento del presupuesto por keyword |
| indeed | **Inactivo**: Cloudflare "Security Check" a todo navegador automatizado. **No intentar evadir la protección anti-bot.** |
| laborum, jooble | Inactivos (React sin HTML / requiere API key) |

## Estudio actual: dos maestrías nuevas (pedido del cliente, dic 2026)

Fuente: `MejorasWebScrapping.docx` (no versionado). Solo dos maestrías:
**Derecho Registral y Notarial** y **Proyectos de la Construcción**, cada una con
plantilla Especializada y General (4 plantillas; ciudades Lima, Tacna, Arequipa,
Moquegua, Cusco). Objetivo: estimar demanda (flujo semanal de avisos nuevos únicos
y flujo anualizado), priorizando avisos que **exigen maestría**.

### Reglas de tiempo
- Tope fijo de **30 min por plantilla** (decisión del usuario; no escalar con el
  número de keywords). Constantes en `weekly_run.py`.
- Presupuesto por keyword y por portal = (30 − 3 cierre − 6 detalles) min / n_keywords,
  máximo 180 s. Reserva por ciudad restante = 10 % del presupuesto. Ciudades sin
  tiempo → log `skipped`; búsqueda cortada → `timeout`.
- Fase de detalles (6 min): abre solo avisos que pasan el comparador por título y
  no tienen descripción (hace falta para leer el requisito de maestría).

### Cortes de internet (`scrapers/network_guard.py`)
Ante un error de red se prueba conectividad; sin conexión se pausa y reintenta la
misma página. Si no vuelve en 10 min, se detiene el estudio (`network_error`) y las
plantillas siguientes quedan "sin conexión". El tiempo en pausa no consume el tope
de 30 min ni el presupuesto por keyword (`_PauseAwareTimer`).
`tests/conftest.py` simula que siempre hay conexión.

### Comparador final (`processing/relevance.py`)
Decide si un aviso entra al Excel. Se ejecuta en la **consolidación**, en orden de
llegada, y re-evalúa todo el histórico; no corre como cola durante el scraping.
- Usa las keywords de **todas** las plantillas del programa, sin tildes, con
  stemming liviano (plural y género).
- Keywords que son **cargos** (abogado, residente de obra, arquitecto) cuentan solo
  en el título; las **temáticas** también en la descripción.
- `config/comparator_terms.yaml`: vocabulario del área (solo título, nivel General)
  y exclusiones. Un título con término excluido bloquea las coincidencias generales
  y las que están solo en la descripción.
- Cuidado con nombres de lugar ("Puente Piedra") y siglas ("APP" = Asociación
  Público-Privada) al agregar términos.

### Requisitos de maestría (`processing/requirements.py`)
Columnas: Requisitos, Exige maestría, Maestría requerida en. Estados:
Obligatoria · Obligatoria (estudios) · Alternativa (o diplomado/especialización) ·
Deseable · No · No determinado (sin texto). Se ignoran las menciones que son
beneficios ("financiamos tu maestría"). En Computrabajo, el campo
"Educación mínima: Maestría" cuenta como Obligatoria.

### Consolidado por maestría (`Consolidado_<maestria>.xlsx`)
Hojas: Resumen, Base acumulada (solo las que ingresan), Exigen maestría,
Flujo semanal, Descartados (con motivo), Duplicados. Base de 17 campos del cliente
+ Requisitos, Exige maestría, Maestría requerida en, Keywords coincidentes, Nivel.

### Resultados de la prueba local (2026-12-22, corrida 2)
Plantillas: 20.6 / 9.4 / 22.0 / 9.9 min. Ingresan 136 avisos (Registral) y 215
(Construcción). Pocos exigen maestría de verdad (≈2–3 %), sobre todo docencia de
posgrado y sector público. Los Excel de la corrida 1 están en
`sivml/output/prueba_2026-12-22_corrida1/`.

## Convenciones

- Cambios sin "disturbios": la lógica nueva se activa con `search_type` en la
  plantilla; los estudios legacy deben comportarse igual que antes.
- La base real está en la otra PC, donde corre la tarea semanal; la `sivml.db` local
  es de pruebas. `scripts/replace_templates_new_masters.py` se ejecuta allá.
- Textos para el usuario en español; mensajes de commit en inglés.

## Pendientes

- 2–3 capturas por semana (hoy la tarea semanal corre los lunes, con catch-up cada 6 h).
- LinkedIn: deja ciudades sin buscar por agotar el presupuesto por keyword.
- Ubicaciones sin normalizar (aceptado como menor por el usuario).
- Ideas de arquitectura sin implementar en `mejoras.md` (WAL, límite de navegadores,
  fijar versiones, etc.).

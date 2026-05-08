# Jukai ERP — WMS Smoke Test

Valida los endpoints P0 de la API JSON:API de Jukai para evaluar la viabilidad de integración WMS.

## Inicio rápido

```bash
# 1. Crear entorno virtual e instalar dependencias
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt

# 2. Configurar credenciales
cp .env.example .env
# Editar .env con tu editor preferido

# 3. Correr el smoke test
python smoke.py

# 4. Guardar salida en archivo
python smoke.py 2>&1 | tee out/smoke_$(date +%Y%m%d_%H%M%S).txt
```

O con `make`:

```bash
make install
make smoke ENV=.env
```

---

## Modos de uso

### Default — smoke test P0

Valida todos los endpoints críticos e imprime un veredicto GO / GO CON CONDICIONES / NO-GO.

```bash
python smoke.py
python smoke.py --env-file .env.prod
```

### `--inspect` — dump JSON completo

Descarga el JSON completo de un producto y un movimiento y los guarda en `out/`.
Útil para explorar el contrato de la API antes de escribir código de integración.

```bash
# Auto-selecciona el primer producto y movimiento disponibles
python smoke.py --inspect

# Fijar recursos específicos
python smoke.py --inspect --product-id <uuid> --movement-id <id>

# Contra producción
python smoke.py --env-file .env.prod --inspect
```

Archivos generados: `out/product_detail.json`, `out/movement_detail.json`

### `--wms-report` — descarga de evidencia completa

Descarga todos los recursos WMS relevantes, prueba filtros de sync incremental y escribe 17 archivos JSON en `out/`.
Útil para tener un snapshot completo de la API para discusiones de arquitectura o con el proveedor.

```bash
python smoke.py --wms-report
python smoke.py --env-file .env.prod --wms-report
```

Archivos generados en `out/`:

| Archivo | Contenido |
|---|---|
| `movement_types.json` | Todos los tipos de movimiento con sus UUIDs |
| `products_list.json` | Productos + base-products incluidos (name/code) |
| `base_products_included.json` | Objetos base-product del `?include=base_product` |
| `products_enriched.json` | Lista plana con name/code resueltos |
| `product_detail.json` | Detalle completo de un producto |
| `warehouses.json` | Todos los almacenes |
| `sections.json` | Secciones del primer almacén |
| `racks.json` | Racks de la primera sección |
| `slots.json` | Slots del primer rack |
| `movements_list.json` | Primera página de movimientos |
| `movement_detail.json` | Detalle completo de un movimiento |
| `movement_details_filtered.json` | Líneas de detalle de un movimiento |
| `assets_all_counts.json` | Paginación completa de activos + conteo de leasing |
| `asset_types.json` | Catálogo de tipos de activo |
| `sync_incremental_evidence.json` | Resultados de las pruebas de filtros para sync |
| `reception_evidence.json` | Conteos de proveedores / notas de entrega / movimientos COM |
| `wms_integration_summary.json` | Guía de integración completa + todos los hallazgos |

### `--compare` — comparar entornos

Compara un conjunto de flags de datos entre dos entornos y guarda el diff en `out/`.

```bash
python smoke.py --env-file .env --compare .env.prod
```

Archivo generado: `out/<timestamp>_real_data_compare.json`

---

## Variables de entorno

| Variable | Descripción | Default |
|---|---|---|
| `JUKAI_BASE_URL` | URL base del ERP (sin trailing slash) | `https://dev.jukai.io` |
| `JUKAI_API_PREFIX` | Prefijo de versión del API | `/v1` |
| `JUKAI_USERNAME` | Email o usuario de acceso | — |
| `JUKAI_PASSWORD` | Contraseña | — |
| `JUKAI_PAGE_LIMIT` | Registros por página (`page[limit]`) | `50` |
| `JUKAI_MAX_PAGES` | Máximo de páginas por recurso (límite de seguridad) | `10` |
| `JUKAI_WAREHOUSE_ID` | Fijar un UUID de warehouse específico | auto-detectado |

Para manejar múltiples entornos, crea archivos separados:

```bash
cp .env.example .env           # sandbox
cp .env.example .env.prod      # producción
```

---

## Notas de protocolo

Detalles no obvios que afectan cada request:

- **Header de autorización**: `JWT <token>` — no `Bearer`. Usar `Bearer` devuelve 401.
- **Content-Type / Accept**: debe ser `application/vnd.api+json` en cada request.
- **Paginación**: solo funcionan `page[limit]` + `page[offset]`. `page[number]` ignora el límite; `per_page` devuelve 400.
- **Rutas anidadas**: `/warehouse/{id}/sections/` devuelve 404. Usar `filter[warehouse]=<uuid>` en el endpoint plano.
- **Nombres de producto**: `GET /products/product/?include=base_product` — el array `included` contiene el base-product con `name` y `code`. El endpoint directo `/products/base-product/{id}/` devuelve 404.
- **Slot meta**: `product.relationships.slots[].meta` puede ser una **lista** (no siempre un dict). Siempre manejar ambos casos.
- **Filtrar por tipo de movimiento**: `filter[movement_type]=<uuid>` funciona. `filter[movement_type__code]=<code>` devuelve 400.
- **Sync — productos**: `filter[modified_at__gte]=<ISO8601>` funciona.
- **Sync — movimientos**: `filter[date__gte]=<ISO8601>` o `filter[created_at__gte]=<ISO8601>` funcionan.

---

## Qué valida

| Dominio | Endpoints probados |
|---|---|
| **Auth** | `POST /auth/login/` → token JWT |
| **Ubicaciones** | `/companies/warehouse/` → section → rack → slot (cadena de filtros) |
| **Productos** | `/products/product/?include=base_product` + stock por slot |
| **Movimientos** | `/inventories/movement-type/` + `/inventory-movement/` + `/inventory-movement-detail/` |
| **Recepción** | `/purchases/delivery-note/` + `/suppliers/supplier/` |
| **Activos** | `/assets/asset/` (paginación completa) + `/assets/asset-type/` |
| **Unidades** | `/units/unit/` |

---

## Troubleshooting

**401 `no_active_account`**
Las credenciales en tu `.env` son incorrectas o la cuenta está inactiva.
Revisa `JUKAI_USERNAME` y `JUKAI_PASSWORD`. Si la contraseña tiene caracteres especiales, ponla entre comillas: `JUKAI_PASSWORD="p@ss#word"`.

**401 en endpoints de datos después de login exitoso**
El login funcionó pero la extracción del token falló (el formato del body cambió).
Corre `--inspect` y revisa las keys del response de login que imprime el script.

**415 Unsupported Media Type**
El servidor rechazó el Content-Type. Este script siempre envía `application/vnd.api+json` — si ves 415, el problema es del lado del servidor. Reportar al proveedor.

**404 en `/products/base-product/{id}/`**
Este endpoint no es accesible directamente. Usar `?include=base_product` en el listado de productos. El script ya lo hace automáticamente.

**Timeouts**
Reduce `JUKAI_MAX_PAGES` o `JUKAI_PAGE_LIMIT` en tu `.env` si los requests se cortan en datasets grandes.
El timeout por defecto es 20 segundos por página.

**`product.name` muestra UUID**
El request `include=base_product` falló (red o permisos). El script imprime un warning y usa el UUID como fallback. Verifica que el token tenga permiso de lectura en base-products.

**El directorio `out/` no existe**
Se crea automáticamente al primer write. Si ves un error de permisos, revisa el dueño del directorio.

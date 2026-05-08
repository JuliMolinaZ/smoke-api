#!/usr/bin/env python3
"""
Jukai ERP — WMS Smoke Test

Validates P0 endpoints of the Jukai JSON:API for WMS integration.

API protocol:
  Content-Type / Accept : application/vnd.api+json
  Authorization         : JWT <token>   (not Bearer)
  Pagination            : page[limit] + page[offset]
  Filters               : filter[field]=value  (Django ORM style)

Usage:
  python smoke.py                            # P0 smoke test
  python smoke.py --env-file .env.prod       # use a specific env
  python smoke.py --inspect                  # dump 1 product + movement
  python smoke.py --wms-report               # full evidence download
  python smoke.py --compare .env.prod        # diff two environments
"""

import argparse
import json
import os
import sys
import time
from dataclasses import dataclass
from datetime import datetime
from typing import Any

import requests
from dotenv import load_dotenv


# ──────────────────────────────────────────────────────────────
# Config
# ──────────────────────────────────────────────────────────────

@dataclass
class Config:
    base_url: str = "https://dev.jukai.io"
    prefix: str = "/v1"
    username: str = ""
    password: str = ""
    page_limit: int = 50
    max_pages: int = 10
    warehouse_id: str = ""

    @property
    def api(self) -> str:
        return self.base_url.rstrip("/") + self.prefix.rstrip("/")


cfg = Config()
DEFAULT_ENV = os.path.join(os.path.dirname(__file__), ".env")
OUT_DIR = os.path.join(os.path.dirname(__file__), "out")
JSONAPI_CT = "application/vnd.api+json"


def load_config(env_path: str) -> None:
    """Load .env file and update global config. Safe to call multiple times."""
    load_dotenv(dotenv_path=env_path, override=True)
    cfg.base_url     = os.getenv("JUKAI_BASE_URL", "https://dev.jukai.io").rstrip("/")
    cfg.prefix       = os.getenv("JUKAI_API_PREFIX", "/v1").rstrip("/")
    cfg.username     = os.getenv("JUKAI_USERNAME", "")
    cfg.password     = os.getenv("JUKAI_PASSWORD", "")
    cfg.page_limit   = int(os.getenv("JUKAI_PAGE_LIMIT", "50"))
    cfg.max_pages    = int(os.getenv("JUKAI_MAX_PAGES", "10"))
    cfg.warehouse_id = os.getenv("JUKAI_WAREHOUSE_ID", "").strip()


load_config(DEFAULT_ENV)


# ──────────────────────────────────────────────────────────────
# Output
# ──────────────────────────────────────────────────────────────

def save_json(filename: str, data: Any) -> str:
    os.makedirs(OUT_DIR, exist_ok=True)
    path = os.path.join(OUT_DIR, filename)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    return path


def _ts() -> str:
    return datetime.now().strftime("%H:%M:%S")

def banner(title: str) -> None:
    print(f"\n{'─'*60}\n  {title}\n{'─'*60}")

def ok(msg: str)   -> None: print(f"  [{_ts()}] ✅  {msg}")
def warn(msg: str) -> None: print(f"  [{_ts()}] ⚠️   {msg}")
def err(msg: str)  -> None: print(f"  [{_ts()}] ❌  {msg}")
def info(msg: str) -> None: print(f"  [{_ts()}]     {msg}")


# ──────────────────────────────────────────────────────────────
# HTTP client
# ──────────────────────────────────────────────────────────────

# Shared session; Authorization header is set after login.
_session = requests.Session()
_session.headers.update({"Content-Type": JSONAPI_CT, "Accept": JSONAPI_CT})


def _set_token(token: str) -> None:
    _session.headers["Authorization"] = f"JWT {token}"


def get_list(
    path: str,
    filters: dict | None = None,
    extra_params: dict | None = None,
    max_pages: int | None = None,
) -> tuple[list, int | None, int]:
    """
    Paginate a JSON:API list with page[limit] + page[offset].
    Returns (items, total_from_meta, first_http_status).
    """
    pages = max_pages if max_pages is not None else cfg.max_pages
    url   = cfg.api + path
    items: list = []
    offset = 0
    total: int | None = None
    first_status = 0

    for page in range(1, pages + 1):
        params: dict[str, Any] = {
            "page[limit]":  cfg.page_limit,
            "page[offset]": offset,
        }
        if filters:
            params.update(filters)
        if extra_params:
            params.update(extra_params)

        try:
            r = _session.get(url, params=params, timeout=20)
        except requests.RequestException as e:
            err(f"Request error at {path}: {e}")
            return items, total, 0

        if page == 1:
            first_status = r.status_code
        if r.status_code != 200:
            return items, total, r.status_code

        try:
            body = r.json()
        except ValueError:
            warn(f"Non-JSON response from {path}")
            return items, total, r.status_code

        data = body.get("data", [])
        if not isinstance(data, list):
            data = [data] if data else []
        items.extend(data)

        count_meta = _safe_get(body, "meta", "pagination", "count")
        if count_meta is not None:
            total = int(count_meta)

        if len(data) < cfg.page_limit:
            break
        if total is not None and len(items) >= total:
            break
        offset += cfg.page_limit

    return items, total, first_status


def get_one(path: str) -> tuple[dict | None, int]:
    """GET a single resource by path."""
    try:
        r = _session.get(cfg.api + path, timeout=15)
        return r.json(), r.status_code
    except requests.RequestException as e:
        err(f"Request error: {e}")
        return None, 0
    except ValueError:
        return None, r.status_code


# ──────────────────────────────────────────────────────────────
# Auth
# ──────────────────────────────────────────────────────────────

def _mask(token: str) -> str:
    if not token or len(token) < 12:
        return "***"
    return f"{token[:6]}...{token[-4:]}"


def login() -> tuple[str, str]:
    """
    Attempt login with JSON:API payload, then flat fallbacks.
    Sets the shared session Authorization header on success.
    Returns (access_token, refresh_token).
    """
    url = cfg.api + "/auth/login/"
    payloads = [
        {"data": {"type": "login", "attributes": {
            "username": cfg.username, "password": cfg.password}}},
        {"username": cfg.username, "password": cfg.password},
        {"email": cfg.username, "password": cfg.password},
    ]

    last_status = 0
    last_body: dict = {}

    for i, payload in enumerate(payloads, 1):
        safe = json.dumps(payload).replace(cfg.password, "***")
        info(f"Login attempt {i}/3 — {safe[:120]}")
        try:
            r = _session.post(url, json=payload, timeout=15)
        except requests.RequestException as e:
            err(f"Connection failed: {e}")
            sys.exit(1)

        last_status = r.status_code
        try:
            last_body = r.json()
        except ValueError:
            last_body = {"raw": r.text[:300]}

        if r.status_code == 200:
            access = (
                _safe_get(last_body, "data", "access")
                or _safe_get(last_body, "data", "attributes", "access")
                or last_body.get("access")
            )
            refresh = (
                _safe_get(last_body, "data", "refresh")
                or _safe_get(last_body, "data", "attributes", "refresh")
                or last_body.get("refresh", "")
            )
            if access:
                ok(f"Login OK — access={_mask(str(access))}  refresh={_mask(str(refresh))}")
                _set_token(str(access))
                return str(access), str(refresh)
            warn(f"HTTP 200 but no token in response. Keys: {list(last_body.keys())}")

        if r.status_code == 415:
            err("HTTP 415 — Content-Type is already vnd.api+json; check server configuration")
            break

        info(f"  → HTTP {last_status}: {_extract_errors(last_body)}")

    err(f"Login failed. Last status: {last_status}")
    err(_extract_errors(last_body))
    sys.exit(1)


# ──────────────────────────────────────────────────────────────
# Data helpers
# ──────────────────────────────────────────────────────────────

def _safe_get(d: Any, *keys: str, default: Any = None) -> Any:
    for k in keys:
        if not isinstance(d, dict):
            return default
        d = d.get(k)
        if d is None:
            return default
    return d


def _extract_errors(body: dict) -> str:
    errors = body.get("errors", [])
    if errors:
        parts = []
        for e in errors[:3]:
            detail = e.get("detail") or e.get("title") or str(e)
            src = e.get("source", {})
            ptr = src.get("pointer") or src.get("parameter") or ""
            parts.append(f"{ptr}: {detail}" if ptr else detail)
        return " | ".join(parts)
    return body.get("detail", str(body))[:200]


def _item_line(item: dict, extra: list[str] | None = None) -> str:
    iid   = item.get("id", "?")
    itype = item.get("type", "?")
    attrs = item.get("attributes", {})
    parts = [f"id={iid}"]
    for key in ("code", "name", "username", "email"):
        v = attrs.get(key)
        if v:
            parts.append(f"{key}={str(v)[:40]}")
    if extra:
        for key in extra:
            v = attrs.get(key)
            if v is not None:
                parts.append(f"{key}={v}")
    return f"  • [{itype}] " + "  ".join(parts)


def _print_items(items: list, n: int = 5, extra: list[str] | None = None) -> None:
    for it in items[:n]:
        print(_item_line(it, extra))
    if len(items) > n:
        print(f"    … (+{len(items) - n} more)")


# ──────────────────────────────────────────────────────────────
# Product name resolution
# ──────────────────────────────────────────────────────────────

def _fetch_bp_map() -> dict[str, dict]:
    """
    GET /products/product/?include=base_product to resolve name/code.

    /products/base-product/{id}/ returns 404 in all known environments —
    include= is the only supported way to read base-product attributes.
    """
    try:
        r = _session.get(
            cfg.api + "/products/product/",
            params={"page[limit]": cfg.page_limit, "include": "base_product"},
            timeout=20,
        )
        if r.status_code == 200:
            return {
                inc["id"]: inc.get("attributes", {})
                for inc in r.json().get("included", [])
                if inc.get("type") == "base-product"
            }
    except requests.RequestException:
        pass
    warn("include=base_product failed — product names will show as UUIDs")
    return {}


def _resolve_name_code(item: dict, bp_map: dict[str, dict]) -> tuple[str, str]:
    attrs  = item.get("attributes", {})
    bp_rel = (item.get("relationships", {}).get("base_product", {}).get("data") or {})
    bp     = bp_map.get(bp_rel.get("id", ""), {})
    name   = bp.get("name") or attrs.get("name") or bp_rel.get("id", "?")
    code   = bp.get("code") or attrs.get("sku") or attrs.get("code") or (bp_rel.get("id", "?")[:8] + "…")
    return str(name), str(code)


def _slot_meta(s: dict) -> dict:
    """Normalize slots[].meta which can be a dict or a list-of-dicts."""
    raw = s.get("meta")
    if isinstance(raw, list):
        return raw[0] if raw and isinstance(raw[0], dict) else {}
    return raw if isinstance(raw, dict) else {}


# ──────────────────────────────────────────────────────────────
# P0 smoke tests
# ──────────────────────────────────────────────────────────────

def _empty_result(endpoint: str) -> dict[str, Any]:
    return {"endpoint": endpoint, "status": None, "count": 0, "ok": False}


def test_warehouse() -> dict:
    banner("[ P0-1 ] Warehouses")
    result = {**_empty_result("/companies/warehouse/"), "ids": []}
    items, count, status = get_list("/companies/warehouse/")
    result["status"] = status
    if status != 200:
        err(f"HTTP {status}")
        return result
    total = count or len(items)
    result.update(count=total, ids=[i.get("id") for i in items if i.get("id")], ok=bool(items))
    ok(f"HTTP 200 — {total} warehouse(s)")
    _print_items(items, extra=["is_active", "is_default", "time_zone"])
    return result


def test_sections(warehouse_id: str) -> dict:
    banner(f"[ P0-2 ] Sections — filter[warehouse]={warehouse_id[:8]}…")
    result = {**_empty_result("/companies/section/"), "ids": []}
    items, count, status = get_list("/companies/section/", filters={"filter[warehouse]": warehouse_id})
    result["status"] = status
    if status != 200:
        err(f"HTTP {status}")
        return result
    total = count or len(items)
    result.update(count=total, ids=[i.get("id") for i in items if i.get("id")], ok=True)
    ok(f"HTTP 200 — {total} section(s)")
    _print_items(items, extra=["is_active", "is_default"])
    return result


def test_racks(section_id: str) -> dict:
    banner(f"[ P0-3 ] Racks — filter[section]={section_id[:8]}…")
    result = {**_empty_result("/companies/rack/"), "ids": []}
    items, count, status = get_list("/companies/rack/", filters={"filter[section]": section_id})
    result["status"] = status
    if status != 200:
        err(f"HTTP {status}")
        return result
    total = count or len(items)
    result.update(count=total, ids=[i.get("id") for i in items if i.get("id")], ok=True)
    ok(f"HTTP 200 — {total} rack(s)")
    _print_items(items, extra=["is_active", "is_default"])
    return result


def test_slots(rack_id: str) -> dict:
    banner(f"[ P0-4 ] Slots — filter[rack]={rack_id[:8]}…")
    result = {**_empty_result("/companies/slot/"), "ids": []}
    items, count, status = get_list("/companies/slot/", filters={"filter[rack]": rack_id})
    result["status"] = status
    if status != 200:
        err(f"HTTP {status}")
        return result
    total = count or len(items)
    result.update(count=total, ids=[i.get("id") for i in items if i.get("id")], ok=True)
    ok(f"HTTP 200 — {total} slot(s)")
    _print_items(items, extra=["row", "column", "is_active", "is_default", "is_voidable"])
    return result


def test_products() -> dict:
    banner("[ P0-5 ] Products")
    result = {
        **_empty_result("/products/product/"),
        "has_stock_field": False,
        "has_slot_meta": False,
    }
    bp_map = _fetch_bp_map()
    items, count, status = get_list("/products/product/")
    result["status"] = status
    if status != 200:
        err(f"HTTP {status}")
        return result
    total = count or len(items)
    result.update(count=total, ok=True)
    ok(f"HTTP 200 — {total} product(s)")

    for item in items[:5]:
        attrs = item.get("attributes", {})
        rels  = item.get("relationships", {})
        name, code = _resolve_name_code(item, bp_map)
        stock = attrs.get("stock")
        cons  = attrs.get("consolidated_stock")
        if stock is not None:
            result["has_stock_field"] = True

        line = f"  • [{item.get('type', 'product')}] id={item.get('id', '?')}  code={code}  name={name[:35]}"
        if stock is not None:
            line += f"  stock={stock}"
        if cons is not None:
            line += f"  consol={cons}"
        print(line)

        slots_data = rels.get("slots", {}).get("data", [])
        if isinstance(slots_data, list) and slots_data:
            info(f"    slots ({len(slots_data)} locations):")
            for s in slots_data[:3]:
                m = _slot_meta(s)
                s_stock = m.get("stock")
                s_min   = m.get("min")
                s_max   = m.get("max")
                s_rp    = m.get("reorder_point")
                if any(v is not None for v in (s_stock, s_min, s_max, s_rp)):
                    result["has_slot_meta"] = True
                info(f"      slot={s.get('id','?')[:8]}…  stock={s_stock}  min={s_min}  max={s_max}  rp={s_rp}")
        else:
            warn("    No linked slots — per-bin stock unavailable for this product")
    return result


def test_movement_types() -> dict:
    banner("[ P0-6 ] Movement types")
    result: dict[str, Any] = {**_empty_result("/inventories/movement-type/"), "types": {}}
    items, count, status = get_list("/inventories/movement-type/")
    result["status"] = status
    if status != 200:
        err(f"HTTP {status}")
        return result
    total = count or len(items)
    result.update(count=total, ok=total > 0)
    ok(f"HTTP 200 — {total} type(s)")
    for item in items:
        attrs = item.get("attributes", {})
        code  = attrs.get("code", "?")
        result["types"][code] = item.get("id", "?")
        print(f"  • [{code}] {attrs.get('name', '?'):<30} dir={attrs.get('movement_type', '?')}  sys={attrs.get('sys')}  id={item.get('id')}")
    return result


def test_inventory_movements() -> dict:
    banner("[ P0-7 ] Inventory movements")
    result = _empty_result("/inventories/inventory-movement/")
    items, count, status = get_list("/inventories/inventory-movement/")
    result["status"] = status
    if status != 200:
        err(f"HTTP {status}")
        return result
    total = count or len(items)
    result.update(count=total, ok=True)
    ok(f"HTTP 200 — {total} movement(s)")
    _print_items(items, extra=["date", "fiscal_year", "sys", "movement_rank"])
    if items:
        first_id = items[0].get("id")
        info(f"ID type: {'integer' if str(first_id or '').isdigit() else 'UUID'} (e.g. {first_id})")
    return result


def test_movement_details(movement_id: str | None = None) -> dict:
    banner("[ P0-8 ] Movement details")
    result = _empty_result("/inventories/inventory-movement-detail/")
    filters = {"filter[inventory_movement]": movement_id} if movement_id else None
    items, count, status = get_list("/inventories/inventory-movement-detail/", filters=filters)
    result["status"] = status
    if status != 200:
        err(f"HTTP {status}")
        return result
    total = count or len(items)
    result.update(count=total, ok=True)
    suffix = f" (filter: movement={movement_id})" if movement_id else ""
    ok(f"HTTP 200 — {total} detail(s){suffix}")
    _print_items(items, extra=["quantity", "base_qty", "post_stock", "price_exit_fifo"])
    return result


def test_delivery_notes() -> dict:
    banner("[ P0-9 ] Delivery notes")
    result = _empty_result("/purchases/delivery-note/")
    items, count, status = get_list("/purchases/delivery-note/")
    result["status"] = status
    if status != 200:
        err(f"HTTP {status}")
        return result
    total = count or len(items)
    result.update(count=total, ok=True)
    if total == 0:
        warn("0 delivery notes — endpoint OK but no purchase data")
    else:
        ok(f"HTTP 200 — {total} note(s)")
        _print_items(items, extra=["date", "folio"])
    return result


def test_units() -> dict:
    banner("[ P0-10 ] Units of measure")
    result = _empty_result("/units/unit/")
    items, count, status = get_list("/units/unit/")
    result["status"] = status
    if status != 200:
        err(f"HTTP {status}")
        return result
    total = count or len(items)
    result.update(count=total, ok=total > 0)
    ok(f"HTTP 200 — {total} unit(s)")
    for item in items:
        attrs = item.get("attributes", {})
        print(f"  • code={attrs.get('code', '?'):<6} name={attrs.get('name', '?'):<20} abbrev={attrs.get('abbreviated', '?')}")
    return result


def test_suppliers() -> dict:
    banner("[ P0-11 ] Suppliers")
    result = _empty_result("/suppliers/supplier/")
    items, count, status = get_list("/suppliers/supplier/")
    result["status"] = status
    if status != 200:
        err(f"HTTP {status}")
        return result
    total = count or len(items)
    result.update(count=total, ok=True)
    if total == 0:
        warn("0 suppliers — endpoint OK but no supplier data")
    else:
        ok(f"HTTP 200 — {total} supplier(s)")
        _print_items(items, extra=["tax_id", "is_active"])
    return result


# ──────────────────────────────────────────────────────────────
# Inspect mode
# ──────────────────────────────────────────────────────────────

def inspect_product(product_id: str | None = None) -> str | None:
    banner("[ INSPECT ] Product — full JSON dump")
    if not product_id:
        items, _, status = get_list("/products/product/", max_pages=1)
        if status != 200 or not items:
            err(f"Cannot fetch product list (HTTP {status})")
            return None
        product_id = items[0].get("id")
        info(f"Auto-selected product_id: {product_id}")

    body, status = get_one(f"/products/product/{product_id}/")
    if status != 200 or body is None:
        err(f"GET /products/product/{product_id}/ → HTTP {status}")
        return None

    path = save_json("product_detail.json", body)
    ok(f"Saved: {path}")
    item = body.get("data", {})
    info(f"type : {item.get('type')}")
    info(f"id   : {item.get('id')}")
    info(f"attrs: {sorted(item.get('attributes', {}).keys())}")
    info(f"rels : {sorted(item.get('relationships', {}).keys())}")
    info(f"slots: {len(item.get('relationships', {}).get('slots', {}).get('data', []))} locations")
    return product_id


def inspect_movement(movement_id: str | None = None) -> str | None:
    banner("[ INSPECT ] Movement — full JSON dump")
    if not movement_id:
        items, _, status = get_list("/inventories/inventory-movement/", max_pages=1)
        if status != 200 or not items:
            err(f"Cannot fetch movement list (HTTP {status})")
            return None
        movement_id = str(items[0].get("id", ""))
        info(f"Auto-selected movement_id: {movement_id}")

    body, status = get_one(f"/inventories/inventory-movement/{movement_id}/")
    if status != 200 or body is None:
        err(f"GET /inventories/inventory-movement/{movement_id}/ → HTTP {status}")
        return None

    path = save_json("movement_detail.json", body)
    ok(f"Saved: {path}")
    item = body.get("data", {})
    info(f"type : {item.get('type')}")
    info(f"id   : {item.get('id')}")
    info(f"attrs: {sorted(item.get('attributes', {}).keys())}")
    info(f"rels : {sorted(item.get('relationships', {}).keys())}")
    return movement_id


# ──────────────────────────────────────────────────────────────
# WMS report mode
# ──────────────────────────────────────────────────────────────

def _paginate_all(path: str) -> tuple[list, int | None]:
    """Download every page of a resource. Returns (items, total_from_meta)."""
    all_items: list = []
    offset = 0
    total: int | None = None
    while True:
        try:
            r = _session.get(
                cfg.api + path,
                params={"page[limit]": cfg.page_limit, "page[offset]": offset},
                timeout=20,
            )
        except requests.RequestException as e:
            warn(f"Paginate error at {path}: {e}")
            break
        if r.status_code != 200:
            break
        body = r.json()
        batch = body.get("data", [])
        if not isinstance(batch, list):
            batch = [batch] if batch else []
        all_items.extend(batch)
        if total is None:
            count_meta = _safe_get(body, "meta", "pagination", "count")
            if count_meta is not None:
                total = int(count_meta)
        if not batch or len(batch) < cfg.page_limit:
            break
        if total is not None and len(all_items) >= total:
            break
        offset += cfg.page_limit
    return all_items, total


def run_wms_report() -> None:
    """Download full WMS evidence set and write to out/."""
    banner("══════════  WMS REPORT  ══════════")

    summary: dict[str, Any] = {
        "generated_at": datetime.now().isoformat(),
        "api": cfg.api,
        "resources": {},
        "flags": {},
    }

    # ── 1. Movement types ─────────────────────────────────────
    info("[1/10] movement-types …")
    mt_items, mt_count, mt_status = get_list("/inventories/movement-type/", max_pages=1)
    mt_map = {i.get("attributes", {}).get("code"): i.get("id") for i in mt_items}
    save_json("movement_types.json", {"meta": {"count": mt_count}, "data": mt_items})
    ok(f"movement-types → {mt_status}, {len(mt_items)} types")
    summary["resources"]["movement_types"] = {
        "endpoint": "/inventories/movement-type/",
        "http_status": mt_status,
        "count": len(mt_items),
        "uuid_by_code": mt_map,
    }

    # ── 2. Products with include=base_product ─────────────────
    info("[2/10] products (include=base_product) …")
    all_prods: list = []
    all_bp_included: list = []
    bp_map: dict[str, dict] = {}
    offset = 0
    while True:
        try:
            r = _session.get(
                cfg.api + "/products/product/",
                params={"page[limit]": cfg.page_limit, "page[offset]": offset, "include": "base_product"},
                timeout=20,
            )
        except requests.RequestException as e:
            warn(f"Products request failed: {e}")
            break
        if r.status_code != 200:
            warn(f"Products → HTTP {r.status_code}")
            break
        body = r.json()
        batch = body.get("data", [])
        all_prods.extend(batch)
        for inc in body.get("included", []):
            if inc.get("type") == "base-product" and inc["id"] not in {i["id"] for i in all_bp_included}:
                all_bp_included.append(inc)
                bp_map[inc["id"]] = inc.get("attributes", {})
        total = _safe_get(body, "meta", "pagination", "count")
        if not batch or len(batch) < cfg.page_limit or (total and len(all_prods) >= int(total)):
            break
        offset += cfg.page_limit

    enriched = []
    for p in all_prods:
        p_attrs = p.get("attributes", {})
        bp_rel  = (p.get("relationships", {}).get("base_product", {}).get("data") or {})
        bp      = bp_map.get(bp_rel.get("id", ""), {})
        enriched.append({
            "id":                p.get("id"),
            "name":              bp.get("name") or p_attrs.get("name"),
            "code":              bp.get("code") or p_attrs.get("code"),
            "description":       bp.get("description"),
            "stock":             p_attrs.get("stock"),
            "consolidated_stock": p_attrs.get("consolidated_stock"),
            "modified_at":       p_attrs.get("modified_at"),
            "created_at":        p_attrs.get("created_at"),
            "base_product_id":   bp_rel.get("id"),
        })

    save_json("products_list.json", {
        "meta": {"total": len(all_prods)},
        "data": all_prods,
        "included": all_bp_included,
        "_note": "name/code from included[type=base-product]; /products/base-product/{id}/ → 404",
    })
    save_json("base_products_included.json", all_bp_included)
    save_json("products_enriched.json", enriched)
    ok(f"products → {len(all_prods)} products, {len(all_bp_included)} base-products")
    summary["resources"]["products"] = {
        "endpoint": "/products/product/",
        "count": len(all_prods),
        "base_product_resolution": "?include=base_product (direct endpoint returns 404)",
    }

    # ── 3. Product detail ─────────────────────────────────────
    product_id = all_prods[0].get("id") if all_prods else None
    if product_id:
        info(f"[3/10] product detail id={product_id} …")
        body, status = get_one(f"/products/product/{product_id}/")
        if body and status == 200:
            save_json("product_detail.json", body)
            item  = body.get("data", {})
            attrs = item.get("attributes", {})
            slots_data = item.get("relationships", {}).get("slots", {}).get("data", [])
            slot_meta_fields: list = []
            for s in slots_data:
                m = _slot_meta(s)
                if m:
                    slot_meta_fields = list(m.keys())
                    break
            summary["flags"]["has_stock_field"]    = attrs.get("stock") is not None
            summary["flags"]["has_slot_meta"]      = bool(slot_meta_fields)
            summary["flags"]["slot_meta_has_stock"] = "stock" in slot_meta_fields
            ok(f"product detail → saved (slots={len(slots_data)}, slot_meta_fields={slot_meta_fields[:4]})")
        else:
            err(f"product detail → HTTP {status}")
            summary["flags"].update(has_stock_field=False, has_slot_meta=False, slot_meta_has_stock=False)
    else:
        warn("[3/10] No products — skipping product detail")
        summary["flags"].update(has_stock_field=False, has_slot_meta=False, slot_meta_has_stock=False)

    # ── 4. Warehouse hierarchy ────────────────────────────────
    info("[4/10] warehouse hierarchy …")
    wh_items, _, wh_status = get_list("/companies/warehouse/", max_pages=1)
    warehouse_id = cfg.warehouse_id or (wh_items[0].get("id") if wh_items else None)
    ok(f"warehouses → {wh_status}, {len(wh_items)}")

    sec_items: list = []
    rack_items: list = []
    slot_items: list = []
    slot_count: int | None = None

    if warehouse_id:
        sec_items, _, _ = get_list("/companies/section/",
                                   filters={"filter[warehouse]": warehouse_id}, max_pages=1)
        ok(f"  sections → {len(sec_items)}")
        if sec_items:
            rack_items, _, _ = get_list("/companies/rack/",
                                        filters={"filter[section]": sec_items[0].get("id")}, max_pages=1)
            ok(f"  racks → {len(rack_items)}")
            if rack_items:
                slot_items, slot_count, _ = get_list("/companies/slot/",
                                                     filters={"filter[rack]": rack_items[0].get("id")})
                ok(f"  slots → {slot_count or len(slot_items)} total")

    save_json("warehouses.json", {"data": wh_items})
    save_json("sections.json",   {"data": sec_items})
    save_json("racks.json",      {"data": rack_items})
    save_json("slots.json",      {"data": slot_items})

    summary["resources"]["warehouse_hierarchy"] = {
        "warehouses": len(wh_items),
        "sections":   len(sec_items),
        "racks":      len(rack_items),
        "slots":      slot_count or len(slot_items),
        "warehouse_id": warehouse_id,
    }
    summary["flags"]["hierarchy_complete"] = all([wh_items, sec_items, rack_items, slot_items])

    # ── 5. Movements list (first page) ───────────────────────
    info("[5/10] inventory-movements (1 page) …")
    inv_items, inv_count, inv_status = get_list("/inventories/inventory-movement/", max_pages=1)
    save_json("movements_list.json", {"meta": {"count": inv_count}, "data": inv_items})
    ok(f"movements → {inv_status}, total={inv_count}")

    # ── 6. Movement detail ────────────────────────────────────
    movement_id: str | None = str(inv_items[0].get("id")) if inv_items else None
    if movement_id:
        info(f"[6/10] movement detail id={movement_id} …")
        mv_body, mv_status = get_one(f"/inventories/inventory-movement/{movement_id}/")
        if mv_body and mv_status == 200:
            save_json("movement_detail.json", mv_body)
            ok("movement detail → saved")
        else:
            err(f"movement detail → HTTP {mv_status}")
    else:
        warn("[6/10] No movements — skipping detail")

    # ── 7. Movement details filtered ──────────────────────────
    info(f"[7/10] movement-details filter[inventory_movement]={movement_id} …")
    mvd_items, mvd_count, mvd_status = get_list(
        "/inventories/inventory-movement-detail/",
        filters={"filter[inventory_movement]": movement_id} if movement_id else None,
        max_pages=1,
    )
    save_json("movement_details_filtered.json", {"meta": {"count": mvd_count}, "data": mvd_items})
    ok(f"movement-details → {mvd_status}, {len(mvd_items)} line(s)")

    summary["resources"]["inventory_movements"] = {
        "endpoint":    "/inventories/inventory-movement/",
        "http_status": inv_status,
        "total":       inv_count,
        "id_type":     "integer" if inv_items and str(inv_items[0].get("id", "")).isdigit() else "uuid",
        "filter_note": "filter[movement_type]=<uuid> works; filter[movement_type__code] → 400",
    }
    summary["flags"]["has_movements"]          = inv_status == 200 and bool(inv_items)
    summary["flags"]["has_movement_details"]   = mvd_status == 200 and bool(mvd_items)
    summary["flags"]["movement_ids_are_integers"] = (
        summary["resources"]["inventory_movements"]["id_type"] == "integer"
    )

    # ── 8. Assets — full pagination ───────────────────────────
    info("[8/10] assets (full pagination) …")
    asset_items, asset_total = _paginate_all("/assets/asset/")
    leasing = [a for a in asset_items if a.get("attributes", {}).get("is_leasing") is True]
    ok(f"assets → {asset_total or len(asset_items)} total, {len(leasing)} is_leasing=True")

    save_json("assets_all_counts.json", {
        "total_assets":       asset_total or len(asset_items),
        "total_downloaded":   len(asset_items),
        "leasing_true_count": len(leasing),
        "leasing_true_examples": [
            {"id": a["id"], "code": a.get("attributes", {}).get("code")} for a in leasing[:10]
        ],
        "conclusion": (
            "is_leasing never True in this environment"
            if not leasing else f"{len(leasing)} leasing asset(s) found"
        ),
    })

    at_items, _, at_status = get_list("/assets/asset-type/", max_pages=1)
    save_json("asset_types.json", {"meta": {"count": len(at_items)}, "data": at_items})
    ok(f"asset-types → {at_status}, {len(at_items)} types")

    summary["resources"]["assets"] = {
        "endpoint":          "/assets/asset/",
        "total":             asset_total or len(asset_items),
        "leasing_true_count": len(leasing),
        "types":             [i.get("attributes", {}).get("name") for i in at_items],
        "movement_link":     "inventory-movement-detail.relationships.asset",
    }
    summary["flags"]["has_assets"] = bool(asset_items)

    # ── 9. Sync incremental filters ───────────────────────────
    info("[9/10] sync incremental filter probes …")
    since = "2026-01-01T00:00:00Z"
    sync: dict[str, Any] = {}

    for flt in ("filter[modified_at__gte]", "filter[date__gte]", "filter[updated_at__gte]"):
        try:
            r = _session.get(cfg.api + "/products/product/",
                             params={"page[limit]": 1, flt: since}, timeout=15)
            d = r.json()
            sync[f"product.{flt}"] = {
                "status": r.status_code,
                "count":  _safe_get(d, "meta", "pagination", "count"),
                "error":  _extract_errors(d) if r.status_code != 200 else None,
            }
        except requests.RequestException as e:
            sync[f"product.{flt}"] = {"error": str(e)}

    for flt in ("filter[date__gte]", "filter[created_at__gte]", "filter[modified_at__gte]"):
        try:
            r = _session.get(cfg.api + "/inventories/inventory-movement/",
                             params={"page[limit]": 1, flt: since}, timeout=15)
            d = r.json()
            sync[f"movement.{flt}"] = {
                "status": r.status_code,
                "count":  _safe_get(d, "meta", "pagination", "count"),
                "error":  _extract_errors(d) if r.status_code != 200 else None,
            }
        except requests.RequestException as e:
            sync[f"movement.{flt}"] = {"error": str(e)}

    save_json("sync_incremental_evidence.json", sync)
    ok("sync evidence → saved")
    summary["resources"]["sync_filters"] = sync

    # ── 10. Reception evidence ────────────────────────────────
    info("[10/10] reception (suppliers, delivery-notes, COM movements) …")
    reception: dict[str, Any] = {}

    sup_items, sup_count, sup_status = get_list("/suppliers/supplier/", max_pages=1)
    reception["suppliers"] = {"status": sup_status, "count": sup_count or len(sup_items)}

    dn_items, dn_count, dn_status = get_list("/purchases/delivery-note/", max_pages=1)
    reception["delivery_notes"] = {"status": dn_status, "count": dn_count or len(dn_items)}

    com_uuid = mt_map.get("COM")
    if com_uuid:
        com_items, com_count, com_status = get_list(
            "/inventories/inventory-movement/",
            filters={"filter[movement_type]": com_uuid}, max_pages=1,
        )
        reception["com_movements"] = {"status": com_status, "count": com_count or len(com_items)}
    else:
        reception["com_movements"] = {"count": None, "note": "COM UUID not found in movement-types"}

    purchase_routes: dict[str, Any] = {}
    for ep in ("/purchases/request/", "/purchases/supplier-request/", "/purchases/bill/"):
        try:
            r = _session.get(cfg.api + ep, params={"page[limit]": 1}, timeout=10)
            d = r.json()
            purchase_routes[ep] = {
                "status": r.status_code,
                "count":  _safe_get(d, "meta", "pagination", "count"),
            }
        except requests.RequestException as e:
            purchase_routes[ep] = {"error": str(e)}
    reception["purchase_sub_routes"] = purchase_routes

    has_data = (sup_count or 0) > 0 or (dn_count or 0) > 0 or (reception["com_movements"].get("count") or 0) > 0
    reception["conclusion"] = (
        "Reception data present" if has_data
        else "BLOCKED — no suppliers, delivery-notes, or COM movements. Create via ERP to validate."
    )
    reception["unblock_steps"] = [
        "1. Create a supplier via ERP UI",
        "2. Create a delivery-note linked to the supplier and product",
        "3. Add a delivery-note-detail with quantity > 0",
        "4. Confirm whether COM movement is created automatically or requires manual action",
        "5. Verify that product.stock increases after the COM",
    ]

    save_json("reception_evidence.json", reception)
    ok(f"reception → suppliers={sup_count or 0}  delivery-notes={dn_count or 0}  COM={reception['com_movements'].get('count', '?')}")
    summary["resources"]["reception"] = reception

    # ── Integration guide ─────────────────────────────────────
    summary["integration_guide"] = {
        "product_names": {
            "working":    "GET /v1/products/product/?include=base_product",
            "join":       "data[].relationships.base_product.data.id → included[type=base-product][id].attributes",
            "broken":     "/products/base-product/{id}/ → 404",
            "fields":     ["name", "code", "description", "is_active", "is_stored"],
        },
        "sync_incremental": {
            "products":   "filter[modified_at__gte]=<ISO8601>",
            "movements":  "filter[date__gte]=<ISO8601> or filter[created_at__gte]=<ISO8601>",
            "slots":      "filter[modified_at__gte]=<ISO8601>",
            "warehouses": "snapshot on boot — records rarely change",
        },
        "movement_type_uuids": mt_map,
        "filter_by_type":      "filter[movement_type]=<uuid>  (filter[movement_type__code] → 400)",
        "asset_to_movement":   "inventory-movement-detail.relationships.asset",
    }

    summary_path = save_json("wms_integration_summary.json", summary)
    ok(f"wms_integration_summary.json → {summary_path}")

    _print_wms_report(summary)


def _print_wms_report(summary: dict) -> None:
    flags = summary.get("flags", {})
    res   = summary.get("resources", {})

    banner("══════════════  WMS REPORT  ══════════════")
    print(f"\n  API      : {summary['api']}")
    print(f"  Generated: {summary['generated_at']}")
    print(f"  Output   : {OUT_DIR}/\n")

    rows = [
        ("movement_types",      "movement_types.json"),
        ("products",            "products_list.json · base_products_included.json · products_enriched.json"),
        ("warehouse_hierarchy", "warehouses.json · sections.json · racks.json · slots.json"),
        ("inventory_movements", "movements_list.json · movement_detail.json · movement_details_filtered.json"),
        ("assets",              "assets_all_counts.json · asset_types.json"),
        ("sync_filters",        "sync_incremental_evidence.json"),
        ("reception",           "reception_evidence.json"),
    ]
    print(f"  {'Resource':<28} {'Files'}")
    print(f"  {'─'*28} {'─'*52}")
    for key, files in rows:
        r   = res.get(key, {})
        cnt = r.get("count") or r.get("total") or "—"
        print(f"  ✅ {key:<26} {files}  [{cnt}]")

    print(f"\n  Flags:")
    for flag, val in flags.items():
        icon = "✅" if val else "⚠️ "
        print(f"    {icon}  {flag} = {val}")

    critical = [
        flags.get("has_movements", False),
        res.get("movement_types", {}).get("count", 0) > 0,
        flags.get("hierarchy_complete", False),
    ]
    warnings_list = []
    if not flags.get("has_stock_field"):
        warnings_list.append("product.stock not found")
    if not flags.get("has_slot_meta"):
        warnings_list.append("product.slots[].meta empty — per-bin stock unconfirmed")
    if flags.get("movement_ids_are_integers"):
        warnings_list.append("movement IDs are sequential integers — cross-tenant enumeration risk")
    if (res.get("reception", {}).get("conclusion") or "").startswith("BLOCKED"):
        warnings_list.append("Reception flow unvalidated — no suppliers or delivery-notes in this env")

    print(f"\n  {'─'*60}")
    if not all(critical):
        print("\n  🔴  NO-GO — critical endpoints failing")
    elif warnings_list:
        print("\n  🟡  GO WITH CONDITIONS")
        for w in warnings_list:
            print(f"    ⚠  {w}")
    else:
        print("\n  🟢  GO — all WMS endpoints operational")

    expected_files = [
        "movement_types.json", "products_list.json", "base_products_included.json",
        "products_enriched.json", "product_detail.json",
        "warehouses.json", "sections.json", "racks.json", "slots.json",
        "movements_list.json", "movement_detail.json", "movement_details_filtered.json",
        "assets_all_counts.json", "asset_types.json",
        "sync_incremental_evidence.json", "reception_evidence.json",
        "wms_integration_summary.json",
    ]
    print(f"\n  Files in out/:")
    for f in expected_files:
        icon = "✅" if os.path.exists(os.path.join(OUT_DIR, f)) else "❌"
        print(f"    {icon}  {f}")
    print()


# ──────────────────────────────────────────────────────────────
# Compare mode
# ──────────────────────────────────────────────────────────────

def real_data_flags() -> dict[str, Any]:
    """Collect binary/numeric flags that characterize an environment."""
    flags: dict[str, Any] = {}

    prod_items, prod_count, _ = get_list("/products/product/", max_pages=1)
    flags["products_total"]            = prod_count or len(prod_items)
    flags["products_any_stock_nonzero"] = any(
        float(it.get("attributes", {}).get("stock") or 0) != 0 for it in prod_items
    )
    flags["product_has_modified_at"] = any(
        it.get("attributes", {}).get("modified_at") is not None for it in prod_items
    )

    _, sup_count, _ = get_list("/suppliers/supplier/", max_pages=1)
    flags["suppliers_total"] = sup_count

    _, mv_count, _ = get_list("/inventories/inventory-movement/", max_pages=1)
    flags["movements_total"] = mv_count

    _, dn_count, _ = get_list("/purchases/delivery-note/", max_pages=1)
    flags["delivery_notes_total"] = dn_count

    asset_items, asset_count, _ = get_list("/assets/asset/", max_pages=1)
    flags["assets_total"] = asset_count or len(asset_items)
    flags["assets_any_is_leasing_true"] = any(
        it.get("attributes", {}).get("is_leasing") for it in asset_items
    )

    _, wh_count, _ = get_list("/companies/warehouse/", max_pages=1)
    flags["warehouses_total"] = wh_count

    return flags


# ──────────────────────────────────────────────────────────────
# Smoke test report
# ──────────────────────────────────────────────────────────────

def print_smoke_report(results: dict, elapsed: float) -> None:
    banner("═══════════════  SMOKE TEST REPORT  ═══════════════")
    print(f"\n  Date   : {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
    print(f"  API    : {cfg.api}")
    print(f"  Time   : {elapsed:.1f}s\n")

    print(f"  {'Endpoint':<45} {'Status':>6}  {'Count':>6}  {'OK'}")
    print(f"  {'─'*45} {'─'*6}  {'─'*6}  {'─'*4}")
    for r in results.values():
        endpoint = r.get("endpoint", "?")
        status   = r.get("status", "?")
        count    = r.get("count", "?")
        is_ok    = "✅" if r.get("ok") else "❌"
        print(f"  {endpoint:<45} {str(status):>6}  {str(count):>6}  {is_ok}")

    blockers = []
    warnings = []
    if not results.get("warehouse", {}).get("ok"):
        blockers.append("Warehouse P0 — cannot build physical hierarchy")
    if not results.get("products", {}).get("ok"):
        blockers.append("Products P0 — no catalog, no WMS")
    if not results.get("movement_types", {}).get("ok"):
        blockers.append("Movement-types P0 — cannot create movements")
    if not results.get("sections", {}).get("ok"):
        warnings.append("Sections 0 or error — verify filter[warehouse] is supported")
    if not results.get("racks", {}).get("ok"):
        warnings.append("Racks 0 or error — verify filter[section] is supported")
    if not results.get("slots", {}).get("ok"):
        warnings.append("Slots 0 or error — verify filter[rack] is supported")
    if not results.get("products", {}).get("has_stock_field"):
        warnings.append("product.stock not found — recalculate from movement-detail")
    if not results.get("products", {}).get("has_slot_meta"):
        warnings.append("product.slots[].meta empty — per-bin stock not directly available")

    print(f"\n  {'─'*60}")
    if blockers:
        print("\n  🔴  NO-GO")
        for b in blockers:
            print(f"    ✖  {b}")
    elif warnings:
        print("\n  🟡  GO WITH CONDITIONS" if len(warnings) >= 3 else "\n  🟢  GO")
        for w in warnings:
            print(f"    ⚠  {w}")
    else:
        print("\n  🟢  GO — all P0 endpoints operational")

    print(f"\n  {'─'*60}\n\n  Confirmed endpoints:")
    for r in results.values():
        if r.get("ok") and r.get("status") == 200:
            print(f"    ✅  {r.get('endpoint')}")

    print(f"\n  Next steps:")
    print("    1. Create a COM movement in the ERP and verify product.stock increases")
    print("    2. Confirm filter[modified_at__gte] on products for incremental sync")
    print("    3. Ask vendor for per-module permission bitmask documentation")
    print()


# ──────────────────────────────────────────────────────────────
# Main
# ──────────────────────────────────────────────────────────────

def main() -> None:
    parser = argparse.ArgumentParser(
        description="Jukai ERP — WMS smoke test and evidence collector.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
modes:
  (default)      P0 smoke test — validates all critical endpoints
  --inspect      Save full JSON of 1 product + 1 movement to out/
  --wms-report   Full evidence download + wms_integration_summary.json
  --compare B    Compare real-data flags between two .env files

examples:
  python smoke.py
  python smoke.py --env-file .env.prod
  python smoke.py --inspect --env-file .env.prod
  python smoke.py --wms-report --env-file .env.prod
  python smoke.py --env-file .env --compare .env.prod
""",
    )
    parser.add_argument("--env-file",    default=None, metavar="FILE",
                        help="Path to .env file (default: api-smoke/.env)")
    parser.add_argument("--compare",     default=None, metavar="ENV_B",
                        help="Second .env file to diff against")
    parser.add_argument("--inspect",     action="store_true",
                        help="Dump full JSON of 1 product and 1 movement to out/")
    parser.add_argument("--wms-report",  action="store_true",
                        help="Full WMS evidence download (17 JSON files)")
    parser.add_argument("--product-id",  default=None, metavar="UUID",
                        help="Specific product UUID for --inspect")
    parser.add_argument("--movement-id", default=None, metavar="ID",
                        help="Specific movement ID for --inspect")
    args = parser.parse_args()

    env_path = args.env_file or DEFAULT_ENV
    load_config(env_path)

    print("╔══════════════════════════════════════════════════════╗")
    print("║          JUKAI ERP — WMS Smoke Test                 ║")
    print("╚══════════════════════════════════════════════════════╝")
    print(f"  API  : {cfg.api}")
    print(f"  User : {cfg.username}")
    print(f"  Env  : {env_path}")

    if not cfg.username or not cfg.password:
        err("JUKAI_USERNAME / JUKAI_PASSWORD not set in .env")
        sys.exit(1)

    banner("[ AUTH ] Login")
    login()

    # ── compare ──────────────────────────────────────────────
    if args.compare:
        banner("[ COMPARE ] Environment diff")
        flags_a = real_data_flags()
        info(f"Flags ({env_path}):")
        for k, v in flags_a.items():
            print(f"    {k}: {v}")

        load_config(args.compare)
        print(f"\n  Env  : {args.compare}")
        login()
        flags_b = real_data_flags()
        info(f"Flags ({args.compare}):")
        for k, v in flags_b.items():
            print(f"    {k}: {v}")

        diffs = {
            k: {"a": flags_a.get(k), "b": flags_b.get(k)}
            for k in set(flags_a) | set(flags_b)
            if flags_a.get(k) != flags_b.get(k)
        }
        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        compare_path = save_json(f"{timestamp}_real_data_compare.json", {
            "env_a": env_path, "env_b": args.compare,
            "flags_a": flags_a, "flags_b": flags_b, "diff": diffs,
        })
        info(f"Saved: {compare_path}")

        if not diffs:
            ok("Environments match — GO")
        else:
            warn(f"{len(diffs)} differences — review before integrating")
            for d, vals in diffs.items():
                print(f"    {d}: env_a={vals['a']} | env_b={vals['b']}")
        return

    # ── wms-report ────────────────────────────────────────────
    if args.wms_report:
        run_wms_report()
        return

    # ── inspect ───────────────────────────────────────────────
    if args.inspect:
        inspect_product(args.product_id)
        inspect_movement(args.movement_id)
        return

    # ── default: full P0 smoke test ───────────────────────────
    start   = time.time()
    results: dict[str, Any] = {}

    results["warehouse"] = wh_result = test_warehouse()
    wh_id = cfg.warehouse_id or (wh_result["ids"][0] if wh_result["ids"] else None)
    if wh_id:
        info(f"Using warehouse_id: {wh_id}")
    else:
        warn("No warehouse found — skipping physical hierarchy")

    if wh_id:
        results["sections"] = sec_result = test_sections(wh_id)
        sec_id = sec_result["ids"][0] if sec_result["ids"] else None
    else:
        results["sections"] = {"endpoint": "/companies/section/", "status": "SKIPPED", "count": 0, "ok": False}
        sec_id = None

    if sec_id:
        results["racks"] = rack_result = test_racks(sec_id)
        rack_id = rack_result["ids"][0] if rack_result["ids"] else None
    else:
        results["racks"] = {"endpoint": "/companies/rack/", "status": "SKIPPED", "count": 0, "ok": False}
        rack_id = None

    results["slots"] = (
        test_slots(rack_id) if rack_id
        else {"endpoint": "/companies/slot/", "status": "SKIPPED", "count": 0, "ok": False}
    )

    results["products"]       = test_products()
    results["movement_types"] = test_movement_types()
    results["inv_movements"]  = inv_result = test_inventory_movements()

    first_movement_id = None
    if inv_result.get("count", 0) > 0:
        det_items, _, det_status = get_list("/inventories/inventory-movement-detail/", max_pages=1)
        if det_status == 200 and det_items:
            inv_rel = det_items[0].get("relationships", {}).get("inventory_movement", {})
            first_movement_id = _safe_get(inv_rel, "data", "id")

    results["inv_movement_details"] = test_movement_details(first_movement_id)
    results["delivery_notes"]       = test_delivery_notes()
    results["units"]                = test_units()
    results["suppliers"]            = test_suppliers()

    print_smoke_report(results, elapsed=time.time() - start)


if __name__ == "__main__":
    main()

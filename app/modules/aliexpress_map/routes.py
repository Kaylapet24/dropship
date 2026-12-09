from fastapi import APIRouter, Depends, File, Form, Request, UploadFile
from fastapi.responses import Response
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from app.core.activity import log_activity
from app.core.web import redirect, render
from app.db import get_db
from app.integrations.clients import get_ali
from app.modules.aliexpress_map import service
from app.modules.aliexpress_map.models import ACTIVE, NEEDS_REMAP, PAUSED, STATUSES, AliMapping, AliMappingEvent

router = APIRouter()
BASE = "/aliexpress-map"


@router.get("")
def index(request: Request, status: str = "", q: str = "", db: Session = Depends(get_db)):
    stmt = select(AliMapping)
    if status:
        stmt = stmt.where(AliMapping.status == status)
    if q:
        like = f"%{q.strip()}%"
        stmt = stmt.where(or_(AliMapping.custom_sku.ilike(like), AliMapping.product_id.ilike(like),
                              AliMapping.title.ilike(like)))
    # needs-remap first, then by SKU
    stmt = stmt.order_by((AliMapping.status != NEEDS_REMAP), AliMapping.custom_sku)
    counts = dict(db.execute(select(AliMapping.status, func.count()).group_by(AliMapping.status)).all())
    return render(request, "aliexpress_map/index.html", mappings=list(db.scalars(stmt.limit(1000))),
                  counts=counts, statuses=STATUSES, status=status, q=q)


@router.get("/new")
def new_form(request: Request, sku: str = ""):
    return render(request, "aliexpress_map/form.html", m=None, sku=sku)


@router.get("/export.csv")
def export(db: Session = Depends(get_db)):
    return Response(service.export_csv(db), media_type="text/csv",
                    headers={"Content-Disposition": "attachment; filename=aliexpress_map.csv"})


@router.get("/{mid}")
def edit_form(request: Request, mid: int, db: Session = Depends(get_db)):
    m = db.get(AliMapping, mid)
    if not m:
        return redirect(BASE, "Mapping not found", error=True)
    return render(request, "aliexpress_map/form.html", m=m, sku=m.custom_sku)


@router.post("/save")
def save(custom_sku: str = Form(...), link: str = Form(...), sku_attr: str = Form(""),
         variant_label: str = Form(""), quantity_multiplier: int = Form(1), shipping_method: str = Form(""),
         notes: str = Form(""), agent_price: str = Form(""), db: Session = Depends(get_db)):
    try:
        m = service.upsert_mapping(db, custom_sku=custom_sku, link=link, sku_attr=sku_attr,
                                   variant_label=variant_label, quantity_multiplier=quantity_multiplier,
                                   shipping_method=shipping_method, notes=notes or None,
                                   agent_price=agent_price)
    except ValueError as e:
        return redirect(f"{BASE}/new?sku={custom_sku}", str(e), error=True)
    res = service.check_mapping(db, m, get_ali(db))
    msg = f"Saved {m.custom_sku}. Link check: {res.state}" + (f" — {res.reason}" if res.reason else "")
    return redirect(f"{BASE}/{m.id}", msg, error=res.state != "active")


@router.post("/{mid}/check")
def check_now(mid: int, db: Session = Depends(get_db)):
    m = db.get(AliMapping, mid)
    res = service.check_mapping(db, m, get_ali(db))
    return redirect(f"{BASE}/{mid}", f"Check result: {res.state} {res.reason}".strip(), error=res.state != "active")


@router.post("/{mid}/pause")
def toggle_pause(mid: int, db: Session = Depends(get_db)):
    m = db.get(AliMapping, mid)
    if m.status == PAUSED:
        m.status, m.status_reason = "unchecked", None
        db.add(AliMappingEvent(mapping_id=m.id, event="resumed"))
        service.check_mapping(db, m, get_ali(db))
        msg = "Resumed"
    else:
        m.status, m.status_reason = PAUSED, "Paused manually"
        db.add(AliMappingEvent(mapping_id=m.id, event="paused"))
        msg = "Paused — orders for this SKU will wait"
    log_activity(db, service.MOD, f"{m.custom_sku}: {msg}", ref=m.custom_sku)
    return redirect(f"{BASE}/{mid}", msg)


@router.post("/{mid}/delete")
def delete(mid: int, db: Session = Depends(get_db)):
    m = db.get(AliMapping, mid)
    if m:
        log_activity(db, service.MOD, f"Deleted mapping {m.custom_sku}", level="warn", ref=m.custom_sku)
        db.delete(m)
    return redirect(BASE, "Mapping deleted")


@router.post("/import")
async def import_csv(file: UploadFile = File(...), db: Session = Depends(get_db)):
    text = (await file.read()).decode("utf-8", errors="replace")
    n, errors = service.import_csv(db, text)
    msg = f"Imported {n} mappings (they'll be link-checked on the next run)."
    if errors:
        msg += f" {len(errors)} errors: " + "; ".join(errors[:5])
    return redirect(BASE, msg, error=bool(errors))

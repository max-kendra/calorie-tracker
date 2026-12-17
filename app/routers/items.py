import logging
from typing import Optional

from fastapi import APIRouter, Depends, File, HTTPException, Query, UploadFile, status
from sqlalchemy import func
from sqlalchemy.orm import Session

from app.auth import require_api_key
from app.barcode import decode_barcode_from_image_bytes
from app.media import save_compressed_jpeg
from app.search import multi_column_search_filter, relevance_rank
from app.database import get_db
from app.models import Item, ItemGroceryStore, Log, Recipe, RecipeIngredient, ServingSize
from app.ocr import extract_label_from_image
from app.ocr_metrics import record_ocr_scan
from app.schemas import (
    BarcodeScanResult,
    ItemCreate,
    ItemOut,
    ItemUpdate,
    ItemType,
    OcrMacros,
    OcrScanResult,
    ProductPhotoScanResult,
)

router = APIRouter(
    prefix="/items",
    tags=["items"],
    dependencies=[Depends(require_api_key)],
)

logger = logging.getLogger(__name__)


@router.post("", response_model=ItemOut, status_code=status.HTTP_201_CREATED)
def create_item(payload: ItemCreate, db: Session = Depends(get_db)):
    if payload.barcode:
        existing = db.query(Item).filter(Item.barcode == payload.barcode).first()
        if existing:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"An item with barcode {payload.barcode} already exists (item_id={existing.item_id})",
            )

    # grocery_store_ids isn't a real Item column (it's the many-to-many
    # relationship, resolved separately below) - excluded here so it
    # doesn't blow up as an unexpected constructor kwarg.
    item = Item(**payload.model_dump(exclude={"grocery_store_ids"}), last_logged_at=func.now())
    if payload.grocery_store_ids:
        # Item.grocery_stores is a read-only property (see models.py) -
        # assign the actual mapped relationship, grocery_store_links,
        # as a list of link rows instead (same pattern as assigning
        # recipe.ingredients elsewhere in this codebase).
        item.grocery_store_links = [ItemGroceryStore(grocery_store_id=sid) for sid in payload.grocery_store_ids]
    db.add(item)
    db.commit()
    db.refresh(item)
    return item


@router.get("/{item_id}", response_model=ItemOut)
def get_item(item_id: int, db: Session = Depends(get_db)):
    item = db.query(Item).filter(Item.item_id == item_id).first()
    if not item:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Item not found")
    return item


@router.post("/scan-barcode", response_model=BarcodeScanResult)
async def scan_barcode(image: UploadFile = File(...), db: Session = Depends(get_db)):
    """
    Upload a photo of a barcode - tries pyzbar first, falls back to
    zxing-cpp if that finds nothing (see app/barcode.py for why both).
    If the decoded barcode matches an existing item, that item is
    returned. If the barcode decodes but doesn't match anything, `item`
    is null and the client should pre-fill the Add Item form with the
    decoded barcode. If nothing could be decoded at all, both `barcode`
    and `item` are null - client should offer manual barcode entry.
    """
    image_bytes = await image.read()

    result = decode_barcode_from_image_bytes(image_bytes)
    if result is None:
        return BarcodeScanResult(barcode=None, decoder_used=None, checksum_valid=None, item=None)

    item = db.query(Item).filter(Item.barcode == result.barcode).first()

    return BarcodeScanResult(
        barcode=result.barcode,
        decoder_used=result.decoder_used,
        checksum_valid=result.checksum_valid,
        item=item,
    )


@router.post("/scan-product-photo", response_model=ProductPhotoScanResult)
async def scan_product_photo(image: UploadFile = File(...)):
    """
    Second step of the Add Item flow (between barcode scan and nutrition
    label scan) - upload a (client-cropped) photo of the product
    package itself, saved to disk under `settings.media_dir` and
    returned as `image_path` for the client to carry through into the
    eventual POST /items call, so the photo gets attached to the item
    (e.g. shown later in My Foods).

    Purely visual now - no OCR runs against this endpoint at all. It
    used to also run OCR here for a best-effort name/brand guess
    (guess_name_and_brand), but that guessing was unreliable in general
    and especially hopeless for non-Latin packaging (e.g. Japanese/
    Korean/Chinese), since EasyOCR here only knows Latin-script
    languages. The Add Item flow now asks the user for name/brand
    directly instead (see design discussion) - the client has never
    read guessed_name/guessed_brand since that redesign, making this
    endpoint's OCR pass pure wasted work. Worse: it was also the source
    of confusing OCR errors showing up in the logs for a step that
    doesn't OCR anything from the client's point of view (see design
    discussion: "I wasn't even OCR'ing anything... I thought we took the
    OCR out from there?") - removing it fixes both the waste and the
    confusion at once.

    Like scan-label, this NEVER writes to our DB directly - saving the
    image file to disk is the one exception (needed so we have something
    for `image_path` to point at), but no Item row is touched.
    """
    image_bytes = await image.read()

    # Random filename (never the client's) and always .jpg, see
    # save_compressed_jpeg. Path is relative to the /media static mount
    # in app/main.py.
    image_path = save_compressed_jpeg(image_bytes)

    return ProductPhotoScanResult(
        image_path=image_path,
        raw_text="",
        guessed_name=None,
        guessed_brand=None,
    )


@router.post("/scan-label", response_model=OcrScanResult)
async def scan_label(image: UploadFile = File(...)):
    """
    Upload a photo of a nutrition label - OCR extracts serving size +
    macros, best-effort, in whichever of our 9 supported languages it
    detects. NEVER writes to our DB - returns a draft for the client to
    pre-fill the Add Item form, which the user reviews/corrects before
    actually saving via POST /items. See app/ocr.py for what's been
    tested and what hasn't (Danish/German/English verified against real
    Tesseract OCR, not yet re-verified against EasyOCR output since the
    engine switch; other languages use standard EU label vocabulary but
    aren't yet verified against real OCR output of either engine).
    """
    image_bytes = await image.read()

    # Same reasoning as scan_product_photo's try/except - OCR failing
    # (EasyOCR/PyTorch issues, an unreadable/corrupted image, memory,
    # etc.) should degrade to an empty draft the user fills in manually,
    # not 500 the whole request. This endpoint never had that handling
    # at all (unlike scan_product_photo, which was fixed earlier) -
    # given this is the actual OCR-heavy step (reading a dense nutrition
    # table, not just guessing a product name), it's the more likely
    # place for OCR failures to actually surface in practice.
    try:
        with record_ocr_scan("tesseract", "scan_label", len(image_bytes)) as metrics:
            result = extract_label_from_image(image_bytes)
            metrics["detected_language"] = result.detected_language
            metrics["per_100g_confirmed"] = result.per_100g_confirmed
            metrics["macros_found"] = bool(result.macros)
            metrics["raw_text_length"] = len(result.raw_text)
        # Logged on EVERY call now, not just a crash - a clean label
        # that still fails to parse (no exception, just insufficient/
        # garbled recognized text or a language that didn't hit the
        # keyword-match threshold) previously left zero trace anywhere,
        # making "why did this fail" undebuggable. This shows exactly
        # what EasyOCR recognized and what we made of it.
        logger.info(
            "scan_label OCR result: detected_language=%s per_100g_confirmed=%s macros=%s raw_text=%r",
            result.detected_language,
            result.per_100g_confirmed,
            result.macros,
            result.raw_text,
        )
        return OcrScanResult(
            raw_text=result.raw_text,
            detected_language=result.detected_language,
            per_100g_confirmed=result.per_100g_confirmed,
            macros=OcrMacros(**result.macros),
        )
    except Exception:
        logger.exception("OCR failed during scan_label")
        return OcrScanResult(
            raw_text="",
            detected_language=None,
            per_100g_confirmed=False,
            macros=OcrMacros(),
        )


@router.get("/barcode/{barcode}", response_model=ItemOut)
def get_item_by_barcode(barcode: str, db: Session = Depends(get_db)):
    """Used by the barcode-scan add flow — look up an existing item before
    falling through to 'not found, create a new one'."""
    item = db.query(Item).filter(Item.barcode == barcode).first()
    if not item:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="No item with that barcode")
    return item


@router.get("", response_model=list[ItemOut])
def list_items(
    q: Optional[str] = Query(None, description="Search by name or brand"),
    type: Optional[ItemType] = Query(None, description="Filter by 'product' or 'ingredient'"),
    store_id: Optional[int] = Query(None, description="Filter to items carried by this grocery store"),
    limit: int = Query(50, le=200),
    offset: int = Query(0),
    db: Session = Depends(get_db),
):
    """Backs the My Foods search/list — filterable by type, matches the
    Product/Ingredient tabs in the design doc."""
    query = db.query(Item)

    if q:
        search_filter = multi_column_search_filter(q, Item.name, Item.brand)
        if search_filter is not None:
            query = query.filter(search_filter)

    if type:
        query = query.filter(Item.type == type)

    if store_id:
        query = query.join(ItemGroceryStore, ItemGroceryStore.item_id == Item.item_id).filter(
            ItemGroceryStore.grocery_store_id == store_id
        )

    if q:
        # Relevance first (see relevance_rank's own doc comment - this
        # is what makes an exact/near-exact name match rank above a
        # same-recency item that only matched loosely or via brand),
        # recency as the tiebreaker for actual ties. Blank-query
        # "recent" browsing has no query to rank against, so it stays
        # pure recency, same as before.
        query = query.order_by(
            relevance_rank(q, Item.name, Item.brand), Item.last_logged_at.desc().nullslast()
        )
    else:
        query = query.order_by(Item.last_logged_at.desc().nullslast())

    return query.offset(offset).limit(limit).all()


@router.patch("/{item_id}", response_model=ItemOut)
def update_item(item_id: int, payload: ItemUpdate, db: Session = Depends(get_db)):
    """
    Partial update — e.g. correcting kcal_100g after a typo. Any recipe
    referencing this item picks up the change automatically next time its
    totals are computed (recipe_ingredients stores item_id + quantity, never
    a copy of the macros). Past `logs` are unaffected — they snapshot
    macros at log time and stay frozen (see design doc).
    """
    item = db.query(Item).filter(Item.item_id == item_id).first()
    if not item:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Item not found")

    updates = payload.model_dump(exclude_unset=True)

    if "barcode" in updates and updates["barcode"]:
        existing = (
            db.query(Item)
            .filter(Item.barcode == updates["barcode"], Item.item_id != item_id)
            .first()
        )
        if existing:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"Barcode already used by item_id={existing.item_id}",
            )

    # Handled separately from the generic setattr loop below -
    # grocery_store_ids isn't a real Item attribute (it's the
    # many-to-many relationship), so a plain setattr would silently do
    # nothing (no error, no effect) rather than actually updating the
    # association. Only touched when explicitly provided (see
    # ItemUpdate's own doc comment: None means "leave stores alone").
    if "grocery_store_ids" in updates:
        store_ids = updates.pop("grocery_store_ids")
        # Popped either way, so the generic setattr loop below never
        # sees it regardless - but only actually touches the
        # relationship if a real list was given. An explicit null
        # (as opposed to the field being omitted entirely) still means
        # "don't touch", same as omitting it - exclude_unset=True
        # includes the key either way, so this guards that case too.
        if store_ids is not None:
            # Reassigning the WHOLE collection (not appending) - with
            # cascade="all, delete-orphan" on Item.grocery_store_links,
            # this correctly deletes any previously-linked stores that
            # aren't in the new list, same collection-replacement
            # behavior recipe.ingredients reassignment already relies
            # on elsewhere in this codebase.
            item.grocery_store_links = [ItemGroceryStore(grocery_store_id=sid) for sid in store_ids]

    for field, value in updates.items():
        setattr(item, field, value)

    db.commit()
    db.refresh(item)
    return item


@router.delete("/{item_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_item(item_id: int, db: Session = Depends(get_db)):
    item = db.query(Item).filter(Item.item_id == item_id).first()
    if not item:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Item not found")

    # Logs and recipe ingredients reference items with no ON DELETE rule,
    # so deleting a referenced item would fail with a bare 500. Check
    # first and say what is still using it instead.
    log_count = db.query(func.count(Log.id)).filter(Log.item_id == item_id).scalar() or 0
    recipe_names = [
        name
        for (name,) in db.query(Recipe.name)
        .join(RecipeIngredient, RecipeIngredient.recipe_id == Recipe.recipe_id)
        .filter(RecipeIngredient.item_id == item_id)
        .order_by(Recipe.name)
        .all()
    ]
    if log_count or recipe_names:
        reasons = []
        if log_count:
            reasons.append(f"{log_count} logged {'entry' if log_count == 1 else 'entries'}")
        if recipe_names:
            shown = ", ".join(recipe_names[:3]) + (f" and {len(recipe_names) - 3} more" if len(recipe_names) > 3 else "")
            reasons.append(f"{'the recipe' if len(recipe_names) == 1 else 'the recipes'} {shown}")
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Can't delete \"{item.name}\": it's still used in {' and '.join(reasons)}.",
        )

    # items.last_logged_serving_size_id points at one of this item's own
    # serving sizes, which are deleted along with it; clear it first so
    # the serving-size rows can go.
    item.last_logged_serving_size_id = None
    db.flush()

    db.delete(item)
    db.commit()
    return None


@router.post("/{item_id}/serving-sizes", response_model=ItemOut, status_code=status.HTTP_201_CREATED)
def add_serving_size(item_id: int, name: str, weight_g: float, db: Session = Depends(get_db)):
    item = db.query(Item).filter(Item.item_id == item_id).first()
    if not item:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Item not found")

    serving = ServingSize(item_id=item_id, name=name, weight_g=weight_g)
    db.add(serving)
    db.commit()
    db.refresh(item)
    return item


@router.patch("/{item_id}/serving-sizes/{serving_id}", response_model=ItemOut)
def update_serving_size(
    item_id: int,
    serving_id: int,
    name: Optional[str] = None,
    weight_g: Optional[float] = None,
    db: Session = Depends(get_db),
):
    """E.g. correcting a serving size after realizing it was measured wrong,
    or refining an OCR-derived 'label serving'."""
    serving = (
        db.query(ServingSize)
        .filter(ServingSize.id == serving_id, ServingSize.item_id == item_id)
        .first()
    )
    if not serving:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Serving size not found")

    if name is not None:
        serving.name = name
    if weight_g is not None:
        serving.weight_g = weight_g

    db.commit()
    item = db.query(Item).filter(Item.item_id == item_id).first()
    return item


@router.delete("/{item_id}/serving-sizes/{serving_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_serving_size(item_id: int, serving_id: int, db: Session = Depends(get_db)):
    serving = (
        db.query(ServingSize)
        .filter(ServingSize.id == serving_id, ServingSize.item_id == item_id)
        .first()
    )
    if not serving:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Serving size not found")

    # Note: logs/meal_plans referencing this serving_size_id will block the
    # delete via FK constraint — same deliberate protection as item deletes.
    db.delete(serving)
    db.commit()
    return None
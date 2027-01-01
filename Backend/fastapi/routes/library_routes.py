from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import Response

from Backend.helper.library import get_library_item_details, query_library_list
from Backend.logger import LOGGER

router = APIRouter(tags=["Library"])


@router.get("/library", response_class=Response)
async def library_page(request: Request):
    """Serve the interactive Library catalog explorer."""
    from Backend.fastapi.routes.template_routes import templates, _base_context
    from Backend.pyrofork.bot import StreamBot
    ctx = _base_context(request)
    ctx["brand_name"] = "TeleStremio"
    bot_user = StreamBot.username if StreamBot and StreamBot.username else ""
    ctx["bot_url"] = f"https://t.me/{bot_user}" if bot_user else "https://t.me"
    return templates.TemplateResponse("library.html", ctx)


@router.get("/api/public/db/list")
@router.get("/api/library/list")
async def public_library_list(
    type: str = Query("all", regex="^(all|movie|tv|series)$"),
    filter: str = Query("all"),
    lang: str = Query("", max_length=24),
    uhd: bool = Query(False),
    sort: str = Query("recent"),
    q: str = Query("", max_length=120),
    page: int = Query(1, ge=1),
    page_size: int = Query(36, ge=1, le=100),
):
    """Fetch paginated, filterable library items and ledger stats."""
    try:
        return await query_library_list(
            media_type=type,
            filter_tag=filter,
            lang=lang,
            uhd=uhd,
            sort_by=sort,
            query=q,
            page=page,
            page_size=page_size,
        )
    except Exception as e:
        LOGGER.error(f"[Library API] List error: {e}")
        raise HTTPException(status_code=500, detail="Failed to load library items.")


@router.get("/api/public/db/item/{key:path}")
@router.get("/api/library/item/{key:path}")
async def public_library_item(key: str):
    """Fetch full item details for preview drawer/modal."""
    try:
        data = await get_library_item_details(key)
        if not data:
            raise HTTPException(status_code=404, detail="Media item not found.")
        return data
    except HTTPException:
        raise
    except Exception as e:
        LOGGER.error(f"[Library API] Item error for {key}: {e}")
        raise HTTPException(status_code=500, detail="Failed to fetch item details.")

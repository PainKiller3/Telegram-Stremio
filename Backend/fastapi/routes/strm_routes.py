"""
FastAPI routes for Emby / Jellyfin .strm export.

Endpoints:
  GET /api/strm/export.zip        - Download all .strm + .nfo files as a single zip.
  POST /api/strm/sync             - Trigger sync to local disk (configured in STRM_EXPORT_DIR).
  GET /api/strm/status           - Check STRM configuration and disk sync status.
"""

from __future__ import annotations

import os
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import Response, StreamingResponse

from Backend.fastapi.security.tokens import verify_token
from Backend.fastapi.security.credentials import require_auth
from Backend.helper.library import get_library_item_details, get_library_stats, query_library_list
from Backend.helper.settings_manager import SettingsManager
from Backend.helper.strm_generator import STRMExporter, resolve_strm_token
from Backend.logger import LOGGER

router = APIRouter(tags=["STRM & Emby"])


@router.get("/api/strm/status")
async def strm_status_api(_: bool = Depends(require_auth)):
    settings = SettingsManager.current()
    export_dir = settings.strm_export_dir
    dir_exists = os.path.isdir(export_dir) if export_dir else False
    strm_count = 0
    nfo_count = 0

    if dir_exists:
        try:
            for root, _, files in os.walk(export_dir):
                for f in files:
                    if f.endswith(".strm"):
                        strm_count += 1
                    elif f.endswith(".nfo"):
                        nfo_count += 1
        except Exception as e:
            LOGGER.warning(f"[STRM] Failed counting files in {export_dir}: {e}")

    return {
        "export_dir": export_dir,
        "dir_exists": dir_exists,
        "default_token_configured": bool(settings.strm_default_token),
        "strm_count": strm_count,
        "nfo_count": nfo_count,
    }


@router.post("/api/strm/sync")
async def strm_sync_api(_: bool = Depends(require_auth)):
    settings = SettingsManager.current()
    export_dir = settings.strm_export_dir
    if not export_dir:
        raise HTTPException(
            status_code=400,
            detail="STRM Export Directory is not configured. Set it in Settings -> Emby / STRM Support.",
        )

    token = await resolve_strm_token()
    exporter = STRMExporter(token=token, include_nfo=True)
    try:
        result = await exporter.export_to_directory(export_dir)
        return result
    except Exception as e:
        LOGGER.error(f"[STRM] Sync failed: {e}")
        raise HTTPException(status_code=500, detail=f"STRM sync failed: {str(e)}")


@router.get("/api/strm/export.zip")
async def strm_export_zip_api(
    token: str = Query(None, description="API token to embed inside the .strm files"),
    include_nfo: bool = Query(True, description="Include companion .nfo metadata files"),
):
    resolved_token = await resolve_strm_token(token)
    exporter = STRMExporter(token=resolved_token, include_nfo=include_nfo)

    try:
        zip_buf = await exporter.create_zip_archive()
        headers = {
            "Content-Disposition": 'attachment; filename="telestream_emby_strm.zip"',
            "Content-Type": "application/zip",
        }
        return Response(content=zip_buf.getvalue(), media_type="application/zip", headers=headers)
    except Exception as e:
        LOGGER.error(f"[STRM] Zip export failed: {e}")
        raise HTTPException(status_code=500, detail=f"Failed to generate STRM zip: {str(e)}")

import asyncio
import aiohttp
from fastapi.responses import HTMLResponse
from Backend import db
from Backend.fastapi.routes.template_routes import templates


@router.get("/signup", response_class=HTMLResponse, tags=["Public Signup"])
async def public_signup_page(request: Request):
    """Public registration page for normal users to register for Emby."""
    settings = SettingsManager.current()
    if not settings.emby_public_signup:
        raise HTTPException(status_code=403, detail="Public user signup is currently disabled by administrator.")

    hostname = request.url.hostname or "localhost"
    emby_external = settings.emby_public_url or f"http://{hostname}:8096"
    return templates.TemplateResponse(
        "signup.html",
        {
            "request": request,
            "brand_name": "Telestream",
            "emby_external_url": emby_external,
        },
    )


@router.post("/api/signup", tags=["Public Signup"])
async def public_signup_api(payload: dict, request: Request):
    """API endpoint to create a restricted non-admin user in Emby."""
    settings = SettingsManager.current()
    if not settings.emby_public_signup:
        raise HTTPException(status_code=403, detail="Public user signup is currently disabled.")

    api_key = settings.emby_api_key
    if not api_key:
        raise HTTPException(status_code=500, detail="Emby API key is not configured in Telestream settings.")

    username = str(payload.get("username") or "").strip()
    password = str(payload.get("password") or "").strip()
    recovery_pin = str(payload.get("recovery_pin") or "").strip()

    if not username:
        raise HTTPException(status_code=400, detail="Username is required.")
    if len(password) < 4:
        raise HTTPException(status_code=400, detail="Password must be at least 4 characters.")
    if not recovery_pin or len(recovery_pin) < 4:
        raise HTTPException(status_code=400, detail="4-to-6 digit Recovery PIN is required.")

    emby_base = (settings.emby_url or "http://localhost:8096").rstrip("/")

    # 1. Create User in Jellyfin / Emby via REST API: POST /Users/New
    # Supports both X-Emby-Token and MediaBrowser token auth headers used by Jellyfin
    async with aiohttp.ClientSession() as session:
        headers = {
            "X-Emby-Token": api_key,
            "Authorization": f'MediaBrowser Token="{api_key}"',
            "Content-Type": "application/json",
            "Accept": "application/json",
        }
        create_url = f"{emby_base}/Users/New"
        try:
            async with session.post(create_url, json={"Name": username}, headers=headers, timeout=10) as resp:
                if resp.status == 400:
                    err_txt = await resp.text()
                    raise HTTPException(status_code=400, detail="Username may already exist in Jellyfin/Emby.")
                if resp.status not in (200, 204):
                    err_txt = await resp.text()
                    LOGGER.error(f"[Jellyfin/Emby API] Create user failed {resp.status}: {err_txt}")
                    raise HTTPException(status_code=resp.status, detail="Failed creating user in Jellyfin/Emby.")

                user_doc = await resp.json()
                user_id = user_doc.get("Id")
        except asyncio.TimeoutError:
            raise HTTPException(status_code=504, detail="Media server timed out.")
        except Exception as e:
            if isinstance(e, HTTPException):
                raise e
            LOGGER.error(f"[Jellyfin/Emby API] Connection failed: {e}")
            raise HTTPException(status_code=502, detail=f"Could not connect to Jellyfin/Emby server: {e}")

        # 2. Set Password: POST /Users/{Id}/Password
        if user_id and password:
            pwd_url = f"{emby_base}/Users/{user_id}/Password"
            try:
                async with session.post(pwd_url, json={"NewPw": password, "ResetPassword": False}, headers=headers) as presp:
                    if presp.status not in (200, 204):
                        LOGGER.warning(f"[Emby API] Could not set user password: {presp.status}")
            except Exception as pe:
                LOGGER.warning(f"[Emby API] Password set failed: {pe}")

        # 3. Restrict permissions (Ensure non-admin): POST /Users/{Id}/Policy
        if user_id:
            policy_url = f"{emby_base}/Users/{user_id}/Policy"
            policy = {
                "IsAdministrator": False,
                "IsHidden": False,
                "EnableContentDownloading": False,
                "EnableUserPreferenceAccess": True,
            }
            try:
                async with session.post(policy_url, json=policy, headers=headers) as pol_resp:
                    pass
            except Exception as ple:
                LOGGER.warning(f"[Emby API] Policy update failed: {ple}")

        # 4. Save Recovery PIN in MongoDB for password resets
        try:
            await db.set_jellyfin_user(username, recovery_pin)
        except Exception as dbe:
            LOGGER.warning(f"[Jellyfin Auth] Could not store recovery PIN in DB: {dbe}")

    hostname = request.url.hostname or "localhost"
    login_url = settings.emby_public_url or f"http://{hostname}:8096"
    return {
        "status": "success",
        "username": username,
        "login_url": login_url,
    }


@router.get("/resetpassword", response_class=HTMLResponse, tags=["Public Password Reset"])
async def public_reset_password_page(request: Request):
    """Public password reset page for Jellyfin / Emby users."""
    settings = SettingsManager.current()
    if not settings.emby_public_signup:
        raise HTTPException(status_code=403, detail="Public user management is currently disabled by administrator.")

    hostname = request.url.hostname or "localhost"
    emby_external = settings.emby_public_url or f"http://{hostname}:8096"
    return templates.TemplateResponse(
        "resetpassword.html",
        {
            "request": request,
            "brand_name": "Telestream",
            "emby_external_url": emby_external,
        },
    )


@router.post("/api/resetpassword", tags=["Public Password Reset"])
async def public_reset_password_api(payload: dict, request: Request):
    """API endpoint to reset a Jellyfin user password using a verified recovery PIN."""
    settings = SettingsManager.current()
    if not settings.emby_public_signup:
        raise HTTPException(status_code=403, detail="Public user management is currently disabled.")

    api_key = settings.emby_api_key
    if not api_key:
        raise HTTPException(status_code=500, detail="Emby API key is not configured in Telestream settings.")

    username = str(payload.get("username") or "").strip()
    recovery_pin = str(payload.get("recovery_pin") or "").strip()
    new_password = str(payload.get("new_password") or "").strip()

    if not username:
        raise HTTPException(status_code=400, detail="Username is required.")
    if not recovery_pin:
        raise HTTPException(status_code=400, detail="Recovery PIN is required.")
    if len(new_password) < 4:
        raise HTTPException(status_code=400, detail="New password must be at least 4 characters.")

    # 1. Verify recovery PIN from DB
    record = await db.get_jellyfin_user(username)
    if not record or str(record.get("recovery_pin")).strip() != recovery_pin:
        raise HTTPException(status_code=400, detail="Invalid username or recovery PIN.")

    emby_base = (settings.emby_url or "http://localhost:8096").rstrip("/")
    headers = {
        "X-Emby-Token": api_key,
        "Authorization": f'MediaBrowser Token="{api_key}"',
        "Content-Type": "application/json",
        "Accept": "application/json",
    }

    async with aiohttp.ClientSession() as session:
        # 2. Find user in Jellyfin: GET /Users
        try:
            async with session.get(f"{emby_base}/Users", headers=headers, timeout=10) as resp:
                if resp.status != 200:
                    err_txt = await resp.text()
                    LOGGER.error(f"[Jellyfin API] Failed to list users {resp.status}: {err_txt}")
                    raise HTTPException(status_code=502, detail="Failed to communicate with Jellyfin/Emby server.")
                users = await resp.json()
        except asyncio.TimeoutError:
            raise HTTPException(status_code=504, detail="Media server timed out.")
        except Exception as e:
            if isinstance(e, HTTPException):
                raise e
            LOGGER.error(f"[Jellyfin API] Connection failed: {e}")
            raise HTTPException(status_code=502, detail=f"Could not connect to Jellyfin/Emby: {e}")

        target_user = None
        for u in users:
            if (u.get("Name") or "").strip().lower() == username.lower():
                target_user = u
                break

        if not target_user:
            raise HTTPException(status_code=404, detail="User not found in Jellyfin.")

        # Block resetting administrator passwords via this public portal
        if (target_user.get("Policy") or {}).get("IsAdministrator"):
            raise HTTPException(status_code=403, detail="Administrator passwords cannot be reset via this page.")

        user_id = target_user.get("Id")

        # 3. Update Password: POST /Users/{user_id}/Password
        pwd_url = f"{emby_base}/Users/{user_id}/Password"
        try:
            async with session.post(pwd_url, json={"NewPw": new_password, "ResetPassword": False}, headers=headers) as presp:
                if presp.status not in (200, 204):
                    err_txt = await presp.text()
                    LOGGER.error(f"[Jellyfin API] Password update failed {presp.status}: {err_txt}")
                    raise HTTPException(status_code=500, detail="Failed to update password in Jellyfin.")
        except Exception as pe:
            if isinstance(pe, HTTPException):
                raise pe
            LOGGER.error(f"[Jellyfin API] Error updating password: {pe}")
            raise HTTPException(status_code=500, detail="Error communicating with Jellyfin.")

    hostname = request.url.hostname or "localhost"
    login_url = settings.emby_public_url or f"http://{hostname}:8096"
    return {
        "status": "success",
        "username": username,
        "login_url": login_url,
    }


# =====================================================================
# Library Browser & Explorer API
# =====================================================================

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


# =====================================================================
# Jellyfin Config Backup & Restore (Dedicated GridFS DB)
# =====================================================================

@router.get("/api/jellyfin/backup/status")
async def jellyfin_backup_status_api(_: bool = Depends(require_auth)):
    from Backend.helper.jellyfin_backup import get_jellyfin_backup_status
    try:
        return await get_jellyfin_backup_status()
    except Exception as e:
        LOGGER.error(f"[JellyfinBackup] Status error: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/api/jellyfin/backup/create")
async def jellyfin_backup_create_api(
    payload: dict | None = None,
    _: bool = Depends(require_auth),
):
    from Backend.helper.jellyfin_backup import create_jellyfin_backup
    body = payload or {}
    uri = (body.get("jellyfin_database") or "").strip() or None
    cfg_dir = (body.get("jellyfin_config_dir") or "").strip() or None
    try:
        return await create_jellyfin_backup(uri=uri, config_dir=cfg_dir, upload_to_db=True)
    except (ValueError, FileNotFoundError) as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        LOGGER.error(f"[JellyfinBackup] Create error: {e}")
        raise HTTPException(status_code=500, detail=f"Backup failed: {str(e)}")


@router.get("/api/jellyfin/backup/download")
async def jellyfin_backup_download_api(
    snapshot_id: str | None = Query(None),
    live: bool = Query(False),
    _: bool = Depends(require_auth),
):
    from Backend.helper.jellyfin_backup import create_jellyfin_backup, download_jellyfin_backup
    try:
        if live or not SettingsManager.current().jellyfin_database:
            res = await create_jellyfin_backup(upload_to_db=False)
            filename, data_bytes = res["filename"], res["bytes"]
        else:
            filename, data_bytes = await download_jellyfin_backup(snapshot_id=snapshot_id)

        headers = {"Content-Disposition": f'attachment; filename="{filename}"'}
        return Response(content=data_bytes, media_type="application/gzip", headers=headers)
    except (ValueError, FileNotFoundError) as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        LOGGER.error(f"[JellyfinBackup] Download error: {e}")
        raise HTTPException(status_code=500, detail=f"Download failed: {str(e)}")


@router.post("/api/jellyfin/backup/restore")
async def jellyfin_backup_restore_api(
    payload: dict | None = None,
    _: bool = Depends(require_auth),
):
    from Backend.helper.jellyfin_backup import restore_jellyfin_backup
    body = payload or {}
    snapshot_id = (body.get("snapshot_id") or "").strip() or None
    force = bool(body.get("force", False))
    try:
        return await restore_jellyfin_backup(snapshot_id=snapshot_id, force=force)
    except RuntimeError as e:
        raise HTTPException(status_code=409, detail=str(e))
    except (ValueError, FileNotFoundError) as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        LOGGER.error(f"[JellyfinBackup] Restore error: {e}")
        raise HTTPException(status_code=500, detail=f"Restore failed: {str(e)}")


@router.delete("/api/jellyfin/backup/{snapshot_id}")
async def jellyfin_backup_delete_api(snapshot_id: str, _: bool = Depends(require_auth)):
    from Backend.helper.jellyfin_backup import delete_jellyfin_backup
    try:
        await delete_jellyfin_backup(snapshot_id)
        return {"status": "success"}
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        LOGGER.error(f"[JellyfinBackup] Delete error: {e}")
        raise HTTPException(status_code=500, detail=f"Delete failed: {str(e)}")



from __future__ import annotations

import json
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from sqlalchemy import desc, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_admin, get_current_user, record_audit
from app.core.database import get_db
from app.models.domain import ExperienceRule, OpportunityScan, User, utcnow
from app.schemas.api import AISettingsUpdate, ExperienceRuleUpdate
from app.services.opportunity_scan import ai, service

router = APIRouter(prefix="/api/opportunity-scan", tags=["opportunity-scan"])


@router.get("/latest")
async def latest_scan(db: AsyncSession = Depends(get_db), _user: User = Depends(get_current_user)):
    latest = await service.get_latest_scan(db)
    return {"item": latest}


@router.get("/history")
async def scan_history(
    limit: int = Query(default=30, ge=1, le=100),
    db: AsyncSession = Depends(get_db),
    _user: User = Depends(get_current_user),
):
    return {"items": await service.get_history(db, limit)}


@router.post("/run")
async def run_now(
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    owner = None if current_user.role == "admin" else current_user.id
    scan = await service.run_scan(db, trigger="manual", owner_user_id=owner)
    await record_audit(db, "RUN_OPPORTUNITY_SCAN", "opportunity_scan", str(scan.id),
                       f"Manual scan {scan.status}", current_user, request)
    await db.commit()
    latest = await service.get_latest_scan(db)
    return {"item": latest}


@router.get("/ai-settings")
async def read_ai_settings(db: AsyncSession = Depends(get_db), _user: User = Depends(get_current_admin)):
    return {"item": await service.serialize_ai_settings(db)}


@router.put("/ai-settings")
async def update_ai_settings(
    payload: AISettingsUpdate,
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_admin),
):
    # exclude_unset preserves "omitted means unchanged"; the schema's aliases
    # are camelCase while storage uses snake_case, so convert explicitly.
    raw = payload.model_dump(exclude_unset=True)
    values = {
        "enabled": raw.get("enabled"),
        "base_url": raw.get("base_url"),
        "model": raw.get("model"),
        "api_key": raw.get("api_key"),
        "clear_api_key": raw.get("clear_api_key"),
        "max_symbols": raw.get("max_symbols"),
        "timeout_sec": raw.get("timeout_sec"),
    }
    await service.save_ai_settings(db, {k: v for k, v in values.items() if k in raw})
    await record_audit(db, "UPDATE_AI_SETTINGS", "ai_settings", "default",
                       "Updated opportunity AI settings", current_user, request)
    await db.commit()
    return {"item": await service.serialize_ai_settings(db)}


@router.post("/ai-settings/test")
async def test_ai_settings(
    db: AsyncSession = Depends(get_db),
    _user: User = Depends(get_current_admin),
):
    from app.core.security import CredentialVault
    row = await service.get_ai_settings(db)
    if not row.base_url or not row.model:
        raise HTTPException(status_code=422, detail="AI base URL and model are required")
    key = CredentialVault().decrypt_string(row.api_key_encrypted) if row.api_key_encrypted else ""
    try:
        result = await ai.test_connection(base_url=row.base_url, model=row.model, api_key=key,
                                          timeout_sec=row.timeout_sec)
    except (ValueError, ai.AIError) as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    return result


@router.get("/experience-rules")
async def experience_rules(db: AsyncSession = Depends(get_db), _user: User = Depends(get_current_user)):
    rows = list((await db.scalars(select(ExperienceRule).order_by(
        desc(ExperienceRule.updated_at), desc(ExperienceRule.id)))).all())
    return {"items": [{
        "id": row.id, "text": row.text, "status": row.status,
        "evidence": json.loads(row.evidence_json) if row.evidence_json else None,
        "createdAt": row.created_at.isoformat() if row.created_at else None,
        "updatedAt": row.updated_at.isoformat() if row.updated_at else None,
    } for row in rows]}


@router.put("/experience-rules/{rule_id}")
async def update_experience_rule(
    rule_id: int,
    payload: ExperienceRuleUpdate,
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_admin),
):
    row = await db.get(ExperienceRule, rule_id)
    if not row:
        raise HTTPException(status_code=404, detail="Experience rule not found")
    row.status = payload.status
    row.updated_at = utcnow()
    await record_audit(db, "UPDATE_EXPERIENCE_RULE", "experience_rule", str(row.id),
                       f"Set rule {row.id} to {row.status}", current_user, request)
    await db.commit()
    return {"ok": True, "item": {"id": row.id, "status": row.status}}

from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from typing import Any

import httpx

from .ai import create_ai_client
from .config import Settings
from .content import ContentGenerationError, _apply_human_quality, _content_analysis, _generate, _provider_credentials, generate_image_for_draft
from .database import connect, save_analysis, save_draft
from .schemas import Problem

_IMAGE_EXECUTOR = ThreadPoolExecutor(max_workers=2, thread_name_prefix="content-image")


def _problem_from_row(row) -> Problem:
    return Problem(source=row["source"], external_id=row["external_id"], title=row["title"], url=row["url"], summary=row["summary"], body=row["body"], tags=json.loads(row["tags"]), score=int(row["score"]), comments=int(row["comments"]), published_at=datetime.fromisoformat(row["published_at"]) if row["published_at"] else None, discovered_at=datetime.fromisoformat(row["discovered_at"]), metadata=json.loads(row["metadata"]))


def _analyze_if_needed(settings, db, problem_id, problem):
    analyzed = _content_analysis(db, problem_id)
    if analyzed:
        if isinstance(analyzed, tuple):
            return analyzed
        return analyzed, "create"
    try:
        analysis = create_ai_client(settings).analyze(_problem_from_row(problem))
    except Exception as exc:
        raise ContentGenerationError(f"AI analysis failed before content generation: {exc}") from exc
    save_analysis(db, problem_id, analysis, "create")
    return analysis, "create"


def _queue_image(settings: Settings, draft_id: int, title: str, body: str, analysis) -> None:
    try:
        generate_image_for_draft(settings, draft_id, title, body, analysis)
    except Exception:
        # Image generation is deliberately non-blocking. The draft itself is already saved.
        pass


def generate_for_problem(settings: Settings, problem_id: int) -> dict[str, Any]:
    if not _provider_credentials(settings)[1]:
        raise ContentGenerationError(f"{settings.ai_provider.upper()} API key is not configured")
    db = connect(settings.database_url)
    try:
        problem = db.execute("SELECT * FROM problems WHERE id=?", (problem_id,)).fetchone()
        if problem is None:
            raise ContentGenerationError("research item was not found")
        existing = db.execute("SELECT id,status FROM content_drafts WHERE problem_id=? AND status!='rejected' LIMIT 1", (problem_id,)).fetchone()
        if existing:
            return {"generated": 0, "skipped": 1, "failed": 0, "reason": "draft already exists", "draft_id": int(existing["id"])}
        analysis, decision = _analyze_if_needed(settings, db, problem_id, problem)
        if decision == "discard":
            return {"generated": 0, "skipped": 1, "failed": 0, "reason": "AI analysis marked this item as discard"}
        with httpx.Client(timeout=settings.gemini_timeout_seconds) as client:
            draft = _apply_human_quality(client, settings, _generate(client, settings, _problem_from_row(problem), analysis))
        draft_id = save_draft(db, problem_id, "generic", draft.title, draft.body, draft.hashtags, draft.call_to_action, draft.confidence)
        image_queued = False
        if settings.image_enabled:
            _IMAGE_EXECUTOR.submit(_queue_image, settings, draft_id, draft.title, draft.body, analysis)
            image_queued = True
        return {"generated": 1, "skipped": 0, "failed": 0, "draft_id": draft_id, "image": None, "image_queued": image_queued}
    except httpx.HTTPError as exc:
        raise ContentGenerationError(f"content provider request failed: {exc}") from exc
    except (KeyError, TypeError, ValueError, json.JSONDecodeError) as exc:
        raise ContentGenerationError(f"content generation failed: {exc}") from exc
    finally:
        db.close()


def generate_from_intelligence(settings: Settings, limit: int = 10) -> dict[str, int]:
    if not _provider_credentials(settings)[1]:
        raise ContentGenerationError(f"{settings.ai_provider.upper()} API key is not configured")
    db = connect(settings.database_url)
    try:
        rows = db.execute("SELECT p.id FROM problems p LEFT JOIN ai_intelligence ai ON ai.problem_id=p.id LEFT JOIN problem_analyses pa ON pa.problem_id=p.id LEFT JOIN content_drafts d ON d.problem_id=p.id AND d.status!='rejected' WHERE d.id IS NULL AND (ai.problem_id IS NOT NULL OR pa.problem_id IS NOT NULL) ORDER BY COALESCE(ai.opportunity_score,0) DESC,COALESCE(ai.confidence,pa.confidence,0) DESC,p.discovered_at DESC LIMIT ?", (limit,)).fetchall()
        ids = [int(r["id"]) for r in rows]
    finally:
        db.close()
    result = {"generated": 0, "skipped": 0, "failed": 0, "images": 0, "images_queued": 0}
    for problem_id in ids:
        try:
            item = generate_for_problem(settings, problem_id)
            for key in ("generated", "skipped", "failed"):
                result[key] += int(item.get(key, 0))
            if item.get("image"):
                result["images"] += 1
            if item.get("image_queued"):
                result["images_queued"] += 1
        except ContentGenerationError:
            result["failed"] += 1
    return result

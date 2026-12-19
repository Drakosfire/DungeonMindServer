from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import HTMLResponse, StreamingResponse
from typing import Optional
from pydantic import BaseModel
from html import escape
import logging
import re
from threading import RLock
from ruleslawyer import buddy_evidence
from ruleslawyer.index_manifest import RulesIndexManifest
from ruleslawyer.ruleslawyer_helper import EmbeddingLoader, generate_bot_response_stream
from models.ruleslawyer_models import (
    RulesQueryRequest,
    RulebookRefreshRequest,
    SaveRuleRequest,
    UpdateSavedRuleRequest,
)
from dependencies import get_current_user, get_ruleslawyer_db
from routers.internal_auth import require_dungeonbuddy_internal_key
from security_limits.demo_quota import require_demo_quota_ruleslawyer
from security_limits.input_limits import (
    enforce_max_chars,
    MAX_CHAT_HISTORY_MESSAGES,
    MAX_CHAT_MESSAGE_CHARS,
    MAX_PROMPT_CHARS,
)
from firestore.firebase_config import db as firestore_db
from ruleslawyer.ruleslawyer_registry import RulesLawyerRegistry
from ruleslawyer.ruleslawyer_saved_rules import RulesLawyerSavedRulesRepository
from shared.generation import get_generation_client
import os
from pathlib import Path
from starlette.concurrency import run_in_threadpool

router = APIRouter()
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

# Get the base directory for ruleslawyer files
# __file__ is routers/ruleslawyer_router.py, so go up one level to DungeonMindServer, then into ruleslawyer/
DEFAULT_RULESLAWYER_DIR = Path(__file__).parent.parent / "ruleslawyer"
RULESLAWYER_DATA_DIR = Path(
    os.getenv("RULESLAWYER_DATA_DIR", str(DEFAULT_RULESLAWYER_DIR))
).resolve()

# Global variables for single embedding set
current_embeddings = None
current_pages_and_chunks = None
class EmbeddingRequest(BaseModel):
    embedding: str
    embeddings_file_path: str
    enhanced_json_path: str


def _strip_relative_prefix(relative_path: str) -> str:
    """Remove a single leading './' only — never use str.lstrip('./') (eats '../')."""
    raw = str(relative_path).strip()
    while raw.startswith("./"):
        raw = raw[2:]
    return raw


def _resolve_under_ruleslawyer_data_dir(relative_path: str) -> Path:
    """
    Resolve a caller-supplied relative path and prove it stays under RULESLAWYER_DATA_DIR.
    Rejects absolute paths and .. traversal (e.g. folder/../../outside.csv).
    """
    if not relative_path or not str(relative_path).strip():
        raise HTTPException(status_code=400, detail="Path is required")
    raw = _strip_relative_prefix(relative_path)
    if not raw or Path(raw).is_absolute() or raw.startswith("/") or raw.startswith("\\"):
        raise HTTPException(status_code=400, detail="Absolute paths are not allowed")
    # Join then resolve; is_relative_to catches traversal after symlink/.. normalization
    candidate = (RULESLAWYER_DATA_DIR / raw).resolve()
    if not candidate.is_relative_to(RULESLAWYER_DATA_DIR):
        raise HTTPException(
            status_code=400,
            detail="Path escapes Rules Lawyer data directory",
        )
    return candidate


def _to_chat_history_tuples(chat_history: list) -> list[tuple[str, str]]:
    tuples: list[tuple[str, str]] = []
    current_user_msg: str | None = None

    for turn in chat_history:
        role = getattr(turn, "role", None) or turn.get("role")
        content = getattr(turn, "content", None) or turn.get("content")
        if role == "user":
            current_user_msg = content
        elif role == "assistant" and current_user_msg is not None:
            tuples.append((current_user_msg, content))
            current_user_msg = None

    return tuples

class RulesLawyerService:
    def __init__(self):
        self.loader: Optional[EmbeddingLoader] = None
        self.active_rulebook_id: str | None = None
        self.loaders: dict[str, EmbeddingLoader] = {}
        self.editions: dict[str, str] = {}
        self.load_lock = RLock()
    
    def load_embeddings(self, embeddings_file_path: str, enhanced_json_path: str, rulebook_id: str | None = None, *, activate: bool = True) -> None:
        with self.load_lock:
            embeddings_resolved = _resolve_under_ruleslawyer_data_dir(embeddings_file_path)
            json_resolved = _resolve_under_ruleslawyer_data_dir(enhanced_json_path)
            if rulebook_id:
                manifest = RulesIndexManifest(RULESLAWYER_DATA_DIR)
                manifest.verify(rulebook_id, embeddings_resolved, json_resolved)
                edition = buddy_evidence.edition_id(rulebook_id, manifest.books[rulebook_id])
            loader = EmbeddingLoader(
                embeddings_file_path=str(embeddings_resolved),
                enhanced_json_path=str(json_resolved),
            )
            if rulebook_id:
                self.loaders[rulebook_id] = loader
                self.editions[rulebook_id] = edition
                if not activate:
                    return
                self.active_rulebook_id = rulebook_id
            self.loader = loader

    def get_loader(self, rulebook_id: str | None = None, *, activate: bool = True) -> EmbeddingLoader:
        with self.load_lock:
            if rulebook_id and (RULESLAWYER_DATA_DIR / "manifest.json").is_file():
                if rulebook_id not in self.loaders:
                    manifest = RulesIndexManifest(RULESLAWYER_DATA_DIR)
                    if rulebook_id not in manifest.books:
                        raise HTTPException(status_code=404, detail="Rulebook is unavailable")
                    self.load_embeddings(f"{rulebook_id}_embeddings.csv", f"{rulebook_id}.json", rulebook_id, activate=activate)
                if activate:
                    self.loader = self.loaders[rulebook_id]
                    self.active_rulebook_id = rulebook_id
                return self.loaders[rulebook_id]
            if not activate:
                raise HTTPException(404, detail="Published rulebook unavailable")
            if not self.loader:
                raise HTTPException(status_code=400, detail="No embeddings loaded")
            if rulebook_id and self.active_rulebook_id and rulebook_id != self.active_rulebook_id:
                raise HTTPException(status_code=409, detail="The requested rulebook is not loaded")
            return self.loader

# Create a single instance of the service
rules_lawyer_service = RulesLawyerService()


def get_ruleslawyer_registry(db=Depends(get_ruleslawyer_db)) -> RulesLawyerRegistry:
    return RulesLawyerRegistry(db)


def get_saved_rules_repo() -> RulesLawyerSavedRulesRepository:
    return RulesLawyerSavedRulesRepository(firestore_db)

# Health Check
@router.get("/health")
async def health():
    return {"status": "ok"}

# Status endpoint to check if embeddings are loaded
@router.get("/status")
async def get_status():
    """Check if embeddings are currently loaded."""
    return {
        "embeddingsLoaded": rules_lawyer_service.loader is not None,
        "activeRulebookId": rules_lawyer_service.active_rulebook_id
    }


@router.get("/rulebooks")
async def list_rulebooks(
    registry: RulesLawyerRegistry = Depends(get_ruleslawyer_registry),
):
    try:
        if (RULESLAWYER_DATA_DIR / "manifest.json").is_file():
            local = RulesIndexManifest(RULESLAWYER_DATA_DIR)
            return {"rulebooks": [
                {"id": book, "title": data["title"], "availabilityStatus": "available"}
                for book, data in local.books.items()
            ]}
        return {"rulebooks": registry.list_rulebooks()}
    except Exception as e:
        logger.error("❌ [RulesLawyer] Failed to list rulebooks", exc_info=True)
        raise HTTPException(status_code=500, detail="Unable to load rulebooks right now.") from e


@router.post(
    "/rulebooks/refresh",
    dependencies=[Depends(require_dungeonbuddy_internal_key)],
)
async def refresh_rulebooks(
    request: RulebookRefreshRequest,
    registry: RulesLawyerRegistry = Depends(get_ruleslawyer_registry),
):
    try:
        return registry.refresh_rulebooks(request.rulebookIds, request.reason)
    except Exception as e:
        logger.error("❌ [RulesLawyer] Failed to refresh rulebooks", exc_info=True)
        raise HTTPException(status_code=500, detail="Unable to refresh rulebooks right now.") from e


@router.get("/saved-rules")
async def list_saved_rules(
    repo: RulesLawyerSavedRulesRepository = Depends(get_saved_rules_repo),
    current_user=Depends(get_current_user)
):
    user_id = current_user.get("sub") if isinstance(current_user, dict) else getattr(current_user, "sub", None)
    if not user_id:
        raise HTTPException(status_code=401, detail="Not authenticated")
    try:
        return {"rules": repo.list_by_user(user_id)}
    except Exception as e:
        logger.error("❌ [RulesLawyer] Failed to list saved rules", exc_info=True)
        raise HTTPException(status_code=500, detail="Unable to load saved rules right now.") from e


@router.post("/saved-rules")
async def save_rule(
    request: SaveRuleRequest,
    repo: RulesLawyerSavedRulesRepository = Depends(get_saved_rules_repo),
    current_user=Depends(get_current_user)
):
    user_id = current_user.get("sub") if isinstance(current_user, dict) else getattr(current_user, "sub", None)
    if not user_id:
        raise HTTPException(status_code=401, detail="Not authenticated")
    try:
        return repo.save_rule(user_id, request.model_dump())
    except Exception as e:
        logger.error("❌ [RulesLawyer] Failed to save rule", exc_info=True)
        raise HTTPException(status_code=500, detail="Unable to save rule right now.") from e


@router.put("/saved-rules/{rule_id}")
async def update_rule(
    rule_id: str,
    request: UpdateSavedRuleRequest,
    repo: RulesLawyerSavedRulesRepository = Depends(get_saved_rules_repo),
    current_user=Depends(get_current_user),
):
    user_id = current_user.get("sub") if isinstance(current_user, dict) else getattr(current_user, "sub", None)
    if not user_id:
        raise HTTPException(status_code=401, detail="Not authenticated")

    payload = request.model_dump(exclude_none=True)
    if not payload:
        raise HTTPException(status_code=400, detail="No update fields provided")

    try:
        updated = repo.update_rule(user_id, rule_id, payload)
        if not updated:
            raise HTTPException(status_code=404, detail="Saved rule not found")
        return updated
    except HTTPException:
        raise
    except Exception as e:
        logger.error("❌ [RulesLawyer] Failed to update saved rule", exc_info=True)
        raise HTTPException(status_code=500, detail="Unable to update saved rule right now.") from e


@router.delete("/saved-rules/{rule_id}")
async def delete_rule(
    rule_id: str,
    repo: RulesLawyerSavedRulesRepository = Depends(get_saved_rules_repo),
    current_user=Depends(get_current_user),
):
    user_id = current_user.get("sub") if isinstance(current_user, dict) else getattr(current_user, "sub", None)
    if not user_id:
        raise HTTPException(status_code=401, detail="Not authenticated")

    try:
        deleted = repo.delete_rule(user_id, rule_id)
        if not deleted:
            raise HTTPException(status_code=404, detail="Saved rule not found")
        return {"success": True, "id": rule_id}
    except HTTPException:
        raise
    except Exception as e:
        logger.error("❌ [RulesLawyer] Failed to delete saved rule", exc_info=True)
        raise HTTPException(status_code=500, detail="Unable to delete saved rule right now.") from e

@router.post(
    "/loadembeddings",
    dependencies=[Depends(require_dungeonbuddy_internal_key)],
)
async def load_embedding(request: EmbeddingRequest):
    # Contain paths BEFORE EmbeddingLoader constructs SentenceTransformer (CPU/RAM).
    _resolve_under_ruleslawyer_data_dir(request.embeddings_file_path)
    _resolve_under_ruleslawyer_data_dir(request.enhanced_json_path)
    logger.info(
        "Loading embeddings rulebook=%s",
        request.embedding,
    )

    try:
        rules_lawyer_service.load_embeddings(
            embeddings_file_path=request.embeddings_file_path,
            enhanced_json_path=request.enhanced_json_path,
            rulebook_id=request.embedding,
        )
        logger.info("✅ [RulesLawyer] Embeddings loaded successfully")
        return {"message": "Embedding loaded successfully"}
    except HTTPException:
        raise
    except FileNotFoundError as e:
        logger.error("Embedding file not found under data dir")
        raise HTTPException(
            status_code=404,
            detail="Embedding file not found. Please verify rulebook data is available.",
        ) from e
    except Exception as e:
        logger.error("Error loading embeddings: %s", type(e).__name__, exc_info=True)
        raise HTTPException(
            status_code=500,
            detail="Failed to load embeddings. Please try again later.",
        ) from e

@router.get("/evidence/{rulebook_id}/{unit_id}", response_class=HTMLResponse)
async def open_evidence(rulebook_id: str, unit_id: str):
    manifest_path = RULESLAWYER_DATA_DIR / "manifest.json"
    if not re.fullmatch(r"[0-9a-f]{64}", unit_id) or not manifest_path.is_file():
        raise HTTPException(status_code=404, detail="Source evidence is unavailable")
    book = RulesIndexManifest(RULESLAWYER_DATA_DIR).books.get(rulebook_id)
    if not book or not book.get("source_sha256"):
        raise HTTPException(status_code=404, detail="Source evidence is unavailable")
    loader = await run_in_threadpool(rules_lawyer_service.get_loader, rulebook_id)
    position = loader.indices_by_id.get(unit_id)
    if position is None:
        raise HTTPException(status_code=404, detail="Source evidence is unavailable")
    passage = loader.pages_and_chunks[position]
    if passage.get("source_sha256") != book["source_sha256"]:
        raise HTTPException(status_code=404, detail="Source evidence is unavailable")
    title = escape(book["title"])
    heading = escape(str(passage.get("section", "")))
    printed = escape(str(passage.get("printed_page", "")))
    pdf = escape(str(passage.get("pdf_page", "")))
    text = escape(str(passage["content"]))
    return HTMLResponse(
        '<!doctype html><html lang="en"><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1">'
        f'<title>{title} — Source citation</title><main><h1>{title}</h1>'
        f'<h2>{heading}</h2><p>Printed page {printed} · PDF page {pdf}</p>'
        f'<pre style="white-space:pre-wrap">{text}</pre></main></html>',
        headers={"Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'"},
    )


@router.post("/query")
async def query_rules(
    request: RulesQueryRequest,
    _demo_quota=Depends(require_demo_quota_ruleslawyer),
):
    import time as time_module
    request_start_time = time_module.time()

    enforce_max_chars(request.message, field="message", limit=MAX_PROMPT_CHARS)
    if len(request.chatHistory or []) > MAX_CHAT_HISTORY_MESSAGES:
        raise HTTPException(
            status_code=422,
            detail=f"chatHistory cannot exceed {MAX_CHAT_HISTORY_MESSAGES} messages",
        )
    for i, msg in enumerate(request.chatHistory or []):
        content = getattr(msg, "content", None) or (msg.get("content") if isinstance(msg, dict) else "")
        if content:
            enforce_max_chars(str(content), field=f"chatHistory[{i}]", limit=MAX_CHAT_MESSAGE_CHARS)
    
    logger.info(f"🔵 [RulesLawyer] Query request received at {time_module.time()}: message_length={len(request.message)}, chat_history_length={len(request.chatHistory)}")
    
    try:
        loader_start_time = time_module.time()
        loader = await run_in_threadpool(rules_lawyer_service.get_loader, request.rulebookId)
        loader_duration = (time_module.time() - loader_start_time) * 1000
        logger.info(f"⏱️ [RulesLawyer] Loader retrieved in {loader_duration:.2f}ms")
        
        # Use streaming response - await async function to get generator
        chat_history = _to_chat_history_tuples(request.chatHistory)
        stream_generator, history = await generate_bot_response_stream(
            message=request.message,
            chat_history=chat_history,
            embeddings_loader=loader,
            client=get_generation_client(),
            request_start_time=request_start_time,
            rulebook_id=request.rulebookId
        )
        
        return StreamingResponse(
            stream_generator,
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no"
            }
        )
    except HTTPException as e:
        logger.warning(f"⚠️ [RulesLawyer] Query rejected: {e.detail}")
        raise
    except Exception as e:
        total_duration = (time_module.time() - request_start_time) * 1000
        logger.error(f"❌ [RulesLawyer] Error processing query after {total_duration:.2f}ms: {str(e)}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to process query")



@router.get("/internal/books", dependencies=[Depends(require_dungeonbuddy_internal_key)])
def buddy_books():
    try:
        return {"books": buddy_evidence.catalog(RulesIndexManifest(RULESLAWYER_DATA_DIR))}
    except Exception:
        raise HTTPException(503, "Published rulebooks unavailable") from None


@router.post("/internal/passages", dependencies=[Depends(require_dungeonbuddy_internal_key)])
def buddy_passages(query: buddy_evidence.EvidenceQuery):
    service = rules_lawyer_service
    with service.load_lock:
        books = buddy_books()["books"]
        if not any(book["book"] == query.book and book["edition"] == query.edition for book in books):
            raise HTTPException(409, "Refresh the published rulebooks")
        try:
            loader = service.get_loader(query.book, activate=False)
            if service.editions.get(query.book) != query.edition:
                raise ValueError("Index changed since worker startup")
        except Exception:
            raise HTTPException(503, "Published rulebook unavailable") from None
    try:
        return buddy_evidence.passages(loader, query)
    except Exception:
        raise HTTPException(503, "Rulebook search unavailable") from None

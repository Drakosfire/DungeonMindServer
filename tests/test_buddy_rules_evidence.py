from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient

from routers import ruleslawyer_router as routes


def test_buddy_reads_verified_edition_without_changing_public_selection(monkeypatch, tmp_path):
    app = FastAPI()
    app.include_router(routes.router)
    client = TestClient(app)
    monkeypatch.setenv("DUNGEONBUDDY_INTERNAL_API_KEY", "fixture")
    headers = {"X-DungeonBuddy-Internal-Key": "fixture"}
    service = routes.RulesLawyerService()
    service.active_rulebook_id = "original"
    service.loader = object()
    original = service.loader
    data = {"title": "Book", "metadata_sha256": "a"*64, "mpnet_index_sha256": "b"*64}
    manifest = SimpleNamespace(books={"new": data}, verify=lambda *args: None)
    monkeypatch.setattr(routes, "rules_lawyer_service", service)
    monkeypatch.setattr(routes, "RULESLAWYER_DATA_DIR", tmp_path)
    (tmp_path / "manifest.json").touch()
    monkeypatch.setattr(routes, "RulesIndexManifest", lambda root: manifest)
    chunks = [{"content": "A", "printed_page": "III"}, {"content": "A", "printed_page": "III"},
              {"content": "B"}, {"content": "C"*8193}]
    loader = SimpleNamespace(retrieve_relevant_resources=lambda text, count: [{"chunk": c} for c in chunks])
    monkeypatch.setattr(routes, "EmbeddingLoader", lambda **kwargs: loader)
    assert client.get("/internal/books").status_code == 401
    book = client.get("/internal/books", headers=headers).json()["books"][0]
    query = {"book": "new", "edition": book["edition"], "question": "How?"}
    path = "/internal/passages"
    assert client.post(path, json=query).status_code == 401
    def search(**updates):
        return client.post(path, headers=headers, json={**query, **updates})
    assert search(question=" ").status_code == 422
    assert search(book="other").status_code == 409
    assert search(edition="f"*64).status_code == 409
    hits = search().json()["passages"]
    assert [p["page"] for p in hits] == ["III", None]
    assert hits == search().json()["passages"]
    assert service.loader is original and service.active_rulebook_id == "original"
    assert service.get_loader("new") is loader
    assert service.loader is loader and service.active_rulebook_id == "new"
    data["metadata_sha256"] = "c"*64
    assert search().status_code == 409
    assert search(edition=routes.buddy_books()["books"][0]["edition"]).status_code == 503

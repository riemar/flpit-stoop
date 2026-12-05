from dataclasses import dataclass, field
from typing import Annotated

from flpit.stoop import Header, Query, Router, Stoop
from flpit.stoop.testing import TestServer


@dataclass
class Tag:
    tag_name: str


@dataclass
class Pet:
    pet_id: int
    pet_name: str
    tags: list[Tag] = field(default_factory=list)


def make_app() -> Stoop:
    app = Stoop(title="Pets", version="2.0.0", description="Pet store")
    pets = Router("/pets", tags=["pets"])

    @pets.get("/{pet_id:int}", summary="Fetch a pet")
    def get_pet(pet_id: int, verbose: bool = False,
                trace: Annotated[str | None, Header(description="trace id")] = None) -> Pet:
        """Returns one pet."""
        return Pet(pet_id, "rex")

    @pets.post("/", status_code=201)
    async def create_pet(pet: Pet) -> Pet:
        return pet

    @pets.get("/", deprecated=True)
    def list_pets(limit: Annotated[int, Query(description="max items")] = 10) -> list[Pet]:
        return []

    @pets.delete("/{pet_id:int}", status_code=204, responses={404: {"description": "Not found"}})
    def delete_pet(pet_id: int) -> None:
        return None

    @app.get("/hidden", include_in_schema=False)
    def hidden():
        return {}

    app.include_router(pets)
    return app


def test_openapi_document():
    with TestServer(make_app()) as test_server:
        client = test_server.create_client()
        response = client.get("/openapi.json")
        assert response.status_code == 200
        doc = response.json()
    assert doc["openapi"] == "3.1.0"
    assert doc["info"] == {"title": "Pets", "version": "2.0.0", "description": "Pet store"}
    assert set(doc["paths"]) == {"/pets/{pet_id}", "/pets"}
    get = doc["paths"]["/pets/{pet_id}"]["get"]
    assert get["summary"] == "Fetch a pet"
    assert get["description"] == "Returns one pet."
    assert get["tags"] == ["pets"]
    params = {p["name"]: p for p in get["parameters"]}
    assert params["pet_id"] == {"name": "pet_id", "in": "path", "required": True, "schema": {"type": "integer"}}
    assert params["verbose"]["required"] is False and params["verbose"]["schema"]["default"] is False
    assert params["trace"]["in"] == "header" and params["trace"]["description"] == "trace id"
    assert get["responses"]["200"]["content"]["application/json"]["schema"] == {"$ref": "#/components/schemas/Pet"}
    assert get["responses"]["400"]["content"]["application/problem+json"]["schema"] == {
        "$ref": "#/components/schemas/ValidationProblemDetails"}

    post = doc["paths"]["/pets"]["post"]
    assert post["requestBody"]["required"] is True
    assert post["requestBody"]["content"]["application/json"]["schema"] == {"$ref": "#/components/schemas/Pet"}
    assert "201" in post["responses"]

    listing = doc["paths"]["/pets"]["get"]
    assert listing["deprecated"] is True
    assert listing["responses"]["200"]["content"]["application/json"]["schema"] == {
        "type": "array", "items": {"$ref": "#/components/schemas/Pet"}}
    assert listing["parameters"][0]["description"] == "max items"

    delete = doc["paths"]["/pets/{pet_id}"]["delete"]
    assert "content" not in delete["responses"]["204"]
    assert delete["responses"]["404"] == {"description": "Not found"}

    schemas = doc["components"]["schemas"]
    # property names follow the flpit.json naming policy (camelCase)
    assert set(schemas["Pet"]["properties"]) == {"petId", "petName", "tags"}
    assert schemas["Pet"]["required"] == ["petId", "petName"]
    assert set(schemas["Tag"]["properties"]) == {"tagName"}
    assert schemas["ValidationProblemDetails"]["properties"]["errors"]["additionalProperties"] == {
        "type": "array", "items": {"type": "string"}}


def test_swagger_ui_page_and_disabling():
    with TestServer(make_app()) as test_server:
        client = test_server.create_client()
        response = client.get("/docs")
        assert response.status_code == 200
        assert response.headers["content-type"] == "text/html; charset=utf-8"
        assert "swagger-ui" in response.text and '"/openapi.json"' in response.text

    app = Stoop(openapi_url=None)
    with TestServer(app) as test_server:
        client = test_server.create_client()
        assert client.get("/openapi.json").status_code == 404
        assert client.get("/docs").status_code == 404


def test_restart_does_not_duplicate_openapi_routes():
    app = make_app()
    app.startup()
    app.shutdown()
    app.startup()
    assert sum(1 for r in app.routes if r.name == "openapi") == 1
    app.shutdown()

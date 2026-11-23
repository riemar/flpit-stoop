from dataclasses import dataclass

from flpit.stoop import PlainTextResponse, Stoop, Task


@dataclass
class Message:
    message_id: int
    text: str


def stoop_app() -> Stoop:
    app = Stoop(openapi_url=None)

    @app.get("/plaintext")
    def plaintext():
        return PlainTextResponse("Hello, World!")

    @app.get("/json")
    def json() -> Message:
        return Message(1, "Hello, World!")

    @app.get("/async")
    async def async_json() -> Message:
        await Task.yield_now()
        return Message(1, "Hello, World!")

    @app.get("/items/{item_id:int}")
    def item(item_id: int, q: str = "", limit: int = 10) -> Message:
        return Message(item_id, q * limit)

    return app


def fastapi_app():
    from fastapi import FastAPI
    from fastapi.responses import PlainTextResponse as FPlain
    from pydantic import BaseModel

    class FMessage(BaseModel):
        message_id: int
        text: str

    app = FastAPI(openapi_url=None)

    @app.get("/plaintext", response_class=FPlain)
    def plaintext():
        return "Hello, World!"

    @app.get("/json")
    def json() -> FMessage:
        return FMessage(message_id=1, text="Hello, World!")

    @app.get("/async")
    async def async_json() -> FMessage:
        return FMessage(message_id=1, text="Hello, World!")

    @app.get("/items/{item_id}")
    def item(item_id: int, q: str = "", limit: int = 10) -> FMessage:
        return FMessage(message_id=item_id, text=q * limit)

    return app


fastapi = None
try:
    fastapi = fastapi_app()
except ImportError:
    pass

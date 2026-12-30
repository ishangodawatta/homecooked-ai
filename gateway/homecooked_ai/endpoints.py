"""The endpoints passed through to a backend, one row each: how they differ."""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass

from .config import Recipe
from .errors import bad_request

TOO_DEEP = "Request body is nested too deeply."


class JsonBody:
    """A request body that is a JSON object.

    A reader for another kind of body needs the same constructor, `model`,
    `stream`, `content_type` (as sent to the backend) and `encode`.
    """

    content_type = "application/json"

    def __init__(self, raw: bytes, content_type: str):
        try:
            self.fields = json.loads(raw)
        except ValueError:
            raise bad_request("Request body is not valid JSON.") from None
        except RecursionError:
            raise bad_request(TOO_DEEP) from None
        if not isinstance(self.fields, dict):
            raise bad_request("Request body must be a JSON object.")
        self.model = self.fields.get("model")
        if not isinstance(self.model, str) or not self.model:
            raise bad_request("'model' is required.", "model")
        self.stream = bool(self.fields.get("stream"))

    def encode(self, model: str) -> bytes:
        """The body for the backend, with `model` in place of the caller's."""
        try:
            return json.dumps({**self.fields, "model": model}).encode()
        except RecursionError:  # writing can allow fewer levels than reading
            raise bad_request(TOO_DEEP) from None


def chat_recipe(body: dict, recipe: Recipe) -> None:
    if recipe.system_prompt:
        body["messages"] = [{"role": "system", "content": recipe.system_prompt},
                            *(body.get("messages") or [])]
    if recipe.schema is not None:
        body["response_format"] = {"type": "json_schema", "json_schema": {
            "name": recipe.name, "schema": recipe.schema, "strict": True}}


def responses_recipe(body: dict, recipe: Recipe) -> None:
    """The same in the Responses API's terms: instructions and text.format. The
    recipe's prompt comes first, as with Chat."""
    if recipe.system_prompt:
        given = body.get("instructions")
        body["instructions"] = (f"{recipe.system_prompt}\n\n{given}"
                                if isinstance(given, str) and given
                                else recipe.system_prompt)
    if recipe.schema is not None:
        text = body.get("text") if isinstance(body.get("text"), dict) else {}
        body["text"] = {**text, "format": {
            "type": "json_schema", "name": recipe.name,
            "schema": recipe.schema, "strict": True}}


@dataclass(frozen=True)
class Endpoint:
    path: str  # under /v1 here, and under the backend's base URL
    body: type = JsonBody  # reads the request and rewrites `model`
    # Applies a recipe to a JsonBody's fields. None: recipes are refused.
    recipe: Callable[[dict, Recipe], None] | None = None
    # Pass the answer on as it arrives: True always, False never (it is collected
    # first), None if the request's `stream` is true.
    relay: bool | None = None


CHAT = Endpoint("chat/completions", recipe=chat_recipe)
RESPONSES = Endpoint("responses", recipe=responses_recipe)

ENDPOINTS = (CHAT, RESPONSES)

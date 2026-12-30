"""Backends, model names and recipes, from config/config.toml or BACKEND_URL."""

from __future__ import annotations

import json
import os
import tomllib
from dataclasses import dataclass, field

from .settings import Settings


@dataclass
class Backend:
    name: str
    url: str
    concurrency: int
    api_key: str = ""
    # Filled by the health poll: whether GET /models answered, and what it listed.
    up: bool = False
    listed: list[str] = field(default_factory=list)
    # The kind of fault last logged by the health poll, until it changes.
    fault: type[Exception] | None = None


@dataclass(frozen=True)
class Model:
    name: str
    backend: str
    backend_model: str


@dataclass(frozen=True)
class Recipe:
    name: str
    model: str
    system_prompt: str | None = None
    schema: dict | None = None


@dataclass
class Resolved:
    backend: Backend
    backend_model: str
    recipe: Recipe | None = None


class ConfigError(ValueError):
    pass


@dataclass
class Config:
    backends: dict[str, Backend]
    models: dict[str, Model]  # by caller-facing name, aliases included
    recipes: dict[str, Recipe]
    configured: set[str]  # backends that have [[models]] entries

    @classmethod
    def load(cls, settings: Settings) -> "Config":
        path = settings.config_file
        if not path or not os.path.exists(path):
            backend = Backend("backend", settings.backend_url, settings.max_concurrency,
                              settings.backend_api_key)
            return cls({backend.name: backend}, {}, {}, set())
        with open(path, "rb") as f:
            data = tomllib.load(f)
        return cls.from_dict(data, settings, base_dir=os.path.dirname(path))

    @classmethod
    def from_dict(cls, data: dict, settings: Settings, base_dir: str = ".") -> "Config":
        backends: dict[str, Backend] = {}
        for item in data.get("backends") or []:
            name, url = item.get("name"), item.get("url")
            if not name or not url:
                raise ConfigError("every [[backends]] needs a name and a url")
            key_env = item.get("api_key_env")
            backends[name] = Backend(
                name, str(url).rstrip("/"), int(item.get("concurrency", settings.max_concurrency)),
                os.environ.get(key_env, "") if key_env else "",
            )
        if not backends:
            backends["backend"] = Backend("backend", settings.backend_url,
                                          settings.max_concurrency, settings.backend_api_key)
        models: dict[str, Model] = {}
        configured: set[str] = set()
        for item in data.get("models") or []:
            name, backend = item.get("name"), item.get("backend")
            if not name or backend not in backends:
                raise ConfigError(f"[[models]] {name!r} needs a name and a known backend")
            model = Model(name, backend, item.get("backend_model") or name)
            configured.add(backend)
            for alias in [name, *(item.get("aliases") or [])]:
                models[alias] = model
        recipes: dict[str, Recipe] = {}
        for item in data.get("recipes") or []:
            name, model = item.get("name"), item.get("model")
            if not name or not model:
                raise ConfigError("every [[recipes]] needs a name and a model")
            schema = item.get("schema")
            if item.get("schema_file"):
                with open(os.path.join(base_dir, item["schema_file"]), encoding="utf-8") as f:
                    schema = f.read()
            recipes[name] = Recipe(name, model, item.get("system_prompt"),
                                   json.loads(schema) if isinstance(schema, str) else schema)
        return cls(backends, models, recipes, configured)

    def resolve(self, name: str) -> Resolved | None:
        recipe = self.recipes.get(name)
        target = recipe.model if recipe else name
        model = self.models.get(target)
        if model:
            return Resolved(self.backends[model.backend], model.backend_model, recipe)
        for backend in self.backends.values():
            if backend.name not in self.configured and target in backend.listed:
                return Resolved(backend, target, recipe)
        return None

    def offered(self) -> list[tuple[str, str]]:
        """(caller-facing name, backend name) for every model, alias and recipe."""
        out = [(name, m.backend) for name, m in self.models.items()]
        for backend in self.backends.values():
            if backend.name not in self.configured:
                out += [(name, backend.name) for name in backend.listed]
        for name in self.recipes:
            resolved = self.resolve(name)
            if resolved:
                out.append((name, resolved.backend.name))
        return out

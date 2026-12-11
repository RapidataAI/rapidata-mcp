"""Task settings as the create tools take them, built from the name table the rapidata
SDK ships with its guides: each setting a guide names is a field of the tools it fits.
"""

from __future__ import annotations

import sys
from importlib import resources
from typing import Any, ClassVar

import rapidata
from pydantic import BaseModel, ConfigDict, Field, create_model

if sys.version_info >= (3, 11):
    import tomllib
else:
    import tomli as tomllib  # pyright: ignore[reportMissingImports]

_VALUE_TYPES: dict[str, type] = {"int": int, "float": float, "str": str}


class TaskSettings(BaseModel):
    """The settings of one job type; each field that is set becomes the SDK setting the
    name table names for it."""

    model_config = ConfigDict(extra="forbid")
    sdk_settings: ClassVar[dict[str, tuple[type, bool]]] = {}

    def build_sdk_settings(self) -> list[Any] | None:
        built = []
        for name, value in self:
            if value is None or value is False:
                continue
            setting, takes_value = self.sdk_settings[name]
            built.append(setting(value) if takes_value else setting())
        return built or None


class SettingsTable:
    """The name table's setting rows the MCP may show, as one model per job type."""

    def __init__(self, rows: dict[str, dict[str, Any]]) -> None:
        self._rows = {
            name: row for name, row in rows.items() if row.get("mcp") is not False
        }

    @classmethod
    def load(cls) -> SettingsTable:
        names = resources.files("rapidata") / "_skill_src" / "names.toml"
        return cls(tomllib.loads(names.read_text("utf-8"))["setting"])

    def build_model(self, task: str) -> type[TaskSettings]:
        fields: dict[str, Any] = {}
        sdk_settings: dict[str, tuple[type, bool]] = {}
        for name, row in self._rows.items():
            if task not in row["tasks"]:
                continue
            setting = getattr(rapidata, row["sdk"].split("(", 1)[0])
            value_type = _VALUE_TYPES[row["value"]] if "value" in row else bool
            fields[name] = (
                value_type | None,
                Field(
                    None,
                    ge=row.get("min"),
                    le=row.get("max"),
                    description=row["description"],
                ),
            )
            sdk_settings[name] = (setting, "value" in row)
        title = task.title().replace("_", "")
        model = create_model(f"{title}Settings", __base__=TaskSettings, **fields)
        model.sdk_settings = sdk_settings
        return model

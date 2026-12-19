"""Pydantic models for export and project operations."""

from __future__ import annotations

import math
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field, field_validator


class SetProjectInput(BaseModel):
    """Project activation parameters."""

    project_dir: Path
    pcb_file: Path | None = None
    sch_file: Path | None = None
    output_dir: Path | None = None


class ExportGerberInput(BaseModel):
    """Gerber export options."""

    output_subdir: str = Field(default="gerber", min_length=1, max_length=120)
    layers: list[str] = Field(default_factory=list)


class ExportBOMInput(BaseModel):
    """BOM export options."""

    format: Literal["csv", "xml"] = "csv"


class ExportNetlistInput(BaseModel):
    """Netlist export options."""

    format: Literal["kicad", "spice", "cadstar", "orcadpcb2"] = "kicad"


class ExportPdfInput(BaseModel):
    """PDF export options."""

    layers: list[str] = Field(default_factory=list)


class ExportRenderInput(BaseModel):
    """3D render export options."""

    output_file: str = Field(default="render.png", min_length=1, max_length=240)
    side: Literal["top", "bottom", "front", "back", "left", "right"] = "top"
    zoom: float = Field(default=1.0, gt=0.05, le=20.0)
    rotate: tuple[float, float, float] | None = None
    perspective: bool = False
    pan: tuple[float, float, float] | None = None
    pivot: tuple[float, float, float] | None = None
    width: int = Field(default=1600, ge=16, le=8192)
    height: int = Field(default=900, ge=16, le=8192)
    quality: Literal["basic", "high", "user", "job_settings"] = "basic"
    background: Literal["default", "transparent", "opaque"] = "default"
    floor: bool = False

    @field_validator("rotate", "pan", "pivot")
    @classmethod
    def _finite(cls, value: tuple[float, float, float] | None) -> tuple[float, float, float] | None:
        if value is not None and not all(math.isfinite(v) for v in value):
            raise ValueError("values must be finite numbers")
        return value

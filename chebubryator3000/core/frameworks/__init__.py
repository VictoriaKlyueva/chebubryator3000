"""Фреймворки (ADR-0005): манифест и его проверка, граф процедуры, реестр с установками, пресеты и встроенные наборы."""

from chebubryator3000.core.frameworks.graph import Graph, build_graph, structural_level
from chebubryator3000.core.frameworks.manifest import Bundle, ManifestError, Violation, load_bundle, render, trust_summary
from chebubryator3000.core.frameworks.presets import AGENCY_PRESETS, CONTROL_PRESETS, apply_preset, builtin_manifests
from chebubryator3000.core.frameworks.registry import EffectiveFramework, Framework, FrameworkRegistry, Installation, merge_manifests
from chebubryator3000.core.frameworks.validate import validate

__all__ = [
    "AGENCY_PRESETS",
    "CONTROL_PRESETS",
    "Bundle",
    "EffectiveFramework",
    "Framework",
    "FrameworkRegistry",
    "Graph",
    "Installation",
    "ManifestError",
    "Violation",
    "apply_preset",
    "build_graph",
    "builtin_manifests",
    "load_bundle",
    "merge_manifests",
    "render",
    "structural_level",
    "trust_summary",
    "validate",
]

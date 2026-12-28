# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
import importlib.util
from typing import Any
from pathlib import Path

from kirak.core.runtime import CONFIG_ONLY_IMPORT, config_only

_KIRAK_PKG = Path(__file__).resolve().parents[2]


def load_template(template_path) -> Any:
    """Dynamically load a template from a Python file. Accepts str or Path."""
    try:
        template_path = Path(template_path)
        if not template_path.exists():
            raise FileNotFoundError(f"Template not found: {template_path}")
        if config_only() and not template_path.resolve().is_relative_to(_KIRAK_PKG):
            raise PermissionError(f"The template {template_path.name} {CONFIG_ONLY_IMPORT}")

        # Use the full path as module name to avoid collisions between templates.
        module_name = f"kirak_template_{template_path.stem}_{abs(hash(str(template_path)))}"
        spec = importlib.util.spec_from_file_location(module_name, template_path)
        template_module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(template_module)

        if not hasattr(template_module, 'get_template'):
            raise AttributeError("Template file must have get_template function")

        return template_module.get_template
    except Exception as e:
        raise ValueError(f"Failed to load template: {str(e)}")

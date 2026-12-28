# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Validation of models.json configuration

The schema itself is kirak/schemas/models.schema.json (one model:
model.schema.json); the checks, including those a JSON Schema cannot express,
are in kirak/validation/models.py. This wrapper reports every problem. Validates
models.json at startup to catch configuration errors early before runtime
failures occur deep in operations.

Usage:
    from kirak.core.models_schema import validate_models_config

    models = json.loads(Path("models/models.json").read_text())
    is_valid, error_msg = validate_models_config(models)
    if not is_valid:
        logger.critical(error_msg)
        sys.exit(1)
"""
from typing import Tuple


def validate_models_config(models: dict, strict_access: bool = False) -> Tuple[bool, str]:
    """Validate models configuration against JSON schema.

    Args:
        models: The models dictionary loaded from models.json
        strict_access: When True, models without an access block cause a validation
                       failure. Mirrors the strict_access field in kirak.json.

    Returns:
        Tuple of (is_valid, error_message)
        - is_valid: True if validation passed, False otherwise
        - error_message: Empty string if valid; otherwise every problem, one per line
    """
    from kirak.validation.models import check_models

    problems = check_models(models, strict_access)
    if not problems:
        return True, ""
    return False, "\n".join(p.message for p in problems)

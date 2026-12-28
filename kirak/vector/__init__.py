# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
from .vector import Vector

__all__ = ["Vector"]

# Self-register with Kirak module registry
from kirak.kirak_instance import Kirak

Kirak.register_module("vector", lambda k: Vector(kirak_instance=k, auth=getattr(k, "auth", None)))

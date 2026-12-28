# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
from .scheduler import SchedulerModule as Scheduler

__all__ = ["Scheduler"]

# Self-register with Kirak module registry
from kirak.kirak_instance import Kirak

Kirak.register_module("scheduler", lambda k: Scheduler(db_pool=k.db, auth=k.auth, kirak_instance=k))

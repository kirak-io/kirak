# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Scheduler module and its built-in queue backends."""
from kirak.catalog.types import (
    BOOLEAN,
    INTEGER,
    HookEventSpec,
    ModuleSpec,
    ProviderKindSpec,
    EnvVarSpec,
    ProviderSpec,
    SecretSpec,
    SettingSpec,
)

DATABASE = ProviderSpec(
    type="database",
    summary="Queue in the app's own database. No extra install. At most one per project.",
    class_path="kirak.scheduler.backends.database:DatabaseBackend",
)
REDIS = ProviderSpec(
    type="redis",
    workers=("the redis client opens its own TCP connections; Workers allow only fetch() for outbound traffic; "
             "free instances have no Redis"),
    website="https://redis.io/",
    summary="Queue in Redis (sorted sets).",
    class_path="kirak.scheduler.backends.redis:RedisBackend",
    verifies="Connect and PING",
    pip_extra="scheduler-redis",
    install_check="redis",
    settings=(SettingSpec("redis_ssl", BOOLEAN, "Connect over TLS.", default=False),),
    secrets=(SecretSpec("url", "Redis URL. Default redis://localhost:6379.", required=False),),
)
RABBITMQ = ProviderSpec(
    type="rabbitmq",
    workers=("aio-pika opens its own TCP connections; Workers allow only fetch() for outbound traffic; "
             "free instances have no RabbitMQ"),
    website="https://www.rabbitmq.com/",
    summary="Queue in RabbitMQ. Loops mode only: no job records, job listing or cancel, or database schedules.",
    class_path="kirak.scheduler.backends.rabbitmq:RabbitMQBackend",
    verifies="Connect and open a channel",
    pip_extra="scheduler-rabbitmq",
    install_check="aio_pika",
    settings=(SettingSpec("consumer_timeout", INTEGER, "The broker's consumer_timeout in seconds. Jobs on "
                                                       "this provider are stopped 60 s before it, if that is "
                                                       "below job_timeout.", default=1800),),
    secrets=(SecretSpec("url", "AMQP URL. Default amqp://guest:guest@localhost/.", required=False),),
)

PROVIDERS = {spec.type: spec for spec in (DATABASE, REDIS, RABBITMQ)}

MODULE = ModuleSpec(
    name="scheduler",
    summary="Background jobs and recurring tasks: enqueue, delay, retry with backoff, several queues "
            "and queue backends.",
    manifest_section="scheduler",
    env_vars=(
        EnvVarSpec("KIRAK_SCHEDULER_TICK_TOKEN",
                   "Shared secret for POST /_kirak/scheduler/tick in tick mode, sent in the "
                   "X-Kirak-Tick-Token header. Unset: the route answers 404, so in tick mode no job runs.",
                   required_when=("scheduler.mode", "tick")),
    ),
    models_file="scheduler/scheduler_models.json",
    hook_model="scheduler_jobs",
    extra_hook_events=(
        HookEventSpec("before_enqueue", fires="before a job is queued",
                      receives="the job (task, payload, queue, priority, run_at, max_retries, provider) "
                               "in a result envelope; changes are queued, except to task and provider"),
        HookEventSpec("after_enqueue", fires="after a job is queued", receives="the enqueue result envelope"),
        HookEventSpec("before_job", fires="in the worker, before the task runs",
                      receives="the job payload; the returned payload is what the task gets"),
        HookEventSpec("after_job", fires="in the worker, after the task succeeded", receives="the job payload"),
        HookEventSpec("on_job_failure", fires="in the worker, after the task raised",
                      receives="{\"job\": the job's fields, \"error\": the error message}"),
    ),
    provider_kinds=(
        ProviderKindSpec(
            name="",
            registry_kind="scheduler",
            manifest_path="scheduler",
            env_prefix="KIRAK_SCHEDULER",
            providers=tuple(PROVIDERS.values()),
        ),
    ),
    api_notes=(
        "Every route needs an admin or system caller.",
    ),
    system_api=True,
)

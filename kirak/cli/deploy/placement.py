# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Where a new instance runs: the --type flags, Studio's options for them and what each costs.
Without --type, Studio decides or the user chooses there: the CLI never asks."""
from __future__ import annotations

from typing import Any, Dict, List, Optional, Tuple

from kirak.cli.deploy.constants import STUDIO_URL
from kirak.core.problems import Problem, error

# --type: Studio's targets one to one, except own-cloud, which Studio calls byoc
TYPE_EDGE = "edge"
TYPE_ESSENTIAL = "essential"
TYPE_ELASTIC = "elastic"
TYPE_DEDICATED = "dedicated"  # a dedicated server, bought by size
TYPE_OWN_CLOUD = "own-cloud"  # an instance in the customer's own cloud, made with their credentials
TYPES = (TYPE_EDGE, TYPE_ESSENTIAL, TYPE_ELASTIC, TYPE_DEDICATED, TYPE_OWN_CLOUD)
TARGET_BYOC = "byoc"

BAD_HOST = "BAD_HOST"
# Studio's cost of a type that is bought; what it calls free (Edge) or included costs nothing
COST_EXTRA = "extra"

NAMES = {TYPE_DEDICATED: "Dedicated server", TYPE_OWN_CLOUD: "Own cloud"}
BYOC_NOTE = "Your cloud account bills it, not Kirak."

Choice = Tuple[Optional[str], Optional[str], Optional[str], Optional[str]]  # (--type, size, cloud, region)


def studio_target(instance_type: str) -> str:
    """The target Studio is sent for a --type."""
    return TARGET_BYOC if instance_type == TYPE_OWN_CLOUD else instance_type


def type_of(target: str) -> str:
    """The --type of one of Studio's targets."""
    return TYPE_OWN_CLOUD if target == TARGET_BYOC else target


def shown(options: Dict[str, Any]) -> Dict[str, Any]:
    """Studio's options as the user gets them: each place with the --type that deploys to it."""
    rows = [{**option, "type": type_of(option["target"])} for option in options["targets"]]
    extra: Dict[str, Any] = {}
    if options.get("dedicated"):
        extra["dedicated"] = {**options["dedicated"], "type": TYPE_DEDICATED}
    if options.get("byoc"):
        extra["byoc"] = {**options["byoc"], "type": TYPE_OWN_CLOUD}
    return {**options, "targets": rows, **extra}


def type_name(option: Dict[str, Any]) -> str:
    """An Edge, Essential or Elastic option's name, as Studio's plan names it."""
    return option.get("name") or option["target"].title()


def check(instance_type: Optional[str], size: Optional[str], cloud: Optional[str] = None,
          region: Optional[str] = None) -> Optional[Problem]:
    """What is wrong with --type, --size, --cloud and --region, or None. Studio checks the same rules again, and knows
    which clouds there are and which sizes and regions each offers."""
    if instance_type is None:
        if size or cloud or region:
            return error(BAD_HOST, "--size, --cloud and --region go with --type")
        return None
    if instance_type not in TYPES:
        return error(BAD_HOST, f"--type must be one of {', '.join(TYPES)}")
    if instance_type == TYPE_OWN_CLOUD:
        if not cloud:
            return error(BAD_HOST, "--type own-cloud needs --cloud NAME. `kirak deploy --options` lists the clouds")
        return None
    if cloud or region:
        return error(BAD_HOST, "--cloud and --region are only for --type own-cloud")
    if instance_type == TYPE_DEDICATED and not size:
        return error(BAD_HOST, "--type dedicated needs --size. `kirak deploy --options` lists the sizes")
    if size and instance_type != TYPE_DEDICATED:
        return error(BAD_HOST, "--size is only for --type dedicated (the server's size) or --type own-cloud "
                               "(the instance type in your cloud)")
    return None


def clouds(options: Dict[str, Any]) -> List[Dict[str, Any]]:
    return (options.get("byoc") or {}).get("clouds") or []


def size_flag(size: Dict[str, Any]) -> str:
    """The --size of a dedicated server: Kirak's size name (`large`), never the provider's code."""
    return (size.get("name") or size["size"]).lower()


def upgrade_url(options: Dict[str, Any]) -> Optional[str]:
    """Studio's page where the plan is upgraded, from the first unavailable row that names it."""
    rows = [*options["targets"], options.get("byoc") or {}]
    urls = [row["url"] for row in rows if not row.get("available") and row.get("url")]
    return urls[0] if urls else None


def number(value: Any) -> str:
    try:
        as_float = float(value)
    except (TypeError, ValueError):
        return str(value)
    return str(int(as_float)) if as_float == int(as_float) else str(as_float)


def specs_text(size: Dict[str, Any]) -> str:
    return f"{number(size['cores'])} vCPU, {number(size['memory_gb'])} GB RAM, {number(size['disk_gb'])} GB disk"


def header(options: Dict[str, Any]) -> str:
    """The account's plan and its free included instances, "" when Studio does not name the plan."""
    plan = options.get("plan") or {}
    if not plan.get("display_name"):
        return ""
    text = f"{plan['display_name']} plan"
    slots = options.get("instances") or {}
    if slots.get("included") is None:
        return text
    free = max(slots["included"] - (slots.get("used") or 0), 0)
    return f"{text}: {free} included instance{'' if free == 1 else 's'} free"


def limits_text(option: Dict[str, Any]) -> str:
    """An Edge instance's own limits, "" when Studio sends none."""
    limits = option.get("limits") or {}
    parts = []
    if limits.get("requests_per_day"):
        parts.append(f"{limits['requests_per_day']:,} requests a day")
    if limits.get("db_size_bytes"):
        parts.append(f"a {limits['db_size_bytes'] // (1024 * 1024)} MB database")
    return f"up to {', '.join(parts)}" if parts else ""


def rule_text(option: Dict[str, Any]) -> str:
    """Essential is paused at its allowance, Elastic is billed past it; Edge has neither."""
    if option["target"] == TYPE_EDGE:
        return ""
    if option.get("past_allowance") == "bill":
        return "usage past the allowance billed, never paused"
    return "paused at its monthly allowance"


def included_first(options: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """D1: what costs nothing first, extras after; Studio's order otherwise."""
    return sorted(options, key=lambda option: option["cost"] == COST_EXTRA)


def type_detail(option: Dict[str, Any]) -> str:
    """An available Edge, Essential or Elastic type as --options shows it: what it costs and its rule."""
    cost = "Available" if option["cost"] != COST_EXTRA else f"${option['price']}/month, bought in Kirak Studio"
    rule = rule_text(option) or limits_text(option)
    return f"{cost}, {rule}" if rule else cost


def sizes(options: Dict[str, Any]) -> List[Dict[str, Any]]:
    return (options.get("dedicated") or {}).get("sizes") or []


def render_options(options: Dict[str, Any], cloud: Optional[str] = None) -> str:
    """The places this account can deploy a new instance to, as `kirak deploy --options` prints them: what costs nothing
    first, each with the flags that pick it, then what is not available. With `cloud`
    (--options --cloud NAME), that cloud's regions and sizes follow."""
    plan = header(options)
    lines = [f"Where a new instance can run ({plan}):" if plan else "Where a new instance can run:", ""]
    available = included_first([option for option in options["targets"] if option["available"]])
    rows = [("Type", "Flags", "Cost")]
    rows.extend((type_name(option), f"--type {option['target']}", type_detail(option)) for option in available)
    rows.extend((f"{NAMES[TYPE_DEDICATED]} {size['name']}", f"--type {TYPE_DEDICATED} --size {size_flag(size)}",
                 f"${size['price']}/month, bought in Kirak Studio: {specs_text(size)}")
                for size in sizes(options))
    byoc = options.get("byoc") or {}
    own = clouds(options) if byoc.get("available") else []
    rows.extend((f"{NAMES[TYPE_OWN_CLOUD]}: {entry['name']}", f"--type {TYPE_OWN_CLOUD} --cloud {entry['cloud']}",
                 "Billed by your cloud account") for entry in own)
    unavailable = [(type_name(option), "-", not_available(option.get("reason")))
                   for option in options["targets"] if not option["available"]]
    if byoc and not byoc.get("available"):
        unavailable.append((NAMES[TYPE_OWN_CLOUD], "-", not_available(byoc.get("reason"))))
    lines.extend(_columns(rows + unavailable))
    if unavailable:
        lines.extend(["", f"More instances: upgrade your plan or buy one in Kirak Studio, "
                          f"{upgrade_url(options) or STUDIO_URL}"])
    asked = next((entry for entry in own if entry["cloud"] == cloud), None)
    if asked is not None:
        lines.extend(["", *_cloud_details(asked)])
    elif own:
        lines.extend(["", "A cloud's regions and sizes: kirak deploy --options --cloud NAME "
                          "[--region REGION]"])
    return "\n".join(lines)


def _columns(rows: List[Tuple[str, ...]]) -> List[str]:
    """Rows as columns two spaces apart, indented; the last column is not padded."""
    widths = [max(len(row[index]) for row in rows) for index in range(len(rows[0]) - 1)]
    return ["  " + "  ".join([*(cell.ljust(width) for cell, width in zip(row, widths)), row[-1]]).rstrip()
            for row in rows]


def not_available(reason: Optional[str]) -> str:
    return f"not available. {reason or ''}".rstrip()


def _cloud_details(cloud: Dict[str, Any]) -> List[str]:
    """One cloud's regions and sizes (--options --cloud NAME), each default marked: the names are the
    user's own cloud's, which --region and --size take."""
    sizes_label = f"Sizes in {cloud['sizes_region']}" if cloud.get("sizes_region") else "Usual sizes"
    rows = [("Credentials", "added in Kirak Studio"),
            ("Regions", _listed(cloud["regions"], "region", cloud["default_region"])),
            (sizes_label, _listed(cloud["sizes"], "size", cloud["default_size"]))]
    title = f"{NAMES[TYPE_OWN_CLOUD]}: {cloud['name']} (--type {TYPE_OWN_CLOUD} --cloud {cloud['cloud']})."
    return [f"{title} {BYOC_NOTE}", *_columns(rows)]


def _listed(items: List[Dict[str, Any]], key: str, default: str) -> str:
    """Regions or sizes as `code (name)`, the default one marked."""
    return ", ".join(f"{item[key]} ({item['name']}{', default' if item[key] == default else ''})" for item in items)

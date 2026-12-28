# Tenant rules the access block cannot declare: a limit on company creation, and
# "owners change any task of their company, members only their own".
from kirak import PermissionDenied
from kirak.core.context import get_user_context

MAX_OWNED_COMPANIES = 3


def _tenant_ids(caller, role):
    """The ids of the caller's companies where their membership role is role."""
    return [m["tenant_id"] for m in caller.get("tenant_memberships") or [] if m["role"] == role]


def register(kirak):
    """Registers the hooks; called from src/__init__.py."""

    @kirak.on("companies").hook("before_create")
    async def limit_owned_companies(payload):
        caller = get_user_context()
        if caller is None:  # system: provisioning and admin tools
            return payload
        if len(_tenant_ids(caller, "owner")) >= MAX_OWNED_COMPANIES:
            raise PermissionDenied(f"You can own at most {MAX_OWNED_COMPANIES} companies")
        return payload

    async def owners_or_own_tasks(payload):
        caller = get_user_context()
        if caller is None:  # system
            return payload
        # The rows this write would reach that the caller may not change: tasks of a
        # company where they are not an owner, owned by someone else. exists runs as
        # the caller, so it already sees only the caller's companies.
        others = {**(payload.get("where") or {}), "owner_id__ne": caller["user_id"]}
        owned = _tenant_ids(caller, "owner")
        if owned:
            others["company_id__not_in"] = owned
        if (await kirak.exists("tasks", others))["data"]["exists"]:
            raise PermissionDenied("Members change only their own tasks")
        return payload

    kirak.on("tasks").hook("before_update")(owners_or_own_tasks)
    kirak.on("tasks").hook("before_destroy")(owners_or_own_tasks)

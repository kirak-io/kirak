# Membership management. Users cannot write auth_tenant_members, so these run as
# system after checking the caller. The routes in main.py call them.
from kirak import NotFoundError, PermissionDenied
from kirak.core.context import as_system

MEMBERS = "auth_tenant_members"


async def _require_owner(kirak, caller_id, company_id):
    # Read as the caller: only rows of the caller's own companies come back.
    mine = await kirak.fetch(MEMBERS, {"tenant_id": company_id, "user_id": caller_id})
    if not mine["data"] or mine["data"][0]["role"] != "owner":
        raise PermissionDenied("Only an owner of the company manages its members")


async def add_member(kirak, caller_id, company_id, user_id, role):
    await _require_owner(kirak, caller_id, company_id)
    with as_system():
        return await kirak.create(MEMBERS, {"tenant_id": company_id, "user_id": user_id, "role": role})


async def remove_member(kirak, caller_id, company_id, user_id):
    await _require_owner(kirak, caller_id, company_id)
    with as_system():
        return await kirak.destroy(MEMBERS, {"tenant_id": company_id, "user_id": user_id})


async def leave_company(kirak, caller_id, company_id):
    with as_system():
        return await kirak.destroy(MEMBERS, {"tenant_id": company_id, "user_id": caller_id})


async def set_default_company(kirak, caller_id, company_id):
    # One default per user: clear the old one and set the new one in one transaction.
    @kirak.transaction()
    async def switch():
        with as_system():
            await kirak.update(MEMBERS, {"user_id": caller_id, "is_default": True}, {"is_default": False})
            result = await kirak.update(MEMBERS, {"user_id": caller_id, "tenant_id": company_id},
                                        {"is_default": True})
        if not result["data"]["updated_count"]:
            raise NotFoundError("You are not a member of this company")
        return result

    return await switch()

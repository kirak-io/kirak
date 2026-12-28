"""
Tenant Scoping - Companies, Projects and Tasks

Each company is a tenant. Core keeps the membership table (auth_tenant_members),
looks up the caller's companies on every call, and limits every access rule but
system's to rows of those companies: on REST, GraphQL and the Python facade.

Models directory: ./models/
  companies.json -- the tenant table; whoever creates a company becomes its owner
  projects.json  -- a company's projects, names unique per company
  tasks.json     -- a project's tasks; a task takes its company from its project

Python: ./src/
  hooks.py   -- at most three companies per owner; members change only their own tasks
  members.py -- add, remove and leave members, set the default company (run as system)

The routes below are the member management the app exposes: Core ships no
invitation flow, and users cannot write memberships themselves.
"""

from dotenv import load_dotenv
load_dotenv()

from fastapi import Depends, Request
from pydantic import BaseModel

from kirak import create_kirak_app
from kirak.auth.caller import requires

from src import members, register

app = create_kirak_app(
    models_path="./models/",
    on_kirak_ready=register,
)
# kirak.auth.requires("User"): 401 without a credential, 403 for a guest
signed_in = Depends(requires("User"))


class NewMember(BaseModel):
    user_id: str
    role: str = "member"


@app.post("/companies/{company_id}/members", tags=["Members"], summary="Add a member (owners only)")
async def add_member(company_id: str, body: NewMember, request: Request, caller: dict = signed_in):
    return await members.add_member(request.app.state.kirak, caller["user_id"], company_id, body.user_id, body.role)


@app.delete("/companies/{company_id}/members/{user_id}", tags=["Members"], summary="Remove a member (owners only)")
async def remove_member(company_id: str, user_id: str, request: Request, caller: dict = signed_in):
    return await members.remove_member(request.app.state.kirak, caller["user_id"], company_id, user_id)


@app.post("/companies/{company_id}/leave", tags=["Members"], summary="Leave a company")
async def leave_company(company_id: str, request: Request, caller: dict = signed_in):
    return await members.leave_company(request.app.state.kirak, caller["user_id"], company_id)


@app.post("/companies/{company_id}/default", tags=["Members"], summary="Make a company the default for new rows")
async def set_default_company(company_id: str, request: Request, caller: dict = signed_in):
    return await members.set_default_company(request.app.state.kirak, caller["user_id"], company_id)


if __name__ == "__main__":
    import uvicorn

    uvicorn.run("main:app", host="0.0.0.0", port=8000, reload=True)

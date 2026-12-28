# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
from fastapi.templating import Jinja2Templates
from pathlib import Path

AUTH_DIR = Path(__file__).parent.parent
templates = Jinja2Templates(directory=str(AUTH_DIR / "templates"))

async def _forgot_password(auth, model_name: str, params: dict, current_user=None):
    request = params.get("request")
    return templates.TemplateResponse(request, "forgot_password.html", {
        "page_title": "Forgot Password",
        "logo": auth.kirak.manifest.branding.logo,
        "login_url": auth.kirak.manifest.branding.login_url,
        "auth_path": auth.mount_path,
    })

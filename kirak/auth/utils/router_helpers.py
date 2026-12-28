# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""
Router helper functions for extracting request data
"""
from typing import Dict, Any, Optional
from fastapi import Request


def extract_client_info(request: Request) -> Dict[str, Optional[str]]:
    """
    Extract client information from request
    
    Args:
        request: FastAPI Request object
        
    Returns:
        Dictionary with ip_address and user_agent
    """
    return {
        "ip_address": request.client.host if request.client else None,
        "user_agent": request.headers.get("user-agent")
    }


def build_social_login_params(provider: str, request: Request) -> Dict[str, Any]:
    """
    Build parameters for social login operation
    
    Args:
        provider: Social provider name
        request: FastAPI Request object
        
    Returns:
        Parameters dictionary for social login
    """
    return {"provider": provider}


def build_social_callback_params(
    provider: str,
    code: str,
    state: Optional[str],
    request: Request
) -> Dict[str, Any]:
    """
    Build parameters for social callback operation
    
    Args:
        provider: Social provider name
        code: Authorization code from provider
        state: State token for CSRF validation
        request: FastAPI Request object
        
    Returns:
        Parameters dictionary for social callback
    """
    client_info = extract_client_info(request)
    return {
        "provider": provider,
        "code": code,
        "state": state,
        **client_info
    }

def build_social_mobile_params(
    provider: str,
    request: Request,
    payload: dict
) -> Dict[str, Any]:
    """
    Build parameters for social mobile authentication
    
    Args:
        provider: Social provider name (google, apple, facebook, etc.)
        request: FastAPI Request object
        payload: Request body with the token the mobile SDK returned

    Expected payload fields:
        - access_token or id_token: str (required) - The provider's token; the
          user's identity is taken from it, never from the body
        - nonce: str (optional) - The raw nonce behind the ID token's nonce claim
        - first_name, last_name: str (optional) - Used by Apple, which sends the
          name only to the app
        - device_token: str (optional) - Push token of the device

    Returns:
        Parameters dictionary for mobile social auth
    """
    client_info = extract_client_info(request)

    return {
        "provider": provider,
        "access_token": payload.get("access_token"),
        "id_token": payload.get("id_token"),
        "nonce": payload.get("nonce"),
        "code": payload.get("code"),
        "code_verifier": payload.get("code_verifier"),
        "redirect_uri": payload.get("redirect_uri"),
        "first_name": payload.get("first_name"),
        "last_name": payload.get("last_name"),
        "device_token": payload.get("device_token"),
        **client_info  # Automatically adds ip_address and user_agent
    }
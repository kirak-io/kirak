# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""
Validation utility functions for authentication
"""
import re
import uuid
from typing import Any, Dict, Tuple

from kirak.core.exceptions import ValidationError


# Email regex pattern
EMAIL_REGEX = re.compile(r"^[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}$")
# ITU-T E.164: "+", a country code that does not start with 0, at most 15 digits in all.
E164_REGEX = re.compile(r"^\+[1-9]\d{7,14}$")
PHONE_SEPARATORS = re.compile(r"[\s\-.()]")


def string_param(payload: Dict[str, Any], key: str) -> str:
    """The string at payload[key] as sent (passwords keep their spaces); "" when absent or null.

    A value of any other type is a 400, not an AttributeError (500) at the first string method.
    """
    value = payload.get(key)
    if value is None:
        return ""
    if not isinstance(value, str):
        raise ValidationError(f"{key} must be a string")
    return value


def text_param(payload: Dict[str, Any], key: str) -> str:
    """The stripped string at payload[key]; "" when absent or null. Other types are a 400."""
    return string_param(payload, key).strip()


def id_value(value: Any, key: str) -> str:
    """A row id (a UUID) in its canonical form. Anything else is a 400, not a database error."""
    try:
        return str(uuid.UUID(str(value).strip()))
    except ValueError:
        raise ValidationError(f"{key} must be a UUID") from None


def phone_param(payload: Dict[str, Any], key: str = "phone_number") -> str:
    """The phone number at payload[key] in E.164 form ("+14155552671"); "" when absent or null.

    Spaces, dashes, dots and brackets are dropped, so one phone is one account and one rate
    limit however it is typed. Anything else that is not E.164 is a 400.
    """
    phone = PHONE_SEPARATORS.sub("", text_param(payload, key))
    if phone and not E164_REGEX.match(phone):
        raise ValidationError(f"{key} must be in international format, e.g. +14155552671")
    return phone


def validate_email(email: str) -> Tuple[bool, str]:
    """
    Validate email format
    
    Args:
        email: Email address to validate
        
    Returns:
        Tuple of (is_valid, error_message)
    """
    if not email:
        return False, "Email is required"
    
    if not EMAIL_REGEX.match(email):
        return False, "Invalid email format"
    
    return True, ""


def validate_name(name: str, field_name: str = "Name", min_length: int = 1, max_length: int = 50) -> Tuple[bool, str]:
    """
    Validate name field
    
    Args:
        name: Name to validate
        field_name: Name of the field for error messages
        min_length: Minimum name length
        max_length: Maximum name length
        
    Returns:
        Tuple of (is_valid, error_message)
    """
    if not name:
        return True, ""  # Optional field
    
    if len(name) < min_length:
        return False, f"{field_name} must be at least {min_length} character(s)"
    
    if len(name) > max_length:
        return False, f"{field_name} must not exceed {max_length} characters"
    
    # Check for valid characters (letters, spaces, hyphens, apostrophes)
    if not re.match(r"^[a-zA-Z\s'-]+$", name):
        return False, f"{field_name} contains invalid characters"
    
    return True, ""


def validate_phone(phone: str) -> Tuple[bool, str]:
    """
    Validate phone number format
    
    Args:
        phone: Phone number to validate
        
    Returns:
        Tuple of (is_valid, error_message)
    """
    if not phone:
        return True, ""  # Optional field
    
    # Remove common separators
    cleaned_phone = re.sub(r'[\s\-\(\)\+]', '', phone)
    
    # Check if it's numeric and has valid length (10-15 digits)
    if not cleaned_phone.isdigit():
        return False, "Phone number must contain only digits"
    
    if len(cleaned_phone) < 10 or len(cleaned_phone) > 15:
        return False, "Phone number must be between 10 and 15 digits"
    
    return True, ""


def validate_role(role: str, allowed_roles: list = None) -> Tuple[bool, str]:
    """
    Validate user role
    
    Args:
        role: Role to validate
        allowed_roles: List of allowed roles (default: ['customer', 'admin', 'user'])
        
    Returns:
        Tuple of (is_valid, error_message)
    """
    if allowed_roles is None:
        allowed_roles = ['customer', 'admin', 'user']
    
    if not role:
        return True, ""  # Will default to 'customer'
    
    if role not in allowed_roles:
        return False, f"Invalid role. Allowed roles: {', '.join(allowed_roles)}"
    
    return True, ""
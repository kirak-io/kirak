# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""
DateTime utility functions
"""
from datetime import datetime, timezone
from typing import Optional, Union


def make_timezone_aware(dt: Optional[Union[datetime, str]]) -> Optional[datetime]:
    """
    Convert naive datetime to timezone-aware (UTC)
    
    Args:
        dt: Datetime object, string, or None
        
    Returns:
        Timezone-aware datetime or None
    """
    if dt is None:
        return None
    
    # If it's a string, parse it first
    if isinstance(dt, str):
        try:
            dt = datetime.fromisoformat(dt.replace('Z', '+00:00'))
        except ValueError:
            # Try alternative parsing
            try:
                dt = datetime.strptime(dt, '%Y-%m-%d %H:%M:%S')
            except ValueError:
                return None
    
    # Now handle datetime object
    if isinstance(dt, datetime):
        if dt.tzinfo is None:
            return dt.replace(tzinfo=timezone.utc)
        return dt
    
    return None


def get_current_utc() -> datetime:
    """
    Get current UTC datetime
    
    Returns:
        Current UTC datetime
    """
    return datetime.now(timezone.utc)
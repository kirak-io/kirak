# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.

def get_template(params):
    required_fields = ['otp']
    missing = [f for f in required_fields if f not in params]
    if missing:
        raise ValueError(f"Missing required parameters: {', '.join(missing)}")

    app_name = params.get('app_name', '')
    otp = params['otp']
    expires_minutes = params.get('expires_minutes', 10)

    prefix = f"Your {app_name} " if app_name else "Your "
    message = f"{prefix}verification code is: {otp}. Valid for {expires_minutes} minutes. Do not share this code."

    return {"message": message}

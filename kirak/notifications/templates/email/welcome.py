# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
from html import escape


def get_template(params):
    required_fields = ['user_name']
    missing = [f for f in required_fields if f not in params]
    if missing:
        raise ValueError(f"Missing required parameters: {', '.join(missing)}")

    # Every value goes into HTML escaped: user_name comes from the person who signed up,
    # so markup in it must not become a link in a genuine email from the app.
    user_name = escape(str(params['user_name']))
    company_logo = escape(str(params.get('company_logo') or ''))
    support_email = escape(str(params.get('support_email') or ''))
    website_url = escape(str(params.get('website_url') or ''))

    subject = "Welcome!"

    html_body = f'''
    <table cellspacing="0" border="0" cellpadding="0" width="100%" bgcolor="#f2f3f8">
    <tr>
        <td>
            <table style="background-color: #f2f3f8; max-width:670px; margin:0 auto;" width="100%" border="0"
                align="center" cellpadding="0" cellspacing="0">
                <tr>
                    <td style="height:80px;">&nbsp;</td>
                </tr>
                <tr>
                    <td style="text-align:center;">
                        <a href="{website_url}" title="logo" target="_blank">
                            <img src="{company_logo}" title="logo" alt="logo" style="width: 100px;">
                        </a>
                    </td>
                </tr>
                <tr>
                    <td style="height:20px;">&nbsp;</td>
                </tr>
                <tr>
                    <td>
                        <table width="95%" border="0" cellpadding="0" cellspacing="0"
                            style="padding-bottom:50px; max-width:670px;background:#fff; border-radius:3px; text-align:center;-webkit-box-shadow:0 6px 18px 0 rgba(0,0,0,.06);-moz-box-shadow:0 6px 18px 0 rgba(0,0,0,.06);box-shadow:0 6px 18px 0 rgba(0,0,0,.06);">
                            <tr>
                                <td style="height:40px;">&nbsp;</td>
                            </tr>
                            <tr>
                                <td style="padding:0 35px;">
                                    <h1 style="color:#1e1e2d; font-weight:500; margin:0;font-size:32px;">Welcome</h1>
                                    <span style="display:inline-block; vertical-align:middle; margin:20px 0 20px; border-bottom:1px solid #cecece; width:100px;"></span>
                                    <p style="color:#455056; font-size:15px;line-height:24px; margin:0;">Hi {user_name},</p>
                                    <p style="color:#455056; font-size:15px;line-height:24px; margin:0;">Your account has been created. We are glad to have you on board.</p>
                                </td>
                            </tr>
                            <tr>
                                <td style="height:40px;">&nbsp;</td>
                            </tr>
                            <tr>
                                <td>
                                    <p style="color:#455056; font-size:15px;line-height:24px; margin:0;">For assistance, contact us at <a href="mailto:{support_email}">{support_email}</a></p>
                                    <p style="color:#455056; font-size:15px;line-height:24px; margin:0;"><a href="{website_url}">{website_url}</a></p>
                                </td>
                            </tr>
                        </table>
                    </td>
                </tr>
                <tr>
                    <td style="height:20px;">&nbsp;</td>
                </tr>
                <tr>
                    <td style="height:80px;">&nbsp;</td>
                </tr>
            </table>
        </td>
    </tr>
    </table>
    '''

    return {
        "subject": subject,
        "html_body": html_body,
        "text_body": f"Hi {params['user_name']}, welcome! Your account has been created.",
    }

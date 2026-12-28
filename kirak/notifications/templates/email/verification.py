# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
from html import escape


def get_template(params):
    required_fields = ['verification_link']
    missing = [f for f in required_fields if f not in params]
    if missing:
        raise ValueError(f"Missing required parameters: {', '.join(missing)}")

    # No user_name: this email goes to an address nobody has proven yet, so anyone could put their
    # own text (a scam message, a URL) in a genuine email from the app. Values are HTML escaped.
    verification_link = escape(str(params['verification_link']))
    company_logo = escape(str(params.get('company_logo') or ''))
    support_email = escape(str(params.get('support_email') or ''))
    website_url = escape(str(params.get('website_url') or ''))

    subject = "Verify Your Email Address"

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
                                    <h1 style="color:#1e1e2d; font-weight:500; margin:0;font-size:28px;">Verify Your Email</h1>
                                    <span style="display:inline-block; vertical-align:middle; margin:20px 0 20px; border-bottom:1px solid #cecece; width:100px;"></span>
                                    <p style="color:#455056; font-size:15px;line-height:24px; margin:0;">Hi,</p>
                                    <p style="color:#455056; font-size:15px;line-height:24px; margin:0;">Thank you for registering. Please verify your email address by clicking the button below:</p>
                                </td>
                            </tr>
                            <tr>
                                <td style="height:30px;">&nbsp;</td>
                            </tr>
                            <tr>
                                <td valign="top" style="text-align:center;font-family:Helvetica Neue,Helvetica,Roboto,Arial,sans-serif;border:0;padding:0" align="left">
                                    <a href="{verification_link}" style="background:#28a745;text-decoration:none !important; font-weight:500; color:#fff;text-transform:uppercase; font-size:14px;padding:12px 28px;display:inline-block;border-radius:50px;">Verify Email</a>
                                </td>
                            </tr>
                            <tr>
                                <td style="height:40px;">&nbsp;</td>
                            </tr>
                            <tr>
                                <td>
                                    <p style="color:#455056; font-size:14px;line-height:24px; margin:0;">If you did not create an account, please ignore this email.</p>
                                    <p style="color:#455056; font-size:14px;line-height:24px; margin:0;">For assistance, contact us at <a href="mailto:{support_email}">{support_email}</a></p>
                                    <p style="color:#455056; font-size:14px;line-height:24px; margin:0;"><a href="{website_url}">{website_url}</a></p>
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
        "text_body": f"Hi, please verify your email: {params['verification_link']}",
    }

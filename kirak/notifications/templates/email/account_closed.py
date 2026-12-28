# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
from html import escape


def get_template(params):
    required_fields = ['purge_date']
    missing = [f for f in required_fields if f not in params]
    if missing:
        raise ValueError(f"Missing required parameters: {', '.join(missing)}")

    # Sent when a user closes their own account. purge_date is when its data is deleted; with
    # can_reopen, signing in before then offers to reopen it. Values are HTML escaped.
    purge_date = escape(str(params['purge_date']))
    login_url = escape(str(params.get('login_url') or ''))
    can_reopen = bool(params.get('can_reopen'))
    company_logo = escape(str(params.get('company_logo') or ''))
    support_email = escape(str(params.get('support_email') or ''))
    website_url = escape(str(params.get('website_url') or ''))

    subject = "Your Account Is Closed"

    reopen_html = ''
    if can_reopen:
        sign_in = f'<a href="{login_url}">sign in</a>' if login_url else 'sign in'
        reopen_html = (f'<p style="color:#455056; font-size:15px;line-height:24px; margin:16px 0 0;">Changed your mind? '
                       f'{sign_in} before {purge_date} and choose to reopen it.</p>')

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
                                    <h1 style="color:#1e1e2d; font-weight:500; margin:0;font-size:28px;">Your Account Is Closed</h1>
                                    <span style="display:inline-block; vertical-align:middle; margin:20px 0 20px; border-bottom:1px solid #cecece; width:100px;"></span>
                                    <p style="color:#455056; font-size:15px;line-height:24px; margin:0;">Hi,</p>
                                    <p style="color:#455056; font-size:15px;line-height:24px; margin:0;">Your account is closed. Its data will be deleted on {purge_date}.</p>
                                    {reopen_html}
                                </td>
                            </tr>
                            <tr>
                                <td style="height:40px;">&nbsp;</td>
                            </tr>
                            <tr>
                                <td>
                                    <p style="color:#455056; font-size:14px;line-height:24px; margin:0;">If you did not close your account, contact us right away at <a href="mailto:{support_email}">{support_email}</a></p>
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
        "text_body": (f"Hi, your account is closed. Its data will be deleted on {params['purge_date']}. "
                      + ("Changed your mind? Sign in before then and choose to reopen it. " if can_reopen else "")
                      + "If you did not close your account, contact us right away."),
    }

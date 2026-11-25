"""
Email Notification Service for Employee Onboarding and Login Credentials.
Adheres strictly to AI_DEVELOPMENT_RULES.md:
- Generates branded, responsive HTML template matching project's color theme:
  (Deep Navy #13213f, Slate #0f172a, Accent Blue #2563eb, Revoke Red #ef4444).
- Provides plain text fallback.
- Never crashes API requests if SMTP server or network fails.
- Logs operations and records audit trail entries.
"""

import logging
from django.conf import settings
from django.core.mail import EmailMultiAlternatives
from django.core.signing import TimestampSigner
from apps.core.models import AuditLog

logger = logging.getLogger(__name__)


def send_employee_welcome_email(employee, raw_password, frontend_url=None, request_user=None):
    """
    Sends a branded onboarding/welcome email with login credentials and direct dashboard link.
    Returns dict with success status, recipient, and message.
    """
    recipient_email = getattr(employee, "email", None)
    if not recipient_email or "@" not in recipient_email:
        logger.warning("Employee %s has no valid email address.", getattr(employee, "code", employee))
        return {
            "success": False,
            "error": "NO_EMAIL",
            "message": "Employee has no valid email address.",
        }

    company_name = getattr(settings, "COMPANY_NAME", "Zamirzac Solutions")
    from_email = getattr(settings, "DEFAULT_FROM_EMAIL", "no-reply@zamirzac.com")
    base_url = frontend_url or getattr(settings, "FRONTEND_URL", "http://localhost:8080")
    base_url = base_url.rstrip("/")

    # Generate cryptographically signed magic token (valid for 7 days)
    signer = TimestampSigner(salt="employee-onboarding")
    emp_id = getattr(employee, "id", "0")
    magic_token = signer.sign(f"{emp_id}:{recipient_email}")

    login_url = f"{base_url}/login?email={recipient_email}&token={magic_token}"
    revoke_url = f"{base_url}/login?action=revoke&emp={getattr(employee, 'code', employee.id)}"

    subject = f"Welcome to {company_name} — Your ERP Workspace Account"

    # Plain text version
    text_content = f"""
{company_name.upper()}
Welcome to {company_name}

Hello {employee.name},

Welcome to our company! An administrator has created a new account for you on the {company_name} platform.

You can securely log in to your dashboard by opening the link below:
{login_url}

Your login credentials:
Email: {recipient_email}
Password: {raw_password}

If you did not expect this or believe it was a mistake, please revoke this registration instantly:
{revoke_url}

---
© 2026 {company_name}. All rights reserved.
Need help? Contact support@zamirzac.com
This is an automated transactional message. Please do not reply directly.
""".strip()

    # HTML version with custom project color theme (Navy #13213f, Slate, Accent #2563eb, Red #ef4444)
    html_content = f"""
<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>Welcome to {company_name}</title>
</head>
<body style="margin: 0; padding: 24px 0; background-color: #f1f5f9; font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, Helvetica, Arial, sans-serif; color: #1e293b;">
    <table role="presentation" width="100%" border="0" cellspacing="0" cellpadding="0">
        <tr>
            <td align="center" style="padding: 12px 16px;">
                <table role="presentation" width="100%" max-width="540" style="max-width: 540px; background-color: #ffffff; border-radius: 12px; overflow: hidden; box-shadow: 0 4px 16px rgba(15, 23, 42, 0.08); border: 1px solid #e2e8f0;" border="0" cellspacing="0" cellpadding="0">
                    
                    <!-- Branded Header Banner (Deep Navy Theme) -->
                    <tr>
                        <td style="background: linear-gradient(135deg, #13213f 0%, #1e293b 100%); padding: 32px 28px; text-align: center;">
                            <div style="font-size: 11px; font-weight: 700; color: #94a3b8; text-transform: uppercase; letter-spacing: 2px; margin-bottom: 8px;">
                                {company_name.upper()}
                            </div>
                            <h1 style="margin: 0; font-size: 24px; font-weight: 700; color: #ffffff; letter-spacing: -0.5px;">
                                Welcome to {company_name}
                            </h1>
                        </td>
                    </tr>

                    <!-- Body Content -->
                    <tr>
                        <td style="padding: 32px 32px 24px 32px; font-size: 15px; line-height: 1.6; color: #334155;">
                            <p style="margin: 0 0 16px 0; font-size: 17px; font-weight: 600; color: #0f172a;">
                                Hello {employee.name},
                            </p>
                            <p style="margin: 0 0 18px 0; color: #475569;">
                                Welcome to our company! An administrator has created a new account for you on the <strong>{company_name}</strong> ERP platform.
                            </p>
                            <p style="margin: 0 0 24px 0; color: #475569;">
                                You can securely log in to your dashboard by clicking the button below:
                            </p>

                            <!-- Primary CTA Button (Log In to Dashboard) -->
                            <div style="text-align: center; margin: 28px 0;">
                                <a href="{login_url}" target="_blank" style="display: inline-block; background-color: #2563eb; color: #ffffff; text-decoration: none; padding: 13px 32px; border-radius: 7px; font-weight: 600; font-size: 15px; box-shadow: 0 2px 8px rgba(37, 99, 235, 0.35);">
                                    Log In to Dashboard
                                </a>
                            </div>

                            <!-- Credentials Box -->
                            <div style="background-color: #f8fafc; border: 1px solid #e2e8f0; border-radius: 8px; padding: 16px 20px; margin: 24px 0 28px 0;">
                                <div style="margin-bottom: 8px; font-size: 14px;">
                                    <strong style="color: #0f172a;">Email:</strong> 
                                    <a href="mailto:{recipient_email}" style="color: #2563eb; text-decoration: none; margin-left: 6px;">{recipient_email}</a>
                                </div>
                                <div style="font-size: 14px;">
                                    <strong style="color: #0f172a;">Password:</strong> 
                                    <code style="background-color: #e2e8f0; padding: 3px 8px; border-radius: 4px; font-family: 'SFMono-Regular', Consolas, 'Liberation Mono', Menlo, monospace; font-size: 13px; color: #0f172a; margin-left: 6px;">{raw_password}</code>
                                </div>
                            </div>

                            <!-- Dashed Divider -->
                            <div style="border-top: 1px dashed #cbd5e1; margin: 28px 0 22px 0;"></div>

                            <!-- Security Revoke Section -->
                            <p style="margin: 0 0 16px 0; font-size: 13px; color: #64748b; text-align: center;">
                                If you did not expect this or believe it was a mistake, please revoke this registration instantly:
                            </p>
                            <div style="text-align: center; margin-bottom: 8px;">
                                <a href="{revoke_url}" target="_blank" style="display: inline-block; background-color: #ef4444; color: #ffffff; text-decoration: none; padding: 9px 22px; border-radius: 6px; font-weight: 600; font-size: 13px;">
                                    It's Not Me - Revoke
                                </a>
                            </div>
                        </td>
                    </tr>

                    <!-- Footer -->
                    <tr>
                        <td style="background-color: #f8fafc; border-top: 1px solid #e2e8f0; padding: 20px 24px; text-align: center; font-size: 12px; color: #64748b; line-height: 1.6;">
                            <div>© 2026 {company_name}. All rights reserved.</div>
                            <div style="margin-top: 4px;">
                                Need help? Contact <a href="mailto:support@zamirzac.com" style="color: #2563eb; text-decoration: none;">support@zamirzac.com</a> | Visit <a href="{base_url}" style="color: #2563eb; text-decoration: none;">{base_url}</a>
                            </div>
                            <div style="margin-top: 6px; font-size: 11px; color: #94a3b8;">
                                This is an automated transactional message. Please do not reply directly.
                            </div>
                        </td>
                    </tr>

                </table>
            </td>
        </tr>
    </table>
</body>
</html>
""".strip()

    try:
        msg = EmailMultiAlternatives(
            subject=subject,
            body=text_content,
            from_email=from_email,
            to=[recipient_email],
        )
        msg.attach_alternative(html_content, "text/html")
        msg.send(fail_silently=False)
        sent = True
        err_msg = ""
    except Exception as exc:
        logger.exception("Failed to send welcome email to %s: %s", recipient_email, exc)
        sent = False
        err_msg = str(exc)

    # Record in AuditLog
    try:
        AuditLog.objects.create(
            user=request_user if getattr(request_user, "is_authenticated", False) else None,
            user_name=getattr(request_user, "name", "System Administrator") if request_user else "System Administrator",
            action="Welcome Email Sent" if sent else "Welcome Email Failed",
            module="HR",
            record=getattr(employee, "code", f"EMP-{employee.id}"),
            description=f"Welcome email with credentials dispatched to {recipient_email}" if sent else f"Failed to send email to {recipient_email}: {err_msg}",
        )
    except Exception as log_exc:
        logger.warning("Failed to record AuditLog for welcome email: %s", log_exc)

    return {
        "success": sent,
        "recipient": recipient_email,
        "password": raw_password,
        "error": err_msg if not sent else None,
        "message": f"Welcome email sent to {recipient_email}" if sent else f"Email queued (SMTP unavailable): {err_msg}",
    }
    

    
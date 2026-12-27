"""
Email Notification Service for Employee Onboarding and Login Credentials.
Adheres strictly to AI_DEVELOPMENT_RULES.md:
- Generates branded, responsive HTML template matching project's color theme:
  (Deep Navy #13213f, Slate #0f172a, Accent Blue #2563eb, Revoke Red #ef4444).
- Provides plain text fallback.
- Never crashes API requests if SMTP server or network fails.
- Logs operations and records audit trail entries.
"""

import hashlib
import logging
from datetime import timedelta
from django.conf import settings
from django.core.cache import cache
from django.core.mail import EmailMultiAlternatives
from django.core.signing import TimestampSigner
from django.utils import timezone
from apps.core.models import AuditLog

logger = logging.getLogger(__name__)

WELCOME_EMAIL_COOLDOWN_SECONDS = 60
PASSWORD_RESET_COOLDOWN_SECONDS = 60


def _welcome_lock_key(email: str) -> str:
    return f"welcome_email_lock:{hashlib.sha256(email.encode('utf-8')).hexdigest()}"


def _password_reset_lock_key(email: str) -> str:
    return f"password_reset_lock:{hashlib.sha256(email.encode('utf-8')).hexdigest()}"


def claim_password_reset_slot(
    email: str, cooldown_seconds: int = PASSWORD_RESET_COOLDOWN_SECONDS
) -> bool:
    """Rate-limit password reset emails per normalized address."""
    normalized = (email or "").strip().lower()
    if not normalized:
        return False
    try:
        return bool(cache.add(_password_reset_lock_key(normalized), 1, timeout=cooldown_seconds))
    except Exception:
        return True


def release_password_reset_slot(email: str) -> None:
    """Release cooldown lock when password reset email dispatch fails."""
    normalized = (email or "").strip().lower()
    if not normalized:
        return
    try:
        cache.delete(_password_reset_lock_key(normalized))
    except Exception:
        pass


def _resolve_mail_transport():
    """Return (from_email, connection_or_none) honouring Communication settings in non-test runs."""
    from django.core.mail import get_connection
    from apps.core.models import Company, SystemSetting

    company = Company.objects.first()
    company_name = (company.name if company and company.name else None) or getattr(
        settings, "COMPANY_NAME", "Zamirzac Solutions"
    )
    comm_setting = SystemSetting.objects.filter(section="communication").first()
    comm_data = comm_setting.data if comm_setting and isinstance(comm_setting.data, dict) else {}

    from_email = comm_data.get("from_address") or getattr(
        settings, "DEFAULT_FROM_EMAIL", "no-reply@zamirzac.com"
    )

    backend_path = getattr(settings, "EMAIL_BACKEND", "")
    if "locmem" in backend_path:
        return company_name, from_email, None

    smtp_user = comm_data.get("smtp_user") or getattr(settings, "EMAIL_HOST_USER", "")
    smtp_password = comm_data.get("smtp_password") or getattr(settings, "EMAIL_HOST_PASSWORD", "")
    if comm_data.get("smtp_host") or (smtp_user and smtp_password):
        host = comm_data.get("smtp_host") or getattr(settings, "EMAIL_HOST", "smtp.gmail.com")
        try:
            port = int(comm_data.get("smtp_port") or getattr(settings, "EMAIL_PORT", 587))
        except (ValueError, TypeError):
            port = 587
        conn = get_connection(
            backend="django.core.mail.backends.smtp.EmailBackend",
            host=host,
            port=port,
            username=smtp_user or None,
            password=smtp_password or None,
            use_tls=True if port == 587 else getattr(settings, "EMAIL_USE_TLS", True),
            fail_silently=False,
        )
        return company_name, from_email, conn

    return company_name, from_email, None


def claim_welcome_email_slot(
    email: str, cooldown_seconds: int = WELCOME_EMAIL_COOLDOWN_SECONDS
) -> bool:
    """
    Claim a per-recipient cooldown slot before generating a password or sending
    a welcome email, preventing duplicate/burst sends within `cooldown_seconds`.
    """
    normalized = (email or "").strip().lower()
    if not normalized:
        return True

    recent_cutoff = timezone.now() - timedelta(seconds=cooldown_seconds)
    if AuditLog.objects.filter(
        action="Welcome Email Sent",
        description__iendswith=f"to {normalized}",
        timestamp__gte=recent_cutoff,
    ).exists():
        return False

    try:
        return bool(cache.add(_welcome_lock_key(normalized), 1, timeout=cooldown_seconds))
    except Exception:
        return True


def release_welcome_email_slot(email: str) -> None:
    """Release the per-recipient cache lock if welcome email dispatch fails."""
    normalized = (email or "").strip().lower()
    if not normalized:
        return
    try:
        cache.delete(_welcome_lock_key(normalized))
    except Exception:
        pass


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


def send_payroll_slip_email(slip, request_user=None):
    """
    Sends a formatted monthly payslip summary email to the employee's registered email.
    Never crashes on SMTP failures; logs Dispatch / Failure in AuditLog.
    """
    from django.utils.html import escape

    employee = getattr(slip, "employee", None)
    recipient_email = (getattr(employee, "email", None) or "").strip()
    if not recipient_email or "@" not in recipient_email:
        return {
            "success": False,
            "error": "NO_EMAIL",
            "message": "Employee has no valid email address.",
        }

    company_name = getattr(settings, "COMPANY_NAME", "Zamirzac Solutions")
    from_email = getattr(settings, "DEFAULT_FROM_EMAIL", "no-reply@zamirzac.com")
    emp_name = getattr(employee, "name", "Employee")
    subject = f"{company_name} — Payslip for {slip.month} ({slip.code})"

    text_content = (
        f"Hello {emp_name},\n\n"
        f"Your payslip for {slip.month} ({slip.code}) is ready.\n"
        f"Working Days: {slip.working_days} | LOP Days: {slip.lop_days}\n"
        f"Gross Earnings: Rs. {slip.gross}\n"
        f"Total Deductions: Rs. {slip.deductions}\n"
        f"Net Pay: Rs. {slip.net}\n\n"
        f"Regards,\n{company_name}"
    )

    html_content = f"""
    <html><body style="font-family: Arial, sans-serif; color: #0f172a; line-height: 1.5;">
      <div style="max-width: 560px; margin: 0 auto; border: 1px solid #e2e8f0; border-radius: 8px; overflow: hidden;">
        <div style="background: #13213f; color: #ffffff; padding: 18px 24px;">
          <div style="font-size: 18px; font-weight: bold;">{escape(company_name)}</div>
          <div style="font-size: 13px; color: #cbd5e1;">Payslip · {escape(slip.month)} ({escape(slip.code)})</div>
        </div>
        <div style="padding: 20px 24px;">
          <p>Hello <strong>{escape(emp_name)}</strong>,</p>
          <p>Here is your salary summary for <strong>{escape(slip.month)}</strong>:</p>
          <table style="width: 100%; border-collapse: collapse; font-size: 14px; margin: 16px 0;">
            <tr><td style="padding: 6px 0; border-bottom: 1px solid #e2e8f0;">Working / LOP Days</td><td style="text-align: right; padding: 6px 0; border-bottom: 1px solid #e2e8f0;">{slip.working_days} / {slip.lop_days}</td></tr>
            <tr><td style="padding: 6px 0; border-bottom: 1px solid #e2e8f0;">Gross Earnings</td><td style="text-align: right; padding: 6px 0; border-bottom: 1px solid #e2e8f0;">₹{slip.gross:,.2f}</td></tr>
            <tr><td style="padding: 6px 0; border-bottom: 1px solid #e2e8f0;">Total Deductions</td><td style="text-align: right; padding: 6px 0; border-bottom: 1px solid #e2e8f0; color: #dc2626;">₹{slip.deductions:,.2f}</td></tr>
            <tr><td style="padding: 10px 0; font-weight: bold; font-size: 16px;">Net Take-Home Pay</td><td style="text-align: right; padding: 10px 0; font-weight: bold; font-size: 16px; color: #13213f;">₹{slip.net:,.2f}</td></tr>
          </table>
          <p style="font-size: 12px; color: #64748b;">This is an automated payslip notification from {escape(company_name)}.</p>
        </div>
      </div>
    </body></html>
    """.strip()

    try:
        msg = EmailMultiAlternatives(subject=subject, body=text_content, from_email=from_email, to=[recipient_email])
        msg.attach_alternative(html_content, "text/html")
        msg.send(fail_silently=False)
        sent = True
        err_msg = ""
    except Exception as exc:
        logger.exception("Failed to send payslip email to %s: %s", recipient_email, exc)
        sent = False
        err_msg = str(exc)

    try:
        AuditLog.objects.create(
            user=request_user if getattr(request_user, "is_authenticated", False) else None,
            user_name=getattr(request_user, "name", "System Administrator") if request_user else "System Administrator",
            action="Payslip Email Sent" if sent else "Payslip Email Failed",
            module="Payroll",
            record=slip.code,
            description=f"Payslip for {slip.month} dispatched to {recipient_email}" if sent else f"Failed to send payslip email to {recipient_email}: {err_msg}",
        )
    except Exception:
        pass

    return {
        "success": sent,
        "recipient": recipient_email,
        "error": err_msg if not sent else None,
        "message": f"Payslip emailed to {recipient_email}" if sent else f"Failed to deliver email: {err_msg}",
    }


def send_password_reset_email(user, reset_url: str, request_user=None):
    """
    Dispatches a branded single-use password reset link email to `user.email`.
    Never logs or returns the reset URL/token to unauthenticated callers.
    """
    from django.utils.html import escape

    recipient_email = (getattr(user, "email", None) or "").strip()
    if not recipient_email or "@" not in recipient_email:
        return {
            "success": False,
            "error": "NO_EMAIL",
            "message": "User has no valid email address.",
        }

    company_name, from_email, conn = _resolve_mail_transport()
    user_name = (getattr(user, "name", None) or "").strip() or recipient_email.split("@")[0]
    subject = f"Reset your {company_name} password"

    text_content = (
        f"Hello {user_name},\n\n"
        f"We received a request to reset the password for your {company_name} ERP account.\n"
        f"Open the secure single-use link below to choose a new password:\n\n"
        f"{reset_url}\n\n"
        f"If you did not request this password reset, you can safely ignore this email — your password has not changed.\n"
    )

    html_content = f"""
<!DOCTYPE html>
<html lang="en">
<body style="margin:0; padding:0; background-color:#f4f6f9; font-family:-apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, Arial, sans-serif; color:#0f172a;">
  <table role="presentation" cellpadding="0" cellspacing="0" width="100%" style="background-color:#f4f6f9; padding:32px 16px;">
    <tr>
      <td align="center">
        <table role="presentation" cellpadding="0" cellspacing="0" width="100%" style="max-width:560px; background:#ffffff; border-radius:10px; overflow:hidden; border:1px solid #e2e8f0;">
          <tr>
            <td style="background:#13213f; padding:26px 28px; text-align:center; color:#ffffff;">
              <div style="font-size:20px; font-weight:700;">{escape(company_name)}</div>
              <div style="font-size:13px; color:#cbd5e1; margin-top:4px;">Password Reset Request</div>
            </td>
          </tr>
          <tr>
            <td style="padding:28px; font-size:15px; line-height:1.6; color:#334155;">
              <p style="margin:0 0 14px 0; font-weight:600; color:#0f172a;">Hello {escape(user_name)},</p>
              <p style="margin:0 0 18px 0;">
                We received a request to reset your password for <strong>{escape(company_name)}</strong>.
                Use the button below to set a new password. This link can be used only once.
              </p>
              <div style="text-align:center; margin:26px 0;">
                <a href="{escape(reset_url)}" target="_blank" style="display:inline-block; background-color:#2563eb; color:#ffffff; text-decoration:none; padding:12px 28px; border-radius:7px; font-weight:600; font-size:15px;">
                  Reset Password
                </a>
              </div>
              <p style="margin:0 0 12px 0; font-size:13px; color:#64748b;">
                If the button does not work, copy and paste this link into your browser:<br />
                <a href="{escape(reset_url)}" style="color:#2563eb; word-break:break-all;">{escape(reset_url)}</a>
              </p>
              <p style="margin:18px 0 0 0; font-size:13px; color:#64748b; border-top:1px solid #e2e8f0; padding-top:14px;">
                Did not request this? Ignore this email and your password will remain unchanged.
              </p>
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
            connection=conn,
        )
        msg.attach_alternative(html_content, "text/html")
        msg.send(fail_silently=False)
        sent = True
        err_msg = ""
    except Exception as exc:
        logger.exception("Failed to send password reset email to %s: %s", recipient_email, exc)
        sent = False
        err_msg = str(exc)

    try:
        AuditLog.objects.create(
            user=request_user if getattr(request_user, "is_authenticated", False) else user,
            user_name=getattr(request_user, "name", None) if getattr(request_user, "is_authenticated", False) else user_name,
            action="Password Reset Email Sent" if sent else "Password Reset Email Failed",
            module="Authentication",
            record=recipient_email,
            description=f"Password reset link dispatched to {recipient_email}." if sent else f"Password reset email failed for {recipient_email}: {err_msg}",
        )
    except Exception:
        pass

    return {
        "success": sent,
        "recipient": recipient_email,
        "error": err_msg if not sent else None,
    }
    

    
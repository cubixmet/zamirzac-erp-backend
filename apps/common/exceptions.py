"""
Structured API error handling for Zamirzac Solutions ERP.

Transforms Django and DRF exceptions into consistent, predictable JSON error payloads.
Adheres to Rule 17 (Clean naming & meaningful comments).
"""

import logging
from django.core.exceptions import ValidationError as DjangoValidationError
from rest_framework import status
from rest_framework.exceptions import ValidationError as DRFValidationError
from rest_framework.response import Response
from rest_framework.views import exception_handler

logger = logging.getLogger(__name__)


def custom_exception_handler(exc, context):
    """
    Standardizes error responses across all DRF viewsets and API views.

    Response format:
    {
        "success": False,
        "error": {
            "code": "AUTHENTICATION_FAILED" | "PERMISSION_DENIED" | "VALIDATION_ERROR" | "NOT_FOUND" | "SERVER_ERROR",
            "message": "Human readable explanation",
            "details": {...} or [...]
        }
    }
    """
    if isinstance(exc, DjangoValidationError):
        if hasattr(exc, "message_dict"):
            exc = DRFValidationError(detail=exc.message_dict)
        else:
            exc = DRFValidationError(detail=exc.messages)

    response = exception_handler(exc, context)

    if response is not None:
        error_code = "API_ERROR"
        status_code = response.status_code

        if status_code == status.HTTP_401_UNAUTHORIZED:
            error_code = "AUTHENTICATION_FAILED"
        elif status_code == status.HTTP_403_FORBIDDEN:
            error_code = "PERMISSION_DENIED"
        elif status_code == status.HTTP_404_NOT_FOUND:
            error_code = "NOT_FOUND"
        elif status_code == status.HTTP_400_BAD_REQUEST:
            error_code = "VALIDATION_ERROR"
        elif status_code >= 500:
            error_code = "SERVER_ERROR"

        # Extract primary message
        message = "An error occurred while processing your request."
        if isinstance(response.data, dict):
            if "detail" in response.data:
                message = str(response.data["detail"])
            elif "non_field_errors" in response.data:
                message = str(response.data["non_field_errors"][0])
            else:
                first_key = next(iter(response.data))
                message = f"Validation error on field '{first_key}'."
        elif isinstance(response.data, list) and response.data:
            message = str(response.data[0])

        response.data = {
            "success": False,
            "error": {
                "code": error_code,
                "message": message,
                "details": response.data,
            },
        }
    else:
        # Unhandled server exception
        view = context.get("view")
        view_name = view.__class__.__name__ if view else "UnknownView"
        logger.error(
            "Unhandled server exception in %s: %s", view_name, exc, exc_info=True
        )

        response = Response(
            {
                "success": False,
                "error": {
                    "code": "SERVER_ERROR",
                    "message": "An unexpected internal server error occurred. Please try again later.",
                    "details": None,
                },
            },
            status=status.HTTP_500_INTERNAL_SERVER_ERROR,
        )

    return response

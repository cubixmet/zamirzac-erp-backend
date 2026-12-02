"""Tests for the DashboardSummaryView endpoint."""

import pytest
from rest_framework import status
from rest_framework.test import APIClient
from apps.core.models import User, Role


@pytest.fixture
def auth_client(db):
    role = Role.objects.create(
        name="Admin Role",
        matrix={"Dashboard": {"View": True}},
    )
    user = User.objects.create_user(
        email="dash_test@zamirzac.com",
        password="TestPassword123!",
        name="Dashboard Tester",
        role=role,
    )
    client = APIClient()
    client.force_authenticate(user=user)
    return client


@pytest.fixture
def unauth_client(db):
    role = Role.objects.create(
        name="No Dashboard Role",
        matrix={"Dashboard": {"View": False}},
    )
    user = User.objects.create_user(
        email="nodash@zamirzac.com",
        password="TestPassword123!",
        name="No Dash User",
        role=role,
    )
    client = APIClient()
    client.force_authenticate(user=user)
    return client


@pytest.mark.django_db
def test_dashboard_summary_endpoint(auth_client):
    response = auth_client.get("/api/v1/dashboard/summary/?period=month")
    assert response.status_code == status.HTTP_200_OK
    data = response.json()
    assert "totals" in data
    assert "series" in data
    assert "recent_sales" in data
    assert "recent_purchases" in data
    assert "low_stock" in data
    assert "activities" in data
    assert "sales" in data["totals"]
    assert "purchases" in data["totals"]
    assert "receivables" in data["totals"]
    assert "payables" in data["totals"]
    assert "net_profit" in data["totals"]


@pytest.mark.django_db
def test_dashboard_summary_with_audit_logs(auth_client):
    from apps.core.models import AuditLog
    AuditLog.objects.create(
        action="CREATE",
        module="Sales",
        record="INV-101",
        description="Created sales invoice",
        user_name="Tester",
    )
    response = auth_client.get("/api/v1/dashboard/summary/?period=month")
    assert response.status_code == status.HTTP_200_OK
    data = response.json()
    assert len(data["activities"]) >= 1
    assert data["activities"][0]["who"] == "Tester"
    assert "CREATE" in data["activities"][0]["what"]


@pytest.mark.django_db
@pytest.mark.parametrize("period", ["today", "week", "month", "year", "all", "invalid_period"])
def test_dashboard_summary_periods(auth_client, period):
    response = auth_client.get(f"/api/v1/dashboard/summary/?period={period}")
    assert response.status_code == status.HTTP_200_OK
    data = response.json()
    assert "totals" in data
    assert "series" in data


@pytest.mark.django_db
def test_dashboard_summary_unauthorized(unauth_client):
    response = unauth_client.get("/api/v1/dashboard/summary/?period=month")
    assert response.status_code in [status.HTTP_403_FORBIDDEN, status.HTTP_401_UNAUTHORIZED]


@pytest.mark.django_db
def test_dashboard_summary_anonymous():
    anon_client = APIClient()
    response = anon_client.get("/api/v1/dashboard/summary/?period=month")
    assert response.status_code == status.HTTP_401_UNAUTHORIZED


"""Contratos de autorização, validação financeira e confirmação HTMX."""

from datetime import date, timedelta
from decimal import Decimal
from types import SimpleNamespace

import pytest
from django.contrib.auth import get_user_model
from django.contrib.messages import get_messages
from django.http import HttpResponseRedirect
from django.test import Client, RequestFactory, override_settings
from django.urls import reverse
from django.utils import timezone

from accounts.models import AccountOwner
from accounts.services import save_function_permissions
from banking.models import FinancialAccount, FinancialInstitution
from core import views as core_views
from core.domain.finance import (
    CALC_DIVIDE,
    ENTRY_TYPE_EXPENSE,
    ENTRY_TYPE_INCOME,
    OPERATION_RECURRING,
    OPERATION_SCOPE_ALL,
    OPERATION_SCOPE_CURRENT_FUTURE,
    OPERATION_SCOPE_SINGLE,
    OPERATION_SINGLE,
    STATUS_PROJECTED,
    STATUS_REALIZED,
    VIEW_ALL,
    VIEW_PROJECTED,
)
from core.domain.identity import USER_TYPE_ADMINISTRATOR, USER_TYPE_USER
from core.htmx import HtmxAuthenticationMiddleware
from core.models import AuditLog
from core.services import audit_request_context, log_audit_event
from transactions import services, views
from transactions.models import AccountMonthClose, BankOperation, CashFlowCategory, CashFlowEntry


@pytest.fixture
def cenario_financeiro(db):
    """Objetos persistidos para os contratos de mutação deste módulo."""
    user = get_user_model().objects.create_user(
        username="mutacoes-financeiras", password="senha-so-de-teste",
        user_type=USER_TYPE_ADMINISTRATOR,
    )
    owner = AccountOwner.objects.create(name="Titular das mutações")
    institution = FinancialInstitution.objects.create(
        institution_name="Banco das mutações", institution_type="Banco",
    )
    account = FinancialAccount.objects.create(
        owner=owner, institution=institution, account_name="Conta das mutações",
        initial_balance=Decimal("100.00"), initial_balance_date=date(2025, 12, 31),
    )
    category = CashFlowCategory.objects.create(category_name="Categoria das mutações")
    client = Client()
    client.force_login(user)
    return {"user": user, "owner": owner, "account": account,
            "category": category, "client": client}


def _entrada_persistida(cenario, **extras):
    campos = {
        "account": cenario["account"], "category": cenario["category"],
        "entry_type": ENTRY_TYPE_EXPENSE, "description": "Lançamento persistido",
        "entry_amount": Decimal("10.00"), "due_date": date(2026, 8, 1),
        "status": STATUS_PROJECTED, "operation_type": OPERATION_SINGLE,
    }
    campos.update(extras)
    return CashFlowEntry.objects.create(**campos)


def _mensagens(response):
    return [str(message) for message in get_messages(response.wsgi_request)]


@pytest.mark.django_db
def test_close_month_cross_owner_does_not_create_close(cenario_financeiro):
    user = get_user_model().objects.create_user(
        username="fechamento-sem-escopo", password="senha-so-de-teste",
        user_type=USER_TYPE_USER,
    )
    save_function_permissions(user, {"settings.monthly_close.manage"})
    client = Client()
    client.force_login(user)
    response = client.post(reverse("core:settings_close_month"), {
        "account_id": cenario_financeiro["account"].id, "year": 2020, "month": 8,
    })

    assert response.status_code == 302
    assert any("Acesso negado" in message for message in _mensagens(response))
    assert not AccountMonthClose.objects.filter(account=cenario_financeiro["account"]).exists()
    assert AuditLog.objects.filter(entity_name="account_month_close", result="failure").exists()


def test_monthly_close_form_accounts_obeys_the_selected_list_filter():
    accounts = [SimpleNamespace(id=1), SimpleNamespace(id=2)]

    assert core_views._monthly_close_form_accounts(accounts, None) == accounts
    assert core_views._monthly_close_form_accounts(accounts, 2) == [accounts[1]]


def test_monthly_close_redirect_preserves_the_list_filters():
    request = RequestFactory().post(
        "/settings/month-close/close/",
        data={
            "filter_account_id": "8",
            "filter_year": "2026",
            "filter_month": "5",
            "filter_status": "reopened",
        },
    )

    response = core_views._monthly_close_redirect(request)

    assert response.url == (
        "/settings/monthly-close/?filter_account_id=8&filter_year=2026&"
        "filter_month=5&filter_status=reopened"
    )


def test_monthly_close_redirect_uses_filters_from_the_post_url_as_fallback():
    request = RequestFactory().post(
        "/settings/month-close/close/?filter_account_id=8&filter_year=2026&"
        "filter_month=5&filter_status=reopened",
    )

    response = core_views._monthly_close_redirect(request)

    assert response.url == (
        "/settings/monthly-close/?filter_account_id=8&filter_year=2026&"
        "filter_month=5&filter_status=reopened"
    )


@pytest.mark.django_db
def test_reopen_month_cross_owner_does_not_change_close(cenario_financeiro):
    account = cenario_financeiro["account"]
    close = AccountMonthClose.objects.create(
        account=account, year=2020, month=8, closing_balance=Decimal("77.00"),
        closed_at=timezone.now(), closed_by_user=cenario_financeiro["user"],
    )
    user = get_user_model().objects.create_user(
        username="reabertura-sem-escopo", password="senha-so-de-teste",
        user_type=USER_TYPE_USER,
    )
    save_function_permissions(user, {"settings.monthly_close.manage"})
    client = Client()
    client.force_login(user)
    response = client.post(reverse("core:settings_reopen_month"), {
        "account_id": account.id, "year": close.year, "month": close.month,
        "reason": "tentativa fora do escopo",
    })

    assert response.status_code == 302
    assert any("Acesso negado" in message for message in _mensagens(response))
    close.refresh_from_db()
    assert close.active is True
    assert close.reopen_reason == ""
    assert close.reopened_at is None
    assert AuditLog.objects.filter(entity_name="account_month_close", result="failure").exists()


@pytest.mark.parametrize("amount", [Decimal("0"), Decimal("-1.00")])
@pytest.mark.django_db
def test_realized_amount_zero_or_negative_is_rejected(cenario_financeiro, amount):
    entry = _entrada_persistida(cenario_financeiro, due_date=date(2020, 8, 1))
    response = cenario_financeiro["client"].post(
        reverse("transactions:mark_realized", args=[entry.id]),
        {"realized_date": date(2020, 8, 1).isoformat(), "realized_amount": str(amount)},
    )

    assert response.status_code == 302
    assert any("positivo" in message for message in _mensagens(response))
    entry.refresh_from_db()
    assert entry.status == STATUS_PROJECTED
    assert entry.realized_amount is None
    assert entry.realized_date is None


@pytest.mark.django_db
def test_realized_amount_none_uses_planned_amount_without_truthiness_fallback(cenario_financeiro):
    entry = _entrada_persistida(cenario_financeiro, due_date=date(2020, 8, 1))
    response = cenario_financeiro["client"].post(
        reverse("transactions:mark_realized", args=[entry.id]),
        {"realized_date": date(2020, 8, 1).isoformat()},
    )

    assert response.status_code == 302
    entry.refresh_from_db()
    assert entry.status == STATUS_REALIZED
    assert entry.realized_amount == Decimal("10.00")
    assert entry.realized_date == date(2020, 8, 1)


@pytest.mark.parametrize("amount", [Decimal("0"), Decimal("-1.00")])
def test_transaction_payload_rejects_invalid_realized_amount(amount):
    # Realizado e com data: o valor é a única coisa errada, então é a regra
    # dele que tem de recusar.
    request = SimpleNamespace(
        description="válido",
        entry_type="despesa",
        entry_amount=Decimal("10.00"),
        status=STATUS_REALIZED,
        realized_date=date(2026, 8, 1),
        realized_amount=amount,
    )

    with pytest.raises(ValueError, match="positivo"):
        services._validate_common_payload(request, Decimal("10.00"), 1)


def test_transaction_payload_rejects_realized_without_date():
    """O saldo realizado filtra pela data: sem ela, o lançamento some dele."""
    request = SimpleNamespace(
        description="válido",
        entry_type="despesa",
        entry_amount=Decimal("10.00"),
        status=STATUS_REALIZED,
        realized_date=None,
        realized_amount=Decimal("10.00"),
    )

    with pytest.raises(ValueError, match="data de realização"):
        services._validate_common_payload(request, Decimal("10.00"), 1)


@pytest.mark.django_db
def test_current_future_mutation_requires_signed_confirmation(cenario_financeiro):
    entries = services.create_transaction_batch(
        services.TransactionRequest(
            account_id=cenario_financeiro["account"].id,
            category_id=cenario_financeiro["category"].id,
            entry_type=ENTRY_TYPE_EXPENSE,
            description="Lançamento parcelado persistido",
            entry_amount=Decimal("20.00"),
            installments=2,
            due_date=date.today() + timedelta(days=30),
            calc_mode=CALC_DIVIDE,
            status=STATUS_PROJECTED,
        ),
        user=cenario_financeiro["user"],
    )
    entry = entries[0]
    operation = entry.bank_operation
    response = cenario_financeiro["client"].post(
        reverse("transactions:transaction_edit", args=[entry.id]),
        {
            "account_id": cenario_financeiro["account"].id,
            "category_id": cenario_financeiro["category"].id,
            "entry_type": ENTRY_TYPE_EXPENSE,
            "description": "Descrição alterada sem confirmação",
            "entry_amount": "20.00",
            "installments": "2",
            "due_date": entry.due_date.isoformat(),
            "calc_mode": "repeat",
            "status": STATUS_PROJECTED,
            "operation_scope": OPERATION_SCOPE_CURRENT_FUTURE,
        },
    )

    assert response.status_code == 302
    assert any("Confirme explicitamente" in message for message in _mensagens(response))
    for installment in entries:
        installment.refresh_from_db()
        assert installment.description == "Lançamento parcelado persistido"
        assert installment.entry_amount == Decimal("10.00")
    assert CashFlowEntry.objects.filter(bank_operation=operation).count() == 2


def _group_entry(entry_id, installment):
    return SimpleNamespace(
        id=entry_id,
        operation_type="installment",
        is_recurring=False,
        installments=3,
        current_installment=installment,
        due_date=date(2026, 8, installment),
    )


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (OPERATION_SCOPE_SINGLE, OPERATION_SCOPE_SINGLE),
        (OPERATION_SCOPE_ALL, OPERATION_SCOPE_ALL),
        (OPERATION_SCOPE_CURRENT_FUTURE, OPERATION_SCOPE_CURRENT_FUTURE),
    ],
)
def test_grouped_operation_scope_accepts_only_explicit_valid_values(raw, expected):
    assert views._operation_scope_from_request(_group_entry(1, 1), raw) == expected


@pytest.mark.parametrize("raw", [None, "", "unexpected"])
def test_grouped_operation_scope_rejects_missing_or_invalid_value(raw):
    with pytest.raises(ValueError, match="escopo|Escopo"):
        views._operation_scope_from_request(_group_entry(1, 1), raw)


@pytest.mark.parametrize("payload", [{}, {"operation_scope": "unexpected"}])
@pytest.mark.django_db
def test_delete_view_returns_400_for_missing_or_invalid_group_scope(cenario_financeiro, payload):
    operation = BankOperation.objects.create(
        operation_key="mutacao-delete-sem-escopo", operation_type=OPERATION_RECURRING,
    )
    entry = _entrada_persistida(
        cenario_financeiro, operation_type=OPERATION_RECURRING,
        is_recurring=True, bank_operation=operation,
    )
    response = cenario_financeiro["client"].post(
        reverse("transactions:transaction_delete", args=[entry.id]), payload,
    )

    assert response.status_code == 400
    assert CashFlowEntry.objects.filter(pk=entry.pk).exists()
    entry.refresh_from_db()
    assert entry.entry_amount == Decimal("10.00")


def test_simple_operation_without_scope_is_explicitly_single():
    entry = SimpleNamespace(operation_type="single", is_recurring=False, installments=1)

    assert views._operation_scope_from_request(entry, None) == OPERATION_SCOPE_SINGLE


def test_scoped_entries_honors_single_all_and_current_future():
    current = _group_entry(2, 2)
    entries = [_group_entry(1, 1), current, _group_entry(3, 3)]

    assert [entry.id for entry in services.scoped_entries(current, entries, OPERATION_SCOPE_SINGLE)] == [2]
    assert [entry.id for entry in services.scoped_entries(current, entries, OPERATION_SCOPE_ALL)] == [1, 2, 3]
    assert [entry.id for entry in services.scoped_entries(current, entries, OPERATION_SCOPE_CURRENT_FUTURE)] == [2, 3]


def test_scoped_entries_rejects_unknown_scope_in_service_layer():
    entry = _group_entry(1, 1)

    with pytest.raises(ValueError, match="Escopo"):
        services.scoped_entries(entry, [entry], "unexpected")


def test_divided_installments_absorb_rounding_remainder_in_last_entry():
    amounts = [
        services.installment_amount_for(Decimal("100.00"), 3, "divide", installment)
        for installment in range(1, 4)
    ]

    assert amounts == [Decimal("33.33"), Decimal("33.33"), Decimal("33.34")]
    assert sum(amounts) == Decimal("100.00")


@pytest.mark.django_db
def test_projection_balance_is_canonical_regardless_of_status_filter(cenario_financeiro):
    from reports import services as report_services

    _entrada_persistida(
        cenario_financeiro, entry_type=ENTRY_TYPE_INCOME, description="Receita realizada",
        entry_amount=Decimal("100.00"), due_date=date(2026, 8, 1),
        status=STATUS_REALIZED, realized_amount=Decimal("100.00"),
        realized_date=date(2026, 8, 1),
    )
    _entrada_persistida(
        cenario_financeiro, description="Despesa prevista", entry_amount=Decimal("20.00"),
        due_date=date(2026, 8, 2),
    )
    _entrada_persistida(
        cenario_financeiro, entry_type=ENTRY_TYPE_INCOME, description="Receita prevista",
        entry_amount=Decimal("10.00"), due_date=date(2026, 9, 1),
    )

    account_id = cenario_financeiro["account"].id
    projected = report_services.projection_months_between(
        [account_id], date(2026, 8, 1), date(2026, 9, 1), VIEW_PROJECTED
    )
    all_statuses = report_services.projection_months_between(
        [account_id], date(2026, 8, 1), date(2026, 9, 1), VIEW_ALL
    )

    assert [month["saldo"] for month in projected] == [Decimal("180.00"), Decimal("190.00")]
    assert [month["saldo"] for month in all_statuses] == [Decimal("180.00"), Decimal("190.00")]


def test_htmx_expired_session_redirects_to_login_page():
    request = RequestFactory().get("/transactions/", HTTP_HX_REQUEST="true")
    request.htmx = True

    with override_settings(LOGIN_URL="/login"):
        middleware = HtmxAuthenticationMiddleware(
            lambda _request: HttpResponseRedirect("/login?next=%2Ftransactions%2F")
        )
        response = middleware(request)

    assert response.status_code == 200
    assert response["HX-Redirect"] == "/login?next=%2Ftransactions%2F"


@override_settings(AUDIT_TRUSTED_PROXY_CIDRS=())
def test_audit_context_ignores_forwarded_header_from_untrusted_source():
    request = RequestFactory().post(
        "/transactions/",
        HTTP_X_FORWARDED_FOR="198.51.100.7",
        REMOTE_ADDR="203.0.113.9",
    )

    context = audit_request_context(request)

    assert context.client_ip == "203.0.113.9"
    assert context.proxy_ip is None


@override_settings(AUDIT_TRUSTED_PROXY_CIDRS=("10.0.0.0/8",))
def test_audit_context_accepts_forwarded_header_only_from_trusted_proxy():
    request = RequestFactory().post(
        "/transactions/",
        HTTP_X_FORWARDED_FOR="198.51.100.7, 10.0.0.2",
        HTTP_X_REQUEST_ID="req-123",
        REMOTE_ADDR="10.0.0.2",
    )

    context = audit_request_context(request)

    assert context.client_ip == "198.51.100.7"
    assert context.proxy_ip == "10.0.0.2"
    assert context.request_id == "req-123"


@pytest.mark.django_db
def test_log_audit_event_persists_request_context_and_minimal_summary(cenario_financeiro):
    request = RequestFactory().post(
        "/transactions/", {"password": "segredo-sintetico-nao-registrar"},
        REMOTE_ADDR="127.0.0.1", HTTP_X_REQUEST_ID="audit-mutacao-123",
    )
    request.user = cenario_financeiro["user"]
    log_audit_event(
        "cash_flow_entry", 99, "delete",
        request_context=audit_request_context(request), result="failure",
        summary="Operação recusada pela validação do servidor.",
    )

    event = AuditLog.objects.get(entity_name="cash_flow_entry", entity_id="99", action="delete")
    assert event.user_id == cenario_financeiro["user"].id
    assert event.actor_id == cenario_financeiro["user"].id
    assert event.actor_name == cenario_financeiro["user"].get_username()
    assert event.client_ip == "127.0.0.1"
    assert event.proxy_ip is None
    assert event.request_id == "audit-mutacao-123"
    assert event.result == "failure"
    assert event.summary == "Operação recusada pela validação do servidor."
    assert "segredo-sintetico-nao-registrar" not in str(event.__dict__)

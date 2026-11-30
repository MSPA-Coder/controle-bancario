"""Travas de linha: cada teste segura o estado em outra transação.

Padrão: a "primeira operação" muda o estado e fica aberta (sem confirmar). A operação testada precisa
esperar por ela e então enxergar o estado confirmado. Sem a trava, a operação testada decide com o
estado antigo e o resultado final é errado. Não depende de sorte de tempo: a primeira operação só
libera quando a segunda já esperou ou terminou.
"""

from concurrent.futures import ThreadPoolExecutor, wait
from datetime import date
from decimal import Decimal
from threading import Barrier, Event
from time import monotonic, sleep

import pytest
from django.db import connection, connections, transaction
from test_extrato_integridade_postgres import entrada, lote
from test_gestao_persistida import cenario as cenario  # noqa: F401

from accounts.login_lockout import register_failed_login_attempt
from accounts.models import LoginLockout
from accounts.services import save_transfer_destination_accesses
from bank_statements import reconciliation
from bank_statements.models import (
    LINE_STATUS_IGNORED,
    LINE_STATUS_RECONCILED,
    RULE_ACTION_IGNORE,
    RULE_SIGN_ANY,
    BankStatementImport,
    BankStatementLine,
    StatementRule,
)
from bank_statements.regras import salvar as salvar_regra
from core.domain.finance import (
    CATEGORY_KIND_TRANSFER,
    ENTRY_TYPE_EXPENSE,
    STATUS_PENDING,
    STATUS_PROJECTED,
    STATUS_REALIZED,
)
from core.services import update_recurring_projection_settings
from transactions.models import CashFlowCategory, CashFlowEntry
from transactions.services import TransactionRequest, create_transaction_batch, realize_transaction

pytestmark = pytest.mark.django_db(transaction=True)


def com_primeira_operacao_aberta(testada, mexer_no_estado):
    """Roda `testada` enquanto `mexer_no_estado()` segura o estado; devolve (resultado, erro) da testada."""
    preparada, liberar = Event(), Event()

    def primeira():
        try:
            with transaction.atomic():
                mexer_no_estado()
                preparada.set()
                assert liberar.wait(timeout=10)
        finally:
            connections.close_all()

    def segunda():
        try:
            with connection.cursor() as cursor:
                cursor.execute("SET lock_timeout = '12s'")
            try:
                return testada(), None
            except Exception as erro:  # noqa: BLE001 - o teste confere o tipo
                return None, erro
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=2) as pool:
        a = pool.submit(primeira)
        assert preparada.wait(timeout=10)
        b = pool.submit(segunda)
        # Com a trava a segunda continua esperando; sem ela já terminou.
        wait([b], timeout=1.5)
        liberar.set()
        a.result(timeout=10)
        return b.result(timeout=10)


def test_falha_de_login_espera_a_outra_e_nao_perde_a_contagem():
    register_failed_login_attempt("alvo", "10.0.0.1")
    linha = LoginLockout.objects.get()
    assert linha.failure_count == 1

    com_primeira_operacao_aberta(
        lambda: register_failed_login_attempt("alvo", "10.0.0.1"),
        lambda: LoginLockout.objects.filter(pk=linha.pk).update(failure_count=2),
    )

    linha.refresh_from_db()
    assert linha.failure_count == 3


def test_editar_regra_espera_a_exclusao_e_nao_recria_a_regra():
    """Uma edição que concorre com exclusão confirmada não pode ressuscitar a regra.

    Sem o lock de linha, a edição pode ler a versão antiga e o UPDATE posterior
    à exclusão pode virar INSERT pelo caminho normal de `Model.save()`.
    """
    regra = StatementRule.objects.create(
        name="Regra antiga", pattern="PADRAO ANTIGO", action=RULE_ACTION_IGNORE,
        sign=RULE_SIGN_ANY, active=True,
    )
    excluida, liberar = Event(), Event()
    nome_sessao = f"qa-edit-rule-{regra.pk}"

    def excluir_e_segurar():
        try:
            with transaction.atomic():
                StatementRule.objects.filter(pk=regra.pk).delete()
                excluida.set()
                assert liberar.wait(timeout=10)
        finally:
            connections.close_all()

    def editar():
        try:
            with connection.cursor() as cursor:
                cursor.execute("SET application_name = %s", [nome_sessao])
                cursor.execute("SET lock_timeout = '8s'")
            try:
                return salvar_regra(regra.pk, {
                    "name": "Regra editada", "pattern": "PADRAO NOVO",
                    "action": RULE_ACTION_IGNORE, "sign": RULE_SIGN_ANY, "active": "1",
                }), None
            except Exception as erro:  # noqa: BLE001 - valida o contrato do service
                return None, erro
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=2) as pool:
        primeira = pool.submit(excluir_e_segurar)
        assert excluida.wait(timeout=10)
        segunda = pool.submit(editar)
        try:
            prazo = monotonic() + 8
            while monotonic() < prazo:
                with connection.cursor() as cursor:
                    cursor.execute(
                        """
                        SELECT count(*) FROM pg_stat_activity a
                        WHERE a.datname = current_database()
                          AND a.application_name = %s
                          AND a.wait_event_type = 'Lock'
                          AND cardinality(pg_blocking_pids(a.pid)) > 0
                        """,
                        [nome_sessao],
                    )
                    if cursor.fetchone()[0] == 1:
                        break
                sleep(0.05)
            else:
                raise AssertionError("a edição não chegou a esperar pela exclusão da regra")
        finally:
            liberar.set()
        primeira.result(timeout=10)
        _resultado, erro = segunda.result(timeout=10)

    assert isinstance(erro, ValueError)
    assert str(erro) == "Regra não encontrada."
    assert not StatementRule.objects.filter(pk=regra.pk).exists()


def test_linha_ignorada_por_outra_transacao_nao_vira_lancamento(cenario):
    linha = BankStatementLine.objects.filter(import_batch=lote(cenario)).order_by("id").first()
    antes = CashFlowEntry.objects.count()

    _, erro = com_primeira_operacao_aberta(
        lambda: reconciliation.create_entry_from_line(
            cenario.admin, line_id=linha.pk, category_id=cenario.categoria.pk
        ),
        lambda: BankStatementLine.objects.filter(pk=linha.pk).update(status=LINE_STATUS_IGNORED),
    )

    assert isinstance(erro, ValueError)
    assert CashFlowEntry.objects.count() == antes
    linha.refresh_from_db()
    assert linha.status == LINE_STATUS_IGNORED


def test_desfazer_importacao_espera_a_conciliacao_em_andamento_e_a_desfaz(cenario):
    importacao = lote(cenario)
    linha = BankStatementLine.objects.filter(import_batch=importacao).order_by("id").first()
    lancamento = entrada(cenario)

    resultado, erro = com_primeira_operacao_aberta(
        lambda: reconciliation.undo_statement_import(cenario.admin, batch_id=importacao.pk),
        lambda: reconciliation.reconcile_line_with_entry(cenario.admin, line_id=linha.pk, entry_id=lancamento.pk),
    )

    assert erro is None
    total_de_linhas, desfeitas = resultado
    assert desfeitas == 1
    assert total_de_linhas == 2
    assert not BankStatementLine.objects.filter(pk=linha.pk).exists()


@pytest.mark.parametrize(
    ("primeira_acao", "segunda_acao"),
    [("linha", "linha"), ("lote", "lote"), ("linha", "lote")],
)
def test_desfazer_conciliacoes_das_duas_pontas_nao_gera_deadlock(
    cenario, primeira_acao, segunda_acao
):
    """Duas requisições opostas não podem segurar cada linha e esperar o grafo.

    O observador retém a primeira linha do grafo transferido até as duas
    chamadas públicas estarem esperando travas. Na ordem antiga, as chamadas
    já seguravam suas linhas de extrato, formando um ciclo ao devolver a outra
    ponta. A ordem corrigida permite concluir sem erro técnico.
    """
    from banking.models import FinancialAccount

    destino = FinancialAccount.objects.create(
        owner=cenario.dono,
        institution=cenario.conta.institution,
        account_name="Real de destino",
        currency="BRL",
        initial_balance_date=date(2026, 1, 1),
    )
    save_transfer_destination_accesses(cenario.admin, {cenario.conta.pk, destino.pk})
    categoria = CashFlowCategory.objects.create(
        category_name="Transferência concorrente", kind=CATEGORY_KIND_TRANSFER
    )
    saida, entrada_transferencia = create_transaction_batch(
        TransactionRequest(
            account_id=cenario.conta.pk,
            category_id=categoria.pk,
            entry_type=ENTRY_TYPE_EXPENSE,
            description="Transferência sintética",
            entry_amount=Decimal("10.00"),
            installments=1,
            due_date=date(2026, 9, 10),
            status=STATUS_REALIZED,
            realized_date=date(2026, 9, 10),
            realized_amount=Decimal("10.00"),
            counterparty_account_id=destino.pk,
        ),
        user=cenario.admin,
    )
    contas = {a.pk: a for a in FinancialAccount.objects.filter(pk__in=[cenario.conta.pk, destino.pk])}
    linhas = []
    for sufixo, ponta, valor in (("a", saida, "-10.00"), ("b", entrada_transferencia, "10.00")):
        lote = BankStatementImport.objects.create(
            account=contas[ponta.account_id], source_filename=f"undo-{sufixo}.csv", row_count=1
        )
        linhas.append(BankStatementLine.objects.create(
            import_batch=lote,
            account=contas[ponta.account_id],
            statement_date=date(2026, 9, 10),
            description=f"Transferência {sufixo}",
            amount=Decimal(valor),
            line_hash=f"undo-{sufixo}-{ponta.id}",
            matched_entry=ponta,
            status=LINE_STATUS_RECONCILED,
        ))

    pronta, liberar = Event(), Event()

    def observador():
        try:
            with transaction.atomic():
                with connection.cursor() as cursor:
                    cursor.execute("SET application_name = 'qa-transfer-undo-observer'")
                CashFlowEntry.objects.select_for_update(of=("self",)).get(
                    pk=min(saida.pk, entrada_transferencia.pk)
                )
                pronta.set()
                assert liberar.wait(timeout=10)
        finally:
            connections.close_all()

    inicio = Barrier(2)

    nomes_sessoes = [f"qa-transfer-undo-{linha.pk}" for linha in linhas]

    def desfazer(linha, acao, nome_sessao):
        connections.close_all()
        inicio.wait(timeout=10)
        try:
            with connection.cursor() as cursor:
                cursor.execute(
                    "SET application_name = %s",
                    [nome_sessao],
                )
                cursor.execute("SET lock_timeout = '8s'")
            if acao == "lote":
                resultado = reconciliation.undo_statement_import(
                    cenario.admin, batch_id=linha.import_batch_id
                )
            else:
                # Os formulários HTTP entregam ids como texto.
                resultado = reconciliation.undo_reconciliation(
                    cenario.admin, line_id=str(linha.pk)
                )
            return resultado, None
        except Exception as erro:  # noqa: BLE001 - o teste reprova erro técnico de concorrência
            return None, erro
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=3) as pool:
        observador_futuro = pool.submit(observador)
        assert pronta.wait(timeout=10)
        try:
            primeira = pool.submit(desfazer, linhas[0], primeira_acao, nomes_sessoes[0])
            segunda = pool.submit(desfazer, linhas[1], segunda_acao, nomes_sessoes[1])
            prazo = monotonic() + 10
            while monotonic() < prazo:
                with connection.cursor() as cursor:
                    cursor.execute(
                        """
                        SELECT count(*)
                        FROM pg_stat_activity a
                        WHERE a.datname = current_database()
                          AND a.application_name IN (%s, %s)
                          AND a.wait_event_type = 'Lock'
                          AND cardinality(pg_blocking_pids(a.pid)) > 0
                        """, nomes_sessoes,
                    )
                    if cursor.fetchone()[0] >= 2:
                        break
                sleep(0.05)
            else:
                raise AssertionError("as duas chamadas não chegaram a esperar pelo lock do lançamento")
        finally:
            liberar.set()
        observador_futuro.result(timeout=10)
        resultados = [primeira.result(timeout=15), segunda.result(timeout=15)]

    erros = [erro for _, erro in resultados if erro is not None]
    assert all(isinstance(erro, ValueError) for erro in erros), erros
    assert len(erros) <= 1
    assert all(str(erro) == "Linha de extrato não está conciliada." for erro in erros)
    restantes = BankStatementLine.objects.filter(pk__in=[linha.pk for linha in linhas])
    assert all(linha.status == "novo" and linha.matched_entry_id is None for linha in restantes)
    assert set(CashFlowEntry.objects.filter(
        pk__in=[saida.pk, entrada_transferencia.pk]
    ).values_list("status", flat=True)) == {STATUS_PENDING}
    for linha, acao, (_resultado, erro) in zip(
        linhas, (primeira_acao, segunda_acao), resultados, strict=True
    ):
        if acao == "lote":
            assert erro is None
            assert not BankStatementImport.objects.filter(pk=linha.import_batch_id).exists()


# --- projeção recorrente: a trava consultiva que serializa a extensão e o recolhimento --------------------------


def _segurar_a_trava_da_projecao():
    with connection.cursor() as cursor:
        cursor.execute("SELECT pg_advisory_xact_lock(81288431)")


@pytest.mark.parametrize("rotina", ["extensao", "recolhimento"])
def test_projecao_recorrente_espera_a_outra_rotina_terminar(cenario, rotina):
    from transactions.recurring_projection import (
        ensure_recurring_projection_horizon,
        recolher_alem_do_horizonte,
    )

    testada = ensure_recurring_projection_horizon if rotina == "extensao" else recolher_alem_do_horizonte
    preparada, liberar = Event(), Event()

    def outra_rotina():
        try:
            with transaction.atomic():
                _segurar_a_trava_da_projecao()
                preparada.set()
                assert liberar.wait(timeout=10)
        finally:
            connections.close_all()

    def rotina_testada():
        try:
            testada()
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=2) as pool:
        a = pool.submit(outra_rotina)
        assert preparada.wait(timeout=10)
        b = pool.submit(rotina_testada)
        terminou_sem_esperar = bool(wait([b], timeout=1.5).done)
        liberar.set()
        a.result(timeout=10)
        b.result(timeout=20)

    assert not terminou_sem_esperar


def test_linha_travada_do_extrato_espera_e_recusa_a_linha_ignorada_por_outra_transacao(cenario):
    from bank_statements import extrato

    linha = BankStatementLine.objects.filter(import_batch=lote(cenario)).order_by("id").first()

    _, erro = com_primeira_operacao_aberta(
        lambda: _em_transacao(extrato._linha_travada, cenario.admin, linha.pk),
        lambda: BankStatementLine.objects.filter(pk=linha.pk).update(status=LINE_STATUS_IGNORED),
    )

    assert isinstance(erro, ValueError)


def _em_transacao(funcao, *args):
    with transaction.atomic():
        return funcao(*args)


# --- lançamento: outro escritor (sem trava da conta) segura o lançamento; as rotinas precisam esperar -------------


def _realizar_por_fora(lancamento_id):
    """Outra transação marca o lançamento como realizado e não confirma (escritor que não toma a trava da conta)."""
    CashFlowEntry.objects.filter(pk=lancamento_id).update(
        status=STATUS_REALIZED, realized_date=date.today(), realized_amount=Decimal("10")
    )


def _realizar(lancamento_id, admin):
    return _em_transacao(
        lambda: realize_transaction(CashFlowEntry.objects.get(pk=lancamento_id), user=admin)
    )


def test_realizar_espera_o_lancamento_e_recusa_o_que_outra_transacao_realizou(cenario):
    lancamento = entrada(cenario)

    _, erro = com_primeira_operacao_aberta(
        lambda: _realizar(lancamento.pk, cenario.admin), lambda: _realizar_por_fora(lancamento.pk)
    )

    assert isinstance(erro, ValueError)
    assert "já está realizado" in str(erro)


def test_realizar_parcela_espera_os_lancamentos_da_operacao_e_recusa_a_ja_realizada(cenario):
    parcelas = create_transaction_batch(
        TransactionRequest(
            account_id=cenario.conta.pk, category_id=cenario.categoria.pk, entry_type=ENTRY_TYPE_EXPENSE,
            description="Parcelas sintéticas", entry_amount=Decimal("20"), installments=2,
            due_date=date(2026, 9, 10), status=STATUS_PROJECTED,
        ),
        user=cenario.admin,
    )
    primeira = parcelas[0]
    assert primeira.bank_operation_id

    _, erro = com_primeira_operacao_aberta(
        lambda: _realizar(primeira.pk, cenario.admin), lambda: _realizar_por_fora(primeira.pk)
    )

    assert isinstance(erro, ValueError)
    assert "já está realizado" in str(erro)


def test_recolhimento_espera_o_lancamento_e_nao_apaga_o_que_outra_transacao_realizou(cenario):
    from transactions.recurring_projection import recolher_alem_do_horizonte

    update_recurring_projection_settings(horizon_months=12, run_day=28)
    hoje = date.today()
    linhas = create_transaction_batch(
        TransactionRequest(
            account_id=cenario.conta.pk, category_id=cenario.categoria.pk, entry_type=ENTRY_TYPE_EXPENSE,
            description="Série sintética", entry_amount=Decimal("10"), installments=1,
            due_date=date(hoje.year, hoje.month, 10), is_recurring=True, status=STATUS_PROJECTED,
        ),
        user=cenario.admin,
    )
    operacao = linhas[0].bank_operation_id
    ultima = CashFlowEntry.objects.filter(bank_operation_id=operacao).order_by("-due_date").first()

    resultado, erro = com_primeira_operacao_aberta(
        lambda: recolher_alem_do_horizonte(today=hoje, horizon_months=3), lambda: _realizar_por_fora(ultima.pk)
    )

    assert erro is None
    assert resultado.removed_count >= 1
    sobrevivente = CashFlowEntry.objects.filter(pk=ultima.pk).first()
    assert sobrevivente is not None
    assert sobrevivente.status == STATUS_REALIZED


def test_transferir_com_lancamento_espera_o_lancamento_e_recusa_o_que_outra_transacao_mudou(cenario):
    from types import SimpleNamespace

    from bank_statements import extrato

    linha = BankStatementLine.objects.filter(import_batch=lote(cenario)).order_by("id").first()
    existente = CashFlowEntry.objects.create(
        account=cenario.conta, category=cenario.categoria, entry_type=ENTRY_TYPE_EXPENSE,
        description="Lançamento já gravado", entry_amount=abs(linha.amount), due_date=linha.statement_date,
        status=STATUS_REALIZED, realized_date=linha.statement_date, realized_amount=abs(linha.amount),
    )
    plano = SimpleNamespace(linha=linha, lancamento=existente)

    _, erro = com_primeira_operacao_aberta(
        lambda: _em_transacao(extrato._aplicar_com_lancamento, cenario.admin, plano, None, False),
        lambda: CashFlowEntry.objects.filter(pk=existente.pk).update(status=STATUS_PROJECTED, realized_amount=None),
    )

    assert isinstance(erro, ValueError)
    assert "mudou desde a prévia" in str(erro)


def test_desfazer_importacao_revalida_acesso_depois_de_esperar_a_conta(cenario):
    from accounts.models import UserOwnerAccess
    from bank_statements.models import LINE_STATUS_NEW
    from banking.models import FinancialAccount

    UserOwnerAccess.objects.create(
        user=cenario.restrito,
        owner=cenario.dono,
        can_view=True,
        can_update=True,
        can_delete=False,
    )
    importacao = lote(cenario)
    linhas = list(BankStatementLine.objects.filter(import_batch=importacao))
    assert linhas
    assert all(linha.status == LINE_STATUS_NEW for linha in linhas)

    def travar_conta_e_revogar_acesso():
        FinancialAccount.objects.select_for_update().get(pk=cenario.conta.pk)
        UserOwnerAccess.objects.filter(user=cenario.restrito, owner=cenario.dono).delete()

    _, erro = com_primeira_operacao_aberta(
        lambda: reconciliation.undo_statement_import(cenario.restrito, batch_id=importacao.pk),
        travar_conta_e_revogar_acesso,
    )

    assert isinstance(erro, ValueError)
    assert str(erro) == "Acesso negado: você não tem permissão para acessar este lote de importação."
    assert BankStatementImport.objects.filter(pk=importacao.pk).exists()
    assert BankStatementLine.objects.filter(import_batch=importacao).count() == len(linhas)


def test_criar_lancamento_e_desfazer_lote_concorrem_conta_antes_da_linha(cenario):
    """A criação e o undo do lote precisam disputar conta antes da linha.

    A ordem antiga bloqueava a linha na criação e depois esperava a conta,
    enquanto o undo segurava a conta e esperava a linha: ciclo reproduzido
    com a conta mantida por uma sessão observadora até os dois workers estarem
    realmente esperando por ela.
    """
    from uuid import uuid4

    from banking.models import FinancialAccount

    importacao = lote(cenario)
    linha = BankStatementLine.objects.filter(import_batch=importacao).order_by("id").first()
    assert linha is not None and linha.status == "novo"
    linhas_ids = list(BankStatementLine.objects.filter(import_batch=importacao).values_list("pk", flat=True))
    entradas_antes = CashFlowEntry.objects.count()

    sufixo = uuid4().hex[:12]
    observador_app = f"qa-undo-create-observer-{sufixo}"
    undo_app = f"qa-undo-create-undo-{sufixo}"
    create_app = f"qa-undo-create-create-{sufixo}"
    apps = (undo_app, create_app)
    pids = {}
    prontos = {app: Event() for app in apps}

    def executar(app, operation):
        connections.close_all()
        try:
            with connection.cursor() as cursor:
                cursor.execute("SET application_name = %s", [app])
                cursor.execute("SET lock_timeout = '15s'")
                cursor.execute("SET statement_timeout = '20s'")
                cursor.execute("SELECT pg_backend_pid()")
                pids[app] = cursor.fetchone()[0]
            prontos[app].set()
            try:
                return operation(), None
            except Exception as erro:  # noqa: BLE001 - validar resultado concorrente
                return None, erro
        finally:
            connections.close_all()

    def esperar_lock_do_observador(app, observer_pid):
        limite = monotonic() + 10
        while monotonic() < limite:
            with connection.cursor() as cursor:
                # pg_stat_activity pode ser servido do snapshot da consulta
                # anterior; limpe-o para observar a fila atual de locks.
                cursor.execute("SELECT pg_stat_clear_snapshot()")
                cursor.execute(
                    """
                    WITH RECURSIVE bloqueadores(pid) AS (
                        SELECT unnest(pg_blocking_pids(%s))
                        UNION
                        SELECT unnest(pg_blocking_pids(bloqueadores.pid))
                        FROM bloqueadores
                    )
                    SELECT atividade.pid, atividade.wait_event_type,
                           EXISTS (SELECT 1 FROM bloqueadores WHERE pid = %s)
                    FROM pg_stat_activity AS atividade
                    WHERE atividade.datname = current_database()
                      AND atividade.application_name = %s
                    """,
                    [pids[app], observer_pid, app],
                )
                row = cursor.fetchone()
            if (
                row is not None
                and row[0] == pids[app]
                and row[1] == "Lock"
                and row[2]
            ):
                return
            sleep(0.02)
        raise AssertionError(f"worker {app} não ficou esperando pelo lock da conta")

    undo_futuro = create_futuro = None
    with ThreadPoolExecutor(max_workers=2) as pool:
        try:
            with transaction.atomic():
                with connection.cursor() as cursor:
                    cursor.execute("SET application_name = %s", [observador_app])
                    cursor.execute("SELECT pg_backend_pid()")
                    observer_pid = cursor.fetchone()[0]
                FinancialAccount.objects.select_for_update().get(pk=linha.account_id)

                undo_futuro = pool.submit(
                    executar,
                    undo_app,
                    lambda: reconciliation.undo_statement_import(cenario.admin, batch_id=importacao.pk),
                )
                assert prontos[undo_app].wait(timeout=5)
                esperar_lock_do_observador(undo_app, observer_pid)

                create_futuro = pool.submit(
                    executar,
                    create_app,
                    lambda: reconciliation.create_entry_from_line(
                        cenario.admin,
                        line_id=str(linha.pk),
                        category_id=cenario.categoria.pk,
                    ),
                )
                assert prontos[create_app].wait(timeout=5)
                esperar_lock_do_observador(create_app, observer_pid)
            # Sair da transação libera a conta somente depois que os dois
            # workers foram observados esperando pela mesma sessão.
        finally:
            with connection.cursor() as cursor:
                cursor.execute("RESET application_name")

        undo_resultado, undo_erro = undo_futuro.result(timeout=20)
        create_resultado, create_erro = create_futuro.result(timeout=20)

    assert undo_erro is None, undo_erro
    assert undo_resultado == (2, 0)
    assert create_resultado is None
    assert isinstance(create_erro, ValueError)
    assert str(create_erro) == "Linha de extrato não encontrada."
    assert not BankStatementImport.objects.filter(pk=importacao.pk).exists()
    assert not BankStatementLine.objects.filter(pk__in=linhas_ids).exists()
    assert CashFlowEntry.objects.count() == entradas_antes


def test_desfazer_lote_aborta_se_conciliacao_adiciona_conta_ao_grafo(cenario):
    """O undo aborta se uma conciliação concorrente revela conta não travada."""
    from banking.models import FinancialAccount

    importacao = lote(cenario)
    linha = BankStatementLine.objects.get(import_batch=importacao, amount=Decimal("-10.00"))
    assert linha.status == "novo"
    destino = FinancialAccount.objects.create(
        owner=cenario.dono,
        institution=cenario.conta.institution,
        account_name="Destino sintético do undo concorrente",
        currency="BRL",
        initial_balance_date=date(2026, 1, 1),
    )
    CashFlowCategory.objects.create(
        category_name="Transferência sintética para conta extra",
        kind=CATEGORY_KIND_TRANSFER,
    )
    save_transfer_destination_accesses(cenario.admin, {cenario.conta.pk, destino.pk})
    ids_antes = set(CashFlowEntry.objects.values_list("pk", flat=True))

    def conciliar_transferencia_sem_commit():
        FinancialAccount.objects.select_for_update().get(pk=cenario.conta.pk)
        reconciliation.transfer_from_line(
            cenario.admin,
            line_id=linha.pk,
            other_account_id=destino.pk,
        )

    _, erro = com_primeira_operacao_aberta(
        lambda: reconciliation.undo_statement_import(cenario.admin, batch_id=importacao.pk),
        conciliar_transferencia_sem_commit,
    )

    assert isinstance(erro, ValueError)
    assert str(erro) == "A conciliação mudou durante a operação. Tente novamente."
    assert BankStatementImport.objects.filter(pk=importacao.pk).exists()
    assert BankStatementLine.objects.filter(import_batch=importacao).count() == 2
    linha.refresh_from_db()
    assert linha.status == LINE_STATUS_RECONCILED
    assert linha.matched_entry_id is not None
    novas_entradas = list(CashFlowEntry.objects.exclude(pk__in=ids_antes).order_by("id"))
    assert len(novas_entradas) == 2
    assert {entry.account_id for entry in novas_entradas} == {cenario.conta.pk, destino.pk}
    assert all(entry.status == STATUS_REALIZED for entry in novas_entradas)

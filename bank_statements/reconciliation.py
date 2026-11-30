"""Casos de uso de conciliação bancária (Bancos > Conciliação).

Uma linha de extrato só concilia com um lançamento da mesma conta, do mesmo
sinal (receita para valor positivo, despesa para negativo) e do mesmo valor.
Desfazer uma conciliação sempre devolve o lançamento para "vencidos", nunca
para um status inferido. Ignorar só é permitido para linhas ainda novas.

Quando o lançamento já está realizado com a mesma data e valor da linha, a
conciliação apenas vincula os dois: não tenta realizá-lo de novo, porque
`mark_transaction_realized` recusa lançamentos já realizados e a operação
falharia sempre. Realizado em outra data ou por outro valor, a conciliação
corrige a realização pela linha: o extrato é o fato, e conciliar é a
autorização (ver `_conciliar_corrigindo_realizacao`).

Períodos fechados bloqueiam conciliação que realiza ou altera o lançamento,
e conciliar uma ponta de transferência interna realiza a contraparte junto —
as duas pontas nunca ficam em estados diferentes. A exceção é o vínculo puro
(parágrafo acima): ele não muda saldo, então vale em mês fechado.

Excluir o lançamento vinculado a uma linha conciliada (ver
`transactions.services.delete_transaction_or_operation`) não apaga a linha
nem recusa a exclusão: a linha volta para "novo", como se nunca tivesse sido
conciliada -- o extrato continua existindo, só sem lançamento vinculado.
"""
from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import timedelta
from decimal import Decimal

from django.db import transaction as db_transaction
from django.db.models import Q
from django.utils.translation import gettext

from banking.models import FinancialAccount
from banking.services import accessible_account_ids, can_access_account
from core import regional
from core.domain.finance import (
    CATEGORY_KIND_TRANSFER,
    ENTRY_TYPE_EXPENSE,
    ENTRY_TYPE_INCOME,
    STATUS_REALIZED,
)
from transactions.models import CashFlowCategory, CashFlowEntry
from transactions.services import (
    TransactionRequest,
    _entry_graph_ids,
    _lock_entry_graph,
    assert_entry_period_open,
    assert_transfer_destination_authorized,
    counterparty_accounts_for_transfer,
    create_transaction_batch,
    is_month_closed,
    list_categories,
    lock_accounts,
    realize_transaction,
    unrealize_transaction,
)

from .models import (
    LINE_STATUS_IGNORED,
    LINE_STATUS_NEW,
    LINE_STATUS_RECONCILED,
    BankStatementImport,
    BankStatementLine,
)

_CANDIDATE_LIMIT = 10


def pending_statement_lines_for_user(user, limit: int = 100) -> Iterable[BankStatementLine]:
    """Linhas novas (não conciliadas nem ignoradas) visíveis para `user`."""
    account_ids = accessible_account_ids(user, "view")
    if not account_ids:
        return BankStatementLine.objects.none()
    return BankStatementLine.objects.select_related(
        "account__owner", "account__institution"
    ).filter(account_id__in=account_ids, status=LINE_STATUS_NEW)[:limit]


def reconciled_statement_batches_for_user(user, limit: int = 20) -> list[BankStatementImport]:
    """Lotes de importação com ao menos uma linha conciliada, do mais recente
    ao mais antigo, cada um com suas linhas conciliadas em `.reconciled_lines`.

    A tela de Conciliação mostrava as últimas 25 linhas conciliadas como
    lista plana -- sem nenhuma relação visível com o lote que as trouxe,
    então uma importação de 6 linhas conciliadas enchia a lista sozinha e
    empurrava conciliações de outros lotes pra fora. Agrupar por lote (que já
    é o nível em que a importação e o "desfazer importação" operam) resolve
    os dois problemas de uma vez: cada lote aparece uma vez, recolhido, com
    sua contagem, e expande para mostrar as linhas dele.
    """
    account_ids = accessible_account_ids(user, "view")
    if not account_ids:
        return []
    reconciled = BankStatementLine.objects.filter(
        account_id__in=account_ids, status=LINE_STATUS_RECONCILED, matched_entry__isnull=False
    )
    candidate_batch_ids = reconciled.values_list("import_batch_id", flat=True).distinct()
    batches = list(
        BankStatementImport.objects.select_related("account__owner", "account__institution")
        .filter(id__in=candidate_batch_ids)
        .order_by("-created_at", "-id")[:limit]
    )
    lines_by_batch: dict[int, list[BankStatementLine]] = {}
    for line in reconciled.select_related(
        "account__owner", "account__institution", "matched_entry"
    ).filter(import_batch_id__in=[batch.id for batch in batches]).order_by("-statement_date", "-id"):
        lines_by_batch.setdefault(line.import_batch_id, []).append(line)
    for batch in batches:
        batch.reconciled_lines = lines_by_batch.get(batch.id, [])
    return batches


def _mesmo_valor(value) -> Q:
    """O valor previsto ou, se realizado, o valor realizado igual ao da linha.

    Realizado por outro valor (reembolso previsto em 495,00 e pago 495,34), o
    lançamento vale pelo realizado: buscar só pelo previsto o deixava sem
    candidato, e a linha virava um lançamento duplicado."""
    return Q(entry_amount=value) | Q(status=STATUS_REALIZED, realized_amount=value)


# Virada do mês: a conta que vence no fim de um mês e é paga no começo do
# seguinte (o vencimento caiu no sábado, 31; o banco debitou na segunda, 2), ou
# o contrário. O lançamento em aberto com vencimento a até estes dias da linha
# é candidato mesmo estando no mês vizinho. Sem isso a linha ficava sem
# candidato e virava um lançamento novo, ao lado do previsto ainda em aberto.
JANELA_DA_VIRADA = timedelta(days=7)


def _na_virada(entry: CashFlowEntry, line: BankStatementLine) -> bool:
    """Se `entry`, de outro mês, é candidato de `line` pela virada do mês."""
    return entry.status != STATUS_REALIZED and abs(entry.due_date - line.statement_date) <= JANELA_DA_VIRADA


def _e_candidato_pela_data(entry: CashFlowEntry, line: BankStatementLine) -> bool:
    mesmo_mes = (entry.due_date.year, entry.due_date.month) == (line.statement_date.year, line.statement_date.month)
    return mesmo_mes or _na_virada(entry, line)


def candidate_entries_for_line(line: BankStatementLine, limit: int = _CANDIDATE_LIMIT):
    """Lançamentos candidatos a conciliar com `line`: mesma conta, mesmo
    sinal (receita se valor > 0, despesa se < 0), mesmo valor absoluto, com
    vencimento no mês do extrato -- ou, se ainda em aberto, a poucos dias da
    linha no mês vizinho (ver `JANELA_DA_VIRADA`).

    O teto é o mês inteiro, não a data do extrato: um recebimento alguns dias
    antes do vencimento (ex. aluguel que cai dia 11 com vencimento dia 12) é
    comum e não deve ficar sem candidato só porque a data do extrato é
    anterior à do lançamento.

    Lançamento que já tem outra linha de extrato conciliada não é candidato:
    `reconcile_line_with_entry` recusa (um lançamento, uma linha ativa), então
    oferecê-lo só levaria a um erro no clique.
    """
    from reports.services import add_months

    value = abs(line.amount)
    entry_type = ENTRY_TYPE_INCOME if line.amount > 0 else ENTRY_TYPE_EXPENSE
    month_start = line.statement_date.replace(day=1)
    month_end_exclusive = add_months(month_start, 1)
    no_mes = Q(due_date__gte=month_start, due_date__lt=month_end_exclusive)
    na_virada = ~Q(status=STATUS_REALIZED) & Q(
        due_date__gte=line.statement_date - JANELA_DA_VIRADA,
        due_date__lte=line.statement_date + JANELA_DA_VIRADA,
    )
    return (
        CashFlowEntry.objects.filter(
            _mesmo_valor(value),
            no_mes | na_virada,
            account_id=line.account_id,
            entry_type=entry_type,
        )
        .exclude(statement_matches__status=LINE_STATUS_RECONCILED)
        .order_by("-due_date", "-id")[:limit]
    )


def linha_parecida_ja_conciliada(line: BankStatementLine) -> BankStatementLine | None:
    """Outra linha da mesma conta, data e valor, já conciliada.

    É o sinal de que `line` é a mesma transação, reimportada com o texto do
    banco levemente diferente: a deduplicação por `line_hash` depende do texto
    exato, e o mesmo Itaú já exportou a mesma transferência como
    "PIX TRANSF MARIANO01/10" num PDF e "PIX TRANSF MARIANO01 10" (barra por
    espaço) num OFX seguinte. A reimportação não é reconhecida como duplicata,
    e o lançamento que já existe some da lista de candidatos de
    `candidate_entries_for_line` porque já está vinculado à linha antiga —
    sem este aviso, a tela cairia direto em "Cria lançamento", e criar
    lançaria a mesma transferência duas vezes. `None` quando não há sinal."""
    return linhas_repetidas([line])[line.id].ja_conciliada


def linha_igual_de_importacao_anterior(line: BankStatementLine) -> BankStatementLine | None:
    """Outra linha da mesma conta, data e valor, ainda pendente, de uma importação anterior.

    É o mesmo sinal de `linha_parecida_ja_conciliada`, antes de a primeira linha
    ser conciliada: o mesmo período importado em dois arquivos (o PDF e depois o
    OFX) deixa as duas pendentes, com textos diferentes, e criar as duas lançaria
    tudo em dobro. Só a linha da importação mais nova é apontada; a mais antiga
    segue o plano normal. Linha de texto idêntico não entra: se o hash não a
    barrou, ela é outra ocorrência do mesmo movimento (dois Pix iguais no dia,
    ver `adapters.numerar_repeticoes`), não a mesma."""
    return linhas_repetidas([line])[line.id].de_importacao_anterior


def desempatar_pelo_dia(line: BankStatementLine, candidates: list[CashFlowEntry]) -> list[CashFlowEntry]:
    """Entre vários candidatos, o único na data da linha (realizado nela, ou
    vencendo nela se ainda aberto), se houver; senão, todos.

    Duas compras iguais no mesmo mês (o mesmo Pix de 5.420,00 nos dias 19 e 23)
    empatavam por mês e valor, e as duas linhas ficavam para escolha manual.

    Na virada do mês a recorrência empata sempre: o pagamento de 02/11 vê o
    vencimento de 31/10, ainda aberto, e o de 30/11, já projetado. Vale o do mês
    vizinho quando ele é o único em aberto a poucos dias da linha (ver
    `JANELA_DA_VIRADA`); dois por perto continuam para escolha manual."""
    if len(candidates) < 2:
        return candidates
    mesmo_dia = [entry for entry in candidates if (entry.realized_date or entry.due_date) == line.statement_date]
    if len(mesmo_dia) == 1:
        return mesmo_dia
    por_perto = [entry for entry in candidates if _na_virada(entry, line)]
    mes_da_linha = (line.statement_date.year, line.statement_date.month)
    if len(por_perto) == 1 and (por_perto[0].due_date.year, por_perto[0].due_date.month) != mes_da_linha:
        return por_perto
    return candidates


def candidate_entries_for_lines(
    lines: Iterable[BankStatementLine], limit: int = _CANDIDATE_LIMIT
) -> dict[int, list[CashFlowEntry]]:
    """Candidatos a conciliar para várias linhas de uma vez.

    Mesmo critério e mesmo limite de `candidate_entries_for_line` (teto no
    mês inteiro, não na data do extrato). Busca numa única consulta o conjunto
    que cobre as contas, os valores e a união dos meses das linhas, e aplica o
    critério exato de cada linha em Python -- resultado idêntico ao de chamar a
    versão de uma linha para cada."""
    from reports.services import add_months

    lines = list(lines)
    if not lines:
        return {}

    # Uma consulta para todas as linhas: agrupar por (conta, tipo, valor) dava
    # uma consulta por linha sempre que os valores não se repetiam, que é o caso
    # comum de um extrato (compras, Pix), e a tela a refazia a cada clique.
    values = {abs(line.amount) for line in lines}
    earliest_month_start = min(line.statement_date.replace(day=1) for line in lines)
    latest_month_end_exclusive = add_months(max(line.statement_date.replace(day=1) for line in lines), 1)
    pool = list(
        CashFlowEntry.objects.filter(
            Q(entry_amount__in=values) | Q(status=STATUS_REALIZED, realized_amount__in=values),
            account_id__in={line.account_id for line in lines},
            # A folga cobre a virada do mês das linhas das pontas.
            due_date__gte=earliest_month_start - JANELA_DA_VIRADA,
            due_date__lt=latest_month_end_exclusive + JANELA_DA_VIRADA,
        )
        .exclude(statement_matches__status=LINE_STATUS_RECONCILED)
        # A tela mostra o valor do candidato na moeda da conta dele.
        .select_related("account")
        .order_by("-due_date", "-id")
    )
    candidates_by_line: dict[int, list[CashFlowEntry]] = {}
    for line in lines:
        value = abs(line.amount)
        entry_type = ENTRY_TYPE_INCOME if line.amount > 0 else ENTRY_TYPE_EXPENSE
        candidates_by_line[line.id] = [
            entry for entry in pool
            if entry.account_id == line.account_id
            and entry.entry_type == entry_type
            # O mesmo critério de `_mesmo_valor`.
            and (entry.entry_amount == value or (entry.status == STATUS_REALIZED and entry.realized_amount == value))
            and _e_candidato_pela_data(entry, line)
        ][:limit]

    return candidates_by_line


# Recorrência cujo valor varia (energia, condomínio, cartão): o lançamento
# projetado serve de candidato se o valor do extrato estiver até esta fração
# acima ou abaixo do previsto e a data a poucos dias do vencimento. Só vale para
# recorrência ainda não realizada: um lançamento avulso com valor diferente é
# outro lançamento, não o mesmo com valor variável.
TOLERANCIA_DO_VALOR = Decimal("0.25")
JANELA_DA_RECORRENCIA = timedelta(days=5)


def candidatos_aproximados(line: BankStatementLine, limit: int = 3) -> list[CashFlowEntry]:
    """Recorrências abertas da conta, de mesmo sinal, com valor e data próximos.

    Não inclui as de valor exato: essas são os candidatos normais
    (`candidate_entries_for_line`). Ordena pela data mais próxima e, em empate,
    pelo valor mais próximo."""
    return candidatos_aproximados_por_linha([line], limit=limit)[line.id]


def candidatos_aproximados_por_linha(
    lines: Iterable[BankStatementLine], limit: int = 3
) -> dict[int, list[CashFlowEntry]]:
    """`candidatos_aproximados` de várias linhas, com uma consulta só."""
    lines = list(lines)
    if not lines:
        return {}
    abertas = list(
        CashFlowEntry.objects.filter(
            account_id__in={line.account_id for line in lines},
            is_recurring=True,
            due_date__gte=min(line.statement_date for line in lines) - JANELA_DA_RECORRENCIA,
            due_date__lte=max(line.statement_date for line in lines) + JANELA_DA_RECORRENCIA,
        )
        .exclude(status=STATUS_REALIZED)
        .exclude(statement_matches__status=LINE_STATUS_RECONCILED)
    )
    por_linha: dict[int, list[CashFlowEntry]] = {}
    for line in lines:
        valor = abs(line.amount)
        tipo = ENTRY_TYPE_INCOME if line.amount > 0 else ENTRY_TYPE_EXPENSE
        candidatos = [
            entry for entry in abertas
            if entry.account_id == line.account_id
            and entry.entry_type == tipo
            and abs(entry.due_date - line.statement_date) <= JANELA_DA_RECORRENCIA
            and valor * (1 - TOLERANCIA_DO_VALOR) <= entry.entry_amount <= valor * (1 + TOLERANCIA_DO_VALOR)
            and entry.entry_amount != valor
        ]
        por_linha[line.id] = sorted(
            candidatos,
            key=lambda c, line=line, valor=valor: (
                abs((c.due_date - line.statement_date).days), abs(c.entry_amount - valor), c.id
            ),
        )[:limit]
    return por_linha


@dataclass(frozen=True)
class Repetidas:
    """As linhas que podem ser a mesma transação de uma linha (ver as duas funções abaixo)."""

    ja_conciliada: BankStatementLine | None = None
    de_importacao_anterior: BankStatementLine | None = None


def linhas_repetidas(lines: Iterable[BankStatementLine]) -> dict[int, Repetidas]:
    """`linha_parecida_ja_conciliada` e `linha_igual_de_importacao_anterior` de
    várias linhas, com uma consulta só."""
    lines = list(lines)
    if not lines:
        return {}
    outras: dict[tuple, list[BankStatementLine]] = {}
    for outra in (
        BankStatementLine.objects.filter(
            account_id__in={line.account_id for line in lines},
            statement_date__in={line.statement_date for line in lines},
            amount__in={line.amount for line in lines},
            status__in=(LINE_STATUS_RECONCILED, LINE_STATUS_NEW),
        )
        .select_related("matched_entry", "import_batch")
        .order_by("id")
    ):
        outras.setdefault((outra.account_id, outra.statement_date, outra.amount), []).append(outra)
    resultado: dict[int, Repetidas] = {}
    for line in lines:
        mesmas = [
            outra for outra in outras.get((line.account_id, line.statement_date, line.amount), ())
            if outra.id != line.id
        ]
        conciliadas = [
            outra for outra in mesmas
            if outra.status == LINE_STATUS_RECONCILED and outra.matched_entry_id is not None
        ]
        texto = line.description.strip().upper()
        anteriores = [
            outra for outra in mesmas
            if outra.status == LINE_STATUS_NEW
            and outra.import_batch_id < line.import_batch_id
            and outra.description.strip().upper() != texto
        ]
        resultado[line.id] = Repetidas(
            ja_conciliada=conciliadas[-1] if conciliadas else None,
            de_importacao_anterior=anteriores[0] if anteriores else None,
        )
    return resultado


_FALLBACK_CATEGORY_NAME = "Outros"


def _category_hint(description: str) -> str | None:
    """Extrai o prefixo de categoria de uma descrição de linha de extrato.

    Adapters de PDF (ex. `GenialPdfStatementAdapter`) gravam a descrição como
    "<categoria do extrato> - <descrição>" - é a mesma categoria que aparece
    numa linha antes da descrição do lançamento no PDF original. CSV/OFX não
    seguem esse formato, então o prefixo simplesmente não bate com nenhuma
    categoria cadastrada e a sugestão cai no fallback.
    """
    prefix, sep, _ = description.partition(" - ")
    return prefix.strip() if sep else None


def suggested_category_for_line(line: BankStatementLine) -> CashFlowCategory | None:
    """Categoria sugerida para criar um lançamento a partir da linha.

    Vem do histórico (a categoria mais frequente que o usuário deu à mesma
    descrição, sem contar "Outros"), depois da categoria do banco e do prefixo
    do extrato, e por último de "Outros". Ver `classificacao`. O prefixo ficou
    atrás do histórico porque o rótulo do banco erra de vez em quando: o PDF da
    Genial chama o aluguel de ações de "Rendimentos"."""
    from .classificacao import sugerir_para_linha

    return sugerir_para_linha(line).categoria


def _get_line_in_scope(
    user, line_id, action: str = "view", *, for_update: bool = False
) -> BankStatementLine:
    if not line_id:
        raise ValueError(gettext("Linha de extrato inválida."))
    lines = BankStatementLine.objects.select_related("account")
    try:
        line = lines.get(id=line_id)
    except BankStatementLine.DoesNotExist as exc:
        raise ValueError(gettext("Linha de extrato não encontrada.")) from exc
    if not can_access_account(user, line.account_id, action):
        raise ValueError(gettext("Acesso negado: você não tem permissão para acessar esta linha de extrato."))
    if for_update:
        # A criação a partir do extrato também passa por este caminho. Ela
        # precisa disputar a conta antes da linha, como a desconciliação.
        lock_accounts((line.account_id,))
        try:
            current = lines.select_for_update(of=("self",)).get(pk=line.pk)
        except BankStatementLine.DoesNotExist as exc:
            raise ValueError(gettext("Linha de extrato não encontrada.")) from exc
        if current.account_id != line.account_id:
            raise ValueError(gettext("A conciliação mudou durante a operação. Tente novamente."))
        if not can_access_account(user, current.account_id, action):
            raise ValueError(gettext("Acesso negado: você não tem permissão para acessar esta linha de extrato."))
        line = current
    return line


def _locked_entry_for_update(entry_id, *, extra_account_ids=()) -> CashFlowEntry:
    """Bloqueia a conta e o grafo antes de qualquer linha de extrato."""
    try:
        snapshot = CashFlowEntry.objects.get(id=entry_id)
    except CashFlowEntry.DoesNotExist as exc:
        raise ValueError(gettext("Lançamento não encontrado.")) from exc

    try:
        current, _locked_entries = _lock_entry_graph(
            snapshot, extra_account_ids=extra_account_ids
        )
    except CashFlowEntry.DoesNotExist as exc:
        raise ValueError(gettext("Lançamento não encontrado.")) from exc
    return current


def rendimentos_agrupados(lines) -> list[dict]:
    """Rendimentos pendentes agrupados por conta e mês, para aplicar de uma vez.

    O extrato do Mercado Pago lista o rendimento de cada dia (R$ 0,02 por dia);
    a linha continua sendo importada uma a uma, para a conferência de saldo
    bater, mas não faz sentido pedir uma decisão por linha. Entram as linhas
    cujo plano é criar lançamento na categoria "Rendimentos"."""
    from . import extrato

    grupos: dict[tuple[int, int, int], dict] = {}
    for line in lines:
        plano = getattr(line, "plano", None)
        if plano is None or plano.acao != extrato.CRIA or plano.sugestao is None:
            continue
        categoria = plano.sugestao.categoria
        if categoria is None or categoria.category_name.strip().lower() != "rendimentos":
            continue
        chave = (line.account_id, line.statement_date.year, line.statement_date.month)
        grupo = grupos.setdefault(
            chave,
            {"conta": line.account, "mes": line.statement_date.replace(day=1), "quantidade": 0,
             "total": Decimal("0.00"), "line_ids": []},
        )
        grupo["quantidade"] += 1
        grupo["total"] += line.amount
        grupo["line_ids"].append(line.id)
    return sorted(grupos.values(), key=lambda g: (g["mes"], g["conta"].id), reverse=True)


def reconciliation_view_data(user, target_line_id: int | None = None) -> dict:
    """Dados para a tela de conciliação: linhas pendentes, candidatos por
    linha e conciliações recentes agrupadas por lote de importação, com
    destaque opcional de uma linha alvo (usado após uma ação HTMX, para
    manter a linha visível mesmo que ela tenha saído da lista padrão)."""
    lines = list(pending_statement_lines_for_user(user))
    reconciled_batches = reconciled_statement_batches_for_user(user)

    target_line = None
    if target_line_id:
        try:
            target_line = BankStatementLine.objects.select_related(
                "account__owner", "account__institution", "matched_entry"
            ).get(id=target_line_id)
        except BankStatementLine.DoesNotExist:
            target_line = None
        if target_line is not None and not can_access_account(user, target_line.account_id, "view"):
            target_line = None

    target_batch_id = None
    if target_line is not None:
        if target_line.status == LINE_STATUS_RECONCILED:
            target_batch_id = target_line.import_batch_id
            batch = next((b for b in reconciled_batches if b.id == target_batch_id), None)
            if batch is None:
                batch = BankStatementImport.objects.select_related(
                    "account__owner", "account__institution"
                ).get(id=target_batch_id)
                batch.reconciled_lines = [target_line]
                reconciled_batches = [batch, *reconciled_batches]
            elif all(existing.id != target_line.id for existing in batch.reconciled_lines):
                batch.reconciled_lines = [target_line, *batch.reconciled_lines]
        elif all(existing.id != target_line.id for existing in lines):
            lines = [target_line, *lines]

    # Candidatos anexados diretamente em cada linha (em vez de um dict
    # separado por id) porque o Django Template Language não suporta lookup
    # de dicionário por variável (`candidates[line.id]`); anexar o atributo
    # aqui é mais simples do que registrar um template filter só para isso.
    from . import extrato
    from .classificacao import Contexto, sugerir_para_linha

    contexto = Contexto()
    candidates_by_line = candidate_entries_for_lines(lines)
    planos = {plano.linha.id: plano for plano in extrato.planejar(
        user, lines, contexto=contexto, candidatos_por_linha=candidates_by_line
    )}
    # "Transferir": a saída vai para uma conta que o usuário pode receber; a
    # entrada vem de uma conta em que ele pode lançar.
    contas_de_destino = counterparty_accounts_for_transfer(user)
    contas_de_origem = list(
        FinancialAccount.objects.select_related("owner", "institution")
        .filter(id__in=accessible_account_ids(user, "create"))
        .order_by("owner__name", "institution__institution_name", "account_name")
    )
    for line in lines:
        contas = contas_de_destino if line.amount < 0 else contas_de_origem
        line.contas_para_transferir = [conta for conta in contas if conta.id != line.account_id]
        line.transfere_entre_moedas = any(
            conta.currency != line.account.currency for conta in line.contas_para_transferir
        )
        line.reconcile_candidates = candidates_by_line.get(line.id, [])
        plano = planos.get(line.id)
        line.plano = plano
        suggested = (
            plano.sugestao.categoria if plano is not None and plano.sugestao is not None
            else sugerir_para_linha(line, contexto=contexto).categoria
        )
        line.suggested_category_id = suggested.id if suggested else None
        line.confiavel = plano is not None and plano.confiavel
    # O que pede atenção vem primeiro; o que o plano resolve com segurança (ver
    # `extrato.Plano.confiavel`) fica no fim, na mesma ordem de antes.
    lines.sort(key=lambda line: line.confiavel)

    return {
        "lines": lines,
        "rendimentos_agrupados": rendimentos_agrupados(lines),
        "reconciled_batches": reconciled_batches,
        "target_line_id": target_line.id if target_line else None,
        "target_batch_id": target_batch_id,
        # Transferência fica fora do "Criar": ela tem outra ponta e sai por "Transferir".
        "categories": list(list_categories().exclude(kind=CATEGORY_KIND_TRANSFER).order_by("category_name")),
    }


@db_transaction.atomic
def reconcile_line_with_entry(
    user, *, line_id, entry_id, audit_context=None, aceitar_valor_diferente: bool = False,
    autorizar_meses: bool = False,
) -> BankStatementLine:
    """Concilia uma linha de extrato com um lançamento existente.

    Realiza o lançamento com a data e o valor da linha (a menos que já
    esteja realizado com a mesma data/valor — ver nota de módulo). Ver
    `transactions.services.realize_transaction` para o tratamento de
    transferências internas (contraparte realizada junto).

    `aceitar_valor_diferente` vale só para recorrência ainda aberta (ver
    `candidatos_aproximados`): o lançamento é realizado pelo valor do extrato e
    o valor previsto fica como estava, para comparar previsto e realizado.

    Lançamento já realizado em outra data ou por outro valor tem a realização
    corrigida para a da linha (ver `_conciliar_corrigindo_realizacao`);
    `autorizar_meses` deixa essa correção reabrir mês fechado.
    """
    line_snapshot = _get_line_in_scope(user, line_id, "update")
    if not entry_id:
        raise ValueError(gettext("Selecione a linha do extrato e o lançamento a conciliar."))
    try:
        entry_scope = CashFlowEntry.objects.select_related("account").get(id=entry_id)
    except CashFlowEntry.DoesNotExist as exc:
        raise ValueError(gettext("Lançamento não encontrado.")) from exc
    if not can_access_account(user, entry_scope.account_id, "update"):
        raise ValueError(gettext("Acesso negado: você não tem permissão para acessar este lançamento."))
    entry = _locked_entry_for_update(entry_id, extra_account_ids=(line_snapshot.account_id,))
    line = _get_line_in_scope(user, line_id, "update", for_update=True)
    if (
        line.account_id != line_snapshot.account_id
        or line.status != line_snapshot.status
        or line.matched_entry_id != line_snapshot.matched_entry_id
        or line.statement_date != line_snapshot.statement_date
        or line.amount != line_snapshot.amount
    ):
        raise ValueError(gettext("A conciliação mudou durante a operação. Tente novamente."))
    # A autorização é revalidada depois dos locks: a leitura feita antes da
    # operação não pode ser a única barreira para uma mudança concorrente de
    # permissões ou de concessão de destino de transferência.
    if not can_access_account(user, line.account_id, "update"):
        raise ValueError(gettext("Acesso negado: você não tem permissão para acessar esta linha de extrato."))
    if not can_access_account(user, entry.account_id, "update"):
        raise ValueError(gettext("Acesso negado: você não tem permissão para acessar este lançamento."))
    # Uma transferência já realizada com a mesma data/valor não chama
    # `realize_transaction` abaixo. Revalide aqui para que esse atalho de
    # conciliação não contorne uma concessão de destino posteriormente
    # revogada.
    if entry.operation_type == "internal_transfer":
        assert_transfer_destination_authorized(user, entry, "update")

    if line.status != LINE_STATUS_NEW or line.matched_entry_id is not None:
        raise ValueError(gettext("Linha de extrato já conciliada ou ignorada."))
    if BankStatementLine.objects.filter(
        matched_entry_id=entry.id, status=LINE_STATUS_RECONCILED
    ).exclude(id=line.id).exists():
        raise ValueError(gettext("Lançamento já está conciliado com outra linha de extrato."))
    if line.account_id != entry.account_id:
        raise ValueError(gettext("A linha de extrato e o lançamento pertencem a contas diferentes."))

    expected_type = ENTRY_TYPE_INCOME if line.amount > 0 else ENTRY_TYPE_EXPENSE
    if entry.entry_type != expected_type:
        raise ValueError(gettext("Tipo do lançamento incompatível com o sinal da linha de extrato."))

    line_value = abs(line.amount)
    realizado_pelo_valor = entry.status == STATUS_REALIZED and entry.realized_amount == line_value
    if entry.entry_amount != line_value and not realizado_pelo_valor:
        variavel = aceitar_valor_diferente and entry.is_recurring and entry.status != STATUS_REALIZED
        if not variavel:
            raise ValueError(gettext("Valor do lançamento incompatível com a linha de extrato."))

    already_realized_matching = False
    if entry.status == STATUS_REALIZED:
        realizado = entry.realized_amount or entry.entry_amount
        if entry.realized_date == line.statement_date and realizado == line_value:
            already_realized_matching = True
        else:
            return _conciliar_corrigindo_realizacao(
                user, line, entry, line_value, audit_context=audit_context, autorizar_meses=autorizar_meses
            )

    # Vincular um lançamento que já está realizado, na mesma data e valor da
    # linha, não muda nenhum saldo nem nenhum lançamento: é só dizer que o
    # extrato confirma o que já estava lá. É o caso do histórico (meses
    # fechados, lançamentos digitados à mão antes de o extrato ser importado), e
    # exigir mês aberto aqui obrigaria a reabrir e fechar tudo para nada. Realizar
    # ou mudar o lançamento continua exigindo o mês aberto.
    if not already_realized_matching:
        assert_entry_period_open(entry, action_label="conciliar")
        if is_month_closed(entry.account, line.statement_date.year, line.statement_date.month):
            raise ValueError(
                gettext("Não é possível conciliar: mês %(mes)02d/%(ano)s fechado para a conta %(conta)s.") % {
                    "mes": line.statement_date.month, "ano": line.statement_date.year, "conta": entry.account,
                }
            )

    line.matched_entry = entry
    line.status = LINE_STATUS_RECONCILED
    line.save(update_fields=["matched_entry", "status", "updated_at"])

    if not already_realized_matching:
        realize_transaction(
            entry,
            realized_date=line.statement_date,
            realized_amount=line_value,
            audit_context=audit_context, user=user,
        )

    return line


MOTIVO_DA_CORRECAO = "Conciliação: realização corrigida pela data e valor do extrato"


def _conciliar_corrigindo_realizacao(
    user, line: BankStatementLine, entry: CashFlowEntry, line_value: Decimal, *, audit_context, autorizar_meses: bool
) -> BankStatementLine:
    """Concilia um lançamento já realizado em outra data ou por outro valor.

    O extrato é o fato: escolher o lançamento e conciliar é a autorização para
    trocar a data e o valor realizados pelos da linha (o previsto não muda).
    Numa transferência só a ponta desta conta muda de data, porque cada ponta
    tem a sua; o valor, espelhado entre as duas na mesma moeda, não é corrigido
    por aqui. Mês fechado só com `autorizar_meses`, e o saldo de fechamento tem
    de ficar igual (`meses_reabertos`): na prática, só a data muda dentro do mês.
    """
    from core.services import log_audit_event
    from transactions.services import transfer_counterparty

    from .meses import meses_fechados, meses_reabertos

    antes_data = entry.realized_date
    antes_valor = entry.realized_amount or entry.entry_amount
    if entry.operation_type == "internal_transfer" and antes_valor != line_value:
        contraparte = transfer_counterparty(entry)
        if contraparte is not None and contraparte.account.currency == entry.account.currency:
            raise ValueError(
                gettext("A transferência foi realizada por outro valor: corrija a transferência antes de conciliar.")
            )
    meses = {
        (entry.account_id, dia.year, dia.month) for dia in (antes_data, line.statement_date) if dia is not None
    }
    if not autorizar_meses and meses_fechados(meses):
        raise ValueError(
            gettext("Corrigir a data ou o valor realizado mexe em mês fechado: use o botão Conciliar da própria linha.")
        )
    with meses_reabertos(
        user, meses, autorizar=autorizar_meses, motivo=MOTIVO_DA_CORRECAO, audit_context=audit_context
    ):
        entry.realized_date = line.statement_date
        entry.realized_amount = line_value
        entry.save(update_fields=["realized_date", "realized_amount", "updated_at"])
        line.matched_entry = entry
        line.status = LINE_STATUS_RECONCILED
        line.save(update_fields=["matched_entry", "status", "updated_at"])
    log_audit_event(
        "cash_flow_entry", entry.id, "update",
        old_values={"realized_date": antes_data.isoformat() if antes_data else None, "realized_amount": str(antes_valor)},
        new_values={"realized_date": line.statement_date.isoformat(), "realized_amount": str(line_value)},
        user=user, request_context=audit_context, summary=MOTIVO_DA_CORRECAO + ".",
    )
    line.correcao = correcao_da_realizacao(entry_antes=(antes_data, antes_valor), line=line)
    return line


def correcao_da_realizacao(*, entry_antes: tuple, line: BankStatementLine) -> str:
    """Texto do que a conciliação corrige na realização, para a tela."""
    data, valor = entry_antes
    partes = []
    if data != line.statement_date:
        partes.append(gettext("data de %(antes)s para %(depois)s") % {
            "antes": regional.formatar_data(data), "depois": regional.formatar_data(line.statement_date),
        })
    if valor != abs(line.amount):
        partes.append(gettext("valor de %(antes)s para %(depois)s") % {"antes": valor, "depois": abs(line.amount)})
    if len(partes) == 2:
        return gettext("%(primeira)s e %(segunda)s") % {"primeira": partes[0], "segunda": partes[1]}
    return "".join(partes)


@db_transaction.atomic
def undo_reconciliation(user, *, line_id) -> BankStatementLine:
    """Desfaz a conciliação de uma linha, revertendo o lançamento vinculado
    para "vencidos" (e sua contraparte de transferência, se houver)."""
    line_snapshot = _get_line_in_scope(user, line_id, "update")
    if line_snapshot.status != LINE_STATUS_RECONCILED or line_snapshot.matched_entry_id is None:
        raise ValueError(gettext("Linha de extrato não está conciliada."))

    entry = _locked_entry_for_update(
        line_snapshot.matched_entry_id, extra_account_ids=(line_snapshot.account_id,)
    )
    locked_lines = _lock_lines_for_reconciliation(entry, line_snapshot.pk)
    line = next((item for item in locked_lines if item.pk == line_snapshot.pk), None)
    if line is None:
        raise ValueError(gettext("Linha de extrato não encontrada."))
    if line.status != LINE_STATUS_RECONCILED or line.matched_entry_id is None:
        raise ValueError(gettext("Linha de extrato não está conciliada."))
    if (
        line.matched_entry_id != line_snapshot.matched_entry_id
        or line.account_id != line_snapshot.account_id
    ):
        raise ValueError(gettext("A conciliação mudou durante a operação. Tente novamente."))
    if not can_access_account(user, line.account_id, "update"):
        raise ValueError(gettext("Acesso negado: você não tem permissão para acessar esta linha de extrato."))
    if not can_access_account(user, entry.account_id, "update"):
        raise ValueError(gettext("Acesso negado: você não tem permissão para acessar este lançamento."))
    if entry.operation_type == "internal_transfer":
        # Mesmo que a transferência já esteja desrealizada, devolver a linha
        # da outra ponta altera dados da conta destino e exige o grant vigente.
        assert_transfer_destination_authorized(user, entry, "update")
    if entry.status == STATUS_REALIZED:
        unrealize_transaction(entry, user=user)

    line.matched_entry = None
    line.status = LINE_STATUS_NEW
    line.save(update_fields=["matched_entry", "status", "updated_at"])
    line.outras_pontas_devolvidas = _devolver_linha_da_outra_ponta(entry, locked_lines=locked_lines)
    return line


def _lock_lines_for_reconciliation(entry: CashFlowEntry, line_id) -> list[BankStatementLine]:
    """Bloqueia a linha escolhida e as linhas da contraparte em ordem de id.

    O grafo financeiro já deve estar bloqueado antes desta função.
    """
    from transactions.services import transfer_counterparty

    entry_ids = {entry.id}
    counterpart = transfer_counterparty(entry)
    if counterpart is not None:
        entry_ids.add(counterpart.id)
    return list(
        BankStatementLine.objects.select_for_update(of=("self",))
        .filter(
            Q(id=line_id)
            | Q(matched_entry_id__in=entry_ids, status=LINE_STATUS_RECONCILED)
        )
        .order_by("id")
    )


def _devolver_linha_da_outra_ponta(
    entry: CashFlowEntry, *, locked_lines: list[BankStatementLine]
) -> int:
    """Devolve a "novo" a linha conciliada com a outra ponta da transferência.

    Desfazer a realização de uma ponta desfaz a da outra (as duas nunca ficam
    em estados diferentes). A linha da outra conta ficava "conciliada" com um
    lançamento que já não estava no saldo: a Situação das Contas mostrava o mês
    em dia e o saldo do CB já não batia com o extrato. Devolve quantas voltaram."""
    from transactions.services import transfer_counterparty

    if entry.operation_type != "internal_transfer":
        return 0
    contraparte = transfer_counterparty(entry)
    if contraparte is None:
        return 0
    devolvidas = 0
    for outra in locked_lines:
        if outra.matched_entry_id != contraparte.id or outra.status != LINE_STATUS_RECONCILED:
            continue
        outra.matched_entry = None
        outra.status = LINE_STATUS_NEW
        outra.save(update_fields=["matched_entry", "status", "updated_at"])
        devolvidas += 1
    return devolvidas


@db_transaction.atomic
def undo_statement_import(user, *, batch_id) -> tuple[int, int]:
    """Desfaz um lote de importação inteiro: lançamento, não extrato.

    Cada linha conciliada é desconciliada primeiro, pela mesma
    `undo_reconciliation` usada linha a linha -- o lançamento vinculado volta
    para "vencidos", nunca é apagado. Só depois o lote e as linhas (agora
    todas "novo" ou "ignorado") são removidos.

    Um lançamento criado a partir de uma linha (`create_entry_from_line`)
    permanece no sistema, só desvinculado: excluí-lo é decisão do usuário na
    tela de Transações, não uma consequência automática de desfazer a
    importação.

    Fatura de cartão de crédito fica de fora de propósito: lá uma linha
    conciliada aponta só para a primeira parcela de uma série
    (`fatura.processar`), e desconciliar essa única ponta não alcançaria as
    parcelas futuras já geradas em outras contas/meses. Desfazer uma fatura
    processada é feito pela tela de Fatura, não por aqui.
    """
    try:
        batch = BankStatementImport.objects.select_related("account").get(id=batch_id)
    except BankStatementImport.DoesNotExist as exc:
        raise ValueError(gettext("Lote de importação não encontrado.")) from exc
    if not can_access_account(user, batch.account_id, "update"):
        raise ValueError(gettext("Acesso negado: você não tem permissão para acessar este lote de importação."))
    if batch.account.is_credit_card:
        raise ValueError(gettext(
            "Fatura de cartão de crédito não pode ser desfeita por aqui — "
            "use a tela de Fatura para reverter linha a linha."
        ))

    snapshots = list(BankStatementLine.objects.filter(import_batch_id=batch.id).order_by("id"))
    _graphs, account_ids, _entry_ids = _graphs_for_statement_lines(snapshots)
    account_ids.add(batch.account_id)
    # Cada grafo pode atravessar contas distintas. A união completa precisa
    # ser adquirida antes do primeiro grafo, sempre na ordem de lock_accounts.
    locked_accounts = lock_accounts(account_ids)
    # A espera pela conta pode permitir que o acesso ou o tipo da conta mude.
    # Revalide ambos com os dados atuais antes de reler ou alterar as linhas.
    if not can_access_account(user, batch.account_id, "update"):
        raise ValueError(gettext("Acesso negado: você não tem permissão para acessar este lote de importação."))
    if locked_accounts[batch.account_id].is_credit_card:
        raise ValueError(gettext(
            "Fatura de cartão de crédito não pode ser desfeita por aqui — "
            "use a tela de Fatura para reverter linha a linha."
        ))

    # Uma conciliação que estava em andamento pode ter confirmado enquanto
    # esperávamos pela conta. Use esse estado, como faz a operação individual.
    snapshots = list(BankStatementLine.objects.filter(import_batch_id=batch.id).order_by("id"))
    entries_by_graph, current_accounts, graph_entry_ids = _graphs_for_statement_lines(snapshots)
    if not current_accounts.issubset(account_ids):
        # Adquirir uma conta nova agora poderia inverter a ordem global.
        raise ValueError(gettext("A conciliação mudou durante a operação. Tente novamente."))
    for graph_key in sorted(entries_by_graph):
        try:
            _lock_entry_graph(entries_by_graph[graph_key])
        except CashFlowEntry.DoesNotExist as exc:
            raise ValueError(gettext("Lançamento não encontrado.")) from exc

    linhas_lote_ids = {line.id for line in snapshots}
    linhas = list(
        BankStatementLine.objects.select_for_update(of=("self",))
        .filter(
            Q(id__in=linhas_lote_ids)
            | Q(matched_entry_id__in=graph_entry_ids, status=LINE_STATUS_RECONCILED)
        )
        .order_by("id")
    )
    linhas_por_id = {line.id: line for line in linhas}
    for snapshot in snapshots:
        line = linhas_por_id.get(snapshot.id)
        if line is None or (
            line.account_id != snapshot.account_id
            or line.status != snapshot.status
            or line.matched_entry_id != snapshot.matched_entry_id
        ):
            raise ValueError(gettext("A conciliação mudou durante a operação. Tente novamente."))

    reconciled_count = 0
    for line in snapshots:
        if line.status == LINE_STATUS_RECONCILED and line.matched_entry_id:
            undo_reconciliation(user, line_id=line.id)
            reconciled_count += 1

    line_count = len(snapshots)
    batch.delete()
    return line_count, reconciled_count


def _graphs_for_statement_lines(lines):
    """Descobre as contas de todos os grafos antes de adquirir qualquer trava."""
    entries_by_graph: dict[tuple[int, ...], CashFlowEntry] = {}
    account_ids = {line.account_id for line in lines}
    graph_entry_ids: set[int] = set()
    matched_ids = {
        line.matched_entry_id for line in lines
        if line.status == LINE_STATUS_RECONCILED and line.matched_entry_id is not None
    }
    for entry in CashFlowEntry.objects.filter(pk__in=matched_ids).order_by("id"):
        entry_ids, graph_accounts = _entry_graph_ids(entry)
        entries_by_graph.setdefault(tuple(sorted(entry_ids)), entry)
        account_ids.update(graph_accounts)
        graph_entry_ids.update(entry_ids)
    return entries_by_graph, account_ids, graph_entry_ids


@db_transaction.atomic
def create_entry_from_line(user, *, line_id, category_id, audit_context=None) -> BankStatementLine:
    """Cria um lançamento novo a partir de uma linha de extrato e já a
    concilia com ele.

    Existe porque nem toda linha de extrato tem um lançamento prévio para
    conciliar - é o caso comum de taxas, impostos e rendimentos de corretora
    importados de PDF, que não passam por um cadastro manual antes do
    extrato chegar. O lançamento criado nasce "Realizado", com data e valor
    de realização iguais aos da linha (mesma convenção usada por
    `reconcile_line_with_entry`).
    """
    line = _get_line_in_scope(user, line_id, "update", for_update=True)
    return _create_entry_from_locked_line(
        user, line=line, category_id=category_id, audit_context=audit_context
    )


def _create_entry_from_locked_line(user, *, line, category_id, audit_context=None) -> BankStatementLine:
    """Implementa a criação com a linha já travada pela transação chamadora."""
    if not can_access_account(user, line.account_id, "update"):
        raise ValueError(gettext("Acesso negado: você não tem permissão para acessar esta linha de extrato."))
    if line.status != LINE_STATUS_NEW or line.matched_entry_id is not None:
        raise ValueError(gettext("Linha de extrato já conciliada ou ignorada."))
    if not category_id:
        raise ValueError(gettext("Selecione uma categoria para criar o lançamento."))
    if CashFlowCategory.objects.filter(id=category_id, kind=CATEGORY_KIND_TRANSFER).exists():
        raise ValueError(gettext(
            "Transferência tem outra ponta: use “Transferir”, que pede a outra conta."
        ))

    if is_month_closed(line.account, line.statement_date.year, line.statement_date.month):
        raise ValueError(
            gettext("Não é possível criar lançamento: mês %(mes)02d/%(ano)s fechado para a conta %(conta)s.") % {
                "mes": line.statement_date.month, "ano": line.statement_date.year, "conta": line.account,
            }
        )

    value = abs(line.amount)
    hint = _category_hint(line.description)
    entry_description = line.description
    if hint and CashFlowCategory.objects.filter(id=category_id, category_name__iexact=hint).exists():
        # A categoria escolhida já é a do prefixo do extrato: não duplica a
        # informação na descrição do lançamento (ex. "Corretagem - Corretagem
        # Executor - Btc" viraria só "Corretagem Executor - Btc").
        entry_description = line.description[len(hint) + 3:]
    req = TransactionRequest(
        account_id=line.account_id,
        category_id=category_id,
        entry_type=ENTRY_TYPE_INCOME if line.amount > 0 else ENTRY_TYPE_EXPENSE,
        description=entry_description,
        entry_amount=value,
        installments=1,
        due_date=line.statement_date,
        status=STATUS_REALIZED,
        realized_date=line.statement_date,
        realized_amount=value,
    )
    entries = create_transaction_batch(req, audit_context=audit_context, user=user)

    line.matched_entry = entries[0]
    line.status = LINE_STATUS_RECONCILED
    line.save(update_fields=["matched_entry", "status", "updated_at"])
    return line


@db_transaction.atomic
def transfer_from_line(
    user, *, line_id, other_account_id, other_amount=None, audit_context=None,
) -> BankStatementLine:
    """Lança a linha como transferência entre contas suas e a concilia com a
    ponta desta conta.

    É o caminho para o que o plano do extrato não resolve sozinho: a outra
    ponta não tem extrato (ou ainda não foi importada) ou está em outra moeda
    -- a remessa de câmbio da conta em real para a conta em dólar. A linha diz
    o lado dela: saída é a origem; entrada, o destino. As duas pontas nascem
    realizadas na data da linha.

    `other_amount` só existe entre moedas diferentes: é o valor que a outra
    conta registrou, na moeda dela, porque o sistema não inventa taxa de
    câmbio. Na mesma moeda as pontas são espelhadas e ele é recusado (ver
    `counterparty_amount_for_transfer`)."""
    from .extrato import _categoria_de_transferencia

    line_snapshot = _get_line_in_scope(user, line_id, "update")
    if line_snapshot.status != LINE_STATUS_NEW or line_snapshot.matched_entry_id is not None:
        raise ValueError(gettext("Linha de extrato já conciliada ou ignorada."))
    if line_snapshot.account.is_credit_card:
        raise ValueError(gettext("Linha de cartão: use a tela de Faturas."))
    try:
        other = FinancialAccount.objects.get(id=int(other_account_id))
    except (TypeError, ValueError, FinancialAccount.DoesNotExist) as exc:
        raise ValueError(gettext("Escolha a outra conta da transferência.")) from exc
    if other.id == line_snapshot.account_id:
        raise ValueError(gettext("A outra conta da transferência precisa ser diferente da conta do extrato."))

    lock_accounts((line_snapshot.account_id, other.pk))
    line = _get_line_in_scope(user, line_snapshot.pk, "update", for_update=True)
    if line.status != LINE_STATUS_NEW or line.matched_entry_id is not None:
        raise ValueError(gettext("Linha de extrato já conciliada ou ignorada."))
    other.refresh_from_db()

    valor_da_linha = abs(line.amount)
    saida = line.amount < 0
    origem, destino = (line.account, other) if saida else (other, line.account)
    if other.currency == line.account.currency or saida:
        valor_da_origem, valor_do_destino = valor_da_linha, other_amount
    else:
        # A linha é o crédito em moeda estrangeira; quanto saiu da origem, na
        # moeda dela, só o usuário sabe.
        if other_amount is None:
            raise ValueError(
                gettext("Informe quanto saiu de %(conta)s, na moeda dela: as moedas são diferentes.")
                % {"conta": other.account_name}
            )
        valor_da_origem, valor_do_destino = other_amount, valor_da_linha

    criadas = create_transaction_batch(
        TransactionRequest(
            account_id=origem.id,
            category_id=_categoria_de_transferencia().id,
            entry_type=ENTRY_TYPE_EXPENSE,
            description="",
            entry_amount=valor_da_origem,
            installments=1,
            due_date=line.statement_date,
            status=STATUS_REALIZED,
            realized_date=line.statement_date,
            realized_amount=valor_da_origem,
            counterparty_account_id=destino.id,
            counterparty_amount=valor_do_destino,
        ),
        audit_context=audit_context,
        user=user,
    )
    line.matched_entry = next(entry for entry in criadas if entry.account_id == line.account_id)
    line.status = LINE_STATUS_RECONCILED
    line.save(update_fields=["matched_entry", "status", "updated_at"])
    return line


def ignore_statement_line(user, *, line_id) -> BankStatementLine:
    """Marca uma linha nova como ignorada (não deve ser conciliada)."""
    with db_transaction.atomic():
        line = _get_line_in_scope(user, line_id, "update", for_update=True)
        if not can_access_account(user, line.account_id, "update"):
            raise ValueError(gettext("Acesso negado: você não tem permissão para acessar esta linha de extrato."))
        if line.status != LINE_STATUS_NEW or line.matched_entry_id is not None:
            raise ValueError(gettext("Apenas linhas novas e não conciliadas podem ser ignoradas."))
        line.status = LINE_STATUS_IGNORED
        line.save(update_fields=["status", "updated_at"])
        return line


def bulk_create_entries_from_lines(
    user, *, line_ids: Iterable, audit_context=None, categorias: dict | None = None,
) -> tuple[int, list[tuple[str, str]]]:
    """Cria lançamentos para várias linhas de uma vez. Cada linha usa a
    categoria escolhida no seletor dela (`categorias`, id da linha -> id da
    categoria) e, sem escolha, a sugerida (ver `suggested_category_for_line`).
    Antes o lote ignorava o seletor, e o que o usuário tinha escolhido virava
    "Outros" sem aviso. Cada linha é processada em sua própria transação (via
    `create_entry_from_line`), então uma falha isolada não desfaz as demais."""
    categorias = categorias or {}
    created = 0
    errors: list[tuple[str, str]] = []
    for line_id in line_ids:
        try:
            line = _get_line_in_scope(user, line_id, "update")
            category_id = categorias.get(line.id)
            if category_id is None:
                suggested = suggested_category_for_line(line)
                if suggested is None:
                    raise ValueError(gettext("Nenhuma categoria disponível para sugerir (nem “Outros”)."))
                category_id = suggested.id
            create_entry_from_line(user, line_id=line_id, category_id=category_id, audit_context=audit_context)
            created += 1
        except ValueError as exc:
            errors.append((str(line_id), str(exc)))
    return created, errors


def bulk_reconcile_lines(user, *, line_ids: Iterable, audit_context=None) -> tuple[int, list[tuple[str, str]]]:
    """Concilia várias linhas de uma vez, cada uma com seu único candidato
    (mesma conta, sinal e valor - ver `candidate_entries_for_line`).

    Linhas sem candidato ou com mais de um exigem escolha manual (não há como
    adivinhar qual movimento é o certo) e são reportadas como erro, sem
    bloquear as demais - mesma lógica de resiliência de
    `bulk_create_entries_from_lines`."""
    reconciled = 0
    errors: list[tuple[str, str]] = []
    for line_id in line_ids:
        try:
            line = _get_line_in_scope(user, line_id, "update")
            candidates = desempatar_pelo_dia(line, list(candidate_entries_for_line(line)))
            if not candidates:
                raise ValueError(gettext("Nenhum lançamento candidato para conciliar."))
            if len(candidates) > 1:
                raise ValueError(gettext("Mais de um lançamento candidato — concilie manualmente."))
            reconcile_line_with_entry(
                user,
                line_id=line_id,
                entry_id=candidates[0].id,
                audit_context=audit_context,
            )
            reconciled += 1
        except ValueError as exc:
            errors.append((str(line_id), str(exc)))
    return reconciled, errors


def bulk_ignore_lines(user, *, line_ids: Iterable) -> tuple[int, list[tuple[str, str]]]:
    """Ignora várias linhas de uma vez; cada uma isoladamente, mesma lógica
    de resiliência de `bulk_create_entries_from_lines`."""
    ignored = 0
    errors: list[tuple[str, str]] = []
    for line_id in line_ids:
        try:
            ignore_statement_line(user, line_id=line_id)
            ignored += 1
        except ValueError as exc:
            errors.append((str(line_id), str(exc)))
    return ignored, errors

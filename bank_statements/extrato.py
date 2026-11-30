"""Plano do extrato de conta: o que cada linha pendente vai virar.

É o que `fatura.planejar` faz para o cartão, levado à conta corrente. A mesma
função monta a sugestão da tela de Conciliação e executa "Aplicar sugestões",
então o que a tela mostra é o que acontece.

O que uma linha vira, na ordem em que é decidido:

- **ignorar**: uma regra explícita manda ignorar;
- **concilia**: há um (e só um) lançamento candidato, da mesma conta, sinal e
  valor. Vários candidatos: vale o único na data da linha; sem ele, escolha manual;
- **concilia com valor diferente**: não há candidato de valor exato, mas há uma
  (e só uma) recorrência aberta da conta, do mesmo sinal, com valor até 25% acima
  ou abaixo do previsto e vencimento a até 5 dias (energia, condomínio). O
  lançamento é realizado pelo valor do extrato e o previsto fica como estava;
- **transferência pareada**: a linha tem, em outra conta, a linha de sinal
  oposto, mesmo valor e até dois dias de distância, e há indício de que as duas
  são a mesma transferência (o nome de um titular no texto, ou as duas com
  cara de transferência). As duas linhas viram uma transferência só.
  Transferências iguais entre as mesmas duas contas pareiam na ordem das datas;
- **transferência por regra**: uma regra diz para qual conta do mesmo titular o
  dinheiro foi (Rende Fácil, caixinha) e a outra ponta não tem extrato;
- **transferência ambígua**: a linha tem mais de uma linha possível na outra
  conta e o grupo não fecha em N de um lado e N do outro (ver `_pares`). Fica
  pendente, pelo mesmo motivo da seguinte;
- **transferência sem par**: o texto cita um titular, mas a outra ponta ainda
  não foi importada. Fica pendente: criar receita e despesa para uma
  transferência própria é exatamente o erro que esta etapa existe para evitar;
- **provável duplicata**: mesma conta, data e valor de uma linha já conciliada,
  ou ainda pendente numa importação anterior, sem ser candidata de nenhuma etapa
  anterior — sinal de que é esta mesma transação, reimportada com o texto do
  banco levemente diferente (o hash de duplicata depende do texto; ver
  `reconciliation.linha_parecida_ja_conciliada` e
  `linha_igual_de_importacao_anterior`).
  Fica pendente: criar lançaria a mesma transferência ou compra duas vezes;
- **cria**: um lançamento novo, com a categoria de `classificacao.sugerir_categoria`.

Nada aqui altera dados fora de `aplicar`.
"""
from __future__ import annotations

import re
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import timedelta
from uuid import uuid4

from django.db import transaction as db_transaction
from django.utils.translation import gettext, gettext_lazy, ngettext

from accounts.models import AccountOwner
from accounts.services import can_use_transfer_destination
from banking.services import accessible_account_ids, can_access_account
from core import regional
from core.domain.finance import (
    CATEGORY_KIND_MANAGERIAL,
    CATEGORY_KIND_TRANSFER,
    ENTRY_TYPE_EXPENSE,
    ENTRY_TYPE_INCOME,
    OPERATION_INTERNAL_TRANSFER,
    OPERATION_SINGLE,
    STATUS_REALIZED,
)
from transactions.models import BankOperation, CashFlowCategory, CashFlowEntry
from transactions.services import (
    TransactionRequest,
    _account_label,
    _entry_graph_ids,
    _lock_entry_graph,
    create_transaction_batch,
    is_month_closed,
    lock_accounts,
)

from . import reconciliation
from .classificacao import Contexto, Sugestao, sugerir_para_linha
from .meses import meses_reabertos
from .models import (
    LINE_STATUS_NEW,
    LINE_STATUS_RECONCILED,
    RULE_ACTION_CATEGORY,
    RULE_ACTION_IGNORE,
    RULE_ACTION_LINKED,
    RULE_ACTION_TRANSFER,
    BankStatementLine,
)
from .regras import Regras, conta_de_destino, normalizar

CONCILIA = "concilia"
CONCILIA_APROXIMADA = "concilia_aproximada"
CRIA = "cria"
TRANSFERENCIA_PAR = "transferencia_par"
TRANSFERENCIA_REGRA = "transferencia_regra"
TRANSFERENCIA_COM_LANCAMENTO = "transferencia_com_lancamento"
TRANSFERENCIA_SEM_PAR = "transferencia_sem_par"
TRANSFERENCIA_AMBIGUA = "transferencia_ambigua"
IGNORA = "ignora"
AMBIGUA = "ambigua"
MANUAL = "manual"
PROVAVEL_DUPLICATA = "provavel_duplicata"

# Ações que `aplicar` executa sozinha; as demais esperam o usuário.
EXECUTAVEIS = (
    CONCILIA, CONCILIA_APROXIMADA, CRIA, TRANSFERENCIA_PAR, TRANSFERENCIA_REGRA,
    TRANSFERENCIA_COM_LANCAMENTO, IGNORA,
)

ROTULOS = {
    CONCILIA: gettext_lazy("Concilia com o lançamento existente"),
    CONCILIA_APROXIMADA: gettext_lazy("Concilia com a recorrência prevista (valor diferente)"),
    CRIA: gettext_lazy("Cria lançamento"),
    TRANSFERENCIA_PAR: gettext_lazy("Transferência entre contas suas (pareia as duas linhas)"),
    TRANSFERENCIA_REGRA: gettext_lazy("Transferência para a conta"),
    TRANSFERENCIA_COM_LANCAMENTO: gettext_lazy(
        "Transferência entre contas suas: aproveita o lançamento já gravado na outra conta"
    ),
    TRANSFERENCIA_SEM_PAR: gettext_lazy("Parece transferência sua; falta importar a outra ponta"),
    IGNORA: gettext_lazy("Ignora (regra)"),
    AMBIGUA: gettext_lazy("Mais de um lançamento candidato: escolha"),
    MANUAL: gettext_lazy("Decida manualmente"),
    PROVAVEL_DUPLICATA: gettext_lazy("Provável duplicata de uma linha já importada"),
    TRANSFERENCIA_AMBIGUA: gettext_lazy(
        "Parece transferência sua, mas há mais de uma linha possível na outra conta: use Transferir"
    ),
}

# Cada rótulo recebe a quantidade e devolve "<quantidade> <descrição>" já no plural certo.
ROTULOS_CURTOS = {
    CONCILIA: lambda n: ngettext("%(n)s conciliada", "%(n)s conciliadas", n) % {"n": n},
    CONCILIA_APROXIMADA: lambda n: ngettext(
        "%(n)s recorrência conciliada com valor diferente",
        "%(n)s recorrências conciliadas com valor diferente",
        n,
    )
    % {"n": n},
    CRIA: lambda n: ngettext("%(n)s lançamento criado", "%(n)s lançamentos criados", n) % {"n": n},
    TRANSFERENCIA_PAR: lambda n: ngettext("%(n)s transferência pareada", "%(n)s transferências pareadas", n)
    % {"n": n},
    TRANSFERENCIA_REGRA: lambda n: ngettext("%(n)s transferência por regra", "%(n)s transferências por regra", n)
    % {"n": n},
    TRANSFERENCIA_COM_LANCAMENTO: lambda n: ngettext(
        "%(n)s transferência com lançamento já gravado",
        "%(n)s transferências com lançamento já gravado",
        n,
    )
    % {"n": n},
    IGNORA: lambda n: ngettext("%(n)s ignorada", "%(n)s ignoradas", n) % {"n": n},
}

_SEM_DESTINO = gettext_lazy("Acesso negado: você não tem permissão para receber transferência em %(conta)s.")
_JANELA_DO_PAR = timedelta(days=2)
_LIMITE_DO_POOL = 3000
# Palavras que dão cara de transferência a uma linha de extrato.
_PALAVRAS_FORTES = re.compile(r"\b(TED|DOC|TRANSFERENCIA|TRANSF|EMISSAO DE CDB|RESGATE DE CDB)\b")
_PALAVRAS_DE_TRANSFERENCIA = re.compile(
    r"\b(PIX|TED|DOC|TRANSFERENCIA|TRANSF|EMISSAO DE CDB|RESGATE DE CDB|RESGATE|APLICACAO)\b"
)


@dataclass
class Plano:
    linha: BankStatementLine
    acao: str
    sugestao: Sugestao | None = None
    lancamento: CashFlowEntry | None = None
    par: BankStatementLine | None = None
    conta_destino: object | None = None
    regra: object | None = None
    motivo: str = ""

    @property
    def executavel(self) -> bool:
        return self.acao in EXECUTAVEIS

    @property
    def confiavel(self) -> bool:
        """Se a tela pode deixar a linha no fim, como já decidida: o lançamento
        candidato é único e de valor exato, a transferência é pareada ou vem de
        regra, a regra manda ignorar, ou a categoria tem confiança alta. Na
        medição de 17/10/2026 o casamento único acertou 99,6% e o par de
        transferência, todos. O resto vai para o topo, para conferir."""
        if self.acao in (CONCILIA, TRANSFERENCIA_PAR, TRANSFERENCIA_REGRA, IGNORA):
            return True
        return self.acao == CRIA and self.sugestao is not None and self.sugestao.confiavel

    @property
    def rotulo(self) -> str:
        texto = str(ROTULOS.get(self.acao, self.acao))
        if self.acao == CRIA and self.sugestao is not None and self.sugestao.categoria is not None:
            return f"{texto}: {self.sugestao.categoria.category_name} ({self.sugestao.rotulo})"
        if self.acao == CONCILIA and self.lancamento is not None:
            if self.lancamento.status == STATUS_REALIZED:
                correcao = reconciliation.correcao_da_realizacao(
                    entry_antes=(
                        self.lancamento.realized_date,
                        self.lancamento.realized_amount or self.lancamento.entry_amount,
                    ),
                    line=self.linha,
                )
                if correcao:
                    return gettext("%(texto)s #%(id)s; corrige a realização: %(correcao)s") % {
                        "texto": texto, "id": self.lancamento.id, "correcao": correcao,
                    }
            return f"{texto} #{self.lancamento.id}"
        if self.acao == CONCILIA_APROXIMADA and self.lancamento is not None:
            return gettext("%(texto)s #%(id)s: previsto %(previsto)s, no extrato %(extrato)s") % {
                "texto": texto,
                "id": self.lancamento.id,
                "previsto": self.lancamento.entry_amount,
                "extrato": abs(self.linha.amount),
            }
        if self.acao == TRANSFERENCIA_PAR and self.par is not None:
            return f"{texto}: {_rotulo_da_conta(self.par.account)}"
        if self.acao == TRANSFERENCIA_COM_LANCAMENTO and self.lancamento is not None:
            return (
                f"{texto} (#{self.lancamento.id}, {self.lancamento.account.account_name}, "
                f"{regional.formatar_data(self.lancamento.realized_date)})"
            )
        if self.acao == TRANSFERENCIA_REGRA and self.conta_destino is not None:
            return f"{texto} {self.conta_destino.account_name}"
        if self.motivo:
            return f"{texto}. {self.motivo}"
        return texto


def _rotulo_da_conta(conta) -> str:
    return " / ".join(
        parte for parte in (conta.owner.name, conta.institution.institution_name, conta.account_name) if parte
    )


def _nomes_dos_titulares() -> list[re.Pattern]:
    padroes = []
    for titular in AccountOwner.objects.all():
        nome = normalizar(titular.name)
        if len(nome) >= 3:
            padroes.append(re.compile(rf"\b{re.escape(nome)}\b"))
    return padroes


def texto_cita_titular(descricao: str, padroes) -> bool:
    """Se o texto cita o nome de algum titular (palavra inteira, sem acento nem caixa)."""
    texto = normalizar(descricao)
    return any(padrao.search(texto) for padrao in padroes)


def texto_tem_cara_de_transferencia(descricao: str) -> bool:
    return bool(_PALAVRAS_DE_TRANSFERENCIA.search(normalizar(descricao)))


def texto_tem_transferencia_forte(descricao: str) -> bool:
    """Cara de transferência sem contar o "Pix", que também paga terceiros."""
    return bool(_PALAVRAS_FORTES.search(normalizar(descricao)))


nomes_dos_titulares = _nomes_dos_titulares


def _cita_titular(linha: BankStatementLine, padroes) -> bool:
    return texto_cita_titular(linha.description, padroes)


def _tem_cara_de_transferencia(linha: BankStatementLine) -> bool:
    return texto_tem_cara_de_transferencia(linha.description)


def _pool_de_pareamento(user) -> list[BankStatementLine]:
    """Linhas novas, de contas que o usuário pode lançar, que não são de cartão."""
    contas = accessible_account_ids(user, "update")
    if not contas:
        return []
    return list(
        BankStatementLine.objects.filter(account_id__in=contas, status=LINE_STATUS_NEW)
        .exclude(account__account_kind="cartao_credito")
        .select_related("account__owner", "account__institution")
        .order_by("statement_date", "id")[:_LIMITE_DO_POOL]
    )


def _grupo_de_gemeas(linha, vizinhas) -> tuple[list[BankStatementLine], list[BankStatementLine]] | None:
    """As transferências iguais de que `linha` faz parte: N linhas de uma conta e N
    de outra, cada uma vendo todas as do outro lado e mais nenhuma. `None` quando
    o grupo não fecha assim (sobra linha de um lado, ou há uma terceira conta)."""
    do_outro = vizinhas(linha)
    deste = {linha.id: linha}
    for outra in do_outro:
        for de_volta in vizinhas(outra):
            deste[de_volta.id] = de_volta
    ids_deste, ids_do_outro = set(deste), {outra.id for outra in do_outro}
    if len(ids_deste) != len(ids_do_outro):
        return None
    if len({item.account_id for item in deste.values()}) != 1 or len({item.account_id for item in do_outro}) != 1:
        return None
    if any({v.id for v in vizinhas(item)} != ids_do_outro for item in deste.values()):
        return None
    if any({v.id for v in vizinhas(item)} != ids_deste for item in do_outro):
        return None
    return list(deste.values()), do_outro


def _pares(
    alvos: list[BankStatementLine], pool: list[BankStatementLine], padroes
) -> tuple[dict[int, BankStatementLine], set[int]]:
    """Pareia linhas de sinal oposto de contas diferentes, quando há indício de
    transferência e o par é único dos dois lados.

    Transferências gêmeas (dois TEDs de 1.000,00 entre as mesmas duas contas, em
    dias seguidos) não têm par único: cada linha vê as duas do outro lado. Quando
    o grupo fecha (ver `_grupo_de_gemeas`), elas são pareadas na ordem das datas
    -- são transferências idênticas entre as mesmas contas, e qualquer outra
    ordem daria o mesmo resultado. Devolve também as linhas que têm vizinha mas
    ficaram sem par: são transferência, e não podem virar receita e despesa."""
    por_valor: dict = defaultdict(list)
    for linha in pool:
        por_valor[abs(linha.amount)].append(linha)
    ja_vistas: dict[int, list[BankStatementLine]] = {}

    def vizinhas(linha):
        if linha.id not in ja_vistas:
            ja_vistas[linha.id] = _vizinhas(linha)
        return ja_vistas[linha.id]

    def _vizinhas(linha):
        achadas = []
        for outra in por_valor.get(abs(linha.amount), ()):
            if outra.id == linha.id or outra.account_id == linha.account_id:
                continue
            if (outra.amount > 0) == (linha.amount > 0):
                continue
            if outra.account.currency != linha.account.currency:
                continue
            if abs(outra.statement_date - linha.statement_date) > _JANELA_DO_PAR:
                continue
            indicio = (
                _cita_titular(linha, padroes)
                or _cita_titular(outra, padroes)
                or (_tem_cara_de_transferencia(linha) and _tem_cara_de_transferencia(outra))
            )
            if indicio:
                achadas.append(outra)
        return achadas

    resultado: dict[int, BankStatementLine] = {}
    for linha in alvos:
        if linha.id in resultado or linha.account.is_credit_card:
            continue
        candidatas = vizinhas(linha)
        if len(candidatas) != 1:
            continue
        outra = candidatas[0]
        de_volta = vizinhas(outra)
        if len(de_volta) == 1 and de_volta[0].id == linha.id:
            resultado[linha.id] = outra
            resultado[outra.id] = linha

    def ordem(item):
        return (item.statement_date, item.id)

    sem_par: set[int] = set()
    for linha in alvos:
        if linha.id in resultado or linha.account.is_credit_card or not vizinhas(linha):
            continue
        grupo = _grupo_de_gemeas(linha, vizinhas)
        if grupo is None:
            sem_par.add(linha.id)
            continue
        for deste, do_outro in zip(sorted(grupo[0], key=ordem), sorted(grupo[1], key=ordem), strict=True):
            resultado[deste.id] = do_outro
            resultado[do_outro.id] = deste
    return resultado, sem_par


def _lancamentos_para_par(user, linhas, padroes) -> dict[int, CashFlowEntry]:
    """Para cada linha sem outra linha como par, o lançamento já gravado, em outra
    conta do usuário, que é a outra ponta da transferência.

    É o caso da corretora cujo extrato chega depois: o dinheiro que ela mandou
    para a conta digital já está lá, gravado como receita ("TED recebida",
    "Cashbak"). Vale quando o lançamento é realizado, avulso, gerencial, de sinal
    oposto, de mesmo valor, até dois dias de distância, na mesma moeda, e há
    indício (um titular citado em qualquer um dos textos, ou cara de
    transferência na linha). O par tem de ser único dos dois lados."""
    contas = accessible_account_ids(user, "update")
    if not contas or not linhas:
        return {}
    valores = {abs(linha.amount) for linha in linhas}
    pool = list(
        CashFlowEntry.objects.filter(
            account_id__in=contas,
            status=STATUS_REALIZED,
            operation_type=OPERATION_SINGLE,
            is_recurring=False,
            source_entry__isnull=True,
            category__kind=CATEGORY_KIND_MANAGERIAL,
            realized_amount__in=valores,
        )
        .exclude(account__account_kind="cartao_credito")
        .select_related("account__owner", "account__institution", "category")
    )
    candidatos: dict[int, list[CashFlowEntry]] = {}
    for linha in linhas:
        if linha.account.is_credit_card:
            continue
        tipo = ENTRY_TYPE_INCOME if linha.amount < 0 else ENTRY_TYPE_EXPENSE
        achados = []
        for entrada in pool:
            if entrada.account_id == linha.account_id or entrada.entry_type != tipo:
                continue
            if entrada.realized_amount != abs(linha.amount) or entrada.account.currency != linha.account.currency:
                continue
            if abs(entrada.realized_date - linha.statement_date) > _JANELA_DO_PAR:
                continue
            indicio = (
                _cita_titular(linha, padroes)
                or texto_cita_titular(entrada.description, padroes)
                or texto_tem_transferencia_forte(linha.description)
            )
            if indicio:
                achados.append(entrada)
        candidatos[linha.id] = achados
    reivindicacoes = Counter(
        entrada.id for achados in candidatos.values() for entrada in achados
    )
    return {
        linha_id: achados[0]
        for linha_id, achados in candidatos.items()
        if len(achados) == 1 and reivindicacoes[achados[0].id] == 1
    }


def _candidatos_sem_repetir(linhas, por_linha: dict) -> dict:
    """Os candidatos de cada linha, sem dar o mesmo lançamento a duas linhas.

    Duas linhas iguais no mês (o Pix de 1.500,00 nos dias 25 e 26) e um só
    lançamento: o da data da linha fica com a linha daquele dia, e a outra
    segue sem ele -- vira lançamento novo, em vez de colidir na hora de
    conciliar. Primeiro reserva quem casa pelo dia, depois o resto, pela data."""
    desempatados = {linha.id: reconciliation.desempatar_pelo_dia(linha, por_linha.get(linha.id, [])) for linha in linhas}
    reservado: dict[int, int] = {}  # lançamento -> linha
    for linha in linhas:
        achados = desempatados[linha.id]
        if len(achados) == 1 and (achados[0].realized_date or achados[0].due_date) == linha.statement_date:
            reservado.setdefault(achados[0].id, linha.id)
    resultado = {}
    for linha in sorted(linhas, key=lambda item: (item.statement_date, item.id)):
        livres = [e for e in desempatados[linha.id] if reservado.get(e.id, linha.id) == linha.id]
        if len(livres) == 1:
            reservado.setdefault(livres[0].id, linha.id)
        resultado[linha.id] = livres
    return resultado


def planejar(user, linhas, *, contexto: Contexto | None = None, candidatos_por_linha: dict | None = None) -> list[Plano]:
    """Decide o destino de cada linha nova, sem gravar nada.

    O que depende de consulta é lido uma vez para todas as linhas (candidatos,
    recorrências próximas, linhas repetidas e o `contexto` da classificação, que
    quem chama pode passar para reaproveitar, como os `candidatos_por_linha` de
    `reconciliation.candidate_entries_for_lines`): o plano de 100 linhas custava
    centenas de consultas, refeitas a cada clique da tela."""
    linhas = [linha for linha in linhas if linha.status == LINE_STATUS_NEW]
    if not linhas:
        return []
    contexto = contexto or Contexto()
    aproximados_por_linha = reconciliation.candidatos_aproximados_por_linha(linhas, limit=2)
    repetidas = reconciliation.linhas_repetidas(linhas)
    regras = Regras()
    padroes = _nomes_dos_titulares()
    pares, transferencias_ambiguas = _pares(linhas, _pool_de_pareamento(user), padroes)
    com_lancamento = _lancamentos_para_par(
        user, [linha for linha in linhas if linha.id not in pares], padroes
    )
    if candidatos_por_linha is None:
        candidatos_por_linha = reconciliation.candidate_entries_for_lines(linhas)
    candidatos = _candidatos_sem_repetir(linhas, candidatos_por_linha)

    planos: list[Plano] = []
    for linha in sorted(linhas, key=lambda item: (item.statement_date, item.id)):
        if linha.account.is_credit_card:
            planos.append(Plano(linha, MANUAL, motivo=gettext("Linha de cartão: use a tela de Faturas.")))
            continue
        regra = regras.da_linha(linha)
        if regra is not None and regra.action == RULE_ACTION_IGNORE:
            planos.append(Plano(linha, IGNORA, regra=regra))
            continue
        achados = candidatos.get(linha.id, [])
        if len(achados) == 1:
            planos.append(Plano(linha, CONCILIA, lancamento=achados[0], regra=regra))
            continue
        if len(achados) > 1:
            planos.append(Plano(linha, AMBIGUA, regra=regra))
            continue
        par = pares.get(linha.id)
        if par is not None:
            quem_recebe = linha if linha.amount > 0 else par
            if not can_use_transfer_destination(user, quem_recebe.account_id):
                planos.append(Plano(linha, MANUAL, par=par, regra=regra, motivo=str(_SEM_DESTINO) % {
                    "conta": _rotulo_da_conta(quem_recebe.account)}))
            else:
                planos.append(Plano(linha, TRANSFERENCIA_PAR, par=par, regra=regra))
            continue
        if regra is not None and regra.action in (RULE_ACTION_TRANSFER, RULE_ACTION_LINKED):
            destino = conta_de_destino(regra, linha.account)
            if destino is None:
                motivo = (
                    gettext(
                        "A regra “%(regra)s” pede a aplicação vinculada a esta conta, e não há "
                        "exatamente uma: confira a conta de movimento das aplicações."
                    ) % {"regra": regra.name}
                    if regra.action == RULE_ACTION_LINKED else
                    gettext("A conta “%(conta)s” da regra “%(regra)s” não existe para este titular.")
                    % {"conta": regra.destination_account_name, "regra": regra.name}
                )
                planos.append(Plano(linha, MANUAL, regra=regra, motivo=motivo))
                continue
            quem_recebe = destino if linha.amount < 0 else linha.account
            if not can_use_transfer_destination(user, quem_recebe.id):
                planos.append(Plano(linha, MANUAL, regra=regra, motivo=str(_SEM_DESTINO) % {
                    "conta": _rotulo_da_conta(quem_recebe)}))
                continue
            planos.append(Plano(linha, TRANSFERENCIA_REGRA, conta_destino=destino, regra=regra))
            continue
        existente = com_lancamento.get(linha.id)
        if existente is not None:
            quem_recebe = linha.account if linha.amount > 0 else existente.account
            if not can_use_transfer_destination(user, quem_recebe.id):
                planos.append(Plano(linha, MANUAL, lancamento=existente, regra=regra, motivo=str(_SEM_DESTINO) % {
                    "conta": _rotulo_da_conta(quem_recebe)}))
            else:
                planos.append(Plano(linha, TRANSFERENCIA_COM_LANCAMENTO, lancamento=existente, regra=regra))
            continue
        aproximados = aproximados_por_linha[linha.id]
        if len(aproximados) == 1:
            planos.append(Plano(linha, CONCILIA_APROXIMADA, lancamento=aproximados[0], regra=regra))
            continue
        if len(aproximados) > 1:
            planos.append(Plano(linha, AMBIGUA, regra=regra))
            continue
        if linha.id in transferencias_ambiguas:
            planos.append(Plano(linha, TRANSFERENCIA_AMBIGUA, regra=regra))
            continue
        if _cita_titular(linha, padroes):
            planos.append(Plano(linha, TRANSFERENCIA_SEM_PAR, regra=regra))
            continue
        duplicada = repetidas[linha.id].ja_conciliada
        if duplicada is not None:
            motivo = gettext(
                "Mesma conta, data e valor de “%(descricao)s” (lançamento #%(id)s), já conciliada; "
                "o texto do banco pode ter mudado entre as exportações. Confira e ignore se for a "
                "mesma transação; crie se for outra, coincidindo por acaso."
            ) % {"descricao": duplicada.description, "id": duplicada.matched_entry_id}
            planos.append(Plano(linha, PROVAVEL_DUPLICATA, motivo=motivo, regra=regra))
            continue
        anterior = repetidas[linha.id].de_importacao_anterior
        if anterior is not None:
            motivo = gettext(
                "Mesma conta, data e valor de “%(descricao)s”, da importação %(arquivo)s, ainda pendente; "
                "o mesmo período pode ter sido importado em dois arquivos. Resolva aquela linha, "
                "depois ignore esta se for a mesma transação ou crie se for outra."
            ) % {"descricao": anterior.description, "arquivo": anterior.import_batch.source_filename}
            planos.append(Plano(linha, PROVAVEL_DUPLICATA, motivo=motivo, regra=regra))
            continue
        regra_de_categoria = regra if regra is not None and regra.action == RULE_ACTION_CATEGORY else None
        sugestao = sugerir_para_linha(linha, regra=regra_de_categoria, contexto=contexto)
        if sugestao.categoria is None:
            planos.append(
                Plano(linha, MANUAL, motivo=gettext("Sem categoria: cadastre “Outros” ou escolha uma."), regra=regra)
            )
        else:
            planos.append(Plano(linha, CRIA, sugestao=sugestao, regra=regra))
    return planos


def _categoria_de_transferencia() -> CashFlowCategory:
    categoria = CashFlowCategory.objects.filter(kind=CATEGORY_KIND_TRANSFER).order_by("id").first()
    if categoria is None:
        raise ValueError(gettext("Não há categoria de transferência cadastrada."))
    return categoria


def _criar_transferencia(user, *, origem, destino, valor, data_origem, data_destino, audit_context):
    """As duas pontas de uma transferência já realizada, cada uma na sua data."""
    if origem.currency != destino.currency:
        raise ValueError(gettext("Transferência entre moedas diferentes é lançada à mão."))
    categoria = _categoria_de_transferencia()
    criadas = create_transaction_batch(
        TransactionRequest(
            account_id=origem.id,
            category_id=categoria.id,
            entry_type=ENTRY_TYPE_EXPENSE,
            description="",
            entry_amount=valor,
            installments=1,
            due_date=data_origem,
            status=STATUS_REALIZED,
            realized_date=data_origem,
            realized_amount=valor,
            counterparty_account_id=destino.id,
        ),
        audit_context=audit_context,
        user=user,
    )
    saida = next(entry for entry in criadas if entry.account_id == origem.id)
    entrada = next(entry for entry in criadas if entry.account_id == destino.id)
    if data_destino != data_origem:
        # O banco de destino creditou em outro dia: a ponta dele fica na data dele.
        entrada.due_date = data_destino
        entrada.realized_date = data_destino
        entrada.save(update_fields=["due_date", "realized_date", "updated_at"])
    return saida, entrada


def _vincular(linha: BankStatementLine, lancamento: CashFlowEntry) -> None:
    linha.matched_entry = lancamento
    linha.status = LINE_STATUS_RECONCILED
    linha.save(update_fields=["matched_entry", "status", "updated_at"])


def _linha_travada(user, linha_id, acao: str = "update") -> BankStatementLine:
    linha = (
        BankStatementLine.objects.select_for_update()
        .select_related("account__owner", "account__institution")
        .get(id=linha_id)
    )
    if not can_access_account(user, linha.account_id, acao):
        raise ValueError(gettext("Acesso negado: você não tem permissão para acessar esta linha de extrato."))
    if linha.status != LINE_STATUS_NEW or linha.matched_entry_id is not None:
        raise ValueError(gettext("Linha de extrato já conciliada ou ignorada."))
    return linha


def _travar_recursos_do_plano(plano: Plano) -> None:
    """Adquire contas e grafo financeiro antes de bloquear linhas do plano."""
    account_ids = {plano.linha.account_id}
    if plano.par is not None:
        account_ids.add(plano.par.account_id)
    destino_id = getattr(plano.conta_destino, "id", None)
    if destino_id is not None:
        account_ids.add(destino_id)

    entry_snapshot = None
    if plano.lancamento is not None:
        try:
            entry_snapshot = CashFlowEntry.objects.get(id=plano.lancamento.id)
        except CashFlowEntry.DoesNotExist as exc:
            raise ValueError(gettext("O lançamento mudou desde a prévia.")) from exc
        _entry_ids, graph_account_ids = _entry_graph_ids(entry_snapshot)
        account_ids.update(graph_account_ids)

    lock_accounts(account_ids)
    if entry_snapshot is not None:
        try:
            _lock_entry_graph(entry_snapshot)
        except CashFlowEntry.DoesNotExist as exc:
            raise ValueError(gettext("O lançamento mudou desde a prévia.")) from exc


def _aplicar_par(user, plano: Plano, audit_context) -> None:
    primeira, segunda = sorted((plano.linha, plano.par), key=lambda line: line.id)
    primeira = _linha_travada(user, primeira.id)
    segunda = _linha_travada(user, segunda.id)
    saida, entrada = (primeira, segunda) if primeira.amount < 0 else (segunda, primeira)
    if saida.amount + entrada.amount != 0:
        raise ValueError(gettext("As duas linhas não têm o mesmo valor."))
    lancamento_saida, lancamento_entrada = _criar_transferencia(
        user,
        origem=saida.account,
        destino=entrada.account,
        valor=abs(saida.amount),
        data_origem=saida.statement_date,
        data_destino=entrada.statement_date,
        audit_context=audit_context,
    )
    _vincular(saida, lancamento_saida)
    _vincular(entrada, lancamento_entrada)


def _aplicar_regra_de_transferencia(user, plano: Plano, audit_context) -> None:
    linha = _linha_travada(user, plano.linha.id)
    conta, destino = linha.account, plano.conta_destino
    saida = linha.amount < 0
    origem, contraparte = (conta, destino) if saida else (destino, conta)
    lancamento_origem, lancamento_destino = _criar_transferencia(
        user,
        origem=origem,
        destino=contraparte,
        valor=abs(linha.amount),
        data_origem=linha.statement_date,
        data_destino=linha.statement_date,
        audit_context=audit_context,
    )
    _vincular(linha, lancamento_origem if saida else lancamento_destino)


MOTIVO_DA_REABERTURA = "Transferência com lançamento já gravado, a partir do extrato"


def _aplicar_com_lancamento(user, plano: Plano, audit_context, autorizar_meses: bool) -> None:
    """Cria a ponta que falta e transforma o lançamento já gravado na outra.

    O lançamento existente só muda de natureza (categoria, operação interna e
    vínculo): valor, data, conta e conciliação ficam, e por isso o saldo do mês
    dele não muda -- é o que permite reabrir o mês fechado dele, com o saldo de
    fechamento conferido. A ponta nova nasce no mês da linha, que não pode estar
    fechado (criá-la mudaria o saldo daquele mês)."""
    from core.services import log_audit_event

    linha = _linha_travada(user, plano.linha.id)
    existente = (
        CashFlowEntry.objects.select_for_update()
        .select_related("account__owner", "account__institution", "category")
        .get(id=plano.lancamento.id)
    )
    if (
        existente.status != STATUS_REALIZED
        or existente.operation_type != OPERATION_SINGLE
        or existente.source_entry_id is not None
        or existente.category.kind != CATEGORY_KIND_MANAGERIAL
        or existente.realized_amount != abs(linha.amount)
    ):
        raise ValueError(gettext("O lançamento da outra conta mudou desde a prévia."))
    if existente.account.currency != linha.account.currency:
        raise ValueError(gettext("Transferência entre moedas diferentes é lançada à mão."))
    if is_month_closed(linha.account, linha.statement_date.year, linha.statement_date.month):
        raise ValueError(
            gettext("Não é possível lançar a ponta nova: mês %(mes)02d/%(ano)s fechado para a conta %(conta)s.")
            % {
                "mes": linha.statement_date.month,
                "ano": linha.statement_date.year,
                "conta": linha.account,
            }
        )
    categoria = _categoria_de_transferencia()
    saida_da_linha = linha.amount < 0
    valor = abs(linha.amount)
    meses = {(existente.account_id, existente.realized_date.year, existente.realized_date.month)}
    antes = (existente.category.category_name, existente.description)
    with meses_reabertos(
        user, meses, autorizar=autorizar_meses, motivo=MOTIVO_DA_REABERTURA, audit_context=audit_context
    ):
        operacao = BankOperation.objects.create(
            operation_key=f"{OPERATION_INTERNAL_TRANSFER}-{uuid4().hex}",
            operation_type=OPERATION_INTERNAL_TRANSFER,
            description="",
            status=STATUS_REALIZED,
            installment_total=1,
            responsible_user=user,
        )

        def nova_ponta(*, tipo, descricao, origem=None):
            return CashFlowEntry.objects.create(
                account=linha.account, category=categoria, entry_type=tipo, description=descricao,
                entry_amount=valor, installments=1, current_installment=1,
                due_date=linha.statement_date, realized_date=linha.statement_date, realized_amount=valor,
                status=STATUS_REALIZED, operation_type=OPERATION_INTERNAL_TRANSFER,
                bank_operation=operacao, source_entry=origem,
            )

        if saida_da_linha:
            # A linha é a origem; o lançamento existente (receita) vira a contraparte.
            nova = nova_ponta(tipo=ENTRY_TYPE_EXPENSE, descricao=f"Conta Destino: {_account_label(existente.account)}")
            existente.source_entry = nova
            existente.description = f"Conta Origem: {_account_label(linha.account)}"
        else:
            # O lançamento existente (despesa) vira a origem; a linha é a contraparte.
            existente.description = f"Conta Destino: {_account_label(linha.account)}"
        existente.category = categoria
        existente.operation_type = OPERATION_INTERNAL_TRANSFER
        existente.bank_operation = operacao
        existente.save(
            update_fields=["category", "operation_type", "bank_operation", "source_entry", "description", "updated_at"]
        )
        if not saida_da_linha:
            nova = nova_ponta(
                tipo=ENTRY_TYPE_INCOME, descricao=f"Conta Origem: {_account_label(existente.account)}",
                origem=existente,
            )
        _vincular(linha, nova)
        log_audit_event(
            "cash_flow_entry", existente.id, "update",
            old_values={"category": antes[0], "description": antes[1]},
            new_values={"category": categoria.category_name, "description": existente.description},
            user=user, request_context=audit_context,
            summary="Lançamento transformado em ponta de transferência a partir do extrato.",
        )
        log_audit_event(
            "cash_flow_entry", nova.id, "create", request_context=audit_context,
            summary="Ponta de transferência criada a partir do extrato.",
        )


def aplicar(
    user, linhas, audit_context=None, *, autorizar_meses: bool = False, categorias: dict | None = None,
) -> tuple[Counter, list[tuple[str, str]]]:
    """Executa o plano das linhas dadas. Cada item é uma transação própria: uma
    falha isolada (mês fechado, acesso negado) não desfaz as demais.

    `autorizar_meses` só vale para transferir com lançamento já gravado: permite
    reabrir o mês fechado do lançamento existente (ver `meses`).

    `categorias` (id da linha -> id da categoria) é o que o usuário escolheu no
    seletor da linha; numa linha que o plano manda criar, vence a sugestão.

    Devolve a contagem por ação e a lista `(descrição, erro)`."""
    feitas: Counter = Counter()
    erros: list[tuple[str, str]] = []
    resolvidas: set[int] = set()
    for plano in planejar(user, linhas):
        linha = plano.linha
        if linha.id in resolvidas:
            continue
        if not plano.executavel:
            erros.append((linha.description, plano.rotulo))
            continue
        try:
            with db_transaction.atomic():
                _travar_recursos_do_plano(plano)
                if plano.acao in (CONCILIA, CONCILIA_APROXIMADA):
                    reconciliation.reconcile_line_with_entry(
                        user, line_id=linha.id, entry_id=plano.lancamento.id, audit_context=audit_context,
                        aceitar_valor_diferente=plano.acao == CONCILIA_APROXIMADA,
                    )
                elif plano.acao == CRIA:
                    reconciliation.create_entry_from_line(
                        user, line_id=linha.id,
                        category_id=(categorias or {}).get(linha.id) or plano.sugestao.categoria.id,
                        audit_context=audit_context,
                    )
                elif plano.acao == IGNORA:
                    reconciliation.ignore_statement_line(user, line_id=linha.id)
                elif plano.acao == TRANSFERENCIA_PAR:
                    _aplicar_par(user, plano, audit_context)
                    resolvidas.add(plano.par.id)
                elif plano.acao == TRANSFERENCIA_REGRA:
                    _aplicar_regra_de_transferencia(user, plano, audit_context)
                elif plano.acao == TRANSFERENCIA_COM_LANCAMENTO:
                    _aplicar_com_lancamento(user, plano, audit_context, autorizar_meses)
            feitas[plano.acao] += 1
        except (ValueError, BankStatementLine.DoesNotExist) as exc:
            erros.append((linha.description, str(exc) or gettext("Linha não encontrada.")))
    return feitas, erros

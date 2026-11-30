# Travas de banco

Inventário das travas (`select_for_update`, `pg_advisory_xact_lock`) que protegem saldo, lançamento, fatura,
fechamento e acesso, e de **qual teste ou qual outra garantia** responde por cada uma. A regra está em
`docs/TESTES.md` (T7 e T14): trava nova nasce com teste de disputa que falha quando ela é retirada, ou com uma
linha aqui dizendo qual garantia a cobre.

Cada trava é citada por `arquivo::função`, que não envelhece como número de linha (T12). A contagem de pontos do
inventário é separada do ensaio de mutação: nem toda trava da tabela foi retirada e repetida em T14.
`rg -n "select_for_update|pg_advisory_xact_lock"` permite conferir os pontos no checkout atual.

Medido em 29/10/2026 retirando cada trava numa cópia do commit e rodando os arquivos de disputa 3 a 5 vezes
(receita em T14). "Detectada" quer dizer que o teste falhou em todas as repetições sem a trava. As travas
acrescentadas depois (`regras::salvar`) não foram medidas. A cobertura de disputa do desfazimento de transferências
foi acrescentada depois dessa medição; não houve mutação isolada dos locks nesse fluxo.

Os testes de `tests/test_travas_postgres.py` seguem um padrão: uma "primeira operação" muda o estado e fica aberta
(sem confirmar); a operação testada precisa esperar por ela e então enxergar o estado confirmado. A primeira só
libera quando a segunda já esperou ou terminou, então o resultado não depende de sorte de tempo.

## Ordem global entre conta, lançamento e extrato

A ordem global começa nas contas: `transactions/services.py::lock_accounts` bloqueia todas as contas envolvidas em
ordem de id. Depois, `transactions/services.py::_lock_entry_graph` bloqueia a operação (`BankOperation`) e o grafo
de lançamentos, também em ordem de id. Por fim, os serviços em `bank_statements/reconciliation.py` e `extrato.py`
bloqueiam as linhas de extrato em ordem de id.

Uma leitura inicial de ids serve apenas para descobrir o conjunto de recursos. Após esperar pelas contas, o fluxo
relê os dados e revalida autorização e vínculos antes de decidir ou gravar.

No desfazimento de um lote, primeiro são adquiridas a conta do lote e as contas de todos os grafos. Depois da
espera, o serviço relê as linhas e recusa a operação se aparecer uma conta nova, pois adquiri-la naquele ponto
inverteria a ordem global. Em `undo_reconciliation`, `_lock_lines_for_reconciliation` recebe o grafo já travado e
bloqueia em ordem de id a linha escolhida e as linhas conciliadas com a contraparte. `_devolver_linha_da_outra_ponta`
consome essa lista já bloqueada; não adquire um lock próprio. Isso explica a garantia atual, sem concluir que retirar
algum lock seria inofensivo.

Na validação integrada registrada antes das duas lacunas abaixo, em 30/11/2026, Ruff, mypy e os 1.858 testes da
suíte completa passaram pelo `scripts/quality.ps1`, com PostgreSQL descartável. Os cenários de disputa listados
abaixo integram essa suíte.
Após acrescentar a cobertura e serializar a auditoria das regras, a validação integral de 30/11/2026 passou por
Ruff, mypy e 1.862 testes via `scripts/quality.ps1`, também com PostgreSQL descartável.
O teste `test_transfer_destination_access.py::test_undo_reconciliation_rechecks_revoked_transfer_destination_after_unrealize`
também confirma a recusa após revogar a concessão de destino de uma transferência já desrealizada, preservando
as linhas de extrato das duas contas.

## Tabela

| Trava | Protege | Cobertura |
|---|---|---|
| `transactions/services.py::lock_accounts` | lançamento × fechamento mensal | `test_concorrencia_financeira_postgres.py::test_fechamentos_simultaneos_criam_um_unico_registro` (detectada) |
| `transactions/services.py::_lock_entry_graph`, lançamentos (ramo da operação e ramo do lançamento avulso) | realizar, desfazer, editar e excluir sobre o estado já confirmado | `test_travas_postgres.py::test_realizar_parcela_espera_os_lancamentos_da_operacao_e_recusa_a_ja_realizada` (ramo da operação) e `test_realizar_espera_o_lancamento_e_recusa_o_que_outra_transacao_realizou` (ramo avulso) (detectadas) |
| `transactions/services.py::_lock_entry_graph`, operação (`BankOperation`) | ordem de aquisição conta → operação → lançamentos | **Sem efeito observável isolado**: o lançamento é travado em seguida, e a operação só é atualizada no fim, onde o `UPDATE` já espera a linha. A trava existe para a ordem global (evitar impasse). Sem teste. |
| `transactions/services.py::close_month` e `::reopen_month` (`AccountMonthClose`) | fechar e reabrir o mesmo mês | **Coberta por** `lock_accounts`, tomada antes na mesma função. Esses dois métodos são os únicos que gravam `AccountMonthClose`. Retiradas, nenhum teste falha. Sem teste próprio. |
| `transactions/recurring_projection.py::ensure_recurring_projection_horizon` e `::recolher_alem_do_horizonte` (advisory 81288431) | extensão e recolhimento da projeção não se atravessam | `test_travas_postgres.py::test_projecao_recorrente_espera_a_outra_rotina_terminar[extensao/recolhimento]` (detectadas) |
| `transactions/recurring_projection.py::recolher_alem_do_horizonte`, lançamentos candidatos ao recolhimento | não apagar a ocorrência que outra transação acabou de realizar | `test_travas_postgres.py::test_recolhimento_espera_o_lancamento_e_nao_apaga_o_que_outra_transacao_realizou` (detectada) |
| `transactions/recurring_projection.py::recolher_alem_do_horizonte`, operações | ordem de aquisição | **Sem efeito observável isolado**, como a da operação em `_lock_entry_graph`: o recolhimento trava as contas antes e os lançamentos depois. Sem teste. |
| `bank_statements/reconciliation.py::_get_line_in_scope` (linhas do extrato) | linha ignorada por outra transação não vira lançamento | `test_travas_postgres.py::test_linha_ignorada_por_outra_transacao_nao_vira_lancamento` (detectada) |
| `bank_statements/reconciliation.py::_locked_entry_for_update` (lançamento a conciliar) | adquirir contas e grafo antes das linhas; impedir duas linhas de realizar o mesmo lançamento | `test_concorrencia_financeira_postgres.py::test_duas_linhas_concorrentes_nao_realizam_o_mesmo_lancamento_duas_vezes`; `test_travas_postgres.py::test_criar_lancamento_e_desfazer_lote_concorrem_conta_antes_da_linha` (passaram na rodada dirigida) |
| `bank_statements/reconciliation.py::undo_statement_import` | desfazer lote espera a conciliação, relê estado e autorização após a espera, e não adquire grafo novo fora da ordem | `test_travas_postgres.py::test_desfazer_importacao_espera_a_conciliacao_em_andamento_e_a_desfaz`; `::test_desfazer_importacao_revalida_acesso_depois_de_esperar_a_conta`; `::test_desfazer_lote_aborta_se_conciliacao_adiciona_conta_ao_grafo`; parâmetros de `::test_desfazer_conciliacoes_das_duas_pontas_nao_gera_deadlock` (passaram na rodada dirigida) |
| `bank_statements/reconciliation.py::_lock_lines_for_reconciliation` / `::_devolver_linha_da_outra_ponta` | desfazer a realização de uma ponta devolve também a linha da contraparte sem cruzar locks de linha e lote | `test_travas_postgres.py::test_desfazer_conciliacoes_das_duas_pontas_nao_gera_deadlock` cobre `[linha, linha]`, `[lote, lote]` e `[linha, lote]`; o teste passou na rodada dirigida. `_devolver_linha_da_outra_ponta` recebe as linhas adquiridas por `_lock_lines_for_reconciliation`; não trava a contraparte por conta própria. |
| `bank_statements/extrato.py::_linha_travada` | aplicar plano sobre linha ainda disponível | `test_travas_postgres.py::test_linha_travada_do_extrato_espera_e_recusa_a_linha_ignorada_por_outra_transacao`; criação a partir da linha concorrendo com desfazer lote em `::test_criar_lancamento_e_desfazer_lote_concorrem_conta_antes_da_linha` (passaram na rodada dirigida) |
| `bank_statements/extrato.py::_aplicar_com_lancamento` (lançamento que vira transferência) | recusar se o lançamento mudou desde a prévia | `test_travas_postgres.py::test_transferir_com_lancamento_espera_o_lancamento_e_recusa_o_que_outra_transacao_mudou` (detectada) |
| `bank_statements/services.py::import_statement_file` (advisory) | reimportações simultâneas contam duplicatas sem erro | `test_concorrencia_financeira_postgres.py::test_reimportacoes_simultaneas_contam_duplicatas_sem_erro` (detectada) |
| `bank_statements/fatura.py::processar` (linhas novas do lote) | fatura processada ao mesmo tempo grava uma vez | `test_fatura_concorrencia_postgres.py::test_fatura_processada_ao_mesmo_tempo_grava_uma_vez` (detectada) |
| `bank_statements/fatura_projetada.py::atualizar` (conta do cartão) | ler a conta do cartão travada | **Coberta por** `lock_accounts(ids_contas)`, chamado logo acima na mesma transação com todas as contas. É a mesma linha travada duas vezes. Sem teste. |
| `bank_statements/regras.py::salvar` (`StatementRule`) | edição concorrente com exclusão não ressuscita uma regra apagada; a view fotografa sob lock para auditoria | `test_travas_postgres.py::test_editar_regra_espera_a_exclusao_e_nao_recria_a_regra` (service: espera o DELETE e recusa; linha ausente após commit); `test_regras_de_extrato_tela.py::test_edicoes_concorrentes_auditam_cada_estado_apos_esperar_o_lock` (view: `old_values` da segunda edição parte do `new_values` da primeira); `::test_edicao_da_regra_persiste_se_auditoria_best_effort_falhar` (o contrato best-effort não cancela a edição). Execução focada e suíte completa passaram em 30/11/2026; sem mutação isolada do lock. |
| `banking/services.py::_assert_account_unique` (advisory, conta única) | dois cadastros iguais criam uma conta só | `test_conta_unica_concorrencia_postgres.py::test_mesmo_nome_ao_mesmo_tempo_cria_uma_conta_so` (detectada) |
| `accounts/login_lockout.py::register_failed_login_attempt` (falha de login) | duas falhas simultâneas não perdem a contagem | `test_travas_postgres.py::test_falha_de_login_espera_a_outra_e_nao_perde_a_contagem` (detectada) |
| `accounts/login_lockout.py::clear_login_failures` (limpar falhas) | zerar a contagem após o login correto | **Sem efeito observável**: o método grava constantes (`failure_count = 0`, `locked_until_ts = None`), então o resultado é o mesmo com ou sem a trava. Sem teste. |
| `transactions/management/commands/reconciliar_status_operacoes.py::handle` | comando de manutenção que recalcula o status das operações | **Coberta por** `lock_accounts(contas)` tomada antes, com todas as contas das operações. Comando manual, fora do fluxo do dia a dia. Sem teste. |
| `core/views.py::permissions_view`, ação `assign_operation_responsible` | duas requisições não atribuem responsáveis diferentes à mesma recorrência nem registram dois sucessos | `test_transfer_destination_access.py::test_duas_atribuicoes_concorrentes_preservam_o_primeiro_responsavel` (view real: segunda espera, é recusada, só o primeiro responsável e uma auditoria persistem). Focados e suíte completa passaram em 30/11/2026, em PostgreSQL efêmero. |

## Pendências declaradas

- As disputas acima têm testes comportamentais com PostgreSQL real e observação da espera em `pg_stat_activity`,
  com timeouts finitos. O teste de `salvar` é no service e cobre edição contra exclusão confirmada, que detecta
  a ressurreição da regra; não mede isoladamente a retirada do lock. O teste de atribuição percorre a view e
  confere responsável, recusa e auditoria. O teste de edição pela view confirma snapshots encadeados quando as
  auditorias são gravadas. `audit_action` continua best-effort por contrato; esses testes não tornam a trilha
  obrigatória se a própria gravação da auditoria falhar.
- As linhas marcadas "sem efeito observável" ou "coberta por" dependem do raciocínio escrito aqui. Se um escritor
  novo de `AccountMonthClose` ou de `CashFlowEntry` surgir **sem** passar por `lock_accounts`, as travas de dentro
  passam a ser a única proteção e pedem teste.

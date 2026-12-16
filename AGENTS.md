# Controle Bancário — guia de trabalho

<!-- comum: início. Cópia de _manutencao/compartilhados/AGENTS-comum.md; mude lá e rode sincronizar.py --aplicar. -->
## Regras comuns aos repositórios

**Escopo.** Confirme o checkout e leia a seção de validação deste projeto.
Em tarefas que cruzam repositórios, confira o guia de cada lado do contrato.
Use a documentação do assunto e o código que implementa a regra para resolver
divergências. Relatórios datados registram o estado observado naquela data.

**Autorização.** Deploy, publicação, alterações no VPS e exclusão de dados,
volumes ou backups exigem autorização do mantenedor. Respeite o escopo já
autorizado. Consultas de leitura pertinentes à tarefa e decisões técnicas
reversíveis estão incluídas. Não exponha dados privados nas consultas.

**Entrega.** Valide conforme a seção “Validação”. Em projetos com remoto,
use branch temporária e PR para a main. Aguarde a CI aplicável passar antes
do merge e remova a branch integrada. Dependabot segue por PR com revisão
e merge manual. Preserve o histórico da main, sem push forçado ou rebase.
Respeite pedidos de trabalho local. Informe comandos, resultados e pendências.
A exceção de desenvolvimento contínuo vale apenas para o site Villa Rica,
conforme o guia local. Deploy continua sujeito a autorização.

**Dados e dependências.** Identifique a origem dos dados e o alvo da operação.
Só trate como descartável o ambiente de teste identificado pelo projeto.
Guarde segredos fora do Git. Preserve o sigilo em documentos, código, imagens,
logs, diffs e relatórios.
Ao ampliar a faixa de uma dependência, preserve o piso verificado até haver
evidência de incompatibilidade.
Diante de alerta, confira a versão efetivamente resolvida no lock ou nas
constraints. Atualize e valide no ambiente do projeto. Registre motivo e data
de qualquer exceção.

**Testes.** Consulte `docs/TESTES.md` onde existir. Se um teste falhar, confronte
o resultado com o contrato e corrija o código, o teste ou o ambiente conforme a
causa. Execute em sequência as verificações que recriam o mesmo banco ou serviço.

**Manutenção dos guias.** Edite a fonte canônica dos arquivos compartilhados e
use o procedimento de conferência e aplicação em
`_manutencao/compartilhados/README.md`. No guia local, registre limites,
armadilhas, comandos e decisões próprias. Uma decisão com alternativas cabe
em ADR com a linha `Estado:`. Acima de 900 palavras locais, revise a concisão.

**Deploy no VPS1.** Com autorização específica, `~/deploy.sh <app>` atualiza
o checkout por fast-forward e verifica `/health`. Sites estáticos usam o checkout
diretamente. Nos apps com contêineres, o script monta as imagens ou usa a imagem
validada do Wealthfolio quando disponível. Se a nova versão falhar na sonda,
o script tenta voltar à anterior. A reversão de código não desfaz migrações
nem dados. Edite o código no repositório de origem. Em apps com imagem,
valide as bases novas localmente antes de executar `--refresh` a pedido do
mantenedor. A opção reconstrói a versão que já está no ar.

**Dados de produção.** Antes de mudança destrutiva, migração que transforma
dados ou conversão, faça um dump novo com `~/backup-db.sh --forcar` no VPS e
confira-o no catálogo do BackupRestore. O agente de sincronização exige o
checksum produzido pelo procedimento oficial.
<!-- comum: fim -->

## O sistema

Controle bancário em Django 6.1, HTMX e PostgreSQL 17, no ar em
`https://bancario-mspa.duckdns.org` (deploy `~/deploy.sh bancario`). Docker
Compose é a interface: não instale ferramentas no host para contornar uma
falha; o `.venv` local é só de runtime.

Faz parte da frota com o MegaSena e o ControleRendaVariavel, que são Flask: a
semelhança buscada é de operação e contrato, não de framework. Divergir é
permitido quando for escolha consciente. O ConfortoTermico segue trilha
própria, e diferença em relação a ele não é débito.

Leia só o documento do assunto da mudança:

- `docs/domain.md`: invariantes financeiras; leia antes de mexer em saldo,
  recorrência, transferência, fechamento, importação ou conciliação;
- `docs/architecture.md`: componentes, esquema `leitura`, idioma e formato;
- `docs/development.md`: comandos e imagens-base;
- `docs/operations.md`: configuração, volumes, backup e VPS;
- `docs/CONCEITOS_FINANCEIROS.md`: vocabulário comum com o CRV e o Wealthfolio;
- `docs/travas.md`: locks de banco e o que cada um protege;
- `docs/decisoes-evolucao.md`: por que a projeção mensal roda no middleware, com
  as medidas e a condição de revisão; leia antes de mexer nesse gatilho;
- `docs/annual-planning-report.md`: contrato de contexto do relatório anual.

Consulte a versão resolvida do Django no `uv.lock` ao verificar comportamento
do framework.

## Validação

```powershell
.\scripts\quality.ps1
```

Ruff e pytest, em paralelo, contra o `postgres-teste` efêmero, que recebe a
cadeia inteira de migrações num banco vazio. Use sempre o script, também para
rodar parte da suíte (passe os argumentos a ele): ele serializa por mutex
antes de o Compose recriar o banco. Com outro comando, a suíte roda em série,
salvo se incluir `-n`. Durante o trabalho, teste focado à vontade; antes de
todo commit de código, o script completo.

- Mudança visível (template, HTMX, JS): suba a pilha e percorra a tela.
- Texto de interface: nasce marcado, com o português como `msgid` (como marcar
  está em `docs/architecture.md`, "Idioma e formato regional"; termos e tom em
  `docs/GLOSSARIO_I18N.md`). Rode `.\scripts\mensagens.ps1`, traduza e confira
  com `-Conferir`. Mudar a redação em português muda o `msgid`. Dado gravado,
  nome digitado e texto de máquina não se traduzem.
- Só documentação: `git diff --check` e
  a conferência em Docker do guia de arquivos compartilhados.
- Docker ou dependência: `docker compose config --quiet`, suba a pilha e
  confira `/health`.
- Schema ou transformação de dados: revise a migration à mão; em produção, o
  dump do bloco comum vem antes.
- A camada `django_db` não se desmarca: foi ela que mostrou que
  `@transaction.atomic` nunca tinha sido exercitado.

## Invariantes do domínio

- Valores financeiros em `Decimal`. Lançamento guarda valor positivo e o tipo
  define o efeito no saldo. Status: `a_vencer`, `vencidos` e `realizado`.
- A moeda pertence à conta, e conta com lançamento não muda de moeda; o que não
  tem conta está em `BRL`. Converter moeda não é assunto deste sistema: somar
  moedas diferentes levanta `MixedCurrencyError`, e as telas mostram um bloco
  de totais por moeda (`banking.services.currency_blocks`).
- Transferência interna mantém as duas pontas consistentes e não é receita nem
  despesa gerencial. Só se espelha na mesma moeda; entre moedas, cada ponta
  guarda o seu valor, sem parcelamento nem recorrência, e a taxa efetiva é
  derivada, nunca gravada.
- Fechamento mensal bloqueia mutações e conciliações do período; reabrir é
  explícito e auditável.
- Operação composta é atômica, com a transação delimitada no service; data e
  hora persistidas têm fuso.
- A projeção recorrente roda pelo middleware, em requisição autenticada, uma
  vez por mês a partir do dia configurado, e é idempotente. Worker ou fila pode
  substituir esse gatilho se preservar idempotência, auditoria, retry seguro e
  coordenação entre processos.
- Fluxo `urls -> views -> services -> models`; consulta vive no service (ou na
  view, se trivial). Repository ou query object só quando simplificar de
  verdade (consulta reutilizada, cache, fronteira de teste), com o motivo em
  `docs/architecture.md`.
- Colunas lidas pelo esquema `leitura` (FinancasMCP, Wealthfolio) não são
  removidas nem mudam de tipo sem recriar a view na mesma migração: o
  PostgreSQL recusa, de propósito.

## Segurança

- Autorização é de servidor, por titular e permissão; escrita usa CSRF; CSP
  sem código inline.
- O piso de senha é o do SharedAuth (`MIN_PASSWORD_LENGTH`, 10), lido por
  `accounts/password_validators.py` e `core/services.py`. Vale para senha nova
  ou trocada; o login não revalida, e `app_setting` abaixo do piso vale o piso.
- Senha criada ou redefinida pelo administrador liga `must_change_password`, e
  o middleware de `accounts/middleware.py` desvia toda requisição para
  `/change-password/` até a troca. O tamanho da senha sorteada vem de
  Configurações > Parâmetros.
- O SharedAuth entra sem o extra `[flask]`, de propósito: só o núcleo
  (`secrets`, `security`, `formatting`, `passwords`, `logs`, `ui`), sem
  middleware nem autenticação; `secrets` e `ui` quebram o boot, então subir a
  tag se valida abrindo uma tela. Vem do GitHub, na tag do `pyproject.toml` e
  no commit do `uv.lock`.

## Armadilhas

- O dump de produção do bloco comum não cobre `media_volume` (comprovantes):
  se a operação puder afetá-los, preserve a mídia à parte
  (`docs/operations.md`). Restauração é administrativa, com a aplicação parada
  e o destino conferido.
- `web` é o único serviço de aplicação (não há `app`); `migrate` aplica as
  migrações e o `collectstatic` antes dele.
- O PostgreSQL fica na série 17 para preservar o formato dos volumes.
- A varredura da imagem roda como contêiner, com `docker save` e `--input`:
  não monte o socket Docker nem troque por action de terceiro, que a política
  do repositório barra.

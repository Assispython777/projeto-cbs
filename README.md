# Projeto CBS

Busca os débitos de CBS na API de apuração e compara com as notas da contabilidade. Também extrai e lista os créditos de CBS (a conciliação de créditos com notas ainda não existe). Os dois lados podem ser exportados em CSV para o contador. Pagamentos e recolhimentos são só baixados e guardados em JSON (ainda sem leitor, CSV ou Excel).

**Estágio:** testado apenas com o servidor falso incluído no projeto. Ainda não foi testado contra a Receita Federal.

## Requisitos

- Python 3.10 ou superior
- Git
- Para buscar, conciliar e exportar CSV: nenhuma biblioteca extra
- Para gerar Excel (`converter_tabela.py`): `openpyxl`
- Para o backup no MySQL (`backup_mysql.py`, opcional): `mysql-connector-python` ou `pymysql`

Instalação das bibliotecas:

    python -m pip install openpyxl
    python -m pip install mysql-connector-python

## Teste com o servidor falso

Os comandos são para o PowerShell, no Windows.

**1. Baixar o projeto**

    git clone https://github.com/Assispython777/projeto-cbs.git
    cd projeto-cbs

**2. Criar a configuração e a pasta de notas**

    Copy-Item .env.example .env
    New-Item -ItemType Directory -Force CODIGO\notas_contabilidade
    Copy-Item exemplos\notas_exemplo.json CODIGO\notas_contabilidade\

Para o teste, o `.env` copiado já serve como está.

**3. Ligar o servidor falso** (deixe este terminal aberto)

    python CODIGO\mock_servidor_cbs.py

**4. Em um segundo terminal, na pasta do projeto, buscar os débitos**

    python CODIGO\api_cbs.py

Quando o programa pedir confirmação, digite `s`. No teste, nenhuma cota real é gasta.

**5. Conciliar**

    python CODIGO\ler_debito.py

**Resultado esperado com as notas de exemplo**

| Nota (final da chave) | Resultado |
|---|---|
| 1015 | Sem alteração. Tem `pgtoAntecipado`: o detalhe mostra `pgtoAntecipado=50,00` junto de `extinto=50,00`. Na API vem com `origem=30 - CANCELAMENTO_CREDITO` e `documento=91 - NFS-e` |
| 1020 | Divergente (apurado e saldo devedor: API 1000,00, contabilidade 950,00). Só traz `apurado` e `saldoDevedor`: os outros campos aparecem como `0,00` |
| 1030 | Somente contabilidade |

O servidor falso devolve os débitos no formato da documentação (`tiqueteSolicitacao`, `niConsumidor`, `origem`, `documento`, `registro`, `atualizacao`), com os zeros omitidos como na API real. Os valores são inventados e não provam se `pgtoAntecipado` está dentro de `extinto`.

O `pgtoAntecipado` é só exibido e comparado com a nota da contabilidade. Se vier com valor que não é número, o débito vai para pendentes e o programa continua.

## As 5 etapas da extração

O texto é o mesmo para os quatro tipos (débitos, créditos, pagamentos e recolhimentos):

    [1/5] Autenticando
    [2/5] Solicitando            (ou "Retomando tíquete salvo", sem gastar cota)
    [3/5] Consultando situação
    [4/5] Aguardando processamento | tentativa N | decorrido 00:03:00 | situação EM_PROCESSAMENTO | próxima consulta em 60 s
    [5/5] Arquivo baixado e salvo com sucesso

- No terminal, a linha da etapa 4 é atualizada no mesmo lugar.
- Depois da etapa 5 aparece `Próxima consulta de <tipo>: até dd/mm/aaaa` (veja "Janela da consulta").
- **Escada de espera no token (`/token`) e no POST de solicitação.** Conta como erro o HTTP 429 (limite de requisições) e a falha de conexão ou de tempo (timeout):

  | Erro | O que o programa faz |
  |---|---|
  | 1º | Espera 30 min e tenta de novo |
  | 2º | Espera 240 min e tenta de novo |
  | 3º | Para, com mensagem dizendo a partir de quando tentar de novo (dia e hora local) |

  Durante a espera, o painel mostra a contagem regressiva; Ctrl+C encerra de forma limpa. Se a resposta trouxer `Retry-After` maior que a espera da escada, vale o `Retry-After`. Os tempos ficam em constantes no topo do `api_cbs.py`. No HTTP 429 do POST, a mensagem lembra que, se a causa for a cota diária, ela volta à meia-noite (horário de Brasília).
- **HTTP 401, 403 e 404** no token ou no POST **não** repetem: o programa para na hora e explica a causa (401: credencial recusada; 403: sem permissão para esta API ou este CNPJ; 404: endereço errado em `CBS_BASE_URL`/`CBS_TOKEN_URL`). Outros erros HTTP também param sem repetir.
- **Falha de conexão no POST de solicitação:** o programa separa o antes e o depois do envio.
  - **Antes de enviar** (conexão recusada, nome do servidor não encontrado, rede ou host inalcançável): o pedido não saiu da máquina, então segue a escada 30/240 min.
  - **Depois de enviar, ou sem como ter certeza** (tempo esgotado esperando a resposta, conexão cortada, resposta incompleta): **não** repete. Para com o aviso "a solicitação pode ter chegado à Receita e gastado cota; confira o painel/arquivos antes de tentar de novo", registra `erro_incerto` no log e sai com código 1.
  - No /token e nas consultas (GET), a falha de conexão segue como antes.
- **Tempo limite (`CBS_TIMEOUT`):** sem a variável, o POST de solicitação espera a resposta por até 60 s e as outras chamadas por 15 s. Com a variável definida, o valor dela vale para todas as chamadas.
- **Limite da API (HTTP 429) na situação ou no download:** continua como antes. O programa espera e tenta de novo; com `Retry-After`, respeita esse valor (nunca menos de 60 s); sem ele, espera 60, 120, 240 e 480 s, e depois 600 s em cada nova tentativa.
- **Tempo máximo de espera:** 250 minutos (a Receita informa até 240), contados a partir do tíquete recebido. Ao atingir, o programa encerra e o tíquete continua salvo.
- **Ctrl+C** encerra de forma limpa. O tíquete fica salvo, e rodar o mesmo comando retoma de onde parou, sem gastar cota.
- `ERRO` ou `EXPIRADA`: o programa encerra com a mensagem da Receita, sem Traceback.

Variáveis novas (opcionais) no `.env`:

| Variável | Padrão | Para que serve |
|---|---|---|
| `CBS_INTERVALO_CONSULTA` | `60` | Segundos entre consultas de situação. Nunca abaixo de 30. |
| `CBS_DEBUG` | vazio | Com `1`, os erros mostram o traceback completo (sem isso aparecem só tipo, mensagem, arquivo/linha e causa). Pode conter dados do contribuinte: não envie a terceiros. |
| `CBS_MASCARAR_CHAVE` | vazio | Com `1`, mascara a chave da nota na tela dos relatórios (veja "Máscara na tela"). O CSV nunca mascara. |
| `CBS_ESPERA_TESTE` | vazio | **Só para o servidor falso.** Encurta as esperas reais para esse número de segundos (inclusive a escada de 30/240 min e a pausa de 15 min do modo `todos`). É ignorada se `CBS_BASE_URL` não for `127.0.0.1` ou `localhost`. |
| `CBS_LOG_SOLICITACOES` | `CODIGO/log_solicitacoes.csv` | Arquivo do registro local das solicitações (veja "Registro das solicitações"). Fora do Git. |
| `CBS_PASTA_EXCEL_DEBITOS` | `CODIGO/excel_debitos` | Onde o `converter_tabela.py` grava o Excel de débitos. Criada se não existir. Fora do Git. |
| `CBS_PASTA_EXCEL_CREDITOS` | `CODIGO/excel_creditos` | Onde o `converter_tabela.py` grava o Excel de créditos. Criada se não existir. Fora do Git. |

Cenários do servidor falso (variável `MOCK_CENARIO`, definida no terminal do servidor antes de ligá-lo):

| Cenário | O que acontece |
|---|---|
| `sucesso` (padrão) | Processa e libera o arquivo |
| `erro` / `expirada` | Termina com `ERRO` / `EXPIRADA` |
| `limite` | `/token` e `/v2/situacao` respondem HTTP 429 nas primeiras `MOCK_LIMITE_N` chamadas (padrão 2) e depois funcionam. `MOCK_LIMITE_RETRY_AFTER` envia o cabeçalho `Retry-After` |
| `limite_post` | O POST de solicitação responde sempre HTTP 429 |
| `limite_post_n` | O POST responde HTTP 429 nas primeiras `MOCK_LIMITE_N` chamadas (padrão 2, todos os tipos contados juntos) e depois funciona. Serve para testar a escada de espera |
| `proibido_post` | O POST de solicitação responde HTTP 403 (sem permissão) |
| `vazio` | O arquivo de retorno vem com `apuracao: []` (nada novo na janela), em qualquer tipo. O programa baixa, avisa "RETORNO VAZIO" e termina sem erro |

Exemplo de teste rápido do cenário `limite`:

    # terminal 1
    $env:MOCK_CENARIO="limite"; $env:MOCK_LIMITE_N="2"; python CODIGO\mock_servidor_cbs.py
    # terminal 2
    $env:CBS_ESPERA_TESTE="1"; python CODIGO\api_cbs.py creditos

## Créditos (somente extração)

Com o servidor falso ligado, em outro terminal:

    python CODIGO\api_cbs.py creditos

- Sem argumento, ou com `debitos`, o programa busca débitos, como antes. Os valores aceitos são `debitos`, `creditos`, `pagamentos`, `recolhimentos` e `todos`; qualquer outro é recusado.
- **`todos`** busca os quatro tipos, nesta ordem: débitos, créditos, pagamentos e recolhimentos. Há uma pausa de 15 minutos antes de cada nova solicitação que vem depois de outra (contagem regressiva no painel):

      python CODIGO\api_cbs.py todos

  - Todas as confirmações `[s/N]` são pedidas no início, para a pausa não parar esperando resposta.
  - Se um tipo falhar de vez, os seguintes não são solicitados. O programa diz o que rodou e o que faltou (linha `[RESUMO]`).
  - Tipo que só retoma um tíquete salvo não faz nova solicitação, então não tem pausa antes dele.
- Os créditos vão para `CODIGO\json_api_creditos` (variável `CBS_PASTA_SAIDA_CREDITOS`), com nomes `creditos_cbs_<data>.json`.
- O tíquete de créditos fica em `tiquete_cbs_creditos.json`, separado do de débitos (`tiquete_cbs.json`). Um nunca é retomado pelo outro.
- Cada nova solicitação de créditos também pede confirmação `[s/N]` e gasta cota.
- Cada tipo precisa de uma pasta própria. Se duas variáveis de pasta apontarem para o mesmo lugar, o programa para antes de qualquer chamada (código 2).

Ponto ainda não confirmado na documentação: o fluxo de situação e download de créditos, pagamentos e recolhimentos foi assumido igual ao de débitos (para créditos, já confirmado em teste real).

## Pagamentos e recolhimentos (só baixar e guardar)

    python CODIGO\api_cbs.py pagamentos
    python CODIGO\api_cbs.py recolhimentos

O programa faz a solicitação (`POST /v2/pagamentos/{cnpj}` ou `POST /v2/recolhimentos/{cnpj}`), espera, baixa e guarda o JSON. Situação, download, tíquete, escada de espera, registro e retomada funcionam como em débitos. Ainda não há leitor, CSV nem Excel para esses dois tipos, e o `converter_tabela.py todos` continua só com débitos e créditos.

| | Pagamentos | Recolhimentos |
|---|---|---|
| Pasta (padrão) | `CODIGO\json_api_pagamentos` | `CODIGO\json_api_recolhimentos` |
| Variável da pasta | `CBS_PASTA_SAIDA_PAGAMENTOS` | `CBS_PASTA_SAIDA_RECOLHIMENTOS` |
| Arquivo do tíquete | `tiquete_cbs_pagamentos.json` | `tiquete_cbs_recolhimentos.json` |
| Nome do arquivo | `pagamentos_cbs_<data>.json` | `recolhimentos_cbs_<data>.json` |

Pastas e tíquetes ficam fora do Git.

Estrutura do retorno (a raiz é igual à de débitos: `tiqueteSolicitacao`, `ni`, `niConsumidor`, `geradoEm`, `apuracao`):

- `apuracao[]`: `dataArrecadacao` (AAAA-MM-DD) e a lista `pagamentos[]`. **Em recolhimentos a lista também se chama `pagamentos`.**
- `pagamentos[]`: `numeroDARF` (17 dígitos), `tipo` (1 = RAD, 2 = PCONT) e `composicao[]`. Na API de pagamentos, RAD traz também `niAdquirente` e PCONT traz `niContribuinte`. Em recolhimentos só existe o tipo 1, sem esses dois campos.
- `composicao[]`: `sequencial`, `pa` (MM/AAAA), `vencimento`, `principal`, `multa`, `juros` e `total`. Em recolhimentos há também `niFornecedor` (obrigatório) e `chaveDFE` (opcional). Em pagamentos do tipo RAD, `niContribuinte` e `chaveDFE` são opcionais.

Com o servidor falso, a tela mostra `2 apuração(ões) e 3 item(ns) de pagamentos` e `1 apuração(ões) e 2 item(ns) de recolhimentos`.

## Cota diária

Regra oficial: **4 solicitações por dia, por credencial e por API**. Débitos, créditos, pagamentos e recolhimentos têm cotas separadas. A cota zera à meia-noite; a documentação não diz o fuso, e o programa trata como horário de Brasília.

- Antes de cada nova solicitação, a confirmação `[s/N]` mostra quantas solicitações daquele tipo constam **hoje** no registro (`log_solicitacoes.csv`), contando os resultados `aceita` e `erro_incerto`.
- Essa contagem é só o registro **desta máquina**: solicitações feitas com a mesma credencial em outro computador ou programa não aparecem.
- Com 4 ou mais, aparece um aviso forte, mas o programa não bloqueia: a decisão é de quem está rodando.
- Registro ausente, vazio ou ilegível não para o programa.
- Retomar um tíquete salvo não gasta cota.

## Janela da consulta

Regra oficial: cada consulta traz o que foi incluído ou atualizado desde a última consulta concluída, **limitado aos últimos 8 dias, contando o dia de hoje**. Exemplo oficial: uma consulta em 29/09 alcança desde 22/09 às 00:00. Sem consulta concluída nos últimos 3 meses, a janela começa no dia 1º do mês corrente.

- A última consulta é o maior `geradoEm` dos JSON já salvos na pasta do tipo (um arquivo com `apuracao: []` também conta), convertido para o horário de Brasília (UTC-3).
- **Antes da confirmação**, o programa mostra a data da última consulta e o início da janela de hoje. Se a última consulta for anterior a esse início, aparece um `[AVISO DE JANELA]` com o intervalo que pode não vir.
- Pasta vazia ou inexistente: o programa diz que é a primeira consulta e que a janela começa no dia 1º do mês.
- JSON ilegível na pasta: aviso, e o arquivo é ignorado no cálculo. O alerta nunca impede a consulta.
- **Depois do download**: `Próxima consulta de <tipo>: até dd/mm/aaaa` (data da consulta + 7 dias). Consultando até essa data, nada fica de fora.

## Ler os créditos baixados

    python CODIGO\ler_credito.py

- Lê todos os `.json` de `CBS_PASTA_SAIDA_CREDITOS` (padrão `CODIGO\json_api_creditos`). Só usa a API, sem notas da contabilidade.
- **Identidade do crédito: chave + emissão + origem.** Um crédito normal e o cancelamento ou a devolução da mesma nota podem ter a mesma chave e a mesma emissão; com a origem na identidade, os dois ficam. Origem ausente ou inválida entra como `?` e gera um aviso. O relatório mostra `Chave | Emissão | origem`.
- Junta os arquivos em ordem de `geradoEm`. O mesmo crédito que aparece em mais de um arquivo fica com a versão de maior `atualizacao` (empate: o arquivo de `geradoEm` mais novo), e o relatório diz quantos foram substituídos.
- O mesmo crédito repetido **dentro de um arquivo** também fica com a maior `atualizacao` (empate: o que aparece depois). Sai um AVISO `duplicidade_intra_arquivo` dizendo qual ficou e a `atualizacao` dos dois. Nada é descartado em silêncio.
- Um arquivo com `"apuracao": []` é válido: conta como lido, com 0 créditos, e isso não é erro.
- Um arquivo ilegível ou fora do formato vai para o caderno de ocorrências, e o programa continua.
- Crédito sem `apurado` ou sem `saldoCredor` (obrigatórios), ou com valor que não é número, aparece como `[PENDENTE]` e fica fora do total do PA.
- O relatório mostra, por PA, cada crédito com todos os campos e um total por PA.
- Os valores são os da API, sem conta do programa (fora o total por PA).

Resultado esperado com o servidor falso (`MOCK_CENARIO=sucesso`), conferido à mão:

| PA | Conta | Total |
|---|---|---|
| 10/2026 | apurado: 500,00 + 150,00 | 650,00 |
| 10/2026 | saldoCredor: 90,00 + 150,00 | 240,00 |
| 11/2026 | apurado | 80,00 |
| 11/2026 | apropriacao: suspenso 5,00 + prescrito 2,50 + apropriado 72,50 | 80,00 (igual ao apurado) |

Com `MOCK_CENARIO=vazio`, o relatório mostra 1 arquivo lido e 0 créditos, sem erro.

## Exportar para o contador (CSV)

    python CODIGO\ler_debito.py --csv
    python CODIGO\ler_credito.py --csv

- O CSV vai para `CBS_PASTA_RELATORIOS` (padrão `CODIGO\relatorios`, fora do Git), com nomes `debitos_api_<data>.csv` e `creditos_api_<data>.csv`.
- Há uma linha por débito ou crédito da API e uma coluna por campo, com o mesmo nome do JSON (ex.: `cbs.apurado`, `cbs.apropriacao.utilizacao.naoUtilizado.saldoCredor`). Há também as colunas `arquivo`, `pa` e `campos_extras`; nos créditos, também `pendencias`.
- O CSV abre direto no Excel em português: UTF-8 com BOM, separador `;` e vírgula decimal. Valor ausente sai como `0,00`.
- `chave`, `ni` e `niConsumidor` vão no formato `="..."`, para o Excel não convertê-los em número (o que cortaria dígitos).
- `tiqueteSolicitacao` aparece só com os 8 primeiros caracteres, no relatório e no CSV.
- **Por que argumento e não menu:** o `ler_debito.py` não tinha menu, e o `api_cbs.py` já usa argumentos. Um argumento funciona em atalhos e agendamentos e não para o programa esperando uma resposta. Qualquer outro argumento é recusado com a mensagem de uso.

Campo que não está na documentação não quebra o programa: aparece na linha `campos extras encontrados: ...` e na coluna `campos_extras`.

## Converter para tabela (Excel)

O fluxo é **JSON -> Excel**. Os JSON baixados da API continuam sendo a base: o conversor só lê, nunca altera um JSON nem as notas. O Excel é uma visão para o contador e pode ser gerado de novo a qualquer momento.

    python CODIGO\converter_tabela.py debitos
    python CODIGO\converter_tabela.py creditos
    python CODIGO\converter_tabela.py todos

Sem argumento, aparece um menu:

    1 - Débitos
    2 - Créditos
    3 - Ambos
    0 - Sair

Opção inválida repete o menu. Argumento desconhecido encerra com a mensagem de uso (código 2).

**Pastas (débito e crédito separados)**

| Conteúdo | Débitos | Créditos |
|---|---|---|
| JSON da API (entrada) | `CBS_PASTA_SAIDA` (`CODIGO\json_api`) | `CBS_PASTA_SAIDA_CREDITOS` (`CODIGO\json_api_creditos`) |
| Excel (saída) | `CBS_PASTA_EXCEL_DEBITOS` (`CODIGO\excel_debitos`) | `CBS_PASTA_EXCEL_CREDITOS` (`CODIGO\excel_creditos`) |

- Um arquivo por execução e por tipo: `debitos_<AAAAMMDD_HHMMSS>.xlsx` e `creditos_<AAAAMMDD_HHMMSS>.xlsx`. O arquivo é gravado num temporário e renomeado no fim.
- As pastas de Excel estão no `.gitignore`: as planilhas têm valores completos, sem máscara.
- Débitos: mesma leitura e conciliação do `ler_debito.py` (todos os arquivos da pasta; o arquivo de `geradoEm` mais novo vence). Se houver notas em `CBS_PASTA_NOTAS`, entra a aba Conciliação; se não houver, a planilha sai sem ela e a tela avisa (não é erro).
- Créditos: mesma leitura e consolidação do `ler_credito.py`.
- JSON com `"apuracao": []` gera a planilha mesmo assim, só com os cabeçalhos, e a tela avisa.
- Se aparecer "Sem permissão para gravar", feche a planilha da pasta que estiver aberta no Excel e rode de novo. O detalhe técnico só aparece com `CBS_DEBUG=1`.

**Abas**

| Aba | Conteúdo |
|---|---|
| Resumo | Tipo, NI base, data de geração, arquivos encontrados e lidos, registros, pendências, ocorrências e a lista dos arquivos de origem (nome e `tiqueteSolicitacao` resumido). Sem fórmulas. |
| Dados | Uma linha por débito ou crédito, com as mesmas colunas do CSV. Valores como número (formato `#.##0,00`) e datas como data/hora (em UTC). `ni`, `niConsumidor` e `chave` sempre como texto. `origem` e `documento` como "código - nome". Cabeçalho congelado, autofiltro, ordem por PA e emissão. |
| Totais por PA | Uma linha por PA com fórmulas `SUMIFS`/`COUNTIFS` que leem a aba Dados, e uma linha de total geral com `SUM`. Débitos: todos os campos de `cbs`. Créditos: `apurado`, `excedente` e as partes de `apropriacao`, `utilizacao` e `naoUtilizado`. |
| Conciliação | Só débitos, quando há notas. Uma linha por débito (chave + emissão) com o status (sem alteração, divergente, pendente, somente API, somente contabilidade), os valores da API e da contabilidade lado a lado e os campos divergentes. É o mesmo resultado do `ler_debito.py`. |
| Ocorrências | Severidade, arquivo, tipo, identificador e detalhe. |

- **Créditos pendentes ficam fora da soma** em "Totais por PA", como no `ler_credito.py`. Uma nota no topo da aba diz isso. Na fórmula, só entram as linhas com a coluna `pendencias` vazia.
- Texto vindo da API é sempre gravado como texto. Um valor que comece com `=`, `+`, `-` ou `@` nunca vira fórmula.

## Backup no MySQL (somente os JSON)

O banco guarda **só os JSON**, como vieram da API. O Excel nunca vai para o banco.

1. Criar a tabela uma vez: rodar `CODIGO\sql\cbs_json_backup.sql` no MySQL (tabela `cbs_json_arquivo`).
2. Preencher no `.env` as variáveis `MYSQL_HOST`, `MYSQL_PORT`, `MYSQL_DATABASE`, `MYSQL_USER` e `MYSQL_PASSWORD`.
3. Conferir antes, sem conectar:

        python CODIGO\backup_mysql.py --dry-run

4. Enviar:

        python CODIGO\backup_mysql.py
        python CODIGO\backup_mysql.py --tipo debitos

- Lê as duas pastas de JSON (`--tipo debitos`, `creditos` ou `todos`; padrão `todos`).
- Cada arquivo é identificado pelo SHA-256 dos seus bytes. Arquivo que já está no banco (mesmo tipo e mesmo hash) é pulado, mesmo que tenha sido renomeado.
- `--dry-run` só lista o que seria enviado. Ele não conecta, então não sabe quais já estão no banco.
- A senha nunca é impressa. Erro de conexão aparece em português, sem traceback (traceback só com `CBS_DEBUG=1`).
- Sem `mysql-connector-python` nem `pymysql` instalados, o programa diz como instalar e sai com código 3.
- Ainda não foi testado contra um MySQL real.

## Registro das solicitações

Cada POST de solicitação (débitos, créditos, pagamentos ou recolhimentos) acrescenta uma linha em `CODIGO\log_solicitacoes.csv` (variável `CBS_LOG_SOLICITACOES`). O arquivo só cresce: nada é apagado nem reescrito.

- Formato: UTF-8 com BOM, separador `;`, abre direto no Excel.
- Colunas: `data_hora` (hora local), `tipo` (`debitos`, `creditos`, `pagamentos` ou `recolhimentos`), `resultado` e `tiquete` (só os 8 primeiros caracteres).
- `resultado`: `aceita`, `429`, `erro_conexao` (falha antes de enviar), `erro_incerto` (falha depois de enviar; não repete), `401`, `403`, `404` ou `erro_outro`. Na escada de espera, cada tentativa vira uma linha.
- Não grava NI, CNPJ nem chave de nota.
- Retomar um tíquete salvo não gera linha, porque não há nova solicitação.
- Se não conseguir gravar (arquivo aberto no Excel, sem permissão), mostra um aviso e o programa segue.
- Fica fora do Git (`.gitignore`).
- É dele que sai a contagem do dia mostrada na confirmação (veja "Cota diária").

## Máscara na tela

- Na tela (relatórios e caderno de ocorrências), `ni` e `niConsumidor` aparecem mascarados: ficam os 2 primeiros e os 2 últimos dígitos (`12345678` vira `12****78`; `12345678000100` vira `12**********00`). Vale também para o título "NI BASE" e para as ocorrências que citam NI.
- **`CBS_MASCARAR_CHAVE=1`** mascara também a chave da nota na tela (ficam os 6 primeiros e os 4 últimos caracteres), porque a chave da NF-e contém o CNPJ do emitente. O padrão é desligado, porque a chave completa é necessária para conferir as notas.
- O **CSV nunca mascara**: o contador precisa dos valores completos.
- A máscara é só para exibir. Cálculos, comparações e identificadores usam sempre o valor completo.

## O que cada campo significa

Resumo em uma frase por campo. Antes de usar em decisão contábil, confira na documentação oficial (https://docs.receitafederal.gov.br/apuracao-cbs/). Valor numérico ausente vale zero: a API omite os zeros, exceto `apurado`, `saldoDevedor` e `saldoCredor`.

**Cabeçalho do arquivo e apuração**

| Campo | Significado |
|---|---|
| `tiqueteSolicitacao` | Identificador da solicitação que gerou o arquivo. |
| `ni` | CNPJ base (8 dígitos) do contribuinte consultado. |
| `niConsumidor` | Número de identificação que vem no retorno (no servidor falso, um CNPJ de 14 dígitos); confirmar o sentido exato na documentação. |
| `geradoEm` | Data e hora em que o arquivo foi gerado. |
| `pa` | Período de apuração, no formato mm/aaaa. |

**Cada débito ou crédito**

| Campo | Significado |
|---|---|
| `origem` | O que gerou o registro (0 NORMAL, 20 a 29 devoluções, 30 a 34 cancelamentos, 50 a 56 perecimento no transporte). Aparece como "código - nome"; código fora da tabela aparece como `DESCONHECIDO (codigo X)`. |
| `documento` | Modelo do documento fiscal (55 NF-e, 57 CT-e, 65 NFC-e, 91 NFS-e etc.). Aparece como "código - nome". |
| `chave` | Chave de acesso do documento fiscal (até 100 caracteres). |
| `emissao` | Data e hora de emissão do documento. Junto com a chave, identifica o débito; nos créditos, a identidade é chave + emissão + origem. |
| `registro` | Data e hora em que o documento foi registrado. |
| `atualizacao` | Data e hora da última atualização do registro. Nos créditos, decide qual versão vale. |

**Débitos: bloco `cbs`**

| Campo | Significado |
|---|---|
| `apurado` | Valor de CBS apurado no documento. |
| `saldoDevedor` | Quanto ainda resta a pagar. |
| `excedente` | Valor excedente informado pela API; confirmar a definição na documentação. |
| `inexigivel` | Parte do valor que não é exigível. |
| `suspenso` | Parte do valor com exigibilidade suspensa. |
| `pgtoAntecipado` | Parte do apurado extinta por pagamento antecipado, identificada em nota de débito. |
| `extinto` | Parte do valor já extinta. |

**Créditos: bloco `cbs`**

| Campo | Significado |
|---|---|
| `apurado` | Valor do crédito de CBS apurado no documento. |
| `excedente` | Valor excedente informado pela API; confirmar a definição na documentação. |
| `apropriacao.inapropriavel` | Parte do crédito que não pode ser apropriada. |
| `apropriacao.suspenso` | Parte com apropriação suspensa. |
| `apropriacao.prescrito` | Parte prescrita (prazo de uso vencido). |
| `apropriacao.aApropriar` | Parte que ainda será apropriada. |
| `apropriacao.apropriado` | Parte já apropriada. |
| `apropriacao.utilizacao.inutilizavel` | Parte apropriada que não pode ser utilizada. |
| `apropriacao.utilizacao.utilizado` | Parte já utilizada. |
| `apropriacao.utilizacao.restabelecido` | Parte que voltou a ficar disponível. |
| `apropriacao.utilizacao.naoUtilizado.saldoCredor` | Saldo de crédito ainda não utilizado (obrigatório). |
| `apropriacao.utilizacao.naoUtilizado.pedidoRessarcimento` | Parte do saldo objeto de pedido de ressarcimento. |

## Endereço de produção

O endereço base de produção é:

    https://api.receitafederal.gov.br/apuracao-cbs

Ele vai em `CBS_BASE_URL` **sem** `/v2` e **sem** `/creditos` (ou `/debitos`) no final. O programa acrescenta esses trechos.

**O uso com dados reais exige autorização por escrito da empresa.** Sem ela, use apenas o servidor falso.

## Como a conciliação decide

A API é a base. A mesma nota é identificada por chave + data de emissão.

- **Sem alteração:** valores de CBS iguais.
- **Divergente:** algum valor de CBS diferente.
- **Pendente:** falta dado obrigatório ou há valor que não é número.
- **Somente API** ou **somente contabilidade:** a nota existe em um lado só.

Campo opcional ausente vale zero. O programa compara os campos da API com os da nota; não recalcula o `saldoDevedor` (vale o valor da API).

## Teste no Piloto da CBS (Receita Federal)

Ainda não testado pelo projeto. Siga na ordem.

**1. Antes de começar**

- A empresa confirma a autorização do teste por escrito (um e-mail serve).
- A empresa está no Piloto: https://piloto-cbs.tributos.gov.br/
- Quem vai executar tem procuração digital e permissão para gerar a credencial da API.
- A credencial (Client ID e Client Secret) foi gerada.

**2. Baixar uma cópia nova do projeto**

Não reaproveite a pasta do teste com o servidor falso: o programa junta tudo o que encontra.

    mkdir piloto-cbs
    cd piloto-cbs
    git clone https://github.com/Assispython777/projeto-cbs.git
    cd projeto-cbs
    Copy-Item .env.example .env
    New-Item -ItemType Directory -Force CODIGO\notas_contabilidade

**3. Editar o `.env`**

    notepad .env

Altere somente estas linhas:

    CBS_BASE_URL=https://api.receitafederal.gov.br/apuracao-cbs-prr
    CBS_TOKEN_URL=https://api.receitafederal.gov.br/token
    CBS_CLIENT_ID=client_id_da_empresa
    CBS_CLIENT_SECRET=client_secret_da_empresa
    CBS_CNPJ_BASE=8_primeiros_digitos_do_CNPJ

- **Não coloque `/v2` no final de `CBS_BASE_URL`.** O programa já acrescenta.
- **Confirme os dois endereços no portal oficial antes de rodar.** O do Piloto não foi confirmado em fonte oficial.
- Não ligue o servidor falso.

**4. Colocar as notas**

Salve em `CODIGO\notas_contabilidade` os arquivos `.json` correspondentes aos documentos de teste da empresa, no mesmo formato de `exemplos\notas_exemplo.json`. Não copie o arquivo de exemplo.

**5. Solicitar os débitos**

    python CODIGO\api_cbs.py

Digite `s` somente se for realmente solicitar. Cada nova solicitação gasta cota (limite de 4 por dia, por credencial e por API; veja "Cota diária").

**6. Se o processamento demorar**

Pode levar até 240 minutos. O programa consulta a cada 60 s (ou o valor de `CBS_INTERVALO_CONSULTA`) e espera até 250 minutos. Se a API responder HTTP 429, ele aguarda e continua sozinho. Se precisar parar, use Ctrl+C e depois rode o mesmo comando: ele retoma o tíquete salvo, sem nova solicitação. Não apague o `tiquete_cbs.json`. Não defina `CBS_ESPERA_TESTE` neste teste.

**7. Conciliar**

Depois de aparecer `[5/5] Arquivo baixado e salvo com sucesso`:

    python CODIGO\ler_debito.py

O retorno pode vir vazio se não houver documentos de teste processados.

**8. Se der erro**

- Não repita a solicitação automaticamente. Após `ERRO` ou `EXPIRADA`, uma nova execução pede outra solicitação.
- Anote o comando, a mensagem completa (a linha `[ERRO]` ou o Traceback, se aparecer), o horário e a versão do Python.
- Antes de enviar o relato, apague credenciais, tokens, CNPJ e dados de notas.

**Nunca envie ao Git** o `.env`, credenciais ou notas reais.

## Fora do escopo atual

Conciliação de créditos de CBS com notas da contabilidade (só a extração e a leitura existem). Leitura, CSV e Excel de pagamentos e recolhimentos (só o download existe). O banco de dados tem só a estrutura do backup dos JSON, ainda não testada contra um MySQL real.

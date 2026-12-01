# Projeto CBS

Busca os débitos de CBS na API de apuração e compara com as notas da contabilidade. Também extrai os créditos de CBS (a conciliação de créditos ainda não existe).

**Estágio:** testado apenas com o servidor falso incluído no projeto. Ainda não foi testado contra a Receita Federal.

## Requisitos

- Python 3.10 ou superior
- Git
- Nenhuma biblioteca extra para instalar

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
| 1015 | Sem alteração |
| 1020 | Divergente (apurado e saldo devedor) |
| 1030 | Somente contabilidade |

## Créditos (somente extração)

Com o servidor falso ligado, em outro terminal:

    python CODIGO\api_cbs.py creditos

- Sem argumento, ou com `debitos`, o programa busca débitos, como antes. Qualquer outro valor é recusado.
- Os créditos vão para `CODIGO\json_api_creditos` (variável `CBS_PASTA_SAIDA_CREDITOS`), com nomes `creditos_cbs_<data>.json`.
- O tíquete de créditos fica em `tiquete_cbs_creditos.json`, separado do de débitos (`tiquete_cbs.json`). Um nunca é retomado pelo outro.
- Cada nova solicitação de créditos também pede confirmação `[s/N]` e gasta cota.

Pontos ainda não confirmados na documentação:

- O fluxo de situação e download de créditos foi assumido igual ao de débitos.
- O limite de 4 chamadas por credencial e por API foi aplicado a créditos como uma API separada.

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

Campo opcional ausente vale zero. Saldo que não fecha gera um alerta. A fórmula usada é provisória: apurado - extinto - suspenso - inexigivel.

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

Digite `s` somente se for realmente solicitar. Cada nova solicitação gasta cota (limite de 4 por credencial e por API).

**6. Se o processamento demorar**

Pode levar até 240 minutos. O programa para após 30 consultas, com a mensagem `Limite de 30 consultas atingido`. Espere um pouco e rode o mesmo comando: ele retoma o tíquete salvo, sem nova solicitação. Não apague o `tiquete_cbs.json`.

**7. Conciliar**

Depois de aparecer `[4/4] Arquivo JSON baixado`:

    python CODIGO\ler_debito.py

O retorno pode vir vazio se não houver documentos de teste processados.

**8. Se der erro**

- Não repita a solicitação automaticamente. Após `ERRO` ou `EXPIRADA`, uma nova execução pede outra solicitação.
- Anote o comando, a mensagem completa (Traceback), o horário e a versão do Python.
- Antes de enviar o relato, apague credenciais, tokens, CNPJ e dados de notas.

**Nunca envie ao Git** o `.env`, credenciais ou notas reais.

## Fora do escopo atual

Conciliação de créditos de CBS (só a extração existe) e banco de dados.

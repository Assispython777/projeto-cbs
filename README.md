# Projeto CBS

Busca os débitos de CBS na API de apuração e compara com as notas da contabilidade.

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

## Como a conciliação decide

A API é a base. A mesma nota é identificada por chave + data de emissão.

- **Sem alteração:** valores de CBS iguais.
- **Divergente:** algum valor de CBS diferente.
- **Pendente:** falta dado obrigatório ou há valor que não é número.
- **Somente API** ou **somente contabilidade:** a nota existe em um lado só.

Campo opcional ausente vale zero. Saldo que não fecha gera um alerta. A fórmula usada é provisória: apurado - extinto - suspenso - inexigivel.

## Uso com a API real

- Credenciais e endereços vão somente no `.env`. Pegue os endereços na documentação ou no portal oficial.
- Cada nova solicitação gasta cota. Confirme apenas quando for realmente pedir.
- Antes, apague ou separe os arquivos de teste em `CODIGO\json_api` e `CODIGO\notas_contabilidade`, e apague o `tiquete_cbs.json`. O programa junta tudo o que encontra.
- Nunca envie ao Git o `.env`, credenciais ou notas reais.

## Fora do escopo atual

Créditos de CBS e banco de dados.

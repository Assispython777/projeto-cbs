import json
with open("CODIGO/debitos_1.json", encoding="utf-8") as f:
    dados = json.load(f)
    debitos_vistos = {}
    for apuracao in dados["apuracao"]:
        for lista_deb in apuracao["debitos"]:
            identificador = (lista_deb["chave"], lista_deb["emissao"])
            debitos_vistos[identificador] = lista_deb

with open("CODIGO/debitos_2.json", encoding="utf-8") as f:
    dados = json.load(f)
    for apuracao in dados["apuracao"]:
        for lista_deb in apuracao["debitos"]:
            identificador = (lista_deb["chave"], lista_deb["emissao"])
            debitos_vistos[identificador] = lista_deb
print(f"\nDebitos vistos:{len(debitos_vistos)}")
print(f"\nDebitos vistos: {debitos_vistos}")
print(f"\nDados Apuração: {len(dados["apuracao"])}")
print(f"\nDados 'ni': {dados["ni"]}")
import json
arquivo1 = "CODIGO/debitos_1.json"
arquivo2 = "CODIGO/debitos_2.json"
datas = []

with open(arquivo1, encoding="utf-8") as f:
    dados = json.load(f)
    debitos_vistos = {}
    datas_arquivo1 = []
    dadosni_arq1 = dados["ni"]
    for apuracao in dados["apuracao"]:
        if apuracao["pa"]:
            datas_arquivo1.append(apuracao["pa"])
        if apuracao["pa"] not in datas:
            datas.append(apuracao["pa"])
        for lista_deb in apuracao["debitos"]:
            if len(lista_deb["chave"]) != 44:
                print("chave difere")
            identificador = (lista_deb["chave"], lista_deb["emissao"])
            debitos_vistos[identificador] = lista_deb

with open(arquivo2, encoding="utf-8") as f:
    dados = json.load(f)
    datas_arquivo2 = []
    dadosni_arq2 = dados["ni"]
    for apuracao in dados["apuracao"]:
        if apuracao["pa"]:
            datas_arquivo2.append(apuracao["pa"])
        if apuracao["pa"] not in datas:
            datas.append(apuracao["pa"])
        for lista_deb in apuracao["debitos"]:
            if len(lista_deb["chave"]) != 44:
                print("chave difere")
            identificador = (lista_deb["chave"], lista_deb["emissao"])
            debitos_vistos[identificador] = lista_deb
    if dadosni_arq1 != dadosni_arq2:
        print(f"\nNI difere Dados NI ARQUIVO 1:{dadosni_arq1} Dados NI ARQUIVO 2: {dadosni_arq2} ")
    else:
        print(f"\nDados 'ni': {dados["ni"]}")
print(f"\nApurações Lidas: {datas}")
print(f"\nARQUIVO 1: {arquivo1} DATA(S): {datas_arquivo1} Total: {len(datas_arquivo1)}")
print(f"\nARQUIVO 2: {arquivo2} DATA(S): {datas_arquivo2} Total: {len(datas_arquivo2)}")
print(f"\nDados Apuração: {len(datas)}")
print(f"\nDebitos vistos:{len(debitos_vistos)}")
print(f"\nDebitos vistos: {debitos_vistos}")

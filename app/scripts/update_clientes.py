import sys
import os
import json
import shutil
# Add project root to sys.path
sys.path.append(os.path.abspath(os.path.join(os.path.dirname(__file__), '../../')))

from app.api.api_client import GranatumClient
from app.config import config


def main():
    client = GranatumClient()
    print("Baixando clientes da API...")
    clientes = client.get("clientes")

    if not clientes:
        print("Erro ao baixar clientes (ou lista vazia). Arquivo local mantido.")
        return

    # Mantem apenas clientes ativos e no formato usado pelo sistema: {"nome", "id"}
    novos = [
        {"nome": c["nome"], "id": c["id"]}
        for c in clientes
        if c.get("ativo", True) and c.get("cliente", True)
    ]
    novos.sort(key=lambda c: c["nome"].casefold())

    caminho = os.path.join(config.CLIENTES_DIR, "todos_clientes.json")

    # Compara com a lista atual e faz backup antes de sobrescrever
    antigos = []
    if os.path.exists(caminho):
        with open(caminho, "r", encoding="utf-8") as f:
            antigos = json.load(f)
        shutil.copy2(caminho, caminho + ".bak")

    ids_antigos = {c["id"]: c["nome"] for c in antigos}
    ids_novos = {c["id"]: c["nome"] for c in novos}

    adicionados = [ids_novos[i] for i in ids_novos if i not in ids_antigos]
    removidos = [ids_antigos[i] for i in ids_antigos if i not in ids_novos]

    with open(caminho, "w", encoding="utf-8") as f:
        json.dump(novos, f, indent=2, ensure_ascii=False)

    print(f"Salvos {len(novos)} clientes em: {caminho}")
    if adicionados:
        print(f"\n+ {len(adicionados)} adicionado(s):")
        for nome in sorted(adicionados, key=str.casefold):
            print(f"  + {nome}")
    if removidos:
        print(f"\n- {len(removidos)} removido(s) (inativos ou excluidos no Granatum):")
        for nome in sorted(removidos, key=str.casefold):
            print(f"  - {nome}")
    if not adicionados and not removidos:
        print("Nenhuma alteracao na lista.")


if __name__ == "__main__":
    main()

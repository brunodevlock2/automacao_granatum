import sys
import os
# Add project root to sys.path
sys.path.append(os.path.abspath(os.path.join(os.path.dirname(__file__), '../../')))

from app.api.api_client import GranatumClient
from app.config import config
import json
import re
import time
from datetime import datetime


class RateLimiter:
    """
    Controla o ritmo de requisicoes para respeitar os limites da API Granatum.
    Limites: 100 req/min, 200 req/5min.
    Estrategia: 0.8s entre chamadas (~75 req/min).
    """
    def __init__(self, intervalo_segundos=0.5):
        self.intervalo = intervalo_segundos
        self.ultimo_request = 0

    def aguardar(self):
        agora = time.time()
        decorrido = agora - self.ultimo_request
        if decorrido < self.intervalo:
            time.sleep(self.intervalo - decorrido)
        self.ultimo_request = time.time()


class GestorCobrancas:
    def __init__(self):
        self.client = GranatumClient()
        self.rate_limiter = RateLimiter()
        self.backup_dir = getattr(config, "BACKUP_DIR", "backups")
        self._categorias_pai = None  # cache do mapa de categorias pai
        self._emails_clientes = None  # cache {cliente_id: email}

    # =============================================
    #  Wrappers de API com rate limiting
    # =============================================

    def _api_get(self, endpoint, params=None):
        self.rate_limiter.aguardar()
        return self.client.get(endpoint, params)

    def _api_post(self, endpoint, data):
        self.rate_limiter.aguardar()
        return self.client.post(endpoint, data)

    def _api_delete(self, endpoint, params=None):
        self.rate_limiter.aguardar()
        return self.client.delete(endpoint, params)

    # =============================================
    #  Busca de cobrancas
    # =============================================

    def buscar_cobrancas_por_cliente(self, cliente_id, data_inicio, data_fim, conta_id=None):
        """
        Busca todas as cobrancas de um cliente em um periodo.
        Faz paginacao automatica (API retorna 50 por pagina).
        """
        todas_cobrancas = []
        start = 0

        while True:
            params = {
                "cliente_id": cliente_id,
                "data_inicio": data_inicio,
                "data_fim": data_fim,
                "start": start,
            }
            if conta_id:
                params["conta_id"] = conta_id

            pagina = self._api_get("cobrancas", params)

            if not pagina or not isinstance(pagina, list):
                break

            todas_cobrancas.extend(pagina)

            if len(pagina) < 50:
                break
            start += 50

        return todas_cobrancas

    def buscar_cobrancas_todos_clientes(self, clientes_ids, data_inicio, data_fim, conta_id=None, progress_callback=None):
        """Busca cobrancas de multiplos clientes."""
        todas = []
        total = len(clientes_ids)
        for idx, cliente_id in enumerate(clientes_ids, 1):
            msg = f"Buscando cobrancas do cliente {cliente_id} ({idx}/{total})..."
            print(f"  {msg}")
            if progress_callback:
                progress_callback(msg, int((idx / total) * 100))
                
            cobrancas = self.buscar_cobrancas_por_cliente(
                cliente_id, data_inicio, data_fim, conta_id
            )
            print(f"    Encontradas: {len(cobrancas)}")
            todas.extend(cobrancas)

        print(f"Total de cobrancas encontradas: {len(todas)}")
        return todas

    # =============================================
    #  Busca de lancamentos vinculados a cobrancas
    # =============================================

    @staticmethod
    def _parse_lancamento_ids(lancamento_ids_str):
        """
        Converte a string 'lancamento_ids' da API em lista de inteiros.
        Ex: "7835741,7835742" -> [7835741, 7835742]
        """
        if not lancamento_ids_str:
            return []
        return [int(id_str.strip()) for id_str in str(lancamento_ids_str).split(",") if id_str.strip()]

    def buscar_lancamentos_da_cobranca(self, cobranca):
        """
        Para uma cobranca, busca os dados completos de cada lancamento vinculado.
        Lancamentos com 404 (inexistentes) sao ignorados com aviso.
        """
        ids = self._parse_lancamento_ids(cobranca.get("lancamento_ids", ""))
        lancamentos = []

        for lanc_id in ids:
            dados = self._api_get(f"lancamentos/{lanc_id}")
            if dados and isinstance(dados, dict) and dados.get("id"):
                lancamentos.append(dados)
            else:
                print(f"  ⚠ Lancamento {lanc_id} nao encontrado na API (404 ou inexistente). Ignorando e continuando...")

        return lancamentos

    # =============================================
    #  Backup
    # =============================================

    def salvar_backup(self, dados, prefixo="backup_cobranca"):
        """Salva dados em arquivo JSON com timestamp."""
        os.makedirs(self.backup_dir, exist_ok=True)
        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        nome_arquivo = f"{prefixo}_{timestamp}.json"
        caminho = os.path.join(self.backup_dir, nome_arquivo)

        with open(caminho, "w", encoding="utf-8") as f:
            json.dump(dados, f, indent=4, ensure_ascii=False)

        print(f"Backup salvo: {caminho}")
        return caminho

    # =============================================
    #  Transformacao de dados
    # =============================================

    @staticmethod
    def _is_taxa_automatica_boleto(lancamento):
        """
        Identifica lancamentos de taxa automatica gerados pelo Granatum ao criar
        cobranca do tipo boleto ('Taxa - Granatum Pagamentos').
        Esses lancamentos NAO devem ser incluidos na recriacao pois o sistema
        os gera automaticamente.
        """
        return lancamento.get("descricao", "").strip() == "Taxa - Granatum Pagamentos"

    @staticmethod
    def _lancamento_para_item(lancamento):
        """
        Converte um lancamento completo para o formato de 'item' do POST cobranca.
        Campos: descricao, categoria_id, valor (positivo), centro_custo_lucro_id (opcional).
        """
        item = {
            "descricao": lancamento["descricao"],
            "categoria_id": lancamento["categoria_id"],
            "valor": abs(float(lancamento["valor"])),
        }

        ccl_id = lancamento.get("centro_custo_lucro_id")
        if ccl_id and int(ccl_id) != 0:
            item["centro_custo_lucro_id"] = ccl_id

        return item

    @staticmethod
    def _vencimento_padrao(data_vencimento_original):
        """Mesmo mes/ano da cobranca original, sempre no dia config.DIA_VENCIMENTO_PADRAO."""
        ano, mes = str(data_vencimento_original)[:7].split("-")
        return f"{ano}-{mes}-{config.DIA_VENCIMENTO_PADRAO:02d}"

    def _email_cliente(self, cliente_id):
        """E-mail do cadastro do cliente (cache de GET /clientes)."""
        if self._emails_clientes is None:
            clientes = self._api_get("clientes") or []
            self._emails_clientes = {c["id"]: self._normalizar_emails(c.get("email"))
                                     for c in clientes}
        return self._emails_clientes.get(cliente_id, "")

    @staticmethod
    def _normalizar_emails(texto):
        """
        A API so aceita varios e-mails separados por virgula SEM espaco
        ('a@x.com,b@y.com'). Normaliza e descarta enderecos invalidos.
        """
        partes = [p.strip() for p in re.split(r"[,;\s]+", texto or "") if p.strip()]
        validos = [p for p in partes if re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", p)]
        return ",".join(validos)

    def _montar_payload_cobranca(self, cobranca_original, itens_lista):
        """
        Monta o payload para POST /cobrancas com base na cobranca original
        e uma lista de itens. Aplica a regra fixa do config: vencimento no
        dia DIA_VENCIMENTO_PADRAO, emissao DIAS_PARA_EMISSAO_PADRAO dias antes
        e envio automatico por e-mail (campo 'email' = e-mail do cadastro).
        """
        payload = self._payload_base(cobranca_original, itens_lista)
        if getattr(config, "ENVIAR_EMAIL_AUTOMATICO", True):
            email = (self._email_cliente(cobranca_original["cliente_id"])
                     or self._normalizar_emails(cobranca_original.get("email")))
            if email:
                payload["email"] = email
            else:
                print(f"    ⚠ Cliente {cobranca_original['cliente_id']} sem e-mail no cadastro: "
                      f"boleto NAO sera enviado automaticamente.")
        return payload

    def _payload_base(self, cobranca_original, itens_lista):
        return {
            "conta_id": cobranca_original["conta_id"],
            "cliente_id": cobranca_original["cliente_id"],
            "data_vencimento": self._vencimento_padrao(cobranca_original["data_vencimento"]),
            "tipo_cobranca": config.TIPO_COBRANCA_PADRAO,
            "pagamento_automatico": True,
            "cobrar_juros": False,
            "itens": itens_lista,
            # tipo_emissao 2 = agendar/emitir de acordo com dias_para_emissao
            "tipo_emissao": 2,
            "dias_para_emissao": config.DIAS_PARA_EMISSAO_PADRAO,
        }

    @staticmethod
    def _lancamento_corresponde_filtro(lancamento, filtro):
        """
        Verifica se um lancamento corresponde aos criterios do filtro (AND logico).
        Criterios possiveis: descricao_contem, categoria_id, valor.
        """
        if not filtro:
            return False

        corresponde = True

        if "descricao_contem" in filtro:
            if filtro["descricao_contem"].lower() not in lancamento.get("descricao", "").lower():
                corresponde = False

        if "categoria_id" in filtro:
            if lancamento.get("categoria_id") != filtro["categoria_id"]:
                corresponde = False

        if "valor" in filtro:
            if abs(float(lancamento.get("valor", 0))) != abs(float(filtro["valor"])):
                corresponde = False

        return corresponde

    # =============================================
    #  Validacao de categorias pai/filha
    # =============================================

    def _carregar_mapa_categorias_pai(self):
        """
        Carrega categorias.json e retorna dict das categorias PAI:
        { cat_id: {"descricao": str, "filhas": [{"id": int, "descricao": str}, ...]} }
        Apenas categorias com filhos aparecem neste mapa.
        """
        if self._categorias_pai is not None:
            return self._categorias_pai

        # Prefere a API (fonte da verdade); o categorias.json local pode estar desatualizado
        dados = self._api_get("categorias")
        if not dados:
            caminho = os.path.join(os.path.dirname(os.path.abspath(__file__)), "../../data/categorias.json")
            try:
                with open(caminho, "r", encoding="utf-8") as f:
                    dados = json.load(f)
                print("  AVISO: usando categorias.json local (API indisponivel).")
            except FileNotFoundError:
                print("  AVISO: categorias nao disponiveis. Validacao de categorias desativada.")
                self._categorias_pai = {}
                return self._categorias_pai

        mapa = {}

        def percorrer(cats):
            for cat in cats:
                filhas = cat.get("categorias_filhas") or []
                if filhas:
                    mapa[cat["id"]] = {
                        "descricao": cat["descricao"],
                        "filhas": [{"id": f["id"], "descricao": f["descricao"]} for f in filhas],
                    }
                    percorrer(filhas)

        percorrer(dados)
        self._categorias_pai = mapa
        return mapa

    def _itens_com_categoria_pai(self, itens_lista):
        """Retorna os itens cuja categoria tem filhas (a API recusa lancamentos nelas)."""
        mapa_pai = self._carregar_mapa_categorias_pai()
        return [i for i in itens_lista if int(i.get("categoria_id", 0)) in mapa_pai]

    def _validar_categoria_novo_item(self, novo_item, auto_confirm=False):
        """
        Garante que o item novo nao usa categoria pai, ANTES de qualquer alteracao.
        Modo interativo: permite escolher uma subcategoria. Retorna True se OK.
        """
        mapa_pai = self._carregar_mapa_categorias_pai()
        cat_id = int(novo_item.get("categoria_id", 0))
        if cat_id not in mapa_pai:
            return True

        info = mapa_pai[cat_id]
        print(f"\n  ERRO: a categoria '{info['descricao']}' (ID {cat_id}) tem subcategorias "
              f"e a API nao aceita lancamentos nela.")
        print("  Subcategorias disponiveis:")
        for f in info["filhas"]:
            print(f"    {f['id']} - {f['descricao']}")

        if auto_confirm:
            print("  Operacao cancelada. Nenhuma cobranca foi alterada.")
            return False

        while True:
            escolha = input("  ID da subcategoria (Enter = cancelar): ").strip()
            if not escolha:
                print("  Operacao cancelada. Nenhuma cobranca foi alterada.")
                return False
            if escolha.isdigit() and int(escolha) not in mapa_pai:
                novo_item["categoria_id"] = int(escolha)
                print(f"  Categoria alterada para {escolha}.")
                return True
            print("  ID invalido (ou tambem e categoria pai). Tente novamente.")

    def _restaurar_cobranca(self, cobranca_original, lancamentos_originais):
        """
        Recria a cobranca com os itens originais (rollback apos delete bem-sucedido
        e recriacao com falha). Retorna o dict da nova cobranca ou None.
        """
        itens = [self._lancamento_para_item(l) for l in lancamentos_originais
                 if not self._is_taxa_automatica_boleto(l)]
        if not itens:
            return None
        print(f"  ↩ Restaurando cobranca original (cliente {cobranca_original['cliente_id']})...")
        payload = self._montar_payload_cobranca(cobranca_original, itens)
        # 2a tentativa sem e-mail: um e-mail recusado nao pode deixar o cliente sem cobranca
        tentativas = [payload]
        if "email" in payload:
            tentativas.append({k: v for k, v in payload.items() if k != "email"})
        for i, tentativa in enumerate(tentativas):
            resultado = self._api_post("cobrancas", tentativa)
            if resultado and isinstance(resultado, dict) and resultado.get("id"):
                aviso = " (SEM envio automatico de e-mail)" if i > 0 else ""
                print(f"    Restaurada: ID {resultado['id']}, valor R${resultado.get('valor', '?')}{aviso}")
                return resultado
        print(f"    !!! FALHA AO RESTAURAR. Recrie manualmente a partir do backup "
              f"(cobranca original {cobranca_original['id']}).")
        return None

    # =============================================
    #  Acoes na API (delete / create cobranca)
    # =============================================

    def deletar_cobranca(self, cobranca_id, excluir_lancamentos=True):
        """Cancela uma cobranca. Com excluir_lancamentos=True, apaga lancamentos tambem."""
        params = {
            "excluir_lancamentos": str(excluir_lancamentos).lower(),
            "enviar_email_aviso": "false",
        }
        resultado = self._api_delete(f"cobrancas/{cobranca_id}", params)

        if resultado and resultado is not False:
            print(f"    Cobranca {cobranca_id} cancelada com sucesso.")
            return True
        else:
            print(f"    FALHA ao cancelar cobranca {cobranca_id}!")
            return False

    def criar_cobranca(self, payload):
        """Cria uma nova cobranca via POST. Retorna dict ou None."""
        resultado = self._api_post("cobrancas", payload)

        if resultado and isinstance(resultado, dict):
            if resultado.get("id"):
                print(f"    Nova cobranca criada: ID {resultado['id']}, valor R${resultado.get('valor', '?')}")
                return resultado
            elif "errors" in resultado:
                # Retorna o erro para tratamento
                return resultado
        
        print(f"    FALHA ao criar cobranca!")
        return None

    # =============================================
    #  Busca e exclusao de lancamentos avulsos
    # =============================================

    def buscar_lancamentos(self, conta_id, data_inicio, data_fim,
                           busca=None, categoria_id=None, pessoa_id=None):
        """
        Busca lancamentos via GET /lancamentos com paginacao.
        Parametro 'busca' faz busca aproximada na descricao, valor, obs e pessoa.
        Parametro 'categoria_id' filtra por categoria exata na API.
        Parametro 'pessoa_id' filtra por cliente/fornecedor.
        """
        todos = []
        start = 0

        while True:
            params = {
                "conta_id": conta_id,
                "data_inicio": data_inicio,
                "data_fim": data_fim,
                "start": start,
                "limit": 500,
                "tipo_view": "detail",
            }
            if busca:
                params["busca"] = busca
            if categoria_id:
                params["categoria_id"] = categoria_id
            if pessoa_id:
                params["pessoa_id"] = pessoa_id

            pagina = self._api_get("lancamentos", params)

            if not pagina or not isinstance(pagina, list):
                break

            todos.extend(pagina)

            if len(pagina) < 500:
                break
            start += 500

        return todos

    def deletar_lancamento(self, lancamento_id):
        """Deleta um lancamento via DELETE /lancamentos/:id."""
        resultado = self._api_delete(f"lancamentos/{lancamento_id}")

        if resultado and resultado is not False:
            return True
        else:
            print(f"    FALHA ao deletar lancamento {lancamento_id}!")
            return False

    def deletar_lancamentos_por_descricao(self, conta_id, data_inicio, data_fim, descricao_contem):
        """
        Busca lancamentos por periodo e filtra por descricao (contem).
        Mostra preview, pede confirmacao, e deleta os que correspondem.
        """
        resumo = {"encontrados": 0, "deletados": 0, "falhas": 0}

        # === PASSO 1: Buscar lancamentos ===
        print("\n=== PASSO 1: Buscando lancamentos ===")
        lancamentos = self.buscar_lancamentos(conta_id, data_inicio, data_fim, busca=descricao_contem)
        print(f"  API retornou: {len(lancamentos)} lancamento(s)")

        # Filtro local por descricao (mais preciso que o 'busca' da API)
        filtrados = [
            l for l in lancamentos
            if descricao_contem.lower() in l.get("descricao", "").lower()
        ]
        resumo["encontrados"] = len(filtrados)

        if not filtrados:
            print("  Nenhum lancamento corresponde ao filtro. Nada a fazer.")
            return resumo

        # === PASSO 2: Preview ===
        print(f"\n=== PASSO 2: {len(filtrados)} lancamento(s) encontrado(s) ===")
        print(f"  {'ID':<12} {'Descricao':<40} {'Valor':>10} {'Vencimento':<12}")
        print(f"  {'-'*76}")
        for l in filtrados:
            print(f"  {l['id']:<12} {l.get('descricao','')[:40]:<40} "
                  f"R${l.get('valor','0'):>8} {l.get('data_vencimento','')}")

        # === PASSO 3: Backup ===
        print("\n=== PASSO 3: Salvando backup ===")
        self.salvar_backup(filtrados, "backup_antes_deletar_lancamentos")

        # === Confirmacao ===
        confirmacao = input(f"\nDeletar {len(filtrados)} lancamento(s)? Digite 'SIM': ")
        if confirmacao != "SIM":
            print("Cancelado.")
            return resumo

        # === PASSO 4: Deletar ===
        print("\n=== PASSO 4: Deletando lancamentos ===")
        for l in filtrados:
            lid = l["id"]
            desc = l.get("descricao", "")[:50]
            if self.deletar_lancamento(lid):
                resumo["deletados"] += 1
                print(f"  ✓ {lid} - {desc}")
            else:
                resumo["falhas"] += 1
                print(f"  ✗ {lid} - {desc}")

        # === Resumo ===
        print(f"\n=== RESULTADO FINAL ===")
        print(f"  Encontrados: {resumo['encontrados']}")
        print(f"  Deletados: {resumo['deletados']}")
        print(f"  Falhas: {resumo['falhas']}")

        self.salvar_backup(resumo, "log_resultado_deletar_lancamentos")
        return resumo

    # =============================================
    #  FLUXO PRINCIPAL: ADICIONAR lancamento
    # =============================================

    @staticmethod
    def _ajustar_valor_casal(novo_item, cliente_id, mapa_clientes):
        """
        Se o nome do cliente contem 'casal' (case-insensitive),
        retorna copia do item com valor dobrado. Senao retorna como esta.
        """
        nome = mapa_clientes.get(cliente_id, "")
        if "casal" in nome.lower():
            item_casal = dict(novo_item)
            item_casal["valor"] = round(novo_item["valor"] * 2, 2)
            return item_casal, True
        return dict(novo_item), False

    def adicionar_lancamento_a_cobrancas(self, clientes_ids, data_inicio, data_fim,
                                          novo_item, conta_id=None, mapa_clientes=None,
                                          auto_confirm=False,
                                          dobrar_casal=True):
        """
        Adiciona um lancamento a cobrancas existentes.
        dobrar_casal=False lanca o valor exato mesmo para clientes 'Casal'.

        Passos:
        1. Busca cobrancas de todos os clientes no periodo
        2. Busca lancamentos completos de cada cobranca
        3. Salva backup JSON
        4. Validacao de categorias
        5. Deleta cada cobranca (excluir_lancamentos=true)
        6. Recria com itens originais + novo item (valor x2 para Casal)
        """
        if mapa_clientes is None:
            mapa_clientes = {}

        resumo = {
            "processadas": 0, "sucesso": 0, "falhas": 0,
            "restauradas": 0,
            "clientes_impactados": set(),
            "total_lancamentos": 0,
            "detalhes": [],
        }

        # === PASSO 0: Validar categoria do novo item (antes de qualquer alteracao) ===
        print("\n=== PASSO 0: Validando categoria do novo item ===")
        if not self._validar_categoria_novo_item(novo_item, auto_confirm):
            resumo["cancelado"] = "categoria_pai"
            return resumo
        print("  Categoria OK.")

        # === PASSO 1: Buscar cobrancas ===
        print("\n=== PASSO 1: Buscando cobrancas ===")
        cobrancas = self.buscar_cobrancas_todos_clientes(
            clientes_ids, data_inicio, data_fim, conta_id
        )

        if not cobrancas:
            print("Nenhuma cobranca encontrada. Nada a fazer.")
            return resumo

        # === PASSO 2: Buscar lancamentos de cada cobranca ===
        print("\n=== PASSO 2: Buscando lancamentos de cada cobranca ===")
        cobrancas_completas = []

        for cob in cobrancas:
            print(f"  Cobranca ID {cob['id']} (cliente {cob['cliente_id']})...")
            lancamentos = self.buscar_lancamentos_da_cobranca(cob)
            cobrancas_completas.append({
                "cobranca": cob,
                "lancamentos": lancamentos,
            })
            print(f"    {len(lancamentos)} lancamentos encontrados.")

        # === PASSO 3: Backup ===
        print("\n=== PASSO 3: Salvando backup ===")
        self.salvar_backup(cobrancas_completas, "backup_antes_adicionar")

        # === CONFIRMACAO ===
        print(f"\nResumo: {len(cobrancas)} cobrancas serao deletadas e recriadas.")
        print(f"Novo item a adicionar: {novo_item.get('descricao')} - R${novo_item.get('valor')}")
        for reg in cobrancas_completas:
            cob = reg["cobranca"]
            qtd = len(reg["lancamentos"])
            print(f"  -> Cobranca {cob['id']} | Cliente {cob['cliente_id']} | "
                  f"R${cob['valor']} | {qtd} lancamento(s)")

        if auto_confirm:
            confirmacao = "SIM"
        else:
            confirmacao = input("\nDigite 'SIM' para prosseguir: ")
            
        if confirmacao != "SIM":
            print("Operacao cancelada pelo usuario.")
            return resumo

        # === PASSO 4: Ajustar valor Casal + Validar categorias ANTES de deletar ===
        print("\n=== PASSO 4: Preparando itens e validando categorias ===")
        itens_por_cobranca = []
        for registro in cobrancas_completas:
            cob = registro["cobranca"]
            lancs = registro["lancamentos"]
            cliente_id = cob["cliente_id"]

            # Filtrar taxa automatica de boleto (gerada pelo sistema)
            lancs_filtrados = [l for l in lancs if not self._is_taxa_automatica_boleto(l)]
            taxa_removidas = len(lancs) - len(lancs_filtrados)
            if taxa_removidas:
                print(f"  Cobranca {cob['id']}: {taxa_removidas} taxa(s) de boleto filtrada(s) "
                      f"(auto-gerada pelo sistema)")

            itens_originais = [self._lancamento_para_item(l) for l in lancs_filtrados]

            # Ajustar valor para Casal
            if dobrar_casal:
                item_ajustado, eh_casal = self._ajustar_valor_casal(
                    novo_item, cliente_id, mapa_clientes
                )
            else:
                item_ajustado, eh_casal = dict(novo_item), False
            if eh_casal:
                nome_cli = mapa_clientes.get(cliente_id, str(cliente_id))
                print(f"  Cliente {nome_cli}: valor x2 -> R${item_ajustado['valor']}")

            itens_finais = itens_originais + [item_ajustado]

            # Item original em categoria pai: a API recusaria a recriacao.
            # Nao mexe nesta cobranca (sera pulada no passo 5).
            invalidos = self._itens_com_categoria_pai(itens_originais)
            if invalidos:
                nome_cli = mapa_clientes.get(cliente_id, str(cliente_id))
                print(f"  ⚠ Cobranca {cob['id']} ({nome_cli}) tem item(ns) em categoria pai "
                      f"{[i['descricao'] for i in invalidos]} - sera PULADA.")
                itens_por_cobranca.append(None)
                continue

            itens_por_cobranca.append(itens_finais)

        print("  Categorias verificadas.")

        # === PASSO 5: Deletar e Recriar cobrancas ===
        print("\n=== PASSO 5: Deletar e Recriar cobrancas ===")
        resumo["ignoradas"] = 0

        for i, registro in enumerate(cobrancas_completas):
            cob = registro["cobranca"]
            lancamentos_originais = registro["lancamentos"]
            itens_finais = itens_por_cobranca[i]
            
            cob_id = cob["id"]
            cliente_id = cob["cliente_id"]

            if itens_finais is None:
                resumo["falhas"] += 1
                resumo["detalhes"].append({
                    "cobranca_id_original": cob_id,
                    "cliente_id": cliente_id,
                    "cliente_nome": mapa_clientes.get(cliente_id, str(cliente_id)),
                    "status": "PULADA_CATEGORIA_PAI",
                    "motivo": "Item original em categoria pai; cobranca nao alterada",
                })
                continue

            # --- VERIFICACAO DE DUPLICIDADE (Seguranca) ---
            descricao_alvo = novo_item.get("descricao", "").strip()
            item_duplicado = False
            for l in lancamentos_originais:
                if l.get("descricao", "").strip() == descricao_alvo:
                    item_duplicado = True
                    break
            
            if item_duplicado:
                print(f"\n--- Processando cobranca {cob_id} (cliente {cliente_id}) ---")
                print(f"  ⚠ AVISO: Item '{descricao_alvo}' ja existe nesta cobranca. Pulando.")
                resumo["ignoradas"] += 1
                resumo["detalhes"].append({
                    "cobranca_id_original": cob_id,
                    "cliente_id": cliente_id,
                    "cliente_nome": mapa_clientes.get(cliente_id, str(cliente_id)),
                    "status": "SKIPPED_DUPLICATE",
                    "motivo": f"Item '{descricao_alvo}' ja existe"
                })
                continue
            # -----------------------------------------------

            resumo["processadas"] += 1

            print(f"\n--- Processando cobranca {cob_id} (cliente {cliente_id}) ---")

            # Deletar a cobranca original
            print(f"  Deletando cobranca {cob_id}...")
            if not self.deletar_cobranca(cob_id, excluir_lancamentos=True):
                print(f"  FALHA na exclusao! Pulando recriacao para seguranca.")
                resumo["falhas"] += 1
                resumo["detalhes"].append({
                    "cobranca_id_original": cob_id,
                    "cliente_id": cliente_id,
                    "status": "FALHA_DELETE",
                })
                continue

            # Recriar com todos os itens (ja validados)
            print(f"  Recriando com {len(itens_finais)} itens...")

            criada = False
            while True:
                payload = self._montar_payload_cobranca(cob, itens_finais)
                nova_cob = self.criar_cobranca(payload)

                if nova_cob and nova_cob.get("id"):
                    # SUCESSO
                    criada = True
                    resumo["sucesso"] += 1
                    resumo["clientes_impactados"].add(cliente_id)
                    resumo["total_lancamentos"] += len(itens_finais)
                    resumo["detalhes"].append({
                        "cobranca_id_original": cob_id,
                        "cobranca_id_novo": nova_cob["id"],
                        "cliente_id": cliente_id,
                        "cliente_nome": mapa_clientes.get(cliente_id, str(cliente_id)),
                        "status": "OK",
                        "itens_count": len(itens_finais),
                        "valor_novo": str(nova_cob.get("valor", "?")),
                    })
                    break # Sai do loop de retry e vai para proxima cobranca

                elif nova_cob and "errors" in nova_cob:
                    # ERRO DE VALIDACAO (422)
                    errors = nova_cob.get("errors", {})
                    itens_err = errors.get("itens", [])
                    if not itens_err:
                        # Erro nao e nos itens ou formato inesperado
                        print(f"    ERRO DESCONHECIDO na validacao: {errors}")
                        resumo["falhas"] += 1
                        resumo["detalhes"].append({
                            "cobranca_id_original": cob_id,
                            "cliente_id": cliente_id,
                            "status": "FALHA_CREATE_422_GENERICO",
                        })
                        break
                    
                    print(f"\n    ⚠ ERRO DE VALIDACAO DETECTADO PELA API!")
                    print(f"    A API rejeitou alguns itens (provavelmente Categoria Pai).")

                    correcoes_feitas = False
                    desistiu = False
                    
                    for idx, err in enumerate(itens_err):
                        if err is None:
                            continue # Item valido
                            
                        # Identificar o item problematico
                        if idx < len(itens_finais):
                            item_problematico = itens_finais[idx]
                            desc = item_problematico.get("descricao", "?")
                            valor = item_problematico.get("valor", "?")
                            cat_id_atual = item_problematico.get("categoria_id", "?")
                            
                            print(f"\n    >> ITEM PROBLEMATICO (Indice {idx+1}):")
                            print(f"       Descricao: {desc}")
                            print(f"       Valor: R${valor}")
                            print(f"       Categoria ID Atual: {cat_id_atual}")
                            print(f"       Erro: {err}")

                            # Nao troca categoria automaticamente (escolheria a subcategoria errada).
                            # Em modo automatico, desiste e a cobranca original e restaurada abaixo.
                            print("       Opcoes:")
                            print("       1 - Informar novo ID de Categoria (valido e folha)")
                            print("       2 - Remover este item da cobranca")
                            print("       0 - Desistir desta cobranca (vai constar como FALHA)")
                            
                            if auto_confirm:
                                print("       [Modo Web] Cancelando automaticamente...")
                                opcao = "0"
                            else:
                                opcao = input("       Escolha: ").strip()
                            
                            if opcao == "1":
                                novo_cat_id = input("       Digite o novo ID da Categoria: ").strip()
                                if novo_cat_id and novo_cat_id.isdigit():
                                    item_problematico["categoria_id"] = int(novo_cat_id)
                                    print(f"       ✅ Categoria alterada para {novo_cat_id}")
                                    correcoes_feitas = True
                                else:
                                    print("       ID invalido. Item mantido (vai falhar de novo).")
                            
                            elif opcao == "2":
                                del itens_finais[idx]
                                print("       🗑 Item removido da lista.")
                                correcoes_feitas = True
                                # Como alteramos o tamanho da lista, os indices mudam.
                                # O jeito certo seria reiniciar o loop de validacao ou ajustar indices.
                                # Mas aqui, o break abaixo reinicia o 'post', que recebera novo erro ou sucesso.
                                # Porem, se removermos, o array de erro da API nao bate mais com indices.
                                # Como estamos iterando sobre o array de ERRO da resposta anterior, 
                                # e possivel que remover o item bagunce a correcao dos PROXIMOS itens deste mesmo loop?
                                # Sim. Entao vamos parar de iterar erros e tentar reenviar IMEDIATAMENTE.
                                break 
                            
                            elif opcao == "0":
                                print("       Desistindo desta cobranca.")
                                resumo["falhas"] += 1
                                resumo["detalhes"].append({
                                    "cobranca_id_original": cob_id,
                                    "cliente_id": cliente_id,
                                    "cliente_nome": mapa_clientes.get(cliente_id, str(cliente_id)),
                                    "status": "ABORTADO_PELO_USUARIO",
                                })
                                desistiu = True
                                break

                    if correcoes_feitas and not desistiu:
                        print("\n    Tentando criar novamente com as correcoes...")
                        continue # Volta ao inicio do while True
                    if not desistiu:
                        resumo["falhas"] += 1
                        resumo["detalhes"].append({
                            "cobranca_id_original": cob_id,
                            "cliente_id": cliente_id,
                            "cliente_nome": mapa_clientes.get(cliente_id, str(cliente_id)),
                            "status": "FALHA_CREATE_422",
                        })
                    break # Sai do while True, conta como falha

                else:
                    # ERRO GENERICO (None)
                    resumo["falhas"] += 1
                    resumo["detalhes"].append({
                        "cobranca_id_original": cob_id,
                        "cliente_id": cliente_id,
                        "cliente_nome": mapa_clientes.get(cliente_id, str(cliente_id)),
                        "status": "FALHA_CREATE_NET_ERROR",
                    })
                    break

            # === ROLLBACK: cobranca foi apagada mas nao recriada ===
            if not criada:
                restaurada = self._restaurar_cobranca(cob, lancamentos_originais)
                ultimo = resumo["detalhes"][-1]
                if restaurada:
                    resumo["restauradas"] += 1
                    ultimo["restaurada_id"] = restaurada["id"]
                else:
                    ultimo["restauracao"] = "FALHOU - recriar manualmente pelo backup"

        # === Resumo final ===
        data_execucao = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        clientes_set = resumo["clientes_impactados"]

        print(f"\n{'=' * 55}")
        print(f"  RESUMO DA EXECUCAO")
        print(f"{'=' * 55}")
        print(f"  Data/Hora:            {data_execucao}")
        print(f"  Cobrancas recriadas:  {resumo['sucesso']}")
        print(f"  Cobrancas com falha:  {resumo['falhas']}")
        if resumo["restauradas"]:
            print(f"    (restauradas ao original: {resumo['restauradas']})")
        print(f"  Cobrancas ignoradas:  {resumo.get('ignoradas', 0)} (Duplicadas)")
        print(f"  Lancamentos totais:   {resumo['total_lancamentos']}")
        print(f"  Clientes impactados:  {len(clientes_set)}")
        print(f"  Item adicionado:      {novo_item.get('descricao')}")
        print(f"  Valor por pessoa:     R${novo_item.get('valor')}")
        print(f"{'=' * 55}")

        # Backup completo do resultado
        backup_completo = {
            "data_execucao": data_execucao,
            "operacao": "ADICIONAR_LANCAMENTO",
            "item_adicionado": novo_item,
            "periodo": {"data_inicio": data_inicio, "data_fim": data_fim},
            "cobrancas_recriadas": resumo["sucesso"],
            "cobrancas_com_falha": resumo["falhas"],
            "total_lancamentos": resumo["total_lancamentos"],
            "clientes_impactados": len(clientes_set),
            "lista_clientes": list(clientes_set),
            "detalhes": resumo["detalhes"],
        }
        self.salvar_backup(backup_completo, "log_resultado_adicionar")
        return resumo

    # =============================================
    #  FLUXO: REAGENDAR emissao (regra fixa do config)
    # =============================================

    def reagendar_emissao_cobrancas(self, clientes_ids, data_inicio, data_fim, conta_id=None,
                                    mapa_clientes=None, auto_confirm=False):
        """
        A API nao permite alterar cobranca existente (sem PUT/PATCH). Para mudar
        a antecedencia de emissao, cancela e recria cada cobranca 'Agendado' com
        os mesmos itens, aplicando a regra fixa de vencimento/emissao do config.
        Rollback automatico em falha.

        Seguranca: so recria se a soma dos itens lidos bater com o valor da
        cobranca (garante que nenhum lancamento ficou de fora).
        """
        mapa_clientes = mapa_clientes or {}
        dias_para_emissao = config.DIAS_PARA_EMISSAO_PADRAO
        resumo = {"sucesso": 0, "falhas": 0, "puladas": 0, "restauradas": 0, "detalhes": []}

        def nome(cid):
            return mapa_clientes.get(cid, str(cid))

        print("\n=== PASSO 1: Buscando cobrancas ===")
        cobrancas = self.buscar_cobrancas_todos_clientes(clientes_ids, data_inicio, data_fim, conta_id)
        if not cobrancas:
            print("Nenhuma cobranca encontrada.")
            return resumo

        print("\n=== PASSO 2: Lendo lancamentos e conferindo valores ===")
        registros = []
        for cob in cobrancas:
            motivo = None
            lancs = []
            if cob.get("status_descricao") != "Agendado":
                motivo = f"Status '{cob.get('status_descricao')}' (so 'Agendado' e reagendada)"
            else:
                lancs = self.buscar_lancamentos_da_cobranca(cob)
                itens = [self._lancamento_para_item(l) for l in lancs
                         if not self._is_taxa_automatica_boleto(l)]
                soma = round(sum(i["valor"] for i in itens), 2)
                if not itens or abs(soma - float(cob["valor"])) > 0.009:
                    motivo = f"Soma dos itens R${soma} difere do valor R${cob['valor']}"
                elif self._itens_com_categoria_pai(itens):
                    motivo = "Item em categoria pai; API recusaria a recriacao"
            if motivo:
                print(f"  ⚠ {nome(cob['cliente_id'])}: PULADA - {motivo}")
            registros.append({"cobranca": cob, "lancamentos": lancs, "pular": motivo})

        print("\n=== PASSO 3: Salvando backup ===")
        self.salvar_backup(registros, "backup_antes_reagendar")

        a_processar = [r for r in registros if not r["pular"]]
        print(f"\nResumo: {len(a_processar)} cobranca(s) serao recriadas com emissao "
              f"{dias_para_emissao} dias antes do vencimento; {len(registros) - len(a_processar)} pulada(s).")
        confirmacao = "SIM" if auto_confirm else input("Digite 'SIM' para prosseguir: ")
        if confirmacao != "SIM":
            print("Operacao cancelada.")
            return resumo

        print("\n=== PASSO 4: Cancelar e recriar ===")
        for reg in registros:
            cob = reg["cobranca"]
            cid = cob["cliente_id"]
            det = {"cobranca_id_original": cob["id"], "cliente_id": cid, "cliente_nome": nome(cid)}

            if reg["pular"]:
                resumo["puladas"] += 1
                resumo["detalhes"].append({**det, "status": "PULADA", "motivo": reg["pular"]})
                continue

            itens = [self._lancamento_para_item(l) for l in reg["lancamentos"]
                     if not self._is_taxa_automatica_boleto(l)]

            print(f"\n--- {nome(cid)} (cobranca {cob['id']}, R${cob['valor']}) ---")
            if not self.deletar_cobranca(cob["id"], excluir_lancamentos=True):
                resumo["falhas"] += 1
                resumo["detalhes"].append({**det, "status": "FALHA_DELETE"})
                continue

            nova = self.criar_cobranca(self._montar_payload_cobranca(cob, itens))
            if nova and nova.get("id"):
                resumo["sucesso"] += 1
                resumo["detalhes"].append({**det, "status": "OK", "cobranca_id_novo": nova["id"],
                                           "valor_novo": str(nova.get("valor"))})
                if str(nova.get("valor")) != str(cob["valor"]):
                    print(f"    ⚠ Valor mudou: R${cob['valor']} -> R${nova.get('valor')}")
                continue

            resumo["falhas"] += 1
            restaurada = self._restaurar_cobranca(cob, reg["lancamentos"])
            if restaurada:
                resumo["restauradas"] += 1
                det["restaurada_id"] = restaurada["id"]
            else:
                det["restauracao"] = "FALHOU - recriar manualmente pelo backup"
            resumo["detalhes"].append({**det, "status": "FALHA_CREATE"})

        data_execucao = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        print(f"\n{'=' * 55}")
        print(f"  RESUMO - REAGENDAR EMISSAO ({dias_para_emissao} dias antes)")
        print(f"{'=' * 55}")
        print(f"  Recriadas:   {resumo['sucesso']}")
        print(f"  Falhas:      {resumo['falhas']} (restauradas ao original: {resumo['restauradas']})")
        print(f"  Puladas:     {resumo['puladas']}")
        print(f"{'=' * 55}")
        self.salvar_backup({"data_execucao": data_execucao, "operacao": "REAGENDAR_EMISSAO",
                            "dias_para_emissao": dias_para_emissao,
                            "periodo": {"data_inicio": data_inicio, "data_fim": data_fim},
                            **resumo}, "log_resultado_reagendar")
        return resumo

    # =============================================
    #  FLUXO PRINCIPAL: REMOVER lancamento
    # =============================================

    def remover_lancamento_de_cobrancas(self, clientes_ids, data_inicio, data_fim,
                                         filtro_remocao, conta_id=None,
                                         mapa_clientes=None, auto_confirm=False):
        """
        Remove lancamento(s) de cobrancas existentes (versao otimizada).

        Executa todo o fluxo com output minimo (contadores) e exibe
        um relatorio completo apenas no final.

        filtro_remocao: dict com criterios (AND logico):
            descricao_contem: str
            categoria_id: int
            valor: float
        mapa_clientes: dict {cliente_id: nome} para o relatorio.
        """
        if mapa_clientes is None:
            mapa_clientes = {}

        resumo = {
            "processadas": 0, "sucesso": 0, "falhas": 0,
            "sem_recriacao": 0,
            "total_cobrancas": 0, "total_lancamentos": 0,
            "total_removidos": 0, "taxas_filtradas": 0,
            "detalhes": [], "erros_busca_lanc": [],
        }

        # Ativar modo silencioso na API
        self.client.silent = True

        try:
            # === PASSO 1: Buscar cobrancas ===
            print("\n[1/5] Buscando cobrancas...")
            todas_cobrancas = []
            total_clientes = len(clientes_ids)

            for i, cliente_id in enumerate(clientes_ids, 1):
                print(f"\r  Clientes: {i}/{total_clientes}", end="", flush=True)
                cobrancas = self.buscar_cobrancas_por_cliente(
                    cliente_id, data_inicio, data_fim, conta_id
                )
                todas_cobrancas.extend(cobrancas)
            print(f"\r  Clientes: {total_clientes}/{total_clientes} - "
                  f"{len(todas_cobrancas)} cobranca(s) encontrada(s)")

            resumo["total_cobrancas"] = len(todas_cobrancas)

            if not todas_cobrancas:
                print("  Nenhuma cobranca encontrada.")
                return resumo

            # === PASSO 2: Buscar lancamentos de cada cobranca ===
            print("[2/5] Buscando lancamentos...")
            cobrancas_completas = []
            total_cob = len(todas_cobrancas)
            contador_lanc = 0

            for i, cob in enumerate(todas_cobrancas, 1):
                print(f"\r  Cobrancas: {i}/{total_cob} | Lancamentos: {contador_lanc}",
                      end="", flush=True)
                ids = self._parse_lancamento_ids(cob.get("lancamento_ids", ""))
                lancamentos = []
                for lanc_id in ids:
                    dados = self._api_get(f"lancamentos/{lanc_id}")
                    contador_lanc += 1
                    print(f"\r  Cobrancas: {i}/{total_cob} | Lancamentos: {contador_lanc}",
                          end="", flush=True)
                    if dados and isinstance(dados, dict) and dados.get("id"):
                        lancamentos.append(dados)
                    else:
                        resumo["erros_busca_lanc"].append({
                            "lancamento_id": lanc_id,
                            "cobranca_id": cob["id"],
                            "cliente_id": cob["cliente_id"],
                        })
                cobrancas_completas.append({"cobranca": cob, "lancamentos": lancamentos})

            resumo["total_lancamentos"] = contador_lanc
            print(f"\r  Cobrancas: {total_cob}/{total_cob} | "
                  f"Lancamentos: {contador_lanc} encontrado(s)          ")

            # === PASSO 3: Backup ===
            print("[3/5] Salvando backup...")
            self.salvar_backup(cobrancas_completas, "backup_antes_remover")

            # === Contar o que sera removido ===
            total_a_remover = 0
            for registro in cobrancas_completas:
                for lanc in registro["lancamentos"]:
                    if self._lancamento_corresponde_filtro(lanc, filtro_remocao):
                        total_a_remover += 1

            if total_a_remover == 0:
                print("  Nenhum lancamento corresponde ao filtro. Nada a remover.")
                return resumo

            resumo["total_removidos"] = total_a_remover

            # === Confirmacao rapida ===
            print(f"\n  Cobrancas: {len(todas_cobrancas)} | "
                  f"Lancamentos a remover: {total_a_remover}")
            if auto_confirm:
                confirmacao = "SIM"
            else:
                confirmacao = input("  Digite 'SIM' para prosseguir: ")
                
            if confirmacao != "SIM":
                print("  Cancelado.")
                return resumo

            # === PASSO 4: Preparar itens (validar categorias) ===
            print("[4/5] Validando categorias...")
            itens_por_cobranca = []
            for registro in cobrancas_completas:
                cob = registro["cobranca"]
                lancs = registro["lancamentos"]

                lancs_sem_taxa = [l for l in lancs if not self._is_taxa_automatica_boleto(l)]
                resumo["taxas_filtradas"] += len(lancs) - len(lancs_sem_taxa)

                itens_mantidos = []
                itens_removidos = []
                for lanc in lancs_sem_taxa:
                    if self._lancamento_corresponde_filtro(lanc, filtro_remocao):
                        itens_removidos.append(lanc["descricao"])
                    else:
                        itens_mantidos.append(self._lancamento_para_item(lanc))

                # Pular (sem alterar) cobrancas que nao poderiam ser recriadas com seguranca
                motivo_pular = None
                if any(e["cobranca_id"] == cob["id"] for e in resumo["erros_busca_lanc"]):
                    motivo_pular = "Lancamento(s) nao puderam ser lidos; recriar perderia itens"
                elif itens_removidos and self._itens_com_categoria_pai(itens_mantidos):
                    motivo_pular = "Item mantido em categoria pai; API recusaria a recriacao"

                itens_por_cobranca.append({
                    "itens_mantidos": itens_mantidos,
                    "itens_removidos": itens_removidos,
                    "pular": motivo_pular,
                })
            print("  Categorias verificadas.")

            # === PASSO 5: Deletar e Recriar ===
            print("[5/5] Processando cobrancas...")
            total_proc = len(cobrancas_completas)

            for i, registro in enumerate(cobrancas_completas):
                cob = registro["cobranca"]
                dados_itens = itens_por_cobranca[i]
                itens_mantidos = dados_itens["itens_mantidos"]
                itens_removidos = dados_itens["itens_removidos"]

                cob_id = cob["id"]
                cliente_id = cob["cliente_id"]
                nome_cli = mapa_clientes.get(cliente_id, str(cliente_id))

                print(f"\r  Processando: {i + 1}/{total_proc}", end="", flush=True)

                # Nada a remover nesta cobranca: nao mexe nela
                if not itens_removidos:
                    continue

                resumo["processadas"] += 1

                if dados_itens["pular"]:
                    resumo["falhas"] += 1
                    resumo["detalhes"].append({
                        "cobranca_id_original": cob_id,
                        "cliente_id": cliente_id,
                        "cliente_nome": nome_cli,
                        "status": "FALHA_PULADA",
                        "motivo": dados_itens["pular"] + " (cobranca nao alterada)",
                    })
                    continue

                # Deletar original
                params_del = {
                    "excluir_lancamentos": "true",
                    "enviar_email_aviso": "false",
                }
                resultado_del = self._api_delete(f"cobrancas/{cob_id}", params_del)

                if not resultado_del or resultado_del is False:
                    resumo["falhas"] += 1
                    resumo["detalhes"].append({
                        "cobranca_id_original": cob_id,
                        "cliente_id": cliente_id,
                        "cliente_nome": nome_cli,
                        "status": "FALHA_DELETE",
                        "motivo": "Erro ao cancelar cobranca na API",
                    })
                    continue

                # Se nao sobrou nenhum item, apenas deletar
                if not itens_mantidos:
                    resumo["sucesso"] += 1
                    resumo["sem_recriacao"] += 1
                    resumo["detalhes"].append({
                        "cobranca_id_original": cob_id,
                        "cliente_id": cliente_id,
                        "cliente_nome": nome_cli,
                        "status": "OK_SEM_RECRIACAO",
                    })
                    continue

                # Recriar sem os itens removidos
                payload = self._montar_payload_cobranca(cob, itens_mantidos)
                nova_cob = self._api_post("cobrancas", payload)

                if nova_cob and isinstance(nova_cob, dict) and nova_cob.get("id"):
                    resumo["sucesso"] += 1
                    resumo["detalhes"].append({
                        "cobranca_id_original": cob_id,
                        "cobranca_id_novo": nova_cob["id"],
                        "cliente_id": cliente_id,
                        "cliente_nome": nome_cli,
                        "status": "OK",
                        "itens_count": len(itens_mantidos),
                        "valor_novo": str(nova_cob.get("valor", "?")),
                    })
                else:
                    resumo["falhas"] += 1
                    detalhe = {
                        "cobranca_id_original": cob_id,
                        "cliente_id": cliente_id,
                        "cliente_nome": nome_cli,
                        "status": "FALHA_CREATE",
                        "motivo": "Erro ao recriar cobranca na API",
                    }
                    # Rollback: recria a cobranca original
                    print()
                    restaurada = self._restaurar_cobranca(cob, registro["lancamentos"])
                    if restaurada:
                        detalhe["motivo"] += f"; original restaurada (ID {restaurada['id']})"
                    else:
                        detalhe["motivo"] += "; RESTAURACAO FALHOU - recriar pelo backup"
                    resumo["detalhes"].append(detalhe)

            print(f"\r  Processando: {total_proc}/{total_proc} - Concluido.          ")

        finally:
            # Sempre restaurar modo verbose
            self.client.silent = False

        # === RELATORIO FINAL ===
        data_execucao = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

        falhas = [d for d in resumo["detalhes"] if "FALHA" in d.get("status", "")]
        sem_recriacao = [d for d in resumo["detalhes"] if d.get("status") == "OK_SEM_RECRIACAO"]

        print(f"\n{'=' * 60}")
        print(f"  RELATORIO - REMOVER LANCAMENTO DE COBRANCAS")
        print(f"{'=' * 60}")
        print(f"  Data/Hora:                {data_execucao}")
        print(f"  Periodo:                  {data_inicio} a {data_fim}")
        print(f"  Filtro:                   {filtro_remocao}")
        print(f"{'-' * 60}")
        print(f"  BUSCA")
        print(f"    Clientes pesquisados:     {len(clientes_ids)}")
        print(f"    Cobrancas encontradas:    {resumo['total_cobrancas']}")
        print(f"    Lancamentos encontrados:  {resumo['total_lancamentos']}")
        print(f"    Lancamentos a remover:    {resumo['total_removidos']}")
        if resumo["taxas_filtradas"]:
            print(f"    Taxas boleto filtradas:   {resumo['taxas_filtradas']}")
        if resumo["erros_busca_lanc"]:
            print(f"    Erros busca lancamento:   {len(resumo['erros_busca_lanc'])}")
        print(f"{'-' * 60}")
        print(f"  EXECUCAO")
        print(f"    Cobrancas processadas:    {resumo['processadas']}")
        print(f"    Sucesso:                  {resumo['sucesso']}")
        if resumo["sem_recriacao"]:
            print(f"      (sem recriacao):        {resumo['sem_recriacao']}")
        print(f"    Falhas:                   {resumo['falhas']}")

        if falhas:
            print(f"{'-' * 60}")
            print(f"  FALHAS DETALHADAS")
            for i, f in enumerate(falhas, 1):
                print(f"    {i}. Cliente: {f.get('cliente_nome', '?')} (ID {f['cliente_id']})")
                print(f"       Cobranca: {f['cobranca_id_original']}")
                print(f"       Erro: {f['status']} - {f.get('motivo', '?')}")

        if resumo["erros_busca_lanc"]:
            print(f"{'-' * 60}")
            print(f"  LANCAMENTOS NAO ENCONTRADOS")
            for err in resumo["erros_busca_lanc"]:
                nome = mapa_clientes.get(err["cliente_id"], str(err["cliente_id"]))
                print(f"    Lancamento {err['lancamento_id']} | "
                      f"Cobranca {err['cobranca_id']} | Cliente: {nome}")

        print(f"{'=' * 60}")

        # Backup do resultado
        backup_resultado = {
            "data_execucao": data_execucao,
            "operacao": "REMOVER_LANCAMENTO",
            "filtro": filtro_remocao,
            "periodo": {"data_inicio": data_inicio, "data_fim": data_fim},
            "cobrancas_encontradas": resumo["total_cobrancas"],
            "lancamentos_encontrados": resumo["total_lancamentos"],
            "lancamentos_removidos": resumo["total_removidos"],
            "processadas": resumo["processadas"],
            "sucesso": resumo["sucesso"],
            "falhas": resumo["falhas"],
            "erros_busca_lancamento": resumo["erros_busca_lanc"],
            "detalhes": resumo["detalhes"],
        }
        self.salvar_backup(backup_resultado, "log_resultado_remover")
        return resumo

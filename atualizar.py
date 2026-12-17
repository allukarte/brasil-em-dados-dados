# -*- coding: utf-8 -*-
"""
Robô do Repasse Aberto
=======================
Busca dados oficiais por município e grava um arquivo por estado em  dados/UF.json
(por exemplo dados/PE.json). A página do Blogger lê esses arquivos.

Fontes:
  • IBGE: lista oficial de municípios (sem chave)
  • Tesouro Nacional: transferências constitucionais, como FPM e Fundeb (sem chave)
  • Portal da Transparência: Bolsa Família e BPC por município (precisa de chave gratuita)

Configuração (feita no GitHub, não é preciso editar este arquivo):
  PORTAL_CHAVE  → segredo com a chave da API do Portal da Transparência
  UFS           → opcional: estados a atualizar, ex. "PE" ou "PE,PB". Vazio = todos
  FONTES        → opcional: "todas", "tesouro", "portal", "pdde", "fundeb", "convenios", "estaduais", "siope" ou "pddeinfo"
                  ("estaduais" = ICMS, IPVA, saúde e demais repasses do estado, do Siconfi/Tesouro)
                  ("fundeb" = matrículas da rede municipal consideradas no Fundeb, planilha do FNDE)
                  ("pdde" = Dinheiro Direto na Escola e merenda, do arquivo mensal
                   "Recursos Transferidos" do Portal da Transparência; não precisa de chave)

Usa só bibliotecas que já vêm com o Python. Nada para instalar.
"""

import csv
import gzip
from html import unescape
import io
import json
import os
import re
import difflib
import tempfile
import zipfile
import sys
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta, timezone

PASTA = os.path.join(os.path.dirname(os.path.abspath(__file__)), "dados")
FUSO_BR = timezone(timedelta(hours=-3))

IBGE_MUNICIPIOS = "https://servicodados.ibge.gov.br/api/v1/localidades/municipios"
# Cópia da lista de municípios mantida no GitHub (usada se o IBGE não responder)
LISTA_RESERVA = "https://raw.githubusercontent.com/kelvins/municipios-brasileiros/main/csv/municipios.csv"
UF_POR_CODIGO = {"11": "RO", "12": "AC", "13": "AM", "14": "RR", "15": "PA", "16": "AP", "17": "TO",
                 "21": "MA", "22": "PI", "23": "CE", "24": "RN", "25": "PB", "26": "PE", "27": "AL",
                 "28": "SE", "29": "BA", "31": "MG", "32": "ES", "33": "RJ", "35": "SP", "41": "PR",
                 "42": "SC", "43": "RS", "50": "MS", "51": "MT", "52": "GO", "53": "DF"}
TESOURO = "https://apiapex.tesouro.gov.br/aria/v1/transferencias_constitucionais/custom"
PORTAL = "https://api.portaldatransparencia.gov.br/api-de-dados"

# Programas do Portal da Transparência. Para cada um, os endereços são testados em ordem.
PROGRAMAS = {
    "bolsa_familia": ["novo-bolsa-familia-por-municipio", "bolsa-familia-por-municipio"],
    "bpc": ["bpc-por-municipio"],
    "pe_de_meia": ["pe-de-meia-por-municipio"],
}

PAUSA_PORTAL = 0.75   # segundos entre consultas (≈ 80 por minuto; o limite do Portal é 90)
PAUSA_TESOURO = 0.3

UFS_NOMES = {
    "AC": "Acre", "AL": "Alagoas", "AP": "Amapá", "AM": "Amazonas", "BA": "Bahia",
    "CE": "Ceará", "DF": "Distrito Federal", "ES": "Espírito Santo", "GO": "Goiás",
    "MA": "Maranhão", "MT": "Mato Grosso", "MS": "Mato Grosso do Sul", "MG": "Minas Gerais",
    "PA": "Pará", "PB": "Paraíba", "PR": "Paraná", "PE": "Pernambuco", "PI": "Piauí",
    "RJ": "Rio de Janeiro", "RN": "Rio Grande do Norte", "RS": "Rio Grande do Sul",
    "RO": "Rondônia", "RR": "Roraima", "SC": "Santa Catarina", "SP": "São Paulo",
    "SE": "Sergipe", "TO": "Tocantins",
}


# ----------------------------------------------------------------- utilidades

def log(msg):
    print(datetime.now(FUSO_BR).strftime("%H:%M:%S"), msg, flush=True)


def normalizar(t):
    t = unicodedata.normalize("NFD", str(t or ""))
    return "".join(c for c in t if unicodedata.category(c) != "Mn").lower().strip()


def requisicao(url, cab, tempo=45):
    """GET simples com http.client: envia os cabeçalhos exatamente como escritos
    (o urllib troca 'chave-api-dados' por 'Chave-api-dados'). Devolve (status, corpo)."""
    import http.client
    u = urllib.parse.urlsplit(url)
    caminho = u.path + ("?" + u.query if u.query else "")
    con = http.client.HTTPSConnection(u.netloc, timeout=tempo)
    try:
        con.putrequest("GET", caminho, skip_accept_encoding=True)
        for k, v in cab.items():
            con.putheader(k, v)
        con.endheaders()
        r = con.getresponse()
        if r.status in (301, 302, 303, 307, 308) and r.getheader("Location"):
            destino = urllib.parse.urljoin(url, r.getheader("Location"))
            con.close()
            return requisicao(destino, cab, tempo)
        return r.status, r.read()
    finally:
        con.close()


class ErroHTTP(Exception):
    def __init__(self, codigo, corpo):
        super().__init__(f"HTTP {codigo}")
        self.code, self.corpo = codigo, corpo


def baixar_json(url, cabecalhos=None, tentativas=4, espera_429=65, tempo=45):
    """Baixa um JSON. Repete em caso de falha temporária. Devolve None se não conseguir."""
    cab = {"Accept": "application/json", "User-Agent": "RepasseAberto/1.0 (robô de dados públicos)"}
    cab.update(cabecalhos or {})
    for tentativa in range(1, tentativas + 1):
        try:
            status, corpo = requisicao(url, cab, tempo)
            if status >= 400:
                raise ErroHTTP(status, corpo)
            texto = corpo.decode("utf-8", errors="replace").strip()
            return json.loads(texto) if texto else None
        except ErroHTTP as e:
            if e.code == 429:
                log(f"   limite de consultas atingido; aguardando {espera_429}s…")
                time.sleep(espera_429)
                continue
            if e.code in (401, 403):
                msg = e.corpo.decode("utf-8", errors="replace").strip()[:200]
                log(f"   acesso negado ({e.code}) em {url.split('?')[0]} — resposta: {msg or '(vazia)'}")
                return None
            if e.code in (400, 404):
                return None
            log(f"   erro {e.code} (tentativa {tentativa}/{tentativas})")
        except Exception as e:  # rede, tempo esgotado, JSON inválido
            log(f"   falha: {e.__class__.__name__} (tentativa {tentativa}/{tentativas})")
        time.sleep(5 * tentativa)
    return None


def chave_ci(d, *nomes):
    """Lê um campo de um dicionário sem diferenciar maiúsculas/minúsculas."""
    if not isinstance(d, dict):
        return None
    baixo = {str(k).lower(): v for k, v in d.items()}
    for n in nomes:
        if n.lower() in baixo:
            return baixo[n.lower()]
    return None


def numero(v):
    if v is None or v == "":
        return 0.0
    if isinstance(v, (int, float)):
        return float(v)
    s = str(v).strip()
    if "," in s:  # formato brasileiro 1.234,56
        s = s.replace(".", "").replace(",", ".")
    try:
        return float(s)
    except ValueError:
        return 0.0


def lista_de_registros(resp):
    """Encontra a lista de registros dentro de uma resposta, qualquer que seja o formato."""
    if isinstance(resp, list):
        return resp
    if isinstance(resp, dict):
        for k in ("registros", "items", "itens", "data", "dados", "content", "resultado"):
            v = chave_ci(resp, k)
            if isinstance(v, list):
                return v
        for v in resp.values():
            if isinstance(v, list) and (not v or isinstance(v[0], dict)):
                return v
    return []


def ler_arquivo(uf):
    caminho = os.path.join(PASTA, f"{uf}.json")
    if os.path.exists(caminho):
        try:
            with open(caminho, encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            pass
    return {"uf": uf, "estado": UFS_NOMES[uf], "municipios": {}}


def gravar_arquivo(uf, dados):
    os.makedirs(PASTA, exist_ok=True)
    dados["atualizado_em"] = datetime.now(FUSO_BR).isoformat(timespec="seconds")
    caminho = os.path.join(PASTA, f"{uf}.json")
    with open(caminho, "w", encoding="utf-8") as f:
        json.dump(dados, f, ensure_ascii=False, separators=(",", ":"))


# ----------------------------------------------------------------- IBGE

def municipios_ibge():
    log("IBGE: baixando a lista de municípios…")
    lista = baixar_json(IBGE_MUNICIPIOS, tentativas=2, tempo=30) or []
    por_uf = {}
    for m in lista:
        try:
            uf = m["microrregiao"]["mesorregiao"]["UF"]["sigla"]
        except (KeyError, TypeError):
            try:
                uf = m["regiao-imediata"]["regiao-intermediaria"]["UF"]["sigla"]
            except (KeyError, TypeError):
                uf = UF_POR_CODIGO.get(str(m.get("id", ""))[:2])
        if uf:
            por_uf.setdefault(uf, []).append({"id": str(m["id"]), "nome": m["nome"]})
    if not por_uf:
        log("IBGE não respondeu; usando a cópia da lista de municípios guardada no GitHub.")
        por_uf = municipios_reserva()
    log(f"Municípios: {sum(len(v) for v in por_uf.values())} em {len(por_uf)} estados.")
    return por_uf


def municipios_reserva():
    import csv, io
    try:
        req = urllib.request.Request(LISTA_RESERVA, headers={"User-Agent": "RepasseAberto/1.0"})
        with urllib.request.urlopen(req, timeout=60) as r:
            texto = r.read().decode("utf-8-sig")
    except Exception as e:
        log(f"   a cópia também falhou: {e.__class__.__name__}")
        return {}
    por_uf = {}
    for linha in csv.DictReader(io.StringIO(texto)):
        uf = UF_POR_CODIGO.get(str(linha.get("codigo_uf", "")).strip())
        if uf and linha.get("codigo_ibge"):
            por_uf.setdefault(uf, []).append({"id": linha["codigo_ibge"].strip(), "nome": linha["nome"].strip()})
    return por_uf


def diagnostico(chave):
    """Teste rápido: mostra no registro se cada fonte responde aos servidores do GitHub."""
    testes = [
        ("IBGE", IBGE_MUNICIPIOS.replace("/municipios", "/estados"), {}),
        ("Tesouro Nacional", TESOURO + "/estados", {}),
        ("Portal da Transparência", PORTAL + "/bpc-por-municipio?mesAno=202401&codigoIbge=3550308&pagina=1",
         {"chave-api-dados": chave} if chave else {}),
    ]
    log("----- Teste de conexão com as fontes -----")
    if chave:
        estranho = any(c.isspace() for c in chave) or not chave.isalnum()
        log(f"   Chave do Portal: {len(chave)} caracteres" +
            (" — ATENÇÃO: contém espaços ou símbolos; confira se colou só a chave" if estranho else ""))
    else:
        log("   Chave do Portal: NÃO CONFIGURADA (segredo PORTAL_CHAVE vazio ou ausente)")
    resultado = {}
    for nome, url, cab in testes:
        cab = dict(cab, **{"Accept": "application/json", "User-Agent": "RepasseAberto/1.0"})
        try:
            status, corpo = requisicao(url, cab, 25)
            if status < 400:
                resultado[nome] = f"OK (HTTP {status})"
            else:
                msg = corpo.decode("utf-8", errors="replace").strip()[:200]
                resultado[nome] = f"respondeu com erro HTTP {status} — resposta: {msg or '(vazia)'}"
        except Exception as e:
            resultado[nome] = f"SEM RESPOSTA ({e.__class__.__name__})"
        log(f"   {nome}: {resultado[nome]}")
    log("------------------------------------------")
    return resultado


# ----------------------------------------------------------------- Tesouro Nacional

def codigos_estados_tesouro():
    """Liga cada sigla (PE, SP…) ao código interno do Tesouro."""
    resp = baixar_json(TESOURO + "/estados")
    mapa = {}
    sigla_por_nome = {normalizar(n): s for s, n in UFS_NOMES.items()}
    for reg in lista_de_registros(resp):
        if not isinstance(reg, dict):
            continue
        sigla = None
        for v in reg.values():
            if isinstance(v, str):
                if v.strip().upper() in UFS_NOMES:
                    sigla = v.strip().upper()
                elif normalizar(v) in sigla_por_nome:
                    sigla = sigla_por_nome[normalizar(v)]
            if sigla:
                break
        codigo = None
        for k, v in reg.items():
            kl = str(k).lower()
            if ("cod" in kl or kl.startswith("id") or kl in ("co_uf", "uf_id")) and v not in (None, "") \
                    and str(v).strip().upper() not in UFS_NOMES:
                codigo = v
                break
        if sigla and codigo is not None:
            mapa[sigla] = codigo
    log(f"Tesouro: {len(mapa)} códigos de estado encontrados.")
    return mapa


def tesouro_registros(params):
    """Busca todas as páginas do endpoint por_estado_municipio."""
    vistos, linhas = set(), []
    tamanho = 1000
    pagina = 1
    while pagina <= 500:
        q = dict(params, page=pagina, pageSize=tamanho)
        resp = baixar_json(TESOURO + "/por_estado_municipio?" + urllib.parse.urlencode(q))
        regs = lista_de_registros(resp)
        novos = 0
        for r in regs:
            ident = (str(chave_ci(r, "co_ibge")), chave_ci(r, "ano"), chave_ci(r, "mes"),
                     chave_ci(r, "transferencia"))
            if ident not in vistos:
                vistos.add(ident)
                linhas.append(r)
                novos += 1
        proxima = chave_ci(resp, "next") if isinstance(resp, dict) else None
        if not regs or novos == 0 or len(regs) < tamanho or proxima is False:
            break
        pagina += 1
        time.sleep(PAUSA_TESOURO)
    return linhas


def mes_fechado_tesouro(ano, mes, hoje=None):
    """O FPM, o Fundeb e as demais transferências são pagos em três parcelas por mês (decêndios).
    A última parcela pode demorar a aparecer na consulta do Tesouro, por isso um mês só conta
    como completo a partir do dia 10 do mês seguinte."""
    hoje = hoje or date.today()
    seg = date(ano + (mes == 12), 1 if mes == 12 else mes + 1, 10)
    return hoje >= seg


def resumir_tesouro(linhas, ano, meses_completos=False):
    """Agrupa as linhas por município: total por tipo de transferência, mês a mês, usando só os
    meses completos (de janeiro até o último mês completo, sem buracos)."""
    por_mun, decendios = {}, {}
    chave_dec = None
    for r in linhas[:50]:
        for k in r:
            if "decend" in normalizar(k):
                chave_dec = k
                break
        if chave_dec:
            break
    for r in linhas:
        cod = "".join(ch for ch in str(chave_ci(r, "co_ibge") or "") if ch.isdigit())
        if not cod:
            continue
        nome = str(chave_ci(r, "transferencia") or "Outras").strip()
        mes = int(numero(chave_ci(r, "mes")))
        if not mes:
            continue
        valor = numero(chave_ci(r, "valor", "total"))
        m = por_mun.setdefault(cod, {})
        mm = m.setdefault(mes, {})
        mm[nome] = mm.get(nome, 0.0) + valor
        if chave_dec and r.get(chave_dec) not in (None, ""):
            decendios.setdefault(mes, set()).add(str(r.get(chave_dec)))
    # último mês completo, igual para todas as cidades
    todos = sorted({mes for m in por_mun.values() for mes in m})
    ultimo = 0
    for mes in range(1, 13):
        if mes not in todos:
            break
        ok = True if meses_completos else mes_fechado_tesouro(ano, mes)
        if ok and chave_dec and not meses_completos and len(decendios.get(mes, ())) < 3:
            ok = False
        if not ok:
            break
        ultimo = mes
    if todos and ultimo < todos[-1]:
        log(f"Tesouro: {ano} — meses {todos[0]} a {todos[-1]} na fonte; usando só até o mês {ultimo}, o último completo.")
    saida = {}
    if not ultimo:
        return saida
    for cod, m in por_mun.items():
        itens, serie = {}, {"fundeb": [], "fpm": [], "total": []}
        for mes in range(1, ultimo + 1):
            mm = m.get(mes, {})
            for k, v in mm.items():
                itens[k] = itens.get(k, 0.0) + v
            serie["fundeb"].append(round(sum(v for k, v in mm.items() if "FUNDEB" in k.upper()), 2))
            serie["fpm"].append(round(sum(v for k, v in mm.items() if k.upper().startswith("FPM")), 2))
            serie["total"].append(round(sum(mm.values()), 2))
        itens = {k: round(v, 2) for k, v in sorted(itens.items(), key=lambda kv: -kv[1])}
        fundeb = sum(v for k, v in itens.items() if "FUNDEB" in k.upper())
        fpm = sum(v for k, v in itens.items() if k.upper().startswith("FPM"))
        saida[cod] = {
            "ano": ano,
            "mes_inicial": 1,
            "mes_final": ultimo,
            "fundeb": round(fundeb, 2),
            "fpm": round(fpm, 2),
            "total": round(sum(itens.values()), 2),
            "por_tipo": itens,
            "mensal": {k: [int(x) if x == int(x) else x for x in v] for k, v in serie.items()},
        }
    return saida


_NACIONAL = {}
_NACIONAL_TENTADO = []


def resumo_nacional():
    """Plano B: se os códigos de estado não forem encontrados, baixa o país inteiro de uma vez."""
    if not _NACIONAL and not _NACIONAL_TENTADO:
        _NACIONAL_TENTADO.append(True)
        hoje = date.today()
        for ano in (hoje.year, hoje.year - 1):
            linhas = tesouro_registros({"p_ano": ano})
            if linhas:
                _NACIONAL.update(resumir_tesouro(linhas, ano))
                break
    return _NACIONAL


def atualizar_tesouro(uf, municipios, dados, codigos, municipios_por_uf=None):
    hoje = date.today()
    cod_uf = codigos.get(uf)
    resumo = {}
    if cod_uf is None:
        log(f"Tesouro: código de {uf} não encontrado; usando a consulta nacional.")
        resumo = resumo_nacional()
    else:
        for ano in (hoje.year, hoje.year - 1):
            linhas = tesouro_registros({"p_estado": cod_uf, "p_ano": ano})
            if linhas:
                resumo = resumir_tesouro(linhas, ano)
                break
    if not resumo:
        log(f"Tesouro: nenhuma transferência encontrada para {uf} na consulta; usando os arquivos do Tesouro Transparente.")
        if municipios_por_uf:
            try:
                usar_tesouro_arquivo(uf, municipios, dados, municipios_por_uf)
            except Exception as e:
                log(f"Tesouro (arquivo): erro inesperado ({e.__class__.__name__}: {e}). Os dados antigos foram mantidos.")
        return
    # Mesmo período do ano anterior, para comparar (ex.: jan–out/2025 com jan–out/2026)
    anterior = {}
    ano_atual = next(iter(resumo.values()))["ano"]
    if cod_uf is not None:
        try:
            for r in tesouro_registros({"p_estado": cod_uf, "p_ano": ano_atual - 1}):
                cod = "".join(ch for ch in str(chave_ci(r, "co_ibge") or "") if ch.isdigit())
                info = resumo.get(cod)
                mes = int(numero(chave_ci(r, "mes")))
                if not info or not info.get("mes_final") or mes > info["mes_final"]:
                    continue
                nome = str(chave_ci(r, "transferencia") or "").upper()
                valor = numero(chave_ci(r, "valor", "total"))
                a = anterior.setdefault(cod, {"ano": ano_atual - 1, "fundeb": 0.0, "fpm": 0.0, "total": 0.0})
                a["total"] += valor
                if "FUNDEB" in nome:
                    a["fundeb"] += valor
                elif nome.startswith("FPM"):
                    a["fpm"] += valor
        except Exception as e:
            log(f"Tesouro: não consegui buscar o ano anterior de {uf} ({e.__class__.__name__}).")
    for cod, a in anterior.items():
        resumo[cod]["ano_anterior"] = {k: (round(v, 2) if isinstance(v, float) else v) for k, v in a.items()}
    if municipios_por_uf:
        try:
            for cod, info in resumo.items():
                if not info.get("ano_anterior"):
                    a = anterior_do_arquivo(info, cod if len(cod) == 7 else None, municipios_por_uf)
                    if a:
                        info["ano_anterior"] = a
        except Exception as e:
            log(f"Tesouro (arquivo): não consegui montar a comparação de {uf} ({e.__class__.__name__}).")
    # O Tesouro pode usar o código IBGE com 6 ou 7 dígitos; os dois são aceitos.
    por6 = {m["id"][:6]: m["id"] for m in municipios}
    ids = {m["id"] for m in municipios}
    ligados = 0
    for cod, info in resumo.items():
        id7 = cod if len(cod) == 7 else por6.get(cod[:6])
        if id7 in ids:
            dados["municipios"].setdefault(id7, {})["transferencias"] = info
            ligados += 1
    log(f"Tesouro: {uf} — transferências de {ligados} municípios (ano {next(iter(resumo.values()))['ano']}).")


# ----------------------------------------------------------------- Tesouro: plano B (arquivo do Tesouro Transparente)

PASTA_TESOURO_MENSAL = os.path.join(PASTA, "tesouro_mensal")
CKAN_TT = "https://www.tesourotransparente.gov.br/ckan/api/3/action/package_show?id="
DATASET_TRANSF_MUN = "af4e7c47-2132-4d9a-bd7c-34e28a210b03"


def recursos_tesouro_arquivo():
    resp = baixar_json(CKAN_TT + DATASET_TRANSF_MUN)
    res = (resp or {}).get("result", {}).get("resources", []) if isinstance(resp, dict) else []
    return [r for r in res if isinstance(r, dict)]


_ARQ_LINHAS = {}   # (ano) -> lista de linhas no formato da API: co_ibge, mes, transferencia, valor


def _chave_nome(n):
    return re.sub(r"[^a-z0-9]", "", normalizar(n))


# Cidades que mudaram de nome e ainda aparecem com o nome antigo nos arquivos do Tesouro
NOMES_ANTIGOS = {
    ("RN", "Presidente Juscelino"): "Serra Caiada",
    ("TO", "Tabocão"): "Fortaleza do Tabocão",
    ("PI", "Pau D'Arco"): "Pau D'Arco do Piauí",
}
_PARECIDOS = {}


def _nome_parecido(uf, nome, ids):
    """Grafias antigas (ex.: Itapagé/Itapajé): procura o nome mais parecido no mesmo estado."""
    import difflib
    k = (uf, _chave_nome(nome))
    if k not in _PARECIDOS:
        opcoes = {n: cod for (u, n), cod in ids.items() if u == uf}
        achado = difflib.get_close_matches(k[1], list(opcoes), n=1, cutoff=0.8)
        _PARECIDOS[k] = opcoes[achado[0]] if achado else None
    return _PARECIDOS[k]


def linhas_tesouro_arquivo(ano, municipios_por_uf):
    """Plano B: monta, a partir dos arquivos mensais do Tesouro Transparente, as mesmas linhas
    que a API devolveria para o ano pedido. Cada arquivo traz um único mês; se houver dois
    arquivos para o mesmo mês, vale o publicado por último."""
    if ano in _ARQ_LINHAS:
        return _ARQ_LINHAS[ano]
    _ARQ_LINHAS[ano] = []
    if "_recursos" not in _ARQ_LINHAS:
        _ARQ_LINHAS["_recursos"] = recursos_tesouro_arquivo()
    recursos = [r for r in _ARQ_LINHAS["_recursos"]
                if re.search(rf"_({ano}\d\d|{ano + 1}01)\b", (r.get("name") or "").replace(".csv", ""))]
    recursos.sort(key=lambda r: r.get("last_modified") or r.get("created") or "", reverse=True)
    ids = {}
    for uf, lista in municipios_por_uf.items():
        for m in lista:
            ids[(uf, _chave_nome(m["nome"]))] = m["id"]
            # "Januário Cicco (Boa Saúde)": aceita também cada um dos dois nomes
            p = re.match(r"^(.*?)\s*\((.*)\)\s*$", m["nome"])
            if p:
                ids.setdefault((uf, _chave_nome(p.group(1))), m["id"])
                ids.setdefault((uf, _chave_nome(p.group(2))), m["id"])
    for (uf, antigo), atual in NOMES_ANTIGOS.items():
        cod = ids.get((uf, _chave_nome(atual)))
        if cod:
            ids.setdefault((uf, _chave_nome(antigo)), cod)
    # Cópia de cada mês já baixado fica guardada no repositório (dados/tesouro_mensal), para o robô
    # não depender do site do Tesouro Transparente estar no ar.
    os.makedirs(PASTA_TESOURO_MENSAL, exist_ok=True)
    guardados = {}
    for nome in os.listdir(PASTA_TESOURO_MENSAL):
        mm = re.match(rf"^{ano}-(\d\d)\.json\.gz$", nome)
        if mm:
            try:
                with gzip.open(os.path.join(PASTA_TESOURO_MENSAL, nome), "rt", encoding="utf-8") as f:
                    guardados[int(mm.group(1))] = json.load(f)
            except Exception:
                pass
    meses_feitos, sem_id = set(), set()
    for r in recursos:
        publicado = r.get("last_modified") or r.get("created") or ""
        nm = re.search(r"_(\d{4})(\d\d)\b", (r.get("name") or "").replace(".csv", ""))
        if nm:   # o arquivo AAAAMM traz o mês anterior
            a_, m_ = int(nm.group(1)), int(nm.group(2))
            esperado = (a_ - 1, 12) if m_ == 1 else (a_, m_ - 1)
            g = guardados.get(esperado[1]) if esperado[0] == ano else None
            if esperado[0] == ano and (esperado[1] in meses_feitos or (g and g.get("publicado", "") >= publicado)):
                meses_feitos.add(esperado[1])
                continue
        try:
            req = urllib.request.Request(r.get("url") or "", headers={"User-Agent": "RepasseAberto/1.0"})
            with urllib.request.urlopen(req, timeout=300) as resp:
                bruto = resp.read()
        except Exception as e:
            log(f"Tesouro (arquivo): não consegui baixar {r.get('name')} ({e.__class__.__name__}).")
            continue
        try:
            txt = bruto.decode("utf-8-sig")
        except UnicodeDecodeError:
            txt = bruto.decode("latin-1")
        por_mes = {}
        for l in txt.splitlines()[1:]:
            c = l.split(";")
            if len(c) < 9 or not c[2].strip().isdigit() or not c[3].strip().isdigit():
                continue
            if int(c[2]) != ano:
                continue
            mes = int(c[3])
            if mes in meses_feitos:
                continue
            tipo, item = c[8].strip(), c[7].strip()
            if item.upper() == "DEDU":   # parte da cidade retida para o Fundeb: não é dinheiro recebido
                continue
            if tipo.upper() == "FPM" and item.upper().startswith("FPM 1"):
                tipo = "FPM 1%"
            cod = ids.get((c[1].strip().upper(), _chave_nome(c[0])))
            if not cod:
                cod = _nome_parecido(c[1].strip().upper(), c[0], ids)
            if not cod:
                sem_id.add((c[1].strip(), c[0].strip()))
                continue
            valor = sum(numero(x) for x in c[4:7])
            agg = por_mes.setdefault(mes, {})
            agg[(cod, tipo)] = agg.get((cod, tipo), 0.0) + valor
        for mes, agg in por_mes.items():
            guardados[mes] = {"publicado": publicado, "origem": r.get("name"),
                              "linhas": [[cod, tipo, round(v, 2)] for (cod, tipo), v in agg.items()]}
            with gzip.open(os.path.join(PASTA_TESOURO_MENSAL, f"{ano}-{mes:02d}.json.gz"), "wt", encoding="utf-8") as f:
                json.dump(guardados[mes], f, ensure_ascii=False, separators=(",", ":"))
            meses_feitos.add(mes)
    for mes in sorted(guardados):
        for cod, tipo, valor in guardados[mes]["linhas"]:
            _ARQ_LINHAS[ano].append({"co_ibge": cod, "ano": ano, "mes": mes, "transferencia": tipo, "valor": valor})
    if sem_id:
        log(f"Tesouro (arquivo): {len(sem_id)} nomes de município não reconhecidos, ex.: {sorted(sem_id)[:5]}")
    log(f"Tesouro (arquivo): {ano} — meses {sorted(guardados)} ({len(meses_feitos)} conferidos no site agora), {len(_ARQ_LINHAS[ano])} linhas.")
    return _ARQ_LINHAS[ano]


def resumo_tesouro_arquivo(municipios_por_uf):
    """Resumo por município do ano mais recente disponível nos arquivos, com o mesmo período
    do ano anterior para comparação."""
    if "_resumo" in _ARQ_LINHAS:
        return _ARQ_LINHAS["_resumo"]
    hoje = date.today()
    resumo, ano = {}, hoje.year
    for ano in (hoje.year, hoje.year - 1):
        linhas = linhas_tesouro_arquivo(ano, municipios_por_uf)
        if linhas:
            resumo = resumir_tesouro(linhas, ano, meses_completos=True)
            break
    if resumo:
        anterior = {}
        for r in linhas_tesouro_arquivo(ano - 1, municipios_por_uf):
            info = resumo.get(r["co_ibge"])
            if not info or not info.get("mes_final") or r["mes"] > info["mes_final"]:
                continue
            a = anterior.setdefault(r["co_ibge"], {"ano": ano - 1, "fundeb": 0.0, "fpm": 0.0, "total": 0.0})
            nome = r["transferencia"].upper()
            a["total"] += r["valor"]
            if "FUNDEB" in nome:
                a["fundeb"] += r["valor"]
            elif nome.startswith("FPM"):
                a["fpm"] += r["valor"]
        for cod, a in anterior.items():
            resumo[cod]["ano_anterior"] = {k: (round(v, 2) if isinstance(v, float) else v) for k, v in a.items()}
    _ARQ_LINHAS["_resumo"] = resumo
    return resumo


def anterior_do_arquivo(info, cod, municipios_por_uf):
    """Calcula a comparação com o ano anterior para dados que vieram da API."""
    ano, mes_final = info.get("ano"), info.get("mes_final")
    if not ano or not mes_final:
        return None
    a = {"ano": ano - 1, "fundeb": 0.0, "fpm": 0.0, "total": 0.0}
    achou = False
    chave = ("_idx", ano - 1)
    if chave not in _ARQ_LINHAS:
        idx = {}
        for r in linhas_tesouro_arquivo(ano - 1, municipios_por_uf):
            idx.setdefault(r["co_ibge"], []).append(r)
        _ARQ_LINHAS[chave] = idx
    for r in _ARQ_LINHAS[chave].get(cod, []):
        if r["mes"] > mes_final:
            continue
        achou = True
        nome = r["transferencia"].upper()
        a["total"] += r["valor"]
        if "FUNDEB" in nome:
            a["fundeb"] += r["valor"]
        elif nome.startswith("FPM"):
            a["fpm"] += r["valor"]
    return {k: (round(v, 2) if isinstance(v, float) else v) for k, v in a.items()} if achou else None


def usar_tesouro_arquivo(uf, municipios, dados, municipios_por_uf):
    """Plano B quando a API do Tesouro não responde. Só troca o que já existe se o arquivo
    tiver um período mais recente; nunca apaga nem volta para trás."""
    resumo = resumo_tesouro_arquivo(municipios_por_uf)
    ids = {m["id"] for m in municipios}
    trocados = comparacoes = 0
    for cod in ids:
        mun = dados["municipios"].setdefault(cod, {})
        atual, novo = mun.get("transferencias"), resumo.get(cod)
        # troca quando o arquivo é mais novo, ou quando o dado atual é do formato antigo (sem mês a mês),
        # que podia incluir um mês ainda incompleto
        antigo = atual and "mensal" not in atual
        if novo and (not atual or antigo or (novo["ano"], novo["mes_final"] or 0) > (atual.get("ano") or 0, atual.get("mes_final") or 0)):
            mun["transferencias"] = novo
            trocados += 1
            atual = novo
        if atual and "mensal" not in atual:
            # formato antigo: o último mês foi buscado antes de fechar e não dá para conferir
            atual["ultimo_mes_incompleto"] = True
        elif atual:
            atual.pop("ultimo_mes_incompleto", None)
        if atual and not atual.get("ano_anterior"):
            a = anterior_do_arquivo(atual, cod, municipios_por_uf)
            if a:
                atual["ano_anterior"] = a
                comparacoes += 1
    log(f"Tesouro (arquivo): {uf} — {trocados} municípios com período mais novo, "
        f"{comparacoes} com comparação do ano anterior acrescentada.")


def testar_tesouro_arquivo(municipios_por_uf):
    """Confere o plano B sem gravar nada: compara com os dados atuais nos itens que não
    dependem do último mês (FPM 1% e ajuste do Fundeb)."""
    resumo = resumo_tesouro_arquivo(municipios_por_uf)
    iguais = difs = 0
    exemplos = []
    for uf in sorted(municipios_por_uf):
        dados = ler_arquivo(uf)
        for cod, mun in dados["municipios"].items():
            t, n = mun.get("transferencias"), resumo.get(cod)
            if not t or not n:
                continue
            for k in ("FPM 1%", "AJUSTE FUNDEB"):
                a, b = t["por_tipo"].get(k), n["por_tipo"].get(k)
                if a is None and b is None:
                    continue
                if a is not None and b is not None and abs(a - b) < 0.05:
                    iguais += 1
                else:
                    difs += 1
                    if len(exemplos) < 10:
                        exemplos.append((uf, mun.get("nome"), k, a, b))
    log(f"Tesouro (teste): {iguais} valores iguais, {difs} diferentes. Exemplos: {exemplos}")
    # Razão (dados atuais da consulta, jan-out) / (arquivo, jan-set) por tipo, em todas as cidades.
    # Se os dois usam a mesma definição, a razão é quase a mesma em todas as cidades.
    import statistics
    for k in ("FPM", "FUNDEB", "ITR", "Royalties", "CIDE-Combustíveis"):
        rz = []
        for uf in sorted(municipios_por_uf):
            for cod, mun in ler_arquivo(uf)["municipios"].items():
                t, n = mun.get("transferencias"), resumo.get(cod)
                if t and n and t["por_tipo"].get(k) and n["por_tipo"].get(k):
                    rz.append(t["por_tipo"][k] / n["por_tipo"][k])
        if rz:
            rz.sort()
            q = lambda f: round(rz[int(f * (len(rz) - 1))], 4)
            log(f"Tesouro (teste): {k}: {len(rz)} cidades, razão p1={q(.01)} p10={q(.1)} mediana={q(.5)} p90={q(.9)} p99={q(.99)}")
    # comparação com o ano anterior já gravada: a mesma conta refeita direto do arquivo
    dif = tot = 0
    for uf in sorted(municipios_por_uf):
        for cod, mun in ler_arquivo(uf)["municipios"].items():
            t = mun.get("transferencias") or {}
            if t.get("ano_anterior"):
                tot += 1
                a = anterior_do_arquivo(t, cod, municipios_por_uf)
                if not a or abs(a["total"] - t["ano_anterior"]["total"]) > 0.05:
                    dif += 1
    log(f"Tesouro (teste): comparação com o ano anterior conferida em {tot} cidades, {dif} diferenças.")
    m = resumo.get("3531100")
    log(f"Tesouro (teste): Mongaguá pelo arquivo: {json.dumps(m, ensure_ascii=False)}")

# ----------------------------------------------------------------- Portal da Transparência

def consultar_programa(caminho, codigo_ibge, mes_ano, chave):
    url = f"{PORTAL}/{caminho}?" + urllib.parse.urlencode(
        {"mesAno": mes_ano, "codigoIbge": codigo_ibge, "pagina": 1})
    resp = baixar_json(url, {"chave-api-dados": chave})
    time.sleep(PAUSA_PORTAL)
    if resp is None:
        return None
    regs = lista_de_registros(resp)
    if not regs:
        return {"valor": 0.0, "beneficiarios": 0, "vazio": True}
    valor = sum(numero(chave_ci(r, "valor")) for r in regs)
    benef = sum(int(numero(chave_ci(r, "quantidadeBeneficiados"))) for r in regs)
    return {"valor": round(valor, 2), "beneficiarios": benef, "vazio": False}


def descobrir_mes(programa, chave):
    """Descobre o mês mais recente com dados, testando a cidade de São Paulo."""
    hoje = date.today()
    for caminho in PROGRAMAS[programa]:
        a, m = hoje.year, hoje.month
        for _ in range(7):
            m -= 1
            if m == 0:
                a, m = a - 1, 12
            mes_ano = f"{a}{m:02d}"
            r = consultar_programa(caminho, "3550308", mes_ano, chave)
            if r is None:
                break  # endereço não existe ou não respondeu: tenta o próximo endereço
            if not r["vazio"]:
                log(f"Portal: {programa} → mês mais recente {m:02d}/{a} ({caminho}).")
                return caminho, mes_ano
    log(f"Portal: não encontrei dados recentes de {programa}.")
    return None, None


def atualizar_portal(uf, municipios, dados, chave, referencias):
    for programa, (caminho, mes_ano) in referencias.items():
        if not caminho:
            continue
        mes_txt = f"{mes_ano[:4]}-{mes_ano[4:]}"
        feitos = pulados = 0
        for i, m in enumerate(municipios, 1):
            atual = dados["municipios"].get(m["id"], {}).get(programa)
            if atual and atual.get("mes") == mes_txt:
                pulados += 1
                continue
            r = consultar_programa(caminho, m["id"], mes_ano, chave)
            if r is None:
                continue
            dados["municipios"].setdefault(m["id"], {})[programa] = {
                "mes": mes_txt, "valor": r["valor"], "beneficiarios": r["beneficiarios"]}
            feitos += 1
            if i % 100 == 0:
                log(f"   {uf} {programa}: {i}/{len(municipios)}")
                gravar_arquivo(uf, dados)  # salva o progresso
        log(f"Portal: {uf} {programa} — {feitos} atualizados, {pulados} já estavam em dia.")



# ----------------------------------------------------------------- PDDE e merenda (Recursos Transferidos)

DOWNLOAD_TRANSF = "https://portaldatransparencia.gov.br/download-de-dados/transferencias/{ano}{mes:02d}"
PASTA_PDDE = os.path.join(PASTA, "pdde")
PASTA_MENSAL = os.path.join(PASTA_PDDE, "mensal")

PREFIXOS_ESCOLA = [
    "UNIDADE EXECUTORA DO CONSELHO ESCOLAR DA", "UNIDADE EXECUTORA DO CONSELHO ESCOLAR DO",
    "UNIDADE EXECUTORA CONSELHO ESCOLAR DA", "UNIDADE EXECUTORA CONSELHO ESCOLAR DO",
    "UNIDADE EXECUTORA CONSELHO ESCOLAR", "UNIDADE EXECUTORA DA", "UNIDADE EXECUTORA DO", "UNIDADE EXECUTORA",
    "UEX DO CONSELHO ESCOLAR DA", "UEX DO CONSELHO ESCOLAR DO", "UEX CONSELHO ESCOLAR DA",
    "UEX CONSELHO ESCOLAR DO", "UEX CONS ESCOLAR DA", "UEX CONSELHO ESCOLAR", "UEX DA", "UEX DO", "UEX",
    "CONSELHO ESCOLAR DA", "CONSELHO ESCOLAR DO", "CONSELHO ESCOLAR DE", "CONSELHO ESCOLAR",
    "CONSELHO ECOLAR DA", "CONSELHO DA ESCOLA", "CONSELHO DO", "CONS ESCOLAR DA", "CONS ESCOLAR DO",
    "CONS.ESCOLAR DA", "CONS.ESCOLAR DO", "CONS. ESCOLAR DA", "CONS ESCOLAR",
    "CAIXA ESCOLAR DA", "CAIXA ESCOLAR DO", "CAIXA ESCOLAR",
    "ASSOCIACAO DE PAIS E MESTRES DA", "ASSOCIACAO DE PAIS E MESTRES DO", "ASSOCIACAO DE PAIS E MESTRES",
    "ASSOCIACAO DE PAIS MESTRES E FUNCIONARIOS DA", "APMF DA", "APMF DO", "APM DA", "APM DO", "APM",
    "ASSOCIACAO DE APOIO A ESCOLA", "ASSOCIACAO DE APOIO DA", "ASSOCIACAO DE APOIO",
]
ABREV = {"EM": "Escola Municipal", "EE": "Escola Estadual", "E M": "Escola Municipal", "E E": "Escola Estadual",
         "ESC MUN": "Escola Municipal", "ESC EST": "Escola Estadual", "ESC": "Escola", "CMEI": "CMEI",
         "CEMEI": "CEMEI", "EMEF": "EMEF", "EMEI": "EMEI"}
MINUSCULAS = {"da", "de", "do", "das", "dos", "e", "em"}


ENTIDADE = re.compile(
    r"^(?:"
    r"UNID(?:ADE)?\.?\s*E[XSC]+ECUTORA|U\.?\s?EX\.?|UEX|"
    r"CONS(?:ELHO)?\.?\s*(?:ESCOLAR|ECOLAR|ESC\.?)|CONSELHO\s+(?:DA|DE)\s+ESCOLA|CONSELHO\s+(?:DO|DA)|"
    r"CAIXA\s+ESCOLAR|"
    r"ASSOC\w*\s+(?:DE\s+)?PAIS(?:\s*,?\s*(?:E\s+)?MESTRES)?(?:\s*E\s+FUNCIONARIOS)?|APMF?|APM\b|"
    r"ASSOC\w*\s+(?:DE\s+)?APOIO(?:\s+(?:A|À)\s+ESCOLA)?|ASSOC\w*\s+ESCOLAR|ASSOC\w*\s+COMUNITARIA"
    r")\s*(?:D[AOE]S?\s+)?"
)
SIGLAS = {"CMEI", "CEMEI", "EMEF", "EMEI", "EREM", "ETE", "EJA", "II", "III", "IV", "VI", "VII", "CEI",
          "CAIC", "CIEP", "CAIC", "EEEP", "EEEFM", "EEF", "EEM", "CEU", "SESI", "UR", "CEJA", "IFPE", "CMEF"}
ABREVIACOES = [
    (r"^(?:ESC(?:OLA)?\.?\s+MUN(?:ICIPAL|IC)?\.?|E\.?\s?M\.?(?:\s|$)|EM\s)", "Escola Municipal "),
    (r"^(?:ESC(?:OLA)?\.?\s+EST(?:ADUAL)?\.?|E\.?\s?E\.?(?:\s|$)|EE\s)", "Escola Estadual "),
    (r"^ESC(?:OLA)?\.?\s", "Escola "),
    (r"^COL(?:EGIO)?\.?\s+MUN(?:ICIPAL)?\.?\s", "Colégio Municipal "),
    (r"^COL(?:EGIO)?\.?\s+EST(?:ADUAL)?\.?\s", "Colégio Estadual "),
]
MINUSCULAS = {"da", "de", "do", "das", "dos", "e", "em"}


def nome_escola(bruto):
    """Transforma 'CONSELHO ESCOLAR DA EM CHICO SCIENCE' em 'Escola Municipal Chico Science'."""
    original = re.sub(r"\s+", " ", bruto).strip()
    n = re.sub(r"\s+", " ", normalizar(original).upper().replace(".", " ")).strip()
    n = re.sub(r"\bMUL\b|\bMUNIC\b", "MUNICIPAL", n)
    for _ in range(3):   # remove "Conselho Escolar da", "Unidade Executora do"... (às vezes repetidos)
        novo = ENTIDADE.sub("", n).strip(" -.,")
        if novo == n:
            break
        n = novo
    if len(n) < 4:       # sobrou só o tipo da entidade: mantém o nome original
        n = re.sub(r"\s+", " ", normalizar(original).upper()).strip()
    prefixo = ""
    for padrao, troca in ABREVIACOES:
        m = re.match(padrao, n + " ")
        if m:
            prefixo, n = troca.strip(), (n + " ")[m.end():].strip()
            break
    palavras = []
    for i, w in enumerate(n.split(" ")):
        if not w:
            continue
        lw = w.lower()
        if lw in MINUSCULAS and (i > 0 or prefixo):
            palavras.append(lw)
        elif w.strip(".") in SIGLAS:
            palavras.append(w)
        elif w in ("PROF", "PROFA", "PROFª", "DR", "DRA", "PE", "STA", "STO"):
            palavras.append(lw.capitalize() + ".")
        else:
            palavras.append(lw.capitalize())
    nome = (prefixo + " " + " ".join(palavras)).strip()
    tipos = ("escola", "colégio", "colegio", "creche", "centro", "grupo", "instituto", "ginásio", "ginasio",
             "unidade", "núcleo", "nucleo", "liceu", "associ", "cmei", "cemei", "emef", "emei", "erem", "ete",
             "cei", "caic", "ciep", "eeep", "ceja", "cmef", "ifpe")
    if nome and not nome.lower().startswith(tipos):
        nome = "Escola " + nome
    return nome or original.title()


def eh_estadual(nome):
    n = normalizar(nome).upper()
    return any(t in n for t in ("SECRETARIA DE ESTADO", "SEC DE ESTADO", "SECRETARIA ESTADUAL", "SEC EST ",
                                "GOVERNO DO ESTADO", "ESTADO DE ", "ESTADO DO ", "ESTADO DA ", "SEDUC",
                                "SECRETARIA DA EDUCACAO DO ESTADO", "SECRETARIA DE EDUCACAO DO ESTADO",
                                "SECRETARIA DE EDUCACAO E ESPORTES", "DISTRITO FEDERAL"))


def mapa_siafi_ibge():
    """Liga o código SIAFI do município (usado pelo Portal) ao código IBGE."""
    try:
        req = urllib.request.Request(LISTA_RESERVA, headers={"User-Agent": "RepasseAberto/1.0"})
        with urllib.request.urlopen(req, timeout=60) as r:
            texto = r.read().decode("utf-8-sig")
    except Exception as e:
        log(f"PDDE: não consegui baixar a tabela SIAFI→IBGE ({e.__class__.__name__}).")
        return {}
    mapa = {}
    for linha in csv.DictReader(io.StringIO(texto)):
        try:
            ibge = linha["codigo_ibge"].strip()
            mapa[int(linha["siafi_id"])] = ibge
            uf = UF_POR_CODIGO.get(str(linha.get("codigo_uf", "")).strip())
            if uf:   # plano B: reconhecer pela UF + nome do município
                mapa[(uf, normalizar(linha["nome"]).replace("-", " ").replace("'", " "))] = ibge
        except (KeyError, ValueError):
            continue
    log(f"PDDE: tabela SIAFI→IBGE com {sum(1 for k in mapa if isinstance(k, int))} municípios.")
    return mapa


def baixar_arquivo_mes(ano, mes, destino):
    """Baixa o ZIP mensal de Recursos Transferidos. Devolve True se baixou um ZIP válido."""
    url = DOWNLOAD_TRANSF.format(ano=ano, mes=mes)
    cab = {"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) RepasseAberto/1.0", "Accept": "*/*"}
    for tentativa in range(1, 4):
        try:
            req = urllib.request.Request(url, headers=cab)
            with urllib.request.urlopen(req, timeout=300) as r, open(destino, "wb") as f:
                while True:
                    bloco = r.read(1 << 20)
                    if not bloco:
                        break
                    f.write(bloco)
            if zipfile.is_zipfile(destino):
                return True
            log(f"   {mes:02d}/{ano}: o Portal não devolveu um arquivo ZIP (mês ainda não publicado?).")
            return False
        except urllib.error.HTTPError as e:
            if e.code in (403, 404):
                log(f"   {mes:02d}/{ano}: arquivo não disponível (HTTP {e.code}).")
                return False
            log(f"   {mes:02d}/{ano}: erro HTTP {e.code} (tentativa {tentativa}/3)")
        except Exception as e:
            log(f"   {mes:02d}/{ano}: falha {e.__class__.__name__} (tentativa {tentativa}/3)")
        time.sleep(10 * tentativa)
    return False


def coluna(cabecalho, *palavras):
    """Acha a coluna cujo nome contém todas as palavras (sem acento, minúsculas)."""
    for i, nome in enumerate(cabecalho):
        n = normalizar(nome)
        if all(p in n for p in palavras):
            return i
    return None


def processar_mes(caminho_zip, siafi_ibge):
    """Lê o CSV do mês e soma PDDE (por escola) e merenda por município."""
    resumo = {}   # uf -> ibge -> {"esc": {cnpj: [nome, valor]}, "pref": v, "pnae": v}
    linhas_pdde = linhas_pnae = linhas_saude = linhas_assist = sem_mun = 0
    acoes_assist = {}
    acoes_edu = {}
    nao_achados = {}
    sem_local = {}   # uf -> cnpj -> [nome, valor]
    sem_local_planos = {}   # uf -> cnpj -> {plano: valor}
    sem_local_capital = {}   # uf -> cnpj -> {plano: parte de capital}  (pagamentos a escolas sem município no arquivo)
    with zipfile.ZipFile(caminho_zip) as z:
        nome_csv = next((n for n in z.namelist() if n.lower().endswith(".csv")), None)
        if not nome_csv:
            return None
        with z.open(nome_csv) as bruto:
            texto = io.TextIOWrapper(bruto, encoding="latin-1", newline="")
            leitor = csv.reader(texto, delimiter=";", quotechar='"')
            cab = next(leitor)
            c_uf = coluna(cab, "uf")
            c_mun = coluna(cab, "municipio", "siafi")
            c_nmun = coluna(cab, "nome", "municipio")
            c_acao = coluna(cab, "nome", "acao")
            c_cod = coluna(cab, "codigo", "favorecido")
            c_fav = coluna(cab, "nome", "favorecido")
            c_tipo = coluna(cab, "tipo", "favorecido")
            c_val = coluna(cab, "valor")
            c_func = next((i for i, c in enumerate(cab) if normalizar(c) in ("nome funcao", "funcao")), None)
            c_org = coluna(cab, "orgao", "superior")
            c_ttr = coluna(cab, "tipo", "transferencia")
            c_mod = coluna(cab, "codigo", "modalidade")
            c_po = coluna(cab, "nome", "plano", "orcamentario")
            c_gd = coluna(cab, "codigo", "grupo", "despesa")   # 3 = custeio, 4 = capital (investimento)
            fora = {}   # modalidade -> valor deixado de fora (saúde e assistência)
            if None in (c_uf, c_mun, c_acao, c_fav, c_val):
                log(f"   colunas inesperadas no arquivo: {cab}")
                return None
            for row in leitor:
                if len(row) <= max(c_uf, c_mun, c_acao, c_fav, c_val):
                    continue
                acao = normalizar(row[c_acao])
                funcao = normalizar(row[c_func]) if c_func is not None and c_func < len(row) else ""
                if "dinheiro direto na escola" in acao:
                    prog = "pdde"
                elif "alimentacao escolar" in acao:
                    prog = "pnae"
                elif "salario" in acao and "educacao" in acao:
                    prog = "se"
                elif "transporte escolar" in acao:
                    prog = "pnate"
                elif (normalizar(row[c_func]) == "saude" if c_func is not None and c_func < len(row) else
                      ("saude" in normalizar(row[c_org]) if c_org is not None and c_org < len(row) else
                       any(k in acao for k in ("atencao primaria", "media e alta complexidade",
                                               "agentes comunitarios de saude", "saude")))):
                    prog = "saude"
                elif (funcao == "assistencia social" if c_func is not None else
                      ("assistencia social" in normalizar(row[c_org]) if c_org is not None and c_org < len(row) else False)):
                    # Fundo Nacional de Assistência Social (CRAS, CREAS, gestão do Cadastro Único).
                    # Benefícios pagos direto às famílias (Bolsa Família, BPC) ficam de fora.
                    if c_ttr is not None and c_ttr < len(row) and "cidadao" in normalizar(row[c_ttr]):
                        continue
                    if any(k in acao for k in ("transferencia de renda", "beneficio de prestacao continuada",
                                               "renda mensal vitalicia", "bolsa familia")) and "gestao" not in acao:
                        continue
                    prog = "assist"
                elif funcao == "educacao":
                    # Demais programas do MEC/FNDE para a rede municipal. O Fundeb vem do Tesouro (não repetir aqui).
                    if any(k in acao for k in ("fundeb", "complementacao da uniao", "pe-de-meia", "pe de meia",
                                               "incentivo financeiro-educacional", "incentivo financeiro educacional")):
                        continue
                    prog = "edu"
                else:
                    continue
                valor = numero(row[c_val])
                if not valor:
                    continue
                plano = " ".join(row[c_po].split()) if c_po is not None and c_po < len(row) else ""
                if not plano or normalizar(plano) in ("multiplo", "sem informacao"):
                    plano = " ".join(row[c_acao].split())
                capital = c_gd is not None and c_gd < len(row) and row[c_gd].strip() == "4"
                if prog in ("saude", "assist", "edu") and c_mod is not None and c_mod < len(row):
                    # Só entra o repasse fundo a fundo para o município (modalidade 41). Ficam de fora
                    # convênios (40), pagamentos direto a hospitais e entidades privadas (50), estados (30/31) etc.
                    mod = row[c_mod].strip()
                    # O FNDE paga a rede municipal pela modalidade 40; obras do FNDE (PAR) ficam no bloco de convênios.
                    if prog == "edu" and mod == "40" and not any(k in acao for k in (
                            "infraestrutura", "implantacao", "construcao", "reforma", "ampliacao", "ensino superior",
                            "instituicoes federais")):
                        mod = "41"
                    if mod != "41":
                        if prog != "edu":
                            fora[mod] = fora.get(mod, 0.0) + valor
                        continue
                uf = row[c_uf].strip().upper()
                try:
                    ibge = siafi_ibge.get(int(row[c_mun]))
                except ValueError:
                    ibge = None
                if not ibge and c_nmun is not None:
                    chave = (uf, normalizar(row[c_nmun]).replace("-", " ").replace("'", " "))
                    ibge = siafi_ibge.get(chave)
                favorecido = row[c_fav].strip()
                tipo = normalizar(row[c_tipo]) if c_tipo is not None else ""
                cnpj = (row[c_cod].strip() if c_cod is not None else "") or favorecido
                eh_escola = prog == "pdde" and not ("administracao publica" in tipo or "orgao" in tipo
                                                    or favorecido.upper().startswith(("PREF", "MUNICIPIO")))
                if not ibge and uf in UFS_NOMES and eh_escola:
                    item = sem_local.setdefault(uf, {}).setdefault(cnpj, [nome_escola(favorecido), 0.0])
                    item[1] += valor
                    pl = sem_local_planos.setdefault(uf, {}).setdefault(cnpj, {})
                    pl[plano] = pl.get(plano, 0.0) + valor
                    if capital:
                        kc = sem_local_capital.setdefault(uf, {}).setdefault(cnpj, {})
                        kc[plano] = kc.get(plano, 0.0) + valor
                    linhas_pdde += 1
                    continue
                if not ibge or uf not in UFS_NOMES:
                    sem_mun += 1
                    exemplo = (uf, row[c_mun].strip(), row[c_nmun].strip() if c_nmun is not None else "")
                    nao_achados[exemplo] = nao_achados.get(exemplo, 0) + 1
                    continue
                m = resumo.setdefault(uf, {}).setdefault(ibge, {"esc": {}, "pref": 0.0, "pnae": 0.0, "se": 0.0, "pnate": 0.0, "saude": {}, "assist": {}, "edu": {}, "planos": {}, "esc_det": {}, "pdde_k": {}})
                if prog == "edu":
                    if not eh_estadual(favorecido) and "estadual" not in tipo and "federal" not in tipo \
                            and "pessoa fisica" not in tipo:
                        m["edu"][plano] = m["edu"].get(plano, 0.0) + valor
                        acoes_edu[acao] = acoes_edu.get(acao, 0.0) + valor
                    continue
                if prog == "assist":
                    if not eh_estadual(favorecido) and "estadual" not in tipo and "federal" not in tipo \
                            and "pessoa fisica" not in tipo:
                        if "protecao social basica" in acao:
                            cat = "basica"
                        elif "protecao social especial" in acao:
                            cat = "especial"
                        elif any(k in acao for k in ("indice de gestao", "igd", "cadastro unico",
                                                     "identificacao e selecao de publico")):
                            cat = "gestao"
                        else:
                            cat = "outros"
                        m["assist"][cat] = m["assist"].get(cat, 0.0) + valor
                        linhas_assist += 1
                        acoes_assist[acao] = acoes_assist.get(acao, 0.0) + valor
                    continue
                if prog == "saude":
                    if not eh_estadual(favorecido) and "estadual" not in tipo and "federal" not in tipo:
                        if "piso" in acao and "enfermagem" in acao:
                            cat = "enfermagem"
                        elif "atencao primaria" in acao or "atencao basica" in acao:
                            cat = "primaria"
                        elif "media e alta complexidade" in acao:
                            cat = "mac"
                        elif "agentes comunitarios" in acao:
                            cat = "acs"
                        else:
                            cat = "outros"
                        m["saude"][cat] = m["saude"].get(cat, 0.0) + valor
                        linhas_saude += 1
                    continue
                if prog in ("se", "pnate"):
                    if not eh_estadual(favorecido):
                        m[prog] += valor
                        pl = m["planos"].setdefault(prog, {})
                        pl[plano] = pl.get(plano, 0.0) + valor
                    continue
                if prog == "pnae":
                    if not eh_estadual(favorecido):
                        m["pnae"] += valor
                        pl = m["planos"].setdefault("pnae", {})
                        pl[plano] = pl.get(plano, 0.0) + valor
                    linhas_pnae += 1
                    continue
                linhas_pdde += 1
                if not eh_escola:
                    if not eh_estadual(favorecido):
                        m["pref"] += valor
                        pl = m["planos"].setdefault("pdde", {})
                        pl[plano] = pl.get(plano, 0.0) + valor
                        if capital:
                            m["pdde_k"][plano] = m["pdde_k"].get(plano, 0.0) + valor
                    continue
                item = m["esc"].setdefault(cnpj, [nome_escola(favorecido), 0.0])
                item[1] += valor
                pl = m["planos"].setdefault("pdde", {})
                pl[plano] = pl.get(plano, 0.0) + valor
                det = m["esc_det"].setdefault(cnpj, {"p": {}, "k": {}})
                det["p"][plano] = det["p"].get(plano, 0.0) + valor
                if capital:
                    m["pdde_k"][plano] = m["pdde_k"].get(plano, 0.0) + valor
                    det["k"][plano] = det["k"].get(plano, 0.0) + valor
    log(f"   linhas: {linhas_pdde} de PDDE, {linhas_pnae} de merenda e {linhas_saude} de saúde "
        f"({sem_mun} sem município identificado). Coluna de função: {'sim' if c_func is not None else 'não'}.")
    if fora:
        log("   saúde e assistência fora do total (não são fundo a fundo para o município), por modalidade: " +
            "; ".join(f"{k} → {v / 1e6:.1f} mi" for k, v in sorted(fora.items(), key=lambda kv: -kv[1])))
    log("   outros programas da educação: " +
        "; ".join(f"{k[:70]} → {v / 1e6:.1f} mi" for k, v in sorted(acoes_edu.items(), key=lambda kv: -kv[1])[:12]))
    log(f"   assistência social: {linhas_assist} linhas; maiores ações: " +
        "; ".join(f"{k[:70]} → {v / 1e6:.1f} mi" for k, v in sorted(acoes_assist.items(), key=lambda kv: -kv[1])[:6]))
    if nao_achados:
        top = sorted(nao_achados.items(), key=lambda kv: -kv[1])[:6]
        log("   não identificados (UF, código, nome → linhas): " + "; ".join(f"{k} → {v}" for k, v in top))
    if sem_local:
        log(f"   {sum(len(v) for v in sem_local.values())} escolas vieram sem município; serão localizadas pelo CNPJ.")
    for uf in list(resumo.values()):
        for m in uf.values():
            m["pref"] = round(m["pref"], 2)
            m["pnae"] = round(m["pnae"], 2)
            m["se"] = round(m["se"], 2)
            m["pnate"] = round(m["pnate"], 2)
            m["saude"] = {k: round(v, 2) for k, v in m["saude"].items()}
            m["assist"] = {k: round(v, 2) for k, v in m["assist"].items()}
            m["edu"] = {k: round(v, 2) for k, v in m["edu"].items()}
            m["planos"] = {g: {k: round(v, 2) for k, v in d.items()} for g, d in m["planos"].items()}
            m["pdde_k"] = {k: round(v, 2) for k, v in m["pdde_k"].items()}
            m["esc_det"] = {c: {"p": {k: round(v, 2) for k, v in d["p"].items()},
                                "k": {k: round(v, 2) for k, v in d["k"].items()}} for c, d in m["esc_det"].items()}
            for v in m["esc"].values():
                v[1] = round(v[1], 2)
    for itens in sem_local.values():
        for v in itens.values():
            v[1] = round(v[1], 2)
    resumo["_sem_local"] = sem_local
    resumo["_sem_local_planos"] = sem_local_planos
    resumo["_sem_local_capital"] = sem_local_capital
    return resumo


VERSAO_CACHE = "v13"   # mudar este valor obriga o robô a reprocessar todos os meses


def caminho_mensal(ano, mes):
    return os.path.join(PASTA_MENSAL, f"{ano}-{mes:02d}.{VERSAO_CACHE}.json.gz")


def limpar_cache_antigo():
    for nome in os.listdir(PASTA_MENSAL):
        if nome.endswith(".json.gz") and f".{VERSAO_CACHE}." not in nome:
            os.remove(os.path.join(PASTA_MENSAL, nome))


def atualizar_pdde(ufs):
    os.makedirs(PASTA_MENSAL, exist_ok=True)
    limpar_cache_antigo()
    siafi_ibge = mapa_siafi_ibge()
    if not siafi_ibge:
        return
    hoje = date.today()
    meses_ok = {}
    for ano in (hoje.year,):
        for mes in range(1, 13):
            if (ano, mes) >= (hoje.year, hoje.month):   # só meses fechados, como no Tesouro
                break
            destino = caminho_mensal(ano, mes)
            recente = (hoje.year * 12 + hoje.month) - (ano * 12 + mes) <= 2   # meses recentes podem ser revisados
            if os.path.exists(destino) and not recente:
                meses_ok[(ano, mes)] = destino
                continue
            log(f"PDDE: baixando Recursos Transferidos de {mes:02d}/{ano}…")
            with tempfile.TemporaryDirectory() as tmp:
                arq = os.path.join(tmp, "mes.zip")
                if not baixar_arquivo_mes(ano, mes, arq):
                    if os.path.exists(destino):
                        meses_ok[(ano, mes)] = destino
                    continue
                log(f"   arquivo com {os.path.getsize(arq) / 1e6:.0f} MB; lendo…")
                resumo = processar_mes(arq, siafi_ibge)
            if resumo is None:
                continue
            with gzip.open(destino, "wt", encoding="utf-8") as f:
                json.dump(resumo, f, ensure_ascii=False, separators=(",", ":"))
            meses_ok[(ano, mes)] = destino
    if not meses_ok:
        log("PDDE: nenhum mês disponível ainda.")
        return
    meses = sorted(meses_ok)
    ano = meses[-1][0]
    log(f"PDDE: somando {len(meses)} meses de {ano}.")
    total = {}
    mensais = []
    local_cnpj = {}   # cnpj da escola -> (uf, ibge), aprendido nos meses em que veio com município
    for chave in meses:
        with gzip.open(meses_ok[chave], "rt", encoding="utf-8") as f:
            mensal = json.load(f)
        mensais.append(mensal)
        for uf, muns in mensal.items():
            if uf.startswith("_"):
                continue
            for ibge, m in muns.items():
                for cnpj in m["esc"]:
                    local_cnpj[cnpj] = (uf, ibge)
    achados = perdidos = 0
    for mensal in mensais:
        for uf, itens in mensal.get("_sem_local", {}).items():
            for cnpj, (nome, valor) in itens.items():
                destino = local_cnpj.get(cnpj)
                if not destino or destino[0] != uf:
                    perdidos += 1
                    continue
                achados += 1
                m = mensal.setdefault(uf, {}).setdefault(destino[1], {"esc": {}, "pref": 0.0, "pnae": 0.0, "se": 0.0, "pnate": 0.0, "saude": {}, "assist": {}, "edu": {}, "planos": {}, "esc_det": {}, "pdde_k": {}})
                e = m["esc"].setdefault(cnpj, [nome, 0.0])
                e[1] += valor
                pls = mensal.get("_sem_local_planos", {}).get(uf, {}).get(cnpj) or {"Dinheiro Direto na Escola": valor}
                kcs = mensal.get("_sem_local_capital", {}).get(uf, {}).get(cnpj) or {}
                pl = m.setdefault("planos", {}).setdefault("pdde", {})
                det = m.setdefault("esc_det", {}).setdefault(cnpj, {"p": {}, "k": {}})
                pk = m.setdefault("pdde_k", {})
                for k, v in pls.items():
                    pl[k] = pl.get(k, 0.0) + v
                    det["p"][k] = det["p"].get(k, 0.0) + v
                for k, v in kcs.items():
                    pk[k] = pk.get(k, 0.0) + v
                    det["k"][k] = det["k"].get(k, 0.0) + v
    log(f"PDDE: {achados} pagamentos sem município foram localizados pelo CNPJ; {perdidos} ficaram sem localização.")
    for mensal in mensais:
        for uf, muns in mensal.items():
            if uf.startswith("_") or uf not in ufs:
                continue
            for ibge, m in muns.items():
                t = total.setdefault(uf, {}).setdefault(ibge, {"esc": {}, "pref": 0.0, "pnae": 0.0, "se": 0.0, "pnate": 0.0, "saude": {}, "assist": {}, "edu": {}, "planos": {}, "esc_det": {}, "pdde_k": {}})
                t["pref"] += m["pref"]
                t["pnae"] += m["pnae"]
                t["se"] += m.get("se", 0.0)
                t["pnate"] += m.get("pnate", 0.0)
                for k, v in m.get("saude", {}).items():
                    t["saude"][k] = t["saude"].get(k, 0.0) + v
                for k, v in m.get("assist", {}).items():
                    t["assist"][k] = t["assist"].get(k, 0.0) + v
                for k, v in m.get("edu", {}).items():
                    t["edu"][k] = t["edu"].get(k, 0.0) + v
                for g, d in m.get("planos", {}).items():
                    tg = t["planos"].setdefault(g, {})
                    for k, v in d.items():
                        tg[k] = tg.get(k, 0.0) + v
                for cnpj, (nome, valor) in m["esc"].items():
                    e = t["esc"].setdefault(cnpj, [nome, 0.0])
                    e[1] += valor
                for k, v in m.get("pdde_k", {}).items():
                    t["pdde_k"][k] = t["pdde_k"].get(k, 0.0) + v
                for cnpj, d in m.get("esc_det", {}).items():
                    td = t["esc_det"].setdefault(cnpj, {"p": {}, "k": {}})
                    for g in ("p", "k"):
                        for k, v in d[g].items():
                            td[g][k] = td[g].get(k, 0.0) + v
    agora = datetime.now(FUSO_BR).isoformat(timespec="seconds")
    for uf in ufs:
        saida = {"uf": uf, "ano": ano, "mes_inicial": meses[0][1], "mes_final": meses[-1][1],
                 "atualizado_em": agora, "fonte": "Portal da Transparência — Recursos Transferidos",
                 "municipios": {}}
        for ibge, t in total.get(uf, {}).items():
            # Escolas com saldo zero ou negativo no ano (devoluções) ficam fora da lista e do total do PDDE;
            # tiram-se também dos tipos, para a soma dos tipos bater com o total.
            pdde_pl = dict(t["planos"].get("pdde", {}))
            for cnpj, (n, v) in t["esc"].items():
                if v <= 0:
                    for k, x in t["esc_det"].get(cnpj, {"p": {}})["p"].items():
                        pdde_pl[k] = pdde_pl.get(k, 0.0) - x
            if pdde_pl:
                t["planos"]["pdde"] = pdde_pl
            planos = {g: sorted(([k, round(v, 2)] for k, v in d.items() if round(v, 2) > 0), key=lambda x: -x[1])
                      for g, d in t["planos"].items()}
            ordem_pdde = {k: i for i, (k, _) in enumerate(planos.get("pdde", []))}
            escolas = []
            for cnpj, (n, v) in t["esc"].items():
                if v <= 0:
                    continue
                d = t["esc_det"].get(cnpj, {"p": {}, "k": {}})
                tipos = sorted(ordem_pdde[k] for k, x in d["p"].items() if k in ordem_pdde and x > 0)
                escolas.append([polir_nome(n), round(v, 2), round(sum(d["k"].values()), 2), tipos])
            escolas.sort(key=lambda x: -x[1])
            soma_esc = round(sum(x[1] for x in escolas), 2)
            saida["municipios"][ibge] = {
                "pdde_total": round(soma_esc + t["pref"], 2),
                "pdde_escolas_total": soma_esc,
                "pdde_prefeitura": round(t["pref"], 2),
                "pdde_escolas": escolas,
                "pnae": round(t["pnae"], 2),
                "salario_educacao": round(t["se"], 2),
                "transporte_escolar": round(t["pnate"], 2),
                "saude": dict({k: round(v, 2) for k, v in t["saude"].items()},
                              total=round(sum(t["saude"].values()), 2)),
            }
            outros_edu = sorted(([k, round(v, 2)] for k, v in t["edu"].items() if v > 0), key=lambda x: -x[1])
            planos = {g: l for g, l in planos.items() if len(l) > 1 or g == "pdde"}
            if t["pdde_k"]:
                saida["municipios"][ibge]["pdde_capital"] = {k: round(v, 2) for k, v in t["pdde_k"].items() if round(v, 2) > 0}
            if planos:
                saida["municipios"][ibge]["planos"] = planos
            if outros_edu:
                saida["municipios"][ibge]["educacao_outros"] = outros_edu
            if t["assist"]:
                saida["municipios"][ibge]["assistencia"] = dict({k: round(v, 2) for k, v in t["assist"].items()},
                                                                total=round(sum(t["assist"].values()), 2))
            # Mês a mês (de mes_inicial a mes_final), com as mesmas regras dos totais:
            # só as escolas que ficaram com saldo positivo no ano e só os programas com valor positivo.
            kept = {c for c, (n, v) in t["esc"].items() if v > 0}
            edu_ok = {k for k, v in t["edu"].items() if v > 0}
            serie = {k: [] for k in ("pdde", "pnae", "se", "pnate", "saude", "assist", "edu")}
            for doMes in mensais:
                mm = doMes.get(uf, {}).get(ibge)
                if not mm:
                    for k in serie:
                        serie[k].append(0.0)
                    continue
                serie["pdde"].append(round(sum(v for c, (n, v) in mm["esc"].items() if c in kept) + mm["pref"], 2))
                serie["pnae"].append(round(mm["pnae"], 2))
                serie["se"].append(round(mm.get("se", 0.0), 2))
                serie["pnate"].append(round(mm.get("pnate", 0.0), 2))
                serie["saude"].append(round(sum(mm.get("saude", {}).values()), 2))
                serie["assist"].append(round(sum(mm.get("assist", {}).values()), 2))
                serie["edu"].append(round(sum(v for k, v in mm.get("edu", {}).items() if k in edu_ok), 2))
            saida["municipios"][ibge]["mensal"] = {k: [int(x) if x == int(x) else x for x in v] for k, v in serie.items()}
        with open(os.path.join(PASTA_PDDE, f"{uf}.json"), "w", encoding="utf-8") as f:
            json.dump(saida, f, ensure_ascii=False, separators=(",", ":"))
        log(f"PDDE: {uf} — {len(saida['municipios'])} municípios gravados.")

# ----------------------------------------------------------------- PDDE: polimento final dos nomes

_TIPO = (r"(?:Escola|Esc\b|Creche|CMEI|CEMEI|EMEF|EMEI|EMEIEF|Emeief|Emef|Emei|Centro|Colegio|Col[eé]gio|Nucleo|N[uú]cleo|"
         r"Unidade Escolar|Grupo Escolar|Jardim|Instituto|E\.?\s?M\b|E\s?E\b|e e\b|e M\b|C M e I\b)")
_ENTIDADE = (r"(?:Associa|Assoc\b|Conselho|Caixa|Apm|A\s?P\s?M\b|A\s?P\s?P\b|Mestre|Metre|Meste|Pais\b|Uex|Unidade Executora|"
             r"Congrega|Propria|Pr[oó]pria|Funcionarios|Circulo|Comunidade Escolar|E Com\b|Colegiado|Recursos Financeiros|Educadores|Amigos|Appf?\b|Gestor|E Professores|E Func\b|Unid Exec|Cons Esc)")
_CORTE_PREFIXO = re.compile(r"^(?=.*?" + _ENTIDADE + r").*?\b(?:da|do|de|das|dos)\s+(?=" + _TIPO + ")", re.I)
_SUFIXO = re.compile(r"\s*[-–(]\s*(?:Apm|A\s?P\s?M|Uex|Aspas|Associa\w*[^)]*)\b[^)]*\)?\s*$|\s+-\s+[A-Z][a-z]\s*$|\s+-\s+[A-Z][a-z]+\s+-\s+[A-Z][a-z]\s*$", re.I)
_SIGLAS_EXP = [
    (re.compile(r"\bMunicipal e I e F\b"), "Municipal de Educação Infantil e Ensino Fundamental"),
    (re.compile(r"\bMunicipal e F\b"), "Municipal de Ensino Fundamental"),
    (re.compile(r"\bMunicipal e I\b"), "Municipal de Educação Infantil"),
    (re.compile(r"\bC M e I\b"), "Centro Municipal de Educação Infantil"),
    (re.compile(r"\b(\d)\s?(?:G|Grau)\b"), r"\1º Grau"),
    (re.compile(r"\bPre\s?-?\s?Escolar\b", re.I), "Pré-Escolar"),
]
_ACENTOS = {
    "educacao": "Educação", "basica": "Básica", "colegio": "Colégio", "nucleo": "Núcleo", "medio": "Médio",
    "indigena": "Indígena", "pre": "Pré", "joao": "João", "jose": "José", "antonio": "Antônio", "sebastiao": "Sebastião",
    "conceicao": "Conceição", "goncalves": "Gonçalves", "sao": "São", "assuncao": "Assunção", "graca": "Graça",
    "gracas": "Graças", "lucia": "Lúcia", "marcia": "Márcia", "patricia": "Patrícia", "fatima": "Fátima", "inacio": "Inácio",
    "vitoria": "Vitória", "gloria": "Glória", "julia": "Júlia", "cecilia": "Cecília", "emilia": "Emília", "otavio": "Otávio",
    "flavio": "Flávio", "fabio": "Fábio", "claudio": "Cláudio", "rogerio": "Rogério", "sergio": "Sérgio", "mario": "Mário",
    "vinicius": "Vinícius", "lazaro": "Lázaro", "anisio": "Anísio", "cassio": "Cássio", "tancredo": "Tancredo",
    "simoes": "Simões", "guimaraes": "Guimarães", "magalhaes": "Magalhães", "araujo": "Araújo", "conceicão": "Conceição",
    "frei": "Frei", "padre": "Padre", "irma": "Irmã", "crianca": "Criança", "criancas": "Crianças", "integracao": "Integração",
    "esperanca": "Esperança", "uniao": "União", "reuniao": "Reunião", "comunitaria": "Comunitária", "agricola": "Agrícola",
    "tecnica": "Técnica", "politecnica": "Politécnica", "rural": "Rural", "jesus": "Jesus", "mae": "Mãe", "maes": "Mães",
    "irmaos": "Irmãos", "familia": "Família", "patio": "Pátio", "historia": "História", "republica": "República",
    "nossa": "Nossa", "senhora": "Senhora", "cicero": "Cícero", "monica": "Mônica", "angela": "Ângela", "angelo": "Ângelo",
    "helio": "Hélio", "eugenio": "Eugênio", "jeronimo": "Jerônimo", "candido": "Cândido", "acacio": "Acácio",
    "silverio": "Silvério", "pedagogico": "Pedagógico", "ensino": "Ensino", "fundamental": "Fundamental",
    "infancia": "Infância", "rondonia": "Rondônia", "amapa": "Amapá", "para": None, "goias": "Goiás", "piaui": "Piauí",
    "associacao": "Associação", "principe": "Príncipe", "xodo": "Xodó", "vovo": "Vovó", "paraiso": "Paraíso",
    "infancias": "Infâncias", "cristovao": "Cristóvão", "mendonca": "Mendonça", "florencio": "Florêncio", "felix": "Félix",
    "goiania": "Goiânia", "goianesia": "Goianésia", "ceara": "Ceará", "paraiba": "Paraíba", "maranhao": "Maranhão", "parana": "Paraná", "brasilia": "Brasília",
}
_MINUSC = {"da", "de", "do", "das", "dos", "e", "em", "na", "no"}
_SIGLAS_ESCOLA = {"emei", "emef", "emeief", "emeif", "cmei", "cemei", "cei", "caic", "ciep", "apae", "eja", "cieja"}


def _palavra(w, primeira):
    base = w.lower()
    if base in _SIGLAS_ESCOLA:
        return w.upper()
    if w.isupper() and 2 <= len(w) <= 6 and w.lower() not in _MINUSC:
        return w
    if base in _MINUSC and not primeira:
        return base
    if base in _ACENTOS and _ACENTOS[base]:
        return _ACENTOS[base]
    if w.isupper() and len(w) <= 6 and len(w) >= 2 and not re.search(r"[AEIOU]{2}", w):
        return w                        # sigla (CMEI, EMEF…)
    return w[:1].upper() + w[1:]


def polir_nome(nome):
    """Arruma o nome já limpo: tira prefixos de associação/conselho, sufixos de sigla,
    aspas, expande abreviações comuns, põe acentos em palavras frequentes."""
    n = (nome or "").strip()
    original = n
    n = re.sub(r"['\"´`]+", " ", n)                                   # aspas
    n = re.sub(r"\(\s*(?:uex|apm|associa[^)]*)\)\s*,?", " ", n, flags=re.I)
    for _ in range(2):
        novo = _CORTE_PREFIXO.sub("", n)
        if novo == n:
            break
        n = novo
    n = re.sub(r"^(?=.*?" + _ENTIDADE + r")(?:Escola\s+)?.*?\b(?:Escolar\s+)?(?=(?:Escola (?:Municipal|Estadual|de)|Creche|CMEI|CEMEI|EMEF|EMEI|"
               r"Centro (?:Municipal|de Educa)|Colegio|Col[eé]gio)\b)", "", n, count=1, flags=re.I) if not re.match(
               r"(?:Escola (?:Municipal|Estadual|de)|Creche|CMEI|CEMEI|EMEF|EMEI|Centro|Col[eé]gio)\b", n, re.I) else n
    n = re.sub(r"^Escola\s+(?:da|do)\s+(?=" + _TIPO + ")", "", n, flags=re.I)
    n = re.sub(r"^(?:Escola\s+)?Caixa Escolar?\s+", "", n, flags=re.I)
    n = re.sub(r"^(?:Escola\s+)?E Amigos dos Excepcionais\b", "APAE", n, flags=re.I)
    if re.fullmatch(r"(?:Escola\s+)?(?:A\s?P\s?M|Apm|Associacao de Pais e Mestres)(?:\s*-\s*Apm)?", n, flags=re.I):
        return "Associação de Pais e Mestres (APM)"
    n = re.sub(r"^(?:Escola\s+)?(?:A\s?P\s?M|Apm|Uex)\s+(?:da\s+|do\s+)?", "", n, flags=re.I)
    n = _SUFIXO.sub("", n)
    n = re.sub(r"\s*-\s*Apm\w*\s*$", "", n, flags=re.I)
    for rx, rep in _SIGLAS_EXP:
        n = rx.sub(rep, n)
    n = re.sub(r"^(?:Escola\s+)?E\s?M e F\b", "Escola Municipal de Ensino Fundamental", n, flags=re.I)
    n = re.sub(r"^E\s?M\b\.?\s*", "Escola Municipal ", n)
    n = re.sub(r"^(?:e e|E E|EE)\b\.?\s*", "Escola Estadual ", n)
    n = re.sub(r"^Esc\.?\s+", "Escola ", n)
    n = re.sub(r"\bEscola Mun\.?\b", "Escola Municipal", n)
    n = re.sub(r"^(CMEI|CEMEI|EMEF|EMEI|EMEIEF)\s*-\s*", r"\1 ", n, flags=re.I)
    n = re.sub(r"^APAE\s*-\s*APAE\b", "APAE", n, flags=re.I)
    n = re.sub(r"^((?:Escola|Centro) Municipal de [^-]+?)\s*-\s*(?:EMEIEF|EMEF|EMEI|CMEI|CEMEI)\s+", r"\1 ", n, flags=re.I)
    n = re.sub(r"^Escola\s+(?=(?:Escola|Creche|CMEI|CEMEI|EMEF|EMEI|EMEIEF|Centro|Col[eé]gio|N[uú]cleo|Unidade Escolar|"
               r"Grupo Escolar|Instituto|Jardim de Inf)\b)", "", n, flags=re.I)
    n = re.sub(r"\s+", " ", n).strip(" ,.-")
    partes = re.split(r"(\s+|-|\(|\)|/)", n)
    saida, primeira = [], True
    for p in partes:
        if p and re.match(r"\w", p):
            saida.append(_palavra(p, primeira))
            primeira = False
        else:
            saida.append(p)
    n = "".join(saida)
    n = re.sub(r"\((\w{2,8})\)", lambda m: "(" + m.group(1).upper() + ")" if not re.search(r"[aeiou]{2}", m.group(1).lower()) else m.group(0), n)
    if len(n) < 4 or not re.search(r"[A-Za-zÀ-ú]{3}", n):
        return original
    if not re.match(r"(Escola|Creche|CMEI|CEMEI|EMEF|EMEI|EMEIEF|Emeief|Centro|Colégio|Núcleo|Unidade|Grupo|Instituto|Jardim|"
                    r"Associação|Apae|APAE|CEI|CAIC|Ciep|CIEP|Casa|Lar|Educandário|Instituição|Projeto|Sociedade|Fundação|Obra)", n):
        n = "Escola " + n
    return n


# ----------------------------------------------------------------- Fundeb: matrículas (FNDE)

INDICE_MATRICULAS = ("https://www.gov.br/fnde/pt-br/acesso-a-informacao/acoes-e-programas/financiamento/"
                     "fundeb/matriculas-da-educacao-basica-1")
RESERVA_MATRICULAS = ("https://www.gov.br/fnde/pt-br/acesso-a-informacao/acoes-e-programas/financiamento/fundeb/"
                      "matriculas-da-educacao-basica/2026-com-base-na-portaria-interministerial-no-11-de-28-08-2026-1/"
                      "1-matriculas-coeficientes-e-estimativas-de-receita-do-fundeb-2026.xlsx/@@download/file")
PASTA_FUNDEB = os.path.join(PASTA, "fundeb")


def baixar_bytes(url, tempo=120):
    cab = {"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) RepasseAberto/1.0", "Accept": "*/*"}
    for tentativa in range(1, 4):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers=cab), timeout=tempo) as r:
                return r.read()
        except Exception as e:
            log(f"   falha ao baixar ({e.__class__.__name__}), tentativa {tentativa}/3")
            time.sleep(8 * tentativa)
    return None


def achar_planilha_matriculas():
    """Procura no site do FNDE a planilha mais recente de matrículas do Fundeb.
    Devolve (url, descrição da portaria)."""
    html = baixar_bytes(INDICE_MATRICULAS)
    if html:
        html = html.decode("utf-8", "ignore")
        ano_atual = datetime.now(FUSO_BR).year
        paginas = set(re.findall(r'href="([^"]*/matriculas-da-educacao-basica/(\d{4})-com-base-na-portaria[^"]*)"', html))
        candidatas = []
        for link, ano in paginas:
            if int(ano) > ano_atual:
                continue
            d = re.search(r"de-(\d{1,2})-(\d{1,2})-(\d{4})", link)
            data_portaria = (int(d.group(3)), int(d.group(2)), int(d.group(1))) if d else (0, 0, 0)
            candidatas.append(((int(ano), data_portaria), link))
        for _, link in sorted(candidatas, reverse=True)[:3]:
            pagina = baixar_bytes(urllib.parse.urljoin(INDICE_MATRICULAS, link))
            if not pagina:
                continue
            pagina = pagina.decode("utf-8", "ignore")
            m = re.search(r'href="([^"]*1-matriculas-coeficientes[^"]*?\.xlsx)(?:/@@download/file)?"', pagina)
            if m:
                url = urllib.parse.urljoin(INDICE_MATRICULAS, m.group(1)) + "/@@download/file"
                nome = re.search(r"(\d{4}-com-base[^/]*)", link)
                return url, (nome.group(1) if nome else link)
    log("Fundeb: não achei a página do FNDE; usando o endereço conhecido da planilha.")
    return RESERVA_MATRICULAS, "2026-com-base-na-portaria-interministerial-no-11-de-28-08-2026"


def ler_xlsx(conteudo):
    """Lê a primeira aba de um .xlsx (sem bibliotecas extras). Devolve lista de linhas (listas)."""
    z = zipfile.ZipFile(io.BytesIO(conteudo))
    textos = []
    if "xl/sharedStrings.xml" in z.namelist():
        ss = z.read("xl/sharedStrings.xml").decode("utf-8")
        for si in re.findall(r"<si>(.*?)</si>", ss, re.S):
            textos.append(unescape(re.sub(r"<[^>]+>", "", "".join(re.findall(r"<t[^>]*>(.*?)</t>", si, re.S)))))
    aba = sorted(n for n in z.namelist() if n.startswith("xl/worksheets/sheet"))[0]
    xml = z.read(aba).decode("utf-8")
    linhas = []
    for corpo in re.findall(r"<row[^>]*>(.*?)</row>", xml, re.S):
        linha = {}
        for ref, attrs, interno in re.findall(r'<c r="([A-Z]+)\d+"([^>]*?)(?:/>|>(.*?)</c>)', corpo, re.S):
            v = re.search(r"<v>(.*?)</v>", interno or "", re.S)
            if 't="s"' in attrs and v:
                val = textos[int(v.group(1))]
            elif 't="inlineStr"' in attrs:
                val = unescape(re.sub(r"<[^>]+>", "", interno or ""))
            else:
                val = v.group(1) if v else ""
            col = 0
            for ch in ref:
                col = col * 26 + ord(ch) - 64
            linha[col - 1] = val
        if linha:
            linhas.append([linha.get(i, "") for i in range(max(linha) + 1)])
    return linhas


def atualizar_fundeb(ufs):
    """Grava dados/fundeb/UF.json com as matrículas da rede de cada município consideradas
    no Fundeb e a receita prevista no ano (planilha oficial do FNDE)."""
    log("===== Fundeb: matrículas do FNDE =====")
    url, portaria = achar_planilha_matriculas()
    log(f"Fundeb: planilha {portaria}")
    conteudo = baixar_bytes(url, tempo=300)
    if not conteudo or not zipfile.is_zipfile(io.BytesIO(conteudo)):
        log("Fundeb: não consegui baixar a planilha do FNDE. Os dados antigos foram mantidos.")
        return
    linhas = ler_xlsx(conteudo)
    cab_i = next((i for i, l in enumerate(linhas[:10]) if any(normalizar(c) == "codigo ibge" for c in l)), None)
    if cab_i is None:
        log("Fundeb: a planilha mudou de formato (sem coluna 'Código IBGE'). Nada foi alterado.")
        return
    cab = [normalizar(c).replace("\n", " ") for c in linhas[cab_i]]

    def col(*palavras):
        for i, c in enumerate(cab):
            if all(p in c for p in palavras):
                return i
        return None

    c_ibge, c_mat, c_rec = col("codigo ibge"), col("matriculas totais"), col("total das receitas")
    c_vaaf, c_vaat, c_vaar = col("vaaf"), col("vaat"), col("vaar")
    etapa_cols = {}
    for i, c in enumerate(cab):
        if c_mat is not None and i >= c_mat:
            break
        if c.startswith("educacao especial") or c.startswith("atendimento educacional") or c.startswith("educacao bilingue"):
            etapa_cols[i] = "especial"
        elif c.startswith("creche"):
            etapa_cols[i] = "creche"
        elif c.startswith("pre-escola") or c.startswith("pre escola"):
            etapa_cols[i] = "pre_escola"
        elif c.startswith("ensino fundamental") or c.startswith("anos iniciais") or c.startswith("anos finais"):
            etapa_cols[i] = "fundamental"
        elif c.startswith("ensino medio"):
            etapa_cols[i] = "medio"
        elif c.startswith("eja"):
            etapa_cols[i] = "eja"
    log(f"Fundeb: {len(etapa_cols)} colunas de etapas reconhecidas.")
    if c_mat is None:
        log("Fundeb: coluna 'Matrículas Totais' não encontrada. Nada foi alterado.")
        return
    ano = re.match(r"(\d{4})", portaria)
    ano = int(ano.group(1)) if ano else datetime.now(FUSO_BR).year
    por_uf = {}
    for l in linhas[cab_i + 1:]:
        if len(l) <= max(c_ibge, c_mat):
            continue
        cod = str(l[c_ibge]).split(".")[0].strip()
        if len(cod) != 7 or not cod.isdigit():
            continue          # linhas dos estados (código de 2 dígitos) ficam de fora
        uf = UF_POR_CODIGO.get(cod[:2])
        try:
            mat = int(round(float(l[c_mat] or 0)))
            rec = round(float(l[c_rec] or 0), 2) if c_rec is not None and c_rec < len(l) else None
        except ValueError:
            continue
        item = {"matriculas": mat, "receita_prevista": rec}
        etapas = {}
        for i, nome_e in etapa_cols.items():
            if i < len(l):
                try:
                    etapas[nome_e] = etapas.get(nome_e, 0) + int(round(float(l[i] or 0)))
                except ValueError:
                    pass
        if etapas:
            item["etapas"] = {k: v for k, v in etapas.items() if v}
        for nome_c, c in (("vaaf", c_vaaf), ("vaat", c_vaat), ("vaar", c_vaar)):
            if c is not None and c < len(l):
                try:
                    item[nome_c] = round(float(l[c] or 0), 2)
                except ValueError:
                    pass
        por_uf.setdefault(uf, {})[cod] = item
    os.makedirs(PASTA_FUNDEB, exist_ok=True)
    agora = datetime.now(FUSO_BR).isoformat(timespec="seconds")
    total = 0
    for uf in ufs:
        ms = por_uf.get(uf)
        if not ms:
            log(f"Fundeb {uf}: nenhum município na planilha.")
            continue
        total += len(ms)
        with open(os.path.join(PASTA_FUNDEB, uf + ".json"), "w", encoding="utf-8") as f:
            json.dump({"uf": uf, "ano": ano, "portaria": portaria, "atualizado_em": agora,
                       "fonte": "FNDE — Matrículas, coeficientes e estimativas de receita do Fundeb",
                       "url": url, "municipios": ms}, f, ensure_ascii=False, separators=(",", ":"))
    log(f"Fundeb: matrículas gravadas para {total} municípios.")


# ----------------------------------------------------------------- Convênios (Portal da Transparência)

DOWNLOAD_CONVENIOS = "https://portaldatransparencia.gov.br/download-de-dados/convenios/{data}"
PASTA_CONVENIOS = os.path.join(PASTA, "convenios")


def _data_br(t):
    t = (t or "").strip()
    m = re.match(r"(\d{2})/(\d{2})/(\d{4})", t)
    if m:
        return f"{m.group(3)}-{m.group(2)}-{m.group(1)}"
    m = re.match(r"(\d{4})-(\d{2})-(\d{2})", t)
    return m.group(0) if m else ""


def atualizar_convenios(ufs):
    """Grava dados/convenios/UF.json com os convênios federais de cada município
    (em execução ou encerrados nos últimos 12 meses), a partir do arquivo diário do Portal."""
    log("===== Convênios: Portal da Transparência =====")
    destino = os.path.join(tempfile.gettempdir(), "convenios.zip")
    hoje = datetime.now(FUSO_BR).date()
    baixou = None
    for atras in range(0, 45):
        dia = hoje - timedelta(days=atras)
        url = DOWNLOAD_CONVENIOS.format(data=dia.strftime("%Y%m%d"))
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) RepasseAberto/1.0"})
            with urllib.request.urlopen(req, timeout=600) as r, open(destino, "wb") as f:
                while True:
                    bloco = r.read(1 << 20)
                    if not bloco:
                        break
                    f.write(bloco)
            if zipfile.is_zipfile(destino):
                baixou = dia
                break
        except Exception as e:
            log(f"   {dia:%d/%m/%Y}: indisponível ({e.__class__.__name__}).")
    if not baixou:
        log("Convênios: não consegui baixar o arquivo do Portal. Os dados antigos foram mantidos.")
        return
    log(f"Convênios: arquivo de {baixou:%d/%m/%Y} ({os.path.getsize(destino) // (1 << 20)} MB).")
    siafi_ibge = mapa_siafi_ibge()
    limite = (hoje - timedelta(days=365)).isoformat()
    por_uf = {}
    lidas = usadas = 0
    with zipfile.ZipFile(destino) as z:
        nomes = [n for n in z.namelist() if n.lower().endswith(".csv")]
        log(f"Convênios: arquivos no ZIP: {nomes}")
        nome_csv = next((n for n in nomes if "convenio" in normalizar(n) and "parcela" not in normalizar(n)), nomes[0] if nomes else None)
        if not nome_csv:
            log("Convênios: ZIP sem CSV.")
            return
        with z.open(nome_csv) as bruto:
            leitor = csv.reader(io.TextIOWrapper(bruto, encoding="latin-1", newline=""), delimiter=";", quotechar='"')
            cab = next(leitor)
            log(f"Convênios: colunas: {cab}")
            c_uf = coluna(cab, "uf")
            c_mun = coluna(cab, "municipio", "siafi")
            c_nmun = coluna(cab, "nome", "municipio")
            c_sit = coluna(cab, "situacao")
            c_obj = coluna(cab, "objeto")
            c_org = coluna(cab, "nome", "orgao", "superior")
            if c_org is None:
                c_org = coluna(cab, "nome", "orgao")
            c_conv = coluna(cab, "nome", "convenente")
            c_valor = next((i for i, n in enumerate(cab) if normalizar(n) in ("valor convenio", "valor do convenio", "valor celebrado")), None)
            if c_valor is None:
                c_valor = coluna(cab, "valor", "convenio")
            c_lib = coluna(cab, "valor", "liberado")
            c_fim = coluna(cab, "final", "vigencia") or coluna(cab, "fim", "vigencia")
            c_num = coluna(cab, "numero", "convenio")
            obrig = (c_uf, c_mun, c_obj, c_valor)
            if None in obrig:
                log("Convênios: colunas inesperadas; nada foi alterado.")
                return
            for row in leitor:
                lidas += 1
                if len(row) <= max(i for i in obrig):
                    continue
                uf = row[c_uf].strip().upper()
                if uf not in ufs:
                    continue
                ibge = None
                try:
                    ibge = siafi_ibge.get(int(row[c_mun]))
                except ValueError:
                    pass
                if not ibge and c_nmun is not None:
                    ibge = siafi_ibge.get((uf, normalizar(row[c_nmun]).replace("-", " ").replace("'", " ")))
                if not ibge:
                    continue
                sit = row[c_sit].strip() if c_sit is not None else ""
                fim = _data_br(row[c_fim]) if c_fim is not None else ""
                em_exec = "execu" in normalizar(sit)
                if not em_exec and (not fim or fim < limite):
                    continue
                valor = numero(row[c_valor])
                lib = numero(row[c_lib]) if c_lib is not None else 0.0
                if valor <= 0:
                    continue
                objeto = re.sub(r"\s+", " ", row[c_obj]).strip()
                if len(objeto) > 220:
                    objeto = objeto[:217].rstrip() + "…"
                orgao = row[c_org].strip().title() if c_org is not None else ""
                conv = row[c_conv].strip() if c_conv is not None else ""
                if re.search(r"MUNIC[IÍ]PIO|PREFEITURA", conv.upper()):
                    conv = ""     # a própria prefeitura: não precisa repetir
                conv = conv.title()
                usadas += 1
                m = por_uf.setdefault(uf, {}).setdefault(ibge, {"lista": []})
                m["lista"].append([objeto, orgao, round(valor, 2), round(lib, 2), sit.capitalize(), fim, conv,
                                   row[c_num].strip() if c_num is not None else ""])
    log(f"Convênios: {lidas} linhas lidas, {usadas} convênios usados.")
    os.makedirs(PASTA_CONVENIOS, exist_ok=True)
    agora = datetime.now(FUSO_BR).isoformat(timespec="seconds")
    for uf in ufs:
        ms = por_uf.get(uf, {})
        saida = {}
        for ibge, m in ms.items():
            lista = sorted(m["lista"], key=lambda x: -x[2])
            em_exec = [x for x in lista if "execu" in normalizar(x[4])]
            saida[ibge] = {
                "qtd": len(lista), "qtd_execucao": len(em_exec),
                "valor": round(sum(x[2] for x in lista), 2), "liberado": round(sum(x[3] for x in lista), 2),
                "lista": lista[:40],
            }
        with open(os.path.join(PASTA_CONVENIOS, uf + ".json"), "w", encoding="utf-8") as f:
            json.dump({"uf": uf, "arquivo_de": baixou.isoformat(), "atualizado_em": agora,
                       "fonte": "Portal da Transparência — Convênios", "municipios": saida},
                      f, ensure_ascii=False, separators=(",", ":"))
    try:
        os.remove(destino)
    except OSError:
        pass


# ----------------------------------------------------------------- Repasses estaduais (Siconfi / Tesouro)

SICONFI_MSC = "https://apidatalake.tesouro.gov.br/ords/siconfi/tt/msc_orcamentaria"
PASTA_ESTADUAIS = os.path.join(PASTA, "estaduais")
ESTADUAIS_MINUTOS = 170      # tempo máximo por execução; o que faltar fica para a próxima semana
ESTADUAIS_PARALELO = 4       # consultas simultâneas (o Siconfi é público; não exagerar)
CATEGORIAS_ESTADO = ("icms", "ipva", "ipi", "cide", "royalties", "saude", "educacao", "assistencia", "outros")
COM_DETALHE = ("saude", "educacao", "assistencia", "outros")
VERSAO_ESTADUAIS = 2         # muda quando o formato gravado muda (força nova consulta)


def codigo_fonte(fonte):
    f = str(fonte or "")
    try:
        return int(f[1:4]) if len(f) >= 4 else -1
    except ValueError:
        return -1


def categoria_estado(natureza, fonte):
    """Classifica uma receita vinda do estado (naturezas 1.7.2 e 2.4.2) pela natureza
    e pela fonte de recursos padronizada (Portaria STN 710/2021)."""
    n, f = str(natureza or ""), str(fonte or "")
    if n.startswith("172150"):
        return "icms"
    if n.startswith("172151"):
        return "ipva"
    if n.startswith("172152"):
        return "ipi"
    if n.startswith("172153"):
        return "cide"
    cod = codigo_fonte(f)
    if n.startswith("1722") or cod == 705:
        return "royalties"
    if 600 <= cod <= 659:
        return "saude"
    if 660 <= cod <= 669:
        return "assistencia"
    if 540 <= cod <= 599:
        return "educacao"
    return "outros"


def detalhe_estado(natureza, fonte):
    """Tipo do repasse dentro da categoria, pela fonte de recursos (Portaria STN 710/2021)."""
    n, cod = str(natureza or ""), codigo_fonte(fonte)
    if cod == 710:
        return "especial"          # transferência especial dos estados (sem convênio)
    if n.startswith("2"):
        return "obras"             # receita de capital: obras e equipamentos
    if cod in (571, 575, 632, 636, 665, 701):
        return "convenios"
    if cod == 621:
        return "sus"               # fundo a fundo do SUS estadual
    if cod == 661:
        return "feas"              # fundo estadual de assistência social
    if cod == 576:
        return "programas"         # programas estaduais de educação
    return "outros"


def msc_estado(ibge, ano, mes):
    """Receitas recebidas do estado de janeiro até o mês pedido (saldo acumulado da Matriz de
    Saldos Contábeis que a prefeitura envia ao Tesouro). Devolve dict, {} se a prefeitura ainda
    não enviou esse mês, ou None se o Siconfi não respondeu."""
    soma = {c: 0.0 for c in CATEGORIAS_ESTADO}
    det = {c: {} for c in COM_DETALHE}
    uniao = {"assistencia": 0.0, "enfermagem": 0.0}
    achou = False
    offset = 0
    for _ in range(10):
        url = (f"{SICONFI_MSC}?id_ente={ibge}&an_referencia={ano}&me_referencia={mes}"
               f"&co_tipo_matriz=MSCC&classe_conta=6&id_tv=ending_balance&offset={offset}")
        resp = baixar_json(url, tentativas=3, tempo=120)
        if not isinstance(resp, dict):
            return None
        itens = resp.get("items") or []
        if itens:
            achou = True
        for i in itens:
            if str(i.get("conta_contabil")) != "621200000":
                continue
            nat = str(i.get("natureza_receita") or "")
            fonte = i.get("fonte_recursos")
            if nat.startswith("171") or nat.startswith("241"):
                # dois repasses da União guardados para uso futuro no extrato federal
                cod = codigo_fonte(fonte)
                if nat.startswith("1716") or cod == 660:
                    uniao["assistencia"] += numero(i.get("valor"))
                elif cod == 605:
                    uniao["enfermagem"] += numero(i.get("valor"))
                continue
            if not (nat.startswith("172") or nat.startswith("242")):
                continue
            cat = categoria_estado(nat, fonte)
            soma[cat] += numero(i.get("valor"))
            if cat in det:
                k = detalhe_estado(nat, fonte)
                det[cat][k] = det[cat].get(k, 0.0) + numero(i.get("valor"))
        if not resp.get("hasMore"):
            break
        offset += len(itens) or 5000
    if not achou:
        return {}
    v = {c: round(x, 2) for c, x in soma.items() if abs(x) >= 0.005}
    d = {}
    for c, partes in det.items():
        p = {k: round(x, 2) for k, x in partes.items() if abs(x) >= 0.005}
        if p:
            d[c] = p
    u = {k: round(x, 2) for k, x in uniao.items() if abs(x) >= 0.005}
    return {"v": v, "d": d, "u": u}


def meses_a_tentar(anterior, hoje):
    """Meses a consultar, do mais novo para o mais antigo, parando no que já temos."""
    ultimo = (hoje.year, hoje.month - 1) if hoje.month > 1 else (hoje.year - 1, 12)
    tem = (anterior["ano"], anterior["mes"]) if anterior and anterior.get("ver") == VERSAO_ESTADUAIS else None
    lista = []
    a, m = ultimo
    while len(lista) < (4 if tem else 6):
        if tem and (a, m) <= tem:
            break
        lista.append((a, m))
        a, m = (a, m - 1) if m > 1 else (a - 1, 12)
    return lista


def atualizar_estaduais(ufs, municipios):
    """Grava dados/estaduais/UF.json com os repasses do estado para cada município
    (ICMS, IPVA, IPI-Exportação, CIDE, saúde, educação, assistência social e outros),
    somados de janeiro até o último mês enviado pela prefeitura ao Siconfi."""
    from concurrent.futures import ThreadPoolExecutor
    log("===== Repasses estaduais: Siconfi (Tesouro Nacional) =====")
    os.makedirs(PASTA_ESTADUAIS, exist_ok=True)
    inicio = time.time()
    hoje = datetime.now(FUSO_BR).date()
    total_consultas = [0]
    falhas_seguidas = [0]

    def um(m, anterior):
        if time.time() - inicio > ESTADUAIS_MINUTOS * 60 or falhas_seguidas[0] >= 40:
            return anterior
        for ano, mes in meses_a_tentar(anterior, hoje):
            total_consultas[0] += 1
            r = msc_estado(m["id"], ano, mes)
            if r is None:
                falhas_seguidas[0] += 1
                return anterior
            falhas_seguidas[0] = 0
            if r and r["v"]:
                novo = {"ano": ano, "mes": mes, "ver": VERSAO_ESTADUAIS, "v": r["v"], "total": round(sum(r["v"].values()), 2)}
                if r["d"]:
                    novo["d"] = r["d"]
                if r["u"]:
                    novo["u"] = r["u"]
                return novo
        return anterior

    for uf in ufs:
        if time.time() - inicio > ESTADUAIS_MINUTOS * 60:
            log("Estaduais: tempo esgotado nesta execução; o restante fica para a próxima.")
            break
        if falhas_seguidas[0] >= 40:
            log("Estaduais: o Siconfi parou de responder; os dados antigos foram mantidos.")
            break
        caminho = os.path.join(PASTA_ESTADUAIS, uf + ".json")
        try:
            with open(caminho, encoding="utf-8") as f:
                antigos = json.load(f).get("municipios", {})
        except Exception:
            antigos = {}
        lista = municipios.get(uf, [])
        lista = sorted(lista, key=lambda m: (antigos.get(m["id"], {}).get("ano", 0), antigos.get(m["id"], {}).get("mes", 0)))
        with ThreadPoolExecutor(max_workers=ESTADUAIS_PARALELO) as ex:
            res = list(ex.map(lambda m: (m["id"], um(m, antigos.get(m["id"]))), lista))
        saida = {i: d for i, d in res if d}
        novos = sum(1 for i, d in res if d and d != antigos.get(i))
        with open(caminho, "w", encoding="utf-8") as f:
            json.dump({"uf": uf, "atualizado_em": datetime.now(FUSO_BR).isoformat(timespec="seconds"),
                       "fonte": "Tesouro Nacional — Siconfi (Matriz de Saldos Contábeis enviada pelas prefeituras)",
                       "municipios": saida}, f, ensure_ascii=False, separators=(",", ":"))
        log(f"Estaduais {uf}: {len(saida)} de {len(lista)} municípios com dados ({novos} atualizados).")
    log(f"Estaduais: {total_consultas[0]} consultas em {int((time.time() - inicio) / 60)} min.")


# ----------------------------------------------------------------- principal


# ----------------------------------------------------------------- PDDE Info (FNDE): escola por escola
PDDEINFO = "https://www.fnde.gov.br/pddeinfo/pddeinfo/escola/consultar/ano/{ano}/co_escola//cnpj//co_esfera_adm/{esfera}/sg_uf/{uf}/co_municipio_fnde/{mun}/consultar/Consultar/limit/100/page/{pag}"


def _texto_html(h):
    return unescape(re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", h))).strip()


def _valor_br(t):
    t = (t or "").strip().replace(".", "").replace(",", ".")
    try:
        return float(t)
    except ValueError:
        return 0.0


_SIGLAS_ESC = {"EMEF", "EMEI", "EMEIEF", "EMEB", "EE", "ETEC", "CMEI", "CEMEI", "CEI", "CEU", "EEEF", "EEEM", "EEF",
               "EM", "EMEFM", "CE", "CIEP", "APAE", "EJA", "SESI", "SENAI", "FATEC", "CEEJA", "II", "III", "IV", "VI"}
_TITULOS = {"PROFESSOR", "PROFESSORA", "PROF", "PROFA", "VEREADOR", "VEREADORA", "DOUTOR", "DOUTORA", "DR", "DRA", "DONA",
            "PADRE", "IRMA", "MONSENHOR", "PREFEITO", "PREFEITA", "DEPUTADO", "CORONEL", "MAESTRO", "PASTOR"}
_LIGA = {"DA", "DE", "DO", "DAS", "DOS", "E"}


def nome_fnde(n):
    """'JOSE CARLOS DE FREITAS VEREADOR EMEF' -> 'EMEF Vereador Jose Carlos de Freitas'."""
    p = (n or "").split()
    if not p:
        return n
    frente = []
    while len(p) > 1 and p[-1].upper() in (_SIGLAS_ESC - {"II", "III", "IV", "VI"}) and p[-1].upper() not in ("EJA",):
        frente.insert(0, p.pop())
    while len(p) > 1 and p[-1].upper().strip(".") in _TITULOS:
        frente.append(p.pop())
    p = frente + p
    out = []
    for i, w in enumerate(p):
        u = w.upper()
        if u in _SIGLAS_ESC:
            out.append(u)
        elif i > 0 and u in _LIGA:
            out.append(w.lower())
        else:
            out.append("-".join(x[:1].upper() + x[1:].lower() for x in w.split("-")))
    return " ".join(out)


def ler_pddeinfo(html):
    """Lê a página de consulta por escola do PDDE Info. Devolve (escolas, total_itens).
    Cada escola: [nome, inep, cnpj_uex, custeio_pago, capital_pago, total_pago, data_ultimo_pagamento, tipos]."""
    m = re.search(r"de\s+(\d+)\s+itens", html)
    total_itens = int(m.group(1)) if m else None
    escolas = []
    partes = html.split('id="escola-details-')[1:]
    for parte in partes:
        inep = re.match(r"(\d+)", parte)
        inep = inep.group(1) if inep else ""
        ident = re.search(r"Identifica\w*?:\s*</span>\s*<span[^>]*>([^<]+)</span>", parte)
        nome = unescape(ident.group(1)).strip() if ident else ""
        nome = nome_fnde(re.sub(r"\s*-\s*\d{6,}\s*$", "", nome))
        cnpj = ""
        i_uex = parte.find("Unidade Executora Pr")
        if i_uex >= 0:
            fim = parte.find("Entidade Executora", i_uex + 30)
            trecho = parte[i_uex: fim if fim > 0 else i_uex + 6000]
            mc = re.search(r"CNPJ:\s*</span>\s*<span[^>]*>\s*([\d./-]{14,18})", trecho)
            cnpj = mc.group(1) if mc else ""
        custeio = capital = total = 0.0
        datas, tipos = [], []
        for tab in re.findall(r"<table.*?</table>", parte, flags=re.S):
            cab = [_texto_html(x) for x in re.findall(r"<th[^>]*>(.*?)</th>", tab, flags=re.S)]
            if not cab or "Vl Pago Custeio" not in cab:
                continue
            i_c, i_k = cab.index("Vl Pago Custeio"), cab.index("Vl Pago Capital")
            i_t = next((i for i, c in enumerate(cab) if c.startswith("Valor Pago Total")), None)
            i_d = next((i for i, c in enumerate(cab) if c.startswith("Data")), None)
            for linha in re.findall(r"<tr[^>]*>(.*?)</tr>", tab, flags=re.S):
                cel = [_texto_html(x) for x in re.findall(r"<td[^>]*>(.*?)</td>", linha, flags=re.S)]
                if len(cel) <= i_k:
                    continue
                if cab[0].startswith("Filtro"):
                    if cel[0].upper().startswith("TOTAL GERAL"):
                        custeio, capital = _valor_br(cel[i_c]), _valor_br(cel[i_k])
                        total = _valor_br(cel[i_t]) if i_t is not None and i_t < len(cel) else custeio + capital
                    continue
                pago = _valor_br(cel[i_t]) if i_t is not None and i_t < len(cel) else 0
                if pago > 0 and not re.match(r"(?i)(sub)?total", cel[0]):
                    tp = re.sub(r"(?i)\s*-\s*(?:P\d+|\d+\s*[ªaº°]?\s*parcela)\s*$", "", cel[0]).strip()
                    if tp and tp not in tipos:
                        tipos.append(tp)
                if i_d is not None and i_d < len(cel):
                    md = re.match(r"(\d{2})/(\d{2})/(\d{4})", cel[i_d])
                    if md and pago > 0:
                        datas.append(f"{md.group(3)}-{md.group(2)}-{md.group(1)}")
        if nome:
            escolas.append([nome, inep, cnpj, round(custeio, 2), round(capital, 2), round(total, 2), max(datas) if datas else "", tipos])
    return escolas, total_itens


def codigos_pddeinfo(uf):
    """O PDDE Info usa o código de município do FNDE, que nem sempre é o do IBGE.
    Devolve {ibge7: codigo_fnde}, casando pelo nome da cidade."""
    url = "https://www.fnde.gov.br/pddeinfo/pddeinfo/corp/get-municipio?sg_uf=" + uf
    bruto = baixar_bytes(url, tempo=90)
    try:
        lista = json.loads(bruto.decode("utf-8-sig"))
    except Exception:
        log(f"PDDE Info: {uf} — lista de códigos do FNDE indisponível; usando o código do IBGE.")
        return {}
    def chave(nome):
        return re.sub(r"[^a-z0-9]", "", normalizar(nome))
    por_nome = {chave(x.get("NO_MUNICIPIO")): str(x.get("CO_MUNICIPIO_FNDE")) for x in lista}
    saida, sem = {}, []
    try:
        with open(os.path.join(PASTA, "municipios.json"), encoding="utf-8") as f:
            todos = [m for m in json.load(f)["municipios"] if m[2] == uf]
    except Exception:
        return {}
    exatos = {}
    for ibge, nome, sigla in todos:
        cod = por_nome.get(chave(nome)) or por_nome.get(chave(re.sub(r"\s*\(.*\)", "", nome)))
        if cod:
            exatos[ibge] = cod
    usados = set(exatos.values())
    livres = [k for k, v in por_nome.items() if v not in usados]
    for ibge, nome, sigla in todos:
        cod = exatos.get(ibge)
        if not cod:   # grafias diferentes (Brodowski/Brodosqui…), só entre os nomes que sobraram
            parecido = difflib.get_close_matches(chave(nome), livres, n=1, cutoff=0.75)
            cod = por_nome[parecido[0]] if parecido else None
        if cod:
            saida[ibge] = cod
        else:
            sem.append(nome)
    if sem:
        log(f"PDDE Info: {uf} — {len(sem)} cidades sem código do FNDE pelo nome: {', '.join(sem[:10])}")
    return saida


def atualizar_pddeinfo(ufs):
    """Grava dados/pddeinfo/UF.json com o PDDE de cada escola (municipais e estaduais) segundo o
    PDDE Info do FNDE: CNPJ da unidade executora, custeio e capital pagos e data do último pagamento."""
    log("===== PDDE Info (FNDE): escola por escola =====")
    pasta = os.path.join(PASTA, "pddeinfo")
    os.makedirs(pasta, exist_ok=True)
    hoje = datetime.now(FUSO_BR)
    ano = hoje.year
    so_muns = {m.strip() for m in (os.environ.get("MUNS") or "").split(",") if m.strip()}
    for uf in ufs:
        if uf == "DF":
            continue
        try:
            with open(os.path.join(PASTA, f"{uf}.json"), encoding="utf-8") as f:
                muns = sorted(json.load(f).get("municipios", {}))
        except Exception:
            log(f"PDDE Info: {uf} — lista de municípios não encontrada.")
            continue
        destino = os.path.join(pasta, f"{uf}.json")
        velho = {}
        if os.path.exists(destino):
            try:
                with open(destino, encoding="utf-8") as f:
                    v = json.load(f)
                if v.get("ano") == ano:
                    velho = v.get("municipios", {})
            except Exception:
                velho = {}
        cod_fnde = codigos_pddeinfo(uf)
        if so_muns == {"faltantes"}:
            muns = [m for m in muns if m not in velho]
        elif so_muns:
            muns = [m for m in muns if m in so_muns]
        saida = {"uf": uf, "ano": ano, "atualizado_em": hoje.isoformat(timespec="seconds"),
                 "fonte": "PDDE Info (FNDE)", "municipios": {}}

        def ler_cidade(ibge, pausa):
            """Devolve {"m": [...], "e": [...]} (pode ser vazio) ou None se o FNDE não respondeu."""
            redes = {}
            for esfera, chave in ((2, "m"), (1, "e")):
                lista, pag = [], 1
                while True:
                    url = PDDEINFO.format(ano=ano, esfera=esfera, uf=uf, mun=cod_fnde.get(ibge, ibge[:6]), pag=pag)
                    bruto = baixar_bytes(url, tempo=90)
                    time.sleep(pausa)
                    if bruto is None:
                        return None
                    texto = bruto.decode("utf-8", "ignore")
                    if "não pertencem" in texto:
                        return None   # código de município que o FNDE não reconhece
                    esc, tot = ler_pddeinfo(texto)
                    if not esc and tot is None and "Consulta por escola" not in texto:
                        return None   # página de erro ou incompleta
                    lista.extend(esc)
                    if not esc or tot is None or len(lista) >= tot or pag >= 60:
                        break
                    pag += 1
                pagas = sorted((e for e in lista if e[5] > 0), key=lambda e: -e[5])
                if pagas:
                    redes[chave] = pagas
            return redes

        falhas = []
        for n, ibge in enumerate(muns, 1):
            redes = ler_cidade(ibge, 0.4)
            if redes is None:
                falhas.append(ibge)
            elif redes:
                saida["municipios"][ibge] = redes
            if n % 50 == 0:
                log(f"PDDE Info: {uf} — {n}/{len(muns)} municípios lidos ({len(falhas)} sem resposta)")
        # Segunda e terceira tentativas, mais devagar, para as cidades em que o FNDE não respondeu.
        for rodada in (1, 2):
            if not falhas:
                break
            time.sleep(60 * rodada)
            ainda = []
            for ibge in falhas:
                redes = ler_cidade(ibge, 1.5 * rodada)
                if redes is None:
                    ainda.append(ibge)
                elif redes:
                    saida["municipios"][ibge] = redes
            log(f"PDDE Info: {uf} — nova tentativa {rodada}: {len(falhas) - len(ainda)} de {len(falhas)} recuperadas")
            falhas = ainda
        # Cidades em que o FNDE não respondeu de jeito nenhum: mantém o que já havia.
        mantidas = 0
        for ibge in falhas:
            if ibge in velho:
                saida["municipios"][ibge] = velho[ibge]
                mantidas += 1
        if falhas:
            log(f"PDDE Info: {uf} — {len(falhas)} municípios sem resposta do FNDE ({mantidas} com dados antigos mantidos).")
        if True:
            if not saida["municipios"]:
                log(f"PDDE Info: {uf} — nenhuma escola com pagamento em {ano}. Os dados antigos foram mantidos.")
                continue
            if so_muns and velho:
                junto = dict(velho)
                junto.update(saida["municipios"])
                saida["municipios"] = junto
            with open(destino, "w", encoding="utf-8") as f:
                json.dump(saida, f, ensure_ascii=False, separators=(",", ":"))
            ne = sum(len(r.get("m", [])) + len(r.get("e", [])) for r in saida["municipios"].values())
            log(f"PDDE Info: {uf} — {len(saida['municipios'])} municípios, {ne} escolas com pagamento em {ano}.")


# ----------------------------------------------------------------- SIOPE: índices legais da educação
SIOPE_BASE = "https://www.fnde.gov.br/olinda-ide/servico/DADOS_ABERTOS_SIOPE/versao/v1/odata"
SIOPE_INDICADORES = {"1.1": "mde", "1.2": "fundeb_remuneracao"}


def url_siope(ano, uf, skip=0, top=10000):
    funcao = "Indicadores_Siope(Ano_Consulta=@Ano_Consulta,Num_Peri=@Num_Peri,Sig_UF=@Sig_UF)"
    par = {"@Ano_Consulta": ano, "@Num_Peri": 6, "@Sig_UF": f"'{uf}'", "$format": "json", "$top": top, "$skip": skip}
    return f"{SIOPE_BASE}/{funcao}?" + urllib.parse.urlencode(par, safe="@$'")


def siope_uf(ano, uf, tentativas=3):
    """Linhas de indicadores do SIOPE (6º bimestre = ano fechado) de um estado. None se a API falhar."""
    linhas, skip = [], 0
    while True:
        j = baixar_json(url_siope(ano, uf, skip), tentativas=tentativas, tempo=120)
        if j is None:
            return None
        pagina = j.get("value", []) if isinstance(j, dict) else []
        linhas.extend(pagina)
        if len(pagina) < 10000:
            return linhas
        skip += 10000


def atualizar_siope(ufs, municipios_por_uf=None):
    """Grava dados/siope/UF.json com o percentual aplicado em educação (MDE, mínimo de 25%) e o
    percentual do Fundeb gasto com os profissionais da educação (mínimo de 70%), declarados por
    cada prefeitura ao SIOPE (FNDE). Usa o último ano fechado (6º bimestre)."""
    log("===== SIOPE: índices legais da educação (FNDE) =====")
    pasta = os.path.join(PASTA, "siope")
    os.makedirs(pasta, exist_ok=True)
    hoje = datetime.now(FUSO_BR)
    anos = [hoje.year - 1, hoje.year - 2]
    # Teste rápido: se a API estiver fora do ar, não insiste estado por estado.
    teste = None
    for ano in anos:
        teste = siope_uf(ano, "AC", tentativas=2)
        if teste:
            break
    if teste is None:
        log("SIOPE: a API do FNDE não respondeu. Os dados antigos foram mantidos.")
        return
    for uf in ufs:
        if uf == "DF":
            continue
        saida = None
        for ano in anos:
            linhas = siope_uf(ano, uf)
            if linhas is None:
                log(f"SIOPE: {uf} — a API falhou. Dados antigos mantidos.")
                saida = False
                break
            mun = {}
            for l in linhas:
                cm = str(chave_ci(l, "COD_MUNI") or "").strip()
                exib = str(chave_ci(l, "COD_EXIB") or "").strip()
                if not cm or exib not in SIOPE_INDICADORES:
                    continue
                if "estad" in normalizar(str(chave_ci(l, "TIPO") or "")):
                    continue
                cm = cm.split(".")[0]
                val = chave_ci(l, "VAL_INDI")
                if val in (None, ""):
                    continue
                mun.setdefault(cm, {})[SIOPE_INDICADORES[exib]] = round(numero(val), 2)
            if mun:
                saida = {"ano": ano, "municipios": mun}
                break
        if not saida:
            if saida is None:
                log(f"SIOPE: {uf} — nenhum município declarou {anos[0]} nem {anos[1]} ainda.")
            continue
        # O SIOPE usa o código IBGE de 6 dígitos; o site usa 7 (com o dígito verificador).
        if municipios_por_uf and municipios_por_uf.get(uf):
            por6 = {str(m)[:6]: str(m) for m in municipios_por_uf[uf]}
        else:
            try:
                with open(os.path.join(PASTA, f"{uf}.json"), encoding="utf-8") as f:
                    por6 = {k[:6]: k for k in json.load(f).get("municipios", {})}
            except Exception:
                por6 = {}
        final = {}
        for c6, v in saida["municipios"].items():
            c7 = por6.get(c6[:6]) if len(c6) <= 6 else c6
            if c7:
                final[c7] = v
        dados = {"fonte": "SIOPE (FNDE) — declarado pela prefeitura", "ano": saida["ano"],
                 "atualizado_em": hoje.isoformat(timespec="seconds"), "municipios": final}
        with open(os.path.join(pasta, f"{uf}.json"), "w", encoding="utf-8") as f:
            json.dump(dados, f, ensure_ascii=False, separators=(",", ":"))
        log(f"SIOPE: {uf} — {saida['ano']}, {len(final)} municípios gravados.")


def main():
    chave = os.environ.get("PORTAL_CHAVE", "").strip()
    fontes = (os.environ.get("FONTES") or "todas").strip().lower()
    pedidas = [u.strip().upper() for u in (os.environ.get("UFS") or "").replace(";", ",").split(",") if u.strip()]
    ufs = [u for u in (pedidas or sorted(UFS_NOMES)) if u in UFS_NOMES]
    if not ufs:
        log("Nenhum estado válido informado. Use siglas como PE ou SP.")
        sys.exit(1)

    os.makedirs(PASTA, exist_ok=True)
    nojekyll = os.path.join(os.path.dirname(PASTA), ".nojekyll")
    if not os.path.exists(nojekyll):
        open(nojekyll, "w").close()

    if fontes == "pdde":
        atualizar_pdde(ufs)
        log("Concluído.")
        return
    if fontes == "fundeb":
        atualizar_fundeb(ufs)
        log("Concluído.")
        return
    if fontes == "convenios":
        atualizar_convenios(ufs)
        log("Concluído.")
        return
    if fontes == "siope":
        atualizar_siope(ufs)
        log("Concluído.")
        return
    if fontes == "pddeinfo":
        atualizar_pddeinfo(ufs)
        log("Concluído.")
        return
    if fontes == "rede_teste":
        import ssl, socket
        alvos = ["https://www.tesourotransparente.gov.br/ckan/api/3/action/package_show?id=" + DATASET_TRANSF_MUN,
                 "https://apiapex.tesouro.gov.br/aria/v1/transferencias_constitucionais/custom?p_ano=2026&p_estado=35",
                 "https://www.gov.br/fnde/pt-br", "https://siconfi.tesouro.gov.br/", "https://portaldatransparencia.gov.br/"]
        uas = ["RepasseAberto/1.0", "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0 Safari/537.36"]
        for u in alvos:
            for ua in uas:
                try:
                    req = urllib.request.Request(u, headers={"User-Agent": ua, "Accept": "*/*"})
                    with urllib.request.urlopen(req, timeout=40) as r:
                        log(f"REDE {r.status} {len(r.read(2000))}b UA={ua[:12]} {u[:70]}")
                except urllib.error.HTTPError as e:
                    log(f"REDE HTTP {e.code} UA={ua[:12]} {u[:70]}")
                except Exception as e:
                    log(f"REDE ERRO {e.__class__.__name__}: {str(e)[:80]} UA={ua[:12]} {u[:70]}")
        try:
            log("REDE IP de saída: " + urllib.request.urlopen("https://api.ipify.org", timeout=20).read().decode())
        except Exception as e:
            log(f"REDE IP: {e}")
        log("Concluído.")
        return
    if fontes == "tesouro_teste":
        testar_tesouro_arquivo(municipios_ibge())
        log("Concluído.")
        return
    if fontes == "estaduais":
        lista_mun = municipios_ibge()
        if lista_mun:
            atualizar_estaduais(ufs, lista_mun)
        log("Concluído.")
        return

    diagnostico(chave)
    municipios = municipios_ibge()
    if not municipios:
        log("Não foi possível baixar a lista de municípios (IBGE e cópia). Tente de novo mais tarde.")
        sys.exit(1)

    usar_tesouro = fontes in ("todas", "tesouro")
    usar_portal = fontes in ("todas", "portal")
    codigos = codigos_estados_tesouro() if usar_tesouro else {}

    referencias = {}
    if usar_portal:
        if not chave:
            log("Portal: segredo PORTAL_CHAVE não configurado — Bolsa Família, BPC e Pé-de-Meia ficarão de fora.")
        else:
            for programa in PROGRAMAS:
                referencias[programa] = descobrir_mes(programa, chave)

    for uf in ufs:
        lista = municipios.get(uf, [])
        log(f"===== {uf} — {UFS_NOMES[uf]} ({len(lista)} municípios) =====")
        dados = ler_arquivo(uf)
        dados["estado"] = UFS_NOMES[uf]
        for m in lista:
            dados["municipios"].setdefault(m["id"], {})["nome"] = m["nome"]
        if usar_tesouro:
            atualizar_tesouro(uf, lista, dados, codigos, municipios)
            gravar_arquivo(uf, dados)
        if referencias:
            atualizar_portal(uf, lista, dados, chave, referencias)
        dados["fontes"] = {
            "transferencias": "Tesouro Nacional — Transferências Constitucionais",
            "bolsa_familia": "Portal da Transparência (CGU)",
            "bpc": "Portal da Transparência (CGU)",
            "pe_de_meia": "Portal da Transparência (CGU)",
            "municipios": "IBGE",
        }
        gravar_arquivo(uf, dados)

    if fontes in ("todas", "tesouro"):
        try:
            atualizar_fundeb(ufs)
        except Exception as e:
            log(f"Fundeb: erro inesperado ({e.__class__.__name__}: {e}). Os dados antigos foram mantidos.")
    if fontes == "todas":
        atualizar_pdde(ufs)
        try:
            atualizar_convenios(ufs)
        except Exception as e:
            log(f"Convênios: erro inesperado ({e.__class__.__name__}: {e}). Os dados antigos foram mantidos.")
        try:
            atualizar_estaduais(ufs, municipios)
        except Exception as e:
            log(f"Estaduais: erro inesperado ({e.__class__.__name__}: {e}). Os dados antigos foram mantidos.")
        try:
            atualizar_siope(ufs)
        except Exception as e:
            log(f"SIOPE: erro inesperado ({e.__class__.__name__}: {e}). Os dados antigos foram mantidos.")

    with open(os.path.join(PASTA, "status.json"), "w", encoding="utf-8") as f:
        json.dump({"ultima_execucao": datetime.now(FUSO_BR).isoformat(timespec="seconds"),
                   "estados": ufs, "fontes": fontes}, f, ensure_ascii=False, indent=1)
    log("Concluído.")


if __name__ == "__main__":
    main()

import os
import re
import json
from datetime import datetime
from zoneinfo import ZoneInfo
from pathlib import Path

import requests
import PyPDF2
from playwright.sync_api import sync_playwright

# --------------------------
# Configuração via Secrets
# --------------------------

ANO = str(os.getenv("ANO", "2026")).strip()

PALAVRAS_CHAVE = [
    p.strip().strip('"').strip("'").upper()
    for p in os.getenv("PALAVRAS_CHAVE", "").split(",")
    if p.strip()
]

TELEGRAM_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID")

PCPE_LOGIN = os.getenv("PCPE_LOGIN", "").strip()
PCPE_SENHA = os.getenv("PCPE_SENHA", "").strip()

REQUEST_TIMEOUT = 25

PORTAL_URL = "https://www.pc.pe.gov.br/areaservidor"
BASE_API_URL = "https://www.pc.pe.gov.br/core"
ARVORE_URL = f"{BASE_API_URL}/api/public/documentos/arvore"

# --------------------------

BASE_DIR = Path(__file__).resolve().parent
STATE_FILE = BASE_DIR / "estado_bis.json"

DOWNLOAD_DIR = BASE_DIR / "downloads"
DOWNLOAD_DIR.mkdir(exist_ok=True)


def montar_headers(access_token=None):
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/131.0.0.0 Safari/537.36"
        ),
        "Accept": "application/json, application/pdf, */*",
        "Accept-Language": "pt-BR,pt;q=0.9,en-US;q=0.8,en;q=0.7",
        "Referer": PORTAL_URL,
    }
    if access_token:
        headers["Authorization"] = f"Bearer {access_token}"
    return headers


def obter_token_via_navegador():
    """
    Abre a Área do Servidor em navegador headless para gerar o recaptchaToken
    automaticamente, realiza o login e captura o accessToken da API.
    """
    if not PCPE_LOGIN or not PCPE_SENHA:
        raise RuntimeError(
            "Secrets PCPE_LOGIN e PCPE_SENHA não estão configurados no GitHub."
        )

    print("[AUTH] Iniciando navegador headless para autenticar na PC-PE...")

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        context = browser.new_context(
            user_agent=(
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/131.0.0.0 Safari/537.36"
            ),
            locale="pt-BR",
            viewport={"width": 1366, "height": 768},
        )
        page = context.new_page()

        # Loga requisições para a API caso precise depurar
        page.on(
            "response",
            lambda r: print(f"[AUTH-NET] {r.request.method} {r.url} -> {r.status}")
            if "/api/" in r.url
            else None,
        )

        page.goto(PORTAL_URL, wait_until="networkidle", timeout=60000)
        print(f"[AUTH] Página carregada: {page.url}")

        campo_senha = page.locator('input[type="password"]').first
        campo_senha.wait_for(state="visible", timeout=30000)

        # Busca o formulário pai da senha para não confundir com barra de busca do topo
        formulario = campo_senha.locator("xpath=ancestor::form[1]")
        if formulario.count() > 0:
            campo_login = formulario.locator(
                'input:not([type="password"]):not([type="hidden"]):not([type="checkbox"])'
            ).first
            botao_entrar = formulario.locator('button[type="submit"], button').last
        else:
            # Fallback: pega o input visível imediatamente anterior ao campo de senha
            campo_login = campo_senha.locator(
                'xpath=preceding::input[not(@type="hidden") and not(@type="password")][1]'
            )
            botao_entrar = campo_senha.locator("xpath=following::button[1]")

        campo_login.click()
        campo_login.fill(PCPE_LOGIN)

        campo_senha.click()
        campo_senha.fill(PCPE_SENHA)

        # Aguarda o reCAPTCHA v3 carregar e avaliar a interação
        page.wait_for_timeout(2000)

        try:
            with page.expect_response(
                lambda r: "/login" in r.url and r.request.method == "POST",
                timeout=30000,
            ) as response_info:
                if botao_entrar.count() > 0:
                    print(f"[AUTH] Clicando no botão: {botao_entrar.inner_text()!r}")
                    botao_entrar.click()
                else:
                    campo_senha.press("Enter")
        except Exception:
            # Salva print da tela em caso de falha para depuração no Actions
            page.screenshot(path=str(DOWNLOAD_DIR / "erro_login.png"))
            print("[AUTH] Screenshot salvo em downloads/erro_login.png")
            browser.close()
            raise

        resp = response_info.value
        print(f"[AUTH] Resposta do login: HTTP {resp.status}")

        if resp.status != 200:
            corpo = resp.text()
            browser.close()
            raise RuntimeError(
                f"Falha no login (HTTP {resp.status}): {corpo[:200]}"
            )

        dados = resp.json()
        access_token = dados.get("accessToken")
        browser.close()

        if not access_token:
            raise RuntimeError(
                "Login retornou 200, mas 'accessToken' não veio na resposta."
            )

        print("[AUTH] Token de acesso obtido com sucesso.")
        return access_token


def carregar_estado():
    if STATE_FILE.exists():
        return json.loads(
            STATE_FILE.read_text(encoding="utf-8")
        )

    return {
        "ULTIMO_BIS": 0,
        "ULTIMO_BIS_ESPECIAL": 0
    }


def salvar_estado(estado):
    STATE_FILE.write_text(
        json.dumps(
            estado,
            indent=2,
            ensure_ascii=False
        ),
        encoding="utf-8"
    )


# --------------------------


def enviar_telegram(msg):
    if not TELEGRAM_TOKEN or not TELEGRAM_CHAT_ID:
        print("[Telegram] TOKEN ou CHAT_ID não configurados.")
        return False

    url = (
        f"https://api.telegram.org/"
        f"bot{TELEGRAM_TOKEN}/sendMessage"
    )

    try:
        r = requests.post(
            url,
            data={
                "chat_id": str(TELEGRAM_CHAT_ID),
                "text": msg
            },
            timeout=REQUEST_TIMEOUT
        )

        print(f"[Telegram] status={r.status_code}")
        return r.status_code == 200

    except requests.RequestException as e:
        print(f"[Telegram] erro ao enviar mensagem: {e}")
        return False


def enviar_documento(path):
    if not TELEGRAM_TOKEN or not TELEGRAM_CHAT_ID:
        print("[Telegram Upload] TOKEN ou CHAT_ID não configurados.")
        return False

    url = (
        f"https://api.telegram.org/"
        f"bot{TELEGRAM_TOKEN}/sendDocument"
    )

    try:
        with open(path, "rb") as f:
            r = requests.post(
                url,
                data={
                    "chat_id": str(TELEGRAM_CHAT_ID)
                },
                files={
                    "document": (path.name, f)
                },
                timeout=REQUEST_TIMEOUT
            )

        print(f"[Telegram Upload] status={r.status_code}")
        return r.status_code == 200

    except requests.RequestException as e:
        print(f"[Telegram Upload] erro ao enviar documento: {e}")
        return False


# --------------------------


def obter_arvore(access_token):
    print(f"[API] Consultando árvore de documentos: {ARVORE_URL}")
    r = requests.get(
        ARVORE_URL,
        headers=montar_headers(access_token),
        timeout=REQUEST_TIMEOUT
    )
    print(f"[API] status={r.status_code} | bytes={len(r.content)}")
    r.raise_for_status()
    return r.json()


def extrair_numero_boletim(label):
    match = re.search(r"n[º°o]\s*0*(\d+)", label, flags=re.IGNORECASE)
    if match:
        return int(match.group(1))
    return None


def localizar_documentos_do_ano(arvore, ano):
    bis_lista = []
    bise_lista = []

    def buscar_pasta_ano(nos):
        for no in nos:
            if str(no.get("label", "")).strip() == str(ano):
                return no
            filhos = no.get("children") or []
            encontrado = buscar_pasta_ano(filhos)
            if encontrado:
                return encontrado
        return None

    pasta_ano = buscar_pasta_ano(arvore)
    if not pasta_ano:
        print(f"[AVISO] Pasta do ano {ano} não encontrada na árvore.")
        return bis_lista, bise_lista

    for subpasta in pasta_ano.get("children") or []:
        nome_pasta = subpasta.get("label", "").upper()

        if nome_pasta.startswith("BIS -"):
            for doc in subpasta.get("children") or []:
                if doc.get("isDocument"):
                    num = extrair_numero_boletim(doc.get("label", ""))
                    if num is not None:
                        bis_lista.append({
                            "numero": num,
                            "label": doc.get("label", ""),
                            "url": f"{BASE_API_URL}{doc.get('url', '')}",
                            "doc_id": doc.get("id", "")
                        })

        elif nome_pasta.startswith("BISE -"):
            for doc in subpasta.get("children") or []:
                if doc.get("isDocument"):
                    num = extrair_numero_boletim(doc.get("label", ""))
                    if num is not None:
                        bise_lista.append({
                            "numero": num,
                            "label": doc.get("label", ""),
                            "url": f"{BASE_API_URL}{doc.get('url', '')}",
                            "doc_id": doc.get("id", "")
                        })

    bis_lista.sort(key=lambda x: x["numero"])
    bise_lista.sort(key=lambda x: x["numero"])
    return bis_lista, bise_lista


# --------------------------


def baixar_pdf_valido(url, destino, access_token):
    print(f"[DOWNLOAD] Baixando: {url}")

    try:
        r = requests.get(
            url,
            headers=montar_headers(access_token),
            timeout=REQUEST_TIMEOUT,
            allow_redirects=True
        )

        content_type = r.headers.get("Content-Type", "").lower()
        assinatura = r.content[:5]

        print(
            f"[DEBUG] status={r.status_code} | "
            f"type={content_type} | "
            f"bytes={len(r.content)}"
        )

        if r.status_code != 200 or assinatura != b"%PDF-":
            print(f"[AVISO] Falha ou resposta não-PDF em {url}: {r.content[:120]!r}")
            return False

        destino.write_bytes(r.content)
        return True

    except requests.RequestException as e:
        print(f"[DOWNLOAD] Erro de rede em {url}: {e}")
        return False


def extrair_texto(pdf):
    texto = ""

    try:
        with open(pdf, "rb") as f:
            reader = PyPDF2.PdfReader(f)
            for pagina in reader.pages:
                texto += pagina.extract_text() or ""
    except Exception as e:
        print(f"[PDF] Erro ao extrair texto de {pdf}: {e}")
        return None

    return texto.upper()


def procurar_palavras(texto):
    return [p for p in PALAVRAS_CHAVE if p in texto]


# --------------------------


def processar_lista(docs, chave_estado, prefixo_arquivo, tipo_label, estado, lista_relatorio, access_token):
    ultimo_lido = estado[chave_estado]
    novos = [d for d in docs if d["numero"] > ultimo_lido]

    print(f"[{tipo_label}] Último lido={ultimo_lido} | Novos encontrados={len(novos)}")

    for doc in novos:
        num = doc["numero"]
        nome_arquivo = f"{prefixo_arquivo}_{num:03d}_{ANO}.pdf"
        path = DOWNLOAD_DIR / nome_arquivo

        ok = baixar_pdf_valido(doc["url"], path, access_token)
        if not ok:
            lista_relatorio.append({
                "nome": doc["label"],
                "tipo": tipo_label,
                "status": "ERRO_NO_DOWNLOAD",
                "palavras": [],
                "path": None
            })
            break

        texto = extrair_texto(path)
        if texto is None:
            lista_relatorio.append({
                "nome": doc["label"],
                "tipo": tipo_label,
                "status": "ERRO_NO_DOWNLOAD",
                "palavras": [],
                "path": None
            })
            break

        palavras = procurar_palavras(texto)

        lista_relatorio.append({
            "nome": doc["label"],
            "tipo": tipo_label,
            "status": "ENCONTRADO",
            "palavras": palavras,
            "path": str(path)
        })

        estado[chave_estado] = num


# --------------------------


def montar_relatorio(relatorio):
    agora = datetime.now(
        ZoneInfo("America/Sao_Paulo")
    ).strftime("%d/%m/%Y %H:%M:%S")

    total_bis = len(relatorio["bis"])
    total_bis_especial = len(relatorio["bis_especial"])
    total_atualizacoes = total_bis + total_bis_especial

    if total_atualizacoes == 0:
        print("[INFO] Nenhuma atualização encontrada. Mensagem não enviada ao Telegram.")
        return None

    linhas = [
        "ATUALIZAÇÃO IDENTIFICADA NO MONITOR BIS",
        "",
        f"Consulta realizada em (horário de Brasília): {agora}",
        f"Foram encontradas {total_atualizacoes} atualização(ões) nova(s).",
        ""
    ]

    for titulo, grupo in (("BIS:", relatorio["bis"]), ("BIS ESPECIAL:", relatorio["bis_especial"])):
        if grupo:
            linhas.append(titulo)
            for item in grupo:
                if item["status"] == "ERRO_NO_DOWNLOAD":
                    linhas.append(
                        f"- {item['nome']}: arquivo localizado, mas houve erro ao baixar/ler o PDF."
                    )
                elif item["palavras"]:
                    linhas.append(
                        f"- {item['nome']}: atualização encontrada e palavra(s)-chave localizada(s): "
                        f"{', '.join(item['palavras'])}."
                    )
                else:
                    linhas.append(
                        f"- {item['nome']}: atualização encontrada, sem ocorrência das palavras-chave monitoradas."
                    )
            linhas.append("")

    return "\n".join(linhas)


def enviar_documentos_com_palavra_chave(relatorio):
    enviados = 0

    for grupo in (relatorio["bis"], relatorio["bis_especial"]):
        for item in grupo:
            if (
                item["status"] == "ENCONTRADO"
                and item["palavras"]
                and item["path"]
            ):
                path = Path(item["path"])
                if path.exists() and enviar_documento(path):
                    enviados += 1

    print(f"[INFO] Documentos enviados ao Telegram: {enviados}")


# --------------------------


def main():
    print("[INFO] Iniciando monitor...")
    print(f"[INFO] ANO={ANO}")
    print(f"[INFO] PALAVRAS_CHAVE={PALAVRAS_CHAVE}")

    estado = carregar_estado()
    print(f"[INFO] Estado inicial={estado}")

    relatorio = {
        "bis": [],
        "bis_especial": []
    }

    access_token = obter_token_via_navegador()

    arvore = obter_arvore(access_token)
    bis_docs, bise_docs = localizar_documentos_do_ano(arvore, ANO)

    processar_lista(
        bis_docs,
        "ULTIMO_BIS",
        "bisServ",
        "BIS",
        estado,
        relatorio["bis"],
        access_token
    )

    processar_lista(
        bise_docs,
        "ULTIMO_BIS_ESPECIAL",
        "bisEspecial",
        "BIS ESPECIAL",
        estado,
        relatorio["bis_especial"],
        access_token
    )

    salvar_estado(estado)
    print(f"[INFO] Estado final={estado}")

    texto_relatorio = montar_relatorio(relatorio)
    if texto_relatorio:
        enviar_telegram(texto_relatorio)

    enviar_documentos_com_palavra_chave(relatorio)


if __name__ == "__main__":
    main()

"""Emissor de NFS-e (Nota Completa) via Portal Nacional usando Usuário e Senha.

Permite que contribuintes sem Certificado Digital A1 (como MEIs) criem rascunhos
ou emitam NFS-e completa pelo fluxo web oficial do Emissor Nacional
(`www.nfse.gov.br/EmissorNacional/DPS/*`) reutilizando a sessão autenticada do
`ClienteNfseNacional`.
"""

from __future__ import annotations

import datetime
import logging
import re
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any, Callable, Dict, List, Optional
from urllib.parse import parse_qs, urljoin, urlparse

from bs4 import BeautifulSoup

from pynfse.cliente_nfse import ClienteNfseNacional, EndpointsNfse, FalhaAutenticacaoError
from pynfse.constants import resolver_municipio_ibge
from pynfse.utils import clean_digits, format_cnpj_cpf, format_date

logger = logging.getLogger(__name__)


class ErroPortalEmissaoError(Exception):
    """Erro retornado pelo Portal Nacional durante o fluxo de emissão da DPS."""

    def __init__(
            self,
            mensagem: str,
            etapa: str = "",
            erros_validacao: Optional[List[str]] = None,
            idr: Optional[str] = None,
            url_atual: Optional[str] = None,
            html_snippet: Optional[str] = None,
    ) -> None:
        super().__init__(mensagem)
        self.etapa = etapa
        self.erros_validacao = erros_validacao or []
        self.idr = idr
        self.url_atual = url_atual
        self.html_snippet = html_snippet


@dataclass
class DadosEmissaoPortal:
    """Dados padronizados para preencher o wizard de Emissão Completa no Portal Nacional."""

    # Competência (DD/MM/YYYY ou YYYY-MM-DD; padrão: hoje)
    data_competencia: Optional[str] = None

    # Prestador (campos opcionais: completados automaticamente via sessão/API do portal)
    prestador_inscricao: Optional[str] = None
    prestador_nome: Optional[str] = None
    prestador_codigo_municipio: Optional[str] = None
    prestador_inscricao_municipal: str = ""
    prestador_telefone: str = ""
    prestador_email: str = ""
    prestador_cep: str = ""
    prestador_logradouro: str = ""
    prestador_numero: str = ""
    prestador_complemento: str = ""
    prestador_bairro: str = ""
    opcao_simples_nacional: str = "2"  # 2 = MEI, 3 = ME/EPP, 1 = Não Optante
    regime_apuracao_sn: str = ""

    # Tomador (None ou vazio = Tomador Não Informado, LocalDomicilio=0)
    tomador_local_domicilio: int = 1  # 0 = Não informado, 1 = Brasil, 2 = Exterior
    tomador_inscricao: str = ""
    tomador_nome: str = ""
    tomador_inscricao_municipal: str = ""
    tomador_telefone: str = ""
    tomador_email: str = ""
    tomador_informar_endereco: bool = True
    tomador_cep: str = ""
    tomador_codigo_municipio: str = ""
    tomador_bairro: str = ""
    tomador_logradouro: str = ""
    tomador_numero: str = ""
    tomador_complemento: str = ""

    # Serviço
    codigo_municipio_prestacao: str = ""
    descricao_municipio_prestacao: str = ""
    codigo_tributacao_nacional: str = ""  # ex: "01.07.01" ou "010701"
    descricao_codigo_tributacao_nacional: str = ""
    descricao_servico: str = ""
    codigo_nbs: str = ""
    codigo_complementar_municipal: str = ""
    informacoes_complementares: str = ""

    # Valores e Tributação
    valor_servico: float | int | Decimal | str = 0.0
    valor_desconto_incondicionado: Optional[float | int | Decimal | str] = None
    valor_desconto_condicionado: Optional[float | int | Decimal | str] = None
    tributacao_issqn: str = "1"  # 1 = Operação Tributável
    regime_especial: str = "0"
    ha_retencao_issqn: str = "NAO"  # NAO | SIM
    aliquota_issqn: Optional[float | int | Decimal | str] = None
    tipo_valor_tributos: str = "3"  # 3 = Não informar (padrão MEI)
    aliquota_sn: str = ""

    # Controle de DPS (normalmente vazio no portal web, pois o portal numera)
    serie_dps: str = ""
    numero_dps: str = ""
    tipo_emitente: str = "1"  # 1 = Prestador
    preencher_info_ibscbs: str = "0"  # 0 = Não (padrão MEI em 2026), 1 = Sim


@dataclass
class ResultadoEmissaoPortal:
    """Resultado estruturado da criação de rascunho ou emissão via Portal Nacional."""

    sucesso: bool
    modo: str  # "rascunho" | "emitida"
    idr: Optional[str] = None
    url_rascunho: Optional[str] = None
    url_revisao: Optional[str] = None
    chave_acesso: Optional[str] = None
    url_nota_emitida: Optional[str] = None
    resumo_revisao: Dict[str, Any] = field(default_factory=dict)
    campos_detectados: Dict[str, List[str]] = field(default_factory=dict)
    erros: List[str] = field(default_factory=list)
    logs: List[str] = field(default_factory=list)


def _formatar_valor_portal(valor: Any) -> str:
    """Formata número decimal para o padrão pt-BR sem prefixo (ex: '2.033,00')."""
    if valor is None or valor == "":
        return ""
    if isinstance(valor, str):
        limpo = valor.replace("R$", "").strip()
        if not limpo:
            return ""
        if "," in limpo:
            limpo = limpo.replace(".", "").replace(",", ".")
        num = float(limpo)
    else:
        num = float(valor)
    return f"{num:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")


def _formatar_cep(cep: str) -> str:
    """Formata CEP de 8 dígitos como '00000-000'."""
    digitos = clean_digits(cep)
    if len(digitos) == 8:
        return f"{digitos[:5]}-{digitos[5:]}"
    return (cep or "").strip()


def _formatar_ctribnac(codigo: str) -> str:
    """Normaliza código de tributação nacional para 'XX.XX.XX' (formato do portal web)."""
    digitos = clean_digits(codigo)
    if len(digitos) == 6:
        return f"{digitos[:2]}.{digitos[2:4]}.{digitos[4:6]}"
    return (codigo or "").strip()


def _formatar_municipio_portal(codigo_ibge: str, fallback: str = "") -> str:
    """Converte código IBGE de 7 dígitos para 'Nome/UF' (ex: 'Cariacica/ES')."""
    if fallback:
        return fallback
    resolvido = resolver_municipio_ibge(codigo_ibge)
    if resolvido:
        nome, uf = resolvido
        return f"{nome.title()}/{uf.upper()}"
    return ""


def _extrair_idr_da_url(url: str) -> Optional[str]:
    """Extrai o parâmetro de query `idr` de uma URL do portal."""
    if not url:
        return None
    parsed = urlparse(url)
    qs = parse_qs(parsed.query)
    valores = qs.get("idr") or qs.get("IDR")
    return valores[0] if valores else None


def _extrair_campos_formulario(soup: BeautifulSoup) -> Dict[str, str]:
    """Extrai todos os campos atuais de um `<form>` HTML (inputs, selects, textareas)."""
    form = soup.find("form")
    if not form:
        return {}

    campos: Dict[str, str] = {}

    for inp in form.find_all("input"):
        nome = inp.get("name")
        if not nome:
            continue
        tipo = (inp.get("type") or "text").lower()
        if tipo in ("submit", "button", "reset", "image", "file"):
            continue
        if tipo in ("checkbox", "radio"):
            if inp.has_attr("checked"):
                campos[nome] = str(inp.get("value") or "true")
            continue
        campos[nome] = str(inp.get("value") or "")

    for sel in form.find_all("select"):
        nome = sel.get("name")
        if not nome:
            continue
        selected = sel.find("option", selected=True)
        campos[nome] = str(selected.get("value") or "") if selected else ""

    for ta in form.find_all("textarea"):
        nome = ta.get("name")
        if not nome:
            continue
        campos[nome] = ta.get_text() or ""

    return campos


def _extrair_erros_validacao(soup: BeautifulSoup) -> List[str]:
    """Extrai mensagens de erro e alertas de validação retornados pelo portal ASP.NET MVC."""
    erros: List[str] = []

    seletores = [
        ".validation-summary-errors li",
        ".field-validation-error",
        ".alert-danger",
        ".text-danger",
        ".toast-error",
    ]
    for seletor in seletores:
        for elem in soup.select(seletor):
            texto = " ".join(elem.get_text(" ", strip=True).split())
            if not texto:
                continue
            campo = elem.get("data-valmsg-for")
            msg = f"{campo}: {texto}" if campo else texto
            if msg not in erros:
                erros.append(msg)

    return erros


def _extrair_chave_acesso(html_text: str) -> Optional[str]:
    """Procura chave de acesso de NFS-e (50 dígitos) no HTML da página de confirmação."""
    # Links de download: /EmissorNacional/Notas/Download/NFSe/<50 digitos>
    m_link = re.search(r"/Download/(?:NFSe|DANFSe)/(\d{50})", html_text)
    if m_link:
        return m_link.group(1)

    m_chave = re.search(r"\b(\d{50})\b", html_text)
    if m_chave:
        return m_chave.group(1)

    return None


class EmissorPortalNfse:
    """Orquestrador do wizard de Emissão Completa do Portal Nacional (sem Certificado A1)."""

    BASE = EndpointsNfse.BASE_URL
    URL_PESSOAS = f"{BASE}/EmissorNacional/DPS/Pessoas"
    URL_SERVICO = f"{BASE}/EmissorNacional/DPS/Servico"
    URL_TRIBUTACAO = f"{BASE}/EmissorNacional/DPS/Tributacao"
    URL_EMITIR = f"{BASE}/EmissorNacional/DPS/EmitirNFSe"
    URL_NFSE = f"{BASE}/EmissorNacional/DPS/NFSe"
    URL_EXCLUIR_RASCUNHO = f"{BASE}/emissornacional/Rascunhos/Excluir/"

    API_INFO_ESTABELECIMENTO = f"{BASE}/emissornacional/api/emissaodps/RecuperarInfoEstabelecimento"
    API_LISTAR_MUNICIPIOS = f"{BASE}/emissornacional/api/emissaodps/ListarMunicipiosParaEmissao"
    API_OPCAO_SN = f"{BASE}/emissornacional/api/emissaodps/recuperaropcaosn"
    API_INFO_TOMADOR_PJ = f"{BASE}/emissornacional/api/EmissaoDPS/RecuperarInfoPessoaJuridicaTomador"
    API_BUSCAR_SERVICO = f"{BASE}/emissornacional/api/emissaodps/BuscarNomeServico"

    def __init__(
            self,
            cliente: ClienteNfseNacional,
            on_log: Optional[Callable[[str], None]] = None,
            verbose: bool = False,
    ) -> None:
        self.cliente = cliente
        self.http = cliente.http
        self.on_log = on_log
        self.verbose = verbose
        self._logs: List[str] = []

    def _log(self, mensagem: str) -> None:
        self._logs.append(mensagem)
        logger.info(mensagem)
        if self.on_log:
            self.on_log(mensagem)
        elif self.verbose:
            print(mensagem)

    def _headers_nav(self, referer: str) -> Dict[str, str]:
        return {
            "Accept": (
                "text/html,application/xhtml+xml,application/xml;q=0.9,"
                "image/avif,image/webp,image/apng,*/*;q=0.8"
            ),
            "Accept-Language": "pt-BR,pt;q=0.9,en-US;q=0.8,en;q=0.7",
            "Origin": self.BASE,
            "Referer": referer,
        }

    def _headers_ajax(self, referer: str) -> Dict[str, str]:
        return {
            "Accept": "application/json, text/javascript, */*; q=0.01",
            "X-Requested-With": "XMLHttpRequest",
            "Referer": referer,
        }

    def _garantir_autenticado(self) -> None:
        """Garante sessão autenticada por Usuário e Senha (sem exigir certificado A1)."""
        if not self.cliente.esta_autenticado():
            self._log("[AUTH] Sessão inativa; autenticando via Usuário e Senha (sem certificado)...")
            ok = self.cliente.autenticar(usar_certificado=False)
            if not ok:
                raise FalhaAutenticacaoError("Falha ao autenticar no Portal Nacional com usuário e senha.")
        cnpj = self.cliente.obter_cnpj() or "(não identificado)"
        self._log(f"[AUTH] Sessão ativa no Portal Nacional. Inscrição autenticada: {cnpj}")

    def _consultar_api_json(self, url: str, params: Optional[Dict[str, Any]] = None, referer: str = "") -> Any:
        """Consulta endpoints AJAX auxiliares do portal de forma tolerante a falhas."""
        try:
            resp = self.http.sessao.get(
                url,
                params=params,
                headers=self._headers_ajax(referer or self.URL_PESSOAS),
                timeout=20,
            )
            if resp.status_code == 200 and resp.content:
                return resp.json()
        except Exception as exc:
            self._log(f"[AJAX] Aviso ao consultar {url}: {exc}")
        return None

    def _enriquecer_prestador(self, dados: DadosEmissaoPortal, data_comp: str) -> Dict[str, str]:
        """Consulta dados do prestador no portal para preencher campos omitidos."""
        insc_digits = clean_digits(dados.prestador_inscricao or self.cliente.obter_cnpj() or self.cliente.usuario)
        tp_insc = "CPF" if len(insc_digits) == 11 else "CNPJ"
        cod_mun = clean_digits(dados.prestador_codigo_municipio or dados.codigo_municipio_prestacao)

        info: Dict[str, str] = {
            "inscricao": format_cnpj_cpf(insc_digits) if insc_digits else "",
            "nome": dados.prestador_nome or "",
            "codigo_municipio": cod_mun,
            "inscricao_municipal": dados.prestador_inscricao_municipal or "",
            "telefone": dados.prestador_telefone or "",
            "email": dados.prestador_email or "",
            "cep": _formatar_cep(dados.prestador_cep),
            "logradouro": dados.prestador_logradouro or "",
            "numero": dados.prestador_numero or "",
            "complemento": dados.prestador_complemento or "",
            "bairro": dados.prestador_bairro or "",
            "opcao_sn": dados.opcao_simples_nacional or "2",
            "regime_apuracao_sn": dados.regime_apuracao_sn or "",
        }

        if not insc_digits:
            return info

        # 1. Se não informou município do prestador, busca lista de municípios habilitados
        if not info["codigo_municipio"]:
            municipios = self._consultar_api_json(
                self.API_LISTAR_MUNICIPIOS,
                params={"tpInsc": tp_insc, "insc": insc_digits, "dtCompet": data_comp},
            )
            if isinstance(municipios, list) and municipios:
                primeiro = municipios[0]
                if isinstance(primeiro, dict):
                    cod = primeiro.get("Codigo") or primeiro.get("codigo") or primeiro.get("Value") or ""
                    if cod:
                        info["codigo_municipio"] = clean_digits(cod)
                        self._log(f"[AJAX] Município do prestador detectado: {info['codigo_municipio']}")

        # 2. Consulta opção do Simples Nacional (2 = MEI)
        sn_data = self._consultar_api_json(
            self.API_OPCAO_SN,
            params={"tpInsc": tp_insc, "insc": insc_digits, "dtCompet": data_comp},
        )
        if isinstance(sn_data, dict):
            op = sn_data.get("Tipo") or sn_data.get("Opcao") or sn_data.get("opcao") or sn_data.get("Codigo")
            if op is not None and str(op).strip():
                info["opcao_sn"] = str(op).strip()
                self._log(
                    f"[AJAX] Opção Simples Nacional retornada pelo portal: {info['opcao_sn']} "
                    f"({sn_data.get('Descricao') or ''})"
                )

        # 3. Consulta detalhes do estabelecimento (nome, endereço, telefone, email)
        if info["codigo_municipio"]:
            estab = self._consultar_api_json(
                self.API_INFO_ESTABELECIMENTO,
                params={
                    "tpInsc": tp_insc,
                    "insc": insc_digits,
                    "codMun": info["codigo_municipio"],
                    "inscMun": info["inscricao_municipal"],
                    "dtCompet": data_comp,
                },
            )
            if isinstance(estab, dict):
                cad = estab.get("InfCad") if isinstance(estab.get("InfCad"), dict) else estab
                self._log(f"[AJAX] Estabelecimento recuperado do portal: RazaoSocial={cad.get('RazaoSocial') or '?'}")
                info["nome"] = info["nome"] or str(cad.get("RazaoSocial") or cad.get("Nome") or "")
                info["inscricao_municipal"] = info["inscricao_municipal"] or str(
                    cad.get("InscricaoMunicipal") or ""
                )
                info["telefone"] = info["telefone"] or str(cad.get("Telefone") or "")
                info["email"] = info["email"] or str(cad.get("Email") or "")
                if estab.get("OpcaoSimplesNacional") is not None and not sn_data:
                    info["opcao_sn"] = str(estab["OpcaoSimplesNacional"])
                end = (
                        cad.get("InfoEndereco")
                        or cad.get("EnderecoNacional")
                        or cad.get("Endereco")
                        or {}
                )
                if isinstance(end, dict):
                    info["cep"] = info["cep"] or _formatar_cep(str(end.get("CEP") or ""))
                    info["logradouro"] = info["logradouro"] or str(end.get("Logradouro") or "")
                    info["numero"] = info["numero"] or str(end.get("Numero") or "")
                    info["complemento"] = info["complemento"] or str(end.get("Complemento") or "")
                    info["bairro"] = info["bairro"] or str(end.get("Bairro") or "")

        return info

    def _enriquecer_tomador(self, dados: DadosEmissaoPortal, data_comp: str) -> Dict[str, str]:
        """Consulta dados do tomador PJ na API interna do portal se faltar nome/endereço."""
        insc_digits = clean_digits(dados.tomador_inscricao)
        info: Dict[str, str] = {
            "local_domicilio": str(dados.tomador_local_domicilio if insc_digits else 0),
            "inscricao": format_cnpj_cpf(insc_digits) if insc_digits else "",
            "nome": dados.tomador_nome or "",
            "inscricao_municipal": dados.tomador_inscricao_municipal or "",
            "telefone": dados.tomador_telefone or "",
            "email": dados.tomador_email or "",
            "informar_endereco": "true" if dados.tomador_informar_endereco else "false",
            "cep": _formatar_cep(dados.tomador_cep),
            "codigo_municipio": clean_digits(dados.tomador_codigo_municipio),
            "bairro": dados.tomador_bairro or "",
            "logradouro": dados.tomador_logradouro or "",
            "numero": dados.tomador_numero or "",
            "complemento": dados.tomador_complemento or "",
        }

        if len(insc_digits) == 14 and (not info["nome"] or not info["logradouro"]):
            # Data ISO para a API do tomador: YYYY-MM-DD
            try:
                dt = datetime.datetime.strptime(data_comp, "%d/%m/%Y")
                data_iso = dt.strftime("%Y-%m-%d")
            except ValueError:
                data_iso = datetime.date.today().isoformat()

            pj = self._consultar_api_json(
                f"{self.API_INFO_TOMADOR_PJ}/{insc_digits}",
                params={"data": data_iso},
            )
            if isinstance(pj, dict):
                nome_pj = str(pj.get("nomerazaosocial") or pj.get("Nome") or pj.get("RazaoSocial") or "")
                self._log(f"[AJAX] Tomador PJ recuperado do portal: {nome_pj or '?'}")
                info["nome"] = info["nome"] or nome_pj
                info["telefone"] = info["telefone"] or str(pj.get("telefone") or pj.get("Telefone") or "")
                info["email"] = info["email"] or str(pj.get("email") or pj.get("Email") or "")
                end = pj.get("EnderecoNacional") or pj.get("Endereco") or pj
                if isinstance(end, dict):
                    info["cep"] = info["cep"] or _formatar_cep(str(end.get("cep") or end.get("CEP") or ""))
                    info["codigo_municipio"] = info["codigo_municipio"] or clean_digits(
                        str(end.get("codigoibgemunicipio") or end.get("CodigoMunicipio") or "")
                    )
                    info["bairro"] = info["bairro"] or str(end.get("bairro") or end.get("Bairro") or "")
                    info["logradouro"] = info["logradouro"] or str(end.get("logradouro") or end.get("Logradouro") or "")
                    info["numero"] = info["numero"] or str(end.get("numero") or end.get("Numero") or "")
                    info["complemento"] = info["complemento"] or str(
                        end.get("complemento") or end.get("Complemento") or ""
                    )

        return info

    def _buscar_descricao_ctribnac(self, ctribnac_fmt: str, referer: str) -> str:
        """Tenta recuperar o rótulo completo do cTribNac via endpoint de busca do portal."""
        termo = ctribnac_fmt.strip()
        if not termo:
            return ""
        res = self._consultar_api_json(
            self.API_BUSCAR_SERVICO,
            params={"term": termo, "_type": "query", "q": termo},
            referer=referer,
        )
        itens = res.get("results") if isinstance(res, dict) else res
        if isinstance(itens, list):
            for item in itens:
                if not isinstance(item, dict):
                    continue
                item_id = str(item.get("id") or item.get("Codigo") or "").strip()
                texto = str(item.get("text") or item.get("Descricao") or "").strip()
                if item_id == termo or texto.startswith(termo):
                    return texto
            if itens and isinstance(itens[0], dict):
                return str(itens[0].get("text") or itens[0].get("Descricao") or "")
        return ""

    def excluir_rascunho(self, idr: str) -> bool:
        """Exclui um rascunho de DPS no Portal Nacional pelo `idr`."""
        if not idr:
            return False
        self._log(f"[RASCUNHO] Excluindo rascunho idr={idr}...")
        resp = self.http.sessao.post(
            self.URL_EXCLUIR_RASCUNHO,
            data={"id": idr},
            headers={
                "X-Requested-With": "XMLHttpRequest",
                "Origin": self.BASE,
                "Referer": f"{self.BASE}/EmissorNacional/Notas/Rascunhos",
            },
            timeout=20,
        )
        ok = resp.status_code == 200
        self._log(f"[RASCUNHO] Resultado da exclusão: HTTP {resp.status_code}")
        return ok

    def criar_rascunho_nota_completa(self, dados: DadosEmissaoPortal) -> ResultadoEmissaoPortal:
        """Preenche Pessoas → Serviço → Tributação e para na tela de revisão (sem emitir)."""
        return self.emitir_nota_completa(dados, apenas_rascunho=True)

    def emitir_nota_completa(
            self,
            dados: DadosEmissaoPortal,
            apenas_rascunho: bool = False,
    ) -> ResultadoEmissaoPortal:
        """Executa o wizard de Nota Completa do Portal Nacional.

        Args:
            dados: Dados da DPS a preencher nas etapas do portal.
            apenas_rascunho: Se True, para na tela de revisão (`/DPS/EmitirNFSe?idr=...`)
                e NÃO envia o POST final de emissão, deixando a DPS salva como rascunho.
        """
        self._logs = []
        campos_detectados: Dict[str, List[str]] = {}
        idr: Optional[str] = None

        self._garantir_autenticado()

        data_comp = format_date(dados.data_competencia) if dados.data_competencia else datetime.date.today().strftime(
            "%d/%m/%Y"
        )
        self._log(f"[ETAPA 0] Data de competência: {data_comp} | Modo: {'RASCUNHO' if apenas_rascunho else 'EMISSÃO'}")

        # =====================================================================
        # ETAPA 1: /EmissorNacional/DPS/Pessoas
        # =====================================================================
        self._log(f"[ETAPA 1/4] GET {self.URL_PESSOAS}")
        resp_get_pessoas = self.http.enviar_requisicao(
            "GET",
            self.URL_PESSOAS,
            headers=self._headers_nav(EndpointsNfse.DASHBOARD),
        )
        soup_pessoas = BeautifulSoup(resp_get_pessoas.content, "html.parser")
        payload_pessoas = _extrair_campos_formulario(soup_pessoas)
        campos_detectados["pessoas"] = sorted(payload_pessoas.keys())
        self._log(
            f"[ETAPA 1/4] Formulário Pessoas carregado (HTTP {resp_get_pessoas.status_code}, "
            f"{len(payload_pessoas)} campos detectados)."
        )

        prest = self._enriquecer_prestador(dados, data_comp)
        tom = self._enriquecer_tomador(dados, data_comp)

        atualizacoes_pessoas = {
            "NotaDoMei": "False",
            "PreencherInfoIBSCBS": dados.preencher_info_ibscbs or "0",
            "Prestador.LocalDomicilio": payload_pessoas.get("Prestador.LocalDomicilio") or "0",
            "DataCompetencia": data_comp,
            "SerieDPS": dados.serie_dps,
            "NumeroDPS": dados.numero_dps,
            "TipoEmitente": dados.tipo_emitente or "1",
            "Prestador.EnderecoNacional.CodigoMunicipio": prest["codigo_municipio"]
                                                          or payload_pessoas.get(
                "Prestador.EnderecoNacional.CodigoMunicipio", ""),
            "Prestador.InscricaoMunicipal": prest["inscricao_municipal"]
                                            or payload_pessoas.get("Prestador.InscricaoMunicipal", ""),
            "Prestador.Inscricao": prest["inscricao"] or payload_pessoas.get("Prestador.Inscricao", ""),
            "Prestador.Nome": prest["nome"] or payload_pessoas.get("Prestador.Nome", ""),
            "SimplesNacional.Opcao": prest["opcao_sn"] or payload_pessoas.get("SimplesNacional.Opcao", "2"),
            "SimplesNacional.RegimeApuracaoTributosSN": prest["regime_apuracao_sn"]
                                                        or payload_pessoas.get(
                "SimplesNacional.RegimeApuracaoTributosSN", ""),
            "Prestador.Telefone": prest["telefone"] or payload_pessoas.get("Prestador.Telefone", ""),
            "Prestador.Email": prest["email"] or payload_pessoas.get("Prestador.Email", ""),
            "Prestador.EnderecoNacional.CEP": prest["cep"] or payload_pessoas.get("Prestador.EnderecoNacional.CEP", ""),
            "Prestador.EnderecoNacional.Logradouro": prest["logradouro"]
                                                     or payload_pessoas.get("Prestador.EnderecoNacional.Logradouro",
                                                                            ""),
            "Prestador.EnderecoNacional.Numero": prest["numero"]
                                                 or payload_pessoas.get("Prestador.EnderecoNacional.Numero", ""),
            "Prestador.EnderecoNacional.Complemento": prest["complemento"]
                                                      or payload_pessoas.get("Prestador.EnderecoNacional.Complemento",
                                                                             ""),
            "Prestador.EnderecoNacional.Bairro": prest["bairro"]
                                                 or payload_pessoas.get("Prestador.EnderecoNacional.Bairro", ""),
            "Tomador.LocalDomicilio": tom["local_domicilio"],
            "Tomador.Inscricao": tom["inscricao"],
            "Tomador.InscricaoMunicipal": tom["inscricao_municipal"],
            "Tomador.Nome": tom["nome"],
            "Tomador.Telefone": tom["telefone"],
            "Tomador.Email": tom["email"],
            "Tomador.InformarEndereco": tom["informar_endereco"],
            "Tomador.EnderecoNacional.CEP": tom["cep"],
            "Tomador.EnderecoNacional.CodigoMunicipio": tom["codigo_municipio"],
            "Tomador.EnderecoNacional.Bairro": tom["bairro"],
            "Tomador.EnderecoNacional.Logradouro": tom["logradouro"],
            "Tomador.EnderecoNacional.Numero": tom["numero"],
            "Tomador.EnderecoNacional.Complemento": tom["complemento"],
            "Intermediario.LocalDomicilio": payload_pessoas.get("Intermediario.LocalDomicilio") or "0",
        }
        payload_pessoas.update(atualizacoes_pessoas)

        self._log(
            f"[ETAPA 1/4] POST {self.URL_PESSOAS} | Prestador={payload_pessoas.get('Prestador.Inscricao')} "
            f"| Tomador={payload_pessoas.get('Tomador.Inscricao') or 'Não informado'}"
        )
        resp_post_pessoas = self.http.sessao.post(
            self.URL_PESSOAS,
            data=payload_pessoas,
            headers=self._headers_nav(self.URL_PESSOAS),
            allow_redirects=False,
            timeout=30,
        )
        location_1 = resp_post_pessoas.headers.get("Location", "")
        self._log(f"[ETAPA 1/4] Resposta POST Pessoas: HTTP {resp_post_pessoas.status_code} | Location={location_1!r}")

        if resp_post_pessoas.status_code not in (301, 302, 303, 307, 308) or "Servico" not in location_1:
            soup_err = BeautifulSoup(resp_post_pessoas.content, "html.parser")
            erros = _extrair_erros_validacao(soup_err)
            raise ErroPortalEmissaoError(
                f"Portal rejeitou a etapa Pessoas (HTTP {resp_post_pessoas.status_code}): "
                f"{'; '.join(erros) or 'sem mensagem de validação explícita'}",
                etapa="pessoas",
                erros_validacao=erros,
                url_atual=str(resp_post_pessoas.url),
                html_snippet=resp_post_pessoas.text[:1500],
            )

        url_servico = urljoin(self.BASE, location_1)
        idr = _extrair_idr_da_url(url_servico)
        self._log(f"[ETAPA 1/4] Rascunho criado com sucesso! idr={idr}")

        # =====================================================================
        # ETAPA 2: /EmissorNacional/DPS/Servico?idr=...
        # =====================================================================
        self._log(f"[ETAPA 2/4] GET {url_servico}")
        resp_get_servico = self.http.enviar_requisicao(
            "GET",
            url_servico,
            headers=self._headers_nav(self.URL_PESSOAS),
        )
        soup_servico = BeautifulSoup(resp_get_servico.content, "html.parser")
        payload_servico = _extrair_campos_formulario(soup_servico)
        campos_detectados["servico"] = sorted(payload_servico.keys())
        self._log(
            f"[ETAPA 2/4] Formulário Serviço carregado (HTTP {resp_get_servico.status_code}, "
            f"{len(payload_servico)} campos detectados)."
        )

        cod_mun_prest = clean_digits(dados.codigo_municipio_prestacao or prest["codigo_municipio"])
        desc_mun_prest = _formatar_municipio_portal(cod_mun_prest, dados.descricao_municipio_prestacao)
        ctribnac_fmt = _formatar_ctribnac(dados.codigo_tributacao_nacional)
        desc_ctribnac = dados.descricao_codigo_tributacao_nacional or self._buscar_descricao_ctribnac(
            ctribnac_fmt, referer=url_servico
        )

        atualizacoes_servico = {
            "PermiteComercioExterior": payload_servico.get("PermiteComercioExterior") or "NAO",
            "LocalPrestacao.CodigoPaisPrestacao": "BR",
            "LocalPrestacao.CodigoMunicipioPrestacao": cod_mun_prest,
            "LocalPrestacao.DescricaoMunicipioPrestacao": desc_mun_prest,
            "ServicoPrestado.CodigoTributacaoNacional": ctribnac_fmt,
            "ServicoPrestado.DescricaoCodigoTributacaoNacional": desc_ctribnac or ctribnac_fmt,
            "ServicoPrestado.HaExportacaoImunidadeNaoIncidencia": "0",
            "MunicipioIncidencia.Codigo": cod_mun_prest,
            "MunicipioIncidencia.Tipo": payload_servico.get("MunicipioIncidencia.Tipo") or "1",
            "MunicipioIncidencia.EhConveniado": payload_servico.get("MunicipioIncidencia.EhConveniado") or "false",
            "MunicipioIncidencia.Nome": desc_mun_prest,
            "ServicoPrestado.CodigoComplementarMunicipalObrigatorio": payload_servico.get(
                "ServicoPrestado.CodigoComplementarMunicipalObrigatorio"
            )
                                                                      or "false",
            "ServicoPrestado.CodigoComplementarMunicipal": dados.codigo_complementar_municipal,
            "ServicoPrestado.Descricao": dados.descricao_servico,
            "ServicoPrestado.CodigoNBS": clean_digits(dados.codigo_nbs) if dados.codigo_nbs else "",
            "Complemento.InformacoesComplementares": dados.informacoes_complementares,
        }
        payload_servico.update(atualizacoes_servico)

        self._log(
            f"[ETAPA 2/4] POST {url_servico} | Município={cod_mun_prest} ({desc_mun_prest}) | cTribNac={ctribnac_fmt}"
        )
        resp_post_servico = self.http.sessao.post(
            url_servico,
            data=payload_servico,
            headers=self._headers_nav(url_servico),
            allow_redirects=False,
            timeout=30,
        )
        location_2 = resp_post_servico.headers.get("Location", "")
        self._log(f"[ETAPA 2/4] Resposta POST Serviço: HTTP {resp_post_servico.status_code} | Location={location_2!r}")

        if resp_post_servico.status_code not in (301, 302, 303, 307, 308) or "Tributacao" not in location_2:
            soup_err = BeautifulSoup(resp_post_servico.content, "html.parser")
            erros = _extrair_erros_validacao(soup_err)
            raise ErroPortalEmissaoError(
                f"Portal rejeitou a etapa Serviço (HTTP {resp_post_servico.status_code}): "
                f"{'; '.join(erros) or 'sem mensagem de validação explícita'}",
                etapa="servico",
                erros_validacao=erros,
                idr=idr,
                url_atual=url_servico,
                html_snippet=resp_post_servico.text[:1500],
            )

        url_tributacao = urljoin(self.BASE, location_2)

        # =====================================================================
        # ETAPA 3: /EmissorNacional/DPS/Tributacao?idr=...
        # =====================================================================
        self._log(f"[ETAPA 3/4] GET {url_tributacao}")
        resp_get_trib = self.http.enviar_requisicao(
            "GET",
            url_tributacao,
            headers=self._headers_nav(url_servico),
        )
        soup_trib = BeautifulSoup(resp_get_trib.content, "html.parser")
        payload_trib = _extrair_campos_formulario(soup_trib)
        campos_detectados["tributacao"] = sorted(payload_trib.keys())
        self._log(
            f"[ETAPA 3/4] Formulário Tributação carregado (HTTP {resp_get_trib.status_code}, "
            f"{len(payload_trib)} campos detectados)."
        )

        valor_servico_fmt = _formatar_valor_portal(dados.valor_servico)
        atualizacoes_trib = {
            "ISSQN.RegimeEspecialParametrizado": payload_trib.get("ISSQN.RegimeEspecialParametrizado") or "NENHUM",
            "ISSQN.AliquotaDeveSerInformada": payload_trib.get("ISSQN.AliquotaDeveSerInformada") or "False",
            "Valores.ValorServico": valor_servico_fmt,
            "Valores.ValorDescontoIncondicionado": _formatar_valor_portal(dados.valor_desconto_incondicionado),
            "Valores.ValorDescontoCondicionado": _formatar_valor_portal(dados.valor_desconto_condicionado),
            "ISSQN.TributacaoISSQN": dados.tributacao_issqn or "1",
            "ISSQN.RegimeEspecial": dados.regime_especial or "0",
            "ISSQN.HaSuspensao": payload_trib.get("ISSQN.HaSuspensao") or "NAO",
            "ISSQN.HaRetencao": dados.ha_retencao_issqn or "NAO",
            "ISSQN.AliquotaInformada": _formatar_valor_portal(dados.aliquota_issqn)
            if dados.aliquota_issqn is not None
            else "",
            "ISSQN.HaBeneficioMunicipal": payload_trib.get("ISSQN.HaBeneficioMunicipal") or "NAO",
            "ISSQN.HaDeducaoReducao": payload_trib.get("ISSQN.HaDeducaoReducao") or "NAO",
            "ValorTributos.TipoValorTributos": dados.tipo_valor_tributos or "3",
            "ValorTributos.AliquotaSN": dados.aliquota_sn or "",
        }
        payload_trib.update(atualizacoes_trib)

        self._log(f"[ETAPA 3/4] POST {url_tributacao} | ValorServico=R$ {valor_servico_fmt}")
        resp_post_trib = self.http.sessao.post(
            url_tributacao,
            data=payload_trib,
            headers=self._headers_nav(url_tributacao),
            allow_redirects=False,
            timeout=30,
        )
        location_3 = resp_post_trib.headers.get("Location", "")
        self._log(
            f"[ETAPA 3/4] Resposta POST Tributação: HTTP {resp_post_trib.status_code} | Location={location_3!r}"
        )

        if resp_post_trib.status_code not in (301, 302, 303, 307, 308) or (
                "EmitirNFSe" not in location_3 and "NFSe" not in location_3
        ):
            soup_err = BeautifulSoup(resp_post_trib.content, "html.parser")
            erros = _extrair_erros_validacao(soup_err)
            raise ErroPortalEmissaoError(
                f"Portal rejeitou a etapa Tributação (HTTP {resp_post_trib.status_code}): "
                f"{'; '.join(erros) or 'sem mensagem de validação explícita'}",
                etapa="tributacao",
                erros_validacao=erros,
                idr=idr,
                url_atual=url_tributacao,
                html_snippet=resp_post_trib.text[:1500],
            )

        url_revisao = urljoin(self.BASE, location_3)

        # =====================================================================
        # ETAPA 4: /EmissorNacional/DPS/EmitirNFSe?idr=... (Tela de Revisão)
        # =====================================================================
        self._log(f"[ETAPA 4/4] GET {url_revisao} (Tela de Revisão)")
        resp_get_revisao = self.http.enviar_requisicao(
            "GET",
            url_revisao,
            headers=self._headers_nav(url_tributacao),
        )
        soup_revisao = BeautifulSoup(resp_get_revisao.content, "html.parser")
        payload_revisao = _extrair_campos_formulario(soup_revisao)
        campos_detectados["revisao"] = sorted(payload_revisao.keys())

        titulo_revisao = soup_revisao.title.get_text(strip=True) if soup_revisao.title else ""
        btn_prosseguir = soup_revisao.find(id="btnProsseguir")
        btn_val = str(btn_prosseguir.get("value") or "DPS") if btn_prosseguir else "DPS"
        hdf_idr = soup_revisao.find(id="hdfIdr")
        idr_final = str(hdf_idr.get("value") or idr or "") if hdf_idr else (idr or "")
        url_emitir_final = f"{self.BASE}/emissornacional/{btn_val}/NFSe/Index?idr={idr_final}"
        erros_revisao = _extrair_erros_validacao(soup_revisao)

        resumo = {
            "titulo_pagina": titulo_revisao,
            "url_revisao": url_revisao,
            "btn_prosseguir_value": btn_val,
            "url_emitir_final": url_emitir_final,
            "alertas": erros_revisao,
        }
        self._log(
            f"[ETAPA 4/4] Revisão carregada (HTTP {resp_get_revisao.status_code}) | "
            f"btnProsseguir={btn_val!r} | URL emissão={url_emitir_final}"
        )

        # MODO RASCUNHO: PARA AQUI SEM DISPARAR A EMISSÃO FINAL!
        if apenas_rascunho:
            self._log(
                f"[MODO RASCUNHO] Parando ANTES da emissão final conforme solicitado. "
                f"Rascunho preservado no portal com idr={idr_final}."
            )
            return ResultadoEmissaoPortal(
                sucesso=True,
                modo="rascunho",
                idr=idr_final,
                url_rascunho=f"{self.BASE}/EmissorNacional/Notas/Rascunhos",
                url_revisao=url_revisao,
                resumo_revisao=resumo,
                campos_detectados=campos_detectados,
                erros=erros_revisao,
                logs=list(self._logs),
            )

        # =====================================================================
        # EMISSÃO FINAL (somente quando apenas_rascunho=False)
        # Conforme AssinaturaNFSe.js, o clique em #btnProsseguir redireciona via GET
        # para /emissornacional/{btn_val}/NFSe/Index?idr={idr}.
        # Usa requisição direta sem Retry automático para evitar duplicidade.
        # =====================================================================
        import requests as _requests

        self._log(f"[EMISSÃO FINAL] GET {url_emitir_final} (sem retry automático)")
        headers_finais = dict(self.http.sessao.headers)
        headers_finais.update(self._headers_nav(url_revisao))
        resp_emitir = _requests.get(
            url_emitir_final,
            headers=headers_finais,
            cookies=self.http.sessao.cookies,
            allow_redirects=True,
            timeout=60,
        )
        self._log(f"[EMISSÃO FINAL] Resposta: HTTP {resp_emitir.status_code} | URL final={resp_emitir.url}")

        chave = _extrair_chave_acesso(resp_emitir.text)
        if not chave:
            soup_final = BeautifulSoup(resp_emitir.content, "html.parser")
            erros_finais = _extrair_erros_validacao(soup_final)
            raise ErroPortalEmissaoError(
                f"Emissão final não retornou chave de acesso (HTTP {resp_emitir.status_code}): "
                f"{'; '.join(erros_finais) or 'verifique o portal'}",
                etapa="emitir",
                erros_validacao=erros_finais,
                idr=idr_final,
                url_atual=str(resp_emitir.url),
                html_snippet=resp_emitir.text[:1500],
            )

        self._log(f"[CONCLUÍDO] NFS-e emitida via Portal Nacional! Chave={chave}")
        return ResultadoEmissaoPortal(
            sucesso=True,
            modo="emitida",
            idr=idr_final,
            url_revisao=url_revisao,
            chave_acesso=chave,
            url_nota_emitida=str(resp_emitir.url),
            resumo_revisao=resumo,
            campos_detectados=campos_detectados,
            logs=list(self._logs),
        )

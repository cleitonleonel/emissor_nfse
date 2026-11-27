"""Constantes e tabelas de mapeamento do pynfse (padrão oficial NFS-e Nacional / NT 008 v1.02)."""

import json
from pathlib import Path
from typing import Dict, Optional, Tuple

# Namespaces XML oficiais SPED / NFS-e Nacional
NS_NFSE = "http://www.sped.fazenda.gov.br/nfse"
NS_DSIG = "http://www.w3.org/2000/09/xmldsig#"
NS = {"pynfse": NS_NFSE}

# Mapeamento de siglas das UFs para nomes completos dos estados brasileiros
UF_ESTADOS: Dict[str, str] = {
    "AC": "Acre",
    "AL": "Alagoas",
    "AP": "Amapá",
    "AM": "Amazonas",
    "BA": "Bahia",
    "CE": "Ceará",
    "DF": "Distrito Federal",
    "ES": "Espírito Santo",
    "GO": "Goiás",
    "MA": "Maranhão",
    "MT": "Mato Grosso",
    "MS": "Mato Grosso do Sul",
    "MG": "Minas Gerais",
    "PA": "Pará",
    "PB": "Paraíba",
    "PR": "Paraná",
    "PE": "Pernambuco",
    "PI": "Piauí",
    "RJ": "Rio de Janeiro",
    "RN": "Rio Grande do Norte",
    "RS": "Rio Grande do Sul",
    "RO": "Rondônia",
    "RR": "Roraima",
    "SC": "Santa Catarina",
    "SP": "São Paulo",
    "SE": "Sergipe",
    "TO": "Tocantins",
}

_MUNICIPIOS_FALLBACK: Dict[str, Tuple[str, str]] = {
    "3201308": ("CARIACICA", "ES"),
    "3205002": ("SERRA", "ES"),
    "3205101": ("VIANA", "ES"),
    "3205200": ("VILA VELHA", "ES"),
    "3205309": ("VITÓRIA", "ES"),
    "3550308": ("SÃO PAULO", "SP"),
    "2112803": ("VIANA", "MA"),
}


def _carregar_municipios_ibge() -> Dict[str, Tuple[str, str]]:
    """Carrega o catálogo oficial offline de municípios IBGE (5.500+ entradas, fonte RFB MIT)."""
    catalogo_path = Path(__file__).resolve().parent / "adn" / "catalogs" / "localidades_ibge.json"
    municipios: Dict[str, Tuple[str, str]] = dict(_MUNICIPIOS_FALLBACK)
    if catalogo_path.exists():
        try:
            raw = json.loads(catalogo_path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                for cod, pair in raw.items():
                    if isinstance(pair, (list, tuple)) and len(pair) == 2:
                        municipios[str(cod).zfill(7)] = (str(pair[0]), str(pair[1]))
        except Exception:
            pass
    return municipios


# Códigos IBGE (7 dígitos) -> (Nome Município, UF)
MUNICIPIOS_IBGE: Dict[str, Tuple[str, str]] = _carregar_municipios_ibge()


def resolver_municipio_ibge(codigo: Optional[str]) -> Optional[Tuple[str, str]]:
    """Resolve `(nome_municipio, uf)` a partir do código IBGE de 7 dígitos."""
    digits = "".join(ch for ch in str(codigo or "") if ch.isdigit())
    if not digits:
        return None
    return MUNICIPIOS_IBGE.get(digits.zfill(7))


# (Nome Município, UF) -> Código IBGE (7 dígitos)
# Suporta variações com ou sem acentuação para busca resiliente
MUNICIPIOS_NOME_PARA_IBGE: Dict[Tuple[str, str], str] = {
    ("CARIACICA", "ES"): "3201308",
    ("SERRA", "ES"): "3205002",
    ("VIANA", "ES"): "3205101",
    ("VILA VELHA", "ES"): "3205200",
    ("VITORIA", "ES"): "3205309",
    ("VITÓRIA", "ES"): "3205309",
    ("SAO PAULO", "SP"): "3550308",
    ("SÃO PAULO", "SP"): "3550308",
    ("VIANA", "MA"): "2112803",
}

# Descrições oficiais NT 008 v1.02 para opções do Simples Nacional (opSimpNac)
OPCAO_SIMPLES_NACIONAL_MAP: Dict[str, str] = {
    "1": "1 - Não Optante",
    "2": "2 - Optante - MEI",
    "3": "3 - Optante - ME/EPP",
    "4": "4 - Optante - Opção Pendente",
}

# Regime de Apuração dos Tributos pelo Simples Nacional (regApTribSN)
REGIME_APURACAO_SN_MAP: Dict[str, str] = {
    "1": "1 - Regime de apuração dos tributos federais e municipal pelo SN",
    "2": "2 - Regime de apuração dos tributos federais pelo SN e ISSQN por fora do SN",
    "3": "3 - Regime de apuração dos tributos federais e municipal por fora do SN",
}

# Tributação do ISSQN (tribISSQN - NT 008 v1.02)
TRIBUTACAO_ISSQN_MAP: Dict[str, str] = {
    "1": "Operação Tributável",
    "2": "Imunidade",
    "3": "Exportação de Serviço",
    "4": "Não Incidência",
}

# Tipo de Retenção do ISSQN (tpRetISSQN - NT 008 v1.02)
TIPO_RETENCAO_ISSQN_MAP: Dict[str, str] = {
    "1": "Não Retido",
    "2": "Retido pelo Tomador",
    "3": "Retido pelo Intermediário",
}

# Tipo de Retenção PIS/COFINS/CSLL (tpRetPisCofins - NT 008 v1.02 §2.4.5)
TIPO_RETENCAO_PISCOFINS_MAP: Dict[str, str] = {
    "0": "PIS/COFINS/CSLL Não Retidos",
    "1": "PIS/COFINS Retidos",
    "2": "PIS/COFINS Não Retidos",
    "3": "PIS/COFINS/CSLL Retidos",
    "4": "PIS/COFINS Retidos, CSLL Não Retido",
    "5": "PIS Retido, COFINS/CSLL Não Retido",
    "6": "COFINS Retido, PIS/CSLL Não Retido",
    "7": "PIS Não Retido, COFINS/CSLL Retidos",
    "8": "PIS/COFINS Não Retidos, CSLL Retido",
    "9": "COFINS Não Retido, PIS/CSLL Retidos",
}

# Regime Especial de Tributação (regEspTrib - NT 008 v1.02)
REGIME_ESPECIAL_TRIBUTACAO_MAP: Dict[str, str] = {
    "0": "Nenhum",
    "1": "Ato Cooperado (Cooperativa)",
    "2": "Estimativa",
    "3": "Microempresa Municipal",
    "4": "Notário ou Registrador",
    "5": "Profissional Autônomo",
    "6": "Sociedade de Profissionais",
    "9": "Outros",
}

# Tipo de Imunidade (tpImunidade - NT 008 v1.02)
TIPO_IMUNIDADE_MAP: Dict[str, str] = {
    "0": "-",
    "1": "Patrimônio, renda ou serviços, uns dos outros (CF88, Art 150, VI, a)",
    "2": "Templos de qualquer culto (CF88, Art 150, VI, b)",
    "3": "Partidos políticos, sindicatos, educação e assistência social (CF88, Art 150, VI, c)",
    "4": "Livros, jornais, periódicos e papel de impressão (CF88, Art 150, VI, d)",
    "5": "Fonogramas e videofonogramas musicais brasileiros (CF88, Art 150, VI, e)",
}

# Suspensão da Exigibilidade do ISSQN (tpSusp)
SUSPENSAO_EXIGIBILIDADE_MAP: Dict[str, str] = {
    "1": "Exigibilidade Suspensa por Decisão Judicial",
    "2": "Exigibilidade Suspensa por Processo Administrativo",
}

# Tipo de Benefício Municipal (tpBM)
TIPO_BENEFICIO_MUNICIPAL_MAP: Dict[str, str] = {
    "1": "Isenção",
    "2": "Redução da BC (%)",
    "3": "Redução da BC (R$)",
    "4": "Alíquota Diferenciada (%)",
}

# Código de Situação da NFS-e (cStat)
CSTAT_NFSE_MAP: Dict[str, str] = {
    "100": "NFS-e Regular",
    "101": "NFS-e Cancelada",
    "102": "NFS-e Substituída",
    "103": "NFS-e de Decisão Judicial ou Administrativa",
    "104": "NFS-e Emitida em Contingência",
    "105": "NFS-e de Ajuste",
}

# Finalidade da NFS-e (finNFSe)
FINALIDADE_NFSE_MAP: Dict[str, str] = {
    "0": "NFS-e regular",
    "1": "NFS-e de substituição",
    "2": "NFS-e de ajuste",
}

# Tipo de Emitente (tpEmit)
TIPO_EMITENTE_MAP: Dict[str, str] = {
    "1": "Prestador",
    "2": "Tomador",
    "3": "Intermediário",
}

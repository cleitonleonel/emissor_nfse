"""Motor Tributário da NFS-e Nacional (ISSQN, Retenções Federais e IBS/CBS - Reforma Tributária).

Implementa as regras de cálculo e validação da Nota Técnica SE/CGNFS-e v1.01 (NT 1.101 / NT 007 / NT 009),
NT 2026.005 v1.00 (Simples Nacional — gTribSN) e LC 214/2025 com aritmética decimal exata
(`decimal.Decimal` + `ROUND_HALF_EVEN`, política oficial ADR003 da Receita Federal):
- Regra E1530 (Base de Cálculo IBS/CBS vBC no Regime Regular):
  * 2026: vBC = vServ - descIncond - vCalcReeRepRes - vCalcDedRedIBSCBS - vISSQN - vPIS - vCOFINS
  * 2027..2032: vBC = vServ - descIncond - vCalcReeRepRes - vCalcDedRedIBSCBS - vISSQN
  * 2033+: vBC = vServ - descIncond - vCalcReeRepRes - vCalcDedRedIBSCBS
- Regra E0958/E0959/E0960: Compatibilidade CST x cClassTrib x cNBS e reduções oficiais por tributo.
- Suspensão / Desoneração (CST 550 / ind_desoneracao): zera grupo principal e destaca em gTribRegular.
- Compras Governamentais (Art. 473 LC 214/2025): redistribuição entre entes a partir de 2027
  via tabela oficial TRANSFERENCIA_CBS_ENTE_GOV.
- Simples Nacional (gTribSN — NT 2026.005 / NT 009 Anexo VI): 5 regimes neutros (opSimpNac 1..4 x
  regApIBSCBSSN 1..3), escolha do par de alíquotas com/sem redistribuição do ISS (Cosit 298/2019),
  Fator R (cAtivSN 09), deslocamento CBS<->IBS sem pRedutor e arredondamento de alíquota a 2 casas
  antes da multiplicação na NFS-e.
- Regra E1555 (vTotNF): em 2026 = vLiq; em 2027+ = vLiq + vCBS + vIBSTot.
"""

from __future__ import annotations

from datetime import datetime
from decimal import ROUND_HALF_EVEN, Decimal, InvalidOperation, localcontext
from typing import Any, Dict, List, Optional, Tuple, Union

from pynfse.adn.catalog_service import (
    obter_aliquota_fixa,
    obter_atividade_simples,
    obter_catalogo_simples_nacional,
    obter_cclasstrib,
    obter_indop,
    obter_servico_ctribnac,
    obter_transferencia_cbs_ente_gov,
    validar_combinacao_nbs,
    validar_nbs_aplicavel_cclasstrib,
)

NumericInput = Union[int, float, str, Decimal, None]

_ZERO = Decimal("0")
_CENTO = Decimal("100")
_Q2 = Decimal("0.01")
_Q4 = Decimal("0.0001")


# =============================================================================
# Política Oficial de Precisão Numérica (ADR003 — ABNT NBR 5891 / HALF_EVEN)
# =============================================================================


def _dec(val: NumericInput, default: str = "0") -> Decimal:
    """Converte entrada numérica/textual para `Decimal` sem ruído binário IEEE-754."""
    if val is None:
        return Decimal(default)
    if isinstance(val, Decimal):
        return val
    if isinstance(val, bool):
        return Decimal(int(val))
    try:
        txt = str(val).strip()
        if not txt:
            return Decimal(default)
        return Decimal(txt)
    except (InvalidOperation, ValueError):
        return Decimal(default)


def _arred2(val: Decimal) -> Decimal:
    """Arredonda valor monetário/alíquota 2 casas usando `ROUND_HALF_EVEN`."""
    return val.quantize(_Q2, rounding=ROUND_HALF_EVEN)


def _arred4(val: Decimal) -> Decimal:
    """Arredonda alíquota efetiva publicada a 4 casas usando `ROUND_HALF_EVEN`."""
    return val.quantize(_Q4, rounding=ROUND_HALF_EVEN)


def _div34(num: Decimal, den: Decimal) -> Decimal:
    """Executa divisão com precisão IEEE-754 decimal128 (34 dígitos, `ROUND_HALF_EVEN`)."""
    with localcontext() as ctx:
        ctx.prec = 34
        ctx.rounding = ROUND_HALF_EVEN
        return num / den


def _pct_para_fracao(pct: Decimal) -> Decimal:
    """Converte percentual em fração de forma exata (`movePointLeft(2)`)."""
    return pct.scaleb(-2)


def _f2(val: Decimal) -> float:
    """Serializa `Decimal` arredondado a 2 casas como `float` JSON-compatível."""
    return float(_arred2(val))


def _f4(val: Decimal) -> float:
    """Serializa `Decimal` arredondado a até 4 casas como `float` JSON-compatível."""
    return float(_arred4(val))


def _extrair_ano_competencia(data_competencia: Optional[str] = None, ano_competencia: Optional[int] = None) -> int:
    """Determina o ano de competência para aplicar a regra de transição correta (2026 vs 2027+)."""
    if ano_competencia and ano_competencia >= 2025:
        return int(ano_competencia)
    if data_competencia:
        limpo = data_competencia.strip()
        try:
            if "-" in limpo and len(limpo) >= 4:
                return int(limpo[:4])
            if "/" in limpo:
                partes = limpo.split("/")
                if len(partes[-1]) == 4:
                    return int(partes[-1])
        except ValueError:
            pass
    return datetime.now().year


def _renderizar_memoria_calculo(
    ct_info: Dict[str, Any],
    v_bc: Decimal,
    aliq_nom: Decimal,
    perc_red: Decimal,
    nota_extra: str = "",
) -> str:
    """Monta memória de cálculo textual a partir do template oficial da RFB."""
    template = str(ct_info.get("memoria_calculo_template") or "").strip()
    norma = str(ct_info.get("fundamentacao_curta") or ct_info.get("referencia_normativa") or "LC 214/2025").strip()
    tratamento = str(ct_info.get("nome_cst") or f"CST {ct_info.get('cst', '')}").strip()
    if template:
        texto = (
            template.replace("[norma]", norma)
            .replace("[tratamento]", tratamento)
            .replace("[base_calculo]", f"{_arred2(v_bc):.2f}")
            .replace("[aliquota_ad_valorem]", f"{_arred4(aliq_nom):.4f}".rstrip("0").rstrip("."))
            .replace("[percentual_reducao]", f"{_arred2(perc_red):.2f}")
        )
    else:
        texto = (
            f"Operação enquadrada em {norma} ({tratamento}, cClassTrib {ct_info.get('codigo', '')}). "
            f"Base de cálculo R$ {_arred2(v_bc):.2f}."
        )
    if nota_extra:
        texto = f"{texto} {nota_extra}".strip()
    return texto


# =============================================================================
# Validação de Regras de Negócio IBS/CBS (NT 1.101 / v1.01)
# =============================================================================


def validar_regras_ibscbs(
    c_class_trib: str,
    cst: Optional[str] = None,
    c_ind_op: str = "100301",
    c_trib_nac: Optional[str] = None,
    c_nbs: Optional[str] = None,
    tp_oper: Optional[int] = None,
    tp_ente_gov: Optional[int] = None,
    p_redutor_gov: Optional[float] = None,
    ind_dest: int = 0,
    tem_destinatario: bool = False,
    tem_imovel: bool = False,
    tem_ref_nfse: bool = False,
    cst_reg: Optional[str] = None,
    c_class_trib_reg: Optional[str] = None,
    p_dif_uf: Optional[float] = None,
    p_dif_mun: Optional[float] = None,
    p_dif_cbs: Optional[float] = None,
    ind_doacao: Optional[int] = None,
    v_ibs_est_cred: Optional[float] = None,
    v_cbs_est_cred: Optional[float] = None,
    data_competencia: Optional[str] = None,
    regime_prestador: Optional[str] = None,
    apurar_ibscbs_simples: bool = False,
) -> Dict[str, Any]:
    """Valida as regras de negócio de IBS/CBS da NT v1.01 (Anexo VI - RN DPS_NFS-e).

    Retorna dicionário com `valido: bool`, `erros: List[Dict]` e `avisos: List[Dict]`.
    """
    erros: List[Dict[str, str]] = []
    avisos: List[Dict[str, str]] = []

    if (regime_prestador or "").strip().lower() == "mei" and apurar_ibscbs_simples:
        erros.append(
            {
                "codigo": "VSN-019",
                "mensagem": "MEI (opSimpNac=2) é dispensado de apuração de IBS/CBS; não é permitido ativar apurar_ibscbs_simples.",
            }
        )

    cod_class = (c_class_trib or "").strip().zfill(6)
    ct_info = obter_cclasstrib(cod_class, data_competencia=data_competencia)
    if not ct_info:
        # Tenta sem filtro de vigência para diagnosticar se expirou ou inexiste
        ct_any = obter_cclasstrib(cod_class)
        if ct_any and data_competencia:
            erros.append(
                {
                    "codigo": "E0958",
                    "mensagem": (
                        f"cClassTrib '{cod_class}' não está vigente na competência '{data_competencia}' "
                        f"(vigência: {ct_any.get('dth_ini_vig')} a {ct_any.get('dth_fim_vig') or 'indeterminada'})."
                    ),
                }
            )
        else:
            erros.append(
                {
                    "codigo": "E0958",
                    "mensagem": f"cClassTrib '{cod_class}' não encontrado na tabela oficial de classificação tributária.",
                }
            )
        return {"valido": False, "erros": erros, "avisos": avisos}

    if not (ct_info.get("ind_nfse") or ct_info.get("ind_anexo_viii")):
        avisos.append(
            {
                "codigo": "W0958",
                "mensagem": f"O cClassTrib '{cod_class}' possui IndNfse=False na tabela geral; verifique se é aplicável à operação.",
            }
        )

    cst_esperado = ct_info["cst"]
    cst_informado = (cst or cst_esperado).strip().zfill(3)
    if cst_informado != cod_class[:3] or cst_informado != cst_esperado:
        erros.append(
            {
                "codigo": "E0959",
                "mensagem": (
                    f"cClassTrib '{cod_class}' não pertence ao grupo CST '{cst_informado}'. "
                    f"Os 3 primeiros dígitos devem coincidir com o CST ('{cst_esperado}')."
                ),
            }
        )

    # Validação de existência e vigência do indicador de operação (cIndOp)
    indop_norm = "".join(ch for ch in (c_ind_op or "100301") if ch.isdigit()).zfill(6)
    if data_competencia:
        indop_vigente = obter_indop(indop_norm, data_competencia=data_competencia)
        if not indop_vigente:
            indop_any = obter_indop(indop_norm)
            if indop_any:
                erros.append(
                    {
                        "codigo": "E0930",
                        "mensagem": (
                            f"cIndOp '{indop_norm}' não está vigente na competência '{data_competencia}' "
                            f"(vigência oficial: {indop_any.get('dth_ini_vig')} a {indop_any.get('dth_fim_vig') or 'indeterminada'})."
                        ),
                    }
                )
            else:
                avisos.append(
                    {
                        "codigo": "W0930",
                        "mensagem": f"cIndOp '{indop_norm}' não consta na tabela oficial de indicadores de operação.",
                    }
                )
    elif not obter_indop(indop_norm):
        avisos.append(
            {
                "codigo": "W0930",
                "mensagem": f"cIndOp '{indop_norm}' não consta na tabela oficial de indicadores de operação.",
            }
        )

    # Validação oficial de cNBS x NBS_APLICAVEL / EXCECAO_NBS_APLICAVEL (aviso preventivo W0960)
    if c_nbs:
        nbs_check = validar_nbs_aplicavel_cclasstrib(c_nbs, cod_class)
        if not nbs_check["valido"]:
            avisos.append(
                {
                    "codigo": "W0960",
                    "mensagem": nbs_check["mensagem"],
                }
            )
        if data_competencia:
            comb_check = validar_combinacao_nbs(c_nbs, cod_class, indop_norm, data_competencia=data_competencia)
            if comb_check.get("fora_de_vigencia"):
                erros.append(
                    {
                        "codigo": "E0961",
                        "mensagem": comb_check["mensagem"],
                    }
                )

    # Regra E0964 / E0965 / E0973 - Tributação Regular e Suspensão/Desoneração
    exige_trib_reg = bool(ct_info.get("ind_trib_regular") or ct_info.get("ind_desoneracao"))
    informou_trib_reg = bool(cst_reg or c_class_trib_reg)
    if exige_trib_reg and not informou_trib_reg:
        erros.append(
            {
                "codigo": "E0965",
                "mensagem": f"Grupo de tributação regular (gTribRegular) é obrigatório para o cClassTrib '{cod_class}'.",
            }
        )
    elif not exige_trib_reg and informou_trib_reg:
        erros.append(
            {
                "codigo": "E0964",
                "mensagem": f"Grupo de tributação regular (gTribRegular) não deve ser informado para o cClassTrib '{cod_class}'.",
            }
        )

    if informou_trib_reg and c_class_trib_reg:
        cod_reg = c_class_trib_reg.strip().zfill(6)
        ct_reg_info = obter_cclasstrib(cod_reg, data_competencia=data_competencia)
        if not ct_reg_info:
            erros.append(
                {
                    "codigo": "E0969",
                    "mensagem": f"cClassTribReg '{cod_reg}' inexistente na tabela oficial.",
                }
            )
        else:
            if cst_reg and cst_reg.strip().zfill(3) != cod_reg[:3]:
                erros.append(
                    {
                        "codigo": "E0970",
                        "mensagem": f"cClassTribReg '{cod_reg}' não pertence ao CSTReg '{cst_reg}'.",
                    }
                )
            if bool(ct_info.get("ind_desoneracao")) and bool(ct_reg_info.get("ind_incompativel_suspensao")):
                erros.append(
                    {
                        "codigo": "E0973",
                        "mensagem": (
                            f"cClassTribReg '{cod_reg}' é incompatível com operação sob suspensão/desoneração "
                            f"('{cod_class}')."
                        ),
                    }
                )

    # Regra E0971 / E0972 - Diferimento (gDif)
    permite_dif = bool(ct_info.get("ind_diferimento"))
    informou_dif = any(v is not None and _dec(v) > _ZERO for v in (p_dif_uf, p_dif_mun, p_dif_cbs))
    if informou_dif and not permite_dif:
        erros.append(
            {
                "codigo": "E0971",
                "mensagem": f"Grupo de diferimento (gDif) não é permitido para o cClassTrib '{cod_class}' (CST '{cst_esperado}').",
            }
        )
    elif permite_dif and not informou_dif:
        erros.append(
            {
                "codigo": "E0972",
                "mensagem": f"Grupo de diferimento (gDif) deve ser informado para o cClassTrib '{cod_class}' (CST '{cst_esperado}').",
            }
        )

    # Regra E1522 / E1523 - Compras Governamentais
    if tp_ente_gov is not None and (p_redutor_gov is None):
        avisos.append(
            {
                "codigo": "E1523",
                "mensagem": "Quando tpEnteGov é informado, o percentual redutor (pRedutor) de compras governamentais deve ser informado.",
            }
        )
    elif tp_ente_gov is None and p_redutor_gov is not None and _dec(p_redutor_gov) > _ZERO:
        erros.append(
            {
                "codigo": "E1522",
                "mensagem": "O percentual redutor para compras governamentais (pRedutor) não deve ser informado sem tpEnteGov.",
            }
        )

    # Regra E0905 / E0906 - gRefNFSe vs tpOper
    if tp_oper in (2, 3) and not tem_ref_nfse:
        erros.append(
            {
                "codigo": "E0905",
                "mensagem": f"O grupo de documentos referenciados (gRefNFSe) é obrigatório quando tpOper = {tp_oper}.",
            }
        )
    elif (tp_oper is None or tp_oper in (1, 4, 5)) and tem_ref_nfse:
        erros.append(
            {
                "codigo": "E0906",
                "mensagem": "O grupo de documentos referenciados (gRefNFSe) só pode ser informado quando tpOper = 2 ou 3.",
            }
        )

    # Regra E0910 - Destinatário vs indDest
    if ind_dest == 0 and tem_destinatario:
        erros.append(
            {
                "codigo": "E0910",
                "mensagem": "O grupo 'dest' (Destinatário) só deve ser informado quando indDest = 1.",
            }
        )

    # Regra E0931 / E0932 - Operações com Imóveis
    subitens_construcao = {
        "070201",
        "070202",
        "070401",
        "070501",
        "070502",
        "070601",
        "070602",
        "070701",
        "070801",
        "071701",
        "071901",
    }
    ctrib_limpo = "".join(ch for ch in (c_trib_nac or "") if ch.isdigit()).zfill(6) if c_trib_nac else ""
    indop_limpo = "".join(ch for ch in (c_ind_op or "") if ch.isdigit()).zfill(6)
    if ctrib_limpo in subitens_construcao and tem_imovel:
        erros.append(
            {
                "codigo": "E0931",
                "mensagem": "Não é permitido informar o grupo 'imovel' dentro de IBSCBS quando cTribNac é de construção civil (usar grupo obra do serviço).",
            }
        )
    elif ctrib_limpo not in subitens_construcao and indop_limpo in {"020101", "020201", "020301"} and not tem_imovel:
        avisos.append(
            {
                "codigo": "E0932",
                "mensagem": f"O grupo 'imovel' é exigido quando cIndOp = '{indop_limpo}' (operações com bens imóveis).",
            }
        )

    # Regra 566 / 666 / V0063 - Doação (`tpDoacao` ∈ {0, 1, 2}) e Estorno de Crédito
    tp_doacao = int(ct_info.get("tp_doacao") or (1 if cod_class in {"410003", "410026"} else 0))
    if tp_doacao == 1 and ind_doacao is None:
        erros.append(
            {
                "codigo": "E0966",
                "mensagem": f"O indicador de doação (indDoacao) é obrigatório para o cClassTrib '{cod_class}'.",
            }
        )
    elif tp_doacao == 2 and ind_doacao == 1:
        avisos.append(
            {
                "codigo": "W0966",
                "mensagem": f"cClassTrib '{cod_class}' possui tpDoacao=2 (doação com tributação condicional); confira enquadramento.",
            }
        )
    if (cod_class == "410026" or ct_info.get("ind_estorno_cred")) and ind_doacao is not None:
        if v_ibs_est_cred is None or v_cbs_est_cred is None:
            erros.append(
                {
                    "codigo": "E0967",
                    "mensagem": f"O grupo de estorno de crédito (gEstornoCred) é obrigatório para cClassTrib '{cod_class}' com indDoacao.",
                }
            )

    return {"valido": len(erros) == 0, "erros": erros, "avisos": avisos}


# =============================================================================
# Simples Nacional — gTribSN (NT 2026.005 v1.00 / NT 009 Anexo VI)
# =============================================================================


def escolher_par_aliquotas_simples(
    c_ativ_sn: Optional[str] = None,
    fator_r: Optional[bool] = None,
    impedimento_sublimite: bool = False,
    reg_ap_ibscbs_sn: Optional[int] = None,
    reg_ap_trib_sn: Optional[int] = None,
    trib_issqn: int = 1,
    tp_bm: Optional[int] = None,
    tp_ret_issqn: Optional[int] = None,
) -> Dict[str, Any]:
    """Determina o anexo e o par de alíquotas do Simples (Cosit 298/2019 — 9 regras em ordem estrita).

    Retorna `tipo_par` (`COM_REDISTRIBUICAO`, `SEM_REDISTRIBUICAO`, `PAR_UNICO`, `NAO_TRIBUTAVEL`,
    `INADMISSIVEL_NFSE`), `anexo`, `regra` e `erros`.
    """
    erros: List[Dict[str, str]] = []
    if not c_ativ_sn:
        return {
            "tipo_par": "COM_REDISTRIBUICAO",
            "anexo": None,
            "regra": "PADRAO",
            "erros": erros,
        }

    ativ = obter_atividade_simples(c_ativ_sn)
    if not ativ:
        erros.append({"codigo": "VSN-022", "mensagem": f"Atividade Simples Nacional '{c_ativ_sn}' desconhecida."})
        return {"tipo_par": "INVALIDA", "anexo": None, "regra": "CATIVSN_DESCONHECIDO", "erros": erros}

    # 1. DOCUMENTO (whitelist NFS-e tpDoc=91)
    if not ativ.get("habilitada_nfse"):
        return {
            "tipo_par": "INADMISSIVEL_NFSE",
            "anexo": None,
            "regra": "DOCUMENTO",
            "erros": erros,
        }

    # 2. ATIVIDADE_NAO_TRIBUTADA (cAtivSN = 90)
    if ativ.get("nao_tributavel"):
        return {"tipo_par": "NAO_TRIBUTAVEL", "anexo": None, "regra": "ATIVIDADE_NAO_TRIBUTADA", "erros": erros}

    # Resolução do Anexo + Fator R (atividade 09)
    if ativ.get("sujeita_fator_r"):
        if fator_r is None:
            erros.append(
                {
                    "codigo": "VSN-040",
                    "mensagem": "O indicador 'fator_r' (boolean) é obrigatório para a atividade cAtivSN='09' (Anexo III vs. V).",
                }
            )
            anexo = ativ.get("anexo_sem_fator_r")
        else:
            # Na tabela oficial V0049: atividade 09 -> anexo_sem_fator_r='III', anexo_com_fator_r='V'
            # Regra LC 123/2006: Fator R >= 28% (True) => Anexo III; < 28% (False) => Anexo V.
            anexo = "III" if fator_r else "V"
    else:
        anexo = ativ.get("anexo_sem_fator_r")

    # 3. ANEXO_SEM_ISS (I e II)
    if anexo in ("I", "II"):
        return {"tipo_par": "PAR_UNICO", "anexo": anexo, "regra": "ANEXO_SEM_ISS", "erros": erros}

    # 4. ISS_FORA_DO_SIMPLES
    if impedimento_sublimite or reg_ap_ibscbs_sn == 2 or reg_ap_trib_sn in (2, 3):
        return {"tipo_par": "SEM_REDISTRIBUICAO", "anexo": anexo, "regra": "ISS_FORA_DO_SIMPLES", "erros": erros}

    # 5. ATIVIDADE_SEM_ISS (ex: 08 contábeis ISS fixo, 11 locação bens móveis)
    if not ativ.get("iss_no_simples"):
        return {"tipo_par": "SEM_REDISTRIBUICAO", "anexo": anexo, "regra": "ATIVIDADE_SEM_ISS", "erros": erros}

    # 6. ISS_NAO_INCIDE
    if int(trib_issqn or 1) in (2, 3, 4):
        return {"tipo_par": "SEM_REDISTRIBUICAO", "anexo": anexo, "regra": "ISS_NAO_INCIDE", "erros": erros}

    # 7. ISENCAO_MUNICIPAL (tpBM=1 admitido apenas nas atividades 12 e 13 - E0536)
    if tp_bm == 1 and ativ.get("admite_beneficio_municipal"):
        return {"tipo_par": "SEM_REDISTRIBUICAO", "anexo": anexo, "regra": "ISENCAO_MUNICIPAL", "erros": erros}

    # 8. ISS_RETIDO (tpRetISSQN ∈ {2, 3})
    if tp_ret_issqn in (2, 3):
        return {"tipo_par": "SEM_REDISTRIBUICAO", "anexo": anexo, "regra": "ISS_RETIDO", "erros": erros}

    # 9. PADRAO
    return {"tipo_par": "COM_REDISTRIBUICAO", "anexo": anexo, "regra": "PADRAO", "erros": erros}


def resolver_enquadramento_simples_nfse(
    op_simp_nac: int,
    reg_ap_ibscbs_sn: Optional[int] = None,
) -> Dict[str, Any]:
    """Traduz `(opSimpNac, regApIBSCBSSN)` para um dos 5 códigos neutros oficiais da RFB."""
    if op_simp_nac in (1, 2):
        return {
            "valido": False,
            "codigo_erro": "VSN-019",
            "mensagem": "MEI (opSimpNac=2) e Não Optante (opSimpNac=1) estão fora do cálculo gTribSN do Simples Nacional.",
        }

    reg_ap = int(reg_ap_ibscbs_sn or 1)
    catalogo = obter_catalogo_simples_nacional()
    regimes_map = {r["codigo"]: r for r in catalogo.get("regimes_apuracao", [])}
    for enq in catalogo.get("enquadramentos", []):
        if (
            enq.get("vocabulario") == "NFSE"
            and enq.get("op_simp_nac") == op_simp_nac
            and enq.get("reg_ap_ibscbs_sn") == reg_ap
        ):
            reg_cd = enq["regime_codigo"]
            reg_meta = regimes_map.get(reg_cd, {})
            return {
                "valido": True,
                "regime_codigo": reg_cd,
                "calcula_tributos": bool(reg_meta.get("calcula_tributos", reg_cd != "SOMENTE_RECEITA")),
                "gera_ibs": bool(reg_meta.get("gera_ibs", reg_cd in ("SN_PLENO", "PENDENTE"))),
                "destino_devido": reg_meta.get("destino_devido", "DEVIDO"),
                "destino_pendente_suspenso": reg_meta.get("destino_pendente_suspenso", "PENDENTE_SUSPENSO"),
            }

    # Fallback determinístico alinhado à tabela oficial
    tabela_fallback = {
        (3, 1): ("SN_PLENO", True, True, "DEVIDO", "PENDENTE_SUSPENSO"),
        (3, 2): ("SN_SUBLIMITE", True, False, "DEVIDO", "PENDENTE_SUSPENSO"),
        (3, 3): ("SOMENTE_RECEITA", False, False, "NAO_APLICAVEL", "NAO_APLICAVEL"),
        (4, 1): ("PENDENTE", True, True, "PENDENTE_SUSPENSO", "ZERO"),
        (4, 2): ("PENDENTE_SUBLIMITE", True, False, "PENDENTE_SUSPENSO", "ZERO"),
        (4, 3): ("SOMENTE_RECEITA", False, False, "NAO_APLICAVEL", "NAO_APLICAVEL"),
    }
    entry = tabela_fallback.get((op_simp_nac, reg_ap))
    if not entry:
        return {
            "valido": False,
            "codigo_erro": "VSN-019",
            "mensagem": f"Combinação inválida de opSimpNac={op_simp_nac} e regApIBSCBSSN={reg_ap}.",
        }
    return {
        "valido": True,
        "regime_codigo": entry[0],
        "calcula_tributos": entry[1],
        "gera_ibs": entry[2],
        "destino_devido": entry[3],
        "destino_pendente_suspenso": entry[4],
    }


def _obter_fator_compra_gov_simples(data_competencia: Optional[str], ano: int) -> Decimal:
    """Retorna o fator `f` (0.00 a 1.00) de deslocamento CBS->IBS para compras gov no Simples."""
    catalogo = obter_catalogo_simples_nacional()
    tabela = catalogo.get("transicao_compra_gov") or []
    data_ref = f"{ano}-06-01"
    if data_competencia:
        limpo = data_competencia.strip()
        if len(limpo) >= 10 and limpo[4] == "-":
            data_ref = limpo[:10]
    for row in tabela:
        ini = str(row.get("inicio_vigencia") or "")
        fim = str(row.get("fim_vigencia") or "9999-12-31")
        if ini <= data_ref <= fim:
            return _dec(row.get("fator", 0))
    if ano <= 2028:
        return Decimal("0.00")
    if ano == 2029:
        return Decimal("0.10")
    if ano == 2030:
        return Decimal("0.20")
    if ano == 2031:
        return Decimal("0.30")
    if ano == 2032:
        return Decimal("0.40")
    return Decimal("1.00")


def calcular_ibscbs_simples_nacional(
    base_receita_bruta_sn: NumericInput,
    c_class_trib: str = "000001",
    op_simp_nac: int = 3,
    reg_ap_ibscbs_sn: int = 1,
    p_ibs_sn: NumericInput = None,
    p_cbs_sn: NumericInput = None,
    c_ativ_sn: Optional[str] = None,
    fator_r: Optional[bool] = None,
    tp_ente_gov: Optional[int] = None,
    data_competencia: Optional[str] = None,
    ano_competencia: Optional[int] = None,
    impedimento_sublimite: bool = False,
    reg_ap_trib_sn: Optional[int] = None,
    trib_issqn: int = 1,
    tp_bm: Optional[int] = None,
    tp_ret_issqn: Optional[int] = None,
) -> Dict[str, Any]:
    """Calcula o bloco `gTribSN` (IBS/CBS por dentro do Simples Nacional na NFS-e — NT 2026.005 / NT 009).

    Segue estritamente `ReceitaFederal/calculadora-rtc-simples-nacional`:
    - Recebe `p_ibs_sn` e `p_cbs_sn` com até 34 casas decimais (texto/Decimal do PGDAS-D).
    - Aplica regra específica da NFS-e: somente `tpRBSN == 1` gera tributação (`fator=1.0`).
    - Não aplica `pRedutor` em compras governamentais; aplica apenas deslocamento CBS<->IBS.
    - Na NFS-e (`tpDoc=91`), arredonda `pIBSSN` e `pCBSSN` a 2 casas (`ROUND_HALF_EVEN`) ANTES
      de multiplicar `vRBSNitem` (Anexo VI regras 200/202/205/206).
    """
    ano = _extrair_ano_competencia(data_competencia, ano_competencia)
    v_base_sn = max(_ZERO, _arred2(_dec(base_receita_bruta_sn)))
    cod_class = (c_class_trib or "000001").strip().zfill(6)
    ct_info = obter_cclasstrib(cod_class) or {"codigo": cod_class, "tp_rbsn": 1, "ind_possui_ajuste": False}
    tp_rbsn = int(ct_info.get("tp_rbsn") if ct_info.get("tp_rbsn") is not None else 1)

    enq = resolver_enquadramento_simples_nfse(op_simp_nac=op_simp_nac, reg_ap_ibscbs_sn=reg_ap_ibscbs_sn)
    if not enq["valido"]:
        return {
            "estado": "INCONSISTENCIA_ENTRADA",
            "motivo_estado": enq["codigo_erro"],
            "erros": [{"codigo": enq["codigo_erro"], "mensagem": enq["mensagem"]}],
            "vRBSNitem": 0.0,
            "tpRBSN": tp_rbsn,
            "vIBSSN": 0.0,
            "vIBSPendSusp": 0.0,
            "vCBSSN": 0.0,
            "vCBSPendSusp": 0.0,
        }

    regime_cd = enq["regime_codigo"]
    erros: List[Dict[str, str]] = []

    if ct_info.get("ind_possui_ajuste"):
        return {
            "estado": "NAO_IMPLEMENTADO",
            "motivo_estado": "VSN-027",
            "regime_codigo": regime_cd,
            "erros": [
                {
                    "codigo": "VSN-027",
                    "mensagem": f"cClassTrib '{cod_class}' exige ajuste específico ainda não implementado para Simples Nacional.",
                }
            ],
            "vRBSNitem": _f2(v_base_sn if tp_rbsn in (1, 2, 3, 4, 5) else _ZERO),
            "tpRBSN": tp_rbsn,
            "vIBSSN": 0.0,
            "vIBSPendSusp": 0.0,
            "vCBSSN": 0.0,
            "vCBSPendSusp": 0.0,
        }

    # Escolha do par de alíquotas (Cosit 298/2019)
    par_info = escolher_par_aliquotas_simples(
        c_ativ_sn=c_ativ_sn,
        fator_r=fator_r,
        impedimento_sublimite=impedimento_sublimite,
        reg_ap_ibscbs_sn=reg_ap_ibscbs_sn,
        reg_ap_trib_sn=reg_ap_trib_sn,
        trib_issqn=trib_issqn,
        tp_bm=tp_bm,
        tp_ret_issqn=tp_ret_issqn,
    )
    erros.extend(par_info["erros"])

    # Regra UB14-90: cAtivSN=90 (não tributável) vedada para tpRBSN 1..5
    if par_info["tipo_par"] == "NAO_TRIBUTAVEL" and tp_rbsn in (1, 2, 3, 4, 5):
        erros.append(
            {
                "codigo": "VSN-023",
                "mensagem": f"Atividade cAtivSN='{c_ativ_sn}' (não tributável) é incompatível com tpRBSN={tp_rbsn}.",
            }
        )

    # Na NFS-e (tpDoc=91): compoe_receita para tpRBSN in (1..5), mas SOMENTE tpRBSN == 1 tributa!
    compoe_receita = tp_rbsn in (1, 2, 3, 4, 5)
    v_rbsn_item = v_base_sn if compoe_receita else _ZERO
    fator_receita = Decimal("1.0") if tp_rbsn == 1 else _ZERO
    v_bc_sn = _arred2(v_rbsn_item * fator_receita)

    if par_info["tipo_par"] == "INADMISSIVEL_NFSE":
        return {
            "estado": "NAO_CALCULADO",
            "motivo_estado": "CATIVSN_INADMISSIVEL_NO_DOCUMENTO",
            "regime_codigo": regime_cd,
            "par_aliquotas": par_info,
            "vRBSNitem": _f2(v_rbsn_item),
            "tpRBSN": tp_rbsn,
            "vBC": _f2(v_bc_sn),
            "pIBSSN": 0.0,
            "vIBSSN": 0.0,
            "vIBSPendSusp": 0.0,
            "pCBSSN": 0.0,
            "vCBSSN": 0.0,
            "vCBSPendSusp": 0.0,
            "erros": erros,
        }

    if not enq["calcula_tributos"]:
        return {
            "estado": "NAO_CALCULADO",
            "motivo_estado": "REGIME_SOMENTE_RECEITA",
            "regime_codigo": regime_cd,
            "par_aliquotas": par_info,
            "vRBSNitem": _f2(v_rbsn_item),
            "tpRBSN": tp_rbsn,
            "vBC": _f2(v_bc_sn),
            "pIBSSN": 0.0,
            "vIBSSN": 0.0,
            "vIBSPendSusp": 0.0,
            "pCBSSN": 0.0,
            "vCBSSN": 0.0,
            "vCBSPendSusp": 0.0,
            "erros": erros,
        }

    # Alíquotas de entrada (preservam precisão integral do PGDAS-D)
    p_ibs_in = _dec(p_ibs_sn) if enq["gera_ibs"] else _ZERO
    p_cbs_in = _dec(p_cbs_sn)

    # Deslocamento de compras governamentais no Simples (SEM pRedutor)
    fator_gov_sn = _ZERO
    if tp_ente_gov is not None and fator_receita > _ZERO:
        if int(tp_ente_gov) == 1:  # União
            p_cbs_calc = p_cbs_in + p_ibs_in
            p_ibs_calc = _ZERO
        elif int(tp_ente_gov) in (2, 3, 4):  # Estado, DF ou Município
            fator_gov_sn = _obter_fator_compra_gov_simples(data_competencia, ano)
            p_ibs_calc = p_ibs_in + (fator_gov_sn * p_cbs_in)
            p_cbs_calc = (Decimal("1") - fator_gov_sn) * p_cbs_in
        else:
            p_ibs_calc, p_cbs_calc = p_ibs_in, p_cbs_in
    else:
        p_ibs_calc, p_cbs_calc = p_ibs_in, p_cbs_in

    # Exceção obrigatória NFS-e (tpDoc=91, Anexo VI regras 200/202/205/206):
    # Arredondar pIBSSN e pCBSSN a 2 casas (HALF_EVEN) ANTES de multiplicar a base!
    p_ibs_pub = _arred2(p_ibs_calc) if (enq["gera_ibs"] and fator_receita > _ZERO) else _ZERO
    p_cbs_pub = _arred2(p_cbs_calc) if fator_receita > _ZERO else _ZERO

    v_ibs_calc = _arred2(v_bc_sn * _pct_para_fracao(p_ibs_pub)) if (enq["gera_ibs"] and fator_receita > _ZERO) else _ZERO
    v_cbs_calc = _arred2(v_bc_sn * _pct_para_fracao(p_cbs_pub)) if fator_receita > _ZERO else _ZERO

    destino = enq["destino_devido"]
    if destino == "PENDENTE_SUSPENSO":
        v_ibs_devido, v_ibs_pend = _ZERO, v_ibs_calc
        v_cbs_devido, v_cbs_pend = _ZERO, v_cbs_calc
    else:
        v_ibs_devido, v_ibs_pend = v_ibs_calc, _ZERO
        v_cbs_devido, v_cbs_pend = v_cbs_calc, _ZERO

    estado = "INCONSISTENCIA_ENTRADA" if erros else "CALCULADO"
    memoria = (
        f"Simples Nacional ({regime_cd}, tpRBSN={tp_rbsn}, par={par_info['tipo_par']}, anexo={par_info['anexo'] or '-'}): "
        f"vRBSNitem=R$ {_arred2(v_rbsn_item):.2f}, pIBSSN={p_ibs_pub:.2f}% (vIBSSN=R$ {v_ibs_devido:.2f}, "
        f"pend=R$ {v_ibs_pend:.2f}), pCBSSN={p_cbs_pub:.2f}% (vCBSSN=R$ {v_cbs_devido:.2f}, pend=R$ {v_cbs_pend:.2f})."
    )

    return {
        "estado": estado,
        "regime_codigo": regime_cd,
        "gera_ibs_no_sn": enq["gera_ibs"],
        "par_aliquotas": par_info,
        "vRBSNitem": _f2(v_rbsn_item),
        "tpRBSN": tp_rbsn,
        "vBC": _f2(v_bc_sn),
        "pIBSSN": _f2(p_ibs_pub),
        "vIBSSN": _f2(v_ibs_devido),
        "vIBSPendSusp": _f2(v_ibs_pend),
        "pCBSSN": _f2(p_cbs_pub),
        "vCBSSN": _f2(v_cbs_devido),
        "vCBSPendSusp": _f2(v_cbs_pend),
        "total_devido_sn": _f2(v_ibs_devido + v_cbs_devido),
        "fator_compra_gov_sn": float(fator_gov_sn),
        "memoria_calculo": memoria,
        "erros": erros,
    }


# =============================================================================
# Motor Unificado de Cálculo da NFS-e (ISSQN + Federais + IBS/CBS + gTribSN)
# =============================================================================


def calcular_tributacao(
    valor_servicos: NumericInput,
    regime_prestador: str = "normal",
    cClassTrib: str = "000001",
    cst: Optional[str] = None,
    cIndOp: str = "100301",
    cTribNac: Optional[str] = None,
    cNBS: Optional[str] = None,
    data_competencia: Optional[str] = None,
    ano_competencia: Optional[int] = None,
    # Descontos, deduções e reembolsos
    desconto_incondicionado: NumericInput = 0.0,
    desconto_condicionado: NumericInput = 0.0,
    deducao_reducao_iss: NumericInput = 0.0,
    reembolso_repasse_ressarcimento: NumericInput = 0.0,
    deducao_reducao_ibscbs: NumericInput = 0.0,
    # ISSQN
    aliquota_iss_informada: Optional[NumericInput] = None,
    iss_retido: bool = False,
    tp_ret_issqn: Optional[int] = None,
    trib_issqn: int = 1,
    tp_bm: Optional[int] = None,
    # Retenções e Tributos Federais (PIS/COFINS/IRRF/CSLL/INSS)
    reter_federais: bool = False,
    cst_pis_cofins: str = "01",
    p_aliq_pis: Optional[NumericInput] = None,
    p_aliq_cofins: Optional[NumericInput] = None,
    v_pis_informado: Optional[NumericInput] = None,
    v_cofins_informado: Optional[NumericInput] = None,
    tp_ret_pis_cofins: str = "2",
    v_irrf_informado: Optional[NumericInput] = None,
    v_csll_informado: Optional[NumericInput] = None,
    v_inss_informado: Optional[NumericInput] = None,
    # Alíquotas IBS / CBS
    p_ibs_uf: Optional[NumericInput] = None,
    p_ibs_mun: Optional[NumericInput] = None,
    p_cbs: Optional[NumericInput] = None,
    p_red_aliq_uf: Optional[NumericInput] = None,
    p_red_aliq_mun: Optional[NumericInput] = None,
    p_red_aliq_cbs: Optional[NumericInput] = None,
    # Compras Governamentais
    tp_ente_gov: Optional[int] = None,
    p_redutor_gov: Optional[NumericInput] = None,
    # Diferimento
    p_dif_uf: Optional[NumericInput] = None,
    p_dif_mun: Optional[NumericInput] = None,
    p_dif_cbs: Optional[NumericInput] = None,
    # Crédito Presumido
    c_cred_pres: Optional[str] = None,
    p_cred_pres_ibs: Optional[NumericInput] = None,
    p_cred_pres_cbs: Optional[NumericInput] = None,
    # Tributação Regular
    cst_reg: Optional[str] = None,
    c_class_trib_reg: Optional[str] = None,
    p_aliq_reg_ibs_uf: Optional[NumericInput] = None,
    p_aliq_reg_ibs_mun: Optional[NumericInput] = None,
    p_aliq_reg_cbs: Optional[NumericInput] = None,
    # Doação / Estorno de Crédito
    ind_doacao: Optional[int] = None,
    v_ibs_est_cred: Optional[NumericInput] = None,
    v_cbs_est_cred: Optional[NumericInput] = None,
    # Opções Simples Nacional (por fora / gTribSN NT 2026.005)
    apurar_ibscbs_simples: bool = False,
    p_tot_trib_sn: Optional[NumericInput] = None,
    op_simp_nac: Optional[int] = None,
    reg_ap_ibscbs_sn: Optional[int] = None,
    reg_ap_trib_sn: Optional[int] = None,
    c_ativ_sn: Optional[str] = None,
    fator_r: Optional[bool] = None,
    p_ibs_sn: Optional[NumericInput] = None,
    p_cbs_sn: Optional[NumericInput] = None,
    impedimento_sublimite: bool = False,
    # Backwards-compatibility aliases
    aliquota_cbs_teste: Optional[NumericInput] = None,
    aliquota_ibs_teste: Optional[NumericInput] = None,
) -> Dict[str, Any]:
    """Calcula todos os tributos da NFS-e (ISSQN, Federais, IBS/CBS e gTribSN) com `Decimal` (`ROUND_HALF_EVEN`)."""
    v_serv = _arred2(_dec(valor_servicos))
    v_desc_incond = _arred2(_dec(desconto_incondicionado))
    v_desc_cond = _arred2(_dec(desconto_condicionado))
    v_calc_dr = _arred2(_dec(deducao_reducao_iss))
    v_ree_rep_res = _arred2(_dec(reembolso_repasse_ressarcimento))
    v_ded_red_ibscbs = _arred2(_dec(deducao_reducao_ibscbs))

    ano = _extrair_ano_competencia(data_competencia, ano_competencia)
    regime = (regime_prestador or "normal").strip().lower()

    # 1. Classificação Tributária (CST e cClassTrib)
    cod_class = (cClassTrib or "000001").strip().zfill(6)
    ct_info = obter_cclasstrib(cod_class) or {
        "codigo": cod_class,
        "cst": (cst or cod_class[:3]).zfill(3),
        "nome": "Classificação Tributária",
        "perc_red_ibs": 0.0,
        "perc_red_ibs_uf": 0.0,
        "perc_red_ibs_mun": 0.0,
        "perc_red_cbs": 0.0,
        "ind_exige_trib": True,
        "ind_trib_regular": False,
        "ind_desoneracao": False,
        "ind_permite_cred_pres": False,
        "ind_diferimento": False,
        "ind_reducao_aliq": False,
        "ind_reducao_bc": False,
        "ind_estorno_cred": False,
        "tipo_aliq": "Padrão",
        "tp_doacao": 0,
        "tp_rbsn": 1,
    }
    cst_final = (cst or ct_info.get("cst") or cod_class[:3]).strip().zfill(3)

    # 2. Cálculo do ISSQN (Regra 53 a 56 - RN DPS_NFS-e)
    v_bc_issqn = max(_ZERO, _arred2(v_serv - v_desc_incond - v_calc_dr - v_ree_rep_res))
    if regime == "mei":
        aliquota_iss = _dec(aliquota_iss_informada, "0")
    elif regime == "simples":
        aliquota_iss = _dec(aliquota_iss_informada, "2") if aliquota_iss_informada is not None else Decimal("2")
    else:
        aliquota_iss = _dec(aliquota_iss_informada, "5") if aliquota_iss_informada is not None else Decimal("5")

    # Limite constitucional de 5% (Regra E1300)
    aliquota_iss = min(max(aliquota_iss, _ZERO), Decimal("5"))

    if int(trib_issqn) == 1 and regime != "mei":
        v_issqn = _arred2(v_bc_issqn * _pct_para_fracao(aliquota_iss))
    else:
        v_issqn = _arred2(_ZERO)

    tp_ret_iss_final = int(tp_ret_issqn) if tp_ret_issqn is not None else (2 if iss_retido else 1)
    is_iss_retido = tp_ret_iss_final in (2, 3) or bool(iss_retido)
    v_issqn_retido = v_issqn if is_iss_retido else _arred2(_ZERO)

    # 3. Cálculo dos Tributos e Retenções Federais (PIS, COFINS, IRRF, CSLL, INSS)
    v_bc_pis_cofins = max(_ZERO, _arred2(v_serv - v_desc_incond))
    if v_pis_informado is not None or v_cofins_informado is not None:
        aliq_pis = _dec(p_aliq_pis, "0.65") if p_aliq_pis is not None else Decimal("0.65")
        aliq_cofins = _dec(p_aliq_cofins, "3.00") if p_aliq_cofins is not None else Decimal("3.00")
        v_pis = _arred2(_dec(v_pis_informado))
        v_cofins = _arred2(_dec(v_cofins_informado))
        if reter_federais and tp_ret_pis_cofins == "2":
            tp_ret_pis_cofins = "1"
    elif p_aliq_pis is not None or p_aliq_cofins is not None:
        aliq_pis = _dec(p_aliq_pis)
        aliq_cofins = _dec(p_aliq_cofins)
        v_pis = _arred2(v_bc_pis_cofins * _pct_para_fracao(aliq_pis))
        v_cofins = _arred2(v_bc_pis_cofins * _pct_para_fracao(aliq_cofins))
        if reter_federais and tp_ret_pis_cofins == "2":
            tp_ret_pis_cofins = "1"
    elif regime == "normal" and reter_federais:
        aliq_pis = Decimal("0.65")
        aliq_cofins = Decimal("3.00")
        v_pis = _arred2(v_bc_pis_cofins * _pct_para_fracao(aliq_pis))
        v_cofins = _arred2(v_bc_pis_cofins * _pct_para_fracao(aliq_cofins))
        tp_ret_pis_cofins = "1"
    else:
        aliq_pis = _ZERO
        aliq_cofins = _ZERO
        v_pis = _arred2(_ZERO)
        v_cofins = _arred2(_ZERO)

    if v_irrf_informado is not None:
        v_irrf = _arred2(_dec(v_irrf_informado))
    elif regime == "normal" and reter_federais:
        v_irrf = _arred2(v_bc_pis_cofins * Decimal("0.015"))
    else:
        v_irrf = _arred2(_ZERO)

    if v_csll_informado is not None:
        v_csll = _arred2(_dec(v_csll_informado))
    elif regime == "normal" and reter_federais:
        v_csll = _arred2(v_bc_pis_cofins * Decimal("0.010"))
    else:
        v_csll = _arred2(_ZERO)

    v_inss = _arred2(_dec(v_inss_informado))

    if tp_ret_pis_cofins == "1" or reter_federais:
        v_ret_pis_cofins = _arred2(v_pis + v_cofins)
    elif tp_ret_pis_cofins == "3":
        v_ret_pis_cofins = v_pis
    elif tp_ret_pis_cofins == "4":
        v_ret_pis_cofins = v_cofins
    else:
        v_ret_pis_cofins = _arred2(_ZERO)

    total_retencoes_federais = _arred2(v_ret_pis_cofins + v_irrf + v_csll + v_inss)
    v_total_ret = _arred2(v_issqn_retido + total_retencoes_federais)

    # Regra 58 (E1508): vLiq = vServ - vDescIncond - vDescCond - vTotalRet
    v_liq = max(_ZERO, _arred2(v_serv - v_desc_incond - v_desc_cond - v_total_ret))

    # 4. Base de Cálculo do IBS e da CBS (Regra 67 / E1530)
    if ano <= 2026:
        v_bc_ibscbs = max(
            _ZERO,
            _arred2(v_serv - v_desc_incond - v_ree_rep_res - v_ded_red_ibscbs - v_issqn - v_pis - v_cofins),
        )
        regra_vbc_aplicada = "2026 (vServ - descIncond - vCalcReeRepRes - vCalcDedRedIBSCBS - vISSQN - vPIS - vCOFINS)"
    elif ano <= 2032:
        v_bc_ibscbs = max(
            _ZERO,
            _arred2(v_serv - v_desc_incond - v_ree_rep_res - v_ded_red_ibscbs - v_issqn),
        )
        regra_vbc_aplicada = "2027-2032 (vServ - descIncond - vCalcReeRepRes - vCalcDedRedIBSCBS - vISSQN)"
    else:
        v_bc_ibscbs = max(
            _ZERO,
            _arred2(v_serv - v_desc_incond - v_ree_rep_res - v_ded_red_ibscbs),
        )
        regra_vbc_aplicada = "2033+ (vServ - descIncond - vCalcReeRepRes - vCalcDedRedIBSCBS)"

    # 4b. Simples Nacional gTribSN (quando configurado para apuração SN com regApIBSCBSSN / alíquotas SN)
    g_trib_sn: Optional[Dict[str, Any]] = None
    is_sn_sublimite_hibrido = False
    is_sn_por_fora_explicito = False
    if regime == "simples" and (
        reg_ap_ibscbs_sn is not None
        or op_simp_nac in (3, 4)
        or p_ibs_sn is not None
        or p_cbs_sn is not None
    ):
        op_sn_efetivo = int(op_simp_nac or 3)
        reg_ap_sn_efetivo = int(reg_ap_ibscbs_sn or (3 if apurar_ibscbs_simples else 1))
        v_base_sn = max(_ZERO, _arred2(v_serv - v_desc_incond - v_ree_rep_res - v_ded_red_ibscbs))
        g_trib_sn = calcular_ibscbs_simples_nacional(
            base_receita_bruta_sn=v_base_sn,
            c_class_trib=cod_class,
            op_simp_nac=op_sn_efetivo,
            reg_ap_ibscbs_sn=reg_ap_sn_efetivo,
            p_ibs_sn=p_ibs_sn,
            p_cbs_sn=p_cbs_sn,
            c_ativ_sn=c_ativ_sn,
            fator_r=fator_r,
            tp_ente_gov=tp_ente_gov,
            data_competencia=data_competencia,
            ano_competencia=ano,
            impedimento_sublimite=impedimento_sublimite,
            reg_ap_trib_sn=reg_ap_trib_sn,
            trib_issqn=trib_issqn,
            tp_bm=tp_bm,
            tp_ret_issqn=tp_ret_iss_final,
        )
        if g_trib_sn.get("regime_codigo") in ("SN_SUBLIMITE", "PENDENTE_SUBLIMITE"):
            is_sn_sublimite_hibrido = True
        elif g_trib_sn.get("regime_codigo") == "SOMENTE_RECEITA":
            is_sn_por_fora_explicito = True

    # 5. Alíquotas Nominais e Reduções de Alíquota IBS (UF e Mun) e CBS (União)
    aliq_fixa = obter_aliquota_fixa(cod_class, data_competencia=data_competencia or f"{ano}-06-01")
    aliquotas_simuladas_2027 = False

    if p_ibs_uf is not None:
        aliq_ibs_uf_nom = _dec(p_ibs_uf)
    elif aliquota_ibs_teste is not None:
        aliq_ibs_uf_nom = _dec(aliquota_ibs_teste)
    elif aliq_fixa and aliq_fixa.get("ibs_uf") is not None:
        aliq_ibs_uf_nom = _dec(aliq_fixa["ibs_uf"])
    elif ano <= 2026:
        aliq_ibs_uf_nom = Decimal("0.10")
    else:
        aliq_ibs_uf_nom = Decimal("8.85")
        aliquotas_simuladas_2027 = True

    if p_ibs_mun is not None:
        aliq_ibs_mun_nom = _dec(p_ibs_mun)
    elif aliq_fixa and aliq_fixa.get("ibs_mun") is not None:
        aliq_ibs_mun_nom = _dec(aliq_fixa["ibs_mun"])
    elif ano <= 2026:
        aliq_ibs_mun_nom = Decimal("0.00")
    else:
        aliq_ibs_mun_nom = Decimal("8.85")
        aliquotas_simuladas_2027 = True

    if p_cbs is not None:
        aliq_cbs_nom = _dec(p_cbs)
    elif aliquota_cbs_teste is not None:
        aliq_cbs_nom = _dec(aliquota_cbs_teste)
    elif aliq_fixa and aliq_fixa.get("cbs") is not None:
        aliq_cbs_nom = _dec(aliq_fixa["cbs"])
    elif ano <= 2026:
        aliq_cbs_nom = Decimal("0.90")
    else:
        aliq_cbs_nom = Decimal("8.80")
        aliquotas_simuladas_2027 = True

    # Reduções da tabela cClassTrib (suporta UF != Mun da base V0073)
    red_ibs_uf_cat = _dec(ct_info.get("perc_red_ibs_uf", ct_info.get("perc_red_ibs", 0)))
    red_ibs_mun_cat = _dec(ct_info.get("perc_red_ibs_mun", ct_info.get("perc_red_ibs", 0)))
    red_cbs_cat = _dec(ct_info.get("perc_red_cbs", 0))

    red_uf = _dec(p_red_aliq_uf) if p_red_aliq_uf is not None else red_ibs_uf_cat
    red_mun = _dec(p_red_aliq_mun) if p_red_aliq_mun is not None else red_ibs_mun_cat
    red_cbs = _dec(p_red_aliq_cbs) if p_red_aliq_cbs is not None else red_cbs_cat
    red_gov = _dec(p_redutor_gov) if tp_ente_gov is not None else _ZERO

    # Suspensão / Desoneração (CST 550 / ind_desoneracao) zera o grupo principal!
    ind_desoneracao = bool(ct_info.get("ind_desoneracao")) or (cst_final == "550")
    exige_trib = bool(ct_info.get("ind_exige_trib", True)) and cst_final not in {"400", "410"} and not ind_desoneracao

    # MEI é SEMPRE dispensado de IBS/CBS (regra VSN-019); Simples só apura no grupo regular
    # quando apurar_ibscbs_simples=True, regApIBSCBSSN=3 (SOMENTE_RECEITA) ou em sublimite (apenas IBS!)
    is_mei = regime == "mei"
    is_simples_dispensado = is_mei or (
        regime == "simples"
        and not apurar_ibscbs_simples
        and not is_sn_por_fora_explicito
        and not is_sn_sublimite_hibrido
    )

    fator_gov = Decimal("1") - _pct_para_fracao(red_gov)
    if not exige_trib or is_simples_dispensado:
        aliq_base_uf = _arred4(_ZERO)
        aliq_base_mun = _arred4(_ZERO)
        aliq_base_cbs = _arred4(_ZERO)
    else:
        aliq_base_uf = _arred4(aliq_ibs_uf_nom * (Decimal("1") - _pct_para_fracao(red_uf)) * fator_gov)
        aliq_base_mun = _arred4(aliq_ibs_mun_nom * (Decimal("1") - _pct_para_fracao(red_mun)) * fator_gov)
        # No Simples com excesso de sublimite, CBS fica no gTribSN e somente IBS vai no grupo regular
        aliq_base_cbs = (
            _arred4(_ZERO)
            if is_sn_sublimite_hibrido
            else _arred4(aliq_cbs_nom * (Decimal("1") - _pct_para_fracao(red_cbs)) * fator_gov)
        )

    # 5b. Compras Governamentais Art. 473 LC 214/2025 — Redistribuição entre entes (2027+)
    def _aplicar_redistribuicao_gov(
        a_uf: Decimal, a_mun: Decimal, a_cbs: Decimal
    ) -> Tuple[Decimal, Decimal, Decimal, Decimal, bool]:
        if tp_ente_gov is None or ano < 2027:
            return a_uf, a_mun, a_cbs, _ZERO, False
        ente = int(tp_ente_gov)
        if ente == 1:  # União
            return _arred4(_ZERO), _arred4(_ZERO), _arred4(a_cbs + a_uf + a_mun), _CENTO, True
        if ente in (2, 3, 4):  # Estado (2), DF (3), Município (4)
            perc_transf = _dec(obter_transferencia_cbs_ente_gov(data_competencia, ano))
            soma_total = a_cbs + a_uf + a_mun
            cbs_final = _arred4(a_cbs * (Decimal("1") - _pct_para_fracao(perc_transf)))
            complemento = _arred4(soma_total - cbs_final)
            if ente in (2, 3):  # Estado / DF
                return complemento, _arred4(_ZERO), cbs_final, perc_transf, True
            return _arred4(_ZERO), complemento, cbs_final, perc_transf, True
        return a_uf, a_mun, a_cbs, _ZERO, False

    aliq_efet_uf, aliq_efet_mun, aliq_efet_cbs, perc_transf_cbs_gov, houve_redistribuicao_gov = (
        _aplicar_redistribuicao_gov(aliq_base_uf, aliq_base_mun, aliq_base_cbs)
        if (exige_trib and not is_simples_dispensado)
        else (aliq_base_uf, aliq_base_mun, aliq_base_cbs, _ZERO, False)
    )

    # Valores brutos exatos (ADR003: vDif usa o bruto exato ANTES do arredondamento a 2 casas!)
    v_ibs_uf_bruto_exato = v_bc_ibscbs * _pct_para_fracao(aliq_efet_uf)
    v_ibs_mun_bruto_exato = v_bc_ibscbs * _pct_para_fracao(aliq_efet_mun)
    v_cbs_bruto_exato = v_bc_ibscbs * _pct_para_fracao(aliq_efet_cbs)

    v_ibs_uf_bruto = _arred2(v_ibs_uf_bruto_exato)
    v_ibs_mun_bruto = _arred2(v_ibs_mun_bruto_exato)
    v_cbs_bruto = _arred2(v_cbs_bruto_exato)

    # 6. Diferimento (gDif - ADR003: vDif = arred2(tributoExato * pDif / 100))
    perc_dif_uf = _dec(p_dif_uf)
    perc_dif_mun = _dec(p_dif_mun)
    perc_dif_cbs = _dec(p_dif_cbs)

    v_dif_uf = _arred2(v_ibs_uf_bruto_exato * _pct_para_fracao(perc_dif_uf)) if perc_dif_uf > _ZERO else _arred2(_ZERO)
    v_dif_mun = (
        _arred2(v_ibs_mun_bruto_exato * _pct_para_fracao(perc_dif_mun)) if perc_dif_mun > _ZERO else _arred2(_ZERO)
    )
    v_dif_cbs = _arred2(v_cbs_bruto_exato * _pct_para_fracao(perc_dif_cbs)) if perc_dif_cbs > _ZERO else _arred2(_ZERO)

    v_ibs_uf = max(_ZERO, _arred2(v_ibs_uf_bruto - v_dif_uf))
    v_ibs_mun = max(_ZERO, _arred2(v_ibs_mun_bruto - v_dif_mun))
    v_ibs_tot = _arred2(v_ibs_uf + v_ibs_mun)
    v_cbs = max(_ZERO, _arred2(v_cbs_bruto - v_dif_cbs))

    # 7. Crédito Presumido (gIBSCredPres / gCBSCredPres)
    perc_cp_ibs = _dec(p_cred_pres_ibs) if c_cred_pres else _ZERO
    perc_cp_cbs = _dec(p_cred_pres_cbs) if c_cred_pres else _ZERO
    v_cred_pres_ibs = _arred2(v_bc_ibscbs * _pct_para_fracao(perc_cp_ibs)) if c_cred_pres else _arred2(_ZERO)
    v_cred_pres_cbs = _arred2(v_bc_ibscbs * _pct_para_fracao(perc_cp_cbs)) if c_cred_pres else _arred2(_ZERO)

    # 8. Tributação Regular (gTribRegular - inclusive Suspensão + Compra Governamental)
    g_trib_regular = None
    if ct_info.get("ind_trib_regular") or ind_desoneracao or cst_reg or c_class_trib_reg:
        cod_reg = (c_class_trib_reg or "000001").strip().zfill(6)
        ct_reg = obter_cclasstrib(cod_reg) or {}
        red_reg_uf = _dec(ct_reg.get("perc_red_ibs_uf", ct_reg.get("perc_red_ibs", 0)))
        red_reg_mun = _dec(ct_reg.get("perc_red_ibs_mun", ct_reg.get("perc_red_ibs", 0)))
        red_reg_cbs = _dec(ct_reg.get("perc_red_cbs", 0))

        aliq_reg_uf = (
            _arred4(_dec(p_aliq_reg_ibs_uf))
            if p_aliq_reg_ibs_uf is not None
            else _arred4(aliq_ibs_uf_nom * (Decimal("1") - _pct_para_fracao(red_reg_uf)) * fator_gov)
        )
        aliq_reg_mun = (
            _arred4(_dec(p_aliq_reg_ibs_mun))
            if p_aliq_reg_ibs_mun is not None
            else _arred4(aliq_ibs_mun_nom * (Decimal("1") - _pct_para_fracao(red_reg_mun)) * fator_gov)
        )
        aliq_reg_cbs = (
            _arred4(_dec(p_aliq_reg_cbs))
            if p_aliq_reg_cbs is not None
            else _arred4(aliq_cbs_nom * (Decimal("1") - _pct_para_fracao(red_reg_cbs)) * fator_gov)
        )
        # Suspensão + Compra Governamental (2027+): gTribRegular recebe o rateio gov
        if ind_desoneracao and tp_ente_gov is not None and ano >= 2027:
            aliq_reg_uf, aliq_reg_mun, aliq_reg_cbs, _, _ = _aplicar_redistribuicao_gov(
                aliq_reg_uf, aliq_reg_mun, aliq_reg_cbs
            )

        g_trib_regular = {
            "CSTReg": (cst_reg or cod_reg[:3]).zfill(3),
            "cClassTribReg": cod_reg,
            "pAliqEfeRegIBSUF": _f4(aliq_reg_uf),
            "vTribRegIBSUF": _f2(v_bc_ibscbs * _pct_para_fracao(aliq_reg_uf)),
            "pAliqEfeRegIBSMun": _f4(aliq_reg_mun),
            "vTribRegIBSMun": _f2(v_bc_ibscbs * _pct_para_fracao(aliq_reg_mun)),
            "pAliqEfeRegCBS": _f4(aliq_reg_cbs),
            "vTribRegCBS": _f2(v_bc_ibscbs * _pct_para_fracao(aliq_reg_cbs)),
        }

    # 9. Compras Governamentais (gTribCompraGov — exibe o que seria devido SEM redistribuição)
    g_trib_compra_gov = None
    if tp_ente_gov is not None:
        v_gov_uf = _arred2(v_bc_ibscbs * _pct_para_fracao(aliq_base_uf))
        v_gov_mun = _arred2(v_bc_ibscbs * _pct_para_fracao(aliq_base_mun))
        v_gov_cbs = _arred2(v_bc_ibscbs * _pct_para_fracao(aliq_base_cbs))
        g_trib_compra_gov = {
            "tpEnteGov": int(tp_ente_gov),
            "pRedutor": _f2(red_gov),
            "pIBSUF": _f4(aliq_base_uf),
            "vIBSUF": _f2(v_gov_uf),
            "pIBSMun": _f4(aliq_base_mun),
            "vIBSMun": _f2(v_gov_mun),
            "pCBS": _f4(aliq_base_cbs),
            "vCBS": _f2(v_gov_cbs),
            "perc_transferencia_cbs": _f2(perc_transf_cbs_gov),
            "redistribuido": houve_redistribuicao_gov,
        }

    # 10. Valor Total da NFS-e considerando impostos por fora (Regra 98 / E1555)
    if ano <= 2026:
        v_tot_nf = v_liq
    else:
        v_tot_nf = _arred2(v_liq + v_cbs + v_ibs_tot)

    validacao_regras = validar_regras_ibscbs(
        c_class_trib=cod_class,
        cst=cst_final,
        c_ind_op=cIndOp,
        c_trib_nac=cTribNac,
        c_nbs=cNBS,
        tp_ente_gov=tp_ente_gov,
        p_redutor_gov=float(p_redutor_gov) if p_redutor_gov is not None else None,
        cst_reg=cst_reg,
        c_class_trib_reg=c_class_trib_reg,
        p_dif_uf=float(p_dif_uf) if p_dif_uf is not None else None,
        p_dif_mun=float(p_dif_mun) if p_dif_mun is not None else None,
        p_dif_cbs=float(p_dif_cbs) if p_dif_cbs is not None else None,
        ind_doacao=ind_doacao,
        v_ibs_est_cred=float(v_ibs_est_cred) if v_ibs_est_cred is not None else None,
        v_cbs_est_cred=float(v_cbs_est_cred) if v_cbs_est_cred is not None else None,
        data_competencia=data_competencia,
        regime_prestador=regime,
        apurar_ibscbs_simples=apurar_ibscbs_simples,
    )
    if aliquotas_simuladas_2027 and exige_trib and not is_simples_dispensado:
        validacao_regras["avisos"].append(
            {
                "codigo": "W2027",
                "mensagem": "Alíquotas nominais de 2027+ não informadas; utilizando alíquotas de referência simuladas (8,85% UF / 8,85% Mun / 8,80% CBS).",
            }
        )

    indop_info = obter_indop(cIndOp) or {}
    srv_info = obter_servico_ctribnac(cTribNac) if cTribNac else None

    nota_extra_memoria = ""
    if houve_redistribuicao_gov:
        nota_extra_memoria = (
            f"Redistribuição de compras governamentais Art. 473 aplicada (tpEnteGov={tp_ente_gov}, "
            f"transferência CBS={_arred2(perc_transf_cbs_gov):.2f}%)."
        )
    elif ind_desoneracao:
        nota_extra_memoria = "Operação sob suspensão/desoneração: grupo principal zerado e valores destacados em gTribRegular."

    memoria_calculo = _renderizar_memoria_calculo(
        ct_info=ct_info,
        v_bc=v_bc_ibscbs,
        aliq_nom=aliq_cbs_nom,
        perc_red=red_cbs,
        nota_extra=nota_extra_memoria,
    )

    p_tot_trib_sn_out = _f2(_dec(p_tot_trib_sn)) if (regime == "simples" and p_tot_trib_sn is not None) else None

    return {
        "ano_competencia": ano,
        "regime_prestador": regime,
        "p_tot_trib_sn": p_tot_trib_sn_out,
        "valor_servicos": _f2(v_serv),
        "desconto_incondicionado": _f2(v_desc_incond),
        "desconto_condicionado": _f2(v_desc_cond),
        "reembolso_repasse_ressarcimento": _f2(v_ree_rep_res),
        "deducao_reducao_ibscbs": _f2(v_ded_red_ibscbs),
        "base_calculo": _f2(v_bc_issqn),
        "base_calculo_issqn": _f2(v_bc_issqn),
        "base_calculo_ibscbs": _f2(v_bc_ibscbs),
        "regra_vbc_ibscbs": regra_vbc_aplicada,
        "iss": {
            "trib_issqn": int(trib_issqn),
            "aliquota": _f2(aliquota_iss),
            "valor": _f2(v_issqn),
            "retido": is_iss_retido,
            "tp_ret_issqn": tp_ret_iss_final,
            "valor_retido": _f2(v_issqn_retido),
        },
        "retencoes_federais": {
            "cst_pis_cofins": cst_pis_cofins,
            "base_calculo_pis_cofins": _f2(v_bc_pis_cofins),
            "aliquota_pis": _f2(aliq_pis),
            "aliquota_cofins": _f2(aliq_cofins),
            "pis": _f2(v_pis),
            "cofins": _f2(v_cofins),
            "tp_ret_pis_cofins": tp_ret_pis_cofins,
            "pis_cofins_retido": _f2(v_ret_pis_cofins),
            "csll": _f2(v_csll),
            "irrf": _f2(v_irrf),
            "inss": _f2(v_inss),
            "total": _f2(total_retencoes_federais),
        },
        "reforma_tributaria": {
            "cst": cst_final,
            "nome_cst": ct_info.get("nome_cst"),
            "cClassTrib": cod_class,
            "nome_cClassTrib": ct_info.get("nome"),
            "tipo_aliquota": ct_info.get("tipo_aliq") or "Padrão",
            "tp_doacao": int(ct_info.get("tp_doacao") or 0),
            "tp_rbsn": int(ct_info.get("tp_rbsn") or 0),
            "ind_desoneracao": ind_desoneracao,
            "cIndOp": "".join(ch for ch in (cIndOp or "100301") if ch.isdigit()).zfill(6),
            "local_incidencia_ibs": indop_info.get("local_incidencia"),
            "vBC": _f2(v_bc_ibscbs),
            "vCalcReeRepRes": _f2(v_ree_rep_res),
            "vCalcDedRedIBSCBS": _f2(v_ded_red_ibscbs),
            "ibs_uf": {
                "pIBSUF": _f4(aliq_ibs_uf_nom),
                "pRedAliqUF": _f2(red_uf),
                "pAliqEfetUF": _f4(aliq_efet_uf),
                "pDifUF": _f2(perc_dif_uf),
                "vDifUF": _f2(v_dif_uf),
                "vIBSUF": _f2(v_ibs_uf),
            },
            "ibs_mun": {
                "pIBSMun": _f4(aliq_ibs_mun_nom),
                "pRedAliqMun": _f2(red_mun),
                "pAliqEfetMun": _f4(aliq_efet_mun),
                "pDifMun": _f2(perc_dif_mun),
                "vDifMun": _f2(v_dif_mun),
                "vIBSMun": _f2(v_ibs_mun),
            },
            "cbs": {
                "pCBS": _f4(aliq_cbs_nom),
                "pRedAliqCBS": _f2(red_cbs),
                "pAliqEfetCBS": _f4(aliq_efet_cbs),
                "pDifCBS": _f2(perc_dif_cbs),
                "vDifCBS": _f2(v_dif_cbs),
                "vCBS": _f2(v_cbs),
            },
            "credito_presumido": (
                {
                    "cCredPres": c_cred_pres,
                    "pCredPresIBS": _f2(perc_cp_ibs),
                    "vCredPresIBS": _f2(v_cred_pres_ibs),
                    "pCredPresCBS": _f2(perc_cp_cbs),
                    "vCredPresCBS": _f2(v_cred_pres_cbs),
                }
                if c_cred_pres
                else None
            ),
            "tributacao_regular": g_trib_regular,
            "compras_governamentais": g_trib_compra_gov,
            "simples_nacional_gtribsn": g_trib_sn,
            "fundamentacao_legal": ct_info.get("fundamentacao_legal"),
            "fundamentacao_curta": ct_info.get("fundamentacao_curta"),
            "referencia_normativa": ct_info.get("referencia_normativa"),
            "memoria_calculo": memoria_calculo,
            # Campos resumidos de compatibilidade
            "aliquota_cbs": _f4(aliq_efet_cbs),
            "valor_cbs": _f2(v_cbs),
            "aliquota_ibs": _f4(aliq_efet_uf + aliq_efet_mun),
            "valor_ibs": _f2(v_ibs_tot),
            "valor_ibs_uf": _f2(v_ibs_uf),
            "valor_ibs_mun": _f2(v_ibs_mun),
            "total_novos_tributos": _f2(v_cbs + v_ibs_tot),
            "vTotNF": _f2(v_tot_nf),
        },
        "servico_info": (
            {
                "cTribNac": srv_info["cTribNac"],
                "descricao": srv_info["descricao"],
                "regra_incidencia_issqn": srv_info["regra_incidencia_issqn"],
            }
            if srv_info
            else None
        ),
        "total_retencoes": _f2(v_total_ret),
        "valor_liquido": _f2(v_liq),
        "valor_total_nf": _f2(v_tot_nf),
        "validacao_ibscbs": validacao_regras,
    }

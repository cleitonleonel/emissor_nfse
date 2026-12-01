"""Importador oficial dos catálogos tributários a partir do SQLite/Flyway da Receita Federal.

Substitui o scraping frágil de HTML/XLSX e chamadas repetidas à API piloto (sujeitas a WAF)
por importação determinística, atômica e 100% offline a partir de:
  1. Um banco SQLite oficial da RFB (`calculadora-pro.db`, aberto em modo somente leitura); ou
  2. O diretório `flyway/sql/` do repositório oficial `ReceitaFederal/calculadora-rtc-regime-regular`.
"""

from __future__ import annotations

import datetime as dt
import json
import os
import re
import sqlite3
from pathlib import Path
from typing import Any, Dict, List, Optional, Union

from pynfse.adn.catalog_service import (
    BUILTIN_CATALOGS_DIR,
    get_catalogs_dir,
    reload_catalogs,
)


def _clean_digits(value: Any) -> str:
    return "".join(ch for ch in str(value or "") if ch.isdigit())


def _format_nbs_dotted(cnbs: str) -> str:
    d = _clean_digits(cnbs).zfill(9)
    return f"{d[0]}.{d[1:5]}.{d[5:7]}.{d[7:9]}"


def _normalize_lc116(value: Any) -> str:
    txt = str(value or "").strip()
    if "." in txt:
        p1, p2 = txt.split(".", 1)
        d1, d2 = _clean_digits(p1), _clean_digits(p2)
        if d1 and d2:
            return f"{d1.zfill(2)}.{d2.zfill(2)}"
    return txt


def _atomic_write_json(target: Path, data: Any, indent: Optional[int] = 2) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = target.with_name(f".{target.name}.{os.getpid()}.tmp")
    if indent is None:
        payload = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
    else:
        payload = json.dumps(data, ensure_ascii=False, indent=indent) + "\n"
    tmp_path.write_text(payload, encoding="utf-8")
    os.replace(tmp_path, target)


def _read_existing_or_builtin(dest_dir: Path, filename: str, default: Any) -> Any:
    for candidate in (dest_dir / filename, BUILTIN_CATALOGS_DIR / filename):
        if candidate.exists() and candidate.is_file():
            try:
                return json.loads(candidate.read_text(encoding="utf-8"))
            except Exception:
                pass
    return default


def build_sqlite_from_flyway_dir(
    flyway_sql_dir: Union[str, Path],
    output_db_path: Optional[Union[str, Path]] = None,
) -> sqlite3.Connection:
    """Compila o banco oficial SQLite da RFB em memória a partir de `flyway/sql/`."""
    sql_root = Path(flyway_sql_dir).expanduser().resolve()
    base_sql = sql_root / "criacao" / "B0001__sistema_tributario_completo.sql"
    if not base_sql.exists():
        raise FileNotFoundError(f"Script base Flyway não encontrado em: {base_sql}")

    manut_dir = sql_root / "manutencao"
    migrations = sorted(
        manut_dir.glob("V*.sql"),
        key=lambda p: int(re.match(r"V(\d+)__", p.name).group(1)),  # type: ignore[union-attr]
    )

    conn = sqlite3.connect(":memory:")
    conn.execute("PRAGMA synchronous = OFF;")
    conn.execute("PRAGMA journal_mode = OFF;")

    def _run_sql_file(p: Path) -> None:
        conn.execute("PRAGMA foreign_keys = OFF;")
        sql = p.read_text(encoding="utf-8")
        sql = re.sub(r"PRAGMA\s+foreign_keys\s*=\s*ON\s*;", "", sql, flags=re.IGNORECASE)
        conn.executescript(sql)

    _run_sql_file(base_sql)
    for mig in migrations:
        _run_sql_file(mig)
    after_sql = sql_root / "criacao" / "afterMigrate.sql"
    if after_sql.exists():
        _run_sql_file(after_sql)

    if output_db_path:
        out = Path(output_db_path).expanduser().resolve()
        out.parent.mkdir(parents=True, exist_ok=True)
        if out.exists():
            out.unlink()
        disk = sqlite3.connect(str(out))
        try:
            conn.backup(disk)
        finally:
            disk.close()

    return conn


def _open_rfb_sqlite(source: Union[str, Path]) -> sqlite3.Connection:
    p = Path(source).expanduser().resolve()
    if p.is_dir():
        sql_dir = p / "flyway" / "sql" if (p / "flyway" / "sql").exists() else p
        return build_sqlite_from_flyway_dir(sql_dir)
    if not p.exists():
        raise FileNotFoundError(f"Banco SQLite RFB não encontrado: {p}")
    conn = sqlite3.connect(f"file:{p.as_posix()}?mode=ro", uri=True)
    return conn


def _pick_latest_row(rows: List[sqlite3.Row], ini_col: str, fim_col: str) -> sqlite3.Row:
    """Seleciona a linha vigente mais recente (priorizando `fim IS NULL` e maior `inicio`)."""
    return sorted(
        rows,
        key=lambda r: (
            1 if r[fim_col] is None else 0,
            str(r[fim_col] or "9999-12-31"),
            str(r[ini_col] or ""),
        ),
        reverse=True,
    )[0]


def _extract_class_trib_and_rules(
    conn: sqlite3.Connection,
    anexo_viii_codes: set[str],
) -> tuple[Dict[str, Any], Dict[str, Any]]:
    """Extrai `class_trib_completa.json` e `regras_rtc.json` do SQLite oficial."""
    conn.row_factory = sqlite3.Row

    # Tipo DFe NFS-e (TPDF_TIPO = 91)
    nfse_tpdf_row = conn.execute(
        "SELECT TPDF_ID FROM TIPO_DFE WHERE TPDF_TIPO = 91 ORDER BY TPDF_ID LIMIT 1"
    ).fetchone()
    nfse_tpdf_id = int(nfse_tpdf_row["TPDF_ID"]) if nfse_tpdf_row else 10

    nfse_cltr_ids = {
        int(r["TDCL_CLTR_ID"])
        for r in conn.execute(
            "SELECT DISTINCT TDCL_CLTR_ID FROM TIPO_DFE_CLASSIFICACAO "
            "WHERE TDCL_TPDF_ID = ? AND TDCL_FIM_VIGENCIA IS NULL",
            (nfse_tpdf_id,),
        )
    }

    # Situações Tributárias CBS/IBS (TRST_TBTO_ID = 2)
    sitr_rows = conn.execute(
        """
        SELECT DISTINCT st.*
        FROM SITUACAO_TRIBUTARIA st
        JOIN TRIBUTO_SITUACAO_TRIBUTARIA tst ON tst.TRST_SITR_ID = st.SITR_ID
        WHERE tst.TRST_TBTO_ID = 2
        ORDER BY st.SITR_CD, st.SITR_INICIO_VIGENCIA
        """
    ).fetchall()
    sitr_by_id: Dict[int, sqlite3.Row] = {int(r["SITR_ID"]): r for r in sitr_rows}

    # Percentuais de redução por CLTR_ID e TBTO_ID (2=CBS, 3=IBSUF, 4=IBSMun)
    red_map: Dict[int, Dict[int, float]] = {}
    for r in conn.execute(
        """
        SELECT PERE_CLTR_ID, PERE_TBTO_ID, PERE_VALOR, PERE_INICIO_VIGENCIA, PERE_FIM_VIGENCIA
        FROM PERCENTUAL_REDUCAO
        WHERE PERE_FIM_VIGENCIA IS NULL
        ORDER BY PERE_INICIO_VIGENCIA
        """
    ):
        red_map.setdefault(int(r["PERE_CLTR_ID"]), {})[int(r["PERE_TBTO_ID"])] = float(r["PERE_VALOR"] or 0.0)

    # Tratamento tributário por CLTR_ID
    trat_map: Dict[int, sqlite3.Row] = {}
    for r in conn.execute(
        """
        SELECT tc.TRCL_CLTR_ID, tt.*
        FROM TRATAMENTO_CLASSIFICACAO tc
        JOIN TRATAMENTO_TRIBUTARIO tt ON tt.TRTR_ID = tc.TRCL_TRTR_ID
        WHERE tc.TRCL_FIM_VIGENCIA IS NULL AND tt.TRTR_FIM_VIGENCIA IS NULL
        ORDER BY tc.TRCL_INICIO_VIGENCIA
        """
    ):
        trat_map[int(r["TRCL_CLTR_ID"])] = r

    # Fundamentação legal por CLTR_ID
    fund_map: Dict[int, sqlite3.Row] = {}
    for r in conn.execute(
        """
        SELECT fc.FDCL_CLTR_ID, fl.*
        FROM FUNDAMENTACAO_CLASSIFICACAO fc
        JOIN FUNDAMENTACAO_LEGAL fl ON fl.FDLG_ID = fc.FDCL_FDLG_ID
        WHERE fc.FDCL_FIM_VIGENCIA IS NULL AND fl.FDLG_FIM_VIGENCIA IS NULL
        ORDER BY fc.FDCL_INICIO_VIGENCIA
        """
    ):
        fund_map[int(r["FDCL_CLTR_ID"])] = r

    # Alíquotas ad valorem fixas/setoriais por CLTR_CD, vigência e TBTO_ID (inclui vigências fechadas ex: 2026)
    aliquotas_fixas_grouped: Dict[tuple[str, str, Optional[str]], Dict[str, Any]] = {}
    tbto_key = {2: "cbs", 3: "ibs_uf", 4: "ibs_mun"}
    for r in conn.execute(
        """
        SELECT av.AADV_CLTR_ID, av.AADV_TBTO_ID, av.AADV_VALOR, av.AADV_INICIO_VIGENCIA, av.AADV_FIM_VIGENCIA,
               ct.CLTR_CD
        FROM ALIQUOTA_AD_VALOREM av
        JOIN CLASSIFICACAO_TRIBUTARIA ct ON ct.CLTR_ID = av.AADV_CLTR_ID
        WHERE av.AADV_CLTR_ID IS NOT NULL AND av.AADV_VALOR IS NOT NULL
        ORDER BY ct.CLTR_CD, av.AADV_INICIO_VIGENCIA, av.AADV_TBTO_ID
        """
    ):
        cod = str(r["CLTR_CD"]).strip().zfill(6)
        tk = tbto_key.get(int(r["AADV_TBTO_ID"]))
        if not tk:
            continue
        key = (cod, str(r["AADV_INICIO_VIGENCIA"] or ""), r["AADV_FIM_VIGENCIA"])
        bucket = aliquotas_fixas_grouped.setdefault(
            key,
            {
                "inicio_vigencia": r["AADV_INICIO_VIGENCIA"],
                "fim_vigencia": r["AADV_FIM_VIGENCIA"],
            },
        )
        bucket[tk] = float(r["AADV_VALOR"])

    aliquotas_fixas: Dict[str, List[Dict[str, Any]]] = {}
    for (cod, _, _), entry in sorted(aliquotas_fixas_grouped.items()):
        aliquotas_fixas.setdefault(cod, []).append(entry)

    # Classificações Tributárias CBS/IBS (agrupadas por CLTR_CD preservando vigência)
    cltr_rows = conn.execute(
        """
        SELECT ct.*
        FROM CLASSIFICACAO_TRIBUTARIA ct
        JOIN TRIBUTO_SITUACAO_TRIBUTARIA tst ON tst.TRST_SITR_ID = ct.CLTR_SITR_ID
        WHERE tst.TRST_TBTO_ID = 2
        ORDER BY ct.CLTR_CD, ct.CLTR_INICIO_VIGENCIA
        """
    ).fetchall()

    grouped_cltr: Dict[str, List[sqlite3.Row]] = {}
    for r in cltr_rows:
        cod = str(r["CLTR_CD"]).strip().zfill(6)
        grouped_cltr.setdefault(cod, []).append(r)

    classificacoes: List[Dict[str, Any]] = []
    classifs_by_cst: Dict[str, List[Dict[str, Any]]] = {}

    for cod in sorted(grouped_cltr.keys()):
        row = _pick_latest_row(grouped_cltr[cod], "CLTR_INICIO_VIGENCIA", "CLTR_FIM_VIGENCIA")
        cltr_id = int(row["CLTR_ID"])
        sitr = sitr_by_id.get(int(row["CLTR_SITR_ID"]))
        cst_code = str(sitr["SITR_CD"]).strip().zfill(3) if sitr else cod[:3]
        cst_nome = str(sitr["SITR_DESCRICAO"]) if sitr else f"CST {cst_code}"

        reds = red_map.get(cltr_id, {})
        red_cbs = float(reds.get(2, 0.0))
        red_ibs_uf = float(reds.get(3, 0.0))
        red_ibs_mun = float(reds.get(4, red_ibs_uf))
        red_ibs = red_ibs_uf if red_ibs_uf else red_ibs_mun

        trat = trat_map.get(cltr_id)
        fund = fund_map.get(cltr_id)

        ind_exige_trib = bool(sitr["SITR_IND_GIBSCBS"]) if sitr else (cst_code not in {"400", "410"})
        ind_diferimento = bool(sitr["SITR_IND_GDIF"]) if sitr else (cst_code in {"510", "515"})
        ind_reducao_aliq = bool(sitr["SITR_IND_GRED"]) if sitr else (red_ibs > 0 or red_cbs > 0)
        ind_desoneracao = bool(trat["TRTR_IN_EXIGE_GRUPO_DESONERACAO"]) if trat else (cst_code == "550")
        ind_incompativel_susp = bool(trat["TRTR_IN_INCOMPATIVEL_COM_SUSPENSAO"]) if trat else False
        ind_possui_ajuste = bool(trat["TRTR_IN_POSSUI_AJUSTE"]) if trat else False
        expr_bc = str(trat["TRTR_EXPRESSAO_BASE_CALCULO"] or "") if trat else ""
        ind_reducao_bc = "*" in expr_bc and "baseCalculoInformada" in expr_bc
        ind_trib_regular = ind_desoneracao or (cst_code in {"550"})
        ind_estorno_cred = bool(row["CLTR_IND_GESTORNOCRED"])
        ind_permite_cred_pres = bool(
            row["CLTR_IND_GCREDPRESOPER"]
            or row["CLTR_IN_CREDITO_PRESUMIDO_FORNECEDOR"]
            or row["CLTR_IN_CREDITO_PRESUMIDO_ADQUIRENTE"]
        )

        item: Dict[str, Any] = {
            "codigo": cod,
            "cst": cst_code,
            "nome_cst": cst_nome,
            "nome": str(row["CLTR_DESCRICAO"] or ""),
            "nome_reduzido": str(row["CLTR_DESCRICAO"] or "")[:120],
            "perc_red_ibs": round(red_ibs, 4),
            "perc_red_ibs_uf": round(red_ibs_uf, 4),
            "perc_red_ibs_mun": round(red_ibs_mun, 4),
            "perc_red_cbs": round(red_cbs, 4),
            "ind_nfse": cltr_id in nfse_cltr_ids,
            "ind_anexo_viii": cod in anexo_viii_codes,
            "ind_exige_trib": ind_exige_trib,
            "ind_trib_regular": ind_trib_regular,
            "ind_desoneracao": ind_desoneracao,
            "ind_incompativel_suspensao": ind_incompativel_susp,
            "ind_possui_ajuste": ind_possui_ajuste,
            "ind_permite_cred_pres": ind_permite_cred_pres,
            "ind_diferimento": ind_diferimento,
            "ind_reducao_aliq": ind_reducao_aliq,
            "ind_reducao_bc": ind_reducao_bc,
            "ind_estorno_cred": ind_estorno_cred,
            "tipo_aliq": str(row["CLTR_TIPO_ALIQUOTA"] or "Padrão"),
            "tp_doacao": int(row["CLTR_TPDOACAO"] or 0),
            "tp_rbsn": int(row["CLTR_TPRBSN"] or 0),
            "anexo": row["CLTR_ANEXO"],
            "memoria_calculo_template": row["CLTR_MEMORIA_CALCULO"],
            "fundamentacao_legal": str(fund["FDLG_TEXTO"]) if fund else None,
            "fundamentacao_curta": str(fund["FDLG_TEXTO_CURTO"]) if fund else None,
            "referencia_normativa": str(fund["FDLG_REFERENCIA_NORMATIVA"]) if fund else None,
            "expressao_dif": str(trat["TRTR_EXPRESSAO_PERCENTUAL_DIFERIMENTO"] or "") if trat else "",
            "dth_ini_vig": row["CLTR_INICIO_VIGENCIA"],
            "dth_fim_vig": row["CLTR_FIM_VIGENCIA"],
        }
        if cod in aliquotas_fixas:
            item["aliquotas_fixas"] = aliquotas_fixas[cod]

        classificacoes.append(item)
        classifs_by_cst.setdefault(cst_code, []).append(item)

    # Agrupamento de CSTs
    csts_grouped: Dict[str, List[sqlite3.Row]] = {}
    for r in sitr_rows:
        c = str(r["SITR_CD"]).strip().zfill(3)
        csts_grouped.setdefault(c, []).append(r)

    csts_list: List[Dict[str, Any]] = []
    for cst_code in sorted(csts_grouped.keys()):
        r = _pick_latest_row(csts_grouped[cst_code], "SITR_INICIO_VIGENCIA", "SITR_FIM_VIGENCIA")
        csts_list.append(
            {
                "cst": cst_code,
                "nome": str(r["SITR_DESCRICAO"] or ""),
                "ind_gibscbs": bool(r["SITR_IND_GIBSCBS"]),
                "ind_gred": bool(r["SITR_IND_GRED"]),
                "ind_gdif": bool(r["SITR_IND_GDIF"]),
                "ind_gtransfcred": bool(r["SITR_IND_GTRANSFCRED"]),
                "ind_gcredpresibszfm": bool(r["SITR_IND_GCREDPRESIBSZFM"]),
                "ind_gajustecompet": bool(r["SITR_IND_GAJUSTECOMPET"]),
                "ind_gibscbsmono": bool(r["SITR_IND_GIBSCBSMONO"]),
                "dth_ini_vig": r["SITR_INICIO_VIGENCIA"],
                "dth_fim_vig": r["SITR_FIM_VIGENCIA"],
                "classificacoes": classifs_by_cst.get(cst_code, []),
            }
        )

    # Regras auxiliares RTC
    aliquotas_ref = [
        {
            "tributo_id": int(r["ALRE_TBTO_ID"]),
            "tributo": tbto_key.get(int(r["ALRE_TBTO_ID"]), str(r["ALRE_TBTO_ID"])),
            "valor": float(r["ALRE_VALOR"]),
            "inicio_vigencia": r["ALRE_INICIO_VIGENCIA"],
            "fim_vigencia": r["ALRE_FIM_VIGENCIA"],
        }
        for r in conn.execute(
            "SELECT ALRE_TBTO_ID, ALRE_VALOR, ALRE_INICIO_VIGENCIA, ALRE_FIM_VIGENCIA "
            "FROM ALIQUOTA_REFERENCIA ORDER BY ALRE_INICIO_VIGENCIA, ALRE_TBTO_ID"
        )
    ]
    transferencia_cbs = [
        {
            "percentual": float(r["TCEG_VALOR"]),
            "inicio_vigencia": r["TCEG_INICIO_VIGENCIA"],
            "fim_vigencia": r["TCEG_FIM_VIGENCIA"],
        }
        for r in conn.execute(
            "SELECT TCEG_VALOR, TCEG_INICIO_VIGENCIA, TCEG_FIM_VIGENCIA "
            "FROM TRANSFERENCIA_CBS_ENTE_GOV ORDER BY TCEG_INICIO_VIGENCIA"
        )
    ]
    redutores_gov = [
        {
            "percentual": float(r["RCGO_VALOR"]),
            "inicio_vigencia": r["RCGO_INICIO_VIGENCIA"],
            "fim_vigencia": r["RCGO_FIM_VIGENCIA"],
        }
        for r in conn.execute(
            "SELECT RCGO_VALOR, RCGO_INICIO_VIGENCIA, RCGO_FIM_VIGENCIA "
            "FROM REDUTOR_COMPRA_GOVERNAMENTAL ORDER BY RCGO_INICIO_VIGENCIA"
        )
    ]

    nbs_aplicavel: Dict[str, List[str]] = {}
    for r in conn.execute(
        """
        SELECT DISTINCT ct.CLTR_CD, na.NBSA_NBS_CD
        FROM NBS_APLICAVEL na
        JOIN CLASSIFICACAO_TRIBUTARIA ct ON ct.CLTR_ID = na.NBSA_CLTR_ID
        WHERE na.NBSA_FIM_VIGENCIA IS NULL
          AND EXISTS (
              SELECT 1 FROM TRIBUTO_SITUACAO_TRIBUTARIA tst
              WHERE tst.TRST_SITR_ID = ct.CLTR_SITR_ID AND tst.TRST_TBTO_ID = 2
          )
        ORDER BY ct.CLTR_CD, na.NBSA_NBS_CD
        """
    ):
        cod = str(r["CLTR_CD"]).strip().zfill(6)
        nbs = _clean_digits(r["NBSA_NBS_CD"])
        if nbs:
            nbs_aplicavel.setdefault(cod, [])
            if nbs not in nbs_aplicavel[cod]:
                nbs_aplicavel[cod].append(nbs)

    excecao_nbs: Dict[str, List[str]] = {}
    for r in conn.execute(
        """
        SELECT DISTINCT ct.CLTR_CD, en.ENBS_NBS_CD
        FROM EXCECAO_NBS_APLICAVEL en
        JOIN NBS_APLICAVEL na ON na.NBSA_ID = en.ENBS_NBSA_ID
        JOIN CLASSIFICACAO_TRIBUTARIA ct ON ct.CLTR_ID = na.NBSA_CLTR_ID
        WHERE en.ENBS_FIM_VIGENCIA IS NULL
          AND EXISTS (
              SELECT 1 FROM TRIBUTO_SITUACAO_TRIBUTARIA tst
              WHERE tst.TRST_SITR_ID = ct.CLTR_SITR_ID AND tst.TRST_TBTO_ID = 2
          )
        ORDER BY ct.CLTR_CD, en.ENBS_NBS_CD
        """
    ):
        cod = str(r["CLTR_CD"]).strip().zfill(6)
        nbs = _clean_digits(r["ENBS_NBS_CD"])
        if nbs:
            excecao_nbs.setdefault(cod, [])
            if nbs not in excecao_nbs[cod]:
                excecao_nbs[cod].append(nbs)

    regras_rtc = {
        "aliquotas_referencia": aliquotas_ref,
        "aliquotas_fixas": aliquotas_fixas,
        "transferencia_cbs_ente_gov": transferencia_cbs,
        "redutor_compra_governamental": redutores_gov,
        "nbs_aplicavel": nbs_aplicavel,
        "excecao_nbs_aplicavel": excecao_nbs,
    }
    return {"csts": csts_list, "classificacoes": classificacoes}, regras_rtc


def _extract_simples_nacional_catalog(conn: sqlite3.Connection) -> Dict[str, Any]:
    """Extrai todas as tabelas oficiais do Simples Nacional (V0049..V0071) do SQLite RFB."""
    conn.row_factory = sqlite3.Row
    nfse_tpdf_row = conn.execute(
        "SELECT TPDF_ID FROM TIPO_DFE WHERE TPDF_TIPO = 91 ORDER BY TPDF_ID LIMIT 1"
    ).fetchone()
    nfse_tpdf_id = int(nfse_tpdf_row["TPDF_ID"]) if nfse_tpdf_row else 10

    ativ_nfse_ids = {
        int(r["TDAS_ATSN_ID"])
        for r in conn.execute(
            "SELECT DISTINCT TDAS_ATSN_ID FROM TIPO_DFE_ATIVIDADE_SIMPLES_NACIONAL "
            "WHERE TDAS_TPDF_ID = ? AND TDAS_FIM_VIGENCIA IS NULL",
            (nfse_tpdf_id,),
        )
    }

    atividades = [
        {
            "codigo": str(r["ATSN_CATIVSN"] or "").zfill(2),
            "ordem": int(r["ATSN_ORDEM"]),
            "descricao": str(r["ATSN_DESCRICAO"] or ""),
            "anexo_sem_fator_r": r["ATSN_ANEXO_SEM_FATOR_R"],
            "anexo_com_fator_r": r["ATSN_ANEXO_COM_FATOR_R"],
            "rotulo": str(r["ATSN_ROTULO"] or ""),
            "rotulo_curto": str(r["ATSN_ROTULO_CURTO"] or ""),
            "nao_tributavel": bool(r["ATSN_IN_NAO_TRIBUTAVEL"]),
            "iss_no_simples": bool(r["ATSN_IN_ISS_NO_SIMPLES"]),
            "admite_beneficio_municipal": bool(r["ATSN_IN_ADMITE_BENEFICIO_MUNICIPAL"]),
            "habilitada_nfse": int(r["ATSN_ID"]) in ativ_nfse_ids,
            "sujeita_fator_r": bool(r["ATSN_ANEXO_COM_FATOR_R"]),
            "inicio_vigencia": r["ATSN_INICIO_VIGENCIA"],
            "fim_vigencia": r["ATSN_FIM_VIGENCIA"],
        }
        for r in conn.execute(
            "SELECT * FROM ATIVIDADE_SIMPLES_NACIONAL WHERE ATSN_FIM_VIGENCIA IS NULL ORDER BY ATSN_ORDEM"
        )
    ]

    regimes = [
        {
            "id": int(r["RASN_ID"]),
            "codigo": str(r["RASN_CD"]),
            "descricao": str(r["RASN_DESCRICAO"]),
            "calcula_tributos": bool(r["RASN_IN_CALCULA_TRIBUTOS"]),
            "gera_ibs": bool(r["RASN_IN_GERA_IBS"]),
            "destino_devido": str(r["RASN_DESTINO_DEVIDO"]),
            "destino_pendente_suspenso": str(r["RASN_DESTINO_PENDENTE_SUSPENSO"]),
            "inicio_vigencia": r["RASN_INICIO_VIGENCIA"],
            "fim_vigencia": r["RASN_FIM_VIGENCIA"],
        }
        for r in conn.execute(
            "SELECT * FROM REGIME_APURACAO_SIMPLES_NACIONAL WHERE RASN_FIM_VIGENCIA IS NULL ORDER BY RASN_ID"
        )
    ]
    regime_cd_by_id = {r["id"]: r["codigo"] for r in regimes}

    enquadramentos = [
        {
            "vocabulario": str(r["ERSN_VOCABULARIO_REGIME"]),
            "crt": r["ERSN_CRT"],
            "tp_regime_ibscbs": r["ERSN_TPREGIMEIBSCBS"],
            "op_simp_nac": r["ERSN_OPSIMPNAC"],
            "reg_ap_ibscbs_sn": r["ERSN_REGAPIBSCBSSN"],
            "regime_codigo": regime_cd_by_id.get(int(r["ERSN_RASN_ID"]), ""),
            "inicio_vigencia": r["ERSN_INICIO_VIGENCIA"],
            "fim_vigencia": r["ERSN_FIM_VIGENCIA"],
        }
        for r in conn.execute(
            "SELECT * FROM ENQUADRAMENTO_REGIME_SIMPLES_NACIONAL WHERE ERSN_FIM_VIGENCIA IS NULL ORDER BY ERSN_ID"
        )
    ]

    tipos_receita = [
        {
            "tp_rbsn": int(r["TRBS_CD"]),
            "vocabulario": str(r["TRBS_VOCABULARIO_REGIME"] or "PADRAO"),
            "descricao": str(r["TRBS_DESCRICAO"]),
            "compoe_receita": bool(r["TRBS_IN_COMPOE_RECEITA"]),
            "is_compoe_receita": bool(r["TRBS_IN_IS_COMPOE_RECEITA"]),
            "fator_receita": float(r["TRBS_FATOR_RECEITA"]),
            "pendente_suspenso": bool(r["TRBS_IN_PENDENTE_SUSPENSO"]),
            "exige_aliquota": bool(r["TRBS_IN_EXIGE_ALIQUOTA"]),
            "vedado_nao_tributavel": bool(r["TRBS_IN_VEDADO_NAO_TRIBUTAVEL"]),
            "inicio_vigencia": r["TRBS_INICIO_VIGENCIA"],
            "fim_vigencia": r["TRBS_FIM_VIGENCIA"],
        }
        for r in conn.execute(
            "SELECT * FROM TIPO_RECEITA_BRUTA_SIMPLES_NACIONAL WHERE TRBS_FIM_VIGENCIA IS NULL ORDER BY TRBS_VOCABULARIO_REGIME, TRBS_CD"
        )
    ]

    situacoes_iss = [
        {
            "campo": str(r["SIPA_CAMPO"]),
            "valor": str(r["SIPA_VALOR"]),
            "regra": str(r["SIPA_REGRA"]),
            "tipo_aliquota": str(r["SIPA_TIPO_ALIQUOTA"]),
            "ordem": int(r["SIPA_ORDEM"]),
            "inicio_vigencia": r["SIPA_INICIO_VIGENCIA"],
            "fim_vigencia": r["SIPA_FIM_VIGENCIA"],
        }
        for r in conn.execute(
            "SELECT * FROM SITUACAO_ISS_PAR_ALIQUOTA_SIMPLES_NACIONAL WHERE SIPA_FIM_VIGENCIA IS NULL ORDER BY SIPA_ORDEM"
        )
    ]

    transicao_gov = [
        {
            "fator": float(r["TACG_FATOR"]),
            "inicio_vigencia": r["TACG_INICIO_VIGENCIA"],
            "fim_vigencia": r["TACG_FIM_VIGENCIA"],
        }
        for r in conn.execute(
            "SELECT * FROM TRANSICAO_ALIQUOTA_COMPRA_GOV_SIMPLES_NACIONAL ORDER BY TACG_INICIO_VIGENCIA"
        )
    ]

    return {
        "atividades": atividades,
        "regimes_apuracao": regimes,
        "enquadramentos": enquadramentos,
        "tipos_receita_bruta": tipos_receita,
        "situacoes_iss_par_aliquota": situacoes_iss,
        "transicao_compra_gov": transicao_gov,
    }


def importar_catalogos_de_sqlite_rfb(
    source_path: Union[str, Path],
    destino_dir: Optional[Union[str, Path]] = None,
) -> Dict[str, Any]:
    """Importa todos os catálogos oficiais do SQLite (ou `flyway/sql/`) da RFB para `pynfse`."""
    target_dir = Path(destino_dir).expanduser() if destino_dir else get_catalogs_dir()
    target_dir.mkdir(parents=True, exist_ok=True)

    existing_servicos = _read_existing_or_builtin(target_dir, "servicos_ctribnac.json", [])
    existing_indop = _read_existing_or_builtin(target_dir, "indop_tabela.json", [])
    existing_indop_map = {str(i.get("cIndOp") or "").zfill(6): i for i in existing_indop}

    servicos_por_lc116: Dict[str, List[str]] = {}
    desc_lc116_map: Dict[str, str] = {}
    for srv in existing_servicos:
        lc = str(srv.get("item_lc116") or "").strip()
        if lc:
            servicos_por_lc116.setdefault(lc, []).append(str(srv.get("cTribNac") or "").zfill(6))
            desc_lc116_map.setdefault(lc, str(srv.get("descricao") or ""))

    conn = _open_rfb_sqlite(source_path)
    try:
        conn.row_factory = sqlite3.Row

        # 0. Versão oficial
        ver_row = conn.execute(
            "SELECT VRBD_VERSAO_BASE_DADO, VRBD_DATA, VRBD_DESCRICAO "
            "FROM VERSAO_BASE_DADO ORDER BY VRBD_ID DESC LIMIT 1"
        ).fetchone()
        versao_db = str(ver_row["VRBD_VERSAO_BASE_DADO"]) if ver_row else "SQLITE_RFB"
        data_versao = str(ver_row["VRBD_DATA"]) if ver_row else None
        desc_versao = str(ver_row["VRBD_DESCRICAO"]) if ver_row else None

        # 1. Tabela cIndOp (INDICADOR_OPERACAO_IBS_CBS — preserva todas as janelas de vigência, ex.: <= 2026-12-06 e >= 2026-12-07)
        indop_rows = conn.execute(
            "SELECT * FROM INDICADOR_OPERACAO_IBS_CBS ORDER BY IOIC_CD, IOIC_INICIO_VIGENCIA"
        ).fetchall()
        indop_by_id: Dict[int, sqlite3.Row] = {int(r["IOIC_ID"]): r for r in indop_rows}
        indop_tabela: List[Dict[str, Any]] = []
        for r in indop_rows:
            cod = _clean_digits(r["IOIC_CD"]).zfill(6)
            prev = existing_indop_map.get(cod, {})
            indop_tabela.append(
                {
                    "cIndOp": cod,
                    "tipo_operacao": str(r["IOIC_TIPO_OPERACAO"] or prev.get("tipo_operacao") or ""),
                    "local_incidencia": str(r["IOIC_LOCAL_INCIDENCIA"] or prev.get("local_incidencia") or ""),
                    "cd_local_incidencia": r["IOIC_CD_LOCAL_INCIDENCIA"],
                    "cd_local_fornecimento_dfe": r["IOIC_CD_LOCAL_FORNECIMENTO_DFE"],
                    "dth_ini_vig": r["IOIC_INICIO_VIGENCIA"],
                    "dth_fim_vig": r["IOIC_FIM_VIGENCIA"],
                    "imovel_obrigatorio": bool(prev.get("imovel_obrigatorio", cod in {"020101", "020201", "020301"})),
                }
            )

        # 2. Tabela LC 116 oficial para descrições
        for r in conn.execute("SELECT LSLC_CD, LSLC_DESCRICAO FROM LISTA_SERVICOS_LC_116"):
            lc = _normalize_lc116(r["LSLC_CD"])
            if lc and lc not in desc_lc116_map:
                desc_lc116_map[lc] = str(r["LSLC_DESCRICAO"] or "")

        # 3. Tabela NBS oficial (1.237+ entradas)
        nbs_rows = conn.execute(
            "SELECT NBS_CD, NBS_DESCRICAO, NBS_LC_116, NBS_INICIO_VIGENCIA, NBS_FIM_VIGENCIA "
            "FROM NBS WHERE NBS_FIM_VIGENCIA IS NULL ORDER BY NBS_CD"
        ).fetchall()
        nbs_desc_map: Dict[str, str] = {}
        for r in nbs_rows:
            cnbs = _clean_digits(r["NBS_CD"]).zfill(9)
            nbs_desc_map[cnbs] = str(r["NBS_DESCRICAO"] or "")

        # 4. Anexo VIII / Calculadora RFB oficial (CLASSIF_NBS_INDOP_LC — preserva todas as janelas de vigência)
        correlacoes_rows = conn.execute(
            """
            SELECT cn.CNIL_LSLC_CD, cn.CNIL_NBS_CD, cn.CNIL_IOIC_ID, cn.CNIL_CLTR_ID,
                   cn.CNIL_IN_PS_ONEROSA, cn.CNIL_IN_ADQ_EXTERIOR,
                   cn.CNIL_INICIO_VIGENCIA, cn.CNIL_FIM_VIGENCIA,
                   ct.CLTR_CD, ct.CLTR_DESCRICAO
            FROM CLASSIF_NBS_INDOP_LC cn
            JOIN CLASSIFICACAO_TRIBUTARIA ct ON ct.CLTR_ID = cn.CNIL_CLTR_ID
            ORDER BY cn.CNIL_LSLC_CD, cn.CNIL_NBS_CD, ct.CLTR_CD, cn.CNIL_INICIO_VIGENCIA
            """
        ).fetchall()
        anexo_viii_codes = {str(r["CLTR_CD"]).strip().zfill(6) for r in correlacoes_rows}
        vigencias_transicao = sorted(
            {
                str(r["CNIL_INICIO_VIGENCIA"])[:10]
                for r in correlacoes_rows
                if r["CNIL_INICIO_VIGENCIA"] and str(r["CNIL_INICIO_VIGENCIA"])[:10] > "2026-01-01"
            }
        )

        # 5. CST, cClassTrib e Regras RTC
        class_trib_data, regras_rtc = _extract_class_trib_and_rules(conn, anexo_viii_codes)
        ct_by_code = {item["codigo"]: item for item in class_trib_data["classificacoes"]}

        # Montar correlacao_anexo_viii.json com ps_onerosa e adq_exterior REAIS
        correlacoes: List[Dict[str, Any]] = []
        combos_by_nbs: Dict[str, List[Dict[str, Any]]] = {}
        lc_by_nbs: Dict[str, List[str]] = {}
        ctrib_by_nbs: Dict[str, List[str]] = {}

        for r in correlacoes_rows:
            lc = _normalize_lc116(r["CNIL_LSLC_CD"])
            cnbs = _clean_digits(r["CNIL_NBS_CD"]).zfill(9)
            cod_ct = str(r["CLTR_CD"]).strip().zfill(6)
            indop_row = indop_by_id.get(int(r["CNIL_IOIC_ID"]))
            cod_indop = _clean_digits(indop_row["IOIC_CD"]).zfill(6) if indop_row else "100301"
            ct_meta = ct_by_code.get(cod_ct, {})
            codigos_ctrib = servicos_por_lc116.get(lc) or ([f"{lc.replace('.', '')}01"] if "." in lc else [])
            ps_onerosa = "S" if r["CNIL_IN_PS_ONEROSA"] in (1, "1", "S", True) else "N"
            adq_exterior = "S" if r["CNIL_IN_ADQ_EXTERIOR"] in (1, "1", "S", True) else "N"

            corr_item = {
                "item_lc116": lc,
                "cTribNac": codigos_ctrib[0] if codigos_ctrib else "",
                "codigos_cTribNac": codigos_ctrib,
                "descricao_lc116": desc_lc116_map.get(lc, ""),
                "nbs": _format_nbs_dotted(cnbs),
                "cNBS": cnbs,
                "descricao_nbs": nbs_desc_map.get(cnbs, ""),
                "ps_onerosa": ps_onerosa,
                "adq_exterior": adq_exterior,
                "indop": cod_indop,
                "local_incidencia": str(indop_row["IOIC_LOCAL_INCIDENCIA"]) if indop_row else "",
                "cst": ct_meta.get("cst") or cod_ct[:3],
                "cClassTrib": cod_ct,
                "nome_cClassTrib": ct_meta.get("nome") or str(r["CLTR_DESCRICAO"] or ""),
                "perc_red_ibs": ct_meta.get("perc_red_ibs", 0.0),
                "perc_red_cbs": ct_meta.get("perc_red_cbs", 0.0),
                "dth_ini_vig": r["CNIL_INICIO_VIGENCIA"],
                "dth_fim_vig": r["CNIL_FIM_VIGENCIA"],
                "fonte": "sqlite_rfb",
            }
            correlacoes.append(corr_item)

            combo = {
                "cClassTrib": cod_ct,
                "cIndOp": cod_indop,
                "cst": corr_item["cst"],
                "ps_onerosa": ps_onerosa,
                "adq_exterior": adq_exterior,
                "dth_ini_vig": r["CNIL_INICIO_VIGENCIA"],
                "dth_fim_vig": r["CNIL_FIM_VIGENCIA"],
                "fonte": "calculadora_rfb",
            }
            combos_by_nbs.setdefault(cnbs, [])
            if combo not in combos_by_nbs[cnbs]:
                combos_by_nbs[cnbs].append(combo)
            if lc:
                lc_by_nbs.setdefault(cnbs, [])
                if lc not in lc_by_nbs[cnbs]:
                    lc_by_nbs[cnbs].append(lc)
            for ct_nac in codigos_ctrib:
                ctrib_by_nbs.setdefault(cnbs, [])
                if ct_nac not in ctrib_by_nbs[cnbs]:
                    ctrib_by_nbs[cnbs].append(ct_nac)

        # 6. Montar nbs_tabela.json
        nbs_tabela: List[Dict[str, Any]] = []
        for r in nbs_rows:
            cnbs = _clean_digits(r["NBS_CD"]).zfill(9)
            itens_lc = list(lc_by_nbs.get(cnbs, []))
            if r["NBS_LC_116"]:
                for part in re.split(r"[,;/\s]+", str(r["NBS_LC_116"])):
                    p_clean = _normalize_lc116(part)
                    if p_clean and p_clean not in itens_lc:
                        itens_lc.append(p_clean)
            no_anexo = cnbs in combos_by_nbs
            combinacoes_nbs = (
                combos_by_nbs[cnbs]
                if no_anexo
                else [{"cClassTrib": "000001", "cIndOp": "100301", "cst": "000", "fonte": "regra_geral"}]
            )
            nbs_tabela.append(
                {
                    "cNBS": cnbs,
                    "nbs": _format_nbs_dotted(cnbs),
                    "descricao": str(r["NBS_DESCRICAO"] or ""),
                    "itens_lc116": itens_lc,
                    "codigos_cTribNac": ctrib_by_nbs.get(cnbs, []),
                    "no_anexo_viii": no_anexo,
                    "dth_ini_vig": r["NBS_INICIO_VIGENCIA"],
                    "dth_fim_vig": r["NBS_FIM_VIGENCIA"],
                    "fonte": "sqlite_rfb" if no_anexo else "regra_geral",
                    "combinacoes": combinacoes_nbs,
                }
            )

        # 7. Simples Nacional
        simples_catalogo = _extract_simples_nacional_catalog(conn)

        # 8. Localidades IBGE (5.573 municípios da base RFB)
        uf_by_cd = {int(r["UF_CD"]): str(r["UF_SIGLA"]) for r in conn.execute("SELECT UF_CD, UF_SIGLA FROM UF")}
        localidades: Dict[str, List[str]] = {}
        for r in conn.execute(
            "SELECT MUNI_CD, MUNI_NOME, MUNI_UF_CD FROM MUNICIPIO WHERE MUNI_FIM_VIGENCIA IS NULL"
        ):
            cod_mun = _clean_digits(r["MUNI_CD"]).zfill(7)
            if cod_mun and cod_mun != "0000000":
                localidades[cod_mun] = [str(r["MUNI_NOME"] or ""), uf_by_cd.get(int(r["MUNI_UF_CD"]), "")]

        metadata = {
            "versao_db": versao_db,
            "data_versao_db": data_versao,
            "descricao_versao_db": desc_versao,
            "anexo_viii_versao": f"CLASSIF_NBS_INDOP_LC ({versao_db})",
            "anexo_vii_versao": f"INDICADOR_OPERACAO_IBS_CBS ({versao_db})",
            "vigencias_transicao": vigencias_transicao,
            "atualizado_em": dt.datetime.now(dt.UTC).isoformat(),
            "fontes": [
                f"SQLite Oficial RFB ({versao_db}) — ReceitaFederal/calculadora-rtc-regime-regular (MIT)",
            ],
            "calculadora_validada": True,
            "origem_sqlite_rfb": True,
        }

        _atomic_write_json(target_dir / "class_trib_completa.json", class_trib_data)
        _atomic_write_json(target_dir / "servicos_ctribnac.json", existing_servicos)
        _atomic_write_json(target_dir / "indop_tabela.json", indop_tabela)
        _atomic_write_json(target_dir / "correlacao_anexo_viii.json", correlacoes)
        _atomic_write_json(target_dir / "nbs_tabela.json", nbs_tabela)
        _atomic_write_json(target_dir / "regras_rtc.json", regras_rtc)
        _atomic_write_json(target_dir / "simples_nacional_catalogo.json", simples_catalogo)
        if localidades:
            _atomic_write_json(target_dir / "localidades_ibge.json", localidades, indent=None)
        _atomic_write_json(target_dir / "catalog_metadata.json", metadata)
    finally:
        conn.close()

    metadados = reload_catalogs()
    return {
        "atualizado": True,
        "motivo": f"Catálogos importados com sucesso do SQLite oficial RFB ({versao_db}).",
        "metadados": metadados,
    }

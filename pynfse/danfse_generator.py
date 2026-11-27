"""Gerador oficial de DANFSe em Python puro conforme NT 008 SE/CGNFS-e v1.02 (Layout v2.0).

Porta para Python (100% offline, usando fpdf2 + qrcode em memória) todas as regras
de preparação, apresentação, totalização, segurança XML e layout da especificação
oficial da Receita Federal (`calculadora-rtc-gerador-danfse`).
"""

from __future__ import annotations

import io
import re
import xml.etree.ElementTree as ET
from datetime import date
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import qrcode
from fpdf import FPDF

from pynfse.constants import (
    CSTAT_NFSE_MAP,
    FINALIDADE_NFSE_MAP,
    MUNICIPIOS_IBGE,
    NS,
    OPCAO_SIMPLES_NACIONAL_MAP,
    REGIME_APURACAO_SN_MAP,
    REGIME_ESPECIAL_TRIBUTACAO_MAP,
    SUSPENSAO_EXIGIBILIDADE_MAP,
    TIPO_BENEFICIO_MUNICIPAL_MAP,
    TIPO_EMITENTE_MAP,
    TIPO_IMUNIDADE_MAP,
    TIPO_RETENCAO_ISSQN_MAP,
    TIPO_RETENCAO_PISCOFINS_MAP,
    TRIBUTACAO_ISSQN_MAP,
    resolver_municipio_ibge,
)
from pynfse.utils import (
    find_xml_float,
    find_xml_text,
    format_cep,
    format_cnpj_cpf,
    format_currency,
    format_date,
    format_percent,
    format_phone,
)

MAX_XML_INPUT_SIZE = 5 * 1024 * 1024  # 5 MiB (ADR006 RFB)
MAX_DESC_SERV_CHARS = 1300
MAX_INFO_COMPL_CHARS = 2000

_AMPERSAND_SOLTO_RE = re.compile(r"&(?!(?:amp|lt|gt|quot|apos|#\d+|#x[0-9a-fA-F]+);)")
_DTD_OR_ENTITY_RE = re.compile(r"<!\s*(?:DOCTYPE|ENTITY)\b", re.IGNORECASE)


def sanitizar_ampersand_xml(xml_content: str) -> str:
    """Escapa `&` soltos em XMLs legados sem alterar entidades XML válidas."""
    return _AMPERSAND_SOLTO_RE.sub("&amp;", xml_content)


def rejeitar_dtd_e_entidades(xml_content: str) -> None:
    """Rejeita declarações `<!DOCTYPE` ou `<!ENTITY` antes do parse XML (mitigação XXE/Billion Laughs)."""
    if _DTD_OR_ENTITY_RE.search(xml_content):
        raise ValueError("XML rejeitado por segurança: declarações DOCTYPE/ENTITY não são permitidas.")


def _obter_logo_prefeitura_local(mun_nome: str) -> Optional[Path]:
    """Busca exclusivamente em `assets/` locais o brasão da prefeitura (100% offline)."""
    if not mun_nome or mun_nome == "-":
        return None
    mun_clean = mun_nome.strip().lower().replace(" ", "_")
    assets_dir = Path(__file__).parent / "assets"
    if not assets_dir.exists():
        return None
    for ext in (".png", ".jpg", ".jpeg"):
        candidate = assets_dir / f"logo-prefeitura-{mun_clean}{ext}"
        if candidate.exists():
            return candidate
    return None


def _obter_ou_baixar_logo_prefeitura(mun_nome: str, uf: str = "") -> Optional[Path]:
    """Alias retrocompatível (agora 100% offline — não executa requisições HTTP em runtime)."""
    _ = uf
    return _obter_logo_prefeitura_local(mun_nome)


def _find_text(root: Optional[ET.Element], xpath: str, default: str = "-") -> str:
    """Busca texto de elemento XML com namespace SPED."""
    return find_xml_text(root, xpath, default=default) or default


def _find_float(root: Optional[ET.Element], xpath: str) -> float:
    """Busca valor float de elemento XML com namespace SPED."""
    return find_xml_float(root, xpath, default=0.0)


def _find_float_opt(root: Optional[ET.Element], xpath: str) -> Optional[float]:
    """Busca valor float opcional retornando `None` quando a tag não existe no XML."""
    if root is None:
        return None
    el = root.find(xpath, NS)
    if el is None or el.text is None or not el.text.strip():
        return None
    try:
        return float(el.text.strip().replace(",", "."))
    except ValueError:
        return None


def _formatar_moeda_ou_traco(valor: Optional[float]) -> str:
    if valor is None or valor == 0.0:
        return "-"
    return format_currency(valor)


def _formatar_percentual_ou_traco(valor: Optional[float]) -> str:
    if valor is None or valor == 0.0:
        return "-"
    return format_percent(valor)


def _formatar_nbs(codigo: str) -> str:
    digits = "".join(ch for ch in (codigo or "") if ch.isdigit())
    if len(digits) != 9:
        return codigo.strip() if codigo and codigo.strip() != "-" else "-"
    return f"{digits[0]}.{digits[1:5]}.{digits[5:7]}.{digits[7:]}"


def _formatar_ctrib_nac(codigo: str) -> str:
    digits = "".join(ch for ch in (codigo or "") if ch.isdigit())
    if len(digits) == 6:
        return f"{digits[:2]}.{digits[2:4]}.{digits[4:6]}"
    return codigo.strip() if codigo and codigo.strip() != "-" else "-"


def _combinar_com_barra(*valores: str) -> str:
    partes: List[str] = []
    tem_info = False
    for v in valores:
        txt = (v or "").strip()
        if not txt or txt == "-":
            partes.append("-")
        else:
            partes.append(txt)
            tem_info = True
    return " / ".join(partes) if tem_info else "-"


def _montar_endereco(lgr: str, nro: str, cpl: str, bairro: str) -> str:
    lgr = "" if not lgr or lgr == "-" else lgr.strip()
    nro = "" if not nro or nro == "-" else nro.strip()
    cpl = "" if not cpl or cpl == "-" else cpl.strip()
    bairro = "" if not bairro or bairro == "-" else bairro.strip()
    if not any((lgr, nro, cpl, bairro)):
        return "-"
    base = ", ".join(p for p in (lgr, nro) if p)
    if cpl:
        base = f"{base} {cpl}".strip()
    if bairro:
        base = f"{base} - {bairro}".strip(" -")
    return base or "-"


def _exibir_pis_cofins(d_compet: str) -> bool:
    """Regra NT 008 v1.02: PIS/COFINS próprios são exibidos apenas até 31/12/2026."""
    raw = (d_compet or "").strip()
    if not raw or raw == "-":
        return True
    try:
        iso = raw[:10]
        if "/" in iso and len(iso) == 10:
            dd, mm, yyyy = iso.split("/")
            dt = date(int(yyyy), int(mm), int(dd))
        else:
            dt = date.fromisoformat(iso)
        return dt <= date(2026, 12, 31)
    except ValueError:
        return True


def _truncar_com_reticencias(texto: str, limite: int) -> str:
    limpo = (texto or "").strip()
    if len(limpo) <= limite:
        return limpo
    corte = max(0, limite - 3)
    return limpo[:corte].rstrip(" \n") + "..."


def _truncar_compl_preservando_totais(texto_base: str, linha_tributos: str, limite: int = MAX_INFO_COMPL_CHARS) -> str:
    base = (texto_base or "").strip()
    trib = (linha_tributos or "").strip()
    if not base:
        return trib
    if len(base) <= limite - 3:
        return f"{base} | {trib}" if trib else base
    desc = base[: max(0, limite - 3)].rstrip(" \n") + "..."
    return f"{desc} | {trib}" if trib else desc


def _normalizar_status(status: str, c_stat: str = "") -> str:
    st = (status or "NORMAL").strip().upper()
    if st in {"1", "SUBSTITUIDA", "SUBSTITUÍDA"}:
        return "SUBSTITUÍDA"
    if st in {"2", "CANCELADA"}:
        return "CANCELADA"
    if st in {"0", "NORMAL", "VALIDA", "VÁLIDA"}:
        if c_stat == "101":
            return "CANCELADA"
        if c_stat == "102":
            return "SUBSTITUÍDA"
        return "NORMAL"
    return st


class DanfsePDF(FPDF):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, unit="mm", format="A4", **kwargs)
        self.set_auto_page_break(auto=False)
        self.set_margins(left=0, top=0, right=0)
        self.add_page()

    def watermark(self, status: str):
        """Adiciona marca d'água CANCELADA ou SUBSTITUÍDA conforme item 2.5.1/2.5.2 da NT 008."""
        texto = _normalizar_status(status)
        if texto not in {"CANCELADA", "SUBSTITUÍDA"}:
            return

        self.set_font("Helvetica", "B", 54)
        self.set_text_color(210, 210, 210)
        with self.rotation(angle=45, x=105, y=148):
            self.set_xy(0, 143)
            self.cell(w=210, h=14, text=texto, align="C")
        self.set_text_color(0, 0, 0)

    def draw_field(
        self,
        label: str,
        value: str,
        x: float,
        y: float,
        w: float,
        h: float,
        align: str = "L",
        fill: bool = False,
        value_font_size: float = 7.2,
    ):
        """Desenha um retângulo de campo com etiqueta e valor truncado com segurança."""
        if fill:
            self.set_fill_color(242, 242, 242)
            self.rect(x, y, w, h, style="FD")
        else:
            self.rect(x, y, w, h, style="D")

        self.set_font("Helvetica", "B", 5.2)
        self.set_xy(x + 1, y + 0.5)
        self.cell(w - 2, 1.9, label.upper(), border=0)

        self.set_font("Helvetica", "", value_font_size)
        val_str = str(value if value is not None else "-")
        max_w = max(1.0, w - 2)
        if self.get_string_width(val_str) > max_w:
            while len(val_str) > 0 and self.get_string_width(val_str + "...") > max_w:
                val_str = val_str[:-1]
            val_str = val_str + "..."

        y_val = y + 2.3 + max(0.0, (h - 5.6) * 0.45)
        self.set_xy(x + 1, y_val)
        self.cell(w - 2, 3.0, val_str, border=0, align=align)

    def draw_multiline_field(
        self,
        label: str,
        value: str,
        x: float,
        y: float,
        w: float,
        h: float,
        fill: bool = False,
        font_size: float = 7.0,
        line_h: float = 2.8,
    ):
        """Desenha um campo com conteúdo multilinha respeitando estritamente a altura `h`."""
        if fill:
            self.set_fill_color(242, 242, 242)
            self.rect(x, y, w, h, style="FD")
        else:
            self.rect(x, y, w, h, style="D")

        top_offset = 0.6
        if label:
            self.set_font("Helvetica", "B", 5.2)
            self.set_xy(x + 1, y + 0.5)
            self.cell(w - 2, 1.9, label.upper(), border=0)
            top_offset = 2.5

        usable_h = max(line_h, h - top_offset - 0.6)
        max_lines = max(1, int(usable_h // line_h))

        self.set_font("Helvetica", "", font_size)
        text = str(value or "").replace("\r\n", "\n").replace("\r", "\n")
        wrapped = self._wrap_lines(text, max(2.0, w - 2.0), max_lines)
        self.set_xy(x + 1, y + top_offset)
        for line in wrapped:
            self.cell(w - 2, line_h, line, border=0, align="L", new_x="LMARGIN", new_y="NEXT")
            self.set_x(x + 1)

    def _wrap_lines(self, text: str, max_w: float, max_lines: int) -> List[str]:
        if not text:
            return []
        lines: List[str] = []
        paragraphs = text.split("\n")
        truncated = False
        for p_idx, para in enumerate(paragraphs):
            words = para.split()
            if not words:
                lines.append("")
                if len(lines) >= max_lines:
                    truncated = p_idx < len(paragraphs) - 1
                    break
                continue
            current = ""
            for w_idx, word in enumerate(words):
                candidate = f"{current} {word}".strip() if current else word
                if self.get_string_width(candidate) <= max_w:
                    current = candidate
                else:
                    if current:
                        lines.append(current)
                        if len(lines) >= max_lines:
                            truncated = True
                            break
                        current = word
                    else:
                        # Palavra maior que a largura: quebra caractere a caractere
                        chunk = word
                        while chunk and self.get_string_width(chunk) > max_w:
                            chunk = chunk[:-1]
                        lines.append(chunk or word[:1])
                        if len(lines) >= max_lines:
                            truncated = True
                            break
                        current = word[len(chunk) :] if chunk else ""
                if len(lines) >= max_lines and w_idx < len(words) - 1:
                    truncated = True
                    break
            if truncated:
                break
            if current:
                lines.append(current)
                if len(lines) >= max_lines and p_idx < len(paragraphs) - 1:
                    truncated = True
                    break

        lines = lines[:max_lines]
        if truncated and lines:
            last = lines[-1]
            while last and self.get_string_width(last + "...") > max_w:
                last = last[:-1]
            lines[-1] = (last.rstrip() + "...") if last else "..."
        return lines


class DanfseGenerator:
    """Gerador de DANFSe em Python puro aderente à NT 008 SE/CGNFS-e v1.02 (Layout v2.0)."""

    def __init__(self, xml_path: str, status: str = "NORMAL", canhoto: bool = True):
        self.xml_path = xml_path
        self.status_informado = status
        self.canhoto = bool(canhoto)
        self.pdf = DanfsePDF()
        self.dados: Dict[str, Any] = {}
        self._parse_xml()
        self.status = _normalizar_status(status, self.dados.get("cStat_raw", ""))

    def _carregar_xml_seguro(self) -> ET.Element:
        raw_input = (self.xml_path or "").strip()
        if not raw_input:
            raise ValueError("XML de entrada está vazio.")

        if raw_input.startswith("<?xml") or raw_input.startswith("<NFSe") or raw_input.startswith("<CompNfse"):
            xml_text = raw_input
        else:
            p = Path(raw_input)
            if not p.exists():
                raise ValueError(f"Arquivo XML não encontrado: {raw_input}")
            xml_bytes = p.read_bytes()
            if len(xml_bytes) > MAX_XML_INPUT_SIZE:
                raise ValueError(f"XML excede o tamanho máximo permitido de {MAX_XML_INPUT_SIZE} bytes.")
            xml_text = xml_bytes.decode("utf-8", errors="replace")

        if len(xml_text.encode("utf-8")) > MAX_XML_INPUT_SIZE:
            raise ValueError(f"XML excede o tamanho máximo permitido de {MAX_XML_INPUT_SIZE} bytes.")

        xml_text = sanitizar_ampersand_xml(xml_text)
        if len(xml_text.encode("utf-8")) > MAX_XML_INPUT_SIZE:
            raise ValueError(f"XML sanitizado excede o tamanho máximo permitido de {MAX_XML_INPUT_SIZE} bytes.")

        rejeitar_dtd_e_entidades(xml_text)

        try:
            return ET.fromstring(xml_text.lstrip("\ufeff \t\r\n"))
        except Exception as e:
            raise ValueError(f"Falha ao carregar XML: {e}") from e

    @staticmethod
    def _resolver_mun(cod: str, fallback_nome: str = "", fallback_uf: str = "") -> Tuple[str, str]:
        resolved = resolver_municipio_ibge(cod)
        if resolved:
            return resolved
        cod_clean = "".join(ch for ch in (cod or "") if ch.isdigit())
        if cod_clean in MUNICIPIOS_IBGE:
            return MUNICIPIOS_IBGE[cod_clean]
        nome = "" if not fallback_nome or fallback_nome == "-" else fallback_nome.strip()
        uf = "" if not fallback_uf or fallback_uf == "-" else fallback_uf.strip().upper()
        return nome, uf

    def _montar_linha_totais_tributos(
        self,
        v_fed: float,
        v_est: float,
        v_mun: float,
        p_fed: float,
        p_est: float,
        p_mun: float,
    ) -> str:
        if v_fed > 0 or v_est > 0 or v_mun > 0:
            return (
                "Totais aproximados dos Tributos cfe. Lei nº 12.741/2012: "
                f"Federais: {format_currency(v_fed)}; "
                f"Estaduais: {format_currency(v_est)}; "
                f"Municipais: {format_currency(v_mun)};"
            )
        if p_fed > 0 or p_est > 0 or p_mun > 0:
            return (
                "Totais aproximados dos Tributos cfe. Lei nº 12.741/2012: "
                f"Federais: {format_percent(p_fed)}; "
                f"Estaduais: {format_percent(p_est)}; "
                f"Municipais: {format_percent(p_mun)};"
            )
        return (
            "Totais aproximados dos Tributos cfe. Lei nº 12.741/2012: "
            "Federais: R$ 0,00; Estaduais: R$ 0,00; Municipais: R$ 0,00;"
        )

    def _montar_texto_complementar(self, dps: Optional[ET.Element]) -> str:
        if dps is None:
            return ""
        serv = dps.find("pynfse:serv", NS)
        info_el = serv.find("pynfse:infoCompl", NS) if serv is not None else None
        x_inf_comp = ""
        doc_ref = ""
        id_doc_tec = ""
        x_ped = ""
        x_out_inf = ""
        item_ped_parts: List[str] = []

        if info_el is not None:
            x_inf_comp = _find_text(info_el, "pynfse:xInfComp", "")
            # Retrocompatibilidade com XMLs legados que trazem texto direto em <infoCompl>
            if not x_inf_comp and info_el.text and info_el.text.strip():
                x_inf_comp = info_el.text.strip()
            doc_ref = _find_text(info_el, "pynfse:docRef", "")
            id_doc_tec = _find_text(info_el, "pynfse:idDocTec", "")
            x_ped = _find_text(info_el, "pynfse:xPed", "")
            x_out_inf = _find_text(info_el, "pynfse:xOutInf", "")
            for item_el in info_el.findall("pynfse:gItemPed/pynfse:xItemPed", NS):
                if item_el.text and item_el.text.strip():
                    item_ped_parts.append(item_el.text.strip())

        ch_subst = _find_text(dps, "pynfse:subst/pynfse:chSubstda", "")
        c_obra = _find_text(serv, "pynfse:obra/pynfse:cObra", "")
        insc_imob = _find_text(serv, "pynfse:obra/pynfse:inscImobFisc", "")
        if not insc_imob:
            insc_imob = _find_text(dps, "pynfse:IBSCBS/pynfse:imovel/pynfse:inscImobFisc", "")
        id_atv_evt = _find_text(serv, "pynfse:atvEvento/pynfse:idAtvEvt", "")

        campos = [
            ("Inf. Cont.:", x_inf_comp),
            ("NFS-e Subst.:", ch_subst),
            ("Doc. Ref.:", doc_ref),
            ("Cod. Obra:", c_obra),
            ("Insc. Imob.:", insc_imob),
            ("Cod. Evt.:", id_atv_evt),
            ("Doc. Tec.:", id_doc_tec),
            ("Núm. Ped.:", x_ped),
            ("Item Ped.:", ", ".join(item_ped_parts)),
            ("Inf. A. T. Mun.:", x_out_inf),
        ]
        partes = [f"{lbl} {val.strip()}" for lbl, val in campos if val and val.strip() and val.strip() != "-"]
        return " | ".join(partes)

    def _parse_xml(self):
        root = self._carregar_xml_seguro()

        inf = root.find("pynfse:infNFSe", NS)
        if inf is None:
            inf = root

        versao = root.get("versao", "2.00")
        versao_txt = "DANFSe v1.0" if versao.startswith("1.") else "DANFSe v2.0"

        chave = inf.get("Id", "").replace("NFS", "").strip()
        nNFSe = _find_text(inf, "pynfse:nNFSe")
        dCompet_raw = _find_text(inf, "pynfse:dCompet", "")
        dhProc = _find_text(inf, "pynfse:dhProc")
        xLocEmi = _find_text(inf, "pynfse:xLocEmi", "")
        cStat_raw = _find_text(inf, "pynfse:cStat", "")

        dps = inf.find("pynfse:DPS/pynfse:infDPS", NS)
        if not dCompet_raw or dCompet_raw == "-":
            dCompet_raw = _find_text(dps, "pynfse:dCompet", "-")
        nDPS = _find_text(dps, "pynfse:nDPS")
        serie = _find_text(dps, "pynfse:serie")
        dhEmi = _find_text(dps, "pynfse:dhEmi")
        tpAmb = _find_text(dps, "pynfse:tpAmb", "1")
        tpEmit_raw = _find_text(dps, "pynfse:tpEmit", "")
        finNFSe_raw = _find_text(dps, "pynfse:IBSCBS/pynfse:finNFSe", "")

        # ---- Emitente / Prestador ----
        emit = inf.find("pynfse:emit", NS)
        if emit is None:
            emit = dps.find("pynfse:prest", NS) if dps is not None else None

        doc_prest = _find_text(emit, "pynfse:CNPJ")
        if doc_prest == "-":
            doc_prest = _find_text(emit, "pynfse:CPF")
        if doc_prest == "-":
            doc_prest = _find_text(emit, "pynfse:NIF")
        im_prest = _find_text(emit, "pynfse:IM")
        fone_prest = _find_text(emit, "pynfse:fone")
        nome_prest = _find_text(emit, "pynfse:xNome")
        email_prest = _find_text(emit, "pynfse:email")

        end_prest = None
        if emit is not None:
            for tag in ("pynfse:enderNac", "pynfse:enderExt", "pynfse:end"):
                end_prest = emit.find(tag, NS)
                if end_prest is not None:
                    break

        lgr_p = _find_text(end_prest, "pynfse:xLgr")
        if lgr_p and " - " in lgr_p and lgr_p[0].isdigit() and "-" in lgr_p.split(" - ")[0]:
            lgr_p = " - ".join(lgr_p.split(" - ")[1:])
        nro_p = _find_text(end_prest, "pynfse:nro")
        cpl_p = _find_text(end_prest, "pynfse:xCpl", "")
        bair_p = _find_text(end_prest, "pynfse:xBairro")
        mun_p_cod = _find_text(end_prest, "pynfse:cMun")
        if mun_p_cod == "-":
            mun_p_cod = _find_text(end_prest, "pynfse:endNac/pynfse:cMun")
        uf_p_raw = _find_text(end_prest, "pynfse:UF")
        if uf_p_raw == "-":
            uf_p_raw = _find_text(end_prest, "pynfse:endNac/pynfse:UF")
        cep_p = _find_text(end_prest, "pynfse:CEP")
        if cep_p == "-":
            cep_p = _find_text(end_prest, "pynfse:endNac/pynfse:CEP")

        mun_p_nome, uf_p = self._resolver_mun(mun_p_cod, xLocEmi, uf_p_raw)

        prest_dps = dps.find("pynfse:prest", NS) if dps is not None else None
        reg_trib = prest_dps.find("pynfse:regTrib", NS) if prest_dps is not None else None
        opSimpNac_raw = _find_text(reg_trib, "pynfse:opSimpNac", "")
        regApTribSN_raw = _find_text(reg_trib, "pynfse:regApTribSN", "")
        regEspTrib_raw = _find_text(reg_trib, "pynfse:regEspTrib", "0")

        # ---- Tomador ----
        toma = dps.find("pynfse:toma", NS) if dps is not None else None
        doc_toma_raw = _find_text(toma, "pynfse:CNPJ")
        if doc_toma_raw == "-":
            doc_toma_raw = _find_text(toma, "pynfse:CPF")
        if doc_toma_raw == "-":
            doc_toma_raw = _find_text(toma, "pynfse:NIF")
        im_toma = _find_text(toma, "pynfse:IM")
        fone_toma = _find_text(toma, "pynfse:fone")
        nome_toma = _find_text(toma, "pynfse:xNome")
        email_toma = _find_text(toma, "pynfse:email")
        end_toma = toma.find("pynfse:end", NS) if toma is not None else None
        mun_t_cod = _find_text(end_toma, "pynfse:endNac/pynfse:cMun")
        uf_t_raw = _find_text(end_toma, "pynfse:endNac/pynfse:UF")
        cep_t = _find_text(end_toma, "pynfse:endNac/pynfse:CEP")
        mun_t_nome, uf_t = self._resolver_mun(mun_t_cod, "", uf_t_raw)
        end_toma_lgr = _montar_endereco(
            _find_text(end_toma, "pynfse:xLgr"),
            _find_text(end_toma, "pynfse:nro"),
            _find_text(end_toma, "pynfse:xCpl", ""),
            _find_text(end_toma, "pynfse:xBairro"),
        )

        # ---- Destinatário (NT 008: infDPS/IBSCBS/dest com fallback infDPS/dest) ----
        dest = dps.find("pynfse:IBSCBS/pynfse:dest", NS) if dps is not None else None
        if dest is None and dps is not None:
            dest = dps.find("pynfse:dest", NS)
        doc_dest_raw = _find_text(dest, "pynfse:CNPJ")
        if doc_dest_raw == "-":
            doc_dest_raw = _find_text(dest, "pynfse:CPF")
        if doc_dest_raw == "-":
            doc_dest_raw = _find_text(dest, "pynfse:NIF")
        dest_eh_tomador = (
            doc_dest_raw != "-"
            and doc_toma_raw != "-"
            and "".join(ch for ch in doc_dest_raw if ch.isdigit())
            == "".join(ch for ch in doc_toma_raw if ch.isdigit())
        )
        fone_dest = _find_text(dest, "pynfse:fone")
        nome_dest = _find_text(dest, "pynfse:xNome")
        email_dest = _find_text(dest, "pynfse:email")
        end_dest = dest.find("pynfse:end", NS) if dest is not None else None
        mun_d_cod = _find_text(end_dest, "pynfse:endNac/pynfse:cMun")
        uf_d_raw = _find_text(end_dest, "pynfse:endNac/pynfse:UF")
        cep_d = _find_text(end_dest, "pynfse:endNac/pynfse:CEP")
        mun_d_nome, uf_d = self._resolver_mun(mun_d_cod, "", uf_d_raw)
        end_dest_lgr = _montar_endereco(
            _find_text(end_dest, "pynfse:xLgr"),
            _find_text(end_dest, "pynfse:nro"),
            _find_text(end_dest, "pynfse:xCpl", ""),
            _find_text(end_dest, "pynfse:xBairro"),
        )

        # ---- Intermediário ----
        interm = dps.find("pynfse:interm", NS) if dps is not None else None
        doc_interm_raw = _find_text(interm, "pynfse:CNPJ")
        if doc_interm_raw == "-":
            doc_interm_raw = _find_text(interm, "pynfse:CPF")
        if doc_interm_raw == "-":
            doc_interm_raw = _find_text(interm, "pynfse:NIF")
        im_interm = _find_text(interm, "pynfse:IM")
        fone_interm = _find_text(interm, "pynfse:fone")
        nome_interm = _find_text(interm, "pynfse:xNome")
        email_interm = _find_text(interm, "pynfse:email")
        end_interm = interm.find("pynfse:end", NS) if interm is not None else None
        mun_i_cod = _find_text(end_interm, "pynfse:endNac/pynfse:cMun")
        uf_i_raw = _find_text(end_interm, "pynfse:endNac/pynfse:UF")
        cep_i = _find_text(end_interm, "pynfse:endNac/pynfse:CEP")
        mun_i_nome, uf_i = self._resolver_mun(mun_i_cod, "", uf_i_raw)
        end_interm_lgr = _montar_endereco(
            _find_text(end_interm, "pynfse:xLgr"),
            _find_text(end_interm, "pynfse:nro"),
            _find_text(end_interm, "pynfse:xCpl", ""),
            _find_text(end_interm, "pynfse:xBairro"),
        )

        # ---- Serviço ----
        serv = dps.find("pynfse:serv", NS) if dps is not None else None
        cTribNac_raw = _find_text(serv, "pynfse:cServ/pynfse:cTribNac", "")
        cTribMun_raw = _find_text(serv, "pynfse:cServ/pynfse:cTribMun", "")
        cNBS_raw = _find_text(serv, "pynfse:cServ/pynfse:cNBS", "")
        xDescServ_raw = _find_text(serv, "pynfse:cServ/pynfse:xDescServ", "-")
        xTribMun = _find_text(inf, "pynfse:xTribMun", "")
        xTribNac = _find_text(inf, "pynfse:xTribNac", "")
        xDescTrib = xTribMun if xTribMun and xTribMun != "-" else xTribNac

        ctrib_fmt = _formatar_ctrib_nac(cTribNac_raw)
        if cTribMun_raw and cTribMun_raw != "-":
            ctrib_display = f"{ctrib_fmt} / {cTribMun_raw}" if ctrib_fmt != "-" else cTribMun_raw
        else:
            ctrib_display = ctrib_fmt
        if xDescTrib and xDescTrib != "-" and ctrib_display != "-":
            ctrib_com_desc = f"{ctrib_display} - {xDescTrib}"
        else:
            ctrib_com_desc = ctrib_display

        loc_prest = serv.find("pynfse:locPrest", NS) if serv is not None else None
        cLocPrest = _find_text(loc_prest, "pynfse:cLocPrestacao", "")
        cPaisPrest = _find_text(loc_prest, "pynfse:cPaisPrestacao", "")
        pais_prest = cPaisPrest.upper() if cPaisPrest and cPaisPrest != "-" else "BR"
        xLocPrest = _find_text(inf, "pynfse:xLocPrestacao", "")
        loc_prest_nome, uf_loc_prest = self._resolver_mun(cLocPrest, xLocPrest, "")
        loc_prest_formatado = _combinar_com_barra(loc_prest_nome, uf_loc_prest, pais_prest)

        # ---- Valores & Tributação Municipal (ISSQN) ----
        valores = dps.find("pynfse:valores", NS) if dps is not None else None
        inf_valores = inf.find("pynfse:valores", NS)
        vServ = _find_float(valores, "pynfse:vServPrest/pynfse:vServ")
        vDescIncond = _find_float(valores, "pynfse:vDescCondIncond/pynfse:vDescIncond")
        vDescCond = _find_float(valores, "pynfse:vDescCondIncond/pynfse:vDescCond")
        vDR = _find_float(valores, "pynfse:vDedRed/pynfse:vDR")
        vCalcDR = _find_float(inf_valores, "pynfse:vCalcDR")

        trib_mun = valores.find("pynfse:trib/pynfse:tribMun", NS) if valores is not None else None
        tribISSQN_raw = _find_text(trib_mun, "pynfse:tribISSQN", "")
        cPaisResult = _find_text(trib_mun, "pynfse:cPaisResult", "")
        tpImunidade_raw = _find_text(trib_mun, "pynfse:tpImunidade", "0")
        tpSusp_raw = _find_text(trib_mun, "pynfse:exigSusp/pynfse:tpSusp", "")
        nProcSusp = _find_text(trib_mun, "pynfse:exigSusp/pynfse:nProcesso", "-")
        tpBM_raw = _find_text(inf_valores, "pynfse:tpBM", "") or _find_text(trib_mun, "pynfse:BM/pynfse:tpBM", "")
        vCalcBM = _find_float(inf_valores, "pynfse:vCalcBM") or _find_float(trib_mun, "pynfse:BM/pynfse:vRedBCBM")
        tpRetISSQN_raw = _find_text(trib_mun, "pynfse:tpRetISSQN", "")
        is_retido = tpRetISSQN_raw in {"2", "3"}

        cLocIncid = _find_text(inf, "pynfse:cLocIncid", "")
        xLocIncid = _find_text(inf, "pynfse:xLocIncid", "")
        incid_nome, incid_uf = self._resolver_mun(cLocIncid, xLocIncid, "")
        pais_result = cPaisResult.upper() if cPaisResult and cPaisResult != "-" else "BR"
        loc_incid_issqn = _combinar_com_barra(incid_nome, incid_uf, pais_result)

        vBC = _find_float(inf_valores, "pynfse:vBC") or _find_float(valores, "pynfse:vBC")
        pAliqAplic_opt = _find_float_opt(inf_valores, "pynfse:pAliqAplic")
        if pAliqAplic_opt is None:
            pAliqAplic_opt = _find_float_opt(valores, "pynfse:pAliqAplic")
        vISSQN = _find_float(inf_valores, "pynfse:vISSQN") or _find_float(valores, "pynfse:vISSQN")

        tem_issqn = any(
            (
                tribISSQN_raw not in {"", "-", "0"},
                bool(incid_nome),
                vBC > 0,
                pAliqAplic_opt is not None,
                vISSQN > 0,
                tpRetISSQN_raw not in {"", "-", "0"},
            )
        )

        # ---- Tributação Federal (NT 008 v1.02 §2.4.5) ----
        trib_fed = valores.find("pynfse:trib/pynfse:tribFed", NS) if valores is not None else None
        vRetIRRF = _find_float(trib_fed, "pynfse:vRetIRRF")
        vRetCP = _find_float(trib_fed, "pynfse:vRetCP")
        vRetCSLL = _find_float(trib_fed, "pynfse:vRetCSLL")
        pc_el = trib_fed.find("pynfse:piscofins", NS) if trib_fed is not None else None
        vPis = _find_float(pc_el, "pynfse:vPis")
        vCofins = _find_float(pc_el, "pynfse:vCofins")
        tpRetPisCofins_raw = _find_text(pc_el, "pynfse:tpRetPisCofins", "")
        exibir_pis_cofins = _exibir_pis_cofins(dCompet_raw)

        if pc_el is not None and tpRetPisCofins_raw == "1":
            pis_debito_txt = format_currency(0.0)
            cofins_debito_txt = format_currency(0.0)
            contrib_soc_ret_val = vRetCSLL + vPis + vCofins
            contrib_soc_ret_txt = format_currency(contrib_soc_ret_val)
        else:
            pis_debito_txt = _formatar_moeda_ou_traco(vPis)
            cofins_debito_txt = _formatar_moeda_ou_traco(vCofins)
            contrib_soc_ret_txt = _formatar_moeda_ou_traco(vRetCSLL)
        desc_contrib_ret = TIPO_RETENCAO_PISCOFINS_MAP.get(tpRetPisCofins_raw, "-") if pc_el is not None else "-"

        # ---- Bloco IBS/CBS (14 campos NT 008 v1.02) ----
        ibscbs_inf = inf.find("pynfse:IBSCBS", NS)
        ibscbs_dps = dps.find("pynfse:IBSCBS", NS) if dps is not None else None
        has_ibscbs = ibscbs_inf is not None

        cst_ibscbs = _find_text(ibscbs_dps, "pynfse:valores/pynfse:trib/pynfse:gIBSCBS/pynfse:CST") if has_ibscbs else "-"
        cclasstrib_ibscbs = (
            _find_text(ibscbs_dps, "pynfse:valores/pynfse:trib/pynfse:gIBSCBS/pynfse:cClassTrib")
            if has_ibscbs
            else "-"
        )
        cindop_ibscbs = _find_text(ibscbs_dps, "pynfse:cIndOp") if has_ibscbs else "-"
        c_loc_ibscbs = _find_text(ibscbs_inf, "pynfse:cLocalidadeIncid", "")
        x_loc_ibscbs_raw = _find_text(ibscbs_inf, "pynfse:xLocalidadeIncid", "")
        loc_ibscbs_nome, loc_ibscbs_uf = self._resolver_mun(c_loc_ibscbs, x_loc_ibscbs_raw, "")

        v_calc_ree_rep = _find_float(ibscbs_inf, "pynfse:valores/pynfse:vCalcReeRepRes")
        v_exclusoes_bc = vDescIncond + vISSQN + vCalcDR + v_calc_ree_rep + vPis + vCofins
        v_bc_ibscbs = _find_float(ibscbs_inf, "pynfse:valores/pynfse:vBC")

        p_red_uf = _find_float_opt(ibscbs_inf, "pynfse:valores/pynfse:uf/pynfse:pRedAliqUF")
        p_red_mun = _find_float_opt(ibscbs_inf, "pynfse:valores/pynfse:mun/pynfse:pRedAliqMun")
        p_red_cbs = _find_float_opt(ibscbs_inf, "pynfse:valores/pynfse:fed/pynfse:pRedAliqCBS")

        p_ibs_uf = _find_float_opt(ibscbs_inf, "pynfse:valores/pynfse:uf/pynfse:pIBSUF")
        p_ibs_mun = _find_float_opt(ibscbs_inf, "pynfse:valores/pynfse:mun/pynfse:pIBSMun")
        p_aliq_efet_uf = _find_float_opt(ibscbs_inf, "pynfse:valores/pynfse:uf/pynfse:pAliqEfetUF")
        p_aliq_efet_mun = _find_float_opt(ibscbs_inf, "pynfse:valores/pynfse:mun/pynfse:pAliqEfetMun")
        p_cbs = _find_float_opt(ibscbs_inf, "pynfse:valores/pynfse:fed/pynfse:pCBS")
        p_aliq_efet_cbs = _find_float_opt(ibscbs_inf, "pynfse:valores/pynfse:fed/pynfse:pAliqEfetCBS")

        vIBSMun = _find_float(ibscbs_inf, "pynfse:totCIBS/pynfse:gIBS/pynfse:gIBSMunTot/pynfse:vIBSMun")
        vIBSUF = _find_float(ibscbs_inf, "pynfse:totCIBS/pynfse:gIBS/pynfse:gIBSUFTot/pynfse:vIBSUF")
        vIBSTot_xml = _find_float_opt(ibscbs_inf, "pynfse:totCIBS/pynfse:gIBS/pynfse:vIBSTot")
        vIBSTot_val = vIBSTot_xml if vIBSTot_xml is not None else round(vIBSMun + vIBSUF, 2)
        vCBS = _find_float(ibscbs_inf, "pynfse:totCIBS/pynfse:gCBS/pynfse:vCBS")
        vTotalIBSCBS_val = round(vIBSTot_val + vCBS, 2)
        vTotNF_xml = _find_float_opt(ibscbs_inf, "pynfse:totCIBS/pynfse:vTotNF")

        # ---- Totais da NFS-e ----
        vLiq = _find_float(inf_valores, "pynfse:vLiq")
        vTotalRet_xml = _find_float_opt(inf_valores, "pynfse:vTotalRet")
        if vTotalRet_xml is not None:
            vTotalRet_val = vTotalRet_xml
        else:
            pis_cofins_ret = 0.0
            if tpRetPisCofins_raw in {"1", "3", "4"}:
                pis_cofins_ret = vPis + vCofins
            elif tpRetPisCofins_raw in {"5", "9"}:
                pis_cofins_ret = vPis
            elif tpRetPisCofins_raw in {"6", "7"}:
                pis_cofins_ret = vCofins
            vTotalRet_val = round(
                vRetIRRF + vRetCP + vRetCSLL + pis_cofins_ret + (vISSQN if is_retido else 0.0),
                2,
            )

        if vTotNF_xml is not None and vTotNF_xml > 0:
            vTotNF_txt = format_currency(vTotNF_xml)
        elif has_ibscbs and (vLiq > 0 or vTotalIBSCBS_val > 0):
            vTotNF_txt = format_currency(round(vLiq + vTotalIBSCBS_val, 2))
        else:
            vTotNF_txt = "-"

        # ---- Lei 12.741/2012 (vTotTrib e pTotTrib) ----
        vTotTribFed = _find_float(valores, "pynfse:trib/pynfse:totTrib/pynfse:vTotTrib/pynfse:vTotTribFed")
        vTotTribEst = _find_float(valores, "pynfse:trib/pynfse:totTrib/pynfse:vTotTrib/pynfse:vTotTribEst")
        vTotTribMun = _find_float(valores, "pynfse:trib/pynfse:totTrib/pynfse:vTotTrib/pynfse:vTotTribMun")
        pTotTribFed = _find_float(valores, "pynfse:trib/pynfse:totTrib/pynfse:pTotTrib/pynfse:pTotTribFed")
        pTotTribEst = _find_float(valores, "pynfse:trib/pynfse:totTrib/pynfse:pTotTrib/pynfse:pTotTribEst")
        pTotTribMun = _find_float(valores, "pynfse:trib/pynfse:totTrib/pynfse:pTotTrib/pynfse:pTotTribMun")

        linha_totais_tributos = self._montar_linha_totais_tributos(
            vTotTribFed, vTotTribEst, vTotTribMun, pTotTribFed, pTotTribEst, pTotTribMun
        )
        texto_compl_base = self._montar_texto_complementar(dps)
        texto_compl_completo = _truncar_compl_preservando_totais(texto_compl_base, linha_totais_tributos)

        self.dados = {
            "versao_txt": versao_txt,
            "chave": chave or "-",
            "nNFSe": nNFSe,
            "dCompet": format_date(dCompet_raw),
            "dhProc": format_date(dhProc),
            "nDPS": nDPS,
            "serie": serie,
            "dhEmi": format_date(dhEmi),
            "tpAmb": tpAmb,
            "is_homologacao": tpAmb == "2",
            "cStat_raw": cStat_raw,
            "situacao": CSTAT_NFSE_MAP.get(cStat_raw, cStat_raw or "-"),
            "tpEmit": TIPO_EMITENTE_MAP.get(tpEmit_raw, "-"),
            "finNFSe": FINALIDADE_NFSE_MAP.get(finNFSe_raw, "-"),
            "cnpj_prest": format_cnpj_cpf(doc_prest) if doc_prest != "-" else "-",
            "im_prest": im_prest,
            "fone_prest": format_phone(fone_prest),
            "nome_prest": nome_prest,
            "email_prest": email_prest,
            "end_prest_lgr": _montar_endereco(lgr_p, nro_p, cpl_p, bair_p),
            "end_prest_mun": _combinar_com_barra(mun_p_nome.upper() if mun_p_nome else "", uf_p),
            "end_prest_cep": _combinar_com_barra(mun_p_cod, format_cep(cep_p) if cep_p != "-" else "-"),
            "opSimpNac": OPCAO_SIMPLES_NACIONAL_MAP.get(opSimpNac_raw, "-"),
            "regApTribSN": REGIME_APURACAO_SN_MAP.get(regApTribSN_raw, "-"),
            "regEspTrib": REGIME_ESPECIAL_TRIBUTACAO_MAP.get(regEspTrib_raw, "Nenhum"),
            "mun_prest_nome": mun_p_nome or "-",
            "uf_prest": uf_p or "-",
            "cnpj_toma": format_cnpj_cpf(doc_toma_raw) if doc_toma_raw != "-" else "-",
            "im_toma": im_toma,
            "fone_toma": format_phone(fone_toma),
            "nome_toma": nome_toma,
            "email_toma": email_toma,
            "end_toma_lgr": end_toma_lgr,
            "end_toma_mun": _combinar_com_barra(mun_t_nome, uf_t),
            "end_toma_cep": _combinar_com_barra(mun_t_cod, format_cep(cep_t) if cep_t != "-" else "-"),
            "cnpj_dest": "-" if dest_eh_tomador else (format_cnpj_cpf(doc_dest_raw) if doc_dest_raw != "-" else "-"),
            "dest_eh_tomador": dest_eh_tomador,
            "nome_dest": nome_dest,
            "fone_dest": format_phone(fone_dest),
            "email_dest": email_dest,
            "end_dest_lgr": end_dest_lgr,
            "end_dest_mun": _combinar_com_barra(mun_d_nome, uf_d),
            "end_dest_cep": _combinar_com_barra(mun_d_cod, format_cep(cep_d) if cep_d != "-" else "-"),
            "cnpj_interm": format_cnpj_cpf(doc_interm_raw) if doc_interm_raw != "-" else "-",
            "im_interm": im_interm,
            "nome_interm": nome_interm,
            "fone_interm": format_phone(fone_interm),
            "email_interm": email_interm,
            "end_interm_lgr": end_interm_lgr,
            "end_interm_mun": _combinar_com_barra(mun_i_nome, uf_i),
            "end_interm_cep": _combinar_com_barra(mun_i_cod, format_cep(cep_i) if cep_i != "-" else "-"),
            "cTribNac": ctrib_com_desc,
            "cNBS": _formatar_nbs(cNBS_raw),
            "xDescServ": _truncar_com_reticencias(xDescServ_raw, MAX_DESC_SERV_CHARS),
            "loc_prest_formatado": loc_prest_formatado,
            "pais_prestacao": pais_prest,
            "vServ": format_currency(vServ),
            "vDescIncond": _formatar_moeda_ou_traco(vDescIncond),
            "vDescCond": _formatar_moeda_ou_traco(vDescCond),
            "tem_issqn": tem_issqn,
            "tribISSQN": TRIBUTACAO_ISSQN_MAP.get(tribISSQN_raw, "-"),
            "loc_incid_issqn": loc_incid_issqn,
            "tpImunidade": TIPO_IMUNIDADE_MAP.get(tpImunidade_raw, "-"),
            "suspensao_exig": SUSPENSAO_EXIGIBILIDADE_MAP.get(tpSusp_raw, "Não"),
            "nProcessoSusp": nProcSusp,
            "beneficio_mun": TIPO_BENEFICIO_MUNICIPAL_MAP.get(tpBM_raw, "-"),
            "calculo_bm": _formatar_moeda_ou_traco(vCalcBM),
            "total_deducoes": _formatar_moeda_ou_traco(vDR),
            "vBC": _formatar_moeda_ou_traco(vBC),
            "pAliqAplic": _formatar_percentual_ou_traco(pAliqAplic_opt),
            "retencao_issqn": TIPO_RETENCAO_ISSQN_MAP.get(tpRetISSQN_raw, "Não Retido"),
            "vISSQN": _formatar_moeda_ou_traco(vISSQN),
            "is_retido": is_retido,
            "vRetIRRF": _formatar_moeda_ou_traco(vRetIRRF),
            "vRetCP": _formatar_moeda_ou_traco(vRetCP),
            "vRetCSLL": contrib_soc_ret_txt,
            "vPis": pis_debito_txt,
            "vCofins": cofins_debito_txt,
            "desc_contrib_ret": desc_contrib_ret,
            "exibir_pis_cofins": exibir_pis_cofins,
            "vPisCofinsTotal": _formatar_moeda_ou_traco(vPis + vCofins),
            "has_ibscbs": has_ibscbs,
            "ibscbs_cst_cclasstrib": _combinar_com_barra(cst_ibscbs, cclasstrib_ibscbs),
            "ibscbs_indop_loc": _combinar_com_barra(cindop_ibscbs, c_loc_ibscbs, loc_ibscbs_nome, loc_ibscbs_uf),
            "ibscbs_exclusoes_bc": _formatar_moeda_ou_traco(v_exclusoes_bc),
            "ibscbs_vbc": _formatar_moeda_ou_traco(v_bc_ibscbs),
            "ibscbs_red_aliq": _combinar_com_barra(
                _formatar_percentual_ou_traco(p_red_uf),
                _formatar_percentual_ou_traco(p_red_mun),
                _formatar_percentual_ou_traco(p_red_cbs),
            ),
            "ibscbs_aliq_ibs": _combinar_com_barra(
                _formatar_percentual_ou_traco(p_ibs_uf),
                _formatar_percentual_ou_traco(p_ibs_mun),
            ),
            "ibscbs_aliq_efet_mun": _formatar_percentual_ou_traco(p_aliq_efet_mun),
            "ibscbs_aliq_efet_uf": _formatar_percentual_ou_traco(p_aliq_efet_uf),
            "ibscbs_aliq_cbs": _formatar_percentual_ou_traco(p_cbs),
            "ibscbs_aliq_efet_cbs": _formatar_percentual_ou_traco(p_aliq_efet_cbs),
            "vIBSMun": _formatar_moeda_ou_traco(vIBSMun),
            "vIBSUF": _formatar_moeda_ou_traco(vIBSUF),
            "vIBSTot": _formatar_moeda_ou_traco(vIBSTot_val),
            "vCBS": _formatar_moeda_ou_traco(vCBS),
            "vTotalIBSCBS": _formatar_moeda_ou_traco(vTotalIBSCBS_val),
            "vLiq": format_currency(vLiq),
            "vTotalRet": _formatar_moeda_ou_traco(vTotalRet_val),
            "vTotNF": vTotNF_txt,
            "vTotTribFed": (
                format_currency(vTotTribFed)
                if vTotTribFed > 0
                else (format_percent(pTotTribFed) if pTotTribFed > 0 else "-")
            ),
            "vTotTribEst": (
                format_currency(vTotTribEst)
                if vTotTribEst > 0
                else (format_percent(pTotTribEst) if pTotTribEst > 0 else "-")
            ),
            "vTotTribMun": (
                format_currency(vTotTribMun)
                if vTotTribMun > 0
                else (format_percent(pTotTribMun) if pTotTribMun > 0 else "-")
            ),
            "linha_totais_tributos": linha_totais_tributos,
            "xInfComp": texto_compl_completo,
        }

    def _desenhar_qr_code(self, x: float, y: float, size: float) -> None:
        qr_url = f"https://www.nfse.gov.br/ConsultaPublica/?tpc=1&chave={self.dados['chave']}"
        qr = qrcode.QRCode(box_size=2, border=1)
        qr.add_data(qr_url)
        qr.make(fit=True)
        img_qr = qr.make_image(fill_color="black", back_color="white")
        buf = io.BytesIO()
        img_qr.save(buf, format="PNG")
        buf.seek(0)
        self.pdf.image(buf, x=x, y=y, w=size, h=size)

    def _desenhar_canhoto(self, y_canhoto: float) -> None:
        self.pdf.set_line_width(0.18)
        self.pdf.set_draw_color(120, 120, 120)
        # Linha pontilhada de destaque
        x = 3.0
        while x < 207.0:
            self.pdf.line(x, y_canhoto, min(x + 1.5, 207.0), y_canhoto)
            x += 3.0
        self.pdf.set_draw_color(0, 0, 0)
        y_box = y_canhoto + 1.2
        h_box = 9.2
        self.pdf.draw_field(
            f"RECEBEMOS DE {self.dados['nome_prest']} OS SERVIÇOS CONSTANTES NA NFS-E INDICADA AO LADO",
            "DATA DE RECEBIMENTO: ____/____/________     IDENTIFICAÇÃO E ASSINATURA DO RECEBEDOR: ___________________________",
            3,
            y_box,
            158.0,
            h_box,
            value_font_size=6.2,
        )
        self.pdf.draw_field(
            "NFS-E Nº / SÉRIE DPS",
            f"{self.dados['nNFSe']} / {self.dados['serie']}",
            161.0,
            y_box,
            46.0,
            h_box,
            align="C",
            value_font_size=7.0,
        )

    def _desenhar_grid_danfse(self):
        limite_inferior = 281.5 if self.canhoto else 291.5

        self.pdf.set_line_width(0.35)
        self.pdf.rect(3, 3, 204, limite_inferior - 3.0, style="D")
        self.pdf.set_line_width(0.18)

        # ---- Cabeçalho ----
        self.pdf.rect(3, 3, 40, 11.6)
        logo_path = None
        for name in (
            "logo-nfs-e-horizontal.png",
            "logo-pynfse.png",
            "NFS-e.png",
            "logo-nfs-e-vertical.png",
            "logo_nfse.png",
        ):
            p = Path(__file__).parent / "assets" / name
            if p.exists():
                logo_path = p
                break

        if logo_path:
            is_vertical = "vertical" in logo_path.name or "logo_nfse" in logo_path.name
            if is_vertical:
                self.pdf.image(str(logo_path), x=17, y=4.3, w=12, h=9)
            elif "NFS-e.png" in logo_path.name:
                self.pdf.image(str(logo_path), x=14, y=4.0, w=18, h=9.6)
            else:
                self.pdf.image(str(logo_path), x=5, y=5.15, w=36, h=7.3)

        self.pdf.rect(43, 3, 101.9, 11.6)
        self.pdf.set_font("Helvetica", "B", 10)
        self.pdf.set_xy(43, 3.8)
        self.pdf.cell(101.9, 3.8, self.dados["versao_txt"], border=0, align="C")
        self.pdf.set_font("Helvetica", "B", 7.8)
        self.pdf.set_xy(43, 7.7)
        self.pdf.cell(101.9, 3.0, "Documento Auxiliar da NFS-e", border=0, align="C")
        if self.dados.get("is_homologacao"):
            self.pdf.set_text_color(190, 20, 20)
            self.pdf.set_font("Helvetica", "B", 6.5)
            self.pdf.set_xy(43, 10.9)
            self.pdf.cell(101.9, 2.8, "AMBIENTE DE HOMOLOGAÇÃO - NFS-e SEM VALIDADE JURÍDICA", border=0, align="C")
            self.pdf.set_text_color(0, 0, 0)

        mun_nome = self.dados["mun_prest_nome"].upper()
        uf_nome = self.dados.get("uf_prest", "-")
        self.pdf.rect(144.9, 3, 62.1, 11.6)
        logo_pref_path = _obter_logo_prefeitura_local(mun_nome)
        if logo_pref_path:
            self.pdf.image(str(logo_pref_path), x=145.9, y=3.8, w=10.0, h=10.0)
            text_x, text_w = 156.9, 49.1
        else:
            text_x, text_w = 145.9, 60.1

        self.pdf.set_font("Helvetica", "B", 7.5)
        self.pdf.set_xy(text_x, 4.0)
        titulo_mun = f"Município de {mun_nome}" if mun_nome != "-" else "Sistema Nacional NFS-e"
        if uf_nome and uf_nome != "-" and mun_nome != "-":
            titulo_mun = f"{titulo_mun} / {uf_nome}"
        self.pdf.cell(text_w, 3.6, titulo_mun, border=0, align="C")
        self.pdf.set_font("Helvetica", "", 6.2)
        self.pdf.set_xy(text_x, 8.2)
        self.pdf.cell(text_w, 3.0, f"Situação: {self.dados['situacao']}", border=0, align="C")

        # ---- Acesso & QR Code ----
        self.pdf.draw_field("CHAVE DE ACESSO DA NFS-E", self.dados["chave"], 3, 14.6, 153.0, 6.8)
        self.pdf.rect(156.0, 14.6, 51.0, 20.4)
        self._desenhar_qr_code(x=174.25, y=15.0, size=14.0)
        self.pdf.set_font("Helvetica", "", 4.8)
        self.pdf.set_xy(157.0, 29.6)
        self.pdf.multi_cell(
            49.0,
            1.5,
            "Autenticidade verificável pela leitura do QR Code ou pela chave de acesso no Portal Nacional da NFS-e.",
            border=0,
            align="C",
        )

        self.pdf.draw_field("NÚMERO DA NFS-E", self.dados["nNFSe"], 3, 21.4, 38.2, 6.8)
        self.pdf.draw_field("COMPETÊNCIA DA NFS-E", self.dados["dCompet"], 41.2, 21.4, 38.2, 6.8)
        self.pdf.draw_field("DATA E HORA DA EMISSÃO", self.dados["dhProc"], 79.4, 21.4, 38.3, 6.8)
        self.pdf.draw_field("FINALIDADE", self.dados["finNFSe"], 117.7, 21.4, 38.3, 6.8)

        self.pdf.draw_field("NÚMERO DA DPS", self.dados["nDPS"], 3, 28.2, 38.2, 6.8)
        self.pdf.draw_field("SÉRIE DA DPS", self.dados["serie"], 41.2, 28.2, 38.2, 6.8)
        self.pdf.draw_field("DATA E HORA EMISSÃO DPS", self.dados["dhEmi"], 79.4, 28.2, 38.3, 6.8)
        self.pdf.draw_field("TIPO DE EMITENTE", self.dados["tpEmit"], 117.7, 28.2, 38.3, 6.8)

        # ---- Emitente / Prestador ----
        y = 35.0
        self.pdf.draw_field("EMITENTE / PRESTADOR DO SERVIÇO", "", 3, y, 50.9, 6.0, fill=True)
        self.pdf.draw_field("CNPJ / CPF / NIF", self.dados["cnpj_prest"], 53.9, y, 50.9, 6.0)
        self.pdf.draw_field("INSCRIÇÃO MUNICIPAL", self.dados["im_prest"], 104.8, y, 50.9, 6.0)
        self.pdf.draw_field("TELEFONE", self.dados["fone_prest"], 155.7, y, 51.3, 6.0)
        y += 6.0

        self.pdf.draw_field("NOME / NOME EMPRESARIAL", self.dados["nome_prest"], 3, y, 152.7, 6.0)
        self.pdf.draw_field("E-MAIL", self.dados["email_prest"], 155.7, y, 51.3, 6.0)
        y += 6.0

        self.pdf.draw_field("ENDEREÇO", self.dados["end_prest_lgr"], 3, y, 101.8, 6.0)
        self.pdf.draw_field("MUNICÍPIO / UF", self.dados["end_prest_mun"], 104.8, y, 50.9, 6.0)
        self.pdf.draw_field("CÓDIGO IBGE / CEP", self.dados["end_prest_cep"], 155.7, y, 51.3, 6.0)
        y += 6.0

        self.pdf.draw_field("SIMPLES NACIONAL NA COMPETÊNCIA", self.dados["opSimpNac"], 3, y, 101.8, 6.0)
        self.pdf.draw_field("REGIME DE APURAÇÃO SN", self.dados["regApTribSN"], 104.8, y, 102.2, 6.0)
        y += 6.0

        # ---- Tomador ----
        if self.dados["cnpj_toma"] == "-":
            self.pdf.draw_field(
                "TOMADOR DO SERVIÇO",
                "TOMADOR/ADQUIRENTE DA OPERAÇÃO NÃO IDENTIFICADO NA NFS-e",
                3,
                y,
                204.0,
                6.0,
                fill=True,
            )
            y += 6.0
        else:
            self.pdf.draw_field("TOMADOR / ADQUIRENTE", "", 3, y, 50.9, 6.0, fill=True)
            self.pdf.draw_field("CNPJ / CPF / NIF", self.dados["cnpj_toma"], 53.9, y, 50.9, 6.0)
            self.pdf.draw_field("INSCRIÇÃO MUNICIPAL", self.dados["im_toma"], 104.8, y, 50.9, 6.0)
            self.pdf.draw_field("TELEFONE", self.dados["fone_toma"], 155.7, y, 51.3, 6.0)
            y += 6.0
            self.pdf.draw_field("NOME / NOME EMPRESARIAL", self.dados["nome_toma"], 3, y, 152.7, 6.0)
            self.pdf.draw_field("E-MAIL", self.dados["email_toma"], 155.7, y, 51.3, 6.0)
            y += 6.0
            self.pdf.draw_field("ENDEREÇO", self.dados["end_toma_lgr"], 3, y, 101.8, 6.0)
            self.pdf.draw_field("MUNICÍPIO / UF", self.dados["end_toma_mun"], 104.8, y, 50.9, 6.0)
            self.pdf.draw_field("CÓDIGO IBGE / CEP", self.dados["end_toma_cep"], 155.7, y, 51.3, 6.0)
            y += 6.0

        # ---- Destinatário ----
        if self.dados["cnpj_dest"] == "-":
            msg_dest = (
                "O DESTINATÁRIO É O PRÓPRIO TOMADOR/ADQUIRENTE DA OPERAÇÃO"
                if (self.dados.get("dest_eh_tomador") or self.dados["cnpj_toma"] != "-")
                else "DESTINATÁRIO DA OPERAÇÃO NÃO IDENTIFICADO NA NFS-e"
            )
            self.pdf.draw_field("DESTINATÁRIO DA OPERAÇÃO", msg_dest, 3, y, 204.0, 6.0, fill=True)
            y += 6.0
        else:
            self.pdf.draw_field("DESTINATÁRIO DA OPERAÇÃO", "", 3, y, 50.9, 6.0, fill=True)
            self.pdf.draw_field("CNPJ / CPF / NIF", self.dados["cnpj_dest"], 53.9, y, 50.9, 6.0)
            self.pdf.draw_field("INSCRIÇÃO MUNICIPAL", "-", 104.8, y, 50.9, 6.0)
            self.pdf.draw_field("TELEFONE", self.dados["fone_dest"], 155.7, y, 51.3, 6.0)
            y += 6.0
            self.pdf.draw_field("NOME / NOME EMPRESARIAL", self.dados["nome_dest"], 3, y, 152.7, 6.0)
            self.pdf.draw_field("E-MAIL", self.dados["email_dest"], 155.7, y, 51.3, 6.0)
            y += 6.0
            self.pdf.draw_field("ENDEREÇO", self.dados["end_dest_lgr"], 3, y, 101.8, 6.0)
            self.pdf.draw_field("MUNICÍPIO / UF", self.dados["end_dest_mun"], 104.8, y, 50.9, 6.0)
            self.pdf.draw_field("CÓDIGO IBGE / CEP", self.dados["end_dest_cep"], 155.7, y, 51.3, 6.0)
            y += 6.0

        # ---- Intermediário ----
        if self.dados["cnpj_interm"] == "-":
            self.pdf.draw_field(
                "INTERMEDIÁRIO DA OPERAÇÃO",
                "INTERMEDIÁRIO DA OPERAÇÃO NÃO IDENTIFICADO NA NFS-e",
                3,
                y,
                204.0,
                6.0,
                fill=True,
            )
            y += 6.0
        else:
            self.pdf.draw_field("INTERMEDIÁRIO DA OPERAÇÃO", "", 3, y, 50.9, 6.0, fill=True)
            self.pdf.draw_field("CNPJ / CPF / NIF", self.dados["cnpj_interm"], 53.9, y, 50.9, 6.0)
            self.pdf.draw_field("INSCRIÇÃO MUNICIPAL", self.dados["im_interm"], 104.8, y, 50.9, 6.0)
            self.pdf.draw_field("TELEFONE", self.dados["fone_interm"], 155.7, y, 51.3, 6.0)
            y += 6.0
            self.pdf.draw_field("NOME / NOME EMPRESARIAL", self.dados["nome_interm"], 3, y, 152.7, 6.0)
            self.pdf.draw_field("E-MAIL", self.dados["email_interm"], 155.7, y, 51.3, 6.0)
            y += 6.0
            self.pdf.draw_field("ENDEREÇO", self.dados["end_interm_lgr"], 3, y, 101.8, 6.0)
            self.pdf.draw_field("MUNICÍPIO / UF", self.dados["end_interm_mun"], 104.8, y, 50.9, 6.0)
            self.pdf.draw_field("CÓDIGO IBGE / CEP", self.dados["end_interm_cep"], 155.7, y, 51.3, 6.0)
            y += 6.0

        # ---- Cálculo dinâmico das alturas fixas abaixo da Descrição do Serviço ----
        has_ibscbs = bool(self.dados.get("has_ibscbs"))
        h_iss = 24.0 if self.dados.get("tem_issqn") else 6.0
        h_fed = 12.0 if self.dados.get("exibir_pis_cofins") else 6.0
        h_ibs = 24.0 if has_ibscbs else 0.0
        h_tot = 12.6
        h_trib_aprox = 6.0
        h_inf_header = 3.8
        altura_blocos_fixos = h_iss + h_fed + h_ibs + h_tot + h_trib_aprox + h_inf_header

        # ---- Serviço Prestado ----
        self.pdf.draw_field("CÓDIGO TRIB. NACIONAL / MUNICIPAL", self.dados["cTribNac"], 3, y, 82.0, 6.0)
        self.pdf.draw_field("CÓDIGO NBS", self.dados["cNBS"], 85.0, y, 36.0, 6.0)
        self.pdf.draw_field("LOCAL DA PRESTAÇÃO / UF / PAÍS", self.dados["loc_prest_formatado"], 121.0, y, 86.0, 6.0)
        y += 6.0

        espaco_dinamico = max(24.0, limite_inferior - y - altura_blocos_fixos)
        h_desc = max(14.0, round(espaco_dinamico * 0.52, 1))
        h_inf = max(10.0, round(espaco_dinamico - h_desc, 1))

        self.pdf.draw_multiline_field("DESCRIÇÃO DO SERVIÇO", self.dados["xDescServ"], 3, y, 204.0, h_desc)
        y += h_desc

        # ---- Tributação Municipal (ISSQN) ----
        if not self.dados.get("tem_issqn"):
            self.pdf.draw_field(
                "TRIBUTAÇÃO MUNICIPAL (ISSQN)",
                "TRIBUTAÇÃO MUNICIPAL (ISSQN) - OPERAÇÃO NÃO SUJEITA AO ISSQN",
                3,
                y,
                204.0,
                6.0,
                fill=True,
            )
            y += 6.0
        else:
            self.pdf.draw_field("TRIBUTAÇÃO DO ISSQN", self.dados["tribISSQN"], 3, y, 50.9, 6.0)
            self.pdf.draw_field("MUNICÍPIO / UF / PAÍS DE INCIDÊNCIA", self.dados["loc_incid_issqn"], 53.9, y, 101.8, 6.0)
            self.pdf.draw_field("REGIME ESPECIAL DE TRIBUTAÇÃO", self.dados["regEspTrib"], 155.7, y, 51.3, 6.0)
            y += 6.0

            self.pdf.draw_field("TIPO DE IMUNIDADE", self.dados["tpImunidade"], 3, y, 50.9, 6.0)
            self.pdf.draw_field("SUSPENSÃO DA EXIGIBILIDADE", self.dados["suspensao_exig"], 53.9, y, 50.9, 6.0)
            self.pdf.draw_field("NÚMERO PROCESSO SUSPENSÃO", self.dados["nProcessoSusp"], 104.8, y, 50.9, 6.0)
            self.pdf.draw_field("BENEFÍCIO MUNICIPAL", self.dados["beneficio_mun"], 155.7, y, 51.3, 6.0)
            y += 6.0

            self.pdf.draw_field("VALOR DO SERVIÇO", self.dados["vServ"], 3, y, 50.9, 6.0)
            self.pdf.draw_field("DESCONTO INCONDICIONADO", self.dados["vDescIncond"], 53.9, y, 50.9, 6.0)
            self.pdf.draw_field("TOTAL DEDUÇÕES / REDUÇÕES", self.dados["total_deducoes"], 104.8, y, 50.9, 6.0)
            self.pdf.draw_field("CÁLCULO DO BM", self.dados["calculo_bm"], 155.7, y, 51.3, 6.0)
            y += 6.0

            self.pdf.draw_field("BASE DE CÁLCULO ISSQN", self.dados["vBC"], 3, y, 50.9, 6.0)
            self.pdf.draw_field("ALÍQUOTA APLICADA", self.dados["pAliqAplic"], 53.9, y, 50.9, 6.0)
            self.pdf.draw_field("RETENÇÃO DO ISSQN", self.dados["retencao_issqn"], 104.8, y, 50.9, 6.0)
            self.pdf.draw_field("ISSQN APURADO", self.dados["vISSQN"], 155.7, y, 51.3, 6.0)
            y += 6.0

        # ---- Tributação Federal ----
        self.pdf.draw_field("IRRF", self.dados["vRetIRRF"], 3, y, 50.9, 6.0)
        self.pdf.draw_field("CONTRIB. PREVIDENCIÁRIA RETIDA", self.dados["vRetCP"], 53.9, y, 50.9, 6.0)
        self.pdf.draw_field("CONTRIB. SOCIAIS RETIDAS", self.dados["vRetCSLL"], 104.8, y, 50.9, 6.0)
        self.pdf.draw_field("DESC. CONTRIB. SOCIAIS RETIDAS", self.dados["desc_contrib_ret"], 155.7, y, 51.3, 6.0)
        y += 6.0

        if self.dados.get("exibir_pis_cofins"):
            self.pdf.draw_field("PIS - DÉBITO APURAÇÃO PRÓPRIA", self.dados["vPis"], 3, y, 101.8, 6.0)
            self.pdf.draw_field("COFINS - DÉBITO APURAÇÃO PRÓPRIA", self.dados["vCofins"], 104.8, y, 102.2, 6.0)
            y += 6.0

        # ---- Tributação IBS / CBS (14 campos NT 008 v1.02) ----
        if has_ibscbs:
            self.pdf.draw_field("CST / CCLASSTRIB", self.dados["ibscbs_cst_cclasstrib"], 3, y, 50.9, 6.0)
            self.pdf.draw_field(
                "IND. OP. / CÓD. IBGE / LOCALIDADE / UF",
                self.dados["ibscbs_indop_loc"],
                53.9,
                y,
                153.1,
                6.0,
            )
            y += 6.0

            self.pdf.draw_field("EXCLUSÕES / REDUÇÕES BC", self.dados["ibscbs_exclusoes_bc"], 3, y, 50.9, 6.0)
            self.pdf.draw_field("BASE DE CÁLCULO IBS/CBS", self.dados["ibscbs_vbc"], 53.9, y, 50.9, 6.0)
            self.pdf.draw_field(
                "RED. ALÍQ. (UF / MUN / CBS)",
                self.dados["ibscbs_red_aliq"],
                104.8,
                y,
                50.9,
                6.0,
            )
            self.pdf.draw_field("ALÍQUOTA IBS (UF / MUN)", self.dados["ibscbs_aliq_ibs"], 155.7, y, 51.3, 6.0)
            y += 6.0

            self.pdf.draw_field("ALÍQ. EFETIVA IBS MUN.", self.dados["ibscbs_aliq_efet_mun"], 3, y, 40.8, 6.0)
            self.pdf.draw_field("IBS MUNICIPAL", self.dados["vIBSMun"], 43.8, y, 40.8, 6.0)
            self.pdf.draw_field("ALÍQ. EFETIVA IBS UF", self.dados["ibscbs_aliq_efet_uf"], 84.6, y, 40.8, 6.0)
            self.pdf.draw_field("IBS ESTADUAL", self.dados["vIBSUF"], 125.4, y, 40.8, 6.0)
            self.pdf.draw_field("VALOR TOTAL IBS", self.dados["vIBSTot"], 166.2, y, 40.8, 6.0)
            y += 6.0

            self.pdf.draw_field("ALÍQUOTA CBS", self.dados["ibscbs_aliq_cbs"], 3, y, 68.0, 6.0)
            self.pdf.draw_field("ALÍQUOTA EFETIVA CBS", self.dados["ibscbs_aliq_efet_cbs"], 71.0, y, 68.0, 6.0)
            self.pdf.draw_field("VALOR TOTAL APURADO CBS", self.dados["vCBS"], 139.0, y, 68.0, 6.0)
            y += 6.0

        # ---- Totais da NFS-e ----
        if has_ibscbs:
            self.pdf.draw_field("VALOR DA OPERAÇÃO / SERVIÇO", self.dados["vServ"], 3, y, 50.9, 6.3)
            self.pdf.draw_field("DESCONTO INCONDICIONADO", self.dados["vDescIncond"], 53.9, y, 50.9, 6.3)
            self.pdf.draw_field("DESCONTO CONDICIONADO", self.dados["vDescCond"], 104.8, y, 50.9, 6.3)
            self.pdf.draw_field("TOTAL RETENÇÕES (ISSQN/FEDERAIS)", self.dados["vTotalRet"], 155.7, y, 51.3, 6.3)
            y += 6.3

            self.pdf.draw_field("VALOR LÍQUIDO DA NFS-E", self.dados["vLiq"], 3, y, 50.9, 6.3)
            self.pdf.draw_field("TOTAL DO IBS / CBS", self.dados["vTotalIBSCBS"], 53.9, y, 50.9, 6.3)
            self.pdf.draw_field(
                "VALOR LÍQUIDO NFS-E + IBS/CBS",
                self.dados["vTotNF"],
                104.8,
                y,
                102.2,
                6.3,
                fill=True,
            )
            y += 6.3
        else:
            self.pdf.draw_field("VALOR DO SERVIÇO", self.dados["vServ"], 3, y, 50.9, 6.3)
            self.pdf.draw_field("DESCONTO CONDICIONADO", self.dados["vDescCond"], 53.9, y, 50.9, 6.3)
            self.pdf.draw_field("DESCONTO INCONDICIONADO", self.dados["vDescIncond"], 104.8, y, 50.9, 6.3)
            v_issqn_retido = self.dados["vISSQN"] if self.dados.get("is_retido") else "-"
            self.pdf.draw_field("ISSQN RETIDO", v_issqn_retido, 155.7, y, 51.3, 6.3)
            y += 6.3

            self.pdf.draw_field("TOTAL DAS RETENÇÕES", self.dados["vTotalRet"], 3, y, 50.9, 6.3)
            self.pdf.draw_field(
                "PIS/COFINS - DÉBITO APUR. PRÓPRIA",
                self.dados["vPisCofinsTotal"] if self.dados.get("exibir_pis_cofins") else "-",
                53.9,
                y,
                50.9,
                6.3,
            )
            self.pdf.draw_field("VALOR LÍQUIDO DA NFS-E", self.dados["vLiq"], 104.8, y, 102.2, 6.3, fill=True)
            y += 6.3

        # ---- Tributos Aproximados (Lei 12.741/2012) ----
        self.pdf.draw_field(
            "TRIBUTOS APROX. FEDERAIS (LEI 12.741/12)",
            self.dados["vTotTribFed"],
            3,
            y,
            68.0,
            6.0,
        )
        self.pdf.draw_field(
            "TRIBUTOS APROX. ESTADUAIS (LEI 12.741/12)",
            self.dados["vTotTribEst"],
            71.0,
            y,
            68.0,
            6.0,
        )
        self.pdf.draw_field(
            "TRIBUTOS APROX. MUNICIPAIS (LEI 12.741/12)",
            self.dados["vTotTribMun"],
            139.0,
            y,
            68.0,
            6.0,
        )
        y += 6.0

        # ---- Informações Complementares ----
        self.pdf.draw_field("INFORMAÇÕES COMPLEMENTARES", "", 3, y, 204.0, h_inf_header, fill=True)
        y += h_inf_header
        h_inf_restante = max(8.0, limite_inferior - y)
        self.pdf.draw_multiline_field(
            "",
            self.dados["xInfComp"],
            3,
            y,
            204.0,
            min(h_inf, h_inf_restante) if h_inf_restante < h_inf else h_inf_restante,
            font_size=6.5,
            line_h=2.5,
        )

        # ---- Canhoto opcional ----
        if self.canhoto:
            self._desenhar_canhoto(y_canhoto=282.5)

    def gerar_pdf(self, caminho_salvamento: str) -> str:
        self._desenhar_grid_danfse()
        self.pdf.watermark(self.status)
        self.pdf.output(caminho_salvamento)
        return caminho_salvamento


if __name__ == "__main__":
    import sys

    if len(sys.argv) > 1:
        xml = sys.argv[1]
        pdf = sys.argv[2] if len(sys.argv) > 2 else "danfse.pdf"
        gen = DanfseGenerator(xml)
        gen.gerar_pdf(pdf)
        print(f"DANFSe gerada com sucesso em: {pdf}")

"""Testes unitários para o EmissorPortalNfse (emissão completa via Portal Nacional com usuário e senha)."""

from __future__ import annotations

from typing import Any, Dict, List
from unittest.mock import MagicMock, patch

import pytest

from pynfse.cliente_nfse import ClienteNfseNacional
from pynfse.portal_emitter import (
    DadosEmissaoPortal,
    EmissorPortalNfse,
    ErroPortalEmissaoError,
    _extrair_campos_formulario,
    _extrair_chave_acesso,
    _formatar_cep,
    _formatar_ctribnac,
    _formatar_valor_portal,
)


def _mock_response(
    status_code: int = 200,
    text: str = "",
    headers: Dict[str, str] | None = None,
    url: str = "https://www.nfse.gov.br/EmissorNacional/DPS/Pessoas",
    json_data: Any = None,
) -> MagicMock:
    resp = MagicMock()
    resp.status_code = status_code
    resp.text = text
    resp.content = text.encode("utf-8")
    resp.headers = headers or {}
    resp.url = url
    resp.json.return_value = json_data
    resp.raise_for_status.return_value = None
    return resp


HTML_PESSOAS = """
<html><body>
<form action="/EmissorNacional/DPS/Pessoas" method="post">
  <input type="hidden" name="__RequestVerificationToken" value="tok_pessoas" />
  <input type="hidden" name="NotaDoMei" value="False" />
  <input type="hidden" name="Prestador.LocalDomicilio" value="0" />
  <input type="text" name="DataCompetencia" value="" />
  <input type="text" name="Prestador.Inscricao" value="53.890.961/0001-85" />
  <input type="text" name="Prestador.Nome" value="MEI TESTE" />
  <input type="text" name="Prestador.EnderecoNacional.CodigoMunicipio" value="3201308" />
  <input type="text" name="SimplesNacional.Opcao" value="2" />
</form>
</body></html>
"""

HTML_SERVICO = """
<html><body>
<form action="/EmissorNacional/DPS/Servico?idr=ABC123" method="post">
  <input type="hidden" name="__RequestVerificationToken" value="tok_servico" />
  <input type="hidden" name="PermiteComercioExterior" value="NAO" />
  <input type="text" name="LocalPrestacao.CodigoMunicipioPrestacao" value="" />
  <input type="text" name="ServicoPrestado.CodigoTributacaoNacional" value="" />
  <textarea name="ServicoPrestado.Descricao"></textarea>
</form>
</body></html>
"""

HTML_TRIBUTACAO = """
<html><body>
<form action="/EmissorNacional/DPS/Tributacao?idr=ABC123" method="post">
  <input type="hidden" name="__RequestVerificationToken" value="tok_trib" />
  <input type="hidden" name="ISSQN.AliquotaDeveSerInformada" value="False" />
  <input type="text" name="Valores.ValorServico" value="" />
  <input type="text" name="ValorTributos.TipoValorTributos" value="3" />
</form>
</body></html>
"""

HTML_REVISAO = """
<html>
<head><title>Emissor Nacional - Revisão DPS</title></head>
<body>
<input type="hidden" id="hdfIdr" value="ABC123" />
<button id="btnProsseguir" value="DPS">Emitir NFS-e</button>
</body></html>
"""


def test_formatadores_portal() -> None:
    assert _formatar_valor_portal(2033) == "2.033,00"
    assert _formatar_valor_portal("150,50") == "150,50"
    assert _formatar_valor_portal("R$ 1.234,56") == "1.234,56"
    assert _formatar_valor_portal(None) == ""
    assert _formatar_ctribnac("010701") == "01.07.01"
    assert _formatar_ctribnac("01.07.01") == "01.07.01"
    assert _formatar_cep("29144274") == "29144-274"


def test_extrair_chave_acesso() -> None:
    chave = "32013082253890961000185000000000000224044835625706"
    html = f'<a href="/EmissorNacional/Notas/Download/NFSe/{chave}">Baixar XML</a>'
    assert _extrair_chave_acesso(html) == chave
    assert _extrair_chave_acesso("<html>sem chave</html>") is None


def test_extrair_campos_formulario() -> None:
    from bs4 import BeautifulSoup

    soup = BeautifulSoup(HTML_PESSOAS, "html.parser")
    campos = _extrair_campos_formulario(soup)
    assert campos["__RequestVerificationToken"] == "tok_pessoas"
    assert campos["Prestador.Inscricao"] == "53.890.961/0001-85"
    assert campos["SimplesNacional.Opcao"] == "2"


def test_criar_rascunho_nota_completa_nao_envia_emissao_final() -> None:
    cliente = ClienteNfseNacional(usuario="53890961000185", senha="segredo")
    cliente.esta_autenticado = MagicMock(return_value=True)
    cliente.obter_cnpj = MagicMock(return_value="53890961000185")

    gets_executados: List[str] = []
    posts_executados: List[str] = []

    def fake_enviar(metodo: str, url: str, **kwargs: Any) -> MagicMock:
        gets_executados.append(url)
        if url.endswith("/DPS/Pessoas"):
            return _mock_response(200, HTML_PESSOAS, url=url)
        if "/DPS/Servico" in url:
            return _mock_response(200, HTML_SERVICO, url=url)
        if "/DPS/Tributacao" in url:
            return _mock_response(200, HTML_TRIBUTACAO, url=url)
        if "/DPS/EmitirNFSe" in url:
            return _mock_response(200, HTML_REVISAO, url=url)
        raise AssertionError(f"GET inesperado: {url}")

    def fake_session_get(url: str, **kwargs: Any) -> MagicMock:
        # Endpoints AJAX auxiliares retornam vazio no teste
        return _mock_response(200, "{}", json_data={})

    def fake_session_post(url: str, **kwargs: Any) -> MagicMock:
        posts_executados.append(url)
        if url.endswith("/DPS/Pessoas"):
            assert kwargs["data"]["__RequestVerificationToken"] == "tok_pessoas"
            return _mock_response(302, "", headers={"Location": "/EmissorNacional/DPS/Servico?idr=ABC123"})
        if "/DPS/Servico" in url:
            assert kwargs["data"]["ServicoPrestado.CodigoTributacaoNacional"] == "01.07.01"
            return _mock_response(302, "", headers={"Location": "/EmissorNacional/DPS/Tributacao?idr=ABC123"})
        if "/DPS/Tributacao" in url:
            assert kwargs["data"]["Valores.ValorServico"] == "250,00"
            return _mock_response(302, "", headers={"Location": "/EmissorNacional/DPS/EmitirNFSe?idr=ABC123"})
        raise AssertionError(f"POST inesperado em modo rascunho: {url}")

    cliente.http.enviar_requisicao = MagicMock(side_effect=fake_enviar)
    cliente.http.sessao.get = MagicMock(side_effect=fake_session_get)
    cliente.http.sessao.post = MagicMock(side_effect=fake_session_post)

    emissor = EmissorPortalNfse(cliente)
    dados = DadosEmissaoPortal(
        data_competencia="03/12/2026",
        tomador_inscricao="07872718000117",
        tomador_nome="COMERCIAL TESTE LTDA",
        codigo_municipio_prestacao="3201308",
        codigo_tributacao_nacional="010701",
        descricao_servico="Consultoria de TI",
        valor_servico=250.0,
    )

    with patch("requests.get") as mock_get_final:
        res = emissor.criar_rascunho_nota_completa(dados)
        # Garantia crítica: nenhum GET final de emissão foi disparado
        mock_get_final.assert_not_called()

    assert res.sucesso is True
    assert res.modo == "rascunho"
    assert res.idr == "ABC123"
    assert res.chave_acesso is None
    assert res.url_revisao == "https://www.nfse.gov.br/EmissorNacional/DPS/EmitirNFSe?idr=ABC123"
    assert len(posts_executados) == 3
    assert all("EmitirNFSe" not in u for u in posts_executados)
    assert "revisao" in res.campos_detectados


def test_emitir_nota_completa_fluxo_completo_sem_download() -> None:
    chave = "32013082253890961000185000000000000224044835625706"
    cliente = ClienteNfseNacional(usuario="53890961000185", senha="segredo")
    cliente.esta_autenticado = MagicMock(return_value=True)
    cliente.obter_cnpj = MagicMock(return_value="53890961000185")

    def fake_enviar(metodo: str, url: str, **kwargs: Any) -> MagicMock:
        if url.endswith("/DPS/Pessoas"):
            return _mock_response(200, HTML_PESSOAS, url=url)
        if "/DPS/Servico" in url:
            return _mock_response(200, HTML_SERVICO, url=url)
        if "/DPS/Tributacao" in url:
            return _mock_response(200, HTML_TRIBUTACAO, url=url)
        if "/DPS/EmitirNFSe" in url:
            return _mock_response(200, HTML_REVISAO, url=url)
        raise AssertionError(f"GET inesperado (não deve baixar XML/PDF): {url}")

    def fake_session_post(url: str, **kwargs: Any) -> MagicMock:
        if url.endswith("/DPS/Pessoas"):
            return _mock_response(302, "", headers={"Location": "/EmissorNacional/DPS/Servico?idr=ABC123"})
        if "/DPS/Servico" in url:
            return _mock_response(302, "", headers={"Location": "/EmissorNacional/DPS/Tributacao?idr=ABC123"})
        if "/DPS/Tributacao" in url:
            return _mock_response(302, "", headers={"Location": "/EmissorNacional/DPS/EmitirNFSe?idr=ABC123"})
        raise AssertionError(f"POST inesperado: {url}")

    cliente.http.enviar_requisicao = MagicMock(side_effect=fake_enviar)
    cliente.http.sessao.get = MagicMock(return_value=_mock_response(200, "{}", json_data={}))
    cliente.http.sessao.post = MagicMock(side_effect=fake_session_post)

    html_sucesso = f'<html><body>Chave: {chave}</body></html>'
    emissor = EmissorPortalNfse(cliente)
    dados = DadosEmissaoPortal(
        data_competencia="03/12/2026",
        codigo_municipio_prestacao="3201308",
        codigo_tributacao_nacional="01.07.01",
        descricao_servico="Serviço de TI",
        valor_servico="100,00",
    )

    with patch(
        "requests.get",
        return_value=_mock_response(
            200,
            html_sucesso,
            url="https://www.nfse.gov.br/emissornacional/DPS/NFSe/Index?idr=ABC123",
        ),
    ) as mock_get_final:
        res = emissor.emitir_nota_completa(dados, apenas_rascunho=False)
        mock_get_final.assert_called_once()

    assert res.sucesso is True
    assert res.modo == "emitida"
    assert res.chave_acesso == chave
    assert res.url_nota_emitida == "https://www.nfse.gov.br/emissornacional/DPS/NFSe/Index?idr=ABC123"


def test_erro_validacao_etapa_pessoas_levanta_excecao_estruturada() -> None:
    cliente = ClienteNfseNacional(usuario="53890961000185", senha="segredo")
    cliente.esta_autenticado = MagicMock(return_value=True)
    cliente.obter_cnpj = MagicMock(return_value="53890961000185")

    html_erro = """
    <html><body>
      <div class="validation-summary-errors"><ul><li>Data de competência inválida.</li></ul></div>
    </body></html>
    """
    cliente.http.enviar_requisicao = MagicMock(return_value=_mock_response(200, HTML_PESSOAS))
    cliente.http.sessao.get = MagicMock(return_value=_mock_response(200, "{}", json_data={}))
    cliente.http.sessao.post = MagicMock(return_value=_mock_response(200, html_erro))

    emissor = EmissorPortalNfse(cliente)
    with pytest.raises(ErroPortalEmissaoError) as exc_info:
        emissor.criar_rascunho_nota_completa(DadosEmissaoPortal(data_competencia="99/99/2026"))

    assert exc_info.value.etapa == "pessoas"
    assert "Data de competência inválida." in exc_info.value.erros_validacao


def test_cancelar_nfse_portal_sucesso() -> None:
    chave_50 = "32013082253890961000185000000000002326127058537260"
    chave_portal = "Nis2T3MwQ1pDcUZWSktWT3NlQ0N5YTRaeGZnaXVNUy9VdWt2NVQrRWkyWG4ybldRRnlXL0pyMGk2TXFFaG5PMUJ4Ujh4dVVEaVFVPQ2"

    html_emitidas = f"""
    <html><body><table><tbody>
      <tr data-chave="{chave_portal}" data-situacao="P107_NFSE_MEI_GERADA">
        <td>03/12/2026</td>
        <td>23</td>
        <td>R$ 1,00</td>
        <td>
          <div class="list-group menu-content">
            <a href="/EmissorNacional/Notas/Visualizar/Index/{chave_50}">Visualizar</a>
            <button class="list-group-item btnCancelar">Cancelar NFS-e</button>
          </div>
        </td>
      </tr>
    </tbody></table></body></html>
    """
    html_modal = f"""
    <form action="/EmissorNacional/Notas/Emitidas/CancelarNFSe" method="post">
      <input type="hidden" name="__RequestVerificationToken" value="tok-cancel-123" />
      <input type="hidden" name="TipoEvento" value="CANCELAMENTO" />
      <input type="hidden" name="Chave" value="{chave_portal}" />
      <input type="hidden" name="ChaveAcesso" value="{chave_50}" />
      <input type="hidden" name="ExibirDetalhes" value="False" />
      <input type="hidden" name="DataGeracao" value="03/12/2026" />
      <input type="hidden" name="NumeroDPS" value="2" />
      <input type="hidden" name="SerieDPS" value="70000" />
      <input type="hidden" name="NumeroNFSe" value="23" />
      <input type="hidden" name="ValorServico" value="1,00" />
      <input type="hidden" name="EmitidoPara" value="Não informado" />
      <input type="hidden" name="ServicoPrestado" value="Suporte técnico em informática." />
      <select name="MotivoCancelamento"><option value="1" selected>Erro na Emissão</option></select>
      <textarea name="Justificativa"></textarea>
    </form>
    """

    cliente = ClienteNfseNacional(usuario="53890961000185", senha="segredo")
    cliente.esta_autenticado = MagicMock(return_value=True)
    cliente.obter_cnpj = MagicMock(return_value="53890961000185")
    cliente.http.enviar_requisicao = MagicMock(return_value=_mock_response(200, html_emitidas))
    cliente.http.sessao.post = MagicMock(
        return_value=_mock_response(
            200,
            '{"Sucesso": true}',
            headers={"Content-Type": "application/json; charset=utf-8"},
            json_data={"Sucesso": True, "TipoEvento": 101101, "Mensagem": "", "Html": html_modal},
        )
    )

    resp_post = _mock_response(
        200,
        '{"sucesso": true, "mensagem": "Cancelamento registrado com sucesso."}',
        headers={"Content-Type": "application/json; charset=utf-8"},
        json_data={"sucesso": True, "mensagem": "Cancelamento registrado com sucesso."},
    )

    emissor = EmissorPortalNfse(cliente)
    with patch("requests.post", return_value=resp_post) as mock_post:
        res = emissor.cancelar_nfse(
            chave_acesso=chave_50,
            motivo_codigo="1",
            justificativa="Erro na emissão da nota fiscal de teste.",
        )

    assert res.sucesso is True
    assert res.chave_acesso == chave_50
    assert res.chave_portal == chave_portal
    assert res.motivo_codigo == "1"
    mock_post.assert_called_once()
    sent_data = mock_post.call_args.kwargs["data"]
    assert sent_data["__RequestVerificationToken"] == "tok-cancel-123"
    assert sent_data["TipoEvento"] == "CANCELAMENTO"
    assert sent_data["Chave"] == chave_portal
    assert sent_data["ChaveAcesso"] == chave_50
    assert sent_data["MotivoCancelamento"] == "1"
    assert sent_data["Justificativa"] == "Erro na emissão da nota fiscal de teste."


def test_cancelar_nfse_portal_rejeitado_e_validacoes() -> None:
    chave_50 = "32013082253890961000185000000000002326127058537260"
    cliente = ClienteNfseNacional(usuario="53890961000185", senha="segredo")
    emissor = EmissorPortalNfse(cliente)

    with pytest.raises(ValueError, match="50 caracteres"):
        emissor.cancelar_nfse("123", "1", "Justificativa longa suficiente")
    with pytest.raises(ValueError, match="motivo_codigo"):
        emissor.cancelar_nfse(chave_50, "7", "Justificativa longa suficiente")
    with pytest.raises(ValueError, match="15 caracteres"):
        emissor.cancelar_nfse(chave_50, "1", "curta")

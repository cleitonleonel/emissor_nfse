"""Script de teste para criar um RASCUNHO de NFS-e Completa no Portal Nacional (sem emitir).

Uso:
    poetry run python scripts/testar_rascunho_portal.py
    poetry run python scripts/testar_rascunho_portal.py --tomador 07872718000117 --servico 01.07.01 --valor 100.00
    poetry run python scripts/testar_rascunho_portal.py --sem-tomador --servico 01.07.01 --valor 50.00

Requer apenas `NFSE_USUARIO` e `NFSE_SENHA` no `.env` (NÃO exige certificado digital A1).
A etapa final de emissão NÃO é enviada — a DPS fica salva apenas como rascunho no portal.
"""

from __future__ import annotations

import argparse
import datetime
import json
import os
import sys
from pathlib import Path

from dotenv import load_dotenv

# Garante que a raiz do projeto esteja no sys.path mesmo executando via `python scripts/...`
ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from pynfse.cliente_nfse import ClienteNfseNacional  # noqa: E402
from pynfse.portal_emitter import (  # noqa: E402
    DadosEmissaoPortal,
    EmissorPortalNfse,
    ErroPortalEmissaoError,
)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Testa o preenchimento da Nota Completa no Portal Nacional (usuário e senha) parando no rascunho."
    )
    parser.add_argument(
        "--usuario",
        default=None,
        help="CNPJ/CPF de login no Portal Nacional (padrão: env NFSE_USUARIO).",
    )
    parser.add_argument(
        "--senha",
        default=None,
        help="Senha de login no Portal Nacional (padrão: env NFSE_SENHA).",
    )
    parser.add_argument(
        "--competencia",
        default=datetime.date.today().strftime("%d/%m/%Y"),
        help="Data de competência no formato DD/MM/AAAA (padrão: hoje).",
    )
    parser.add_argument(
        "--tomador",
        default="",
        help="CNPJ ou CPF do tomador (opcional; se vazio ou --sem-tomador, envia tomador não informado).",
    )
    parser.add_argument(
        "--sem-tomador",
        action="store_true",
        help="Cria rascunho sem identificar o tomador (LocalDomicilio=0).",
    )
    parser.add_argument(
        "--municipio",
        default="",
        help="Código IBGE de 7 dígitos do município da prestação (padrão: município do prestador).",
    )
    parser.add_argument(
        "--servico",
        default="01.07.01",
        help="Código de Tributação Nacional cTribNac (ex: 01.07.01 ou 010701).",
    )
    parser.add_argument(
        "--descricao",
        default="Prestação de serviços de suporte técnico em informática.",
        help="Descrição do serviço prestado.",
    )
    parser.add_argument(
        "--valor",
        default="100,00",
        help="Valor do serviço (ex: 100,00 ou 1500.50).",
    )
    parser.add_argument(
        "--nbs",
        default="",
        help="Código NBS opcional (ex: 115021000).",
    )
    parser.add_argument(
        "--mostrar-campos",
        action="store_true",
        help="Imprime a lista completa de campos HTML detectados em cada etapa do portal.",
    )
    return parser.parse_args()


def main() -> int:
    load_dotenv(ROOT_DIR / ".env")
    args = parse_args()

    usuario = args.usuario or os.getenv("NFSE_USUARIO")
    senha = args.senha or os.getenv("NFSE_SENHA")

    if not usuario or not senha:
        print("ERRO: Informe NFSE_USUARIO e NFSE_SENHA no .env ou via --usuario / --senha.")
        return 1

    print("=" * 72)
    print("TESTE DE RASCUNHO — PORTAL NACIONAL NFS-e (USUÁRIO E SENHA / SEM A1)")
    print("AVISO: A etapa final de emissão NÃO será enviada. Apenas RASCUNHO.")
    print("=" * 72)

    # Instancia sem certificado A1 propositalmente (cenário MEI)
    cliente = ClienteNfseNacional(
        usuario=usuario,
        senha=senha,
        caminho_pfx=None,
        senha_pfx=None,
    )

    emissor = EmissorPortalNfse(cliente, verbose=True)

    tomador_doc = "" if args.sem_tomador else (args.tomador or "").strip()
    dados = DadosEmissaoPortal(
        data_competencia=args.competencia,
        tomador_local_domicilio=1 if tomador_doc else 0,
        tomador_inscricao=tomador_doc,
        codigo_municipio_prestacao=args.municipio,
        codigo_tributacao_nacional=args.servico,
        descricao_servico=args.descricao,
        codigo_nbs=args.nbs,
        valor_servico=args.valor,
    )

    try:
        resultado = emissor.criar_rascunho_nota_completa(dados)
    except ErroPortalEmissaoError as exc:
        print("\n" + "!" * 72)
        print(f"FALHA NA ETAPA: {exc.etapa}")
        print(f"MENSAGEM: {exc}")
        if exc.idr:
            print(f"IDR DO RASCUNHO PARCIAL: {exc.idr}")
        if exc.erros_validacao:
            print("ERROS DE VALIDAÇÃO DO PORTAL:")
            for err in exc.erros_validacao:
                print(f"  - {err}")
        if exc.html_snippet:
            print("\nTRECHO DO HTML RETORNADO (primeiros 1000 chars):")
            print(exc.html_snippet[:1000])
        print("!" * 72)
        return 2
    except Exception as exc:
        print(f"\nERRO INESPERADO: {type(exc).__name__}: {exc}")
        return 3

    print("\n" + "=" * 72)
    print("RASCUNHO CRIADO COM SUCESSO! (NENHUMA NOTA FOI EMITIDA)")
    print("=" * 72)
    print(f"Modo:         {resultado.modo}")
    print(f"IDR Rascunho: {resultado.idr}")
    print(f"URL Revisão:  {resultado.url_revisao}")
    print(f"Rascunhos:    {resultado.url_rascunho}")
    print("\nResumo da Tela de Revisão:")
    print(json.dumps(resultado.resumo_revisao, ensure_ascii=False, indent=2))

    if args.mostrar_campos:
        print("\nCampos HTML detectados por etapa:")
        for etapa, campos in resultado.campos_detectados.items():
            print(f"\n--- Etapa '{etapa}' ({len(campos)} campos) ---")
            for c in campos:
                print(f"  - {c}")

    print("\nVocê já pode abrir o Portal Nacional > Rascunhos para conferir visualmente!")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

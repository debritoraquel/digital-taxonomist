"""
============================================================================
EXTRATOR DE DESENHOS DE CONIDIOS - v8 Pipeline com Classificacao Morfotipo
============================================================================

Script automatizado para Windows PowerShell / macOS / Linux.
Processa PDFs cientificos com desenhos de conidios, extrai e classifica
por morfotipo usando ontologia de hifomicetos aquaticos.

PLANEJAMENTO DE EXECUCAO:
=========================

PASSO 1 - INSTALAR PYTHON (se ainda nao tiver)
    Baixe em: https://www.python.org/downloads/
    Marque "Add Python to PATH" durante a instalacao

PASSO 2 - INSTALAR DEPENDENCIAS
    Abra o terminal (cmd, PowerShell ou bash) e execute:

        pip install PyMuPDF opencv-python numpy tqdm click

    Dentro da pasta do repositorio:
        pip install -e .

PASSO 3 - EXECUTAR

    Opcao A: Linha de comando simples
        python executar_extracao.py --input "D:\\MBA\\tcc\\REFERENCIAS\\Chaves com imagem"

    Opcao B: Com opcoes avancadas
        python executar_extracao.py \\
            --input "D:\\MBA\\tcc\\REFERENCIAS\\Chaves com imagem" \\
            --output "D:\\MBA\\tcc\\dataset_v8" \\
            --size 224 \\
            --labeled

    Opcao C: Apenas um autor
        python executar_extracao.py --input ... --filter Araujo

PASSO 4 - RESULTADO
    Estrutura de saida:
        output/
        ├── dataset/
        │   ├── stauroid/           (21 genera: Alatospora, Tetracladium, ...)
        │   ├── scolecoid/          (14 genera: Anguillospora, Lunulospora, ...)
        │   ├── appendaged/         (3 genera: Campylospora, ...)
        │   ├── helicoid/           (1 genera: Heliscella)
        │   ├── clavate/            (2 genera: Clavariopsis, ...)
        │   └── unknown/            (nao mapeado na ontologia)
        ├── labeled/                (opcional: crops com anotacoes visuais)
        ├── metadata.csv            (metadados por crop: genero, morfotipo, qualidade)
        └── extraction_report.json  (resumo: contagens por morfotipo)

    Arquivos esperados em dataset/stauroid/:
        Alatospora_pg001_img01_cond01.png (224x224, PNG 8-bit grayscale)
        Tetracladium_pg005_img02_cond03.png
        ...

    Nomenclatura: {Genero}_pg{pagina}_img{imagem}_cond{conidio}.png

AJUSTES SE NECESSARIO:
======================
    Se extrair ruido demais        -> aumente --min-area (ex: 500)
    Se perder conidios             -> diminua --min-area (ex: 50)
    Se pegar areas grandes         -> diminua --max-area (ex: 30000)
    Se qualidade baixa             -> aumente --dpi (ex: 600)
    Se muitos falsos positivos     -> use --no-watershed
    Se muitos conidios mergeados   -> desabilite --no-watershed

SAIDA ESPERADA:
===============
    Total de crops extraidos = variavel
    Distribucao por morfotipo (esperado ~80% stauroid + scolecoid)
    metadata.csv com 10 colunas de rastreabilidade
    extraction_report.json com estatisticas agregadas

============================================================================
"""

import logging
import sys
from pathlib import Path

# =========================================================================
# Verificacao de dependencias
# =========================================================================

REQUIRED = {
    "fitz": "PyMuPDF",
    "cv2": "opencv-python",
    "numpy": "numpy",
    "tqdm": "tqdm",
    "click": "click",
}

missing = []
for module, package in REQUIRED.items():
    try:
        __import__(module)
    except ImportError:
        missing.append(package)

if missing:
    print("=" * 70)
    print("DEPENDENCIAS FALTANDO")
    print("=" * 70)
    print(f"\nInstale com:\n\n    pip install {' '.join(missing)}\n")
    sys.exit(1)

import click

# Adiciona src/ ao path para importar preprocessamento
sys.path.insert(0, str(Path(__file__).parent / "src"))

from preprocessing.extract_conidia_drawings import ConidiaDrawingExtractorV8

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)
logger = logging.getLogger(__name__)


# =========================================================================
# CLI - Interface em Portugues
# =========================================================================


@click.command()
@click.option(
    "--input", "input_dir", required=True,
    type=click.Path(exists=True),
    help="Pasta com os PDFs (ex: D:\\MBA\\tcc\\REFERENCIAS\\Chaves com imagem)",
)
@click.option(
    "--output", "output_dir", default=None,
    type=click.Path(),
    help="Pasta de saida (padrao: <input>/conidios_extraidos_v8)",
)
@click.option(
    "--dpi", default=300, type=int,
    help="DPI para rasterizacao de paginas (padrao: 300)",
)
@click.option(
    "--min-area", default=100, type=int,
    help="Area minima do conidio em px^2 (padrao: 100)",
)
@click.option(
    "--max-area", default=50000, type=int,
    help="Area maxima do conidio em px^2 (padrao: 50000)",
)
@click.option(
    "--filter", "filter_name", default=None,
    help="Filtrar PDFs por substring no nome (ex: --filter Araujo)",
)
@click.option(
    "--size", default=224, type=int,
    help="Tamanho de saida dos crops em pixels (padrao: 224 para ViT)",
)
@click.option(
    "--labeled", is_flag=True,
    help="Gerar crops rotulados na pasta labeled/ para revisao manual",
)
@click.option(
    "--no-watershed", is_flag=True,
    help="Desabilitar algoritmo de watershed para separar conidios mergeados",
)
@click.option(
    "--no-grid-split", is_flag=True,
    help="Desabilitar divisao em grid para pranchas densas",
)
def main(
    input_dir: str,
    output_dir: str,
    dpi: int,
    min_area: int,
    max_area: int,
    filter_name: str,
    size: int,
    labeled: bool,
    no_watershed: bool,
    no_grid_split: bool,
):
    """
    Extrator de Conidios com Classificacao por Morfotipo (v8)

    Processa PDFs com desenhos de hifomicetos, segmenta conidios individuais,
    classifica por morfotipo usando ontologia, filtra qualidade e exporta
    dataset em formato ImageFolder para treinamento de modelos ML.
    """
    input_path = Path(input_dir)
    output_path = Path(output_dir) if output_dir else input_path / "conidios_extraidos_v8"

    click.echo("")
    click.echo("=" * 70)
    click.echo("EXTRATOR DE CONIDIOS - v8 Pipeline com Classificacao Morfotipo")
    click.echo("=" * 70)
    click.echo(f"Pasta entrada    : {input_path}")
    click.echo(f"Pasta saida      : {output_path}")
    click.echo(f"DPI              : {dpi}")
    click.echo(f"Area minima      : {min_area} px^2")
    click.echo(f"Area maxima      : {max_area} px^2")
    click.echo(f"Tamanho saida    : {size}x{size}")
    click.echo(f"Filtro           : {filter_name or 'nenhum'}")
    click.echo(f"Watershed split  : {'desabilit' if no_watershed else 'habilitado'}")
    click.echo(f"Grid split       : {'desabilit' if no_grid_split else 'habilitado'}")
    click.echo(f"Crops rotulados  : {'sim (pasta labeled/)' if labeled else 'nao'}")
    click.echo("")

    # Criar extrator v8
    extrator = ConidiaDrawingExtractorV8(
        dpi=dpi,
        min_area=min_area,
        max_area=max_area,
        output_size=(size, size),
        enable_watershed=not no_watershed,
        enable_grid_split=not no_grid_split,
    )

    # Processar lote
    result = extrator.process_batch(
        input_dir=input_path,
        output_dir=output_path,
        filter_name=filter_name,
        create_labeled=labeled,
    )

    # Resumo de execucao
    click.echo("=" * 70)
    click.echo("RESUMO DA EXECUCAO")
    click.echo("=" * 70)
    click.echo(f"PDFs processados   : {result.pdfs_processed}/{result.pdfs_total}")
    click.echo(f"PDFs falhados      : {result.pdfs_failed}")
    click.echo(f"Paginas analisadas : {result.total_pages}")
    click.echo(f"Imagens extraidas  : {result.total_images}")
    click.echo(f"Conidios extraidos : {result.total_conidia}")
    click.echo(f"Conidios qualidade : {result.total_quality_pass}")
    click.echo("")
    click.echo("Distribuicao por morfotipo:")
    for morphotype in sorted(result.morphotype_counts.keys()):
        count = result.morphotype_counts[morphotype]
        click.echo(f"  {morphotype:12s}: {count:4d} crops")
    click.echo("")
    click.echo(f"Pasta saida        : {output_path}")
    click.echo("=" * 70)

    if result.total_conidia > 0:
        click.echo("\n✓ Processamento concluido com sucesso!")
        click.echo(f"\n  Arquivos gerados:")
        click.echo(f"    - dataset/ com {sum(result.morphotype_counts.values())} crops")
        if labeled:
            click.echo(f"    - labeled/ para revisao manual")
        click.echo(f"    - metadata.csv com rastreabilidade")
        click.echo(f"    - extraction_report.json com estatisticas")
        click.echo("")
        click.echo(f"  Dataset pronto para ML!")
        click.echo(f"  Estrutura: dataset/{{morfotipo}}/{{genero}}_pg*.png (224x224 grayscale)")
    else:
        click.echo("\n✗ Nenhum conidio extraido.")
        click.echo("  Verifique:")
        click.echo("    - Existem PDFs na pasta?")
        click.echo("    - PDFs contem imagens com desenhos?")
        click.echo("  Dicas de ajuste:")
        click.echo("    - Tente --dpi 600 para melhor qualidade")
        click.echo("    - Reduza --min-area para 50 se perder conidios")
        click.echo("    - Aumente --max-area para 60000 se pegar areas grandes")


if __name__ == "__main__":
    main()

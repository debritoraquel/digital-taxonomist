"""
Pipeline v8 for extracting and classifying conidia from scientific PDFs.

Processes aquatic hyphomycete taxonomic publications to extract individual
conidium drawings, classify them by morphotype using the knowledge graph,
filter by quality metrics, and output a production-ready ML training dataset
organized by morphotype in ImageFolder-compatible structure.
"""

import csv
import json
import logging
import re
from dataclasses import dataclass, asdict, field
from pathlib import Path
from typing import Optional

import click
import cv2
import numpy as np
from tqdm import tqdm

try:
    import fitz
except ImportError:
    fitz = None

from preprocessing.morphotype_lookup import MorphotypeLookup

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger(__name__)

_BINOMIAL_RE = re.compile(r"\b([A-Z][a-z]{3,})\s+([a-z]{4,})\b(?!-)")


@dataclass
class TaxonomyResult:
    """Parsed taxonomy from page/image metadata."""
    genus: Optional[str] = None
    species: Optional[str] = None
    morphotype: str = "unknown"


@dataclass
class CropMetadata:
    """Metadata for a single extracted conidium crop."""
    crop_id: str
    genus: Optional[str]
    species: Optional[str]
    morphotype: str
    laplacian_variance: float
    ink_density: float
    quality_pass: bool
    page_index: int
    image_index: int
    contour_index: int
    source_pdf: str


@dataclass
class OutputConfig:
    """Configuration for output directory structure."""
    output_dir: Path
    create_labeled: bool = False
    create_metadata_csv: bool = True
    create_report_json: bool = True

    @property
    def dataset_dir(self) -> Path:
        return self.output_dir / "dataset"

    @property
    def labeled_dir(self) -> Path:
        return self.output_dir / "labeled"

    @property
    def metadata_csv_path(self) -> Path:
        return self.output_dir / "metadata.csv"

    @property
    def report_json_path(self) -> Path:
        return self.output_dir / "extraction_report.json"


@dataclass
class PdfExtractionResult:
    """Results from processing a single PDF."""
    pdf_name: str
    pages_processed: int = 0
    images_extracted: int = 0
    conidia_extracted: int = 0
    conidia_quality_pass: int = 0
    errors: list[str] = field(default_factory=list)


@dataclass
class BatchExtractionResult:
    """Aggregate results from batch processing."""
    pdfs_total: int
    pdfs_processed: int = 0
    pdfs_failed: int = 0
    total_pages: int = 0
    total_images: int = 0
    total_conidia: int = 0
    total_quality_pass: int = 0
    morphotype_counts: dict[str, int] = field(default_factory=dict)
    per_pdf_results: list[PdfExtractionResult] = field(default_factory=list)


class ConidiaDrawingExtractorV8:
    """v8 Pipeline: extract, classify, and validate conidia for ML training."""

    def __init__(
        self,
        dpi: int = 300,
        min_area: int = 100,
        max_area: int = 50000,
        min_solidity: float = 0.1,
        max_aspect_ratio: float = 20.0,
        pad_fraction: float = 0.12,
        output_size: tuple[int, int] = (224, 224),
        min_laplacian_variance: float = 100.0,
        min_ink_density: float = 0.05,
        max_ink_density: float = 0.95,
        enable_watershed: bool = True,
        enable_grid_split: bool = True,
        morphotype_lookup: Optional[MorphotypeLookup] = None,
    ):
        if fitz is None:
            raise ImportError("PyMuPDF is required. Install with: pip install PyMuPDF")

        self.dpi = dpi
        self.min_area = min_area
        self.max_area = max_area
        self.min_solidity = min_solidity
        self.max_aspect_ratio = max_aspect_ratio
        self.pad_fraction = pad_fraction
        self.output_size = output_size
        self.min_laplacian_variance = min_laplacian_variance
        self.min_ink_density = min_ink_density
        self.max_ink_density = max_ink_density
        self.enable_watershed = enable_watershed
        self.enable_grid_split = enable_grid_split
        self.morphotype_lookup = morphotype_lookup or MorphotypeLookup()

    def list_pdfs(self, directory: Path, filter_name: Optional[str] = None) -> list[Path]:
        """List PDF files, optionally filtering by substring."""
        pdfs = sorted(directory.glob("*.pdf")) + sorted(directory.glob("*.PDF"))
        if filter_name:
            pdfs = [p for p in pdfs if filter_name.lower() in p.stem.lower()]
        logger.info(f"Found {len(pdfs)} PDF(s)" +
                     (f" (filter='{filter_name}')" if filter_name else ""))
        return pdfs

    def _pixmap_to_numpy(self, pixmap: "fitz.Pixmap") -> np.ndarray:
        """Convert PyMuPDF Pixmap to NumPy BGR array."""
        if pixmap.alpha:
            pixmap = fitz.Pixmap(fitz.csRGB, pixmap)
        data = np.frombuffer(pixmap.samples, dtype=np.uint8)
        img = data.reshape(pixmap.height, pixmap.width, pixmap.n)
        if img.shape[2] == 3:
            img = cv2.cvtColor(img, cv2.COLOR_RGB2BGR)
        return img

    def extract_images_from_page(
        self, page: "fitz.Page", page_index: int
    ) -> list[np.ndarray]:
        """Extract plate images from PDF page (embedded + rasterization fallback)."""
        doc = page.parent
        images: list[np.ndarray] = []

        for img_info in page.get_images(full=True):
            xref = img_info[0]
            try:
                base_image = doc.extract_image(xref)
                if base_image is None:
                    continue
                img_bytes = base_image["image"]
                arr = np.frombuffer(img_bytes, dtype=np.uint8)
                img = cv2.imdecode(arr, cv2.IMREAD_COLOR)
                if img is not None and img.shape[0] * img.shape[1] >= 10000:
                    images.append(img)
            except Exception as exc:
                logger.debug(f"Page {page_index + 1}, xref {xref}: {exc}")

        if not images:
            zoom = self.dpi / 72.0
            mat = fitz.Matrix(zoom, zoom)
            pix = page.get_pixmap(matrix=mat)
            img = self._pixmap_to_numpy(pix)
            if img.shape[0] * img.shape[1] >= 10000:
                images.append(img)
                logger.debug(f"Page {page_index + 1}: rasterized at {self.dpi} DPI")

        return images

    def preprocess(self, img: np.ndarray) -> np.ndarray:
        """Convert to grayscale, enhance contrast, reduce noise."""
        if len(img.shape) == 3:
            gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
        else:
            gray = img.copy()

        clahe = cv2.createCLAHE(clipLimit=2.0, tileGridSize=(8, 8))
        enhanced = clahe.apply(gray)
        denoised = cv2.GaussianBlur(enhanced, (3, 3), 0)
        return denoised

    def binarise(self, gray: np.ndarray) -> np.ndarray:
        """Otsu binarization (inverted: foreground = white)."""
        _, binary = cv2.threshold(
            gray, 0, 255, cv2.THRESH_BINARY_INV + cv2.THRESH_OTSU
        )
        kernel_close = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (5, 5))
        kernel_open = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (3, 3))
        binary = cv2.morphologyEx(binary, cv2.MORPH_CLOSE, kernel_close, iterations=2)
        binary = cv2.morphologyEx(binary, cv2.MORPH_OPEN, kernel_open, iterations=1)
        return binary

    def remove_text_regions(self, binary: np.ndarray) -> np.ndarray:
        """Remove thin text strokes using stroke width analysis."""
        kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (2, 2))
        eroded = cv2.erode(binary, kernel, iterations=2)
        dilated = cv2.dilate(eroded, kernel, iterations=1)
        text_mask = cv2.absdiff(binary, dilated)
        result = cv2.bitwise_and(binary, cv2.bitwise_not(text_mask))
        return result

    def find_conidia_contours(self, binary: np.ndarray) -> list[np.ndarray]:
        """Find and filter contours likely to be individual conidia."""
        contours, _ = cv2.findContours(
            binary, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE
        )

        valid = []
        for cnt in contours:
            area = cv2.contourArea(cnt)
            if area < self.min_area or area > self.max_area:
                continue

            hull = cv2.convexHull(cnt)
            hull_area = cv2.contourArea(hull)
            solidity = area / max(hull_area, 1)
            if solidity < self.min_solidity:
                continue

            x, y, w, h = cv2.boundingRect(cnt)
            aspect = max(w, h) / max(min(w, h), 1)
            if aspect > self.max_aspect_ratio:
                continue

            valid.append(cnt)

        return valid

    def split_merged_conidia(self, binary: np.ndarray) -> np.ndarray:
        """Use watershed algorithm to split merged or touching conidia."""
        if self.enable_watershed:
            dist_transform = cv2.distanceTransform(binary, cv2.DIST_L2, cv2.DIST_MASK_PRECISE)
            _, sure_fg = cv2.threshold(dist_transform, 0.7 * dist_transform.max(), 255, 0)
            sure_fg = np.uint8(sure_fg)

            kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (3, 3))
            sure_bg = cv2.dilate(binary, kernel, iterations=3)
            unknown = cv2.subtract(sure_bg, sure_fg)

            _, markers = cv2.connectedComponents(sure_fg)
            markers = markers + 1
            markers[unknown == 255] = 0

            img_color = cv2.cvtColor(binary, cv2.COLOR_GRAY2BGR)
            markers = cv2.watershed(img_color, markers)

            split_binary = np.zeros_like(binary)
            for marker in np.unique(markers):
                if marker > 1:
                    split_binary[markers == marker] = 255

            return split_binary
        return binary

    def grid_split_dense_plate(self, binary: np.ndarray, grid_size: int = 4) -> np.ndarray:
        """Divide dense plate into grid and process each cell."""
        if not self.enable_grid_split:
            return binary

        h, w = binary.shape
        cell_h = h // grid_size
        cell_w = w // grid_size

        result = np.zeros_like(binary)
        for i in range(grid_size):
            for j in range(grid_size):
                y1, y2 = i * cell_h, (i + 1) * cell_h
                x1, x2 = j * cell_w, (j + 1) * cell_w
                cell = binary[y1:y2, x1:x2]

                kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (3, 3))
                processed = cv2.morphologyEx(cell, cv2.MORPH_OPEN, kernel, iterations=1)
                result[y1:y2, x1:x2] = processed

        return result

    def extract_crop(self, gray: np.ndarray, contour: np.ndarray) -> np.ndarray:
        """Extract padded crop around contour, optionally resize to output_size."""
        x, y, w, h = cv2.boundingRect(contour)

        pad_x = int(w * self.pad_fraction)
        pad_y = int(h * self.pad_fraction)
        x1 = max(0, x - pad_x)
        y1 = max(0, y - pad_y)
        x2 = min(gray.shape[1], x + w + pad_x)
        y2 = min(gray.shape[0], y + h + pad_y)

        crop = gray[y1:y2, x1:x2]

        if self.output_size is not None:
            crop = self.resize_to_output(crop)

        return crop

    def resize_to_output(self, crop: np.ndarray) -> np.ndarray:
        """Resize crop to output_size with aspect-ratio preservation and white canvas padding."""
        th, tw = self.output_size
        ch, cw = crop.shape[:2]

        scale = min(tw / max(cw, 1), th / max(ch, 1))
        new_w = int(cw * scale)
        new_h = int(ch * scale)

        resized = cv2.resize(crop, (new_w, new_h), interpolation=cv2.INTER_AREA)

        canvas = np.full((th, tw), 255, dtype=np.uint8)
        y_off = (th - new_h) // 2
        x_off = (tw - new_w) // 2
        canvas[y_off : y_off + new_h, x_off : x_off + new_w] = resized

        return canvas

    def assess_quality(self, crop: np.ndarray) -> tuple[float, float, bool]:
        """Assess crop quality via Laplacian variance (blur) and ink density (content)."""
        laplacian = cv2.Laplacian(crop, cv2.CV_64F)
        laplacian_variance = laplacian.var()

        foreground_pixels = np.count_nonzero(crop < 200)
        total_pixels = crop.size
        ink_density = foreground_pixels / max(total_pixels, 1)

        passes = (
            laplacian_variance >= self.min_laplacian_variance
            and self.min_ink_density <= ink_density <= self.max_ink_density
        )

        return laplacian_variance, ink_density, passes

    def segment_image(self, img: np.ndarray) -> list[np.ndarray]:
        """Full segmentation pipeline on a single plate image."""
        gray = self.preprocess(img)
        binary = self.binarise(gray)
        binary = self.remove_text_regions(binary)
        binary = self.split_merged_conidia(binary)
        binary = self.grid_split_dense_plate(binary)

        contours = self.find_conidia_contours(binary)

        crops: list[np.ndarray] = []
        for cnt in contours:
            crop = self.extract_crop(gray, cnt)
            crops.append(crop)

        return crops

    @staticmethod
    def _parse_binomial(text: str) -> Optional[str]:
        """Return first 'Genus_species' match, or None."""
        match = _BINOMIAL_RE.search(text)
        if match:
            return f"{match.group(1)}_{match.group(2)}"
        return None

    def extract_species_name(self, page: "fitz.Page") -> Optional[str]:
        """Extract binomial species name from page text."""
        text = page.get_text()
        return self._parse_binomial(text)

    def resolve_taxonomy(self, species_name: Optional[str], pdf_stem: str) -> TaxonomyResult:
        """Parse species name and resolve genus to morphotype."""
        result = TaxonomyResult()

        if species_name:
            parts = species_name.split("_")
            if len(parts) >= 1:
                result.genus = parts[0]
                if len(parts) >= 2:
                    result.species = parts[1]
        elif pdf_stem:
            result.genus = pdf_stem.split("_")[0] if "_" in pdf_stem else pdf_stem

        if result.genus:
            result.morphotype = self.morphotype_lookup.get_morphotype(result.genus)
        else:
            result.morphotype = "unknown"

        return result

    def process_pdf(
        self,
        pdf_path: Path,
        output_config: OutputConfig,
        create_labeled: bool = False,
    ) -> PdfExtractionResult:
        """Process a single PDF: extract, segment, classify, and save conidia."""
        result = PdfExtractionResult(pdf_name=pdf_path.name)
        crops_metadata: list[CropMetadata] = []

        try:
            doc = fitz.open(str(pdf_path))
            pdf_stem = pdf_path.stem

            for page_idx in range(len(doc)):
                page = doc[page_idx]
                result.pages_processed += 1

                species = self.extract_species_name(page)
                taxonomy = self.resolve_taxonomy(species, pdf_stem)

                plate_images = self.extract_images_from_page(page, page_idx)
                for img_idx, plate in enumerate(plate_images):
                    result.images_extracted += 1
                    crops = self.segment_image(plate)

                    for cond_idx, crop in enumerate(crops):
                        result.conidia_extracted += 1

                        lap_var, ink_dens, quality_pass = self.assess_quality(crop)
                        if quality_pass:
                            result.conidia_quality_pass += 1

                        crop_id = (
                            f"{pdf_stem}_pg{page_idx + 1:03d}"
                            f"_img{img_idx:02d}_cond{cond_idx:02d}"
                        )

                        morphotype_dir = output_config.dataset_dir / taxonomy.morphotype
                        morphotype_dir.mkdir(parents=True, exist_ok=True)
                        crop_path = morphotype_dir / f"{crop_id}.png"
                        cv2.imwrite(str(crop_path), crop)

                        if create_labeled:
                            labeled_dir = output_config.labeled_dir
                            labeled_dir.mkdir(parents=True, exist_ok=True)
                            labeled_crop = crop.copy()
                            if len(labeled_crop.shape) == 2:
                                labeled_crop = cv2.cvtColor(labeled_crop, cv2.COLOR_GRAY2BGR)
                            label_text = f"{taxonomy.genus or 'Unknown'} ({taxonomy.morphotype})"
                            cv2.putText(
                                labeled_crop, label_text, (5, 15),
                                cv2.FONT_HERSHEY_SIMPLEX, 0.4, (0, 0, 255), 1
                            )
                            labeled_path = labeled_dir / f"{crop_id}.png"
                            cv2.imwrite(str(labeled_path), labeled_crop)

                        metadata = CropMetadata(
                            crop_id=crop_id,
                            genus=taxonomy.genus,
                            species=taxonomy.species,
                            morphotype=taxonomy.morphotype,
                            laplacian_variance=lap_var,
                            ink_density=ink_dens,
                            quality_pass=quality_pass,
                            page_index=page_idx,
                            image_index=img_idx,
                            contour_index=cond_idx,
                            source_pdf=pdf_path.name,
                        )
                        crops_metadata.append(metadata)

            doc.close()

            logger.info(
                f"{pdf_path.name}: {result.pages_processed} pages, "
                f"{result.images_extracted} images, {result.conidia_extracted} conidia"
            )

        except Exception as exc:
            logger.error(f"Failed to process {pdf_path.name}: {exc}")
            result.errors.append(str(exc))

        if crops_metadata and output_config.create_metadata_csv:
            with open(output_config.metadata_csv_path, "a", newline="") as f:
                writer = csv.DictWriter(f, fieldnames=[
                    "crop_id", "genus", "species", "morphotype", "laplacian_variance",
                    "ink_density", "quality_pass", "page_index", "image_index",
                    "contour_index", "source_pdf"
                ])
                for m in crops_metadata:
                    writer.writerow(asdict(m))

        return result

    def process_batch(
        self,
        input_dir: Path,
        output_dir: Path,
        filter_name: Optional[str] = None,
        create_labeled: bool = False,
    ) -> BatchExtractionResult:
        """Process all PDFs in input_dir and generate output dataset."""
        output_config = OutputConfig(
            output_dir=output_dir,
            create_labeled=create_labeled,
            create_metadata_csv=True,
            create_report_json=True,
        )

        output_config.dataset_dir.mkdir(parents=True, exist_ok=True)
        for morphotype in self.morphotype_lookup.all_morphotypes:
            (output_config.dataset_dir / morphotype).mkdir(parents=True, exist_ok=True)

        if output_config.create_metadata_csv:
            with open(output_config.metadata_csv_path, "w", newline="") as f:
                writer = csv.DictWriter(f, fieldnames=[
                    "crop_id", "genus", "species", "morphotype", "laplacian_variance",
                    "ink_density", "quality_pass", "page_index", "image_index",
                    "contour_index", "source_pdf"
                ])
                writer.writeheader()

        pdfs = self.list_pdfs(input_dir, filter_name)
        result = BatchExtractionResult(pdfs_total=len(pdfs))

        for pdf_path in tqdm(pdfs, desc="Processing PDFs"):
            pdf_result = self.process_pdf(pdf_path, output_config, create_labeled)
            result.per_pdf_results.append(pdf_result)

            if pdf_result.errors:
                result.pdfs_failed += 1
            else:
                result.pdfs_processed += 1

            result.total_pages += pdf_result.pages_processed
            result.total_images += pdf_result.images_extracted
            result.total_conidia += pdf_result.conidia_extracted
            result.total_quality_pass += pdf_result.conidia_quality_pass

        for morphotype in self.morphotype_lookup.all_morphotypes:
            morphotype_dir = output_config.dataset_dir / morphotype
            count = len(list(morphotype_dir.glob("*.png")))
            result.morphotype_counts[morphotype] = count

        if output_config.create_report_json:
            report_data = {
                "pdfs_total": result.pdfs_total,
                "pdfs_processed": result.pdfs_processed,
                "pdfs_failed": result.pdfs_failed,
                "total_pages": result.total_pages,
                "total_images": result.total_images,
                "total_conidia": result.total_conidia,
                "total_quality_pass": result.total_quality_pass,
                "morphotype_counts": result.morphotype_counts,
            }
            with open(output_config.report_json_path, "w") as f:
                json.dump(report_data, f, indent=2)

        return result


@click.command()
@click.option(
    "--input", "input_dir", required=True,
    type=click.Path(exists=True),
    help="Directory containing PDF files.",
)
@click.option(
    "--output", "output_dir", default=None,
    type=click.Path(),
    help="Output directory (default: <input>/conidios_extraidos_v8).",
)
@click.option("--dpi", default=300, help="DPI for page rasterization (default 300).")
@click.option("--min-area", default=100, help="Minimum conidium area (px²).")
@click.option("--max-area", default=50000, help="Maximum conidium area (px²).")
@click.option("--filter", "filter_name", default=None, help="Filter PDFs by filename.")
@click.option("--size", default=224, type=int, help="Output crop size (default 224).")
@click.option("--labeled", is_flag=True, help="Create labeled crops for review.")
@click.option("--no-watershed", is_flag=True, help="Disable watershed splitting.")
@click.option("--no-grid-split", is_flag=True, help="Disable grid-based splitting.")
def main(
    input_dir: str,
    output_dir: Optional[str],
    dpi: int,
    min_area: int,
    max_area: int,
    filter_name: Optional[str],
    size: int,
    labeled: bool,
    no_watershed: bool,
    no_grid_split: bool,
):
    input_path = Path(input_dir)
    output_path = Path(output_dir) if output_dir else input_path / "conidios_extraidos_v8"

    extractor = ConidiaDrawingExtractorV8(
        dpi=dpi,
        min_area=min_area,
        max_area=max_area,
        output_size=(size, size),
        enable_watershed=not no_watershed,
        enable_grid_split=not no_grid_split,
    )

    result = extractor.process_batch(input_path, output_path, filter_name, labeled)

    click.echo("")
    click.echo("=" * 70)
    click.echo("RESUMO DA EXTRACAO V8")
    click.echo("=" * 70)
    click.echo(f"PDFs processados: {result.pdfs_processed}/{result.pdfs_total}")
    click.echo(f"PDFs falhados: {result.pdfs_failed}")
    click.echo(f"Paginas analisadas: {result.total_pages}")
    click.echo(f"Imagens extraidas: {result.total_images}")
    click.echo(f"Conidios extraidos: {result.total_conidia}")
    click.echo(f"Conidios com qualidade OK: {result.total_quality_pass}")
    click.echo("")
    click.echo("Distribuicao por morfotipo:")
    for morphotype, count in sorted(result.morphotype_counts.items()):
        click.echo(f"  {morphotype:12s}: {count:4d}")
    click.echo("")
    click.echo(f"Pasta de saida: {output_path}")
    click.echo("=" * 70)

    if result.total_conidia > 0:
        click.echo("\nProcessamento concluido!")
    else:
        click.echo("\nNenhum conidio extraido. Verifique PDFs e parametros.")


# Backward compatibility alias
ConidiaDrawingExtractor = ConidiaDrawingExtractorV8


if __name__ == "__main__":
    main()

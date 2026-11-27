"""
Digital PDF Text & Grid Extractor for UP Voter Lists.
Uses PyMuPDF and pdfplumber with column-aware spatial bounding boxes
to prevent text interleaving across voter cards.
"""

import pymupdf as fitz
import pdfplumber
from typing import List, Dict, Any, Optional
from ..models.voter import VoterRecord, PageProcessingResult
from .field_parser import UPFieldParser
from .validator import normalize_digital_devanagari


class DigitalVoterExtractor:
    """Extracts voter records from digital (text-layer) Electoral Roll PDFs."""

    @staticmethod
    def _detect_vector_card_grid(page: fitz.Page, cols: int = 3):
        """
        Detects exact voter card row/column bounding intervals from PDF vector lines.
        Returns (row_bands, col_bands) if a valid grid is detected, else (None, None).
        """
        try:
            drawings = page.get_drawings()
            if not drawings:
                return None, None

            ys = sorted({
                round(d["rect"].y0, 1)
                for d in drawings
                if d.get("rect") and d["rect"].width > 120 and d["rect"].height < 5
            })
            # Group close Y values (tolerance 1.5 pt)
            merged_ys = []
            for y in ys:
                if not merged_ys or y - merged_ys[-1] > 1.5:
                    merged_ys.append(y)

            row_bands = []
            i = 0
            while i + 1 < len(merged_ys):
                h_diff = merged_ys[i + 1] - merged_ys[i]
                if 45.0 <= h_diff <= 130.0:
                    row_bands.append((merged_ys[i], merged_ys[i + 1]))
                    i += 2
                else:
                    i += 1

            # Detect vertical column intervals using ONLY full-height card outer walls (>= 80% of row height),
            # ignoring inner photo-frame vertical lines which are shorter (~45-50pt vs ~75pt card walls).
            avg_row_h = sum(y1 - y0 for y0, y1 in row_bands) / len(row_bands) if row_bands else 70.0
            min_wall_h = max(40.0, avg_row_h * 0.80)
            xs = sorted({
                round(d["rect"].x0, 1)
                for d in drawings
                if d.get("rect") and d["rect"].height >= min_wall_h and d["rect"].width < 5
            })
            merged_xs = []
            for x in xs:
                if not merged_xs or x - merged_xs[-1] > 1.5:
                    merged_xs.append(x)

            # Pair outer column left/right walls separated by expected column width
            page_w = page.rect.width
            approx_col_w = (page_w * 0.94) / cols
            col_bands = []
            if merged_xs and len(merged_xs) >= cols * 2:
                cur_start = None
                for x in merged_xs:
                    if cur_start is None:
                        cur_start = x
                    elif approx_col_w * 0.82 <= (x - cur_start) <= approx_col_w * 1.25:
                        col_bands.append((cur_start, x))
                        cur_start = None
                        if len(col_bands) >= cols:
                            break
                    elif (x - cur_start) > approx_col_w * 1.25:
                        cur_start = x

            if row_bands and len(col_bands) == cols:
                return row_bands, col_bands
        except Exception:
            pass
        return None, None

    @classmethod
    def extract_page_by_grid(
        cls, 
        page: fitz.Page, 
        page_no: int, 
        current_serial: int,
        cols: int = 3, 
        rows: int = 10,
        metadata: Optional[Dict] = None
    ) -> List[VoterRecord]:
        """
        Extracts text isolated to each voter card box using detected PDF vector borders
        when present, or calibrated 3x10 / 2x15 grid coordinates as fallback.
        """
        rect = page.rect
        width = rect.width
        height = rect.height

        row_bands, col_bands = cls._detect_vector_card_grid(page, cols=cols)

        if row_bands and col_bands:
            box_rects = []
            for y0, y1 in row_bands:
                for x0, x1 in col_bands:
                    box_rects.append(fitz.Rect(max(0, x0 - 1.5), max(0, y0 - 1.5), min(width, x1 + 1.5), min(height, y1 + 1.5)))
        else:
            # Calibrated fallback margins (2026/2027 UP ECI lists start grid ~3.2% from top)
            header_height = height * 0.032
            footer_height = height * 0.030
            left_margin = width * 0.022
            right_margin = width * 0.022

            usable_width = width - left_margin - right_margin
            usable_height = height - header_height - footer_height

            col_width = usable_width / cols
            row_height = usable_height / rows

            box_rects = []
            for r in range(rows):
                for c in range(cols):
                    box_x0 = left_margin + (c * col_width)
                    box_y0 = header_height + (r * row_height)
                    box_rects.append(fitz.Rect(box_x0, box_y0, box_x0 + col_width, box_y0 + row_height))

        voters: List[VoterRecord] = []
        serial_tracker = current_serial

        for box_rect in box_rects:
            raw_box_text = page.get_text("text", clip=box_rect).strip()
            box_text = normalize_digital_devanagari(raw_box_text)

            is_del = bool(UPFieldParser.IS_DELETED_REGEX.search(box_text))
            if box_text and (is_del or any(kw in box_text for kw in ['नाम', 'Name', 'आयु', 'उम्र', 'लिंग', 'मकान', 'DELETED', 'विलोपित', 'निरस्त']) or len(box_text) > 15):
                voter = UPFieldParser.parse_single_voter_box(
                    box_text=box_text,
                    default_serial=serial_tracker,
                    page_no=page_no,
                    metadata=metadata
                )
                if voter and (voter.name or voter.epic_no or voter.is_deleted):
                    voters.append(voter)
                    serial_tracker = voter.serial_no + 1

        return voters

    @classmethod
    def extract_page_by_blocks(cls, page: fitz.Page, page_no: int, current_serial: int, metadata: Optional[Dict] = None) -> List[VoterRecord]:
        """
        Extracts text blocks using PyMuPDF and clusters them column-wise.
        """
        blocks = page.get_text("blocks")
        # blocks format: (x0, y0, x1, y1, text, block_no, block_type)
        if not blocks:
            return []
            
        page_width = page.rect.width
        
        # Filter out header/footer blocks
        filtered_blocks = [
            b for b in blocks 
            if b[6] == 0 and b[1] > page.rect.height * 0.06 and b[3] < page.rect.height * 0.96
        ]
        
        # Sort blocks: determine column first (x0), then top-to-bottom (y0)
        # Assuming 3 columns:
        def get_col_index(x_mid):
            if x_mid < page_width * 0.35:
                return 0
            elif x_mid < page_width * 0.68:
                return 1
            else:
                return 2
                
        # Group by column
        col_groups: Dict[int, List] = {0: [], 1: [], 2: []}
        for b in filtered_blocks:
            x_mid = (b[0] + b[2]) / 2
            c_idx = get_col_index(x_mid)
            col_groups[c_idx].append(b)
            
        # Sort each column top to bottom
        for c in col_groups:
            col_groups[c].sort(key=lambda b: b[1])
            
        # Reconstruct text row-major (Left to Right, Top to Bottom)
        col_voters_list: List[List[VoterRecord]] = []
        for c in range(3):
            col_text = "\n".join([b[4] for b in col_groups[c]])
            cv = UPFieldParser.parse_full_page_text(col_text, page_no=page_no, current_serial=current_serial + c, metadata=metadata)
            col_voters_list.append(cv)
            
        voters: List[VoterRecord] = []
        max_rows = max(len(cv) for cv in col_voters_list) if col_voters_list else 0
        for r in range(max_rows):
            for c in range(3):
                if r < len(col_voters_list[c]):
                    v = col_voters_list[c][r]
                    expected_s = current_serial + (r * 3 + c)
                    if not v.serial_no or v.serial_no <= 0 or abs(v.serial_no - expected_s) > 2:
                        v.serial_no = expected_s
                    voters.append(v)
                
        return voters

    @classmethod
    def process_page(cls, pdf_path: str, page_index: int, current_serial: int = 1) -> PageProcessingResult:
        """
        Processes a single page from the PDF using digital extraction techniques.
        """
        page_no = page_index + 1
        try:
            doc = fitz.open(pdf_path)
            if page_index >= len(doc):
                doc.close()
                return PageProcessingResult(
                    page_no=page_no,
                    voter_count=0,
                    voters=[],
                    success=False,
                    error_message=f"पृष्ठ {page_no} PDF में मौजूद नहीं है।"
                )
                
            page = doc[page_index]
            full_text = normalize_digital_devanagari(page.get_text("text"))
            metadata = UPFieldParser.extract_header_metadata(full_text)
            
            # Try Grid Extraction first (3 cols x 10 rows)
            voters = cls.extract_page_by_grid(page, page_no=page_no, current_serial=current_serial, cols=3, rows=10, metadata=metadata)
            
            # If grid didn't find enough voters, try 2 cols x 15 rows
            if len(voters) < 5:
                voters_2col = cls.extract_page_by_grid(page, page_no=page_no, current_serial=current_serial, cols=2, rows=15, metadata=metadata)
                if len(voters_2col) > len(voters):
                    voters = voters_2col
                    
            # If still low, try block-based spatial parsing
            if len(voters) < 5:
                voters_block = cls.extract_page_by_blocks(page, page_no=page_no, current_serial=current_serial, metadata=metadata)
                if len(voters_block) > len(voters):
                    voters = voters_block
                    
            # Fallback to full page regex stream parser if needed
            if len(voters) < 3:
                voters_stream = UPFieldParser.parse_full_page_text(full_text, page_no=page_no, current_serial=current_serial, metadata=metadata)
                if len(voters_stream) > len(voters):
                    voters = voters_stream
                    
            doc.close()
            
            return PageProcessingResult(
                page_no=page_no,
                voter_count=len(voters),
                voters=voters,
                raw_text_snippet=full_text[:300] if full_text else "",
                extraction_method="digital",
                success=True
            )
        except Exception as e:
            return PageProcessingResult(
                page_no=page_no,
                voter_count=0,
                voters=[],
                success=False,
                error_message=f"पेज {page_no} प्रोसेसिंग में त्रुटि: {str(e)}"
            )

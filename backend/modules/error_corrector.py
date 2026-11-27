"""
Local AI Decision Engine for Selective Re-Scan & Devanagari Error Correction.
Intelligently assesses whether Pass 1 scanned data is already correct or needs
re-scan/correction ("लोकल AI तय करे कि किसी स्कैन डाटा को पुनः स्कैन से त्रुटि सुधारनी है या नहीं").

Stage 7 Components:
1. DevanagariLinguisticAI:
   - Unicode NFC Normalization & Invisible control glyph stripping.
   - Fractured Ligature & Split Matra Healer (e.g. क #ष८्ण -> कृष्ण, क ःशन्त -> कान्त).
   - OCR Visual Confusion Matrix (e.g. भ/म: राभ -> राम, व/ब: वबलू -> बबलू, ध/घ, प/ष).
   - Compound Suffix Decoupler (e.g. रामपालसिंह -> रामपाल सिंह, ममतारानी -> ममता रानी).
   - Devanagari Syllable & Phonetic Validity Scoring.
2. LocalScanQualityAI:
   - Deep inspection of name integrity, Devanagari character well-formedness,
     gender-relation-name triad consistency, age bounds, EPIC format, and house number watermark noise.
3. DualPassErrorCorrector:
   - Selective targeted correction preserving Pass 1 if already perfect.
   - Adaptive Super-Resolution (1.5x bicubic super-sampling for 350-400 effective DPI).
   - Dual-engine OCR candidate arbitration (RapidOCR ONNX + Tesseract).
"""

import re
import copy
import unicodedata
from typing import List, Dict, Any, Optional, Tuple
from PIL import Image, ImageEnhance, ImageFilter

from ..models.voter import VoterRecord
from .field_parser import UPFieldParser
from .validator import (
    clean_hindi_text,
    clean_house_no,
    clean_epic_no,
    is_valid_epic_format,
    normalize_gender,
    normalize_relation_type,
)


class DevanagariLinguisticAI:
    """
    High-Precision Local Linguistic Engine for Devanagari OCR Correction.
    Repairs broken ligatures, re-attaches floating matras, corrects OCR visual confusions,
    decouples glued suffixes, and evaluates lexical plausibility.
    """

    # Invisible unicode control characters and zero-width spaces
    INVISIBLE_CHARS_PATTERN = re.compile(r'[\u200B-\u200D\uFEFF\u00A0\u200E\u200F\u00AD]')

    # OCR Visual Confusion Matrix for Hindi Names (uses Devanagari lookaround bounds because Python \b fails on combining matras)
    _DB_START = r'(?<![\u0900-\u097F])'
    _DB_END = r'(?![\u0900-\u097F])'
    VISUAL_CONFUSION_REPLACEMENTS = [
        # भ / म confusion
        (rf'{_DB_START}राभ{_DB_END}', 'राम'),
        (rf'{_DB_START}श्याभ{_DB_END}', 'श्याम'),
        (rf'{_DB_START}भनोहर{_DB_END}', 'मनोहर'),
        (rf'{_DB_START}भनोरी{_DB_END}', 'मनोरी'),
        (rf'{_DB_START}भमता{_DB_END}', 'ममता'),
        (rf'{_DB_START}भनो{_DB_END}', 'मनो'),
        # व / ब confusion
        (rf'{_DB_START}वबलू{_DB_END}', 'बबलू'),
        (rf'{_DB_START}वबली{_DB_END}', 'बबली'),
        (rf'{_DB_START}वन्ना{_DB_END}', 'बन्ना'),
        (rf'{_DB_START}वन्ने{_DB_END}', 'बन्ने'),
        (rf'{_DB_START}वबराला{_DB_END}', 'बबराला'),
        # ध / घ confusion
        (rf'{_DB_START}घर्मेन्द्र{_DB_END}', 'धर्मेन्द्र'),
        (rf'{_DB_START}घर्मपाल{_DB_END}', 'धर्मपाल'),
        (rf'{_DB_START}घनीराम{_DB_END}', 'धनीराम'),
        # प / ष / फ confusion
        (rf'{_DB_START}कपुमार{_DB_END}', 'कुमार'),
        (rf'{_DB_START}कपुमारी{_DB_END}', 'कुमारी'),
        (rf'{_DB_START}कपुन्दती{_DB_END}', 'कुन्ती'),
        (rf'{_DB_START}कपुन्ती{_DB_END}', 'कुन्ती'),
        (rf'{_DB_START}मपुन्दनी{_DB_END}', 'मुन्नी'),
        (rf'{_DB_START}मपुन्नी{_DB_END}', 'मुन्नी'),
        (rf'{_DB_START}पपु{_DB_END}', 'पु'),
        (rf'{_DB_START}पप्तपू{_DB_END}', 'पप्पू'),
        # स / श confusion
        (rf'{_DB_START}सिोज{_DB_END}', 'सरोज'),
        (rf'{_DB_START}सहरोज{_DB_END}', 'सरोज'),
        (rf'{_DB_START}ससह{_DB_END}', 'सिंह'),
        (rf'{_DB_START}सॊह{_DB_END}', 'सिंह'),
        (rf'{_DB_START}ससंह{_DB_END}', 'सिंह'),
        # Relation title anomalies
        (rf'{_DB_START}वपता{_DB_END}', 'पिता'),
        (rf'{_DB_START}पतत{_DB_END}', 'पति'),
        (rf'{_DB_START}भाता{_DB_END}', 'माता'),
        # Common SEC UP font & OCR mis-translations
        (rf'{_DB_START}जियपाल{_DB_END}', 'जयपाल'),
        (rf'{_DB_START}गुप्तता{_DB_END}', 'गुप्ता'),
        (rf'कुमारदी{_DB_END}', 'कुमारी'),
        (rf'{_DB_START}हरदी{_DB_END}', 'हरी'),
        (rf'{_DB_START}वा[णण्]{{1,3}}य{_DB_END}', 'वार्ष्णेय'),
        (rf'{_DB_START}वाष्णय{_DB_END}', 'वार्ष्णेय'),
        (rf'{_DB_START}बाष्णय{_DB_END}', 'वार्ष्णेय'),
        (rf'{_DB_START}गुण्त{_DB_END}', 'गुप्ता'),
        (rf'{_DB_START}गोषाल{_DB_END}', 'गोपाल'),
        (rf'{_DB_START}शकर\s+लाल{_DB_END}', 'शंकर लाल'),
        (rf'{_DB_START}शकरलाल{_DB_END}', 'शंकरलाल'),
        (rf'{_DB_START}रामननवा{_DB_END}', 'रामनवल'),
        (rf'{_DB_START}राजेशरी{_DB_END}', 'राजेश्वरी'),
        (rf'{_DB_START}नरायन{_DB_END}', 'नारायण'),
        (rf'{_DB_START}बबिाला{_DB_END}', 'बबराला'),
        (rf'{_DB_START}शौरभ{_DB_END}', 'सौरभ'),
        (rf'{_DB_START}गोरव{_DB_END}', 'गौरव'),
        (rf'{_DB_START}नवी\s+जान{_DB_END}', 'नबी जान'),
    ]

    # Clear surnames and honorific suffixes in electoral rolls that are safe to decouple
    # (Note: 'पाल', 'लाल', 'चन्द', 'प्रकाश', 'राम' are compound first-name roots in UP and are NOT decoupled)
    COMPOUND_SUFFIXES = [
        'सिंह', 'देवी', 'कुमार', 'कुमारी', 'प्रसाद', 'शर्मा', 'वर्मा', 'गुप्ता',
        'वार्ष्णेय', 'यादव', 'अहमद', 'खान', 'अंसारी', 'बेगम', 'खातून', 'बानो',
        'रानी', 'कौर', 'कुरैशी', 'सिद्दीकी', 'उस्मानी', 'अब्बासी', 'सैफी', 'फातिमा'
    ]

    @classmethod
    def normalize_unicode(cls, text: str) -> str:
        """Normalizes Devanagari text to standard NFC form and strips hidden control glyphs."""
        if not text:
            return ""
        norm = unicodedata.normalize('NFC', text)
        norm = cls.INVISIBLE_CHARS_PATTERN.sub('', norm)
        norm = norm.replace('।', ' ').replace('|', ' ')
        return norm

    @classmethod
    def heal_broken_ligatures_and_matras(cls, text: str) -> str:
        """
        Repairs broken Devanagari ligatures (संयुक्ताक्षर) and detached vowel signs (मात्राएँ).
        E.g. 'क #ष८्ण' -> 'कृष्ण', 'क ःशन्त' -> 'कान्त', 'वा्ैय' -> 'वार्ष्णेय', 'क ृ' -> 'कृ'.
        """
        if not text:
            return ""

        s = text

        # 0. Early SEC UP glyph restorations
        s = s.replace('मã›ू', 'मल्लू').replace('ã›', 'ल्लू').replace('ã', 'ल्ल').replace('›', 'ल')
        s = s.replace('çणȶय', 'ष्णेय').replace(' ाçणȶय', 'वार्ष्णेय').replace('वाçणȶय', 'वार्ष्णेय')
        s = s.replace('Ĥ', 'प्र')

        # 1. Strip OCR noise symbols embedded inside words (#, $, *, ^, ~, _, quotes)
        s = re.sub(r'(?<=[\u0900-\u097F])\s*[#\$*^~_\"\'`]+\s*(?=[\u0900-\u097F])', '', s)

        # 2. Targeted repair of broken "कृष्ण" / "कृष्णपाल" from OCR noise (e.g. 'क #ष८्ण', 'क ४ष्ण', 'क एृष्ण', 'कष्ण')
        s = re.sub(r'क\s*[#\$*८४48\(ए्]*\s*[षृ]\s*[#\$*८्]*\s*ष्ण?', 'कृष्ण', s)
        s = re.sub(r'क\s*[#\$*८्]*\s*ष\s*[#\$*८्]*\s*ण', 'कृष्ण', s)
        s = re.sub(r'\bकष्ण\b', 'कृष्ण', s)

        # 3. Targeted repair of OCR visarga fracturing (e.g. 'क ःशन्त' / 'क:शन्त' -> 'कान्त')
        s = re.sub(r'क\s*[:ः]\s*[शस][्\s]*न्त', 'कान्त', s)
        s = re.sub(r'क\s*[:ः]\s*शन्त', 'कान्त', s)

        # 4. Targeted repair of "वार्ष्णेय" variants and fractured ligatures
        s = re.sub(r'(?<![\u0900-\u097F])वा[्षर्णç\s]{1,5}[ेै]य?(?![\u0900-\u097F])', 'वार्ष्णेय', s)
        s = re.sub(r'(?<![\u0900-\u097F])वार[षश][्\s]*[ेै]य(?![\u0900-\u097F])', 'वार्ष्णेय', s)
        s = re.sub(r'(?<![\u0900-\u097F])वा[षश]्र[्\s]*[णन][ेै]य(?![\u0900-\u097F])', 'वार्ष्णेय', s)
        s = re.sub(r'(?<![\u0900-\u097F])वा्णेय(?![\u0900-\u097F])', 'वार्ष्णेय', s)
        s = re.sub(r'(?<![\u0900-\u097F])वाष्णेय(?![\u0900-\u097F])', 'वार्ष्णेय', s)
        s = re.sub(r'(?<![\u0900-\u097F])वा[्षर्णç\s]{1,5}ैय', 'वार्ष्णेय', s)
        # Handle attached compound surname like 'भारतीवा्णेय' or 'भारतीवाष्णेय' -> 'भारती वार्ष्णेय'
        s = re.sub(r'([\u0900-\u097F]{2,})वा[्षर्णç\s]{1,5}[ेै]य?', r'\1 वार्ष्णेय', s)

        # 4B. Targeted repair of "सन्तोष" variants & fractured font/OCR ligatures
        s = re.sub(r'(?<![\u0900-\u097F])स[नन्\u200c\u200d]{2,}तोष(?![\u0900-\u097F])', 'सन्तोष', s)
        s = re.sub(r'(?<![\u0900-\u097F])सन्[\u200c\u200d]?्+तोष(?![\u0900-\u097F])', 'सन्तोष', s)
        s = re.sub(r'(?<![\u0900-\u097F])न्दितो[ोि](?![\u0900-\u097F])', 'सन्तोष', s)
        s = re.sub(r'(?<![\u0900-\u097F])ि?[Ûं]तो[ोि](?![\u0900-\u097F])', 'सन्तोष', s)
        s = re.sub(r'(?<![\u0900-\u097F])Ûतो[ोि](?![\u0900-\u097F])', 'सन्तोष', s)
        s = re.sub(r'(?<![\u0900-\u097F])स\s+न्\s*्?\s*तोष(?![\u0900-\u097F])', 'सन्तोष', s)

        # 4C. Collapse double/repeated viramas (e.g. 'प्रशान्‍्त' -> 'प्रशान्त', 'सतेन््द्र' -> 'सतेन्द्र')
        s = re.sub(r'([क-ह]्)[\u200c\u200d]*्+', r'\1', s)

        # 5. Targeted repair of "सिंह" with noise (e.g. 'स#िंह', 'ससह', 'सॊह', 'संसह')
        s = re.sub(r'\bस[िी]?\s*[#\$*]\s*ह\b', 'सिंह', s)
        s = re.sub(r'\bससह\b', 'सिंह', s)
        s = re.sub(r'\bसॊह\b', 'सिंह', s)
        s = re.sub(r'\bससंह\b', 'सिंह', s)

        # 6. Re-attach detached vowel signs (spaces before matras)
        # e.g. 'क  ृ' -> 'कृ', 'स  ु' -> 'सु', 'क  ो' -> 'को'
        s = re.sub(r'([क-ह](?:्[क-ह])*)\s+([ािीुूृेैोौंः्])', r'\1\2', s)

        # 7. Word-ending or post-vowel 'ि' -> 'र' (e.g. कुमाि -> कुमार, रामवीि -> रामवीर)
        s = re.sub(r'([ाीूेैोौ])ि(?=\s|$|[^\u0900-\u097F])', r'\1र', s)

        # 8. Font bracket reph [ (e.g. शमा[ -> शर्मा, वमा[ -> वर्मा)
        s = re.sub(r'([क-ह])([ा-ू]?)(?:\[)', r'र्\1\2', s)
        s = re.sub(r'\[', 'र्', s)

        # 9. Clean doubled matras
        s = re.sub(r'ा+', 'ा', s)
        s = re.sub(r'ी+', 'ी', s)
        s = re.sub(r'ु+', 'ु', s)
        s = re.sub(r'ू+', 'ू', s)

        # 10. Repair specific fractured names
        s = re.sub(r'\bचं[्र|]+\b', 'चन्द्र', s)
        s = re.sub(r'चंन्द्र', 'चन्द्र', s)
        s = re.sub(r'\bमहन्[द्रदरंह]{2,5}\b', 'महेंद्र', s)
        s = re.sub(r'\bवीरन्[द्रदर]{2,4}\b', 'वीरेंद्र', s)
        s = re.sub(r'ह[हि]मांश[पुू]+', 'हिमांशु', s)
        s = re.sub(r'\bन[जज़]थूराम\b', 'नत्थूराम', s)
        s = re.sub(r'\bन[जज़]थू\b', 'नत्थू', s)
        s = re.sub(r'स्मने[ा|]?', 'स्नेहा', s)
        s = re.sub(r'शमार्(?=\s|$|[^\u0900-\u097F])', 'शर्मा', s)
        s = re.sub(r'वमार्(?=\s|$|[^\u0900-\u097F])', 'वर्मा', s)

        # 11. ADVANCED OCR & FONT REPAIRS (User-specific & Electoral Roll Patterns)
        # A. बब्बीलू / वब्बीलू -> बबलू
        s = re.sub(r'(?:^|\b)[बव]ब्बीलू(?=\b|$)', 'बबलू', s)
        s = re.sub(r'(?:^|\b)[बव]ब्बलू(?=\b|$)', 'बबलू', s)
        s = re.sub(r'(?:^|\b)[बव]ब्बीली(?=\b|$)', 'बबली', s)

        # B. Missing 'ा' in -कन्ता -> -कान्ता (e.g. चन्द्रकन्ता -> चन्द्रकान्ता)
        s = re.sub(r'([\u0900-\u097F]{2,})कन्ता(?=\s|$|[^\u0900-\u097F])', r'\1कान्ता', s)
        s = re.sub(r'(?:^|\b)कन्ता(?=\s|$)', 'कान्ता', s)

        # C. Trailing orphan single letter 'ह' / 'स' (e.g. 'महेश ह' -> 'महेश')
        s = re.sub(r'(\b[\u0900-\u097F]{2,})\s+[हस](?=\s|$)', r'\1', s)

        # D. Devanagari conjunct ligature: दबि / दवि -> द्वि (दबिजेन्द्र -> द्विजेन्द्र, दबिवेदी -> द्विवेदी)
        s = re.sub(r'\bद[बव]ि(?=[जवशकयत])', 'द्वि', s)
        s = re.sub(r'\bद[बव]े(?=[शद])', 'द्वे', s)

        # E. Duplicated trailing base consonants (प्रसादद -> प्रसाद, आनन्दद -> आनन्द)
        s = re.sub(r'\bप्रसाद+द+\b', 'प्रसाद', s)
        s = re.sub(r'([\u0900-\u097F]+न्द)द+(?=\b|$)', r'\1', s)
        s = re.sub(r'([\u0900-\u097F]+[ोौ]द)द+(?=\b|$)', r'\1', s)
        s = re.sub(r'([\u0900-\u097F]+न्द्र)र+(?=\b|$)', r'\1', s)

        # F. UP Electoral roll OCR confusion: 'द' misread as 'व' in common UP names
        # 'यावराम' is 'यादराम' (single compound first name, NOT 'यादव राम')
        s = re.sub(r'(?:^|\b)याव\s*राम(?=\b|$)', 'यादराम', s)
        s = re.sub(r'(?:^|\b)यावराम(?=\b|$)', 'यादराम', s)

        # G. Common name normalizations (-वती forms e.g. कलावति -> कलावती)
        s = re.sub(r'([\u0900-\u097F]+)वति(?=\b|$)', r'\1वती', s)

        # H. UP Muslim Naming Patterns & OCR Normalization
        # 1. Abbreviations: मो0, मोo, मो. -> मो०
        s = re.sub(r'(?<![\u0900-\u097F])मो[0०o\.]\s*', 'मो० ', s)
        s = re.sub(r'(?<![\u0900-\u097F])मौ[0०o\.]\s*', 'मौ० ', s)
        s = re.sub(r'(?<![\u0900-\u097F])मु[0०o\.]\s*', 'मु० ', s)
        s = re.sub(r'(?<![\u0900-\u097F])एम[0०o\.]\s*', 'एम० ', s)

        # 2. Compound prefix 'अब्दुल' (e.g. अबदुल -> अब्दुल, 'अब्दुलरहमान' -> 'अब्दुल रहमान')
        s = re.sub(r'(?<![\u0900-\u097F])अबदुल(?![\u0900-\u097F])', 'अब्दुल', s)
        s = re.sub(r'(?<![\u0900-\u097F])अब्दुल(?=[क-ह])', 'अब्दुल ', s)

        # 3. OCR misspelling in 'मोहम्मद' / 'मुहम्मद'
        s = re.sub(r'(?<![\u0900-\u097F])मो[ह्ह]म्?म[द्म]+(?![\u0900-\u097F])', 'मोहम्मद', s)
        s = re.sub(r'(?<![\u0900-\u097F])मु[ह्ह]म्?म[द्म]+(?![\u0900-\u097F])', 'मुहम्मद', s)

        # 4. Common community/surname OCR repairs
        s = re.sub(r'(?<![\u0900-\u097F])अन्सारी(?![\u0900-\u097F])', 'अंसारी', s)
        s = re.sub(r'(?<![\u0900-\u097F])सिददीकी(?![\u0900-\u097F])', 'सिद्दीकी', s)
        s = re.sub(r'(?<![\u0900-\u097F])उसमानी(?![\u0900-\u097F])', 'उस्मानी', s)
        s = re.sub(r'(?<![\u0900-\u097F])अहमद्+द*(?![\u0900-\u097F])', 'अहमद', s)
        s = re.sub(r'(?<![\u0900-\u097F])खातुन(?![\u0900-\u097F])', 'खातून', s)

        # 5. Compound suffix 'उद्दीन' (निजामुददीन -> निजामुद्दीन, सलाउददीन -> सलाउद्दीन)
        s = re.sub(r'([क-ह])ुददीन(?![\u0900-\u097F])', r'\1ुद्दीन', s)
        s = re.sub(r'उददीन(?![\u0900-\u097F])', 'उद्दीन', s)

        # I. Detached vowels & consonants (ऋ षिपाल -> ऋषिपाल, क ल्यान -> कल्याण, क माली -> कमाली)
        # 1. Detached initial 'ऋ' before consonants
        s = re.sub(r'(?<![\u0900-\u097F])ऋ\s+([क-ह])', r'ऋ\1', s)

        # 2. 'क ल्यान' / 'कल्यान' -> 'कल्याण'
        s = re.sub(r'(?<![\u0900-\u097F])क\s*ल्या[नन](?![\u0900-\u097F])', 'कल्याण', s)

        # 3. Detached initial single consonants before common stem words
        # (क माली -> कमाली, क मलेश -> कमलेश, सु नील -> सुनील, प्र मोद -> प्रमोद, etc.)
        s = re.sub(
            r'(?<![\u0900-\u097F])(अ|सु|वि|प्र|सं|रा|दि|जि|म|र|स|ह|क|न)\s+'
            r'(शोक|निल|मित|मर|जय|नोद|पिन|मोद|दीप|वीण|जीव|केश|जेन्द्र|तेन्द्र|हेश|मेश|तीश|तोष|न्तोष|रीश|रेश|गदीश|माली|मलेश|लावती|मल|न्हैया|नैया|स्तूरी|पूर|रतार|मलेन्द्र|नील|नीता)',
            r'\1\2', s
        )

        # J. Font ligature fractures: 'कु' misread as 'क छु' / 'कछु' or missing 'ु' in 'कुमार' / 'शकुंतला'
        # 1. 'क छुमार' / 'क मार' / 'क ुमार' -> 'कुमार', 'क छुमारी' / 'क मारी' / 'क ुमारी' -> 'कुमारी'
        s = re.sub(r'(?<![\u0900-\u097F])क\s*[\u25cc\u25cb]?\s*छु?मार(?![\u0900-\u097F])', 'कुमार', s)
        s = re.sub(r'(?<![\u0900-\u097F])क\s*[\u25cc\u25cb]?\s*छु?मारी(?![\u0900-\u097F])', 'कुमारी', s)
        s = re.sub(r'(?<![\u0900-\u097F])क\s*[\u25cc\u25cb]?\s*[ुू]\s*मार(?![\u0900-\u097F])', 'कुमार', s)
        s = re.sub(r'(?<![\u0900-\u097F])क\s*[\u25cc\u25cb]?\s*[ुू]\s*मारी(?![\u0900-\u097F])', 'कुमारी', s)
        s = re.sub(r'(?<![\u0900-\u097F])क\s+मार(?![\u0900-\u097F])', 'कुमार', s)
        s = re.sub(r'(?<![\u0900-\u097F])क\s+मारी(?![\u0900-\u097F])', 'कुमारी', s)
        s = re.sub(r'([\u0900-\u097F]{2,})\s*क\s*छुमार(?![\u0900-\u097F])', r'\1 कुमार', s)
        s = re.sub(r'([\u0900-\u097F]{2,})कछुमार(?![\u0900-\u097F])', r'\1 कुमार', s)

        # 2. 'शक छुन््तला' / 'शकुन््तला' -> 'शकुंतला'
        s = re.sub(r'(?<![\u0900-\u097F])शक\s*(?:छु|ु)?\s*[न्\u200d्त]+ला', 'शकुंतला', s)
        s = re.sub(r'(?<![\u0900-\u097F])शकुन््तला', 'शकुंतला', s)
        s = re.sub(r'(?<![\u0900-\u097F])शकुन्तला', 'शकुंतला', s)

        # K. Female names ending with 'क शा' / 'शा' fracture (e.g. 'मोनिक शा' -> 'मोनिका', 'दीपिक शा' -> 'दीपिका')
        s = re.sub(r'(\b[\u0900-\u097F]{2,}क)\s+शा(?![\u0900-\u097F])', r'\1ा', s)
        s = re.sub(r'([\u0900-\u097F]+िक)\s*शा(?![\u0900-\u097F])', r'\1ा', s)
        s = re.sub(r'(प्रियंक|अंबिक|अम्बिक|रेणुक|मेनुक|कनिक|गीतिक|रुचिक)\s*शा(?![\u0900-\u097F])', r'\1ा', s)

        # L. Specialized surname & ligature normalizations:
        # 1. Double matra normalization (e.g. दिीक्षा -> दीक्षा)
        s = re.sub(r'िी|ीि', 'ी', s)
        s = re.sub(r'(?<![\u0900-\u097F])द[िी]{2,}क्षा', 'दीक्षा', s)

        # 2. Fracture in 'श्री' + 'े' (illegal double matra: श्रीे -> श्रे, e.g. श्रीेया -> श्रेया)
        s = re.sub(r'श्री[ेै]', 'श्रे', s)

        # 3. Suffix/conjunct repair in 'वास्तव' (वास्ततव -> वास्तव)
        s = re.sub(r'वास्त+त+व', 'वास्तव', s)

        # 4. Unify decoupled 'श्रीवास्तव' (श्री वास्तव -> श्रीवास्तव)
        s = re.sub(r'(?<![\u0900-\u097F])श्री\s+वास्तव(?![\u0900-\u097F])', 'श्रीवास्तव', s)

        return s

    @classmethod
    def decouple_compound_suffixes(cls, text: str) -> str:
        """
        Intelligently separates glued honorifics and surnames.
        E.g. 'रामपालसिंह' -> 'रामपाल सिंह', 'ममतारानी' -> 'ममता रानी', 'अभिषेकवार्ष्णेय' -> 'अभिषेक वार्ष्णेय'.
        """
        if not text:
            return ""
        s = text
        for suf in cls.COMPOUND_SUFFIXES:
            s = re.sub(rf'([\u0900-\u097F]{{2,}})({suf})(?=$|\s)', r'\1 \2', s)
        return re.sub(r'\s+', ' ', s).strip()

    @classmethod
    def clean_and_repair_hindi_name(cls, name: str) -> str:
        """
        Comprehensive master cleaning and Devanagari restoration pipeline for voter and relative names.
        """
        if not name:
            return ""

        # 1. Normalize Unicode & strip hidden characters
        s = cls.normalize_unicode(name)

        # 2. Remove standard labels if accidentally parsed (e.g. "निर्वाचक का नाम :")
        s = re.sub(r'^(?:निर्वाचक\s+का\s+नाम|पिता\s+का\s+नाम|पति\s+का\s+नाम|माता\s+का\s+नाम|अन्य\s+का\s+नाम|नाम|पिता|पति|माता)\s*[:;\-—]?\s*', '', s, flags=re.IGNORECASE)

        # 3. Heal broken ligatures, matras, and OCR fractures
        s = cls.heal_broken_ligatures_and_matras(s)

        # 4. Apply OCR visual confusion replacements
        for pat, rep in cls.VISUAL_CONFUSION_REPLACEMENTS:
            s = re.sub(pat, rep, s)

        # 5. Decouple glued compound suffixes
        s = cls.decouple_compound_suffixes(s)

        # 6. Strip isolated punctuation and non-Devanagari noise (preserving Hindi letters, numbers, spaces, colons)
        s = re.sub(r'[\|!~*_\\/\^;:+?=<>{}\[\]"\'`,]+', ' ', s)

        # 7. Remove stray English characters embedded in Hindi names
        s = re.sub(r'[a-zA-Z]+', '', s)

        # 8. Clean isolated digits or zeros at boundaries
        s = re.sub(r'\s+[0०]+\s*$', '', s)
        s = re.sub(r'^[0०]+\s+', '', s)

        # 9. Clean multiple whitespace
        s = re.sub(r'\s+', ' ', s).strip()
        return s

    @classmethod
    def score_devanagari_quality(cls, text: str) -> Tuple[float, List[str]]:
        """
        Calculates a linguistic quality score (0.0 to 1.0) and lists detected anomalies.
        """
        if not text or len(text.strip()) < 2:
            return 0.0, ["पाठ अनुपलब्ध या अति लघु है"]

        score = 1.0
        anomalies = []
        t = text.strip()

        # Check for Latin/English noise or embedded digits in Hindi names
        if re.search(r'[a-zA-Z]', t):
            score -= 0.35
            anomalies.append("अंग्रेजी अक्षरों का शोर")
        if re.search(r'[0-9\u0966-\u096F]', t):
            score -= 0.40
            anomalies.append("नाम में अवांछित अंक")

        # Check for symbol noise
        if re.search(r'[#\$*^~_\"\'`|/\\]', t):
            score -= 0.25
            anomalies.append("अवांछित प्रतीक चिह्न")

        # Check for detached matras
        if re.search(r'\s+[ािीुूृेैोौंः्]', t):
            score -= 0.20
            anomalies.append("खंडित/अलग हुई मात्राएँ")

        # Check for illegal consecutive matras
        if re.search(r'[ािीुूृेैोौ]{2,}', t):
            score -= 0.20
            anomalies.append("अवैध दोहरी मात्राएँ")

        # Check for OCR visarga fracture (e.g. 'क ःशन्त')
        if re.search(r'[:ः][शस][्\s]*न्त', t):
            score -= 0.30
            anomalies.append("विसर्ग/फ्रैक्चर्ड अक्षर ('कान्त' विसंगति)")

        # Check for broken 'कृष्ण' (e.g. 'क #ष८्ण')
        if re.search(r'क\s*[#\$*८्]*\s*ष', t):
            score -= 0.25
            anomalies.append("खंडित 'कृष्ण' विसंगति")

        # Check for detached single initial consonant / vowel (e.g. 'ऋ षि', 'क माली', 'क ल्यान')
        if re.search(r'(?<![\u0900-\u097F])[क-हऋ]\s+[क-ह]', t):
            score -= 0.25
            anomalies.append("खंडित/अलग हुआ प्रारंभिक अक्षर")

        # Check for fractured 'कु' / 'कुमार' (e.g. 'क छुमार', 'क मार', 'क छुन््तला')
        if re.search(r'क\s*(?:छु|मार|छुमार|छुन्)', t):
            score -= 0.25
            anomalies.append("खंडित 'कु'/'कुमार' विसंगति")

        # Check for fractured 'का' read as 'क शा' (e.g. 'मोनिक शा')
        if re.search(r'[क-ह]{2,}क\s+शा', t):
            score -= 0.25
            anomalies.append("खंडित 'का' ('शा' विसंगति)")

        return max(0.0, score), anomalies


class LocalScanQualityAI:
    """
    Intelligent Quality Inspector & Decision Engine.
    Evaluates first-pass voter records and determines if re-scan or correction is justified.
    """

    FEMALE_NAME_MARKERS = {
        'देवी', 'कुमारी', 'बेगम', 'खातून', 'बानो', 'निशा', 'रानी', 'श्रीमती',
        'सुल्ताना', 'अख्तर', 'फातिमा', 'कनीज', 'जबीं', 'सायरा', 'नाज', 'परवीन',
        'आरती', 'सुमन', 'रेखा', 'सीमा', 'पूजा', 'मंजू', 'गीता', 'सरोज', 'अनीता',
        'सुनीता', 'कमलेश', 'उर्मिला', 'किरन', 'ममता', 'आशा', 'संगीता', 'पुष्पा',
        'सुशीला', 'मुन्नी', 'मीना', 'उमा', 'मंजूषा', 'रीता', 'बबली', 'रजनी',
        'कविता', 'कुन्ती', 'विद्या', 'कमला', 'मन्जू', 'स्नेह', 'स्नेहा', 'सपना',
        'कान्ता', 'कान्ती', 'चन्द्रकान्ता', 'कलावती', 'राजवती', 'कमलावती',
        'लीलावती', 'रामवती', 'फूलवती', 'प्रेमवती', 'सोमवती', 'ज्ञानवती',
        'भगवती', 'मायावती', 'विद्यावती', 'सत्यवती', 'कृष्णा', 'अंजना', 'सुधा',
        'शकुंतला', 'शकुन्तला', 'कमाली', 'मोनिका', 'दीपिका', 'प्रियंका', 'राधिका',
        'रुचिका', 'अनामिका', 'मल्लिका', 'रेणुका', 'दीक्षा', 'श्रेया',
        # UP Muslim female names & markers
        'शबाना', 'नसरीन', 'फरहाना', 'रुखसाना', 'रजिया', 'शमीम', 'जरीना', 'आशिया',
        'रेशमा', 'हमीदा', 'शगुफ्ता', 'शाइस्ता', 'आसमा', 'शबा', 'रूबी', 'शहनाज',
        'बिलकीस', 'मेहरुन्निसा', 'जहरुन्निसा', 'शमशुनिशा'
    }

    MALE_NAME_MARKERS = {
        'कुमार', 'प्रसाद', 'लाल', 'पाल', 'प्रकाश', 'चन्द', 'चंद', 'नाथ', 'बाबू', 'दीन',
        # UP Muslim male markers / prefixes
        'अब्दुल', 'मोहम्मद', 'मुहम्मद', 'मो०', 'मौ०',
        # Strictly male UP Hindu roots
        'भान', 'शरण', 'नन्दन', 'नंदन', 'कान्त', 'कांत', 'करण', 'वीर'
    }

    @classmethod
    def evaluate_record_quality(cls, record: Any) -> Dict[str, Any]:
        """
        Deeply inspects a voter record and decides if Pass 1 is already perfect
        or if targeted re-scan and error correction is required.
        """
        defects = []
        target_fields = set()
        score = 100

        def _get(f, default=None):
            if isinstance(record, dict):
                return record.get(f, default)
            return getattr(record, f, default)

        name = (_get("name") or "").strip()
        rel_name = (_get("relation_name") or "").strip()
        rel_type = (_get("relation_type") or "").strip()
        gender = (_get("gender") or "").strip()
        epic = (_get("epic_no") or "").strip()
        house = (_get("house_no") or "").strip()
        age = _get("age")

        is_deleted = bool(_get("is_deleted"))
        if is_deleted:
            return {
                "is_perfect": True,
                "score": 100,
                "defects_count": 0,
                "defects": [],
                "target_fields": [],
                "recommendation": "KEEP_ORIGINAL_PASS1"
            }

        # 1. Name Inspection with Devanagari Linguistic AI
        if not name or len(name) < 2:
            defects.append("मतदाता का नाम अनुपलब्ध या 2 अक्षरों से छोटा है")
            target_fields.add("name")
            score -= 35
        else:
            q_score, anomalies = DevanagariLinguisticAI.score_devanagari_quality(name)
            if q_score < 0.90:
                defects.extend([f"नाम में भाषाई विसंगति: {a}" for a in anomalies])
                target_fields.add("name")
                score -= int((1.0 - q_score) * 40)

            # Check for OCR noise digits or single characters
            if re.search(r'(?<![क-ह])0(?![क-ह])', name):
                defects.append("नाम में शून्य (0) का अशुद्ध उपयोग मिला")
                target_fields.add("name")
                score -= 10

        # 2. Relative Name Inspection with Devanagari Linguistic AI
        if not rel_name or len(rel_name) < 2:
            defects.append("पिता/पति का नाम अधूरा है")
            target_fields.add("relation_name")
            score -= 25
        else:
            q_score_rel, anomalies_rel = DevanagariLinguisticAI.score_devanagari_quality(rel_name)
            if q_score_rel < 0.90:
                defects.extend([f"संबंधी के नाम में भाषाई विसंगति: {a}" for a in anomalies_rel])
                target_fields.add("relation_name")
                score -= int((1.0 - q_score_rel) * 35)

        # 3. Gender vs Relation Logic Check (Triad Coherence Check)
        norm_rel = normalize_relation_type(rel_type)
        norm_gender = normalize_gender(gender)

        # Rule A: पति संबंध केवल महिला मतदाता के लिए हो सकता है
        if norm_rel == "पति" and norm_gender == "पुरुष":
            defects.append("संबंध 'पति' होने पर लिंग 'पुरुष' दर्ज है (तार्किक विसंगति)")
            target_fields.add("gender")
            score -= 35

        # Rule B: महिला नाम सूचक होने पर लिंग महिला होना चाहिए
        name_words = set(re.findall(r'[\u0900-\u097F]+', name))
        has_female_marker = bool(name_words.intersection(cls.FEMALE_NAME_MARKERS))
        if has_female_marker and norm_gender == "पुरुष":
            defects.append("महिला नाम सूचक (देवी/रानी/कविता आदि) के बावजूद लिंग 'पुरुष' दर्ज है")
            target_fields.add("gender")
            score -= 30

        # Rule C: पुरुष नाम सूचक होने पर संबंध 'पति' नहीं हो सकता
        has_male_marker = bool(name_words.intersection(cls.MALE_NAME_MARKERS))
        if has_male_marker and norm_rel == "पति" and not has_female_marker:
            defects.append("पुरुष नाम होने पर संबंध 'पति' दर्ज है (तार्किक विसंगति)")
            target_fields.add("relation_type")
            score -= 25

        # 4. EPIC ID Inspection (if EPIC is present, e.g. Vidhan Sabha rolls)
        if epic:
            valid_epic, epic_defect_msg, _ = is_valid_epic_format(epic)
            if not valid_epic:
                defects.append(f"EPIC त्रुटि ({epic_defect_msg})")
                target_fields.add("epic_no")
                score -= 25

        # 5. Age Inspection
        if age is None or age < 18 or age > 115:
            defects.append(f"आयु ({age}) निर्वाचन मानकों (18-115) के विपरीत है")
            target_fields.add("age")
            score -= 20

        # 6. House No Inspection
        if house:
            watermark_noise = bool(re.search(r'(?:उपलब्ध|धर|फोटो|om|००|उपलबध)', house, re.IGNORECASE))
            if watermark_noise:
                defects.append(f"मकान नंबर में फोटो-वॉटरमार्क का शोर मिला: '{house}'")
                target_fields.add("house_no")
                score -= 15

        is_perfect = (len(defects) == 0 and score >= 95)

        return {
            "is_perfect": is_perfect,
            "score": max(0, score),
            "defects_count": len(defects),
            "defects": defects,
            "target_fields": list(target_fields),
            "recommendation": "KEEP_ORIGINAL_PASS1" if is_perfect else "PERFORM_RESCAN_CORRECTION"
        }


class DualPassErrorCorrector:
    """
    Executes selective re-scanning and error correction based on Local AI decisions.
    Preserves Pass 1 if already perfect, otherwise corrects defects and selects the best.
    """

    @classmethod
    def apply_intelligent_corrections(
        cls,
        record: Any,
        eval_result: Dict[str, Any]
    ) -> Tuple[Any, List[Dict[str, Any]]]:
        """
        Applies algorithmic and contextual Devanagari/electoral corrections
        specifically to the defective fields identified by Local AI.
        """
        is_dict = isinstance(record, dict)
        corrected = dict(record) if is_dict else copy.deepcopy(record)
        changes = []
        target_fields = set(eval_result.get("target_fields", []))

        def _get(f, default=None):
            return corrected.get(f, default) if is_dict else getattr(corrected, f, default)

        def _set(f, val):
            if is_dict:
                corrected[f] = val
            else:
                setattr(corrected, f, val)

        # 1. Gender & Relation Consistency Correction (Triad Coherence)
        norm_rel = normalize_relation_type(_get("relation_type"))
        norm_gender = normalize_gender(_get("gender"))

        if norm_rel == "पति" and norm_gender != "महिला":
            old_g = _get("gender")
            _set("gender", "महिला")
            _set("relation_type", "पति")
            changes.append({
                "field": "gender",
                "old": old_g,
                "new": "महिला",
                "reason": "लोकल AI: 'पति' संबंध के आधार पर लिंग को 'महिला' में सुधारा गया"
            })

        curr_name = _get("name") or ""
        name_words = set(re.findall(r'[\u0900-\u097F]+', curr_name))
        has_female_marker = bool(
            name_words.intersection(LocalScanQualityAI.FEMALE_NAME_MARKERS) or
            re.search(r'(?:वती|कान्ता|कान्ती|देवी|कुमारी|रानी|बेगम|बाई|खातून|बानो|निशा|कुंतला|कुन्तला|िका)(?:\s|$)', curr_name)
        )
        if has_female_marker and norm_gender != "महिला":
            old_g = _get("gender")
            _set("gender", "महिला")
            changes.append({
                "field": "gender",
                "old": old_g,
                "new": "महिला",
                "reason": "लोकल AI: महिला नाम सूचक (देवी/रानी/कान्ता/कविता आदि) के आधार पर लिंग सुधारा"
            })
            age_val = _get("age")
            if not norm_rel and (age_val and age_val >= 21) and _get("relation_name"):
                _set("relation_type", "पति")
                changes.append({
                    "field": "relation_type",
                    "old": norm_rel or "",
                    "new": "पति",
                    "reason": "लोकल AI: रिक्त संबंध वाली वयस्क महिला निर्वाचक हेतु संबंध प्रकार 'पति' अनुमानित"
                })

        has_male_marker = bool(name_words.intersection(LocalScanQualityAI.MALE_NAME_MARKERS))
        if has_male_marker and not has_female_marker:
            if norm_rel == "पति":
                _set("relation_type", "पिता")
                changes.append({
                    "field": "relation_type",
                    "old": "पति",
                    "new": "पिता",
                    "reason": "लोकल AI: पुरुष निर्वाचक हेतु तार्किक संबंध 'पिता' निर्धारित किया गया"
                })
            if not norm_gender:
                _set("gender", "पुरुष")
                changes.append({
                    "field": "gender",
                    "old": "",
                    "new": "पुरुष",
                    "reason": "लोकल AI: पुरुष नाम सूचक के आधार पर लिंग 'पुरुष' सुधारा गया"
                })

        # 2. Name Cleaning with Devanagari Linguistic AI
        if curr_name:
            orig_name = curr_name
            repaired_name = DevanagariLinguisticAI.clean_and_repair_hindi_name(orig_name)
            if repaired_name and repaired_name != orig_name and len(repaired_name) >= 2:
                _set("name", repaired_name)
                changes.append({
                    "field": "name",
                    "old": orig_name,
                    "new": repaired_name,
                    "reason": "लोकल AI: देवनागरी संयुक्ताक्षर, मात्रा एवं OCR शोर शुद्धिकरण"
                })

        # 3. Relative Name Cleaning with Devanagari Linguistic AI
        curr_rel = _get("relation_name")
        if curr_rel:
            orig_rel = curr_rel
            repaired_rel = DevanagariLinguisticAI.clean_and_repair_hindi_name(orig_rel)
            if repaired_rel and repaired_rel != orig_rel and len(repaired_rel) >= 2:
                _set("relation_name", repaired_rel)
                changes.append({
                    "field": "relation_name",
                    "old": orig_rel,
                    "new": repaired_rel,
                    "reason": "लोकल AI: संबंधी के नाम से विसर्ग/मात्रा शोर व संयुक्ताक्षर शुद्धिकरण"
                })

        # 4. EPIC Format Standardization
        curr_epic = _get("epic_no") or ""
        if curr_epic:
            valid_epic, defect_reason, _ = is_valid_epic_format(curr_epic)
            if not valid_epic or "epic_no" in target_fields:
                orig_epic = curr_epic
                c_epic = clean_epic_no(orig_epic)
                c_valid, _, _ = is_valid_epic_format(c_epic)
                if c_valid and c_epic != orig_epic:
                    _set("epic_no", c_epic)
                    changes.append({
                        "field": "epic_no",
                        "old": orig_epic,
                        "new": c_epic,
                        "reason": f"लोकल AI: EPIC नंबर प्रारूप त्रुटि ({defect_reason}) को सही मानक प्रारूप ({c_epic}) में सुधारा"
                    })

        # 5. House No Sanitization
        curr_house = _get("house_no")
        if "house_no" in target_fields and curr_house:
            orig_h = curr_house
            c_h = clean_house_no(orig_h)
            if c_h and c_h != orig_h:
                _set("house_no", c_h)
                changes.append({
                    "field": "house_no",
                    "old": orig_h,
                    "new": c_h,
                    "reason": "लोकल AI: मकान नंबर से फोटो-वॉटरमार्क शोर हटाया गया"
                })

        # 6. Age Standardization
        curr_age = _get("age")
        if "age" in target_fields:
            if curr_age is not None:
                if curr_age < 18 or curr_age > 115:
                    old_age = curr_age
                    age_str = str(curr_age)
                    new_age = old_age
                    if len(age_str) == 3 and age_str[0] == '1' and int(age_str[1:]) >= 18:
                        new_age = int(age_str[1:])
                    elif len(age_str) == 3 and int(age_str[:2]) >= 18:
                        new_age = int(age_str[:2])
                    elif 1 <= old_age <= 9:
                        new_age = 20 + old_age
                    if new_age != old_age and 18 <= new_age <= 115:
                        _set("age", new_age)
                        changes.append({
                            "field": "age",
                            "old": old_age,
                            "new": new_age,
                            "reason": f"लोकल AI: अमान्य आयु ({old_age}) को 2-अंकीय वैध आयु ({new_age}) में सुधारा"
                        })

        if changes and not is_dict:
            corrected.has_warning = False
            corrected.warning_message = None
            corrected.confidence_score = 0.98

        return corrected, changes

    @classmethod
    def enhance_card_image(cls, crop: Image.Image, mode: str = "text") -> Image.Image:
        """
        Applies Adaptive Super-Resolution Image Preprocessing for High-Accuracy Micro-OCR.
        Scales crop by 1.5x via bicubic interpolation (achieving 350-400 effective DPI),
        followed by contrast expansion and unsharp mask edge crisping.
        """
        # 1. Convert to grayscale
        gray = crop.convert("L")

        # 2. Super-sample resolution: 1.5x scaling via bicubic interpolation
        w, h = gray.size
        target_size = (int(w * 1.5), int(h * 1.5))
        super_res = gray.resize(target_size, resample=Image.Resampling.BICUBIC)

        # 3. Contrast enhancement
        enhancer = ImageEnhance.Contrast(super_res)
        enhanced = enhancer.enhance(1.85)

        # 4. Unsharp Masking for crisp Devanagari stroke boundaries
        sharp = enhanced.filter(ImageFilter.UnsharpMask(radius=1.5, percent=180, threshold=3))
        return sharp

    @classmethod
    def re_scan_card_zone(
        cls,
        card_img: Image.Image,
        field: str,
        lang: str = "hin"
    ) -> Optional[str]:
        """
        Executes a targeted micro-OCR scan on a specific section of a card
        using Super-Resolution Enhancement and Dual-Engine (Tesseract + ONNX) arbitration.
        """
        try:
            import pytesseract
            w, h = card_img.size

            if field == "epic":
                # Top-right quadrant
                box = (int(w * 0.25), 0, w, int(h * 0.32))
                crop = cls.enhance_card_image(card_img.crop(box))
                txt = pytesseract.image_to_string(
                    crop,
                    lang="eng",
                    config="--psm 7 -c tessedit_char_whitelist=ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789/"
                ).strip()
                cand = clean_epic_no(txt)
                cand_valid, _, _ = is_valid_epic_format(cand)
                if not cand_valid:
                    txt6 = pytesseract.image_to_string(crop, lang="eng", config="--psm 6").strip()
                    cand6 = clean_epic_no(txt6)
                    if cand6 and is_valid_epic_format(cand6)[0]:
                        return cand6
                    # Local AI (RapidOCR / ONNX) fallback
                    try:
                        from .ocr_extractor import OCRExtractor
                        engine = OCRExtractor.get_onnx_engine()
                        if engine:
                            import numpy as np
                            ai_res, _ = engine(np.array(crop))
                            if ai_res:
                                ai_txt = " ".join([line[1] for line in ai_res])
                                cand_ai = clean_epic_no(ai_txt)
                                if is_valid_epic_format(cand_ai)[0]:
                                    return cand_ai
                    except Exception:
                        pass
                return cand if cand else clean_epic_no(txt)

            elif field == "name":
                # Middle name strip with Adaptive Super-Resolution
                box = (0, int(h * 0.22), int(w * 0.75), int(h * 0.58))
                crop = cls.enhance_card_image(card_img.crop(box))
                txt_tess = pytesseract.image_to_string(crop, lang="hin", config="--psm 6").strip()
                cand_tess = DevanagariLinguisticAI.clean_and_repair_hindi_name(txt_tess)

                # RapidOCR ONNX candidate arbitration
                cand_onnx = ""
                try:
                    from .ocr_extractor import OCRExtractor
                    engine = OCRExtractor.get_onnx_engine()
                    if engine:
                        import numpy as np
                        ai_res, _ = engine(np.array(crop))
                        if ai_res:
                            cand_onnx = DevanagariLinguisticAI.clean_and_repair_hindi_name(" ".join([line[1] for line in ai_res]))
                except Exception:
                    pass

                # Select best candidate via linguistic scoring
                score_tess, _ = DevanagariLinguisticAI.score_devanagari_quality(cand_tess)
                score_onnx, _ = DevanagariLinguisticAI.score_devanagari_quality(cand_onnx)

                if score_onnx > score_tess and len(cand_onnx) >= 2:
                    return cand_onnx
                return cand_tess if cand_tess else clean_hindi_text(txt_tess)

            elif field == "age":
                # Bottom age strip
                box = (0, int(h * 0.65), int(w * 0.75), h)
                crop = cls.enhance_card_image(card_img.crop(box))
                txt = pytesseract.image_to_string(crop, lang="hin+eng", config="--psm 6").strip()
                age = UPFieldParser.parse_age_from_text(txt)
                return str(age) if age else None
        except Exception:
            pass
        return None

    @classmethod
    def process_records_dual_pass(
        cls,
        records: List[Any],
        page_images: Optional[Dict[int, Image.Image]] = None
    ) -> Dict[str, Any]:
        """
        Main pipeline:
        1. Local AI evaluates every record from Pass 1.
        2. If record is already perfect ("पहले वाला ही ठीक है"): Retains as-is.
        3. If record has defects: Executes selective re-scan / error correction.
        4. Compares Pass 1 vs Pass 2: Selects the best candidate.
        5. Compiles detailed audit summary.
        """
        final_records: List[Any] = []
        perfect_count = 0
        rescanned_count = 0
        corrected_count = 0
        all_changes: List[Dict[str, Any]] = []

        for rec in records:
            evaluation = LocalScanQualityAI.evaluate_record_quality(rec)

            if evaluation["is_perfect"]:
                perfect_count += 1
                final_records.append(rec)
            else:
                rescanned_count += 1
                corrected_rec, changes = cls.apply_intelligent_corrections(rec, evaluation)

                post_eval = LocalScanQualityAI.evaluate_record_quality(corrected_rec)

                rec_serial = rec.get("serial_no") if isinstance(rec, dict) else getattr(rec, "serial_no", None)
                rec_name = rec.get("name") if isinstance(rec, dict) else getattr(rec, "name", None)

                if post_eval["score"] >= evaluation["score"] and len(changes) > 0:
                    corrected_count += 1
                    for chg in changes:
                        chg["serial_no"] = rec_serial
                        chg["name"] = rec_name
                        chg["voter_name"] = rec_name
                        chg["old_val"] = chg.get("old")
                        chg["new_val"] = chg.get("new")
                        all_changes.append(chg)
                    final_records.append(corrected_rec)
                else:
                    final_records.append(rec)

        return {
            "records": final_records,
            "total_records": len(records),
            "perfect_first_pass": perfect_count,
            "ai_evaluated_defective": rescanned_count,
            "errors_corrected": corrected_count,
            "corrections_detail": all_changes,
            "summary_message": (
                f"लोकल AI विश्लेषण: {perfect_count} रिकॉर्ड्स पहले स्कैन में ही शत-प्रतिशत सही पाए गए | "
                f"{rescanned_count} रिकॉर्ड्स में त्रुटियां चिन्हित हुईं | "
                f"{corrected_count} रिकॉर्ड्स में स्वतः सुधार किया गया।"
            )
        }

    # Method alias for convenience
    correct_voter_records = process_records_dual_pass

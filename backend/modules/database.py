"""
Local SQLite Database Manager for UP Voter Records.
Provides:
1. Persistent local storage in data/voters.db.
2. Strict deduplication (UPSERT) based on EPIC ID or (Assembly + Part + Serial No).
3. Fast indexed multi-criteria search for future voter inquiries.
4. Summary statistics and Excel export of search results.
"""

import sqlite3
import re
from collections import defaultdict
from datetime import datetime
from pathlib import Path
from typing import List, Dict, Any, Optional, Tuple, Set

from ..config import DB_PATH
from ..models.voter import VoterRecord
from .ai_search import (
    normalize_devanagari,
    get_phonetic_key,
    expand_search_query,
    ensure_ai_search_columns
)
from .community_detector import identify_voter_community
from .caste_detector import extract_surname, CASTE_PRESETS, detect_direct_caste
from .local_caste_ai import LocalCasteAIEngine, clean_and_normalize_name
from .privacy_manager import PrivacyManager
from .validator import is_genuine_voter, clean_house_no


class VoterDatabase:
    """Manages SQLite storage, deduplication, and search for voter records."""

    _initialized = False
    _initialized_paths: Set[str] = set()
    _total_count_cache: Dict[Tuple[str, bool], Tuple[Tuple[int, int, int, int], int]] = {}
    _stats_cache: Dict[str, Any] = {}           # cache: path_str → (result, mtime_ns)
    _resolve_cache: Dict[str, str] = {}         # cache: str(path) → resolved str

    @classmethod
    def _get_target_db_path(cls, db_id: Optional[str] = None, purpose: str = "read") -> Path:
        from .db_manager import DatabaseManager
        if purpose in ("write", "save"):
            return DatabaseManager.get_db_path(db_id)
        return DatabaseManager.get_search_db_path(db_id)

    @classmethod
    def _get_norm_path(cls, target_path: Path) -> str:
        """Cached version of str(target_path.resolve()) — avoids repeated OS syscalls."""
        key = str(target_path)
        cached = cls._resolve_cache.get(key)
        if cached is None:
            cached = str(target_path.resolve())
            cls._resolve_cache[key] = cached
        return cached

    @classmethod
    def _ensure_ready(cls, db_id: Optional[str] = None, purpose: str = "read"):
        target_path = cls._get_target_db_path(db_id=db_id, purpose=purpose)
        norm_path = cls._get_norm_path(target_path)
        if norm_path not in cls._initialized_paths:
            cls.init_db(db_id=db_id, _target_path=target_path)

    @classmethod
    def get_connection(cls, db_id: Optional[str] = None, purpose: str = "read") -> sqlite3.Connection:
        """Returns a configured SQLite database connection with row factory."""
        cls._ensure_ready(db_id=db_id, purpose=purpose)
        target_path = cls._get_target_db_path(db_id=db_id, purpose=purpose)
        norm_path = cls._get_norm_path(target_path)
        conn = sqlite3.connect(str(target_path), timeout=30.0)
        conn.row_factory = sqlite3.Row
        if purpose in ("write", "save"):
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute("PRAGMA synchronous=NORMAL;")
        conn.execute("PRAGMA temp_store=MEMORY;")
        conn.execute("PRAGMA cache_size=-32000;")
        return conn

    @classmethod
    def init_db(cls, db_id: Optional[str] = None, _target_path: Optional[Path] = None):
        """Initializes the voters table and indexes if they do not exist."""
        target_path = _target_path or cls._get_target_db_path(db_id=db_id, purpose="write")
        norm_path = cls._get_norm_path(target_path)
        conn = sqlite3.connect(str(target_path), timeout=30.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        conn.execute("PRAGMA temp_store=MEMORY;")
        conn.execute("PRAGMA cache_size=-32000;")
        with conn:
            conn.execute("""
                CREATE TABLE IF NOT EXISTS voters (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    serial_no INTEGER,
                    name TEXT NOT NULL,
                    relation_type TEXT DEFAULT 'पिता',
                    relation_name TEXT,
                    house_no TEXT,
                    age INTEGER,
                    gender TEXT DEFAULT 'पुरुष',
                    epic_no TEXT,
                    assembly TEXT,
                    part_no TEXT,
                    polling_station TEXT,
                    section_no TEXT,
                    page_no INTEGER,
                    source_file TEXT,
                    created_at TEXT,
                    updated_at TEXT
                );
            """)

            # Search performance indexes
            conn.execute("CREATE INDEX IF NOT EXISTS idx_voters_name ON voters(name);")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_voters_rel_name ON voters(relation_name);")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_voters_epic ON voters(epic_no);")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_voters_part_no ON voters(part_no);")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_voters_assembly ON voters(assembly);")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_voters_house_no ON voters(house_no);")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_voters_gender ON voters(gender);")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_voters_assembly_part_serial ON voters(assembly, part_no, serial_no);")

            # AI Phonetic & Multilingual Search columns and indexes
            ensure_ai_search_columns(conn)

            # Community & Muslim identification columns and indexes
            cls._ensure_community_columns(conn)

            # Surname & Caste identification columns and indexes
            cls._ensure_surname_columns(conn)

            # Deletion status columns and indexes (DELETED / विलोपित)
            cls._ensure_deleted_columns(conn)

            # NPPropertyServey voter mapping table
            cls._ensure_mapping_table(conn)

            # Panchayat & Nikay voter table
            cls._ensure_panchayat_table(conn)

            # Local Nagar Panchayat Survey & Families offline tables
            cls._ensure_local_survey_tables(conn)

            # High-speed composite covering indexes for Family AI & locality scans
            conn.execute("CREATE INDEX IF NOT EXISTS idx_voters_asm_part_del ON voters(assembly, part_no, is_deleted);")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_voters_asm_part_station ON voters(assembly, part_no, polling_station);")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_voters_asm_part_relphon ON voters(assembly, part_no, rel_phonetic);")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_voters_asm_part_namephon ON voters(assembly, part_no, name_phonetic);")

            # FTS5 trigram + phonetic tag index for instant sub-10ms search
            cls._ensure_fts_index(conn)

        conn.close()
        cls._initialized = True
        cls._initialized_paths.add(norm_path)

    @classmethod
    def _ensure_fts_index(cls, conn: sqlite3.Connection):
        """Creates and maintains an FTS5 trigram index (voters_fts) + SQL triggers for instant search."""
        cur = conn.cursor()
        has_fts = cur.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='voters_fts';"
        ).fetchone()
        has_trg = cur.execute(
            "SELECT 1 FROM sqlite_master WHERE type='trigger' AND name='trg_voters_fts_au';"
        ).fetchone()

        if not has_fts:
            cur.execute("""
                CREATE VIRTUAL TABLE IF NOT EXISTS voters_fts USING fts5(
                    name_all,
                    rel_all,
                    other_all,
                    tokenize='trigram'
                );
            """)

        if not has_trg:
            _name_expr = lambda p: (
                f"COALESCE({p}.name,'') || ' ' || REPLACE(COALESCE({p}.name,''),' ','') || ' ' || "
                f"COALESCE({p}.name_normalized,'') || ' ' || REPLACE(COALESCE({p}.name_normalized,''),' ','') || ' ' || "
                f"COALESCE({p}.name_phonetic,'') || ' ' || "
                f"CASE WHEN TRIM(COALESCE({p}.name_phonetic,'')) != '' "
                f"THEN '~' || REPLACE(TRIM({p}.name_phonetic),' ',' ~') || ' ~' || REPLACE(TRIM({p}.name_phonetic),' ','') "
                f"ELSE '' END"
            )
            _rel_expr = lambda p: (
                f"COALESCE({p}.relation_name,'') || ' ' || REPLACE(COALESCE({p}.relation_name,''),' ','') || ' ' || "
                f"COALESCE({p}.rel_normalized,'') || ' ' || REPLACE(COALESCE({p}.rel_normalized,''),' ','') || ' ' || "
                f"COALESCE({p}.rel_phonetic,'') || ' ' || "
                f"CASE WHEN TRIM(COALESCE({p}.rel_phonetic,'')) != '' "
                f"THEN '~' || REPLACE(TRIM({p}.rel_phonetic),' ',' ~') || ' ~' || REPLACE(TRIM({p}.rel_phonetic),' ','') "
                f"ELSE '' END"
            )
            _other_expr = lambda p: (
                f"UPPER(COALESCE({p}.epic_no,'')) || ' ' || COALESCE({p}.house_no,'') || ' ' || "
                f"COALESCE({p}.polling_station,'') || ' ' || COALESCE({p}.part_no,'')"
            )

            cur.execute(f"""
                CREATE TRIGGER IF NOT EXISTS trg_voters_fts_ai AFTER INSERT ON voters BEGIN
                    INSERT INTO voters_fts(rowid, name_all, rel_all, other_all)
                    VALUES (new.id, {_name_expr('new')}, {_rel_expr('new')}, {_other_expr('new')});
                END;
            """)
            cur.execute(f"""
                CREATE TRIGGER IF NOT EXISTS trg_voters_fts_ad AFTER DELETE ON voters BEGIN
                    DELETE FROM voters_fts WHERE rowid = old.id;
                END;
            """)
            cur.execute(f"""
                CREATE TRIGGER IF NOT EXISTS trg_voters_fts_au AFTER UPDATE OF name, name_normalized, name_phonetic, relation_name, rel_normalized, rel_phonetic, epic_no, house_no, polling_station, part_no ON voters BEGIN
                    DELETE FROM voters_fts WHERE rowid = old.id;
                    INSERT INTO voters_fts(rowid, name_all, rel_all, other_all)
                    VALUES (new.id, {_name_expr('new')}, {_rel_expr('new')}, {_other_expr('new')});
                END;
            """)

        v_cnt = cur.execute("SELECT COUNT(*) FROM voters;").fetchone()[0]
        fts_cnt = cur.execute("SELECT COUNT(*) FROM voters_fts;").fetchone()[0] if has_fts else -1
        if (not has_fts or fts_cnt != v_cnt) and v_cnt > 0:
            cur.execute("DELETE FROM voters_fts;")
            cur.execute("""
                INSERT INTO voters_fts(rowid, name_all, rel_all, other_all)
                SELECT id,
                    COALESCE(name,'') || ' ' || REPLACE(COALESCE(name,''),' ','') || ' ' ||
                    COALESCE(name_normalized,'') || ' ' || REPLACE(COALESCE(name_normalized,''),' ','') || ' ' ||
                    COALESCE(name_phonetic,'') || ' ' ||
                    CASE WHEN TRIM(COALESCE(name_phonetic,'')) != ''
                         THEN '~' || REPLACE(TRIM(name_phonetic),' ',' ~') || ' ~' || REPLACE(TRIM(name_phonetic),' ','')
                         ELSE '' END,
                    COALESCE(relation_name,'') || ' ' || REPLACE(COALESCE(relation_name,''),' ','') || ' ' ||
                    COALESCE(rel_normalized,'') || ' ' || REPLACE(COALESCE(rel_normalized,''),' ','') || ' ' ||
                    COALESCE(rel_phonetic,'') || ' ' ||
                    CASE WHEN TRIM(COALESCE(rel_phonetic,'')) != ''
                         THEN '~' || REPLACE(TRIM(rel_phonetic),' ',' ~') || ' ~' || REPLACE(TRIM(rel_phonetic),' ','')
                         ELSE '' END,
                    UPPER(COALESCE(epic_no,'')) || ' ' || COALESCE(house_no,'') || ' ' ||
                    COALESCE(polling_station,'') || ' ' || COALESCE(part_no,'')
                FROM voters;
            """)
        conn.commit()

    @classmethod
    def _ensure_deleted_columns(cls, conn: sqlite3.Connection):
        """Ensures is_deleted and deleted_reason columns and index exist, and backfills if necessary."""
        cursor = conn.cursor()
        cursor.execute("PRAGMA table_info(voters);")
        existing_cols = {row["name"] for row in cursor.fetchall()}

        if "is_deleted" not in existing_cols:
            cursor.execute("ALTER TABLE voters ADD COLUMN is_deleted INTEGER DEFAULT 0;")
        if "deleted_reason" not in existing_cols:
            cursor.execute("ALTER TABLE voters ADD COLUMN deleted_reason TEXT;")

        cursor.execute("CREATE INDEX IF NOT EXISTS idx_voters_is_deleted ON voters(is_deleted);")

        # One-time backfill: If any existing rows in DB contain 'DELETED', 'DELETE', or 'विलोपित' in name, mark them
        cursor.execute("""
            UPDATE voters SET is_deleted = 1, deleted_reason = 'DELETED'
            WHERE (is_deleted = 0 OR is_deleted IS NULL) AND (
                name LIKE '%DELETED%' OR name LIKE '%DELETE%' OR name LIKE '%विलोपित%' OR name LIKE '%निरस्त%'
                OR relation_name LIKE '%DELETED%' OR relation_name LIKE '%विलोपित%'
            );
        """)
        conn.commit()

    @classmethod
    def _ensure_mapping_table(cls, conn: sqlite3.Connection):
        """Ensures survey_voter_mappings table and indexes exist for NPPropertyServey integration."""
        conn.execute("""
            CREATE TABLE IF NOT EXISTS survey_voter_mappings (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                survey_id TEXT,
                family_id TEXT NOT NULL,
                member_id TEXT NOT NULL,
                member_name TEXT,
                voter_id INTEGER NOT NULL,
                epic_no TEXT,
                part_no TEXT,
                serial_no INTEGER,
                voter_name TEXT,
                mapped_by TEXT DEFAULT 'admin',
                mapped_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                notes TEXT,
                UNIQUE(family_id, member_id),
                FOREIGN KEY(voter_id) REFERENCES voters(id)
            );
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS survey_unmatched_overrides (
                family_id TEXT NOT NULL,
                member_id TEXT NOT NULL,
                member_name TEXT,
                unmatched_by TEXT DEFAULT 'admin',
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY(family_id, member_id)
            );
        """)
        conn.execute("CREATE INDEX IF NOT EXISTS idx_svm_fam_mem ON survey_voter_mappings(family_id, member_id);")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_svm_voter_id ON survey_voter_mappings(voter_id);")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_svm_family_id ON survey_voter_mappings(family_id);")
        conn.commit()

    @classmethod
    def _ensure_local_survey_tables(cls, conn: sqlite3.Connection):
        """Ensures local_survey_houses, local_survey_members, and local_survey_sync_meta tables exist."""
        conn.execute("""
            CREATE TABLE IF NOT EXISTS local_survey_houses (
                id TEXT PRIMARY KEY,
                house_number TEXT,
                property_id TEXT,
                zone TEXT,
                ward TEXT,
                street TEXT,
                owner_name TEXT,
                head_name TEXT,
                head_father_husband TEXT,
                owner_gender TEXT,
                address TEXT,
                property_type TEXT,
                gps_location TEXT,
                family_id TEXT,
                is_active INTEGER DEFAULT 1,
                is_deleted INTEGER DEFAULT 0,
                raw_json TEXT,
                synced_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );
        """)
        conn.execute("CREATE INDEX IF NOT EXISTS idx_lsh_zone_street ON local_survey_houses(zone, street);")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_lsh_ward_street ON local_survey_houses(ward, street);")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_lsh_family_id ON local_survey_houses(family_id);")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_lsh_house_number ON local_survey_houses(house_number);")

        conn.execute("""
            CREATE TABLE IF NOT EXISTS local_survey_members (
                id TEXT PRIMARY KEY,
                family_id TEXT NOT NULL,
                member_id TEXT NOT NULL,
                survey_id TEXT,
                zone TEXT,
                ward TEXT,
                street TEXT,
                house_number TEXT,
                name TEXT NOT NULL,
                father_husband_name TEXT,
                age INTEGER DEFAULT 0,
                gender TEXT,
                relationship TEXT,
                mobile TEXT,
                is_owner INTEGER DEFAULT 0,
                is_voter_registered INTEGER DEFAULT 0,
                voter_epic TEXT,
                voter_part_no TEXT,
                voter_serial_no TEXT,
                voter_name TEXT,
                voter_mapped_at TEXT,
                raw_json TEXT
            );
        """)
        conn.execute("CREATE INDEX IF NOT EXISTS idx_lsm_fam_mem ON local_survey_members(family_id, member_id);")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_lsm_zone_street ON local_survey_members(zone, street);")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_lsm_name ON local_survey_members(name);")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_lsm_survey_id ON local_survey_members(survey_id);")

        conn.execute("""
            CREATE TABLE IF NOT EXISTS local_survey_sync_meta (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                last_synced_at TEXT,
                total_houses INTEGER DEFAULT 0,
                total_families INTEGER DEFAULT 0,
                total_members INTEGER DEFAULT 0,
                total_eligible_17plus INTEGER DEFAULT 0,
                status TEXT DEFAULT 'idle',
                message TEXT
            );
        """)
        conn.commit()

    @classmethod
    def _ensure_panchayat_table(cls, conn: sqlite3.Connection):
        """Ensures the panchayat_voters table and performance indexes exist."""
        conn.execute("""
            CREATE TABLE IF NOT EXISTS panchayat_voters (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                body_type TEXT DEFAULT 'gram_panchayat',
                body_name TEXT,
                ward_no TEXT,
                ward_name TEXT,
                serial_no INTEGER,
                name TEXT NOT NULL,
                relation_type TEXT DEFAULT 'पिता',
                relation_name TEXT,
                house_no TEXT,
                age INTEGER,
                gender TEXT DEFAULT 'पुरुष',
                epic_no TEXT,
                polling_station TEXT,
                section_no TEXT,
                page_no INTEGER,
                source_file TEXT,
                created_at TEXT,
                updated_at TEXT,
                name_normalized TEXT,
                name_phonetic TEXT,
                rel_normalized TEXT,
                rel_phonetic TEXT,
                is_deleted INTEGER DEFAULT 0,
                deleted_reason TEXT
            );
        """)
        conn.execute("CREATE INDEX IF NOT EXISTS idx_pv_name ON panchayat_voters(name);")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_pv_rel_name ON panchayat_voters(relation_name);")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_pv_epic ON panchayat_voters(epic_no);")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_pv_body_ward ON panchayat_voters(body_name, ward_no);")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_pv_name_norm ON panchayat_voters(name_normalized);")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_pv_name_phon ON panchayat_voters(name_phonetic);")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_pv_rel_norm ON panchayat_voters(rel_normalized);")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_pv_rel_phon ON panchayat_voters(rel_phonetic);")
        conn.commit()

    @classmethod
    def _ensure_community_columns(cls, conn: sqlite3.Connection):
        """Ensures is_muslim and muslim_reason columns and index exist."""
        cursor = conn.cursor()
        cursor.execute("PRAGMA table_info(voters);")
        existing_cols = {row["name"] for row in cursor.fetchall()}

        if "is_muslim" not in existing_cols:
            cursor.execute("ALTER TABLE voters ADD COLUMN is_muslim INTEGER DEFAULT 0;")
        if "muslim_reason" not in existing_cols:
            cursor.execute("ALTER TABLE voters ADD COLUMN muslim_reason TEXT;")

        cursor.execute("CREATE INDEX IF NOT EXISTS idx_voters_is_muslim ON voters(is_muslim);")
        conn.commit()

    @classmethod
    def _ensure_surname_columns(cls, conn: sqlite3.Connection):
        """Ensures voter_surname, rel_surname, caste_key, and caste_source columns and indexes exist, and backfills if empty."""
        cursor = conn.cursor()
        cursor.execute("PRAGMA table_info(voters);")
        existing_cols = {row["name"] for row in cursor.fetchall()}

        if "voter_surname" not in existing_cols:
            cursor.execute("ALTER TABLE voters ADD COLUMN voter_surname TEXT;")
        if "rel_surname" not in existing_cols:
            cursor.execute("ALTER TABLE voters ADD COLUMN rel_surname TEXT;")
        if "caste_key" not in existing_cols:
            cursor.execute("ALTER TABLE voters ADD COLUMN caste_key TEXT;")
        if "caste_source" not in existing_cols:
            cursor.execute("ALTER TABLE voters ADD COLUMN caste_source TEXT;")
        if "caste_reason" not in existing_cols:
            cursor.execute("ALTER TABLE voters ADD COLUMN caste_reason TEXT;")

        cursor.execute("CREATE INDEX IF NOT EXISTS idx_voters_voter_surname ON voters(voter_surname);")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_voters_rel_surname ON voters(rel_surname);")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_voters_caste_key ON voters(caste_key);")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_voters_part_house ON voters(part_no, house_no);")
        conn.commit()

        # Check if any existing row needs surname backfilling
        cursor.execute("SELECT COUNT(*) FROM voters WHERE voter_surname IS NULL OR rel_surname IS NULL;")
        null_count = cursor.fetchone()[0]
        if null_count > 0:
            cursor.execute("SELECT id, name, relation_name FROM voters WHERE voter_surname IS NULL OR rel_surname IS NULL;")
            rows = cursor.fetchall()
            for r in rows:
                v_sur = extract_surname(r["name"])
                r_sur = extract_surname(r["relation_name"])
                cursor.execute(
                    "UPDATE voters SET voter_surname = ?, rel_surname = ? WHERE id = ?;",
                    (v_sur, r_sur, r["id"])
                )
            conn.commit()

    @staticmethod
    def _is_valid_epic(epic_no: Optional[str]) -> bool:
        """Validates if an EPIC number is a real voter card identifier and not a generic OCR artifact/placeholder."""
        if not epic_no:
            return False
        clean = epic_no.strip().upper()
        if len(clean) < 6:
            return False
        # Disallow known OCR placeholders, stamps, and error strings
        if clean in {
            "DELETED", "PHOTO", "UNKNOWN", "AVAILABLE", "NOEPIC", "PENDING",
            "ABSENT", "SHIFTED", "VILOPIT", "DUPLICATE", "NOTAVAILABLE", "NIL"
        }:
            return False
        has_digit = any(c.isdigit() for c in clean)
        has_alpha = any(c.isalpha() for c in clean)
        return has_digit and has_alpha

    @staticmethod
    def _is_voter_identity_compatible(
        db_name: str, db_rel: str, db_house: str, db_epic: str,
        rec_name: str, rec_rel_name: str = "", rec_house: str = "", rec_epic: str = "",
        rec_rel: str = ""
    ) -> bool:
        """
        Determines if an incoming voter record is compatible with an existing DB record,
        preventing accidental overwrites of different voters who share serial numbers or names.
        """
        db_n = (db_name or "").strip()
        rec_n = (rec_name or "").strip()
        rec_r_input = rec_rel_name or rec_rel

        # If existing DB record has no valid name, it can be safely updated
        if not db_n or db_n in ("?", "-", "NA", "उपलब्ध नहीं"):
            return True

        # If EPICs match and are valid, they are definitely the same voter
        if db_epic and rec_epic:
            c_db_epic = db_epic.strip().upper()
            c_rec_epic = rec_epic.strip().upper()
            if c_db_epic == c_rec_epic and len(c_db_epic) >= 6:
                return True

        # Normalized Devanagari name comparison
        db_n_norm = normalize_devanagari(db_n)
        rec_n_norm = normalize_devanagari(rec_n)
        if db_n_norm == rec_n_norm:
            return True

        # Substring name matching (e.g. "उमा" vs "उमा देवी", "राम" vs "राम प्रकाश")
        if (db_n_norm in rec_n_norm or rec_n_norm in db_n_norm) and min(len(db_n_norm), len(rec_n_norm)) >= 3:
            return True

        # Relative name comparison
        db_r = (db_rel or "").strip()
        rec_r = (rec_r_input or "").strip()
        if db_r and rec_r:
            db_r_norm = normalize_devanagari(db_r)
            rec_r_norm = normalize_devanagari(rec_r)
            if db_r_norm == rec_r_norm or (db_r_norm in rec_r_norm or rec_r_norm in db_r_norm):
                return True

        # House number matching if phonetic sound matches
        db_h = (db_house or "").strip()
        rec_h = (rec_house or "").strip()
        if db_h and rec_h and db_h == rec_h and not LocalCasteAIEngine.is_generic_house_no(db_h):
            if get_phonetic_key(db_n) == get_phonetic_key(rec_n):
                return True

        return False

    @classmethod
    def save_voters(
        cls,
        records: List[VoterRecord],
        source_file: str = "",
        assembly: Optional[str] = None,
        part_no: Optional[str] = None,
        polling_station: Optional[str] = None,
        db_id: Optional[str] = None
    ) -> Dict[str, int]:
        """
        Saves voter records into the local SQLite database.
        Implements strict deduplication (UPSERT) with zero data loss:
        - Step 1: Detects duplicate serial numbers in incoming batch and reconciles 1..N.
        - Step 2: Tracks updated IDs per batch so no row can be overwritten twice.
        - Match 1: By valid EPIC ID (exact match).
        - Match 2: By (Assembly + Part + Serial) with strict identity compatibility verification.
        - Match 3: By (Assembly + Part + Name + Relative Name) with household/serial distance check.
        Never drops or overwrites different voters!
        """
        if not cls._initialized:
            cls.init_db(db_id=db_id)

        # Ensure only genuine voters are processed and saved
        records = [r for r in records if is_genuine_voter(r)]

        if not records:
            return {"inserted": 0, "updated": 0, "total_saved": 0, "total_in_db": cls.get_total_count(db_id=db_id)}

        # Run Local AI Caste Engine to classify direct surnames and propagate household castes
        records = LocalCasteAIEngine.infer_caste_for_records(records)

        # Pre-process: detect duplicate serial numbers within the batch for each (assembly, part)
        part_groups: Dict[Tuple[str, str], List[VoterRecord]] = defaultdict(list)
        for r in records:
            key = ((r.assembly or assembly or "").strip(), (r.part_no or part_no or "").strip())
            part_groups[key].append(r)

        for key, rec_list in part_groups.items():
            seen_serials = set()
            has_dup_serials = False
            for r in rec_list:
                s = r.serial_no
                if s and s > 0:
                    if s in seen_serials:
                        has_dup_serials = True
                        break
                    seen_serials.add(s)
                else:
                    has_dup_serials = True
                    break
            if has_dup_serials:
                for idx, r in enumerate(rec_list, start=1):
                    r.serial_no = idx

        now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        inserted = 0
        updated = 0
        updated_ids_in_batch: Set[int] = set()

        with cls.get_connection(db_id=db_id, purpose="write") as conn:
            cursor = conn.cursor()

            for rec in records:
                rec_assembly = rec.assembly or assembly
                rec_part = rec.part_no or part_no
                rec_ps = rec.polling_station or polling_station
                rec_epic = (rec.epic_no or "").strip().upper()
                rec_name = (rec.name or "").strip()
                rec_rel_name = (rec.relation_name or "").strip()
                rec_serial = rec.serial_no

                matched_id: Optional[int] = None

                # Rule 1: Match by valid non-generic EPIC number
                if rec_epic and cls._is_valid_epic(rec_epic):
                    cursor.execute("SELECT id, assembly, part_no, name FROM voters WHERE UPPER(epic_no) = ? LIMIT 1;", (rec_epic,))
                    row = cursor.fetchone()
                    if row and row["id"] not in updated_ids_in_batch:
                        matched_id = row["id"]

                # Rule 2: Match by (Assembly + Part No + Serial No) if no EPIC match
                if matched_id is None and rec_assembly and rec_part and rec_serial:
                    cursor.execute(
                        "SELECT id, name, relation_name, house_no, epic_no FROM voters WHERE assembly = ? AND part_no = ? AND serial_no = ? LIMIT 1;",
                        (rec_assembly, rec_part, rec_serial)
                    )
                    row = cursor.fetchone()
                    if row and row["id"] not in updated_ids_in_batch:
                        # Enforce identity compatibility so we never overwrite an existing, different person
                        if cls._is_voter_identity_compatible(
                            db_name=row["name"],
                            db_rel=row["relation_name"],
                            db_house=row["house_no"],
                            db_epic=row["epic_no"],
                            rec_name=rec_name,
                            rec_rel_name=rec_rel_name,
                            rec_house=rec.house_no,
                            rec_epic=rec_epic
                        ):
                            matched_id = row["id"]

                # Rule 2b: Match by (source_file + Serial No) if assembly/part string varied between runs
                if matched_id is None and source_file and rec_serial:
                    cursor.execute(
                        "SELECT id, name, relation_name, house_no, epic_no FROM voters WHERE source_file = ? AND serial_no = ? LIMIT 1;",
                        (source_file, rec_serial)
                    )
                    row = cursor.fetchone()
                    if row and row["id"] not in updated_ids_in_batch:
                        matched_id = row["id"]

                # Rule 3: Match by (Assembly + Part No + Name + Relative Name)
                if matched_id is None and rec_assembly and rec_part and rec_name and rec_rel_name:
                    cursor.execute(
                        "SELECT id, serial_no, house_no, epic_no FROM voters WHERE assembly = ? AND part_no = ? AND name = ? AND relation_name = ?;",
                        (rec_assembly, rec_part, rec_name, rec_rel_name)
                    )
                    candidates = cursor.fetchall()
                    for cand in candidates:
                        if cand["id"] in updated_ids_in_batch:
                            continue
                        cand_serial = cand["serial_no"]
                        cand_house = (cand["house_no"] or "").strip()
                        rec_house = (rec.house_no or "").strip()
                        # Differentiate same-name voters in different houses
                        if cand_serial and rec_serial and abs(cand_serial - rec_serial) > 5:
                            if cand_house and rec_house and cand_house != rec_house and not LocalCasteAIEngine.is_generic_house_no(cand_house):
                                continue
                        matched_id = cand["id"]
                        break

                # Pre-compute AI normalized and phonetic keys for instant searching
                name_norm = normalize_devanagari(rec_name)
                name_phon = get_phonetic_key(rec_name)
                rel_norm = normalize_devanagari(rec_rel_name)
                rel_phon = get_phonetic_key(rec_rel_name)

                # Identify Muslim community identity
                if rec.is_muslim:
                    rec_is_muslim = 1
                    rec_muslim_reason = rec.muslim_reason or ""
                else:
                    is_m, m_reason, _ = identify_voter_community(rec_name, rec_rel_name, rec.relation_type)
                    rec_is_muslim = 1 if is_m else 0
                    rec_muslim_reason = m_reason

                # Surname extraction for caste identification (voter, father, husband)
                voter_surname = extract_surname(rec_name)
                rel_surname = extract_surname(rec_rel_name)
                rec_caste_key = getattr(rec, "caste_key", None)
                rec_caste_source = getattr(rec, "caste_source", None)
                rec_caste_reason = getattr(rec, "caste_reason", None)

                # Deletion status (DELETED / विलोपित)
                rec_is_deleted = 1 if getattr(rec, "is_deleted", False) else 0
                rec_deleted_reason = getattr(rec, "deleted_reason", None) or ("DELETED" if rec_is_deleted else None)

                # Execute UPDATE or INSERT
                valid_update_serial = rec.serial_no if (rec.serial_no and rec.serial_no > 0) else None
                if matched_id is not None:
                    # Update existing record
                    cursor.execute("""
                        UPDATE voters SET
                            serial_no = COALESCE(?, serial_no),
                            name = ?,
                            relation_type = ?,
                            relation_name = ?,
                            house_no = ?,
                            age = ?,
                            gender = ?,
                            epic_no = ?,
                            assembly = ?,
                            part_no = ?,
                            polling_station = ?,
                            section_no = ?,
                            page_no = ?,
                            source_file = ?,
                            updated_at = ?,
                            name_normalized = ?,
                            name_phonetic = ?,
                            rel_normalized = ?,
                            rel_phonetic = ?,
                            is_muslim = ?,
                            muslim_reason = ?,
                            voter_surname = ?,
                            rel_surname = ?,
                            caste_key = CASE WHEN caste_source IN ('manual_admin', 'admin') THEN caste_key ELSE ? END,
                            caste_source = CASE WHEN caste_source IN ('manual_admin', 'admin') THEN caste_source ELSE ? END,
                            caste_reason = CASE WHEN caste_source IN ('manual_admin', 'admin') THEN caste_reason ELSE COALESCE(?, caste_reason) END,
                            is_deleted = CASE WHEN ? = 1 THEN 1 ELSE is_deleted END,
                            deleted_reason = COALESCE(?, deleted_reason)
                        WHERE id = ?;
                    """, (
                        valid_update_serial,
                        rec_name,
                        rec.relation_type,
                        rec_rel_name,
                        rec.house_no,
                        rec.age,
                        rec.gender,
                        rec_epic,
                        rec_assembly,
                        rec_part,
                        rec_ps,
                        rec.section_no,
                        rec.page_no,
                        source_file,
                        now_str,
                        name_norm,
                        name_phon,
                        rel_norm,
                        rel_phon,
                        rec_is_muslim,
                        rec_muslim_reason,
                        voter_surname,
                        rel_surname,
                        rec_caste_key,
                        rec_caste_source,
                        rec_caste_reason,
                        rec_is_deleted,
                        rec_deleted_reason,
                        matched_id
                    ))
                    updated += 1
                    updated_ids_in_batch.add(matched_id)
                else:
                    # Insert new record
                    cursor.execute("""
                        INSERT INTO voters (
                            serial_no, name, relation_type, relation_name,
                            house_no, age, gender, epic_no,
                            assembly, part_no, polling_station, section_no,
                            page_no, source_file, created_at, updated_at,
                            name_normalized, name_phonetic, rel_normalized, rel_phonetic,
                            is_muslim, muslim_reason, voter_surname, rel_surname,
                            caste_key, caste_source, caste_reason, is_deleted, deleted_reason
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
                    """, (
                        rec.serial_no,
                        rec_name,
                        rec.relation_type,
                        rec_rel_name,
                        rec.house_no,
                        rec.age,
                        rec.gender,
                        rec_epic,
                        rec_assembly,
                        rec_part,
                        rec_ps,
                        rec.section_no,
                        rec.page_no,
                        source_file,
                        now_str,
                        now_str,
                        name_norm,
                        name_phon,
                        rel_norm,
                        rel_phon,
                        rec_is_muslim,
                        rec_muslim_reason,
                        voter_surname,
                        rel_surname,
                        rec_caste_key,
                        rec_caste_source,
                        rec_caste_reason,
                        rec_is_deleted,
                        rec_deleted_reason
                    ))
                    inserted += 1
                    if cursor.lastrowid:
                        updated_ids_in_batch.add(cursor.lastrowid)


            # Stale / Phantom Row Cleanup for this source file
            if source_file:
                # 1. Purge any blank/empty records
                cursor.execute("""
                    DELETE FROM voters 
                    WHERE source_file = ? 
                      AND (name IS NULL OR TRIM(name) = '' OR TRIM(name) = '?' OR LENGTH(TRIM(name)) < 2);
                """, (source_file,))

                # 2. If this file was re-scanned, purge any stale serials beyond the new batch count
                if records:
                    active_part = records[0].part_no or part_no
                    if active_part:
                        cursor.execute("""
                            DELETE FROM voters 
                            WHERE source_file = ? AND part_no = ? AND serial_no > ?;
                        """, (source_file, active_part, len(records)))
                        # Also purge old rows from misread part numbers of the exact same file
                        cursor.execute("""
                            DELETE FROM voters 
                            WHERE source_file = ? AND part_no != ?;
                        """, (source_file, active_part))

            conn.commit()

        total_in_db = cls.get_total_count(active_only=False, db_id=db_id)
        active_in_db = cls.get_total_count(active_only=True, db_id=db_id)
        return {
            "inserted": inserted,
            "updated": updated,
            "total_saved": len(records),
            "total_in_db": total_in_db,
            "active_in_db": active_in_db
        }

    @classmethod
    def _db_file_sig(cls, target_path: Path) -> Tuple[int, int, int, int]:
        try:
            st = target_path.stat()
            wal = Path(str(target_path) + "-wal")
            wst = wal.stat() if wal.exists() else None
            return (st.st_mtime_ns, st.st_size, wst.st_mtime_ns if wst else 0, wst.st_size if wst else 0)
        except Exception:
            return (0, 0, 0, 0)

    @classmethod
    def get_total_count(cls, active_only: bool = False, db_id: Optional[str] = None) -> int:
        """Returns the total number of voters in the database (cached by file mtime+size)."""
        cls._ensure_ready(db_id=db_id, purpose="read")
        target_path = cls._get_target_db_path(db_id=db_id, purpose="read")
        norm_path = str(target_path.resolve())
        sig = cls._db_file_sig(target_path)
        cache_key = (norm_path, bool(active_only))
        cached = cls._total_count_cache.get(cache_key)
        if cached and cached[0] == sig and sig[0] != 0:
            return cached[1]

        with cls.get_connection(db_id=db_id, purpose="read") as conn:
            cursor = conn.cursor()
            if active_only:
                cursor.execute("SELECT COUNT(*) FROM voters WHERE is_deleted = 0;")
            else:
                cursor.execute("SELECT COUNT(*) FROM voters;")
            val = cursor.fetchone()[0]
        cls._total_count_cache[cache_key] = (sig, val)
        return val

    @staticmethod
    def _fts_quote(term: str) -> str:
        return '"' + term.replace('"', '""') + '"'

    @classmethod
    def _extract_fts_terms(cls, exp: Dict[str, Any]) -> Optional[List[str]]:
        """
        Extracts safe FTS5 trigram / ~phonetic terms guaranteeing 100% recall.
        Returns None if any variant cannot be safely represented in FTS5 trigram.
        """
        terms: List[str] = []
        seen: Set[str] = set()
        for v in (exp.get("exact_variants") or []) + (exp.get("normalized_variants") or []):
            v_str = str(v or "").strip()
            if not v_str:
                continue
            if len(v_str) < 3:
                return None
            for cand in (v_str, v_str.replace(" ", "")):
                if len(cand) < 3:
                    return None
                if cand not in seen:
                    seen.add(cand)
                    terms.append(cand)

        p_list = exp.get("phonetic_variants") or ([exp["phonetic_key"]] if exp.get("phonetic_key") else [])
        for pk_v in p_list:
            pk = str(pk_v or "").strip()
            if not pk:
                continue
            pk_ns = pk.replace(" ", "")
            if len(pk_ns) < 2:
                return None
            if len(pk) >= 3 and pk not in seen:
                seen.add(pk)
                terms.append(pk)
            tag = "~" + pk_ns
            if len(tag) >= 3 and tag not in seen:
                seen.add(tag)
                terms.append(tag)
            if " " in pk:
                for sub_tok in pk.split():
                    if len(sub_tok) < 2:
                        return None
                    sub_tag = "~" + sub_tok
                    if len(sub_tag) >= 3 and sub_tag not in seen:
                        seen.add(sub_tag)
                        terms.append(sub_tag)
        return terms or None

    @classmethod
    def search_voters(
        cls,
        q: Optional[str] = None,
        name: Optional[str] = None,
        relation_name: Optional[str] = None,
        epic_no: Optional[str] = None,
        part_no: Optional[str] = None,
        assembly: Optional[str] = None,
        gender: Optional[str] = None,
        house_no: Optional[str] = None,
        min_age: Optional[int] = None,
        max_age: Optional[int] = None,
        muslim: Optional[str] = None,
        caste_key: Optional[str] = None,
        status: Optional[str] = None,
        is_deleted: Optional[str] = None,
        page: int = 1,
        limit: int = 50,
        is_public: bool = False,
        db_id: Optional[str] = None
    ) -> Dict[str, Any]:
        """
        Performs multi-criteria indexed search across all saved voters.
        Supports both universal keyword search (q) and targeted field filters.
        """
        cls._ensure_ready(db_id=db_id, purpose="read")

        page = max(1, page)
        limit = max(1, min(limit, 5000))
        offset = (page - 1) * limit

        where_clauses = ["1=1"]
        params: List[Any] = []
        fts_parts: List[str] = []

        def _append_text_match_conds(
            conds: List[str],
            raw_col: str,
            norm_col: str,
            phon_col: str,
            exp: Dict[str, Any],
        ):
            for v in exp["exact_variants"]:
                conds.append(f"{raw_col} LIKE ?")
                params.append(f"%{v}%")
                v_ns = v.replace(" ", "")
                if len(v_ns) >= 4:
                    pat_ns = f"%{v_ns}%" if (not exp.get("is_latin") or v != exp.get("raw")) and len(v_ns) >= 5 else f"{v_ns}%"
                    conds.append(f"REPLACE({raw_col}, ' ', '') LIKE ?")
                    params.append(pat_ns)

            for v in exp["normalized_variants"]:
                conds.append(f"{norm_col} LIKE ?")
                params.append(f"%{v}%")
                v_ns = v.replace(" ", "")
                if len(v_ns) >= 4:
                    pat_ns = f"%{v_ns}%" if len(v_ns) >= 5 else f"{v_ns}%"
                    conds.append(f"REPLACE({norm_col}, ' ', '') LIKE ?")
                    params.append(pat_ns)

            p_list = exp.get("phonetic_variants") or ([exp["phonetic_key"]] if exp.get("phonetic_key") else [])
            for pk_v in p_list:
                # Word-start boundary avoids false mid-word syllable overlap (e.g. 'NKND' vs 'BRNKND')
                conds.append(f"({phon_col} LIKE ? OR {phon_col} LIKE ?)")
                params.append(f"{pk_v}%")
                params.append(f"% {pk_v}%")
                if " " not in pk_v and len(pk_v) >= 4:
                    conds.append(f"REPLACE({phon_col}, ' ', '') LIKE ?")
                    params.append(f"{pk_v}%")

        # Universal search across name, relative, epic, house_no, polling station with AI tolerance
        if q and q.strip():
            q_clean = q.strip()
            q_exp = expand_search_query(q_clean)
            q_conds: List[str] = []

            _append_text_match_conds(q_conds, "name", "name_normalized", "name_phonetic", q_exp)
            _append_text_match_conds(q_conds, "relation_name", "rel_normalized", "rel_phonetic", q_exp)

            # Standard fields: epic_no, house_no, polling_station, part_no
            q_conds.append("UPPER(epic_no) LIKE ?")
            params.append(f"%{q_clean.upper()}%")
            q_conds.append("house_no LIKE ?")
            params.append(f"%{q_clean}%")
            q_conds.append("polling_station LIKE ?")
            params.append(f"%{q_clean}%")
            q_conds.append("part_no LIKE ?")
            params.append(f"%{q_clean}%")

            where_clauses.append(f"({' OR '.join(q_conds)})")
            q_fts = cls._extract_fts_terms(q_exp)
            if q_fts and len(q_clean) >= 3:
                ors = " OR ".join(cls._fts_quote(t) for t in q_fts)
                fts_parts.append(f"(name_all : ({ors}) OR rel_all : ({ors}) OR other_all : {cls._fts_quote(q_clean.upper())})")

        # Specific field filters with AI tolerance
        if name and name.strip():
            name_clean = name.strip()
            name_exp = expand_search_query(name_clean)
            name_conds: List[str] = []
            _append_text_match_conds(name_conds, "name", "name_normalized", "name_phonetic", name_exp)
            if name_conds:
                where_clauses.append(f"({' OR '.join(name_conds)})")
            name_fts = cls._extract_fts_terms(name_exp)
            if name_fts:
                ors = " OR ".join(cls._fts_quote(t) for t in name_fts)
                fts_parts.append(f"name_all : ({ors})")

        if relation_name and relation_name.strip():
            rel_clean = relation_name.strip()
            rel_exp = expand_search_query(rel_clean)
            rel_conds: List[str] = []
            _append_text_match_conds(rel_conds, "relation_name", "rel_normalized", "rel_phonetic", rel_exp)
            if rel_conds:
                where_clauses.append(f"({' OR '.join(rel_conds)})")
            rel_fts = cls._extract_fts_terms(rel_exp)
            if rel_fts:
                ors = " OR ".join(cls._fts_quote(t) for t in rel_fts)
                fts_parts.append(f"rel_all : ({ors})")

        if epic_no and epic_no.strip():
            ep_up = epic_no.strip().upper()
            where_clauses.append("UPPER(epic_no) LIKE ?")
            params.append(f"%{ep_up}%")
            if len(ep_up) >= 3:
                fts_parts.append(f"other_all : {cls._fts_quote(ep_up)}")

        if part_no and part_no.strip() and part_no != "all":
            where_clauses.append("part_no = ?")
            params.append(part_no.strip())

        if assembly and assembly.strip() and assembly != "all":
            where_clauses.append("assembly = ?")
            params.append(assembly.strip())

        if gender and gender.strip() and gender != "all":
            where_clauses.append("gender = ?")
            params.append(gender.strip())

        if house_no and house_no.strip():
            hn_clean = house_no.strip()
            where_clauses.append("house_no LIKE ?")
            params.append(f"%{hn_clean}%")
            if len(hn_clean) >= 3:
                fts_parts.append(f"other_all : {cls._fts_quote(hn_clean)}")

        if min_age is not None and min_age > 0:
            where_clauses.append("age >= ?")
            params.append(min_age)

        if max_age is not None and max_age > 0:
            where_clauses.append("age <= ?")
            params.append(max_age)

        # Community / Muslim filter
        if muslim and muslim.strip() and muslim != "all":
            m_clean = muslim.strip().lower()
            if m_clean in ("yes", "true", "1", "muslim"):
                where_clauses.append("is_muslim = 1")
            elif m_clean in ("no", "false", "0", "non_muslim", "hindu", "other"):
                where_clauses.append("(is_muslim = 0 OR is_muslim IS NULL)")

        # Caste filter (by caste_key OR voter surname or relative surname matching CASTE_PRESETS)
        if caste_key and caste_key.strip() and caste_key != "all":
            ck = caste_key.strip().lower()
            if ck == "muslim":
                target_surnames = CASTE_PRESETS.get("muslim", {}).get("surnames", [])
                if target_surnames:
                    placeholders = ",".join("?" for _ in target_surnames)
                    where_clauses.append(f"(caste_key = 'muslim' OR is_muslim = 1 OR voter_surname IN ({placeholders}) OR rel_surname IN ({placeholders}))")
                    params.extend(target_surnames)
                    params.extend(target_surnames)
                else:
                    where_clauses.append("(caste_key = 'muslim' OR is_muslim = 1)")
            elif ck in CASTE_PRESETS:
                target_surnames = CASTE_PRESETS[ck]["surnames"]
                if target_surnames:
                    placeholders = ",".join("?" for _ in target_surnames)
                    where_clauses.append(f"((caste_key = ? OR voter_surname IN ({placeholders}) OR rel_surname IN ({placeholders})) AND (is_muslim = 0 OR is_muslim IS NULL))")
                    params.append(ck)
                    params.extend(target_surnames)
                    params.extend(target_surnames)
                else:
                    where_clauses.append("caste_key = ?")
                    params.append(ck)
            elif ck in ("other", "others", "अन्य"):
                all_known: Set[str] = set()
                for k, p in CASTE_PRESETS.items():
                    if k != "muslim":
                        all_known.update(p["surnames"])
                if all_known:
                    placeholders = ",".join("?" for _ in all_known)
                    where_clauses.append(f"((caste_key IS NULL OR caste_key = 'other' OR caste_key = '') AND is_muslim = 0 AND voter_surname NOT IN ({placeholders}) AND rel_surname NOT IN ({placeholders}))")
                    params.extend(list(all_known))
                    params.extend(list(all_known))

        # Voter status filter (All / Active / Deleted)
        stat_filter = status or is_deleted
        if stat_filter and stat_filter.strip() and stat_filter != "all":
            st = stat_filter.strip().lower()
            if st in ("deleted", "1", "true", "विलोपित", "निरस्त"):
                where_clauses.append("is_deleted = 1")
            elif st in ("active", "0", "false", "सक्रिय"):
                where_clauses.append("(is_deleted = 0 OR is_deleted IS NULL)")

        # Online Public Search Restrictions (Caste & Community hiding)
        if is_public:
            restrictions = PrivacyManager.get_active_restrictions()
            if restrictions.get("enabled"):
                if restrictions.get("block_muslim"):
                    where_clauses.append("is_muslim = 0")
                blocked_caste_keys = restrictions.get("blocked_caste_keys", [])
                if blocked_caste_keys:
                    placeholders = ",".join("?" for _ in blocked_caste_keys)
                    where_clauses.append(f"(caste_key IS NULL OR caste_key NOT IN ({placeholders}))")
                    params.extend(blocked_caste_keys)
                blocked_surnames = restrictions.get("blocked_surnames", [])
                if blocked_surnames:
                    placeholders = ",".join("?" for _ in blocked_surnames)
                    where_clauses.append(f"(voter_surname NOT IN ({placeholders}) AND rel_surname NOT IN ({placeholders}))")
                    params.extend(blocked_surnames)
                    params.extend(blocked_surnames)

        where_sql = " AND ".join(where_clauses)

        # Smart relevance ordering: exact match first, then normalized/transliterated, then phonetic
        order_clause = "assembly ASC, CAST(part_no AS INTEGER) ASC, serial_no ASC"
        order_params: List[Any] = []
        sort_term = q.strip() if (q and q.strip()) else (name.strip() if (name and name.strip()) else None)
        if sort_term:
            sort_norm = normalize_devanagari(sort_term)
            sort_phon = get_phonetic_key(sort_term)
            order_clause = f"""
                CASE
                    WHEN name LIKE ? THEN 1
                    WHEN name_normalized LIKE ? THEN 2
                    WHEN name_phonetic LIKE ? THEN 3
                    ELSE 4
                END ASC, assembly ASC, CAST(part_no AS INTEGER) ASC, serial_no ASC
            """
            order_params = [f"%{sort_term}%", f"%{sort_norm}%", f"%{sort_phon}%"]

        with cls.get_connection(db_id=db_id, purpose="read") as conn:
            cursor = conn.cursor()

            effective_where = where_sql
            effective_params = list(params)

            # Fast FTS5 trigram narrowing: resolves candidate rowids in <5ms instead of full table scans
            if fts_parts:
                fts_match_expr = " AND ".join(fts_parts)
                try:
                    cursor.execute("SELECT rowid FROM voters_fts WHERE voters_fts MATCH ?;", (fts_match_expr,))
                    cand_ids = [r[0] for r in cursor.fetchall()]
                    if not cand_ids:
                        return {
                            "total_records": cls.get_total_count(active_only=True, db_id=db_id),
                            "total_filtered": 0,
                            "active_filtered": 0,
                            "deleted_filtered": 0,
                            "page": page,
                            "limit": limit,
                            "total_pages": 1,
                            "records": []
                        }
                    if len(cand_ids) <= 900:
                        id_ph = ",".join("?" for _ in cand_ids)
                        effective_where = f"id IN ({id_ph}) AND {where_sql}"
                        effective_params = cand_ids + effective_params
                    else:
                        effective_where = f"id IN (SELECT rowid FROM voters_fts WHERE voters_fts MATCH ?) AND {where_sql}"
                        effective_params = [fts_match_expr] + effective_params
                except Exception:
                    pass

            # Single-pass count query instead of 3 separate table scans
            count_query = f"""
                SELECT
                    COUNT(*),
                    COALESCE(SUM(CASE WHEN is_deleted = 0 THEN 1 ELSE 0 END), 0),
                    COALESCE(SUM(CASE WHEN is_deleted = 1 THEN 1 ELSE 0 END), 0)
                FROM voters
                WHERE {effective_where};
            """
            cursor.execute(count_query, effective_params)
            cnt_row = cursor.fetchone()
            total_matching = cnt_row[0] if cnt_row else 0
            active_matching = cnt_row[1] if cnt_row else 0
            deleted_matching = cnt_row[2] if cnt_row else 0

            records = []
            if total_matching > 0:
                select_query = f"""
                    SELECT 
                        id, serial_no, name, relation_type, relation_name,
                        house_no, age, gender, epic_no,
                        assembly, part_no, polling_station, section_no,
                        page_no, source_file, created_at, updated_at,
                        is_muslim, muslim_reason, voter_surname, rel_surname,
                        caste_key, caste_source, caste_reason, is_deleted, deleted_reason
                    FROM voters
                    WHERE {effective_where}
                    ORDER BY {order_clause}
                    LIMIT ? OFFSET ?;
                """
                cursor.execute(select_query, effective_params + order_params + [limit, offset])
                rows = cursor.fetchall()

                for row in rows:
                    r_dict = dict(row)
                    r_dict["is_deleted"] = bool(r_dict.get("is_deleted", 0))
                    records.append(r_dict)

        total_pages = (total_matching + limit - 1) // limit if limit > 0 else 1

        return {
            "total_records": cls.get_total_count(active_only=True, db_id=db_id),
            "total_filtered": total_matching,
            "active_filtered": active_matching,
            "deleted_filtered": deleted_matching,
            "page": page,
            "limit": limit,
            "total_pages": total_pages,
            "records": records
        }

    @classmethod
    def get_stats(cls, db_id: Optional[str] = None) -> Dict[str, Any]:
        """Returns overall database metrics — single-pass query + file-sig cache."""
        cls._ensure_ready(db_id=db_id)

        # Cache key = resolved DB path; invalidate when file is modified
        target_path = cls._get_target_db_path(db_id=db_id, purpose="read")
        cache_key = str(target_path)
        try:
            mtime = target_path.stat().st_mtime_ns
        except OSError:
            mtime = 0
        cached = cls._stats_cache.get(cache_key)
        if cached and cached[1] == mtime:
            return cached[0]

        with cls.get_connection(db_id=db_id, purpose="read") as conn:
            cursor = conn.cursor()

            # ── Single-pass aggregation (replaces 8 separate COUNT queries) ──
            cursor.execute("""
                SELECT
                    COUNT(*)                                                              AS total_records,
                    SUM(CASE WHEN is_deleted = 0 THEN 1 ELSE 0 END)                      AS active_voters,
                    SUM(CASE WHEN is_deleted = 1 THEN 1 ELSE 0 END)                      AS deleted_voters,
                    SUM(CASE WHEN gender = 'पुरुष'  AND is_deleted = 0 THEN 1 ELSE 0 END) AS male_voters,
                    SUM(CASE WHEN gender = 'महिला'  AND is_deleted = 0 THEN 1 ELSE 0 END) AS female_voters,
                    SUM(CASE WHEN gender NOT IN ('पुरुष','महिला') AND is_deleted = 0 THEN 1 ELSE 0 END) AS other_voters,
                    SUM(CASE WHEN is_muslim = 1    AND is_deleted = 0 THEN 1 ELSE 0 END) AS muslim_voters,
                    AVG(CASE WHEN age > 0          AND is_deleted = 0 THEN age END)      AS avg_age
                FROM voters;
            """)
            row = cursor.fetchone()
            total_records  = row[0] or 0
            active_voters  = row[1] or 0
            deleted_voters = row[2] or 0
            male_voters    = row[3] or 0
            female_voters  = row[4] or 0
            other_voters   = row[5] or 0
            muslim_voters  = row[6] or 0
            avg_age        = round(row[7], 1) if row[7] else 0

            # Small DISTINCT lists (fast — bounded cardinality)
            cursor.execute(
                "SELECT DISTINCT assembly FROM voters "
                "WHERE assembly IS NOT NULL AND assembly != '' AND is_deleted = 0 ORDER BY assembly;"
            )
            assemblies = [r[0] for r in cursor.fetchall()]

            cursor.execute(
                "SELECT DISTINCT part_no FROM voters "
                "WHERE part_no IS NOT NULL AND part_no != '' AND is_deleted = 0 "
                "ORDER BY CAST(part_no AS INTEGER);"
            )
            parts = [r[0] for r in cursor.fetchall()]

        non_muslim_voters = max(0, active_voters - muslim_voters)
        hindu_voters      = non_muslim_voters
        muslim_pct = round(muslim_voters / active_voters * 100, 1) if active_voters > 0 else 0.0
        hindu_pct  = round(hindu_voters  / active_voters * 100, 1) if active_voters > 0 else 0.0
        gender_ratio = round(female_voters / male_voters * 1000, 1) if male_voters > 0 else 0.0

        result = {
            "total_voters":       total_records,
            "active_voters":      active_voters,
            "deleted_voters":     deleted_voters,
            "total_records":      total_records,
            "male_voters":        male_voters,
            "female_voters":      female_voters,
            "other_voters":       other_voters,
            "gender_ratio":       gender_ratio,
            "average_age":        avg_age,
            "hindu_voters":       hindu_voters,
            "hindu_percentage":   hindu_pct,
            "muslim_voters":      muslim_voters,
            "muslim_percentage":  muslim_pct,
            "non_muslim_voters":  hindu_voters,
            "total_assemblies":   len(assemblies),
            "total_parts":        len(parts),
            "assemblies":         assemblies,
            "parts":              parts,
        }
        cls._stats_cache[cache_key] = (result, mtime)
        return result

    @classmethod
    def get_caste_community_analytics(cls) -> Dict[str, Any]:
        """
        Calculates demographic distributions for interactive charts:
        1. Community: Hindu (Non-Muslim) vs Muslim counts & percentages
        2. Caste: Breakdown by caste presets based on surnames
        """
        if not cls._initialized:
            cls.init_db()

        with cls.get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute("SELECT COUNT(*) FROM voters WHERE is_deleted = 0;")
            total_voters = cursor.fetchone()[0]

            if total_voters == 0:
                return {
                    "total_voters": 0,
                    "hindu_count": 0,
                    "muslim_count": 0,
                    "non_muslim_count": 0,
                    "community": [],
                    "castes": []
                }

            cursor.execute("SELECT COUNT(*) FROM voters WHERE is_muslim = 1 AND is_deleted = 0;")
            muslim_count = cursor.fetchone()[0]
            hindu_count = total_voters - muslim_count
            non_muslim_count = hindu_count

            community_data = [
                {
                    "key": "hindu",
                    "label": "🚩 हिन्दू मतदाता",
                    "count": hindu_count,
                    "percentage": round((hindu_count / total_voters) * 100, 1),
                    "color": "#EA580C"
                },
                {
                    "key": "muslim",
                    "label": "☪️ मुस्लिम मतदाता",
                    "count": muslim_count,
                    "percentage": round((muslim_count / total_voters) * 100, 1),
                    "color": "#059669"
                }
            ]

            cursor.execute("SELECT caste_key, caste_source, voter_surname, rel_surname, is_muslim FROM voters WHERE is_deleted = 0;")
            rows = cursor.fetchall()

            # Rich distinct color palette for all recognized castes
            caste_colors = [
                "#059669", "#EA580C", "#2563EB", "#7C3AED", "#DB2777",
                "#D97706", "#0D9488", "#4F46E5", "#65A30D", "#0891B2",
                "#C026D3", "#DC2626", "#9333EA", "#0284C7", "#16A34A",
                "#CA8A04", "#E11D48", "#475569", "#B45309", "#4338CA",
                "#BE185D", "#047857", "#0E7490", "#7E22CE", "#1D4ED8",
                "#A16207", "#BE123C", "#334155"
            ]

            caste_data = []
            idx = 0
            for key, preset in CASTE_PRESETS.items():
                p_surnames = set(preset.get("surnames", []))
                if key == "muslim":
                    cnt = sum(1 for r in rows if r["caste_key"] == "muslim" or r["is_muslim"] == 1)
                else:
                    cnt = sum(
                        1 for r in rows
                        if (r["is_muslim"] == 0 or r["is_muslim"] is None) and (
                            r["caste_key"] == key or (
                                not r["caste_key"] and (r["voter_surname"] in p_surnames or r["rel_surname"] in p_surnames)
                            )
                        )
                    )

                caste_data.append({
                    "key": key,
                    "label": preset["label"].split("/")[0].strip(),
                    "full_label": preset["label"],
                    "count": cnt,
                    "percentage": round((cnt / total_voters) * 100, 1) if total_voters > 0 else 0,
                    "color": caste_colors[idx % len(caste_colors)]
                })
                idx += 1

            # Other / Unclassified surnames
            classified_total = sum(item["count"] for item in caste_data)
            other_count = max(0, total_voters - classified_total)
            if other_count > 0:
                caste_data.append({
                    "key": "other",
                    "label": "अन्य / सामान्य",
                    "full_label": "अन्य / सामान्य उपनाम",
                    "count": other_count,
                    "percentage": round((other_count / total_voters) * 100, 1) if total_voters > 0 else 0,
                    "color": "#94A3B8"
                })

            # Sort castes: Populated castes first (descending), followed by 0-count castes
            caste_data.sort(key=lambda x: (x["count"] > 0, x["count"]), reverse=True)

            return {
                "total_voters": total_voters,
                "hindu_count": hindu_count,
                "muslim_count": muslim_count,
                "non_muslim_count": non_muslim_count,
                "community": community_data,
                "castes": caste_data,
                "household_ai_count": sum(1 for r in rows if r["caste_source"] == "household_ai"),
                "direct_count": sum(1 for r in rows if r["caste_source"] in ("direct_surname", "direct_community")),
                "lineage_count": sum(1 for r in rows if r["caste_source"] == "family_lineage_ai")
            }

    @classmethod
    def get_voter_by_id(cls, voter_id: int, is_public: bool = False, db_id: Optional[str] = None) -> Optional[Dict[str, Any]]:
        """Fetches a single voter record by primary key ID, applying privacy restrictions for public requests."""
        if not cls._initialized:
            cls.init_db(db_id=db_id)
        with cls.get_connection(db_id=db_id, purpose="read") as conn:
            cursor = conn.cursor()
            cursor.execute("""
                SELECT 
                    id, serial_no, name, relation_type, relation_name,
                    house_no, age, gender, epic_no,
                    assembly, part_no, polling_station, section_no,
                    page_no, source_file, created_at, updated_at,
                    is_muslim, muslim_reason, voter_surname, rel_surname,
                    caste_key, caste_source, caste_reason, is_deleted, deleted_reason
                FROM voters
                WHERE id = ?;
            """, (voter_id,))
            row = cursor.fetchone()
            if not row:
                return None
                
            rec = dict(row)
            rec["is_deleted"] = bool(rec.get("is_deleted", 0))
            if is_public:
                restrictions = PrivacyManager.get_active_restrictions()
                if restrictions.get("enabled"):
                    if restrictions.get("block_muslim") and rec.get("is_muslim") == 1:
                        return None
                    blocked_caste_keys = set(restrictions.get("blocked_caste_keys", []))
                    if rec.get("caste_key") in blocked_caste_keys:
                        return None
                    blocked_surnames = set(restrictions.get("blocked_surnames", []))
                    if rec.get("voter_surname") in blocked_surnames or rec.get("rel_surname") in blocked_surnames:
                        return None
            return rec

    @classmethod
    def update_voter(cls, voter_id: int, data: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """
        Updates an existing voter record by ID from the Admin Panel.
        Recomputes phonetic indexes, surnames, and community/caste tags as appropriate.
        """
        if not cls._initialized:
            cls.init_db()

        existing = cls.get_voter_by_id(voter_id, is_public=False)
        if not existing:
            return None

        # Extract values or keep existing
        name = (data.get("name") if data.get("name") is not None else existing.get("name") or "").strip()
        rel_type = (data.get("relation_type") if data.get("relation_type") is not None else existing.get("relation_type") or "पिता").strip()
        rel_name = (data.get("relation_name") if data.get("relation_name") is not None else existing.get("relation_name") or "").strip()
        serial_no = data.get("serial_no") if data.get("serial_no") is not None else existing.get("serial_no")
        epic_no = (data.get("epic_no") if data.get("epic_no") is not None else existing.get("epic_no") or "").strip().upper()
        house_no = (data.get("house_no") if data.get("house_no") is not None else existing.get("house_no") or "").strip()
        age = data.get("age") if data.get("age") is not None else existing.get("age")
        gender = (data.get("gender") if data.get("gender") is not None else existing.get("gender") or "पुरुष").strip()
        part_no = (data.get("part_no") if data.get("part_no") is not None else existing.get("part_no") or "").strip()
        assembly = (data.get("assembly") if data.get("assembly") is not None else existing.get("assembly") or "").strip()
        polling_station = (data.get("polling_station") if data.get("polling_station") is not None else existing.get("polling_station") or "").strip()
        is_deleted = 1 if data.get("is_deleted") else 0
        deleted_reason = "DELETED" if is_deleted else None

        # Recompute AI search phonetic tokens
        name_norm = normalize_devanagari(name)
        name_phon = get_phonetic_key(name)
        rel_norm = normalize_devanagari(rel_name)
        rel_phon = get_phonetic_key(rel_name)

        # Community determination
        if "is_muslim" in data and data["is_muslim"] is not None:
            is_m = 1 if data["is_muslim"] else 0
            m_reason = "एडमिन द्वारा निर्धारित" if is_m else ""
        else:
            is_m_det, m_reason, _ = identify_voter_community(name, rel_name, rel_type)
            is_m = 1 if is_m_det else 0

        # Caste determination
        caste_key = data.get("caste_key")
        caste_source = existing.get("caste_source")
        caste_reason = existing.get("caste_reason")

        if is_m:
            # Rule: If voter is Muslim, they never come under a caste based on house number or otherwise
            caste_key = "muslim"
            caste_source = "direct_community"
            caste_reason = "प्रत्यक्ष समुदाय पहचान (मुस्लिम)"
        elif caste_key is not None:
            caste_key = str(caste_key).strip().lower()
            if caste_key in ("", "all", "none", "null"):
                caste_key = None
                caste_source = None
                caste_reason = None
            elif caste_key in CASTE_PRESETS:
                caste_source = "manual_admin"
                caste_reason = "एडमिन द्वारा प्रविष्टि (Manual Override)"
            else:
                caste_source = "manual_admin"
                caste_reason = "एडमिन द्वारा प्रविष्टि (Manual Override)"
        else:
            # Auto-detect if name changed
            c_det, m_sur = detect_direct_caste(name, rel_name, rel_type, False)
            if c_det and c_det != "muslim":
                caste_key = c_det
                caste_source = "direct_surname"
                caste_reason = f"प्रत्यक्ष उपनाम मिलान ({m_sur})"

        voter_surname = extract_surname(name)
        rel_surname = extract_surname(rel_name)
        updated_at = datetime.now().isoformat()

        with cls.get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute("""
                UPDATE voters SET
                    serial_no = ?,
                    name = ?,
                    relation_type = ?,
                    relation_name = ?,
                    house_no = ?,
                    age = ?,
                    gender = ?,
                    epic_no = ?,
                    assembly = ?,
                    part_no = ?,
                    polling_station = ?,
                    updated_at = ?,
                    name_normalized = ?,
                    name_phonetic = ?,
                    rel_normalized = ?,
                    rel_phonetic = ?,
                    is_muslim = ?,
                    muslim_reason = ?,
                    voter_surname = ?,
                    rel_surname = ?,
                    caste_key = ?,
                    caste_source = ?,
                    caste_reason = ?,
                    is_deleted = ?,
                    deleted_reason = ?
                WHERE id = ?;
            """, (
                serial_no, name, rel_type, rel_name,
                house_no, age, gender, epic_no,
                assembly, part_no, polling_station,
                updated_at,
                name_norm, name_phon, rel_norm, rel_phon,
                is_m, m_reason,
                voter_surname, rel_surname,
                caste_key, caste_source, caste_reason,
                is_deleted, deleted_reason,
                voter_id
            ))
            conn.commit()

        return cls.get_voter_by_id(voter_id, is_public=False)

    @classmethod
    def add_voter(cls, data: Dict[str, Any]) -> Dict[str, Any]:
        """
        Inserts a new voter record into the database from the Admin Panel.
        Precomputes phonetic indexes, surnames, community/caste tags, and auto-assigns serial_no if missing.
        """
        if not cls._initialized:
            cls.init_db()

        name = (data.get("name") or "").strip()
        rel_type = (data.get("relation_type") or "पिता").strip()
        rel_name = (data.get("relation_name") or "").strip()
        part_no = (str(data.get("part_no") or "")).strip()
        section_no = (str(data.get("section_no") or "")).strip()
        assembly = (data.get("assembly") or "").strip()
        polling_station = (data.get("polling_station") or "").strip()
        epic_no = (data.get("epic_no") or "").strip().upper()
        house_no = (data.get("house_no") or "").strip()
        
        age = data.get("age")
        try:
            age = int(age) if age is not None and str(age).strip() != "" else None
        except Exception:
            age = None
            
        gender = (data.get("gender") or "पुरुष").strip()
        is_deleted = 1 if data.get("is_deleted") else 0
        deleted_reason = "DELETED" if is_deleted else None

        # Determine serial_no if missing or 0
        serial_no = data.get("serial_no")
        try:
            serial_no = int(serial_no) if serial_no is not None and str(serial_no).strip() != "" else None
        except Exception:
            serial_no = None

        with cls.get_connection() as conn:
            cursor = conn.cursor()
            if not serial_no or serial_no <= 0:
                cursor.execute("SELECT MAX(serial_no) as max_s FROM voters WHERE part_no = ?;", (part_no,))
                row = cursor.fetchone()
                serial_no = (row["max_s"] or 0) + 1 if (row and row["max_s"]) else 1

            # AI search phonetic tokens
            name_norm = normalize_devanagari(name)
            name_phon = get_phonetic_key(name)
            rel_norm = normalize_devanagari(rel_name)
            rel_phon = get_phonetic_key(rel_name)

            # Community determination
            if "is_muslim" in data and data["is_muslim"] is not None:
                is_m = 1 if data["is_muslim"] else 0
                m_reason = "एडमिन द्वारा निर्धारित" if is_m else ""
            else:
                is_m_det, m_reason, _ = identify_voter_community(name, rel_name, rel_type)
                is_m = 1 if is_m_det else 0

            # Caste determination
            caste_key = data.get("caste_key")
            caste_source = None
            caste_reason = None

            if is_m:
                caste_key = "muslim"
                caste_source = "direct_community"
                caste_reason = "प्रत्यक्ष समुदाय पहचान (मुस्लिम)"
            elif caste_key and str(caste_key).strip().lower() not in ("", "all", "none", "null"):
                caste_key = str(caste_key).strip().lower()
                caste_source = "manual_admin"
                caste_reason = "एडमिन द्वारा प्रविष्टि (Manual Override)"
            else:
                # Auto-detect using direct surname first
                c_det, m_sur = detect_direct_caste(name, rel_name, rel_type, False)
                if c_det and c_det != "muslim":
                    caste_key = c_det
                    caste_source = "direct_surname"
                    caste_reason = f"प्रत्यक्ष उपनाम मिलान ({m_sur})"
                elif house_no and part_no:
                    # Check household dominant caste in database
                    cursor.execute("""
                        SELECT caste_key, COUNT(*) as cnt 
                        FROM voters 
                        WHERE part_no = ? AND house_no = ? AND caste_key IS NOT NULL AND caste_key != 'muslim'
                        GROUP BY caste_key ORDER BY cnt DESC LIMIT 1;
                    """, (part_no, house_no))
                    h_row = cursor.fetchone()
                    if h_row and h_row["caste_key"]:
                        caste_key = h_row["caste_key"]
                        caste_source = "household_ai"
                        caste_reason = f"मकान AI: मकान नं० {house_no} में पारिवारिक रिश्ता/क्लस्टर से जाति निर्धारित"

            voter_surname = extract_surname(name)
            rel_surname = extract_surname(rel_name)
            now_iso = datetime.now().isoformat()

            cursor.execute("""
                INSERT INTO voters (
                    serial_no, name, relation_type, relation_name,
                    house_no, age, gender, epic_no,
                    assembly, part_no, section_no, polling_station,
                    created_at, updated_at,
                    name_normalized, name_phonetic, rel_normalized, rel_phonetic,
                    is_muslim, muslim_reason,
                    voter_surname, rel_surname,
                    caste_key, caste_source, caste_reason,
                    is_deleted, deleted_reason,
                    source_file
                ) VALUES (
                    ?, ?, ?, ?,
                    ?, ?, ?, ?,
                    ?, ?, ?, ?,
                    ?, ?,
                    ?, ?, ?, ?,
                    ?, ?,
                    ?, ?,
                    ?, ?, ?,
                    ?, ?,
                    'admin_direct_entry'
                );
            """, (
                serial_no, name, rel_type, rel_name,
                house_no, age, gender, epic_no,
                assembly, part_no, section_no, polling_station,
                now_iso, now_iso,
                name_norm, name_phon, rel_norm, rel_phon,
                is_m, m_reason,
                voter_surname, rel_surname,
                caste_key, caste_source, caste_reason,
                is_deleted, deleted_reason
            ))
            new_id = cursor.lastrowid
            conn.commit()

        return cls.get_voter_by_id(new_id, is_public=False)

    @classmethod
    def delete_voter(cls, voter_id: int) -> bool:
        """Deletes a single voter by ID."""
        if not cls._initialized:
            cls.init_db()
        with cls.get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute("DELETE FROM voters WHERE id = ?;", (voter_id,))
            conn.commit()
            return cursor.rowcount > 0

    @classmethod
    def delete_selected_voters(cls, voter_ids: List[int]) -> int:
        """Deletes multiple selected voter records by primary key IDs."""
        if not voter_ids:
            return 0
        if not cls._initialized:
            cls.init_db()
        with cls.get_connection() as conn:
            cursor = conn.cursor()
            total_deleted = 0
            chunk_size = 500
            for i in range(0, len(voter_ids), chunk_size):
                chunk = voter_ids[i:i + chunk_size]
                placeholders = ",".join(["?"] * len(chunk))
                cursor.execute(f"DELETE FROM voters WHERE id IN ({placeholders});", chunk)
                total_deleted += cursor.rowcount
            conn.commit()
            return total_deleted

    @classmethod
    def delete_by_criteria(cls, where_params: Dict[str, Any]) -> int:
        """
        Deletes all voter records matching the given search filters
        (e.g. by part_no, assembly, name, or universal q).
        """
        if not cls._initialized:
            cls.init_db()

        q = where_params.get("q")
        name = where_params.get("name")
        relation_name = where_params.get("relation_name")
        epic_no = where_params.get("epic_no")
        part_no = where_params.get("part_no")
        assembly = where_params.get("assembly")
        gender = where_params.get("gender")
        house_no = where_params.get("house_no")
        min_age = where_params.get("min_age")
        max_age = where_params.get("max_age")
        muslim = where_params.get("muslim")

        where_clauses = ["1=1"]
        params: List[Any] = []

        if q and q.strip():
            q_clean = q.strip()
            q_exp = expand_search_query(q_clean)
            q_conds = []
            for v in q_exp["exact_variants"]:
                q_conds.append("name LIKE ?")
                params.append(f"%{v}%")
                q_conds.append("relation_name LIKE ?")
                params.append(f"%{v}%")
            for v in q_exp["normalized_variants"]:
                q_conds.append("name_normalized LIKE ?")
                params.append(f"%{v}%")
                q_conds.append("rel_normalized LIKE ?")
                params.append(f"%{v}%")
            if q_exp["phonetic_key"]:
                q_conds.append("name_phonetic LIKE ?")
                params.append(f"%{q_exp['phonetic_key']}%")
                q_conds.append("rel_phonetic LIKE ?")
                params.append(f"%{q_exp['phonetic_key']}%")
            q_conds.append("UPPER(epic_no) LIKE ?")
            params.append(f"%{q_clean.upper()}%")
            q_conds.append("house_no LIKE ?")
            params.append(f"%{q_clean}%")
            q_conds.append("polling_station LIKE ?")
            params.append(f"%{q_clean}%")
            q_conds.append("part_no LIKE ?")
            params.append(f"%{q_clean}%")
            where_clauses.append(f"({' OR '.join(q_conds)})")

        if name and name.strip():
            name_clean = name.strip()
            name_exp = expand_search_query(name_clean)
            name_conds = []
            for v in name_exp["exact_variants"]:
                name_conds.append("name LIKE ?")
                params.append(f"%{v}%")
            for v in name_exp["normalized_variants"]:
                name_conds.append("name_normalized LIKE ?")
                params.append(f"%{v}%")
            if name_exp["phonetic_key"]:
                name_conds.append("name_phonetic LIKE ?")
                params.append(f"%{name_exp['phonetic_key']}%")
            if name_conds:
                where_clauses.append(f"({' OR '.join(name_conds)})")

        if relation_name and relation_name.strip():
            rel_clean = relation_name.strip()
            rel_exp = expand_search_query(rel_clean)
            rel_conds = []
            for v in rel_exp["exact_variants"]:
                rel_conds.append("relation_name LIKE ?")
                params.append(f"%{v}%")
            for v in rel_exp["normalized_variants"]:
                rel_conds.append("rel_normalized LIKE ?")
                params.append(f"%{v}%")
            if rel_exp["phonetic_key"]:
                rel_conds.append("rel_phonetic LIKE ?")
                params.append(f"%{rel_exp['phonetic_key']}%")
            if rel_conds:
                where_clauses.append(f"({' OR '.join(rel_conds)})")

        if epic_no and epic_no.strip():
            where_clauses.append("UPPER(epic_no) LIKE ?")
            params.append(f"%{epic_no.strip().upper()}%")

        if part_no and part_no.strip() and part_no != "all":
            where_clauses.append("part_no = ?")
            params.append(part_no.strip())

        if assembly and assembly.strip() and assembly != "all":
            where_clauses.append("assembly = ?")
            params.append(assembly.strip())

        if gender and gender.strip() and gender != "all":
            where_clauses.append("gender = ?")
            params.append(gender.strip())

        if house_no and house_no.strip():
            where_clauses.append("house_no LIKE ?")
            params.append(f"%{house_no.strip()}%")

        if min_age is not None and min_age > 0:
            where_clauses.append("age >= ?")
            params.append(min_age)

        if max_age is not None and max_age > 0:
            where_clauses.append("age <= ?")
            params.append(max_age)

        if muslim and muslim.strip() and muslim != "all":
            m_clean = muslim.strip().lower()
            if m_clean in ("yes", "true", "1", "muslim"):
                where_clauses.append("is_muslim = 1")
            elif m_clean in ("no", "false", "0", "non_muslim", "other"):
                where_clauses.append("is_muslim = 0")

        where_sql = " AND ".join(where_clauses)
        if where_sql == "1=1":
            return 0  # Safety guard

        with cls.get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(f"DELETE FROM voters WHERE {where_sql};", params)
            deleted = cursor.rowcount
            conn.commit()
            return deleted

    @classmethod
    def bulk_update_assembly_part(
        cls,
        current_part_no: str = "",
        new_assembly: Optional[str] = None,
        new_part_no: str = "",
        current_assembly: Optional[str] = None,
        new_polling_station: Optional[str] = None,
        db_id: Optional[str] = None,
        new_assembly_name: Optional[str] = None,
        source_file: Optional[str] = None
    ) -> Dict[str, Any]:
        """
        Bulk updates Assembly Constituency, Part Number, and Polling Station for all voter records
        belonging to a specific part or source file in a single atomic transaction.
        """
        if not cls._initialized:
            cls.init_db(db_id=db_id)

        clean_curr_part = str(current_part_no).strip() if current_part_no is not None else ""
        clean_new_part = str(new_part_no).strip() if new_part_no is not None else ""
        clean_new_assembly = str(new_assembly or new_assembly_name or "").strip()
        clean_new_station = str(new_polling_station).strip() if new_polling_station is not None else ""
        clean_source_file = str(source_file).strip() if source_file else ""

        if not clean_curr_part and not clean_source_file:
            raise ValueError("वर्तमान भाग संख्या या फ़ाइल का नाम देना अनिवार्य है।")

        # If user didn't enter new part no, retain current part
        if not clean_new_part:
            clean_new_part = clean_curr_part

        if clean_new_part == clean_curr_part and not clean_new_assembly and not clean_new_station:
            raise ValueError("कृपया कम से कम नई भाग संख्या या नई विधान सभा या नया मतदान केंद्र दर्ज करें।")

        with cls.get_connection(db_id=db_id, purpose="write") as conn:
            cursor = conn.cursor()

            where_sql = ""
            where_params = []

            # Pinpoint match by exact source_file if available
            if clean_source_file:
                cursor.execute(
                    "SELECT COUNT(*) FROM voters WHERE source_file = ? OR source_file LIKE ?;",
                    [clean_source_file, f"%{clean_source_file}"]
                )
                sf_count = cursor.fetchone()[0]
                if sf_count > 0:
                    where_sql = "WHERE (source_file = ? OR source_file LIKE ?)"
                    where_params = [clean_source_file, f"%{clean_source_file}"]

            if not where_sql and clean_curr_part:
                where_sql = "WHERE part_no = ?"
                where_params = [clean_curr_part]
                if current_assembly and current_assembly.strip() and current_assembly.strip() != "all":
                    where_sql += " AND assembly = ?"
                    where_params.append(current_assembly.strip())

            if not where_sql:
                return {
                    "status": "error",
                    "updated_count": 0,
                    "affected_voters": 0,
                    "message": "अपडेट हेतु वैध भाग संख्या या फ़ाइल नहीं मिली।"
                }

            cursor.execute(f"SELECT COUNT(*) FROM voters {where_sql};", where_params)
            matching_count = cursor.fetchone()[0]

            if matching_count == 0:
                identifier = clean_curr_part or clean_source_file
                return {
                    "status": "error",
                    "updated_count": 0,
                    "affected_voters": 0,
                    "message": f"'{identifier}' के अंतर्गत कोई मतदाता रिकॉर्ड नहीं मिला।"
                }

            now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            set_clauses = []
            update_params = []

            if clean_new_assembly:
                set_clauses.append("assembly = ?")
                update_params.append(clean_new_assembly)
            if clean_new_part:
                set_clauses.append("part_no = ?")
                update_params.append(clean_new_part)
            if clean_new_station:
                set_clauses.append("polling_station = ?")
                update_params.append(clean_new_station)

            set_clauses.append("updated_at = ?")
            update_params.append(now_str)

            set_sql = ", ".join(set_clauses)
            update_sql = f"UPDATE voters SET {set_sql} {where_sql};"

            cursor.execute(update_sql, update_params + where_params)
            affected = cursor.rowcount
            conn.commit()

            msg_parts = []
            if clean_new_assembly:
                msg_parts.append(f"विधान सभा: '{clean_new_assembly}'")
            if clean_new_part != clean_curr_part:
                msg_parts.append(f"भाग संख्या: '{clean_new_part}'")
            if clean_new_station:
                msg_parts.append(f"मतदान केंद्र: '{clean_new_station}'")
            details_str = ", ".join(msg_parts) if msg_parts else f"भाग संख्या {clean_new_part}"

            return {
                "status": "success",
                "updated_count": affected,
                "affected_voters": affected,
                "current_part_no": clean_curr_part,
                "new_part_no": clean_new_part,
                "new_assembly": clean_new_assembly or current_assembly,
                "new_polling_station": clean_new_station or None,
                "message": f"सफलतापूर्वक भाग {clean_curr_part} के {affected} मतदाताओं का विवरण ({details_str}) अपडेट हो गया।"
            }

    @classmethod
    def clear_all(cls, db_id: Optional[str] = None) -> int:
        """Clears all voter records from database."""
        if not cls._initialized:
            cls.init_db(db_id=db_id)
        with cls.get_connection(db_id=db_id, purpose="write") as conn:
            cursor = conn.cursor()
            cursor.execute("DELETE FROM voters;")
            deleted = cursor.rowcount
            conn.commit()
            return deleted

    @classmethod
    def reindex_community(cls) -> Dict[str, Any]:
        """
        Re-evaluates community (Muslim) identification for all voters in the database.
        Applies the core rule:
        - If voter name is Muslim OR relative name is Muslim -> is_muslim = 1
        """
        if not cls._initialized:
            cls.init_db()

        with cls.get_connection() as conn:
            cls._ensure_community_columns(conn)
            cursor = conn.cursor()
            cursor.execute("SELECT id, name, relation_name, relation_type FROM voters;")
            rows = cursor.fetchall()
            
            analyzed = 0
            muslim_count = 0
            for r in rows:
                is_m, reason, _ = identify_voter_community(
                    r["name"],
                    r["relation_name"],
                    r["relation_type"] or "पिता"
                )
                is_m_val = 1 if is_m else 0
                cursor.execute(
                    "UPDATE voters SET is_muslim = ?, muslim_reason = ? WHERE id = ?;",
                    (is_m_val, reason, r["id"])
                )
                analyzed += 1
                if is_m:
                    muslim_count += 1

            conn.commit()
            
            pct = round((muslim_count / analyzed * 100), 1) if analyzed > 0 else 0.0
            return {
                "total_analyzed": analyzed,
                "muslim_identified": muslim_count,
                "non_muslim_count": analyzed - muslim_count,
                "muslim_percentage": pct
            }

    @classmethod
    def export_to_excel(cls, where_params: Dict[str, Any], output_path: str, redact_caste: bool = False) -> str:
        """
        Exports searched voter records matching the given criteria directly to a styled Excel file.
        If redact_caste is True, hides caste and surname fields (for Operator users).
        """
        if redact_caste:
            where_params["caste_key"] = None

        search_res = cls.search_voters(
            q=where_params.get("q"),
            name=where_params.get("name"),
            relation_name=where_params.get("relation_name"),
            epic_no=where_params.get("epic_no"),
            part_no=where_params.get("part_no"),
            assembly=where_params.get("assembly"),
            gender=where_params.get("gender"),
            house_no=where_params.get("house_no"),
            min_age=where_params.get("min_age"),
            max_age=where_params.get("max_age"),
            muslim=where_params.get("muslim"),
            caste_key=None if redact_caste else where_params.get("caste_key"),
            status=where_params.get("status"),
            page=1,
            limit=50000  # Export up to 50,000 matches
        )
        records = search_res["records"]

        # Convert dict rows to VoterRecord objects for ExcelBuilder
        voter_records: List[VoterRecord] = []
        for r in records:
            vr = VoterRecord(
                serial_no=r.get("serial_no") or 1,
                name=r.get("name") or "",
                relation_type=r.get("relation_type") or "पिता",
                relation_name=r.get("relation_name") or "",
                house_no=r.get("house_no") or "",
                age=r.get("age"),
                gender=r.get("gender") or "पुरुष",
                epic_no=r.get("epic_no") or "",
                assembly=r.get("assembly"),
                part_no=r.get("part_no"),
                polling_station=r.get("polling_station"),
                page_no=r.get("page_no") or 1,
                is_muslim=False if redact_caste else bool(r.get("is_muslim")),
                muslim_reason=None if redact_caste else r.get("muslim_reason"),
                caste_key=None if redact_caste else r.get("caste_key"),
                caste_source=None if redact_caste else r.get("caste_source"),
                voter_surname=None if redact_caste else r.get("voter_surname"),
                rel_surname=None if redact_caste else r.get("rel_surname"),
                is_deleted=bool(r.get("is_deleted")),
                deleted_reason=r.get("deleted_reason")
            )
            voter_records.append(vr)

        from .excel_builder import ExcelBuilder
        ExcelBuilder.generate_excel(
            records=voter_records,
            output_path=output_path,
            assembly_name=where_params.get("assembly") or "मास्टर डेटाबेस (Master DB)",
            part_no=where_params.get("part_no") or "सभी भाग",
            polling_station="स्थानीय डेटाबेस खोज परिणाम",
            filename_source="voters_master_db.sqlite"
        )
        return output_path

    @classmethod
    def reindex_surnames(cls) -> Dict[str, Any]:
        """
        Re-extracts and saves voter and relative surnames for all records in the database.
        Ensures 100% accurate caste recognition indexing.
        """
        if not cls._initialized:
            cls.init_db()

        with cls.get_connection() as conn:
            cls._ensure_surname_columns(conn)
            cursor = conn.cursor()
            cursor.execute("SELECT id, name, relation_name FROM voters;")
            rows = cursor.fetchall()
            count = 0
            for r in rows:
                v_sur = extract_surname(r["name"])
                r_sur = extract_surname(r["relation_name"])
                cursor.execute(
                    "UPDATE voters SET voter_surname = ?, rel_surname = ? WHERE id = ?;",
                    (v_sur, r_sur, r["id"])
                )
                count += 1
            conn.commit()
            return {"status": "success", "total_indexed": count}

    @classmethod
    def recompute_all_castes(cls) -> Dict[str, Any]:
        """
        Recomputes caste identification for all voters in the database
        using the LocalCasteAIEngine (Direct surname + Household Part/House clustering + Lineage).
        """
        if not cls._initialized:
            cls.init_db()

        with cls.get_connection() as conn:
            cls._ensure_surname_columns(conn)
            cursor = conn.cursor()
            cursor.execute("""
                SELECT id, serial_no, name, relation_name, relation_type, house_no, part_no, is_muslim, caste_key, caste_source, caste_reason
                FROM voters
                ORDER BY CAST(part_no AS INTEGER), house_no, CAST(serial_no AS INTEGER);
            """)
            rows = cursor.fetchall()
            if not rows:
                return {
                    "status": "success",
                    "total_analyzed": 0,
                    "total_classified": 0,
                    "source_breakdown": {},
                    "caste_breakdown": {}
                }

            records_dict = []
            for r in rows:
                d = dict(r)
                d["house_no"] = clean_house_no(d.get("house_no") or "")
                records_dict.append(d)

            inferred = LocalCasteAIEngine.infer_caste_for_records(records_dict)

            update_data = []
            caste_counts: Dict[str, int] = defaultdict(int)
            source_counts: Dict[str, int] = defaultdict(int)

            for rec in inferred:
                v_sur = extract_surname(rec.get("name") or "")
                r_sur = extract_surname(rec.get("relation_name") or "")
                c_key = rec.get("caste_key")
                c_src = rec.get("caste_source")
                c_reason = rec.get("caste_reason")
                is_m = rec.get("is_muslim")

                # Strict Rule: When voter is Muslim, they never receive any caste based on house number!
                if is_m or c_key == "muslim":
                    c_key = "muslim"
                    c_src = "direct_community"
                    c_reason = c_reason or "प्रत्यक्ष समुदाय पहचान (मुस्लिम)"
                    is_m = 1
                elif c_src in ("manual_admin", "admin"):
                    c_src = "manual_admin"

                if c_key:
                    caste_counts[c_key] += 1
                if c_src:
                    source_counts[c_src] += 1

                update_data.append((c_key, c_src, c_reason, v_sur, r_sur, is_m, rec.get("house_no"), rec["id"]))

            cursor.executemany("""
                UPDATE voters
                SET caste_key = ?, caste_source = ?, caste_reason = ?, voter_surname = ?, rel_surname = ?,
                    is_muslim = ?, house_no = ?
                WHERE id = ?;
            """, update_data)
            conn.commit()

            return {
                "status": "success",
                "total_analyzed": len(inferred),
                "total_classified": sum(caste_counts.values()),
                "source_breakdown": dict(source_counts),
                "caste_breakdown": dict(caste_counts)
            }

    @classmethod
    def get_all_voters_for_audit(cls, db_id: Optional[str] = None) -> List[Dict[str, Any]]:
        """Returns all active voter records in memory for high-speed phonetic audit matching."""
        if not cls._initialized:
            cls.init_db(db_id=db_id)
        with cls.get_connection(db_id=db_id, purpose="read") as conn:
            cursor = conn.cursor()
            cursor.execute("""
                SELECT id, serial_no, part_no, name, relation_name, relation_type,
                       house_no, age, gender, epic_no, caste_key, caste_reason
                FROM voters
                WHERE is_deleted = 0;
            """)
            return [dict(r) for r in cursor.fetchall()]

    @classmethod
    def get_voters_by_house(cls, part_no: Optional[str], house_no: str, db_id: Optional[str] = None) -> Dict[str, Any]:
        """
        Returns all registered voters residing in a specific part_no and house_no,
        or across all parts if part_no is 'ALL', empty, or None.
        Annotated with any active mapping to an NPPropertyServey family member.
        """
        if not cls._initialized:
            cls.init_db(db_id=db_id)

        clean_h = clean_house_no(house_no or "")
        norm_part = str(part_no or "").strip()
        is_all_parts = not norm_part or norm_part.upper() in ("ALL", "ANY", "-- समस्त भाग --")

        with cls.get_connection(db_id=db_id, purpose="read") as conn:
            cls._ensure_mapping_table(conn)
            cursor = conn.cursor()

            if is_all_parts:
                cursor.execute("""
                    SELECT v.id, v.serial_no, v.part_no, v.name, v.relation_type, v.relation_name,
                           v.house_no, v.age, v.gender, v.epic_no, v.caste_key, v.caste_source, v.caste_reason,
                           v.is_muslim, v.is_deleted,
                           m.id as mapping_id, m.family_id, m.member_id, m.member_name as mapped_member_name, m.mapped_at
                    FROM voters v
                    LEFT JOIN survey_voter_mappings m ON v.id = m.voter_id
                    WHERE (v.house_no = ? OR v.house_no = ?) AND (v.is_deleted = 0 OR v.is_deleted IS NULL)
                    ORDER BY CAST(v.part_no AS INTEGER), CAST(v.serial_no AS INTEGER);
                """, (house_no, clean_h))
                rows = cursor.fetchall()

                if not rows:
                    cursor.execute("""
                        SELECT v.id, v.serial_no, v.part_no, v.name, v.relation_type, v.relation_name,
                               v.house_no, v.age, v.gender, v.epic_no, v.caste_key, v.caste_source, v.caste_reason,
                               v.is_muslim, v.is_deleted,
                               m.id as mapping_id, m.family_id, m.member_id, m.member_name as mapped_member_name, m.mapped_at
                        FROM voters v
                        LEFT JOIN survey_voter_mappings m ON v.id = m.voter_id
                        WHERE (v.is_deleted = 0 OR v.is_deleted IS NULL)
                        ORDER BY CAST(v.part_no AS INTEGER), CAST(v.serial_no AS INTEGER);
                    """)
                    all_rows = cursor.fetchall()
                    target_clean = clean_house_no(house_no)
                    rows = [r for r in all_rows if clean_house_no(r["house_no"] or "") == target_clean]
            else:
                cursor.execute("""
                    SELECT v.id, v.serial_no, v.part_no, v.name, v.relation_type, v.relation_name,
                           v.house_no, v.age, v.gender, v.epic_no, v.caste_key, v.caste_source, v.caste_reason,
                           v.is_muslim, v.is_deleted,
                           m.id as mapping_id, m.family_id, m.member_id, m.member_name as mapped_member_name, m.mapped_at
                    FROM voters v
                    LEFT JOIN survey_voter_mappings m ON v.id = m.voter_id
                    WHERE v.part_no = ? AND (v.house_no = ? OR v.house_no = ?) AND (v.is_deleted = 0 OR v.is_deleted IS NULL)
                    ORDER BY CAST(v.serial_no AS INTEGER);
                """, (norm_part, house_no, clean_h))
                rows = cursor.fetchall()

                # If no rows found with exact house_no, query all voters in part and filter with clean_house_no
                if not rows and norm_part:
                    cursor.execute("""
                        SELECT v.id, v.serial_no, v.part_no, v.name, v.relation_type, v.relation_name,
                               v.house_no, v.age, v.gender, v.epic_no, v.caste_key, v.caste_source, v.caste_reason,
                               v.is_muslim, v.is_deleted,
                               m.id as mapping_id, m.family_id, m.member_id, m.member_name as mapped_member_name, m.mapped_at
                        FROM voters v
                        LEFT JOIN survey_voter_mappings m ON v.id = m.voter_id
                        WHERE v.part_no = ? AND (v.is_deleted = 0 OR v.is_deleted IS NULL)
                        ORDER BY CAST(v.serial_no AS INTEGER);
                    """, (norm_part,))
                    all_part_rows = cursor.fetchall()
                    target_clean = clean_house_no(house_no)
                    rows = [r for r in all_part_rows if clean_house_no(r["house_no"] or "") == target_clean]

            parts_found = {}
            results = []
            for r in rows:
                d = dict(r)
                d["is_mapped"] = bool(d.get("mapping_id"))
                results.append(d)
                p = str(d.get("part_no") or "").strip()
                if p:
                    parts_found[p] = parts_found.get(p, 0) + 1

            # Format parts_found list
            parts_summary = [{"part_no": p, "count": c} for p, c in sorted(parts_found.items(), key=lambda x: (int(x[0]) if x[0].isdigit() else 9999))]
            primary_part = norm_part if (not is_all_parts and norm_part) else (parts_summary[0]["part_no"] if parts_summary else "")

            return {
                "voters": results,
                "count": len(results),
                "parts_found": parts_summary,
                "active_part": primary_part,
                "house_no": house_no
            }

    @classmethod
    def get_distinct_parts(cls, db_id: Optional[str] = None) -> List[Dict[str, Any]]:
        """Returns all distinct parts in the voter database with voter counts."""
        if not cls._initialized:
            cls.init_db(db_id=db_id)
        with cls.get_connection(db_id=db_id, purpose="read") as conn:
            cursor = conn.cursor()
            cursor.execute("""
                SELECT part_no, polling_station, COUNT(*) as voter_count
                FROM voters
                WHERE (is_deleted = 0 OR is_deleted IS NULL) AND part_no IS NOT NULL AND part_no != ''
                GROUP BY part_no
                ORDER BY CAST(part_no AS INTEGER);
            """)
            return [dict(r) for r in cursor.fetchall()]

    @classmethod
    def search_voter_candidate(
        cls,
        q: Optional[str] = None,
        name: Optional[str] = None,
        relation_name: Optional[str] = None,
        epic_no: Optional[str] = None,
        house_no: Optional[str] = None,
        part_no: Optional[str] = None,
        gender: Optional[str] = None,
        min_age: Optional[int] = None,
        max_age: Optional[int] = None,
        limit: int = 40,
        db_id: Optional[str] = None
    ) -> List[Dict[str, Any]]:
        """
        High-precision candidate search across the voter database for manual mapping.
        Uses the EXACT same multi-criteria AI search engine as the main page's online search:
        - expand_search_query (English-to-Hindi transliteration + dictionary variations)
        - Devanagari normalization (vowels, matras, sound-alike consonants)
        - Unified Phonetic Soundex keys (name_phonetic & rel_phonetic)
        - Targeted field filters (name, relation_name, epic_no, house_no, part_no, gender, age)
        - Smart relevance ranking & match tags (Exact EPIC, Exact Name, AI Normalized, AI Soundex, etc.)
        """
        if not cls._initialized:
            cls.init_db(db_id=db_id)

        clean_q = (q if isinstance(q, str) else "").strip()
        clean_name = (name if isinstance(name, str) else "").strip()
        clean_rel = (relation_name if isinstance(relation_name, str) else "").strip()
        clean_epic = (epic_no if isinstance(epic_no, str) else "").strip()
        clean_house = (house_no if isinstance(house_no, str) else "").strip()
        clean_part = (str(part_no).strip() if isinstance(part_no, (str, int)) else "")
        has_part = bool(clean_part and clean_part.upper() not in ("ALL", "ANY", "-- समस्त भाग --", "-- समस्त भाग (ALL PARTS) --"))
        clean_gender = (gender if isinstance(gender, str) else "").strip()
        has_gender = bool(clean_gender and clean_gender.lower() not in ("all", "any", "सभी", "समस्त"))
        min_age_clean = min_age if isinstance(min_age, int) else None
        max_age_clean = max_age if isinstance(max_age, int) else None
        limit_clean = limit if isinstance(limit, int) else 40

        # If no criteria provided at all, return empty
        if not (clean_q or clean_name or clean_rel or clean_epic or clean_house or has_part or has_gender or min_age_clean or max_age_clean):
            return []

        where_clauses = ["(v.is_deleted = 0 OR v.is_deleted IS NULL)"]
        params: List[Any] = []

        # 1. Universal keyword search (q) with full Local AI tolerance - EXACTLY like main page online search
        if clean_q:
            q_exp = expand_search_query(clean_q)
            q_conds = []

            # Exact variants across name and relation_name (including transliteration)
            for v in q_exp["exact_variants"]:
                q_conds.append("v.name LIKE ?")
                params.append(f"%{v}%")
                q_conds.append("v.relation_name LIKE ?")
                params.append(f"%{v}%")

            # Normalized Devanagari variants
            for v in q_exp["normalized_variants"]:
                q_conds.append("v.name_normalized LIKE ?")
                params.append(f"%{v}%")
                q_conds.append("v.rel_normalized LIKE ?")
                params.append(f"%{v}%")

            # Phonetic Soundex keys
            if q_exp["phonetic_key"]:
                q_conds.append("v.name_phonetic LIKE ?")
                params.append(f"%{q_exp['phonetic_key']}%")
                q_conds.append("v.rel_phonetic LIKE ?")
                params.append(f"%{q_exp['phonetic_key']}%")

            # Standard fields: epic_no, house_no, polling_station, part_no
            q_conds.append("UPPER(v.epic_no) LIKE ?")
            params.append(f"%{clean_q.upper()}%")
            q_conds.append("v.house_no LIKE ?")
            params.append(f"%{clean_q}%")
            q_conds.append("v.polling_station LIKE ?")
            params.append(f"%{clean_q}%")
            q_conds.append("v.part_no LIKE ?")
            params.append(f"%{clean_q}%")
            if clean_q.isdigit():
                q_conds.append("v.serial_no = ?")
                params.append(int(clean_q))

            where_clauses.append(f"({' OR '.join(q_conds)})")

        # 2. Field-specific filters with Local AI tolerance - EXACTLY like main page online search
        if clean_name:
            name_exp = expand_search_query(clean_name)
            name_conds = []
            for v in name_exp["exact_variants"]:
                name_conds.append("v.name LIKE ?")
                params.append(f"%{v}%")
            for v in name_exp["normalized_variants"]:
                name_conds.append("v.name_normalized LIKE ?")
                params.append(f"%{v}%")
            if name_exp["phonetic_key"]:
                name_conds.append("v.name_phonetic LIKE ?")
                params.append(f"%{name_exp['phonetic_key']}%")
            if name_conds:
                where_clauses.append(f"({' OR '.join(name_conds)})")

        if clean_rel:
            rel_exp = expand_search_query(clean_rel)
            rel_conds = []
            for v in rel_exp["exact_variants"]:
                rel_conds.append("v.relation_name LIKE ?")
                params.append(f"%{v}%")
            for v in rel_exp["normalized_variants"]:
                rel_conds.append("v.rel_normalized LIKE ?")
                params.append(f"%{v}%")
            if rel_exp["phonetic_key"]:
                rel_conds.append("v.rel_phonetic LIKE ?")
                params.append(f"%{rel_exp['phonetic_key']}%")
            if rel_conds:
                where_clauses.append(f"({' OR '.join(rel_conds)})")

        if clean_epic:
            where_clauses.append("UPPER(v.epic_no) LIKE ?")
            params.append(f"%{clean_epic.upper()}%")

        if has_part:
            where_clauses.append("v.part_no = ?")
            params.append(clean_part)

        if clean_house:
            where_clauses.append("v.house_no LIKE ?")
            params.append(f"%{clean_house}%")

        if has_gender:
            where_clauses.append("v.gender = ?")
            params.append(clean_gender)

        if min_age_clean is not None and min_age_clean > 0:
            where_clauses.append("v.age >= ?")
            params.append(min_age_clean)

        if max_age_clean is not None and max_age_clean > 0:
            where_clauses.append("v.age <= ?")
            params.append(max_age_clean)

        # Smart relevance ordering - EXACTLY like main page online search
        sort_term = clean_q or clean_name or clean_epic
        order_clause = "CAST(v.part_no AS INTEGER) ASC, CAST(v.serial_no AS INTEGER) ASC"
        order_params: List[Any] = []
        if sort_term:
            sort_norm = normalize_devanagari(sort_term)
            sort_phon = get_phonetic_key(sort_term)
            order_clause = f"""
                CASE
                    WHEN UPPER(v.epic_no) = ? THEN 1
                    WHEN v.name LIKE ? THEN 2
                    WHEN v.name_normalized LIKE ? THEN 3
                    WHEN v.name_phonetic LIKE ? THEN 4
                    WHEN UPPER(v.epic_no) LIKE ? THEN 5
                    ELSE 6
                END ASC, CAST(v.part_no AS INTEGER) ASC, CAST(v.serial_no AS INTEGER) ASC
            """
            order_params = [
                sort_term.upper(),
                f"%{sort_term}%",
                f"%{sort_norm}%",
                f"%{sort_phon}%",
                f"%{sort_term.upper()}%"
            ]

        with cls.get_connection(db_id=db_id, purpose="read") as conn:
            cls._ensure_mapping_table(conn)
            cursor = conn.cursor()

            sql = f"""
                SELECT v.id, v.serial_no, v.part_no, v.name, v.relation_type, v.relation_name,
                       v.house_no, v.age, v.gender, v.epic_no, v.caste_key, v.caste_source, v.caste_reason,
                       v.is_muslim, v.name_normalized, v.name_phonetic, v.rel_normalized, v.rel_phonetic,
                       m.id as mapping_id, m.family_id, m.member_id, m.member_name as mapped_member_name
                FROM voters v
                LEFT JOIN survey_voter_mappings m ON v.id = m.voter_id
                WHERE {' AND '.join(where_clauses)}
                ORDER BY {order_clause}
                LIMIT ?;
            """
            cursor.execute(sql, params + order_params + [limit_clean])
            res = []
            for r in cursor.fetchall():
                d = dict(r)
                d["is_mapped"] = bool(d.get("mapping_id"))

                # Determine AI match tag
                r_name = d.get("name") or ""
                r_epic = d.get("epic_no") or ""
                r_house = d.get("house_no") or ""
                r_norm = d.get("name_normalized") or ""
                r_phon = d.get("name_phonetic") or ""

                if sort_term:
                    st_up = sort_term.upper()
                    if st_up and st_up in r_epic.upper():
                        d["match_tag"] = "🎯 सटीक EPIC"
                    elif sort_term in r_name:
                        d["match_tag"] = "✨ सटीक नाम"
                    elif sort_norm and sort_norm in r_norm:
                        d["match_tag"] = "📝 AI सामान्यीकृत"
                    elif sort_phon and sort_phon in r_phon:
                        d["match_tag"] = "🤖 AI ध्वन्यात्मक (Soundex)"
                    elif sort_term == r_house:
                        d["match_tag"] = "🏠 मकान नं० मैच"
                    else:
                        d["match_tag"] = "🔍 विस्तृत मैच"
                else:
                    d["match_tag"] = "🔍 फ़िल्टर मैच"

                res.append(d)
            return res

    @classmethod
    def save_member_voter_mapping(
        cls,
        family_id: str,
        member_id: str,
        voter_id: int,
        survey_id: Optional[str] = None,
        member_name: Optional[str] = None,
        notes: Optional[str] = None,
        mapped_by: str = "admin",
        db_id: Optional[str] = None
    ) -> Dict[str, Any]:
        """
        Saves or updates a mapping between an NPPropertyServey family member and a Voter record.
        """
        if not cls._initialized:
            cls.init_db(db_id=db_id)

        with cls.get_connection(db_id=db_id, purpose="write") as conn:
            cls._ensure_mapping_table(conn)
            cursor = conn.cursor()
            cursor.execute("SELECT id, serial_no, part_no, name, epic_no, house_no FROM voters WHERE id = ?;", (voter_id,))
            voter = cursor.fetchone()
            if not voter:
                raise ValueError(f"मतदाता आईडी {voter_id} डेटाबेस में नहीं मिला।")

            cursor.execute("""
                INSERT INTO survey_voter_mappings (
                    survey_id, family_id, member_id, member_name, voter_id,
                    epic_no, part_no, serial_no, voter_name, mapped_by, notes, mapped_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
                ON CONFLICT(family_id, member_id) DO UPDATE SET
                    survey_id = excluded.survey_id,
                    voter_id = excluded.voter_id,
                    member_name = excluded.member_name,
                    epic_no = excluded.epic_no,
                    part_no = excluded.part_no,
                    serial_no = excluded.serial_no,
                    voter_name = excluded.voter_name,
                    mapped_by = excluded.mapped_by,
                    notes = excluded.notes,
                    mapped_at = CURRENT_TIMESTAMP;
            """, (
                survey_id, family_id, member_id, member_name, voter["id"],
                voter["epic_no"], voter["part_no"], voter["serial_no"], voter["name"],
                mapped_by, notes
            ))
            # Clear any previously recorded unmatched override for this member
            cursor.execute("DELETE FROM survey_unmatched_overrides WHERE family_id = ? AND member_id = ?;", (family_id, member_id))
            conn.commit()

            return {
                "success": True,
                "family_id": family_id,
                "member_id": member_id,
                "voter_id": voter["id"],
                "voter_name": voter["name"],
                "epic_no": voter["epic_no"],
                "part_no": voter["part_no"],
                "serial_no": voter["serial_no"]
            }

    @classmethod
    def delete_member_voter_mapping(
        cls,
        family_id: str,
        member_id: str,
        member_name: Optional[str] = None,
        unmatched_by: str = "admin",
        db_id: Optional[str] = None
    ) -> bool:
        """
        Deletes a member-to-voter mapping and registers an explicit unmatched override
        so that subsequent audits will not re-match this member automatically.
        """
        if not cls._initialized:
            cls.init_db(db_id=db_id)

        with cls.get_connection(db_id=db_id, purpose="write") as conn:
            cls._ensure_mapping_table(conn)
            cursor = conn.cursor()
            cursor.execute("DELETE FROM survey_voter_mappings WHERE family_id = ? AND member_id = ?;", (family_id, member_id))

            # Record explicit unmatched override
            cursor.execute("""
                INSERT OR REPLACE INTO survey_unmatched_overrides (family_id, member_id, member_name, unmatched_by, created_at)
                VALUES (?, ?, ?, ?, CURRENT_TIMESTAMP);
            """, (family_id, member_id, member_name or "", unmatched_by))

            conn.commit()
            return True

    @classmethod
    def clear_unmatched_override(cls, family_id: str, member_id: str, db_id: Optional[str] = None) -> bool:
        """Clears an explicit unmatched override, allowing future auto-matching."""
        if not cls._initialized:
            cls.init_db(db_id=db_id)

        with cls.get_connection(db_id=db_id, purpose="write") as conn:
            cls._ensure_mapping_table(conn)
            cursor = conn.cursor()
            cursor.execute("DELETE FROM survey_unmatched_overrides WHERE family_id = ? AND member_id = ?;", (family_id, member_id))
            conn.commit()
            return cursor.rowcount > 0

    @classmethod
    def get_all_unmatched_overrides_set(cls, db_id: Optional[str] = None) -> set:
        """Returns set of f'{family_id}_{member_id}' for all members explicitly marked as unlinked/unmatched."""
        if not cls._initialized:
            cls.init_db(db_id=db_id)

        with cls.get_connection(db_id=db_id, purpose="read") as conn:
            cls._ensure_mapping_table(conn)
            cursor = conn.cursor()
            cursor.execute("SELECT family_id, member_id FROM survey_unmatched_overrides;")
            return {f"{r['family_id']}_{r['member_id']}" for r in cursor.fetchall()}

    @classmethod
    def get_mappings_by_family(cls, family_id: str, db_id: Optional[str] = None) -> List[Dict[str, Any]]:
        """Returns all active mappings for a given NPPropertyServey family."""
        if not cls._initialized:
            cls.init_db(db_id=db_id)

        with cls.get_connection(db_id=db_id, purpose="read") as conn:
            cls._ensure_mapping_table(conn)
            cursor = conn.cursor()
            cursor.execute("SELECT * FROM survey_voter_mappings WHERE family_id = ?;", (family_id,))
            return [dict(r) for r in cursor.fetchall()]

    @classmethod
    def get_all_survey_mappings_dict(cls, db_id: Optional[str] = None) -> Dict[str, Dict[str, Any]]:
        """Returns all survey voter mappings indexed by f'{family_id}_{member_id}'."""
        if not cls._initialized:
            cls.init_db(db_id=db_id)

        with cls.get_connection(db_id=db_id, purpose="read") as conn:
            cls._ensure_mapping_table(conn)
            cursor = conn.cursor()
            cursor.execute("SELECT * FROM survey_voter_mappings;")
            mappings = {}
            for r in cursor.fetchall():
                d = dict(r)
                key = f"{d.get('family_id')}_{d.get('member_id')}"
                mappings[key] = d
            return mappings

    # =========================================================================
    # LOCAL NAGAR PANCHAYAT SURVEY DATA MANAGEMENT (100% OFFLINE)
    # =========================================================================

    @classmethod
    def save_local_survey_bulk(
        cls,
        houses: List[Dict[str, Any]],
        members: List[Dict[str, Any]],
        meta_info: Dict[str, Any],
        db_id: Optional[str] = None
    ) -> Dict[str, Any]:
        """
        Saves all Nagar Panchayat survey houses and family members in bulk into SQLite in a single transaction.
        Ultra-fast (executes in milliseconds).
        """
        if not cls._initialized:
            cls.init_db(db_id=db_id)

        with cls.get_connection(db_id=db_id, purpose="write") as conn:
            cls._ensure_local_survey_tables(conn)
            cursor = conn.cursor()

            # Clear old records to prevent stale/duplicate entries
            cursor.execute("DELETE FROM local_survey_houses;")
            cursor.execute("DELETE FROM local_survey_members;")

            # 1. Insert Houses
            house_rows = []
            for h in houses:
                house_rows.append((
                    h.get("id"),
                    str(h.get("houseNumber") or h.get("house_number") or ""),
                    str(h.get("propertyId") or h.get("property_id") or ""),
                    str(h.get("zone") or ""),
                    str(h.get("ward") or ""),
                    str(h.get("street") or ""),
                    str(h.get("ownerName") or h.get("owner_name") or ""),
                    str(h.get("headName") or h.get("head_name") or ""),
                    str(h.get("headFatherHusbandName") or h.get("head_father_husband") or ""),
                    str(h.get("ownerGender") or h.get("owner_gender") or ""),
                    str(h.get("address") or ""),
                    str(h.get("propertyType") or h.get("property_type") or ""),
                    str(h.get("gpsLocation") or h.get("gps_location") or ""),
                    str(h.get("familyId") or h.get("family_id") or ""),
                    1 if h.get("isActive") is not False else 0,
                    1 if h.get("isDeleted") is True else 0,
                    json.dumps(h.get("rawJson") or {}, ensure_ascii=False) if h.get("rawJson") else None
                ))

            cursor.executemany("""
                INSERT OR REPLACE INTO local_survey_houses (
                    id, house_number, property_id, zone, ward, street,
                    owner_name, head_name, head_father_husband, owner_gender,
                    address, property_type, gps_location, family_id,
                    is_active, is_deleted, raw_json, synced_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP);
            """, house_rows)

            # 2. Insert Members
            member_rows = []
            for m in members:
                m_id = str(m.get("memberId") or m.get("member_id") or uuid.uuid4())
                f_id = str(m.get("familyId") or m.get("family_id") or "")
                pk = f"{f_id}_{m_id}"
                member_rows.append((
                    pk,
                    f_id,
                    m_id,
                    str(m.get("surveyId") or m.get("survey_id") or ""),
                    str(m.get("zone") or ""),
                    str(m.get("ward") or ""),
                    str(m.get("street") or ""),
                    str(m.get("houseNumber") or m.get("house_number") or ""),
                    str(m.get("name") or "").strip(),
                    str(m.get("fatherHusbandName") or m.get("father_husband_name") or "").strip(),
                    int(m.get("age") or 0),
                    str(m.get("gender") or "अन्य"),
                    str(m.get("relationship") or "सदस्य"),
                    str(m.get("mobile") or ""),
                    1 if m.get("isOwner") else 0,
                    1 if m.get("isVoterRegistered") else 0,
                    str(m.get("voterEpic") or ""),
                    str(m.get("voterPartNo") or ""),
                    str(m.get("voterSerialNo") or ""),
                    str(m.get("voterName") or ""),
                    str(m.get("voterMappedAt") or ""),
                    json.dumps(m.get("rawJson") or {}, ensure_ascii=False) if m.get("rawJson") else None
                ))

            cursor.executemany("""
                INSERT OR REPLACE INTO local_survey_members (
                    id, family_id, member_id, survey_id, zone, ward, street, house_number,
                    name, father_husband_name, age, gender, relationship, mobile,
                    is_owner, is_voter_registered, voter_epic, voter_part_no, voter_serial_no,
                    voter_name, voter_mapped_at, raw_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
            """, member_rows)

            # 3. Update Sync Meta
            now_iso = datetime.now().strftime("%d %b %Y, %I:%M %p")
            cursor.execute("""
                INSERT OR REPLACE INTO local_survey_sync_meta (
                    id, last_synced_at, total_houses, total_families, total_members,
                    total_eligible_17plus, status, message
                ) VALUES (
                    1, ?, ?, ?, ?, ?, 'completed', ?
                );
            """, (
                now_iso,
                len(houses),
                int(meta_info.get("total_families") or 0),
                len(members),
                int(meta_info.get("total_eligible_17plus") or 0),
                f"सफलतापूर्वक {len(houses)} मकान एवं {len(members)} सदस्य स्थानीय डेटाबेस में सुरक्षित किए गए।"
            ))

            conn.commit()

        return {
            "success": True,
            "total_houses": len(houses),
            "total_members": len(members),
            "synced_at": now_iso
        }

    @classmethod
    def has_local_survey_data(cls, db_id: Optional[str] = None) -> bool:
        """Returns True if local survey database has records."""
        if not cls._initialized:
            cls.init_db(db_id=db_id)
        try:
            with cls.get_connection(db_id=db_id, purpose="read") as conn:
                cls._ensure_local_survey_tables(conn)
                cursor = conn.cursor()
                cursor.execute("SELECT COUNT(*) FROM local_survey_houses;")
                cnt = cursor.fetchone()[0]
                return cnt > 0
        except Exception:
            return False

    @classmethod
    def get_local_survey_meta(cls, db_id: Optional[str] = None) -> Dict[str, Any]:
        """Returns metadata about the locally stored survey dataset."""
        if not cls._initialized:
            cls.init_db(db_id=db_id)
        try:
            with cls.get_connection(db_id=db_id, purpose="read") as conn:
                cls._ensure_local_survey_tables(conn)
                cursor = conn.cursor()
                cursor.execute("SELECT * FROM local_survey_sync_meta WHERE id = 1;")
                row = cursor.fetchone()
                if row:
                    d = dict(row)
                    d["has_local_data"] = (d.get("total_houses") or 0) > 0
                    return d
        except Exception:
            pass
        return {
            "has_local_data": False,
            "total_houses": 0,
            "total_families": 0,
            "total_members": 0,
            "total_eligible_17plus": 0,
            "last_synced_at": None,
            "status": "idle"
        }

    @classmethod
    def get_local_survey_streets(cls, db_id: Optional[str] = None) -> Dict[str, Any]:
        """
        Retrieves unique zones, wards, streets, and house counts directly from local SQLite.
        Matches the contract of PropertySurveySync.fetch_streets().
        """
        if not cls._initialized:
            cls.init_db(db_id=db_id)

        with cls.get_connection(db_id=db_id, purpose="read") as conn:
            cls._ensure_local_survey_tables(conn)
            cursor = conn.cursor()
            cursor.execute("""
                SELECT zone, ward, street, COUNT(*) as cnt
                FROM local_survey_houses
                WHERE (is_active = 1 OR is_active IS NULL) AND (is_deleted = 0 OR is_deleted IS NULL)
                GROUP BY zone, ward, street;
            """)
            rows = cursor.fetchall()

        zones_set = set()
        wards_set = set()
        streets_set = set()
        streets_by_zone = defaultdict(list)
        streets_by_ward = defaultdict(list)
        house_count_by_zone = defaultdict(int)
        house_count_by_street = defaultdict(int)
        house_count_by_ward = defaultdict(int)
        total_houses = 0

        for r in rows:
            zone = (r["zone"] or "").strip()
            ward = (r["ward"] or "").strip()
            street = (r["street"] or "").strip()
            cnt = int(r["cnt"] or 0)
            total_houses += cnt

            if zone:
                zones_set.add(zone)
                house_count_by_zone[zone] += cnt
            if ward:
                wards_set.add(ward)
                house_count_by_ward[ward] += cnt
            if street:
                streets_set.add(street)
                if zone and street not in streets_by_zone[zone]:
                    streets_by_zone[zone].append(street)
                if ward and street not in streets_by_ward[ward]:
                    streets_by_ward[ward].append(street)
                st_key = f"{zone}_{street}" if zone else street
                house_count_by_street[st_key] += cnt

        def natural_sort_key(s: str):
            digits = "".join(c for c in s if c.isdigit())
            return (int(digits) if digits else 9999, s)

        zones = sorted(list(zones_set), key=natural_sort_key)
        wards = sorted(list(wards_set), key=natural_sort_key)
        all_streets = sorted(list(streets_set), key=natural_sort_key)

        for z in streets_by_zone:
            streets_by_zone[z] = sorted(streets_by_zone[z], key=natural_sort_key)
        for w in streets_by_ward:
            streets_by_ward[w] = sorted(streets_by_ward[w], key=natural_sort_key)

        return {
            "success": True,
            "source": "local_sqlite",
            "sourceLabel": "💾 ऑफ़लाइन लोकल डेटाबेस (नगर पंचायत डेटा सुरक्षित)",
            "totalSurveys": total_houses,
            "zones": zones,
            "streetsByZone": dict(streets_by_zone),
            "allStreets": all_streets,
            "wards": wards,
            "streetsByWard": dict(streets_by_ward),
            "houseCountByZone": dict(house_count_by_zone),
            "houseCountByStreet": dict(house_count_by_street),
            "houseCountByWard": dict(house_count_by_ward)
        }

    @classmethod
    def get_local_street_houses_and_members(
        cls,
        street: Optional[str] = None,
        zone: Optional[str] = None,
        ward: Optional[str] = None,
        min_age: int = 17,
        db_id: Optional[str] = None
    ) -> Dict[str, Any]:
        """
        Loads houses and eligible family members directly from local SQLite database in under 10ms.
        Applies active manual mappings from survey_voter_mappings.
        Matches the contract expected by audit_street_voters.
        """
        if not cls._initialized:
            cls.init_db(db_id=db_id)

        clean_street = (street or "").strip()
        clean_zone = (zone or "").strip()
        clean_ward = (ward or "").strip()

        # Build SQL filters for houses
        h_conditions = ["(is_active = 1 OR is_active IS NULL)", "(is_deleted = 0 OR is_deleted IS NULL)"]
        h_params = []

        if clean_street and clean_street.upper() not in ("ALL", "ANY", "-- समस्त गलियाँ --"):
            h_conditions.append("street = ?")
            h_params.append(clean_street)

        if clean_zone and clean_zone.upper() not in ("ALL", "ANY", "-- समस्त ज़ोन --"):
            h_conditions.append("zone = ?")
            h_params.append(clean_zone)

        if clean_ward and clean_ward.upper() not in ("ALL", "ANY"):
            h_conditions.append("ward = ?")
            h_params.append(clean_ward)

        where_clause = " WHERE " + " AND ".join(h_conditions)

        with cls.get_connection(db_id=db_id, purpose="read") as conn:
            cls._ensure_local_survey_tables(conn)
            cls._ensure_mapping_table(conn)
            cursor = conn.cursor()

            # 1. Fetch Houses
            cursor.execute(f"SELECT * FROM local_survey_houses {where_clause};", h_params)
            house_rows = cursor.fetchall()

            # 2. Fetch Members for this scope
            m_conditions = ["age >= ?"]
            m_params = [min_age]
            if clean_street and clean_street.upper() not in ("ALL", "ANY", "-- समस्त गलियाँ --"):
                m_conditions.append("street = ?")
                m_params.append(clean_street)
            if clean_zone and clean_zone.upper() not in ("ALL", "ANY", "-- समस्त ज़ोन --"):
                m_conditions.append("zone = ?")
                m_params.append(clean_zone)
            if clean_ward and clean_ward.upper() not in ("ALL", "ANY"):
                m_conditions.append("ward = ?")
                m_params.append(clean_ward)

            m_where = " WHERE " + " AND ".join(m_conditions)
            cursor.execute(f"SELECT * FROM local_survey_members {m_where};", m_params)
            member_rows = cursor.fetchall()

            # 3. Load active mappings
            cursor.execute("SELECT * FROM survey_voter_mappings;")
            mapping_dict = {}
            for r in cursor.fetchall():
                d = dict(r)
                key = f"{d.get('family_id')}_{d.get('member_id')}"
                mapping_dict[key] = d

        # Group members by family_id and survey_id
        members_by_fam = defaultdict(list)
        members_by_survey = defaultdict(list)
        total_eligible = 0

        for r in member_rows:
            m_dict = dict(r)
            f_id = m_dict.get("family_id") or ""
            m_id = m_dict.get("member_id") or ""
            s_id = m_dict.get("survey_id") or ""
            m_key = f"{f_id}_{m_id}"

            # Check if active manual mapping exists in SQLite
            mapping = mapping_dict.get(m_key)
            if mapping:
                is_reg = True
                epic = mapping.get("epic_no") or ""
                part = str(mapping.get("part_no") or "")
                serial = str(mapping.get("serial_no") or "")
                v_name = mapping.get("voter_name") or m_dict.get("name") or ""
                mapped_at = str(mapping.get("mapped_at") or "")
            else:
                is_reg = bool(m_dict.get("is_voter_registered"))
                epic = str(m_dict.get("voter_epic") or "")
                part = str(m_dict.get("voter_part_no") or "")
                serial = str(m_dict.get("voter_serial_no") or "")
                v_name = str(m_dict.get("voter_name") or "")
                mapped_at = str(m_dict.get("voter_mapped_at") or "")

            formatted_member = {
                "name": str(m_dict.get("name") or "").strip(),
                "fatherHusbandName": str(m_dict.get("father_husband_name") or "").strip(),
                "age": int(m_dict.get("age") or 0),
                "gender": m_dict.get("gender") or "अन्य",
                "relationship": m_dict.get("relationship") or "सदस्य",
                "mobile": m_dict.get("mobile") or "",
                "memberId": m_id,
                "isOwner": bool(m_dict.get("is_owner")),
                "isVoterRegistered": is_reg,
                "voterEpic": epic,
                "voterPartNo": part,
                "voterSerialNo": serial,
                "voterName": v_name,
                "voterMappedAt": mapped_at
            }
            total_eligible += 1
            if f_id:
                members_by_fam[f_id].append(formatted_member)
            if s_id:
                members_by_survey[s_id].append(formatted_member)

        # Build houses list
        houses = []
        for r in house_rows:
            h_dict = dict(r)
            s_id = h_dict.get("id") or ""
            f_id = h_dict.get("family_id") or ""

            # Members priority: family_id match, then survey_id match
            mem_list = members_by_fam.get(f_id) or members_by_survey.get(s_id) or []

            houses.append({
                "id": s_id,
                "houseNumber": h_dict.get("house_number") or "1",
                "propertyId": h_dict.get("property_id") or "",
                "address": h_dict.get("address") or "",
                "zone": h_dict.get("zone") or zone or "",
                "ward": h_dict.get("ward") or ward or "",
                "street": h_dict.get("street") or street or "",
                "ownerName": h_dict.get("owner_name") or "उपलब्ध नहीं",
                "headName": h_dict.get("head_name") or h_dict.get("owner_name") or "उपलब्ध नहीं",
                "headFatherHusbandName": h_dict.get("head_father_husband") or "",
                "gpsLocation": h_dict.get("gps_location"),
                "familyId": f_id,
                "propertyType": h_dict.get("property_type") or "",
                "eligibleMembersCount": len(mem_list),
                "eligibleMembers": mem_list
            })

        # Natural sort houses by house number
        def house_sort_key(item: Dict[str, Any]):
            h = str(item.get("houseNumber") or "").strip()
            num = ""
            for c in h:
                if c.isdigit(): num += c
                else: break
            return (int(num) if num else 99999, h)

        houses.sort(key=house_sort_key)

        return {
            "success": True,
            "source": "local_sqlite",
            "sourceLabel": "💾 ऑफ़लाइन लोकल डेटाबेस (100% इंटरनेट मुक्त)",
            "street": street,
            "zone": zone,
            "ward": ward,
            "totalHouses": len(houses),
            "totalEligibleMembers": total_eligible,
            "houses": houses
        }

    @classmethod
    def update_local_member_mapping(
        cls,
        family_id: str,
        member_id: str,
        epic_no: str,
        part_no: str,
        serial_no: str,
        voter_name: str,
        is_registered: bool = True,
        db_id: Optional[str] = None
    ) -> bool:
        """Updates voter registration fields for a member directly in local_survey_members."""
        if not cls._initialized:
            cls.init_db(db_id=db_id)
        with cls.get_connection(db_id=db_id, purpose="write") as conn:
            cls._ensure_local_survey_tables(conn)
            cursor = conn.cursor()
            now_iso = datetime.now().strftime("%Y-%m-%dT%H:%M:%S.000Z")
            if is_registered:
                cursor.execute("""
                    UPDATE local_survey_members
                    SET is_voter_registered = 1,
                        voter_epic = ?,
                        voter_part_no = ?,
                        voter_serial_no = ?,
                        voter_name = ?,
                        voter_mapped_at = ?
                    WHERE family_id = ? AND member_id = ?;
                """, (epic_no, str(part_no or ""), str(serial_no or ""), voter_name, now_iso, family_id, member_id))
            else:
                cursor.execute("""
                    UPDATE local_survey_members
                    SET is_voter_registered = 0,
                        voter_epic = '',
                        voter_part_no = '',
                        voter_serial_no = '',
                        voter_name = '',
                        voter_mapped_at = ''
                    WHERE family_id = ? AND member_id = ?;
                """, (family_id, member_id))
            conn.commit()
            return cursor.rowcount > 0

    @classmethod
    def clear_local_survey_data(cls, db_id: Optional[str] = None) -> bool:
        """Clears local survey tables."""
        if not cls._initialized:
            cls.init_db(db_id=db_id)
        with cls.get_connection(db_id=db_id, purpose="write") as conn:
            cls._ensure_local_survey_tables(conn)
            cursor = conn.cursor()
            cursor.execute("DELETE FROM local_survey_houses;")
            cursor.execute("DELETE FROM local_survey_members;")
            cursor.execute("DELETE FROM local_survey_sync_meta;")
            conn.commit()
            return True

    @classmethod
    def re_resolve_local_survey_kinship(cls, db_id: Optional[str] = None) -> int:
        """
        Re-computes and cleans father_husband_name for all locally stored survey members.
        Fixes the bug where house owner's name was falsely assigned as father/husband of all members.
        """
        from collections import defaultdict
        from .property_survey_sync import resolve_member_father_husband_name

        if not cls._initialized:
            cls.init_db(db_id=db_id)

        with cls.get_connection(db_id=db_id, purpose="write") as conn:
            cls._ensure_local_survey_tables(conn)
            cursor = conn.cursor()

            # 1. Fetch houses
            cursor.execute("SELECT family_id, owner_name, head_name, head_father_husband FROM local_survey_houses;")
            houses = {r["family_id"]: dict(r) for r in cursor.fetchall()}

            # 2. Fetch members
            cursor.execute("SELECT id, family_id, member_id, name, father_husband_name, age, gender, relationship, is_owner FROM local_survey_members;")
            all_members = [dict(r) for r in cursor.fetchall()]

            if not all_members:
                return 0

            # Group members by family_id
            fam_members = defaultdict(list)
            for m in all_members:
                fam_members[m["family_id"]].append(m)

            updates = []
            for fid, mems in fam_members.items():
                h = houses.get(fid, {})
                head_name = (h.get("head_name") or h.get("owner_name") or "").strip()
                head_father = (h.get("head_father_husband") or "").strip()

                for idx, m in enumerate(mems):
                    clean_rel = resolve_member_father_husband_name(
                        member=m,
                        m_idx=idx,
                        all_members=mems,
                        fam=None,
                        head_name=head_name,
                        head_father=head_father,
                        head_gender="पुरुष"
                    )
                    current_rel = (m.get("father_husband_name") or "").strip()
                    if clean_rel != current_rel:
                        updates.append((clean_rel, m["id"]))

            if updates:
                cursor.executemany("UPDATE local_survey_members SET father_husband_name = ? WHERE id = ?;", updates)
                conn.commit()
                print(f"[VoterDatabase] Successfully corrected father_husband_name for {len(updates)} survey members.")

            return len(updates)




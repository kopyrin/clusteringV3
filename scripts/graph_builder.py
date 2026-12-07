"""
Построение графа связей из keywords.txt — v12.
Автоматически сохраняет и восстанавливает группы слов (через data_tools.py).
"""
from pathlib import Path
import argparse
import bisect
import json
import math
import os
import re
import shutil
import signal
import sqlite3
import struct
import sys
import time
import yaml
import logging
import subprocess  # Добавлено для вызова data_tools.py
from array import array
from collections import defaultdict, Counter
from itertools import combinations

from common import (
    ROOT, INPUT_DIR, INPUT_FILE, MINUS_FILE,
    OUTPUT_DIR, DB_FILE,
    PROGRESS_FILE, ID_FILE, WEIGHT_FILE, HITS_FILE, STATS_META_FILE, UNKNOWN_FILE,
    human, big, fmt, short,
    POS_RU, STOP_POS, ALLOWED_POS, MIN_LEMMA_LEN,
)

# ============================================================
# НАСТРОЙКИ
# ============================================================
MIN_QUERY_FREQ = 2
MIN_PAIR_HITS = 3
MIN_PAIR_HITS_DEFAULT = MIN_PAIR_HITS
MIN_PAIR_COUNT = 0
TOP_LEMMAS = 0
MIN_LEMMA_HITS = 0
MAX_WORDS_PER_QUERY = 8
CYRILLIC_ONLY = True
TOP_EDGES_PER_NODE = 0
LEMMATIZE_UNKNOWN = False
UNKNOWN_DUMP_LIMIT = 100_000
BUILD_DUMP_LIMIT = 1_000_000
BUILD_MAX_ROUNDS = 6
BUILD_UNKNOWN_TARGET = 0.03
UNKNOWN_CAP = 1_000_000
MARK_FILTERED_FORMS = True
QUERY_COL = 0
FREQ_COL = -1
NUM_WORKERS = 4
READ_CHUNK = 32 * 1024 * 1024
ID_FILE_BUFFER_SIZE = 32 * 1024 * 1024
LINKS_BUFFER_LIMIT = 3_000_000
CHECKPOINT_SEC = 120
STATUS_UPDATE_EVERY_SEC = 5
PROGRESS_EVERY = -1
QUIET = False
STATS_IMPORT_CHUNK = 200_000
VACUUM_AFTER_PRUNE = False
CACHE_GB = 1.0
MAKE_HITS_INDEX = True
SAMPLE_CHUNKS = 32
SAMPLE_CHUNK_SIZE = 4 * 1024 * 1024
SAMPLE_MAX_RECORDS = 300_000
REPORT_CHUNKS = 32
REPORT_CHUNK_SIZE = 1 * 1024 * 1024
REPORT_TOPN = (50_000, 100_000, 200_000, 300_000, 500_000, 1_000_000, 2_000_000)
HALF_PAIRS_CAP = 20_000_000
HIT_BITS = 32
HIT_MASK = 0xFFFFFFFF
BIG_RANK = 1 << 30
CNT_BITS = 20
CNT_MASK = (1 << CNT_BITS) - 1
PROGRESS_VERSION = 10
COMPAT_VERSIONS = (9, 10)
ID_FILE_MAGIC = b"KWID"
ID_FILE_VERSION = 3
ID_STRUCT_HEADER = struct.Struct("<4sB3x")
ID_STRUCT_COUNT = struct.Struct("<H")
_PACKERS = [struct.Struct(f"<{k}I") for k in range(65)]
_CYR = re.compile(r"^[а-яё-]+$")
SQL_UPSERT_LINKS = """INSERT INTO links(word1_id, word2_id, count, hits) \
                      VALUES (?, ?, ?, ?) ON CONFLICT(word1_id, word2_id) DO \
UPDATE SET \
    count = count + excluded.count, hits = hits + excluded.hits"""
SQL_LINKS_WOR = """CREATE TABLE links \
                   ( \
                       word1_id INTEGER NOT NULL, \
                       word2_id INTEGER NOT NULL, \
                       count    INTEGER DEFAULT 0, \
                       hits     INTEGER DEFAULT 0, \
                       PRIMARY KEY (word1_id, word2_id) \
                   ) WITHOUT ROWID"""
SQL_LINKS_ROWID = """CREATE TABLE links \
                     ( \
                         word1_id INTEGER NOT NULL, \
                         word2_id INTEGER NOT NULL, \
                         count    INTEGER DEFAULT 0, \
                         hits     INTEGER DEFAULT 0, \
                         PRIMARY KEY (word1_id, word2_id) \
                     )"""

CONFIG_FILE = ROOT / "config" / "graph_builder.yaml"
CONFIG_KEYS = {
    "MIN_QUERY_FREQ", "MAX_WORDS_PER_QUERY", "CYRILLIC_ONLY",
    "MARK_FILTERED_FORMS", "MIN_LEMMA_LEN",
    "BUILD_DUMP_LIMIT", "BUILD_MAX_ROUNDS", "BUILD_UNKNOWN_TARGET",
    "UNKNOWN_DUMP_LIMIT", "UNKNOWN_CAP", "LEMMATIZE_UNKNOWN",
    "TOP_LEMMAS", "MIN_LEMMA_HITS",
    "MIN_PAIR_HITS", "MIN_PAIR_COUNT", "TOP_EDGES_PER_NODE",
    "NUM_WORKERS", "READ_CHUNK", "ID_FILE_BUFFER_SIZE",
    "LINKS_BUFFER_LIMIT", "CHECKPOINT_SEC", "STATUS_UPDATE_EVERY_SEC",
    "PROGRESS_EVERY", "QUIET", "STATS_IMPORT_CHUNK",
    "VACUUM_AFTER_PRUNE", "CACHE_GB", "MAKE_HITS_INDEX",
}
CONFIG_APPLIED = set()


def load_config() -> dict:
    if not CONFIG_FILE.exists():
        return {}
    try:
        with open(CONFIG_FILE, encoding="utf-8") as f:
            data = yaml.safe_load(f)
    except Exception as e:
        print(f"⚠️ Не удалось прочитать {CONFIG_FILE.name}: {e}")
        return {}
    if not isinstance(data, dict):
        return {}
    section = data.get("graph_builder", data)
    return section if isinstance(section, dict) else {}


def apply_config():
    for key, value in load_config().items():
        k = str(key).upper()
        if k not in CONFIG_KEYS:
            print(f"⚠️ {CONFIG_FILE.name}: неизвестный параметр {key} — игнорируется")
            continue
        globals()[k] = value
        CONFIG_APPLIED.add(k)
    if "MIN_PAIR_HITS" in CONFIG_APPLIED:
        globals()["MIN_PAIR_HITS_DEFAULT"] = globals()["MIN_PAIR_HITS"]


apply_config()

# ============================================================
# ЛОГИРОВАНИЕ
# ============================================================
logger = logging.getLogger("graph_builder")
logger.setLevel(logging.INFO)
log_file = OUTPUT_DIR / f"graph_builder_{time.strftime('%Y%m%d_%H%M%S')}.log"
fh = logging.FileHandler(log_file, encoding="utf-8")
fh.setFormatter(logging.Formatter("%(asctime)s | %(message)s"))
logger.addHandler(fh)


def log_msg(msg):
    """Дублирует сообщение в консоль и в файл лога."""
    print(msg)
    logger.info(msg)


# ============================================================
# Состояние
# ============================================================
conn = None
cursor = None
raw_to_id = {}
allowed_lemmas = {}
minus_words = set()
next_word_id = 1
max_word_id = 0
interrupted = False
LINE_DELIM = "\t"
N_COLS = 3
word_weight = None
word_hits = None
stats_size = 0
node_ok = None
links_buffer = defaultdict(int)
unknown_words = Counter()
progress = {
    "version": PROGRESS_VERSION, "stage": "scan",
    "byte_offset": 0, "id_file_offset": 0, "records_written": 0,
    "links_records": 0, "lines": 0, "config": {}, "links_config": {},
    "timestamp": None,
}
stats = {
    "start": 0.0, "init_end": 0.0, "scan_start": 0.0, "scan_end": 0.0,
    "links_start": 0.0, "links_end": 0.0,
    "lines": 0, "lines_kept": 0, "records": 0,
    "tokens_kept": 0, "tokens_unknown": 0, "tokens_filtered": 0,
    "pairs_total": 0, "pairs_kept": 0, "links_saved": 0, "links_final": 0,
    "commits": 0, "dict_forms": 0, "dict_lemmas": 0, "dict_zero": 0,
}
try:
    import psutil

    _proc = psutil.Process()
except Exception:
    _proc = None


def rss():
    if _proc is None:
        return ""
    try:
        return f" | RAM {human(_proc.memory_info().rss)}"
    except Exception:
        return ""


# ============================================================
# Прогресс: Терминал
# ============================================================
IS_TTY = False
_last_len = 0
_last_ts = 0.0


def init_console():
    global IS_TTY, PROGRESS_EVERY
    try:
        IS_TTY = sys.stdout.isatty()
    except Exception:
        IS_TTY = False
    if PROGRESS_EVERY < 0:
        PROGRESS_EVERY = (600.0 if QUIET else 5.0) if IS_TTY else 300.0


def term_width():
    try:
        return max(40, shutil.get_terminal_size((100, 25)).columns - 1)
    except Exception:
        return 79


def rss_s():
    if _proc is None:
        return ""
    try:
        return f" | RAM {_proc.memory_info().rss / 1024 ** 3:.1f}Г"
    except Exception:
        return ""


def status_line(text, force=False):
    global _last_len, _last_ts
    if PROGRESS_EVERY <= 0 and not force:
        return
    now = time.perf_counter()
    if not force and now - _last_ts < PROGRESS_EVERY:
        return
    _last_ts = now
    if IS_TTY:
        text = text[:term_width()]
        sys.stdout.write("\r" + text + " " * max(0, _last_len - len(text)))
        _last_len = len(text)
    else:
        sys.stdout.write(text.rstrip() + "\n")
        _last_len = 0
    sys.stdout.flush()


def status_end():
    global _last_len
    if IS_TTY and _last_len:
        sys.stdout.write("\n")
        sys.stdout.flush()
        _last_len = 0


def free_space(path=None):
    try:
        return shutil.disk_usage(str(path or OUTPUT_DIR)).free
    except Exception:
        return 0


def check_disk(need_bytes, label):
    free = free_space()
    print(f"💽 Свободно на диске: {human(free)} | нужно ориентировочно {human(need_bytes)} ({label})")
    if free and free < need_bytes:
        print("   ⚠️ Места может не хватить. Освободи диск или уменьши словарь.")
    if free and free < 5 * 1024 ** 3:
        print("   ⛔ Меньше 5 ГБ — останавливаюсь, чтобы не убить базу на середине.")
        return False
    return True


# ============================================================
# Служебные
# ============================================================
def scan_config():
    return {
        "min_freq": MIN_QUERY_FREQ, "max_words": MAX_WORDS_PER_QUERY,
        "min_lemma_len": MIN_LEMMA_LEN, "cyr": CYRILLIC_ONLY,
        "pos": list(ALLOWED_POS), "delim": LINE_DELIM,
        "query_col": QUERY_COL, "freq_col": FREQ_COL,
        "mark_filtered": MARK_FILTERED_FORMS,
    }


def links_config():
    return {"top_lemmas": TOP_LEMMAS, "min_lemma_hits": MIN_LEMMA_HITS}


def save_progress(update_config=False):
    progress["version"] = PROGRESS_VERSION
    progress["timestamp"] = time.strftime("%Y-%m-%d %H:%M:%S")
    if update_config or not progress.get("config"):
        progress["config"] = scan_config()
    progress["links_config"] = links_config()
    tmp = PROGRESS_FILE.with_suffix(".tmp")
    with tmp.open("w", encoding="utf-8") as f:
        json.dump(progress, f, ensure_ascii=False, indent=2)
    os.replace(tmp, PROGRESS_FILE)


def load_progress():
    if PROGRESS_FILE.exists():
        try:
            with PROGRESS_FILE.open("r", encoding="utf-8") as f:
                return json.load(f)
        except Exception as e:
            print(f"⚠️ progress.json повреждён: {e}")
            return None


def clear_progress():
    if PROGRESS_FILE.exists():
        PROGRESS_FILE.unlink()


def connect_db(readonly=False):
    global conn, cursor
    if readonly:
        conn = sqlite3.connect(f"file:{DB_FILE.as_posix()}?mode=ro", uri=True, timeout=30)
    else:
        conn = sqlite3.connect(DB_FILE, timeout=60)
    conn.execute("PRAGMA synchronous = OFF")
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute(f"PRAGMA cache_size = -{int(max(0.05, CACHE_GB) * 1024 * 1024)}")
    conn.execute("PRAGMA temp_store = MEMORY")
    conn.execute("PRAGMA mmap_size = 1073741824")
    cursor = conn.cursor()
    print(f"🔌 База: {DB_FILE} (кэш {CACHE_GB:.1f} ГБ)")


def disconnect_db():
    if conn:
        try:
            conn.commit()
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            conn.execute("PRAGMA optimize")
        except Exception:
            pass
        conn.close()
        print("🔌 База закрыта.")


def ensure_column(table, col, decl):
    cols = {r[1] for r in cursor.execute(f"PRAGMA table_info({table})")}
    if col not in cols:
        cursor.execute(f"ALTER TABLE {table} ADD COLUMN {col} {decl}")


def links_without_rowid():
    row = cursor.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name='links'").fetchone()
    return bool(row and "WITHOUT ROWID" in (row[0] or "").upper())


def row_cost():
    return 32 if links_without_rowid() else 55


def init_schema():
    cursor.execute("""CREATE TABLE IF NOT EXISTS lemmas
                      (
                          word
                          TEXT
                          PRIMARY
                          KEY,
                          lemma
                          TEXT
                          NOT
                          NULL,
                          pos
                          TEXT
                      )""")
    cursor.execute("""CREATE TABLE IF NOT EXISTS words
                      (
                          id
                          INTEGER
                          PRIMARY
                          KEY,
                          word
                          TEXT
                          UNIQUE
                          NOT
                          NULL,
                          pos
                          TEXT,
                          count
                          INTEGER
                          DEFAULT
                          0,
                          hits
                          INTEGER
                          DEFAULT
                          0
                      )""")
    row = cursor.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name='links'").fetchone()
    if row is None:
        cursor.execute(SQL_LINKS_WOR)
    elif "WITHOUT ROWID" not in (row[0] or "").upper():
        empty = cursor.execute("SELECT 1 FROM links LIMIT 1").fetchone() is None
        if empty:
            cursor.execute("DROP TABLE links")
            cursor.execute(SQL_LINKS_WOR)
    ensure_column("words", "hits", "INTEGER DEFAULT 0")
    ensure_column("links", "hits", "INTEGER DEFAULT 0")
    conn.commit()
    if MAKE_HITS_INDEX:
        has = cursor.execute(
            "SELECT 1 FROM sqlite_master WHERE type='index' AND name='idx_words_hits'").fetchone()
        if not has:
            cursor.execute("CREATE INDEX IF NOT EXISTS idx_words_hits ON words(hits DESC)")
            conn.commit()


def reset_facts():
    log_msg("🧹 Очистка связей и счётчиков (словари сохраняются)...")
    t = time.perf_counter()
    cursor.execute("DELETE FROM links")
    cursor.execute("UPDATE words SET count = 0, hits = 0")
    conn.commit()
    for p in (ID_FILE, WEIGHT_FILE, HITS_FILE, STATS_META_FILE,
              WEIGHT_FILE.with_suffix(".bin.bak"), HITS_FILE.with_suffix(".bin.bak")):
        if p.exists():
            p.unlink()
    log_msg(f"   Готово за {fmt(time.perf_counter() - t)}")


def reset_all():
    log_msg("🧹 Полная очистка: таблицы lemmas, words, links + служебные файлы")
    t = time.perf_counter()
    for tname in ("links", "lemmas", "words"):
        cursor.execute(f"DELETE FROM {tname}")
    conn.commit()
    for fp in (ID_FILE, WEIGHT_FILE, HITS_FILE, STATS_META_FILE, UNKNOWN_FILE,
               WEIGHT_FILE.with_suffix(".bin.bak"), HITS_FILE.with_suffix(".bin.bak")):
        if fp.exists():
            fp.unlink()
    log_msg(f"   Готово за {fmt(time.perf_counter() - t)}")


def reset_round_stats():
    for k in ("lines", "lines_kept", "records", "tokens_kept", "tokens_unknown",
              "tokens_filtered", "pairs_total", "pairs_kept", "links_saved",
              "links_final", "commits", "dict_forms", "dict_lemmas", "dict_zero"):
        stats[k] = 0


# ============================================================
# Вызовы data_tools
# ============================================================
def export_groups():
    log_msg("💾 Сохраняю группы перед пересборкой...")
    subprocess.run([sys.executable, str(ROOT / "scripts" / "data_tools.py"), "groups-export"], check=False)

def import_groups():
    log_msg("♻️ Восстанавливаю группы после пересборки...")
    subprocess.run([sys.executable, str(ROOT / "scripts" / "data_tools.py"), "groups-import"], check=False)


# ============================================================
# Формат строки
# ============================================================
def parse_freq(s):
    if not s:
        return None
    try:
        return int(s)
    except (ValueError, TypeError):
        pass
    try:
        t = str(s).strip().replace(" ", "").replace("\xa0", "").replace(",", ".")
    except Exception:
        return None
    if not t:
        return None
    try:
        v = int(float(t))
        return v if v >= 0 else None
    except ValueError:
        return None


def detect_format(verbose=True):
    global LINE_DELIM, N_COLS
    if not INPUT_FILE.exists():
        return
    size = INPUT_FILE.stat().st_size
    samples, examples = [], []
    with INPUT_FILE.open("rb") as f:
        for off in (0, size // 3, size // 2, size * 2 // 3):
            f.seek(off)
            if off:
                f.readline()
            data = f.read(256 * 1024)
            if not data:
                continue
            lines = [l.strip() for l in data.decode("utf-8", errors="ignore").split("\n")[:-1] if l.strip()]
            if not examples:
                examples = lines[:3]
            samples.extend(lines[:2000])
    if not samples:
        return
    best = (0.0, "\t", 1)
    for delim in ("\t", ";", "|", ","):
        colcount = Counter()
        ok = 0
        for l in samples:
            parts = l.split(delim)
            colcount[len(parts)] += 1
            if len(parts) >= 2:
                try:
                    fs = parts[FREQ_COL]
                except IndexError:
                    continue
                if parse_freq(fs) is not None:
                    ok += 1
        modal, modal_n = colcount.most_common(1)[0]
        score = (ok / len(samples)) * (modal_n / len(samples))
        if score > best[0]:
            best = (score, delim, modal)
    LINE_DELIM, N_COLS = best[1], best[2]
    if verbose:
        print("=" * 70)
        print("🧭 ОПРЕДЕЛЕНИЕ ФОРМАТА ФАЙЛА")
        print("=" * 70)
        print(f"   Разделитель: {LINE_DELIM!r} | колонок: {N_COLS} | уверенность {best[0] * 100:.1f}%")


# ============================================================
# Обработчик строки
# ============================================================
def make_processor(min_freq, max_words, collect_unknown=True, funnel=None, unk_counter=None):
    raw_get = raw_to_id.get
    delim = LINE_DELIM
    qcol = QUERY_COL
    fcol = FREQ_COL
    unk = unknown_words if unk_counter is None else unk_counter
    cap = UNKNOWN_CAP
    fn = funnel
    n_unknown = n_filtered = n_kept = 0
    since = 0

    def sync():
        nonlocal n_unknown, n_filtered, n_kept, since
        stats["tokens_unknown"] += n_unknown
        stats["tokens_filtered"] += n_filtered
        stats["tokens_kept"] += n_kept
        n_unknown = n_filtered = n_kept = 0
        since = 0

    def process(line):
        nonlocal n_unknown, n_filtered, n_kept, since
        since += 1
        if since >= 65536:
            sync()
        if fn is not None:
            fn["lines"] += 1
        if not line:
            return None
        parts = line.split(delim)
        if len(parts) < 2:
            q, fs = parts[0], ""
        else:
            try:
                q = parts[qcol]
                fs = parts[fcol]
            except IndexError:
                return None
        try:
            freq = int(fs)
        except (ValueError, TypeError):
            freq = parse_freq(fs)
        if fn is not None:
            if freq is None:
                fn["freq_bad"] += 1
            else:
                fn["freq_ok"] += 1
            fv = freq if freq is not None else 1
            fn["hist"][
                "0" if fv == 0 else "1" if fv == 1 else "2-4" if fv <= 4 else "5-9" if fv <= 9 else "10-99" if fv <= 99 else "10000+"] += 1
        if freq is None:
            freq = 1
        if freq < min_freq:
            return None
        if fn is not None:
            fn["freq_pass"] += 1
        tokens = q.split()
        if len(tokens) < 2:
            return None
        if fn is not None:
            fn["tokens2"] += 1
        ids = set()
        add = ids.add
        for tok in tokens:
            wid = raw_get(tok)
            if wid is None:
                n_unknown += 1
                if collect_unknown and len(unk) < cap and tok.isalpha():
                    unk[tok] += 1
            elif wid == 0:
                n_filtered += 1
            else:
                add(wid)
        if len(ids) < 2:
            return None
        if fn is not None:
            fn["ids2"] += 1
        if len(ids) > max_words:
            ids = set(sorted(ids)[:max_words])
        n_kept += len(ids)
        return sorted(ids), freq

    process.sync = sync
    return process


# ============================================================
# DRY RUN
# ============================================================
def dry_run():
    print("\n" + "=" * 70)
    print("🔎 ПРИМЕРКА (DRY RUN): фильтры на выборке по всему файлу")
    print("=" * 70)
    if not INPUT_FILE.exists():
        print(f"❌ Нет файла: {INPUT_FILE}")
        return
    size = INPUT_FILE.stat().st_size
    step = max(1, size // SAMPLE_CHUNKS)
    per_chunk = max(1, SAMPLE_MAX_RECORDS // SAMPLE_CHUNKS)
    funnel = Counter()
    funnel["hist"] = Counter()
    unk = Counter()
    process = make_processor(MIN_QUERY_FREQ, MAX_WORDS_PER_QUERY,
                             collect_unknown=True, funnel=funnel, unk_counter=unk)
    lines = kept = 0
    bytes_read = 0
    recs = []
    lemma_df = Counter()
    lemma_w = Counter()
    t0 = time.perf_counter()
    with INPUT_FILE.open("rb") as f:
        for i in range(SAMPLE_CHUNKS):
            f.seek(i * step)
            if i:
                f.readline()
            data = f.read(SAMPLE_CHUNK_SIZE)
            if not data:
                continue
            cut = data.rfind(b"\n")
            if cut >= 0:
                data = data[:cut + 1]
            bytes_read += len(data)
            got = 0
            for line in data.decode("utf-8", errors="ignore").split("\n"):
                line = line.strip()
                if not line:
                    continue
                lines += 1
                r = process(line)
                if r is None:
                    continue
                kept += 1
                ids, freq = r
                for w in ids:
                    lemma_df[w] += 1
                    lemma_w[w] += freq
                if got < per_chunk:
                    recs.append((ids, freq))
                    got += 1
    process.sync()
    dt = time.perf_counter() - t0
    print(f"\nПрочитано {human(bytes_read)} за {dt:.1f} сек, строк: {lines:,}")
    print("-" * 70)
    print("ВОРОНКА ФИЛЬТРОВ:")
    for key, label in [("lines", "строк прочитано"), ("freq_ok", "вес распознан"),
                       ("freq_pass", f"вес >= {MIN_QUERY_FREQ}"),
                       ("tokens2", "токенов в запросе >= 2"), ("ids2", "найдено >= 2 ID")]:
        v = funnel[key]
        mark = "   ← ЗДЕСЬ ОБРЫВ" if v == 0 else ""
        print(f"   {label:<28} {v:>12,}  ({v / max(1, lines) * 100:5.1f}%){mark}")
    order = ["0", "1", "2-4", "5-9", "10-99", "100-9999", "10000+"]
    mins = [0, 1, 2, 5, 10, 100, 10000]
    print("Распределение веса строки:")
    for k in order:
        if funnel["hist"][k]:
            note = "   ← фантомные запросы" if k == "0" else ""
            print(f"   вес {k:>9}: {funnel['hist'][k] / max(1, lines) * 100:5.1f}%{note}")
    if not lines or not recs:
        print("\n❌ ДАННЫХ ПОСЛЕ ФИЛЬТРОВ НЕТ.")
        return
    total_lines = size / (bytes_read / lines)
    keep_share = kept / lines
    total_records = total_lines * keep_share
    print("-" * 70)
    print(f"Всего строк в файле:   {big(total_lines)}")
    print(f"Прошло фильтры:        {kept:,} ({keep_share * 100:.1f}%)")
    print(f"Прогноз записей:       {big(total_records)}")
    print("=" * 70)


# ============================================================
# Массивы статистики
# ============================================================
def init_stats_arrays(load_existing=False):
    global word_weight, word_hits, stats_size
    stats_size = max_word_id + 1
    word_weight = array('q', [0]) * stats_size
    word_hits = array('i', [0]) * stats_size
    ok = (load_existing and WEIGHT_FILE.exists() and HITS_FILE.exists()
          and WEIGHT_FILE.stat().st_size == stats_size * 8
          and HITS_FILE.stat().st_size == stats_size * 4)
    if ok:
        w = array('q')
        with WEIGHT_FILE.open("rb") as f:
            w.fromfile(f, stats_size)
        h = array('i')
        with HITS_FILE.open("rb") as f:
            h.fromfile(f, stats_size)
        word_weight, word_hits = w, h
    else:
        for p in (WEIGHT_FILE, HITS_FILE, STATS_META_FILE):
            if p.exists():
                p.unlink()


def save_stats_arrays(meta=None):
    tw = WEIGHT_FILE.with_suffix(".tmp")
    with tw.open("wb") as f:
        word_weight.tofile(f)
    os.replace(tw, WEIGHT_FILE)
    th = HITS_FILE.with_suffix(".tmp")
    with th.open("wb") as f:
        word_hits.tofile(f)
    os.replace(th, HITS_FILE)
    if meta is not None:
        tm = STATS_META_FILE.with_suffix(".tmp")
        with tm.open("w", encoding="utf-8") as f:
            json.dump(meta, f)
        os.replace(tm, STATS_META_FILE)


def load_stats_meta():
    if STATS_META_FILE.exists():
        try:
            with STATS_META_FILE.open("r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return None
    return None


def import_stats_arrays():
    if word_weight is None:
        return
    log_msg("💾 Сохраняю статистику слов в базу...")
    t = time.perf_counter()
    rows = []
    total = 0
    for wid in range(stats_size):
        h = word_hits[wid]
        if h:
            rows.append((int(word_weight[wid]), int(h), wid))
        if len(rows) >= STATS_IMPORT_CHUNK:
            cursor.executemany("UPDATE words SET count = ?, hits = ? WHERE id = ?", rows)
            conn.commit()
            total += len(rows)
            rows.clear()
            stats["commits"] += 1
    if rows:
        cursor.executemany("UPDATE words SET count = ?, hits = ? WHERE id = ?", rows)
        conn.commit()
        total += len(rows)
        stats["commits"] += 1
    for p in (WEIGHT_FILE, HITS_FILE):
        if p.exists():
            bak = p.with_suffix(".bin.bak")
            try:
                os.replace(p, bak)
            except Exception:
                pass
    log_msg(f"   Записано {total:,} слов за {fmt(time.perf_counter() - t)}")


def load_node_filter():
    global node_ok
    n = (cursor.execute("SELECT MAX(id) FROM words").fetchone()[0] or 0) + 1
    top = cursor.execute("SELECT MAX(hits) FROM words").fetchone()[0] or 0
    if top == 0:
        node_ok = bytearray(b"\x01") * n
        return
    if TOP_LEMMAS > 0:
        node_ok = bytearray(n)
        kept = 0
        for (wid,) in cursor.execute(
                "SELECT id FROM words WHERE hits > 0 ORDER BY hits DESC LIMIT ?", (TOP_LEMMAS,)):
            if wid < n:
                node_ok[wid] = 1
                kept += 1
        log_msg(f"✂️ Оставлено {kept:,} самых частых слов (из {n:,})")
    elif MIN_LEMMA_HITS > 0:
        node_ok = bytearray(n)
        kept = 0
        for (wid,) in cursor.execute("SELECT id FROM words WHERE hits >= ?", (MIN_LEMMA_HITS,)):
            if wid < n:
                node_ok[wid] = 1
                kept += 1
        log_msg(f"✂️ Оставлено {kept:,} слов с частотой >= {MIN_LEMMA_HITS}")
    else:
        node_ok = bytearray(b"\x01") * n


# ============================================================
# REPORT
# ============================================================
def report():
    log_msg("📐 АНАЛИЗ: подбор размера словаря по готовому ID-файлу")
    if not ID_FILE.exists():
        log_msg("❌ ID-файл не найден.")
        return
    if (cursor.execute("SELECT MAX(hits) FROM words").fetchone()[0] or 0) == 0:
        log_msg("❌ В words все hits=0.")
        return
    t0 = time.perf_counter()
    ids_desc = array('i')
    hits_desc = array('i')
    for wid, h in cursor.execute("SELECT id, hits FROM words WHERE hits > 0 ORDER BY hits DESC"):
        ids_desc.append(wid)
        hits_desc.append(h)
    n_lem = len(ids_desc)
    if not n_lem:
        log_msg("❌ Нет лемм с DF > 0")
        return
    max_id = cursor.execute("SELECT MAX(id) FROM words").fetchone()[0] or 0
    rank = array('i', [BIG_RANK]) * (max_id + 1)
    for i, wid in enumerate(ids_desc):
        rank[wid] = i
    hits_asc = array('i', reversed(hits_desc))
    prefix = array('q', [0]) * (n_lem + 1)
    s = 0
    for i, h in enumerate(hits_asc):
        s += h
        prefix[i + 1] = s
    total_df = s
    log_msg(f"   Всего слов с DF > 0: {n_lem:,}")
    for thr in (10, 50, 100, 1000):
        idx = bisect.bisect_left(hits_asc, thr)
        cnt = n_lem - idx
        log_msg(f"   Слов с частотой >= {thr:>5}: {cnt:>10,}")


# ============================================================
# Неизвестные слова
# ============================================================
_wmorph = None


def _init_worker():
    global _wmorph
    import pymorphy3
    _wmorph = pymorphy3.MorphAnalyzer()


def _lemm_chunk(words):
    global _wmorph
    if _wmorph is None:
        _init_worker()
    out = []
    for w in words:
        try:
            p = _wmorph.parse(w)[0]
            tag = p.tag.POS
            out.append((w, p.normal_form, POS_RU.get(tag, "неизвестно") if tag else "неизвестно"))
        except Exception:
            out.append((w, w, "неизвестно"))
    return out


def dump_unknown():
    if not unknown_words:
        return
    top = unknown_words.most_common(UNKNOWN_DUMP_LIMIT)
    with UNKNOWN_FILE.open("w", encoding="utf-8") as f:
        for w, c in top:
            f.write(f"{w}\t{c}\n")
    log_msg(f"📝 Выгружено {len(top):,} неизвестных слов (для лемматизации)")


def lemmatize_unknown():
    global next_word_id
    if not unknown_words:
        return
    words = [w for w, _ in unknown_words.most_common(UNKNOWN_DUMP_LIMIT)]
    log_msg(f"🔤 Определяю базовые формы для {len(words):,} слов...")
    t = time.perf_counter()
    from concurrent.futures import ProcessPoolExecutor
    chunks = [words[i:i + 5000] for i in range(0, len(words), 5000)]
    results = []
    with ProcessPoolExecutor(max_workers=NUM_WORKERS, initializer=_init_worker) as ex:
        for part in ex.map(_lemm_chunk, chunks):
            results.extend(part)
    lemma_rows, word_rows = [], []
    for raw, lemma, pos in results:
        lemma_rows.append((raw, lemma, pos))
        if (lemma not in allowed_lemmas and pos in ALLOWED_POS
                and len(lemma) >= MIN_LEMMA_LEN
                and (not CYRILLIC_ONLY or _CYR.match(lemma))):
            wid = next_word_id
            next_word_id += 1
            allowed_lemmas[lemma] = wid
            word_rows.append((wid, lemma, pos))
    cursor.executemany("INSERT OR IGNORE INTO lemmas(word, lemma, pos) VALUES(?,?,?)", lemma_rows)
    if word_rows:
        cursor.executemany("INSERT OR IGNORE INTO words(id, word, pos, count, hits) VALUES(?,?,?,0,0)",
                           word_rows)
    conn.commit()
    log_msg(f"   Найдено новых базовых форм: {len(word_rows):,} за {fmt(time.perf_counter() - t)}")


# ============================================================
# Загрузка словаря
# ============================================================
def load_minus():
    global minus_words
    minus_words = set()
    if MINUS_FILE.exists():
        with MINUS_FILE.open("r", encoding="utf-8") as f:
            for line in f:
                w = line.strip().lower()
                if w:
                    minus_words.add(w)
    added = 0
    try:
        ph = ",".join("?" * len(STOP_POS))
        for (w,) in cursor.execute(f"SELECT word FROM words WHERE pos IN ({ph})", STOP_POS):
            if w and w not in minus_words:
                minus_words.add(w)
                added += 1
    except Exception:
        pass
    log_msg(f"🚫 Загружено стоп-слов: {len(minus_words):,}")


def load_dictionaries(show_pos=True):
    global next_word_id, max_word_id
    t = time.perf_counter()
    max_word_id = cursor.execute("SELECT MAX(id) FROM words").fetchone()[0] or 0
    next_word_id = max_word_id + 1
    ph = ",".join("?" * len(ALLOWED_POS))
    kept = skipped = blocked_lemmas = 0
    for wid, lemma in cursor.execute(f"SELECT id, word FROM words WHERE pos IN ({ph})", ALLOWED_POS):
        if lemma in minus_words:
            blocked_lemmas += 1
            continue
        if len(lemma) < MIN_LEMMA_LEN:
            skipped += 1
            continue
        if CYRILLIC_ONLY and not _CYR.match(lemma):
            skipped += 1
            continue
        allowed_lemmas[lemma] = wid
        raw_to_id[lemma] = wid
        kept += 1
    stats["dict_lemmas"] = kept
    forms = zeros = blocked_forms = 0
    read_cur = conn.cursor()
    for raw, lemma in read_cur.execute("SELECT word, lemma FROM lemmas"):
        if lemma in minus_words:
            raw_to_id[raw] = 0
            blocked_forms += 1
            continue
        wid = allowed_lemmas.get(lemma)
        if wid is not None:
            raw_to_id[raw] = wid
            forms += 1
        elif MARK_FILTERED_FORMS and raw not in raw_to_id:
            raw_to_id[raw] = 0
            zeros += 1
    read_cur.close()
    stats["dict_forms"] = forms
    stats["dict_zero"] = zeros
    for w in minus_words:
        raw_to_id[w] = 0
    log_msg(f"📖 Словарь загружен: {kept:,} базовых слов, {forms:,} форм за {fmt(time.perf_counter() - t)}")


# ============================================================
# ЭТАП 1: скан
# ============================================================
def stage_scan(resume_offset=0, resume_id_offset=0, resume_records=0, resume_lines=0):
    global interrupted
    log_msg(f"\n[1/6] Сканирую файл (порог частоты: {MIN_QUERY_FREQ})...")
    stats["scan_start"] = time.perf_counter()
    total_size = INPUT_FILE.stat().st_size

    if resume_offset > 0 and ID_FILE.exists() and resume_id_offset >= 8:
        meta = load_stats_meta()
        if meta and meta.get("byte_offset", 0) <= resume_offset:
            resume_offset = meta.get("byte_offset", resume_offset)
            resume_id_offset = meta.get("id_file_offset", resume_id_offset)
            resume_records = meta.get("records", resume_records)
            resume_lines = meta.get("lines", resume_lines)
        with ID_FILE.open("r+b") as t:
            t.truncate(resume_id_offset)
        id_f = ID_FILE.open("ab")
        log_msg(f"      Продолжаю чтение с байта {resume_offset:,}")
    else:
        id_f = ID_FILE.open("wb")
        id_f.write(ID_STRUCT_HEADER.pack(ID_FILE_MAGIC, ID_FILE_VERSION))
        resume_offset = 0
        resume_records = 0
        resume_lines = 0
        for p in (STATS_META_FILE,):
            if p.exists():
                p.unlink()

    process = make_processor(MIN_QUERY_FREQ, MAX_WORDS_PER_QUERY)
    buffer = bytearray()
    extend = buffer.extend
    packers = _PACKERS
    count_pack = ID_STRUCT_COUNT.pack
    weights = word_weight
    hits = word_hits
    records = resume_records
    offset = resume_offset
    lines = resume_lines
    kept = 0
    tail = b""
    last_status = 0.0
    last_ckpt = time.perf_counter()
    start_time = time.perf_counter()

    def write_buffer():
        if buffer:
            id_f.write(buffer)
            buffer.clear()

    def checkpoint():
        nonlocal last_ckpt
        process.sync()
        write_buffer()
        id_f.flush()
        idpos = id_f.tell()
        save_stats_arrays({"byte_offset": offset, "id_file_offset": idpos,
                           "records": records, "lines": lines})
        progress["stage"] = "scan"
        progress["byte_offset"] = offset
        progress["id_file_offset"] = idpos
        progress["records_written"] = records
        progress["lines"] = lines
        save_progress(update_config=True)
        last_ckpt = time.perf_counter()

    try:
        with INPUT_FILE.open("rb") as f:
            f.seek(offset)
            while not interrupted:
                chunk = f.read(READ_CHUNK)
                if not chunk:
                    break
                data = tail + chunk if tail else chunk
                cut = data.rfind(b"\n")
                if cut < 0:
                    tail = data
                    continue
                block = data[:cut + 1]
                tail = data[cut + 1:]
                for line in block.decode("utf-8", errors="ignore").split("\n"):
                    if not line:
                        continue
                    lines += 1
                    r = process(line)
                    if r is None:
                        continue
                    ids, freq = r
                    kept += 1
                    for wid in ids:
                        weights[wid] += freq
                        hits[wid] += 1
                    nw = len(ids)
                    extend(count_pack(nw))
                    k = nw + 1
                    if k < 65:
                        extend(packers[k].pack(*ids, freq))
                    else:
                        extend(struct.pack(f"<{k}I", *ids, freq))
                    records += 1
                offset += len(block)
                if len(buffer) >= ID_FILE_BUFFER_SIZE:
                    write_buffer()
                now = time.perf_counter()
                if now - last_ckpt >= CHECKPOINT_SEC:
                    checkpoint()
                if PROGRESS_EVERY > 0 and now - last_status >= PROGRESS_EVERY:
                    last_status = now
                    run = now - start_time
                    done_lines = lines - resume_lines
                    speed = done_lines / run if run > 0 else 0
                    eta = (total_size - offset) / (offset - resume_offset) * run \
                        if offset > resume_offset else 0
                    status_line(f"      [{fmt(run)}] {offset / total_size * 100:5.1f}% | "
                                f"{short(speed)} стр/с | осталось: {fmt(eta)[:5]} | "
                                f"строк {short(done_lines)}{rss_s()}")
        checkpoint()
        import_stats_arrays()
    finally:
        status_end()
        id_f.close()
        process.sync()
        stats["lines"] = lines
        stats["lines_kept"] = kept
        stats["records"] = records
        stats["scan_end"] = time.perf_counter()
    if interrupted:
        log_msg(f"      Остановлено на байте {offset:,}. Прогресс сохранён.")
        return False

    log_msg(
        f"      Прочитано строк: {lines:,} | Найдено связей: {kept:,} | Время: {fmt(stats['scan_end'] - stats['scan_start'])}")
    progress["stage"] = "links"
    progress["id_file_offset"] = 8
    progress["links_records"] = 0
    save_progress(update_config=True)
    return True


# ============================================================
# ЭТАП 2: связи
# ============================================================
def flush_links():
    if not links_buffer:
        return
    t = time.perf_counter()
    n = len(links_buffer)
    buf = links_buffer

    def gen():
        for k, v in buf.items():
            yield (k >> 32, k & 0xFFFFFFFF, v >> HIT_BITS, v & HIT_MASK)

    cursor.executemany(SQL_UPSERT_LINKS, gen())
    conn.commit()
    buf.clear()
    stats["links_saved"] += n
    stats["commits"] += 1


def stage_links(resume_offset=8, resume_records=0):
    global interrupted
    log_msg("\n[4/6] Строю связи между словами...")
    stats["links_start"] = time.perf_counter()
    if not ID_FILE.exists():
        return False
    load_node_filter()
    file_size = ID_FILE.stat().st_size
    buf = links_buffer
    ok = node_ok
    n_ok = len(ok)
    packers = _PACKERS
    unpack_from = struct.unpack_from
    records = resume_records
    pairs_total = pairs_kept = 0
    base = 8
    tail = b""
    last_status = 0.0
    t_start = time.perf_counter()
    last_ckpt = t_start
    with ID_FILE.open("rb") as f:
        header = f.read(8)
        if len(header) < 8:
            return False
        magic, version = ID_STRUCT_HEADER.unpack(header)
        if magic != ID_FILE_MAGIC or version != ID_FILE_VERSION:
            return False
        if 8 <= resume_offset <= file_size:
            base = resume_offset
        f.seek(base)
        while not interrupted:
            chunk = f.read(READ_CHUNK)
            if not chunk:
                break
            data = tail + chunk if tail else chunk
            n = len(data)
            pos = 0
            since = 0
            while True:
                if pos + 2 > n:
                    break
                nw = data[pos] | (data[pos + 1] << 8)
                end = pos + 2 + (nw + 1) * 4
                if end > n or nw < 2 or nw > 64:
                    break
                k = nw + 1
                if k < 65:
                    vals = packers[k].unpack_from(data, pos + 2)
                else:
                    vals = unpack_from(f"<{k}I", data, pos + 2)
                freq = vals[-1]
                inc = (freq << HIT_BITS) + 1
                if nw == 2:
                    a = vals[0]
                    b = vals[1]
                    pairs_total += 1
                    if a < n_ok and b < n_ok and ok[a] and ok[b] and a != b:
                        if a > b:
                            a, b = b, a
                        buf[(a << 32) | b] += inc
                        pairs_kept += 1
                else:
                    ids = [x for x in vals[:-1] if x < n_ok and ok[x]]
                    m = len(ids)
                    pairs_total += nw * (nw - 1) // 2
                    if m >= 2:
                        for a, b in combinations(ids, 2):
                            buf[(a << 32) | b] += inc
                        pairs_kept += m * (m - 1) // 2
                records += 1
                pos = end
                since += 1
                if since >= 50_000:
                    since = 0
                    now = time.perf_counter()
                    if buf and (len(buf) >= LINKS_BUFFER_LIMIT or now - last_ckpt >= CHECKPOINT_SEC):
                        flush_links()
                        progress["stage"] = "links"
                        progress["id_file_offset"] = base + pos
                        progress["links_records"] = records
                        save_progress()
                        last_ckpt = time.perf_counter()
                    now = time.perf_counter()
                    if now - last_status >= STATUS_UPDATE_EVERY_SEC:
                        last_status = now
                        run = now - t_start
                        done = base + pos
                        speed = (records - resume_records) / run if run > 0 else 0
                        eta = (file_size - done) / ((done - 8) / run) if done > 8 and run > 0 else 0
                        status_line(f"      [{fmt(run)}] {done / file_size * 100:5.1f}% | "
                                    f"{speed:,.0f} пар/с | осталось: {fmt(eta)[:5]} | "
                                    f"пар: {records:,}{rss_s()}")
                    if interrupted:
                        break
            base += pos
            tail = data[pos:]
    flush_links()
    progress["stage"] = "links"
    progress["id_file_offset"] = base
    progress["links_records"] = records
    save_progress()
    stats["pairs_total"] = pairs_total
    stats["pairs_kept"] = pairs_kept
    stats["links_end"] = time.perf_counter()
    if interrupted:
        return False

    log_msg(f"      Найдено пар: {pairs_kept:,} | Время: {fmt(stats['links_end'] - stats['links_start'])}")
    return True


# ============================================================
# ЭТАП 3: Отсечение
# ============================================================
def stage_prune():
    log_msg(f"\n[5/6] Убираю редкие связи (порог: встретились в {MIN_PAIR_HITS}+ запросах)...")
    t = time.perf_counter()
    before = cursor.execute("SELECT COUNT(*) FROM links").fetchone()[0]
    cursor.execute("DELETE FROM links WHERE hits < ? OR count < ?",
                   (MIN_PAIR_HITS, MIN_PAIR_COUNT))
    conn.commit()
    after = cursor.execute("SELECT COUNT(*) FROM links").fetchone()[0]

    nodes = cursor.execute(
        "SELECT COUNT(*) FROM (SELECT word1_id FROM links UNION SELECT word2_id FROM links)"
    ).fetchone()[0]
    stats["links_final"] = after

    log_msg(f"\n[6/6] Готово!")
    log_msg(f"      Узлов (слов): {nodes:,}")
    log_msg(f"      Связей: {after:,}")
    log_msg(f"      Размер базы: {human(DB_FILE.stat().st_size)}")
    log_msg(f"      Время отсечения: {fmt(time.perf_counter() - t)}")

    cursor.execute("ANALYZE")
    conn.commit()
    if VACUUM_AFTER_PRUNE:
        conn.execute("VACUUM")


# ============================================================
# Статус / итог
# ============================================================
def print_status():
    print("\n" + "=" * 70)
    print("📋 СТАТУС")
    print("=" * 70)
    p = load_progress()
    if p:
        print(f"   Стадия: {p.get('stage')} | {p.get('timestamp')}")
    for f in (INPUT_FILE, ID_FILE, WEIGHT_FILE, HITS_FILE, DB_FILE):
        print(f"   {f.name:<20} {human(f.stat().st_size) if f.exists() else '—'}")
    print(f"   💽 Свободно: {human(free_space())}")
    try:
        total = cursor.execute("SELECT COUNT(*) FROM words").fetchone()[0]
        withdf = cursor.execute("SELECT COUNT(*) FROM words WHERE hits > 0").fetchone()[0]
        print(f"   words: {total:,} всего, {withdf:,} с DF > 0")
        print(
            f"   links: {'пуста' if cursor.execute('SELECT 1 FROM links LIMIT 1').fetchone() is None else 'есть данные'}")
    except Exception as e:
        pass
    print("=" * 70)


def print_stats():
    total = time.perf_counter() - stats["start"]
    print("\n" + "=" * 70)
    print("⏸️ ПРЕРВАНО" if interrupted else "✅ СБОРКА ЗАВЕРШЕНА")
    print("-" * 70)
    print(f"Общее время:        {fmt(total)}")
    if stats["scan_end"]:
        print(f"  Сканирование:     {fmt(stats['scan_end'] - stats['scan_start'])}")
    if stats["links_end"]:
        print(f"  Построение связей: {fmt(stats['links_end'] - stats['links_start'])}")
    print("-" * 70)
    print(f"Строк прочитано:      {stats['lines']:,}")
    print(f"Связей в финале:      {stats['links_final']:,}")
    print("=" * 70)


def signal_handler(sig, frame):
    global interrupted
    if interrupted:
        sys.exit(1)
    interrupted = True
    print("\n⏸️ Остановка: сохраняю чекпоинт...")


# ============================================================
# main
# ============================================================
class QuietParser(argparse.ArgumentParser):
    def error(self, message):
        msg = str(message)
        if msg.startswith("unrecognized arguments"):
            bad = msg.split(":", 1)[-1].strip()
            print(f"⛔ Неизвестный параметр:{bad}")
        else:
            print(f"⛔ {msg}")
        sys.exit(2)


def parse_args():
    p = QuietParser(description="Граф связей.")
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--report", action="store_true")
    p.add_argument("--status", action="store_true")
    p.add_argument("--df-hist", action="store_true")
    p.add_argument("--restart", action="store_true")
    p.add_argument("--min-freq", type=int, default=MIN_QUERY_FREQ)
    p.add_argument("--min-pair-hits", type=int, default=MIN_PAIR_HITS)
    p.add_argument("--top-lemmas", type=int, default=TOP_LEMMAS)
    p.add_argument("--max-words", type=int, default=MAX_WORDS_PER_QUERY)
    p.add_argument("--workers", type=int, default=NUM_WORKERS)
    p.add_argument("--cache-gb", type=float, default=CACHE_GB)
    p.add_argument("--progress-every", type=float, default=-1)
    p.add_argument("--quiet", action="store_true")
    return p.parse_args()


def main():
    global interrupted, MIN_QUERY_FREQ, MIN_PAIR_HITS, MIN_PAIR_COUNT, TOP_LEMMAS
    global MIN_LEMMA_HITS, MAX_WORDS_PER_QUERY, CYRILLIC_ONLY, LEMMATIZE_UNKNOWN
    global NUM_WORKERS, CACHE_GB, LINKS_BUFFER_LIMIT, REPORT_CHUNKS, REPORT_CHUNK_SIZE
    global MAKE_HITS_INDEX, PROGRESS_EVERY, QUIET, QUERY_COL, FREQ_COL
    global ALLOWED_POS, MARK_FILTERED_FORMS, LINE_DELIM, UNKNOWN_DUMP_LIMIT

    a = parse_args()
    restart = a.restart

    if a.min_freq != MIN_QUERY_FREQ:
        MIN_QUERY_FREQ = a.min_freq
    if a.min_pair_hits != MIN_PAIR_HITS:
        MIN_PAIR_HITS = a.min_pair_hits
    if a.top_lemmas != TOP_LEMMAS:
        TOP_LEMMAS = a.top_lemmas
    if a.max_words != MAX_WORDS_PER_QUERY:
        MAX_WORDS_PER_QUERY = a.max_words
    if a.workers != NUM_WORKERS:
        NUM_WORKERS = max(1, a.workers)
    if a.cache_gb != CACHE_GB:
        CACHE_GB = max(0.05, a.cache_gb)
    PROGRESS_EVERY = a.progress_every
    QUIET = a.quiet

    build = not (a.dry_run or a.report or a.status or a.df_hist)
    if build:
        if "LEMMATIZE_UNKNOWN" not in CONFIG_APPLIED:
            LEMMATIZE_UNKNOWN = True
        UNKNOWN_DUMP_LIMIT = max(UNKNOWN_DUMP_LIMIT, BUILD_DUMP_LIMIT)
        if "--min-pair-hits" not in sys.argv and "MIN_PAIR_HITS" not in CONFIG_APPLIED:
            MIN_PAIR_HITS = 10
        if TOP_LEMMAS == 0 and "TOP_LEMMAS" not in CONFIG_APPLIED:
            TOP_LEMMAS = 200_000

    init_console()
    signal.signal(signal.SIGINT, signal_handler)
    stats["start"] = time.perf_counter()

    if build:
        print("=" * 70)
        print("🚀 СБОРКА ГРАФА СВЯЗЕЙ")
        print("=" * 70)
        print(f"   Минимальный вес запроса:    {MIN_QUERY_FREQ}")
        print(f"   Слов в запросе (макс):      {MAX_WORDS_PER_QUERY}")
        print(f"   Размер словаря:             {f'топ-{TOP_LEMMAS:,}' if TOP_LEMMAS else 'ВСЕ'}")
        print(f"   Отсечение редких связей:    пара в {MIN_PAIR_HITS}+ запросах")
        print("=" * 70)

    light = a.report or a.status or a.df_hist
    readonly = a.dry_run or a.report or a.status or a.df_hist
    if not light and not INPUT_FILE.exists():
        print(f"❌ Нет файла: {INPUT_FILE}")
        return
    if not light:
        detect_format(verbose=True)

    connect_db(readonly=readonly)
    if not readonly:
        init_schema()

    if a.status:
        print_status()
        disconnect_db()
        return

    saved = load_progress()
    if saved and saved.get("config"):
        progress["config"] = saved["config"]

    stage = "scan"
    off = recs = lrecs = rlines = 0
    lidoff = 8

    if build:
        if not restart and saved and saved.get("stage") == "done":
            print("✅ Граф уже собран.")
            disconnect_db()
            return
        if restart:
            export_groups() # <-- СОХРАНЯЕМ ГРУППЫ ПЕРЕД ОЧИСТКОЙ
            reset_all()
            clear_progress()
            progress["build_started"] = True
            progress["stage"] = "scan"
            save_progress()
        elif saved and saved.get("build_started") and saved.get("stage") in ("scan", "links", "prune"):
            if saved.get("stage") == "scan" and saved.get("config") != scan_config():
                export_groups() # <-- СОХРАНЯЕМ ГРУППЫ ПЕРЕД ОЧИСТКОЙ
                reset_all()
                clear_progress()
                progress["build_started"] = True
                progress["stage"] = "scan"
                save_progress()
            else:
                stage = saved.get("stage", "scan")
                off = saved.get("byte_offset", 0)
                lidoff = saved.get("id_file_offset", 8) or 8
                recs = saved.get("records_written", 0)
                lrecs = saved.get("links_records", 0)
                rlines = saved.get("lines", 0)
        else:
            export_groups() # <-- СОХРАНЯЕМ ГРУППЫ ПЕРЕД ОЧИСТКОЙ
            reset_all()
            clear_progress()
            progress["build_started"] = True
            progress["stage"] = "scan"
            save_progress()

    need_dict = a.dry_run or stage == "scan"
    if need_dict:
        load_minus()
        load_dictionaries(show_pos=True)
    else:
        max_word_id = cursor.execute("SELECT MAX(id) FROM words").fetchone()[0] or 0
    stats["init_end"] = time.perf_counter()

    if a.dry_run:
        dry_run()
        disconnect_db()
        return
    if a.report:
        report()
        disconnect_db()
        return

    if stage in ("scan", "links", "prune"):
        if stage == "scan":
            init_stats_arrays(load_existing=(off > 0))
        try:
            if stage == "scan":
                rounds = 0
                if build and saved and saved.get("build_started") and off > 0:
                    rounds = int(saved.get("build_round", 0) or 0)
                while True:
                    rounds += 1
                    progress["build_round"] = rounds
                    save_progress()
                    if rounds > 1:
                        reset_round_stats()
                        off = recs = rlines = 0
                        lidoff, lrecs = 8, 0
                        load_minus()
                        load_dictionaries(show_pos=True)
                        init_stats_arrays(load_existing=False)
                    if off == 0 and not check_disk(
                            max(5 * 1024 ** 3, INPUT_FILE.stat().st_size * 0.25), "ID-файл"):
                        disconnect_db()
                        return
                    if not stage_scan(off, lidoff, recs, rlines):
                        return
                    off = recs = rlines = 0
                    lidoff, lrecs = 8, 0
                    dump_unknown()
                    before = len(allowed_lemmas)
                    lemmatize_unknown()
                    added = len(allowed_lemmas) - before
                    share = stats["tokens_unknown"] / max(
                        1, stats["tokens_unknown"] + stats["tokens_kept"])
                    if (added == 0 or share <= BUILD_UNKNOWN_TARGET
                            or rounds >= BUILD_MAX_ROUNDS or interrupted):
                        break
                raw_to_id.clear()
                allowed_lemmas.clear()
                stage = "links"
                progress["stage"] = "links"
                save_progress()
            if stage == "links":
                if not stage_links(lidoff, lrecs):
                    return
                stage = "prune"
                progress["stage"] = "prune"
                save_progress()
            if stage == "prune":
                stage_prune()
            progress["stage"] = "done"
            save_progress()
            
            # ВОССТАНАВЛИВАЕМ ГРУППЫ ПОСЛЕ УСПЕШНОЙ СБОРКИ
            if build:
                import_groups()
                
        finally:
            print_stats()
            disconnect_db()


if __name__ == "__main__":
    main()
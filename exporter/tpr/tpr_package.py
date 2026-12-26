#!/usr/bin/env python3

"""Build dpd.pkg.db: DPD for Tipitaka Pali Reader as one extension package.

The package holds everything TPR's dictionary shows: the headword and root
entries, the inflection and word-split lookups, the grammar tables, and the
extras behind the Inflect, √ family, Samāsas and Frequency buttons. TPR
installs a package in one transaction and keeps it, so it is applied again
after an app update replaces the databases. The format is described in
tools/extension_packages/README.md of bksubhuti/tipitaka-pali-reader.

Everything comes from dpd.db alone, so the package can be built from a DPD
release: `uv run python exporter/tpr/tpr_package.py --db dpd.db`.
"""

import argparse
import json
import sqlite3
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile

from db.db_helpers import get_db_session
from db.models import DpdHeadword, FamilyCompound, FamilyRoot, Lookup
from exporter.goldendict.helpers import TODAY
from exporter.tpr import tpr_exporter as tpr
from exporter.tpr import tpr_lang
from tools.headwords_clean_set import make_clean_headwords_set
from tools.pali_sort_key import pali_list_sorter, pali_sort_key
from tools.paths import ProjectPaths
from tools.configger import config_test
from tools.printer import printer as pr
from tools.uposatha_day import UposathaManger

PACKAGE_ID = "dpd"
PACKAGE_FORMAT = 1

# Where TPR downloads the package: the `dpd` release of tpr_downloads, to
# which the release workflow uploads it (jsdelivr refuses files over 20 MB).
RELEASE_URL = "https://github.com/bksubhuti/tpr_downloads/releases/download/dpd/dpd.pkg.zip"

# The tables TPR has had since the .sql downloads, emptied and refilled.
BASE_TABLES = {
    "dpd": """("id" integer, "word" text, "definition" text, "book_id" integer,
        "has_inflections" INTEGER DEFAULT 0, "has_root_family" INTEGER DEFAULT 0,
        "has_compound_family" INTEGER DEFAULT 0,
        "has_word_family" INTEGER DEFAULT 0, "has_freq" INTEGER DEFAULT 0)""",
    "dpd_inflections_to_headwords": """("inflection" TEXT, "headwords" TEXT)""",
    "dpd_word_split": """("word" TEXT NOT NULL, "breakup" TEXT)""",
    "dpd_grammar": """("word" TEXT, "definition" TEXT)""",
}

BASE_INDEXES = [
    'CREATE INDEX IF NOT EXISTS main.dpd_index ON dpd ("word", "book_id")',
    "CREATE INDEX IF NOT EXISTS main.dpd_headwords_index "
    'ON dpd_inflections_to_headwords ("inflection" ASC)',
    'CREATE INDEX IF NOT EXISTS main.dpd_word_split_index ON dpd_word_split ("word")',
    'CREATE INDEX IF NOT EXISTS main.dpd_grammar_index ON dpd_grammar ("word")',
]

# The extras belong to DPD alone, so they are dropped and made again: a
# column added here then reaches devices that have the old table.
EXTRA_TABLES = {
    "dpd__inflections": """("id" INTEGER NOT NULL, "stem" VARCHAR NOT NULL,
        "pattern" VARCHAR NOT NULL, "inflections" VARCHAR NOT NULL,
        PRIMARY KEY ("id"))""",
    "dpd__family_root": """("root_family_key" VARCHAR NOT NULL,
        "root_key" VARCHAR NOT NULL, "root_family" VARCHAR NOT NULL,
        "root_meaning" VARCHAR NOT NULL, "data" VARCHAR NOT NULL,
        "count" INTEGER NOT NULL, PRIMARY KEY ("root_family_key", "root_key"))""",
    "dpd__word_family_root": """("id" INTEGER NOT NULL,
        "family_root" VARCHAR NOT NULL, "root_key" VARCHAR NOT NULL DEFAULT '',
        PRIMARY KEY ("id"))""",
    "dpd__family_compound": """("compound_family" VARCHAR NOT NULL,
        "data" VARCHAR NOT NULL, "count" INTEGER NOT NULL,
        PRIMARY KEY ("compound_family"))""",
    "dpd__word_family_compound": """("id" INTEGER NOT NULL,
        "family_compound" VARCHAR NOT NULL, PRIMARY KEY ("id"))""",
    "freq": """("headword" TEXT, "freq_data" TEXT, "id" INTEGER,
        PRIMARY KEY ("headword"))""",
}

EXTRA_INDEXES = [
    "CREATE INDEX IF NOT EXISTS main.dpd__family_root_family "
    'ON dpd__family_root ("root_family")',
    'CREATE INDEX IF NOT EXISTS main.freq_id ON freq ("id")',
]


class GlobalVars:
    def __init__(self, db_path: Path) -> None:
        self.pth = ProjectPaths()
        self.db_session = get_db_session(db_path)
        dpd_db = self.db_session.query(DpdHeadword).all()
        self.dpd_db: list[DpdHeadword] = sorted(
            dpd_db, key=lambda x: pali_sort_key(x.lemma_1)
        )
        self.all_headwords_clean: set[str] = make_clean_headwords_set(self.dpd_db)

        # filled by the functions in tpr_exporter
        self.tpr_data_list: list[dict[str, str | int]] = []
        self.deconstructor_data_list: list[dict[str, str]] = []

        self.i2h_rows: list[tuple[str, str]] = []
        self.grammar_rows: list[tuple[str, str]] = []
        self.extras: dict[str, list[tuple]] = {}


def make_i2h(g: GlobalVars) -> None:
    """Inflections to headwords, from the headwords column of the lookup table.

    The same as the i2h.tsv the db pipeline writes, which a release does not
    carry: the lookup holds headword ids where the tsv holds lemmas.
    """
    pr.green_tmr("compiling inflections to headwords")
    lemmas = {i.id: i.lemma_1 for i in g.dpd_db}
    i2h: dict[str, list[str]] = {}
    for i in g.db_session.query(Lookup).filter(Lookup.headwords != "").all():
        found = [lemmas[id] for id in i.headwords_unpack if id in lemmas]
        if found:
            i2h[i.lookup_key] = pali_list_sorter(found)

    # as tpr_exporter.add_roots_to_i2h
    for r in g.db_session.query(tpr.DpdRoot).all():
        if r.root_clean not in i2h:
            i2h[r.root_clean] = [r.root_clean]
        if r.root_no_sign not in i2h:
            i2h[r.root_no_sign] = [r.root_clean]

    g.i2h_rows = [(k, ",".join(v)) for k, v in i2h.items()]
    pr.yes(len(g.i2h_rows))


def grammar_row(headword: str, pos: str, grammar: str) -> str:
    if grammar in ("", "indeclinable", "indeclineable"):
        return f"<tr><td><b>{pos}</b></td><td colspan='3'>indeclineable</td></tr>"
    return (
        f"<tr><td><b>{pos}</b></td><td>{grammar}</td>"
        f"<td>of</td><td>{headword}</td></tr>"
    )


def make_grammar(g: GlobalVars) -> None:
    """Every grammatical possibility of each inflected form, as TPR shows it."""
    pr.green_tmr("compiling grammar")
    # The lookup leaves out words that do not inflect; TPR has shown them as
    # indeclineable, one row for each part of speech.
    indeclinable: dict[str, list[str]] = {}
    for i in g.dpd_db:
        if i.stem == "-" and i.pos not in indeclinable.get(i.lemma_clean, []):
            indeclinable.setdefault(i.lemma_clean, []).append(i.pos)

    cache: dict[str, str] = {}
    body_of: dict[str, str] = {}
    for i in g.db_session.query(Lookup).filter(Lookup.grammar != "").all():
        body = cache.get(i.grammar)
        if body is None:
            body = "".join(grammar_row(*t) for t in i.grammar_unpack)
            cache[i.grammar] = body
        body_of[i.lookup_key] = body
    for word, parts in indeclinable.items():
        body_of[word] = body_of.get(word, "") + "".join(
            grammar_row(word, pos, "") for pos in parts
        )

    g.grammar_rows = [
        (word, f"<div class='dpd_grammar'><table class='dpd_grammar'>{body}</table></div>")
        for word, body in body_of.items()
    ]
    rows = g.grammar_rows
    pr.yes(len(rows))


def make_extras(g: GlobalVars) -> None:
    """The tables behind the Inflect, √ family, Samāsas and Frequency buttons."""
    pr.green_tmr("compiling extras")
    inflections = []
    word_family_root = []
    word_family_compound = []
    freq = []
    for i in g.dpd_db:
        if i.stem and i.stem != "-" and i.pattern and i.inflections:
            inflections.append((i.id, i.stem, i.pattern, i.inflections))
        if i.family_root:
            word_family_root.append((i.id, i.family_root, i.root_key))
        if i.family_compound:
            word_family_compound.append((i.id, i.family_compound))
        if i.freq_data:
            freq.append((i.lemma_1, i.freq_data, i.id))

    family_root = [
        (r.root_family_key, r.root_key, r.root_family, r.root_meaning, r.data, r.count)
        for r in g.db_session.query(FamilyRoot).all()
    ]
    family_compound = [
        (f.compound_family, f.data, f.count)
        for f in g.db_session.query(FamilyCompound).all()
    ]

    g.extras = {
        "dpd__inflections": inflections,
        "dpd__family_root": family_root,
        "dpd__word_family_root": word_family_root,
        "dpd__family_compound": family_compound,
        "dpd__word_family_compound": word_family_compound,
        "freq": freq,
    }
    pr.yes(sum(len(v) for v in g.extras.values()))


def headword_rows(g: GlobalVars) -> list[tuple]:
    """The dpd table, with the flags that show each button."""
    inflected = {r[0] for r in g.extras["dpd__inflections"]}
    in_root_family = {r[0] for r in g.extras["dpd__word_family_root"]}
    in_compound_family = {r[0] for r in g.extras["dpd__word_family_compound"]}
    compound_families = {r[0] for r in g.extras["dpd__family_compound"]}
    with_freq = {r[2] for r in g.extras["freq"]}
    clean = {i.id: i.lemma_clean for i in g.dpd_db}

    rows = []
    for d in g.tpr_data_list:
        id = int(d["id"])
        is_headword = id != 0  # roots have id 0
        rows.append(
            (
                id,
                d["word"],
                d["definition"],
                d["book_id"],
                int(is_headword and id in inflected),
                int(is_headword and id in in_root_family),
                int(
                    is_headword
                    and (
                        id in in_compound_family
                        or clean.get(id, "") in compound_families
                    )
                ),
                0,
                int(is_headword and id in with_freq),
            )
        )
    return rows


def flat(sql: str) -> str:
    return " ".join(sql.split())


def commands() -> list[tuple[str, str, str | None, str | None]]:
    """The install steps: (phase, op, target, arg)."""
    steps: list[tuple[str, str, str | None, str | None]] = []
    for table, columns in BASE_TABLES.items():
        steps.append(
            ("install", "sql", None, f"CREATE TABLE IF NOT EXISTS main.{table} {flat(columns)}")
        )
    for table in BASE_TABLES:
        # dpd holds the translations too (their own book ids): English
        # replaces only its own rows
        where = " WHERE book_id = 11" if table == "dpd" else ""
        steps.append(("install", "sql", None, f"DELETE FROM main.{table}{where}"))
    for table, columns in EXTRA_TABLES.items():
        steps.append(("install", "sql", None, f"DROP TABLE IF EXISTS main.{table}"))
        steps.append(
            ("install", "sql", None, f"CREATE TABLE main.{table} {flat(columns)}")
        )
    for table in [*BASE_TABLES, *EXTRA_TABLES]:
        steps.append(("install", "copy", f"main.{table}", table))
    for index in BASE_INDEXES + EXTRA_INDEXES:
        steps.append(("install", "sql", None, index))
    return steps


def lang_commands(lang: str) -> list[tuple[str, str, str | None, str | None]]:
    """A translation's steps. It adds its own dictionary and touches nothing
    else: English DPD and the shared tables (i2h, word split, grammar,
    extras) stay as they are, and remove takes out only what it added."""
    book = tpr_lang.BOOK_IDS[lang]
    name = tpr_lang.TITLES[lang].replace("'", "''")
    return [
        ("install", "sql", None,
         f"CREATE TABLE IF NOT EXISTS main.dpd {flat(BASE_TABLES['dpd'])}"),
        ("install", "sql", None, f"DELETE FROM main.dpd WHERE book_id = {book}"),
        # new: placed with English DPD and switched on; kept as the reader
        # set it on a re-install or update
        ("install", "sql", None,
         "INSERT OR IGNORE INTO main.dictionary_books "
         "(id, name, user_order, user_choice) VALUES "
         f"({book}, '{name}', "
         "COALESCE((SELECT user_order FROM main.dictionary_books WHERE id = 11), 0), 1)"),
        ("install", "sql", None,
         f"UPDATE main.dictionary_books SET name = '{name}' WHERE id = {book}"),
        ("install", "copy", "main.dpd", "dpd"),
        ("install", "sql", None, BASE_INDEXES[0]),
        # its own √ family and samāsa lists, meanings in its language
        *[step for base in ("dpd__family_root", "dpd__family_compound")
          for step in (
              ("install", "sql", None, f"DROP TABLE IF EXISTS main.{base}_{lang}"),
              ("install", "sql", None,
               f"CREATE TABLE main.{base}_{lang} {flat(EXTRA_TABLES[base])}"),
              ("install", "copy", f"main.{base}_{lang}", f"{base}_{lang}"),
          )],
        ("remove", "sql", None, f"DELETE FROM main.dpd WHERE book_id = {book}"),
        ("remove", "sql", None, f"DROP TABLE IF EXISTS main.dpd__family_root_{lang}"),
        ("remove", "sql", None, f"DROP TABLE IF EXISTS main.dpd__family_compound_{lang}"),
        ("remove", "sql", None, f"DELETE FROM main.dictionary_books WHERE id = {book}"),
    ]


def write_package(g: GlobalVars, out: Path, version: int, lang: str | None = None) -> None:
    pr.green_tmr("writing package")
    out.unlink(missing_ok=True)
    conn = sqlite3.connect(out)
    c = conn.cursor()

    c.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT)")
    c.executemany(
        "INSERT INTO meta VALUES (?, ?)",
        [
            ("id", f"{PACKAGE_ID}_{lang}" if lang else PACKAGE_ID),
            ("version", str(version)),
            ("title", tpr_lang.TITLES[lang] if lang else "Digital Pāḷi Dictionary"),
            (
                "description",
                tpr_lang.DESCRIPTIONS[lang].format(v=version)
                if lang
                else f"DPD {version} with inflections, root and compound families "
                "and frequency",
            ),
            ("format", str(PACKAGE_FORMAT)),
        ],
    )
    c.execute(
        "CREATE TABLE commands (seq INTEGER PRIMARY KEY, "
        "phase TEXT NOT NULL DEFAULT 'install', op TEXT NOT NULL, "
        "target TEXT, arg TEXT)"
    )
    c.executemany(
        "INSERT INTO commands (phase, op, target, arg) VALUES (?, ?, ?, ?)",
        lang_commands(lang) if lang else commands(),
    )

    if lang:  # the translated definitions only, under the translation's book
        book = tpr_lang.BOOK_IDS[lang]
        c.execute(f"CREATE TABLE dpd {BASE_TABLES['dpd']}")
        c.executemany(
            "INSERT INTO dpd VALUES (?,?,?,?,?,?,?,?,?)",
            [(r[0], r[1], r[2], book, *r[4:]) for r in headword_rows(g)],
        )
        for table, rows in tpr_lang.family_rows(g, lang, g.translations_db).items():
            base = table.rsplit("_", 1)[0]
            c.execute(f"CREATE TABLE {table} {EXTRA_TABLES[base]}")
            marks = ",".join("?" * len(rows[0]))
            c.executemany(f"INSERT INTO {table} VALUES ({marks})", rows)
        conn.commit()
        c.execute("VACUUM")
        conn.close()
        pr.yes(f"{out.stat().st_size / 1e6:.0f} MB")
        return

    # the tables the copy steps read, laid out as on the device
    for table, columns in {**BASE_TABLES, **EXTRA_TABLES}.items():
        c.execute(f"CREATE TABLE {table} {columns}")

    c.executemany("INSERT INTO dpd VALUES (?,?,?,?,?,?,?,?,?)", headword_rows(g))
    c.executemany("INSERT INTO dpd_inflections_to_headwords VALUES (?, ?)", g.i2h_rows)
    c.executemany(
        "INSERT INTO dpd_word_split VALUES (?, ?)",
        [(d["word"], d["breakup"]) for d in g.deconstructor_data_list],
    )
    c.executemany("INSERT INTO dpd_grammar VALUES (?, ?)", g.grammar_rows)
    for table, rows in g.extras.items():
        if rows:
            marks = ",".join("?" * len(rows[0]))
            c.executemany(f"INSERT INTO {table} VALUES ({marks})", rows)

    conn.commit()
    c.execute("VACUUM")
    conn.close()
    pr.yes(f"{out.stat().st_size / 1e6:.0f} MB")


def zip_package(out: Path) -> Path:
    pr.green_tmr("zipping")
    zip_path = out.with_suffix("").with_suffix(".pkg.zip")
    with ZipFile(zip_path, "w", ZIP_DEFLATED, compresslevel=9) as z:
        z.write(out, out.name)
    pr.yes(f"{zip_path.stat().st_size / 1e6:.1f} MB")
    return zip_path


def report(out: Path) -> None:
    """Counts, to compare one build with the last."""
    conn = sqlite3.connect(out)
    have = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    tables = [t for t in [*BASE_TABLES, *EXTRA_TABLES] if t in have]
    counts = {t: conn.execute(f"SELECT count(*) FROM {t}").fetchone()[0] for t in tables}
    flags = conn.execute(
        "SELECT sum(has_inflections), sum(has_root_family), "
        "sum(has_compound_family), sum(has_freq) FROM dpd"
    ).fetchone()
    conn.close()
    counts["flags (inflect, root, compound, freq)"] = list(flags)
    print(json.dumps(counts, indent=2, ensure_ascii=False))


def update_download_list(zip_path: Path) -> None:
    """Point the TPR download list at today's package.

    Only download_list_2.json: download_list.json is read by TPR versions too
    old to install a package. The entry is found by its URL and listed
    under Dictionaries.
    """
    pr.green_tmr("updating the tpr download list")
    list_path = ProjectPaths().tpr_download_list_2_path
    if not list_path.exists():
        pr.no("no tpr_downloads")
        return
    entry = {
        "name": f"DPD English {TODAY.strftime('%B')} {TODAY.year} All-in-One with Extras",
        "release_date": f"{TODAY.day}.{TODAY.month}.{TODAY.year}",
        "type": "package",
        "category": "Dictionaries",
        "url": RELEASE_URL,
        "filename": zip_path.name,
        "size": f"{zip_path.stat().st_size / 1000 / 1000:.1f} MB",
    }
    tpr._update_download_list(list_path, entry, "/dpd/dpd.pkg.zip")
    pr.yes("OK")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, default=ProjectPaths().dpd_db_path)
    parser.add_argument(
        "--version",
        type=int,
        help="package version, yyyymmdd; by default today, for a release made "
        "on an uposatha day by the workflow",
    )
    parser.add_argument(
        "--out", type=Path, default=Path("exporter/tpr/output/dpd.pkg.db")
    )
    parser.add_argument(
        "--lang",
        choices=["si", "th", "hi", "my", "vi", "id"],
        help="build the Sinhala, Thai, Hindi, Myanmar, Vietnamese or Indonesian package from AI-translated definitions",
    )
    parser.add_argument(
        "--translations",
        type=Path,
        default=Path.home() / "git/dictionary/translations.db",
        help="translations.db made by ~/git/dictionary/scripts/merge.py",
    )
    args = parser.parse_args()
    if args.lang and args.out == Path("exporter/tpr/output/dpd.pkg.db"):
        args.out = Path(f"exporter/tpr/output/dpd_{args.lang}.pkg.db")

    pr.tic()
    pr.yellow_title("building the tpr package")

    # Run by hand with --version, it builds whenever asked. Run by the
    # release workflow, as the tpr exporter is, only for a release: there is
    # no beta package.
    if args.version is None:
        if not config_test("exporter", "make_tpr", "yes"):
            pr.green_title("disabled in config.ini")
            pr.toc()
            return
        if not UposathaManger.uposatha_today():
            pr.green_title("no release today")
            pr.toc()
            return
    version = args.version or int(TODAY.strftime("%Y%m%d"))
    args.out.parent.mkdir(parents=True, exist_ok=True)

    g = GlobalVars(args.db)
    g.translations_db = args.translations  # type: ignore[attr-defined]
    tpr.generate_tpr_data(g)  # type: ignore[arg-type]
    if args.lang:
        tpr_lang.generate_tpr_data_lang(g, args.lang, args.translations)
    tpr.generate_deconstructor_data(g)  # type: ignore[arg-type]
    tpr.add_spelling_mistakes(g)  # type: ignore[arg-type]
    make_i2h(g)
    make_grammar(g)
    make_extras(g)
    write_package(g, args.out, version, args.lang)
    zip_path = zip_package(args.out)
    report(args.out)
    if args.version is None and not args.lang:
        update_download_list(zip_path)
    pr.toc()


if __name__ == "__main__":
    main()

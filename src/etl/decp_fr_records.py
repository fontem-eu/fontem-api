"""DECP's published table, read buyer by buyer.

The consolidated file has one row per (contract, version, holder): a
contract's ``uid`` (buyer SIRET + the buyer's contract id + CPV), a version
for its award and for each modification, told apart by the notification
date, and one row for each holder. ``buyers`` folds the holders into their
version and yields one buyer (SIREN) at a time, so a run holds one buyer's
contracts in memory, never the file's.

Buyers come in 100 shards (the SIREN's last two digits): the unit of the
loader's state, and of a slice for an environment that holds only a part.
"""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterator

#: Columns that belong to the version, one value for all its holder rows.
VERSION_COLUMNS = (
    "id", "nature", "acheteur_id", "acheteur_nom", "objet", "montant", "codeCPV",
    "procedure", "techniques", "dureeMois", "offresRecues", "datePublicationDonnees",
    "formePrix", "typesPrix", "attributionAvance", "tauxAvance", "marcheInnovant",
    "modalitesExecution", "considerationsSociales", "considerationsEnvironnementales",
    "ccag", "sousTraitanceDeclaree", "typeGroupementOperateurs", "origineUE",
    "origineFrance", "lieuExecution_code", "lieuExecution_typeCode", "idAccordCadre",
    "type", "acheteur_categorie", "acheteur_commune_nom", "acheteur_departement_code",
    "montant_anomalie", "sourceDataset",
)
HOLDER_COLUMNS = (
    "titulaire_id", "titulaire_typeIdentifiant", "titulaire_nom", "titulaire_categorie",
    "titulaire_activite_code", "titulaire_commune_nom", "titulaire_departement_code",
)
_SHARDS_AT_ONCE = 10


@dataclass
class Version:
    """One version of a contract as one uid publishes it: the award
    (``number`` 0) or a modification. ``row`` holds the published columns."""
    uid: str
    number: int
    notified: dt.date | None
    row: dict[str, Any]
    holders: list[dict[str, Any]] = field(default_factory=list)


def _query(shards: range) -> str:
    # max: the rows of a version repeat its columns, and where two contracts
    # share an id the reading must not depend on the rows' order.
    firsts = ", ".join(f'max({_BUYER if c == "acheteur_id" else chr(34) + c + chr(34)}) AS "{c}"'
                       for c in VERSION_COLUMNS)
    pack = ", ".join(f'"{c}" := "{c}"' for c in HOLDER_COLUMNS)
    return f"""
    SELECT left({_BUYER}, 9) AS buyer, uid, modification_id AS number,
           dateNotification AS notified, {firsts},
           list(DISTINCT struct_pack({pack})) FILTER (WHERE titulaire_id IS NOT NULL) AS holders
    FROM read_parquet(?)
    WHERE uid IS NOT NULL AND acheteur_id IS NOT NULL
      AND {_within(shards)}
    GROUP BY buyer, uid, number, notified
    ORDER BY substr(buyer, 8, 2), buyer, uid, number, notified
    """


#: The buyer's SIRET without the spaces some are typed with ("330 763 756 ...").
_BUYER = "regexp_replace(acheteur_id, '[^0-9A-Za-z]', '', 'g')"


def _within(shards: range) -> str:
    """SQL: the row's buyer is in one of ``shards``."""
    return (f"try_cast(substr({_BUYER}, 8, 2) AS INTEGER) "
            f"BETWEEN {shards.start} AND {shards.stop - 1}")


def shard_of(buyer: str) -> int:
    """The shard of a buyer's SIREN: its last two digits."""
    return int(buyer[7:9])


def buyers(path: Path, shards: range = range(100), *, memory: str = "1500MB",
           scratch: Path | None = None) -> Iterator[tuple[str, list[Version]]]:
    """(SIREN, its versions) for every buyer of ``shards``, in shard order,
    a contract's versions together and oldest first. Read ten shards at a
    time: the whole file's versions do not fit a Job's memory at once."""
    import duckdb  # pylint: disable=import-outside-toplevel
    with duckdb.connect() as con:
        con.execute(f"SET memory_limit = '{memory}'")
        con.execute("SET threads = 2")
        con.execute("SET preserve_insertion_order = false")
        if scratch is not None:
            con.execute("SET temp_directory = ?", [str(scratch)])
        for start in range(shards.start, shards.stop, _SHARDS_AT_ONCE):
            part = range(start, min(start + _SHARDS_AT_ONCE, shards.stop))
            yield from _read(con, _query(part), path)


@dataclass(frozen=True)
class Supplier:
    """What the file's rows say of one French company (SIREN), all its
    establishments together."""
    siren: str
    name: str | None
    size: str | None
    activity: str | None
    department: str | None        # only when every establishment is in it
    city: str | None


def suppliers(path: Path, shards: range = range(100)) -> Iterator[Supplier]:
    """The companies that hold a contract of the buyers of ``shards``. INSEE's
    name carries the establishment's own in brackets ("Colas France
    (Établissement de Nantes Nord)"): the company is named without it, as
    most of its rows have it."""
    import duckdb  # pylint: disable=import-outside-toplevel
    with duckdb.connect() as con:
        found = con.execute(f"""
        WITH rows AS (
          SELECT DISTINCT left(titulaire_id, 9) AS siren, titulaire_id AS siret,
                 nullif(trim(regexp_replace(titulaire_nom, '\\s*\\(.*$', '')), '') AS name,
                 titulaire_categorie AS size, titulaire_activite_code AS activity,
                 titulaire_departement_code AS department, titulaire_commune_nom AS city
          FROM read_parquet(?)
          WHERE titulaire_id SIMILAR TO '[0-9]{{14}}' AND {_within(shards)})
        SELECT siren, min(name) FILTER (WHERE n = top), max(size), min(activity),
               CASE WHEN count(DISTINCT department) = 1 THEN min(department) END,
               CASE WHEN count(DISTINCT city) = 1 THEN min(city) END
        FROM (SELECT *, max(n) OVER (PARTITION BY siren) AS top
              FROM (SELECT *, count(name) OVER (PARTITION BY siren, name) AS n FROM rows))
        GROUP BY siren ORDER BY siren
        """, [str(path)])
        while rows := found.fetchmany(5000):
            for row in rows:
                yield Supplier(*row)


def odd_ids(path: Path, shards: range = range(100)) -> list[str]:
    """The holders' ids that are no plain SIRET: ``suppliers`` passes over
    them, yet some hold a SIREN (``decp_fr_values.siren_of``)."""
    import duckdb  # pylint: disable=import-outside-toplevel
    with duckdb.connect() as con:
        return [row[0] for row in con.execute(f"""
        SELECT DISTINCT titulaire_id FROM read_parquet(?)
        WHERE titulaire_id NOT SIMILAR TO '[0-9]{{14}}' AND {_within(shards)} ORDER BY 1
        """, [str(path)]).fetchall()]


def rows_in(path: Path) -> int:
    """How many rows the file has (its footer says so)."""
    import duckdb  # pylint: disable=import-outside-toplevel
    with duckdb.connect() as con:
        return con.execute("SELECT count(*) FROM read_parquet(?)", [str(path)]).fetchone()[0]


def _read(con, query: str, path: Path) -> Iterator[tuple[str, list[Version]]]:
    found = con.execute(query, [str(path)])
    names = [c[0] for c in found.description]
    current, versions = "", []
    while rows := found.fetchmany(5000):
        for values in rows:
            row = dict(zip(names, values))
            buyer = row.pop("buyer")
            if buyer != current:
                if versions:
                    yield current, versions
                current, versions = buyer, []
            versions.append(Version(row.pop("uid"), row.pop("number") or 0,
                                    row.pop("notified"), row, row.pop("holders") or []))
    if versions:
        yield current, versions

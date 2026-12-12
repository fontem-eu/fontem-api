"""France: INPI's business register, for the companies the graph holds.

Not loaded whole, as Latvia's is: 27 million records, most of them sole
traders with no tie to public money. Each company is looked up when the
graph first learns its SIREN, by a trigger (src/triggers, src/inpi_rne).
This module describes the dataset to the catalogue and queues what the graph
already held: the first load, and a full run after the mapping changes.

Usage:
    python -m src.etl.registers.fr             # queue every French company, then run
    python -m src.etl.registers.fr --again     # do every one of them once more
"""
from __future__ import annotations

import sys

from src.etl.data_description import DataDescription
from src.triggers import __main__ as triggers

#: The run's one-line outcome; src.etl._run_wrapper copies it into etl_run.
LAST_SUMMARY: str | None = None

DESCRIPTION = DataDescription(
    producer="register_fr",  # a literal: the registry reads it without importing
    label="French business register (INPI): who runs companies, and their partners",
    theme="corporate",
    summary=("Who runs the French companies that take part in public life: their directors, "
             "presidents and managers, the partners of civil companies and partnerships, and "
             "companies that are the sole shareholder of another."),
    entities=("Company", "Person"),
    coverage=(
        "Only companies the graph already holds from another source (public contracts, LEI, "
        "stock-market filings, lobbying, EU funds): about 290,000, and from each one step "
        "out to the people and companies that run it. People in office in INPI's stock of "
        "March 2026. It names partners with unlimited liability and a sole shareholder that "
        "is a company; it does not name the shareholders of an ordinary SA, SAS or SARL, "
        "nor beneficial owners. Companies that object to republication (about 2%) are left "
        "out. Also the company's activity code, share capital, start and strike-off dates."
    ),
    upstream="INPI, Registre national des entreprises (RNE): formalités, FTP stock",
    update_freq="as companies enter the graph; whole when INPI publishes a new stock",
    answers=(
        "Who is the president of a French company, and who sits on its board?",
        "Which other companies does the same person run?",
        "Which company is the sole shareholder of a French subsidiary?",
        "Who are the partners of a French civil company (SCI, société civile)?",
        "Is a French supplier still on the business register, or was it struck off?",
    ),
    use=("When a company with a French register number enters the graph, the platform looks "
         "it up in INPI's register and adds who runs it, so a public contract or a lobbying "
         "entry can be followed to the people behind the company."),
    references=(
        {
            "name": "Registre national des entreprises (RNE)",
            "publisher": "Institut national de la propriété industrielle (INPI)",
            "maintainer": "INPI",
            "url": "https://data.inpi.fr/",
            "licence": "INPI RNE licence (reuse allowed; no prospecting with personal data)",
            "licence_url": ("https://data.inpi.fr/content/editorial/"
                            "licences_reutilisation_donnees_inpi"),
        },
    ),
)


def main(argv: list[str] | None = None) -> int:
    global LAST_SUMMARY  # pylint: disable=global-statement
    argv = list(sys.argv[1:] if argv is None else argv)
    step = "--again" if "--again" in argv else "--seed"
    rest = [a for a in argv if a != "--again"]
    code = triggers.main([step, "inpi-rne", *rest])
    LAST_SUMMARY = triggers.LAST_SUMMARY
    return code


if __name__ == "__main__":
    sys.exit(main())

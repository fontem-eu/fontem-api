"""France's business register (INPI's RNE) for the companies the graph holds.

The register has 27 million records, 60% of them sole traders. Only the
companies already in the graph are looked up, as they arrive
(src/triggers), and from each one step out: to the people and companies
that run it or are partners in it.

    stock.py    INPI's stock file: which part holds a SIREN, and reading it
    record.py   one raw record -> what we keep of it
    graph.py    what we keep -> events, against what was said before
    trigger.py  the trigger: which companies, and the run

Rules from INPI's documentation (API formalités, v3.0) and the owner's:
- a record marked ``diffusionINSEE = "N"`` may not be republished at all: it
  is not read past the mark, nor named as another company's officer by us;
- the month of birth only tells two people of one name apart. It is neither
  stored nor sent (record.Person).
Design: gitops docs/roadmap/inpi-register-ingest.md.
"""

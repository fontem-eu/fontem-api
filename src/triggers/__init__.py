"""Something to do, once, for each entity that comes to matter.

A loader that enriches what the graph already holds used to have two bad
choices: read its whole source again whenever the graph grew, or miss what
arrived since. A **trigger** does its work for one entity at a time instead,
the first time that entity qualifies:

    which events to watch    ``events`` (UpsertCompany, UpsertPerson, ...)
    whether one qualifies    ``subject(payload)`` -> its key and what is
                             needed to act, or None
    what to do               ``run(tasks)`` -> the events to send, and how
                             each task ended

The key is what makes it "once": a company re-stated by 10,000 TED notices
is one row in the queue (``events.trigger_task``) and one look-up. It is also
why a trigger fires on *qualifying*, not on the node's creation. A company
often enters the graph by name and gets its register number weeks later;
"on create" would have passed it by.

**One queue, three ways in.** New entities are queued by the watcher, which
reads the event log from where it stopped. ``--seed`` queues what the graph
already holds. ``--again`` queues everything once more, and so does a new
``version()`` (a newer source file, a changed mapping) on its own. First
load, daily trickle and full re-run are the same code.

**A trigger does not set itself off.** Events from the producers a trigger
lists in ``ignores`` -- its own, at least -- queue nothing. INPI's register
names a company's officers, some of them companies, which enter the graph
too; without this it would walk from company to company through all of it.
Such a company still qualifies the day another source names it.

Run by the ``etl-triggers`` CronJob (deployment-etl), every few minutes:

    python -m src.triggers                      # watch, then run what waits
    python -m src.triggers --seed inpi-rne      # queue what the graph holds
    python -m src.triggers --again inpi-rne     # run everything once more

To add one: subclass ``model.Trigger`` and list it in ``registry.py``.
"""

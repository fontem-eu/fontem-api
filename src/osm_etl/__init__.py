"""OpenStreetMap places and administrative areas in the stats store.

Loads OSM points of interest (cafés, schools, factories, stations, ...)
and administrative boundaries from a Geofabrik extract into the ``osm``
schema of the stats database, next to the NUTS polygons, and tags every
place with the NUTS-3 region it lies in. That is what lets OSM answer
questions on its own ("how many cafés are there in Paris?") and lets it
be set against everything else Dargle keys by NUTS region.

    catalogue.py  which OSM tags make a place, and the kinds it gets
    download.py   fetch the extract and check it against Geofabrik's md5
    extract.py    two pyosmium passes: select, then build geometries
    store.py      schema, bulk load into fresh tables, NUTS tagging, swap

The CronJob entry point is ``src.etl.load_osm_places``.

OSM data is (c) OpenStreetMap contributors, available under the Open
Database License (ODbL 1.0). Wherever it is shown, credit
"(c) OpenStreetMap contributors"; a database derived from it and shared
publicly has to be shared under the ODbL too.
"""

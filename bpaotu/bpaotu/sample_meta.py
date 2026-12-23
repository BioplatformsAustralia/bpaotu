"""
Some samples have metagenome data stored in CKAN. We can't practically detect
this at query time (for performance reasons and due to the use of "SELECT …
LIMIT … OFFSET …") so we need something in the database that flags the presence
of metagenome data. That needs to be updated when new metagenome data is added
to CKAN by calling update_from_ckan()
"""

import logging
import hashlib

import requests
from ckanapi.errors import CKANAPIError, ServerIncompatibleError
from sqlalchemy import (update, select, insert)
from sqlalchemy.exc import SQLAlchemyError
from django.core.cache import caches

from .otu import SampleMeta, SampleContext, make_engine
from .site_images import make_ckan_remote
from .metagenome import (CKANsearchInconsistency, get_package_sample_id,
                         ckan_query_chunked, solr_query_mg_candidates)

logger = logging.getLogger("bpaotu")

def get_hash(conn):
    m = hashlib.md5()
    for row in conn.execute(
        select([SampleMeta.sample_id]).where(
            SampleMeta.has_metagenome == True).order_by("sample_id")):
        m.update(row[0].encode('utf-8'))
    return m.digest()

def update_from_ckan():
    """
    Set the has_metagenome flags from CKAN. Returns False if CKAN or the
    database failed: the error is logged and the existing flags are kept.
    """
    # This makes its own engine, so it has to dispose of it: otherwise the
    # engine's pooled connection stays open, idle, until the engine is garbage
    # collected, and the worker gains another one every periodic run.
    engine = make_engine()
    try:
        return _update_from_ckan(engine)
    finally:
        engine.dispose()

def _update_from_ckan(engine):
    logger.info("Searching CKAN for metagenome data")
    remote = make_ckan_remote()

    # Fetch all the sample ids before touching the database, so that a failed
    # or incomplete CKAN search leaves the existing flags as they are
    try:
        sample_ids = {
            get_package_sample_id(package)
            for chunk in ckan_query_chunked(remote, solr_query_mg_candidates)
            for package in chunk['results']}
    except (requests.exceptions.RequestException,
            CKANAPIError,
            ServerIncompatibleError,
            CKANsearchInconsistency):
        logger.exception("CKAN search failed, keeping the existing metagenome flags")
        return False

    logger.info("Found %d samples on CKAN with metagenome data", len(sample_ids))

    # Replace the flags in one transaction, so that searches never see them
    # half updated and a database error rolls back to the existing flags
    try:
        with engine.begin() as conn:
            h1 = get_hash(conn)
            _replace_metagenome_flags(conn, sample_ids)
            h2 = get_hash(conn)
    except SQLAlchemyError:
        logger.exception("Updating the metagenome flags failed, keeping the existing ones")
        return False

    if h2 != h1:
        caches['search_results'].clear()
    return True

def _replace_metagenome_flags(conn, sample_ids):
    conn.execute(
        update(SampleMeta)
        .where(SampleMeta.has_metagenome.is_(True))
        .values(has_metagenome=False))

    if not sample_ids:
        return

    updated = conn.execute(
        update(SampleMeta)
        .where(SampleMeta.sample_id.in_(sample_ids))
        .values(has_metagenome=True)
        .returning(SampleMeta.sample_id))
    remaining = sample_ids - {row[0] for row in updated}

    if remaining:
        # There's no guarantee that sample ids in CKAN match those in
        # SampleContext, so only insert SampleMeta rows for sample ids we know
        # about.
        conn.execute(
            insert(SampleMeta).from_select(
                ['sample_id', 'has_metagenome'],
                select([SampleContext.id, True]).where(
                    SampleContext.id.in_(remaining))))

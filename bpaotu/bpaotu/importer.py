import csv
import datetime
import gzip
import logging
import os
import re
import tempfile
import traceback
import uuid
import time
from collections import OrderedDict, defaultdict
from glob import glob
from hashlib import md5
from itertools import zip_longest
from ._version import __version__

from django.conf import settings
from django.core.mail import send_mail

import sqlalchemy
from bpaingest.metadata import DownloadMetadata
from bpaingest.projects.amdb.sqlite_contextual import \
    AustralianMicrobiomeSampleContextualSQLite
from bpaingest.projects.amdb.ingest import AccessAMDContextualMetadata
from sqlalchemy import (MetaData, ARRAY, Table, Column, ForeignKey, Integer,
                        String, select, func, insert, and_)
from sqlalchemy.orm import sessionmaker
from sqlalchemy.schema import CreateSchema, DropSchema
from sqlalchemy.sql.expression import text

from sqlalchemy_utils import refresh_materialized_view

from Bio import SeqIO

from .mail import send_email
from .otu import (OTU, SCHEMA, Base, Environment, ExcludedSamples,
                  ImportedFile, ImportMetadata, OntologyErrors, OTUAmplicon, MAG,
                  taxonomy_keys, taxonomy_key_id_names, rank_labels_lookup,
                  TaxonomySource, taxonomy_ontology_classes, format_taxonomy_name,
                  SampleAustralianSoilClassification,
                  SampleColor, SampleContext, SampleEcologicalZone,
                  SampleHorizonClassification,
                  SampleLandUse, SampleOTU, OTUSampleOTU,
                  SampleProfilePosition,
                  SampleStorageMethod, SampleTillage, SampleType,
                  SampleVegetationType,
                  SampleIntegrityWarnings, SampleVolumeNotes, SampleBioticRelationship,
                  SampleEnvironmentMedium,
                  SampleHostAssociatedMicrobiomeZone, SampleHostType,
                  Taxonomy, taxonomy_otu, taxonomy_otu_export, create_partitions,
                  make_engine)
from .sample_meta import update_from_ckan

logger = logging.getLogger("bpaotu-importer")


class DataImportError(Exception):
    pass


# Tables that receive bulk data during the ingest. With unlogged_load, these
# are made UNLOGGED straight after prep() creates them (they are empty, so
# this is instant) and set back to LOGGED once loading has finished, so the
# bulk load writes no WAL. The partitions of taxonomy_otu_export are handled
# separately, because PostgreSQL can't change the persistence of a
# partitioned parent.
#
# A logged table may not reference an unlogged one, so every table with a
# foreign key to a table in this set must also be in it.
# _unlogged_load_tables() checks this against the models. Tables outside the
# set (sample_context, the ontology tables, ...) stay logged; an unlogged
# table referencing a logged one is allowed.
UNLOGGED_LOAD_TABLES = frozenset(['otu', 'sequence', 'taxonomy', 'taxonomy_otu', 'sample_otu'])


def _unlogged_load_tables():
    """
    Return the UNLOGGED_LOAD_TABLES as SQLAlchemy Tables in foreign key
    dependency order: every table comes after the tables it references. Set
    tables LOGGED in this order, and UNLOGGED in the reverse order.
    """
    tables = [t for t in Base.metadata.sorted_tables
              if t.schema == SCHEMA and t.name in UNLOGGED_LOAD_TABLES]
    missing = UNLOGGED_LOAD_TABLES - set(t.name for t in tables)
    if missing:
        raise DataImportError(
            f"UNLOGGED_LOAD_TABLES names unknown tables: {', '.join(sorted(missing))}")
    for table in Base.metadata.sorted_tables:
        if table.name in UNLOGGED_LOAD_TABLES:
            continue
        referenced = set(fk.column.table.name for fk in table.foreign_keys) & UNLOGGED_LOAD_TABLES
        if referenced:
            raise DataImportError(
                f"Logged table {table.name} references {', '.join(sorted(referenced))}, "
                "so it must be added to UNLOGGED_LOAD_TABLES")
    for table in tables:
        if table.dialect_options['postgresql'].get('partition_by'):
            raise DataImportError(
                f"{table.name} is partitioned and can't be in UNLOGGED_LOAD_TABLES")
    return tables


def abundance_insert_batch_size():
    """Return the configured maximum number of staged rows per insert."""
    value = os.environ.get("BPAOTU_ABUNDANCE_INSERT_BATCH_SIZE", "500000")
    try:
        batch_size = int(value)
    except ValueError as exc:
        raise DataImportError(
            "BPAOTU_ABUNDANCE_INSERT_BATCH_SIZE must be a positive integer"
        ) from exc
    if batch_size < 1:
        raise DataImportError(
            "BPAOTU_ABUNDANCE_INSERT_BATCH_SIZE must be a positive integer"
        )
    return batch_size


def try_int(s):
    try:
        return int(s)
    except ValueError:
        return None


def grouper(iterable, n, fillvalue=None):
    "Collect data into fixed-length chunks or blocks"
    # grouper('ABCDEFG', 3, 'x') --> ABC DEF Gxx"
    args = [iter(iterable)] * n
    return zip_longest(*args, fillvalue=fillvalue)


def otu_hash(code, amplicon_id):
    return md5('{},{}'.format(code, amplicon_id).encode('ascii')).digest()


from contextlib import contextmanager
@contextmanager
def tmp_csv_file():
    with tempfile.NamedTemporaryFile(mode='w+',
                                     dir=settings.BPAOTU_TMP_DIR,
                                     prefix='bpaotu-') as temp_fd:
        fname = temp_fd.name
        os.chmod(fname, 0o644)
        w = csv.writer(temp_fd)
        yield w, temp_fd
        temp_fd.close() # delete now, rather than waiting for garbage collection

def is_metaxa_otu(code):
    return code.startswith('mxa_')


class FastaRowsIterator:
    hash_re = re.compile(r'^[a-fA-F0-9]{32}$') # md5
    code_re = re.compile(r'^[GATCN]+$')

    def __init__(self, fasta_files):
        self.fasta_files = tuple(fasta_files)

    def __iter__(self):
        for amplicon_code, fname in self.fasta_files:
            logger.info('reading fasta file: {}'.format(fname))

            # TODO duplicates
            # Since we can have multiple taxonomies, the same organism can
            # be repeated. Just add the first occurrence to otu.otu.
            # otu,otu.id will not be contiguous, but that's OK.

            with gzip.open(fname, 'rt') as fd:
                for record in SeqIO.parse(fd, "fasta"):
                    otu_hash = record.id.strip()
                    sequence = str(record.seq).upper()

                    if not self.hash_re.match(otu_hash):
                        raise DataImportError("Invalid OTU hash {}".format(otu_hash))

                    if not self.code_re.match(sequence):
                        raise DataImportError("Invalid OTU sequence {}".format(sequence))

                    yield {
                        'otu_hash': otu_hash,
                        'sequence': sequence,
                        'amplicon_code': amplicon_code,
                    }


class TaxonomyRowsIterator:
    hierarchy_type_by_source = {}
    taxonomy_file_info = {}
    otu_header = '#otu id'
    amplicon_header = 'amplicon'
    traits_header = 'traits'
    hash_re = re.compile(r'^[a-fA-F0-9]{32}$') # md5

    def __init__(self, taxonomy_files):
        self.taxonomy_files = tuple(taxonomy_files)

    def __iter__(self):
        self.hierarchy_type_by_source = {}
        self.taxonomy_file_info = {}
        amplicons_by_code = {}
        for amplicon_code, fname in self.taxonomy_files:
            logger.info('reading taxonomy file: {}'.format(fname))
            taxonomy_db, taxonomy_method = fname.split('.')[-4:-2]
            taxonomy_source = format_taxonomy_name(taxonomy_db, taxonomy_method)
            with gzip.open(fname, 'rt') as fd:
                reader = csv.reader(fd, dialect='excel-tab')
                header = [name.lower() for name in next(reader)]
                try:
                    amplicon_header_index = header.index(self.amplicon_header)
                except ValueError:
                    raise DataImportError("No amplicon column header in {}".format(fname))
                traits_header_index = header.index(self.traits_header) if self.traits_header in header else -1
                if header[0] != self.otu_header:
                    print("First column must be OTU in {}".format(fname))
                    # raise DataImportError("First column must be OTU in {}".format(fname))
                # Assume all the taxonomy fields are before the amplicon field
                taxo_header_lower = header[1:amplicon_header_index]
                h = set(taxo_header_lower)
                for hierarchy_type, headings in enumerate(rank_labels_lookup):
                    selected_header = [label.lower() for label in headings]
                    if h.issuperset(set(selected_header)):
                        break
                else:
                    raise DataImportError("Unrecognisable header in {}".format(fname))
                if self.hierarchy_type_by_source.get(taxonomy_source) not in (None, hierarchy_type):
                    raise DataImportError("Header for {} must be \"{}\" in {}".format(
                        taxonomy_source, self.hierarchy_type_by_source[taxonomy_source], fname))
                self.hierarchy_type_by_source[taxonomy_source] = hierarchy_type

                # Need to map column header names to corresponding rank
                # names. selected_header can be shorter than taxonomy_keys,
                # in which case some ranks are not used for the corresponding
                # taxonomy_source
                taxo_header_map = dict(zip(selected_header, taxonomy_keys[1:]))
                ranks_for_header = [taxo_header_map.get(k) for k in taxo_header_lower]

                amplicon = None
                for idx, row in enumerate(reader):
                    code = row[0]
                    if not self.hash_re.match(code) and not is_metaxa_otu(code):
                        raise DataImportError('Invalid OTU hash "{}" in {}'.format(code, fname))
                    traits = (row[traits_header_index].replace(";", ",").strip()
                                if traits_header_index > -1 else "")
                    if traits:
                        if re.search(r'["{}\\]', traits):
                            raise DataImportError('Invalid character in traits "{}" in {}'.format(traits, fname))
                        # Convert String value to PSQL Array Value Input format '{ val1 delim val2 delim ... }'
                        traits = "{"+",".join('"{}"'.format(i.strip()) for i in traits.split(','))+"}"
                    obj = dict((k, v) for (k, v) in
                                zip(ranks_for_header, row[1:amplicon_header_index])
                                if k is not None)
                    obj.update({
                        'taxonomy_source': taxonomy_source,
                        'amplicon': row[amplicon_header_index],
                        'amplicon_code': amplicon_code,
                        'traits': traits,
                        'otu': code,
                    })
                    if amplicon is None:
                        amplicon = obj['amplicon']
                        v = amplicons_by_code.get(amplicon_code)
                        if v not in (None, amplicon):
                            raise DataImportError(
                                'More than one amplicon in directory: {} vs {}'.format(amplicon, v))
                        amplicons_by_code[amplicon_code] = amplicon
                    elif amplicon != obj['amplicon']:
                        raise DataImportError(
                            'More than one amplicon in {}: {} vs {}'.format(
                                fname, amplicon, obj['amplicon']))
                    yield obj
            self.taxonomy_file_info[fname] = {
                'file_type': 'Taxonomy',
                'rows_imported': idx + 1,
                'rows_skipped': 0
            }

class DataImporter:
    # note: some files have species, some don't
    amd_ontologies = OrderedDict([
        ('am_environment', Environment),
        ('sample_type', SampleType),
        ('host_type', SampleHostType),
        ('host_associated_microbiome_zone', SampleHostAssociatedMicrobiomeZone),
        ('env_medium', SampleEnvironmentMedium),
        ('horizon', SampleHorizonClassification),
        ('env_broad_scale', SampleLandUse),
        ('env_local_scale', SampleLandUse),
        ('immediate_previous_land_use', SampleLandUse),
        ('general_env_feature', SampleEcologicalZone),
        ('vegetation_type', SampleVegetationType),
        ('profile_position', SampleProfilePosition),
        ('local_class', SampleAustralianSoilClassification),
        ('tillage', SampleTillage),
        ('color', SampleColor),
        ('sample_volume_notes', SampleVolumeNotes),
        ('sample_integrity_warnings', SampleIntegrityWarnings),
        ('biotic_relationship', SampleBioticRelationship),
        ('store_cond', SampleStorageMethod),
    ])

    def __init__(self, import_base, revision_date, has_sql_context=False, force_fetch=True, vacuum_analyze=False, manually_build_materialized_view=False, unlogged_load=False):
        # Prevent xlrd from using defusedxml
        # https://stackoverflow.com/a/65131301
        #
        # Otherwise when bpa-ingest calls xlrd.open_workbook() it throws this error:
        # AttributeError: 'ElementTree' object has no attribute 'getiterator'
        #
        # This only happens in development because jupyter is installed in dev-requirements and it includes defusedxml via nbconvert
        # It doesn't happen in production because jupyter is not installed in runtime-requirements and defusedxml is not a dependency of anything else in runtime-requirements
        if settings.DEBUG:
            import xlrd
            xlrd.xlsx.ensure_elementtree_imported(False, None)
            xlrd.xlsx.Element_has_iter = True
            logger.debug("xlrd monkeypatch applied to prevent defusedxml conflict")

        self._engine = make_engine()
        self._create_extensions() # does this need to be after sessionmaker?
        self._session = sessionmaker(bind=self._engine)()
        self._import_base = import_base
        self._methodology = 'v1'
        self._analysis_url = ''
        self._revision_date = revision_date
        self._has_sql_context = has_sql_context
        self._force_fetch = force_fetch
        self._vacuum_analyze = vacuum_analyze
        self._manually_build_materialized_view = manually_build_materialized_view
        self._unlogged_load = unlogged_load

    def prep(self):
        # These are used exclusively for reporting back to CSIRO on the state of the ingest
        self.sample_metadata_incomplete = set()
        self.sample_non_integer = set()
        self.sample_not_in_metadata = set()

        self.otu_invalid = set()

        if self._unlogged_load:
            # Check UNLOGGED_LOAD_TABLES before dropping anything, so a mistake
            # in it doesn't cost us the existing data
            _unlogged_load_tables()

        # We drop the whole schema and recreate it each time
        # This is much simpler than trying to do an update / diff on the new ingest vs the old one
        # and is not a problem because we are not trying to preserve any existing ingest data
        #
        # Note that things like metagenome requests and non-denoised data requests are stored in the public schema, so are not affected by this
        try:
            self._session.execute(DropSchema(SCHEMA, cascade=True))
        except sqlalchemy.exc.ProgrammingError:
            self._session.invalidate()

        self._session.execute(CreateSchema(SCHEMA))
        self._session.commit()

        # Partitioned tables cannot specify default tablespace in PostgreSQL.
        # We temporarily clear the session's default_tablespace during table creation.
        with self._engine.connect() as conn:
            conn.execute("SET default_tablespace = ''")
            try:
                Base.metadata.create_all(conn)
            finally:
                conn.execute("RESET default_tablespace")

        if self._unlogged_load:
            # Referencing tables first, so no logged table ever references an
            # unlogged one.
            logger.info("Setting bulk-loaded tables UNLOGGED for the ingest")
            self._set_persistence(reversed(_unlogged_load_tables()), logged=False)

        self.ontology_init()

    def _set_persistence(self, tables, logged):
        """
        ALTER each table to LOGGED or UNLOGGED. tables may be SQLAlchemy Tables
        or already-quoted table names. Each table is altered in its own
        transaction, because SET LOGGED rewrites the table and the old copy is
        only freed on commit: one transaction per table keeps the extra disk
        needed to the size of the largest table, not the whole schema.
        """
        persistence = "LOGGED" if logged else "UNLOGGED"
        preparer = self._engine.dialect.identifier_preparer
        for table in tables:
            name = table if isinstance(table, str) else preparer.format_table(table)
            start_time = time.time()
            with self._engine.begin() as conn:
                conn.execute(text(f"ALTER TABLE {name} SET {persistence}"))
                size = conn.execute(text(
                    f"SELECT pg_total_relation_size(CAST(:name AS regclass))"), name=name).scalar()
            logger.info(
                f"Set {name} {persistence} ({self._format_bytes(size)}) "
                f"in {time.time() - start_time:.1f} seconds")

    def _unlogged_relations(self):
        """Return the names of all UNLOGGED relations in the otu schema."""
        with self._engine.connect() as conn:
            return [row[0] for row in conn.execute(text(
                "SELECT c.oid::regclass::text FROM pg_class c "
                "JOIN pg_namespace n ON n.oid = c.relnamespace "
                "WHERE n.nspname = :schema AND c.relpersistence = 'u' "
                "ORDER BY 1"), schema=SCHEMA)]

    def set_tables_logged(self):
        """
        Undo unlogged_load: set the bulk-loaded tables back to LOGGED so they are
        crash safe, backed up and replicated. Runs only after a successful load;
        after a failure the data is incomplete and the next ingest's prep()
        drops the schema anyway.
        """
        # ALTER TABLE ... SET LOGGED needs an ACCESS EXCLUSIVE lock, so it
        # would wait forever on any lock still held by an open transaction
        # in our own session (e.g. an uncommitted refresh of the view).
        self._session.commit()

        # Referenced tables first, so no logged table ever references an
        # unlogged one.
        self._set_persistence(_unlogged_load_tables(), logged=True)

        with self._engine.connect() as conn:
            partitions = [row[0] for row in conn.execute(text(
                "SELECT c.oid::regclass::text FROM pg_inherits i "
                "JOIN pg_class c ON c.oid = i.inhrelid "
                "WHERE i.inhparent = CAST(:parent AS regclass) AND c.relpersistence = 'u' "
                "ORDER BY 1"), parent=f"{SCHEMA}.{taxonomy_otu_export.name}")]
        self._set_persistence(partitions, logged=True)

        # Anything still unlogged would be emptied by a crash and left out of
        # backups, so fail loudly rather than finish with it.
        remaining = self._unlogged_relations()
        if remaining:
            raise DataImportError(
                f"Relations still UNLOGGED after the ingest: {', '.join(remaining)}")

    def _current_wal_lsn(self):
        """
        Return the server's current WAL position, or None if it can't be read
        (e.g. on a standby). WAL is shared by every database on the instance,
        so differences between two positions include any other activity on the
        server, not just this ingest.
        """
        try:
            with self._engine.connect() as conn:
                return conn.execute(text("SELECT pg_current_wal_lsn()::text")).scalar()
        except Exception:
            logger.warning("Could not read the current WAL position", exc_info=True)
            return None

    def _wal_bytes_since(self, start_lsn):
        """Return the number of WAL bytes written since start_lsn, or None."""
        if start_lsn is None:
            return None
        try:
            with self._engine.connect() as conn:
                return int(conn.execute(
                    text("SELECT pg_wal_lsn_diff(pg_current_wal_lsn(), CAST(:start AS pg_lsn))"),
                    start=start_lsn).scalar())
        except Exception:
            logger.warning("Could not measure WAL written", exc_info=True)
            return None

    @staticmethod
    def _format_bytes(num_bytes):
        if num_bytes is None:
            return "unknown"
        size = float(num_bytes)
        for unit in ("B", "KB", "MB", "GB"):
            if abs(size) < 1024:
                return f"{size:.1f} {unit}"
            size /= 1024
        return f"{size:.1f} TB"

    def _run_phase(self, phase_func, phase_name, phase_desc, phase_timings):
        start_time = time.time()
        # Record WAL written by each phase, to show which phases fill the WAL
        # archive. Measured in a finally block so a failed phase (e.g. a refresh
        # that runs out of disk) still reports how much it wrote.
        start_lsn = self._current_wal_lsn()
        logger.info(f"{phase_desc}...")
        completed = False
        try:
            phase_func()
            completed = True
        finally:
            elapsed = time.time() - start_time
            wal_bytes = self._wal_bytes_since(start_lsn)
            if completed:
                phase_timings.append({"name": phase_name, "time": elapsed, "wal_bytes": wal_bytes})
                logger.info(
                    f"Completed phase: {phase_name} in {elapsed:.1f} seconds, "
                    f"WAL written: {self._format_bytes(wal_bytes)}")
            else:
                logger.info(
                    f"Failed phase: {phase_name} after {elapsed:.1f} seconds, "
                    f"WAL written: {self._format_bytes(wal_bytes)}")

    def run(self):
        start_time, phase_timings = self._start_ingest()

        try:
            # Run each phase of the ingest, recording timings for reporting at the end
            self._run_phase(self.load_mags_bintable, "MAGS bintables", "Loading MAGS bintables", phase_timings)
            self._run_phase(self.load_contextual_metadata, "Contextual metadata", "Loading contextual metadata", phase_timings)
            self._run_phase(self.load_taxonomies, "Taxonomies", "Loading taxonomies", phase_timings)
            self._run_phase(self.load_otu_abundance, "OTU abundance tables", "Loading OTU abundance tables", phase_timings)
            self._run_phase(self.load_taxonomy_otu, "taxonomy_otu_export", "Building taxonomy_otu_export", phase_timings)

            if self._manually_build_materialized_view:
                self._run_phase(self.build_materialized_view, "build_materialized_view", "Building OTUSampleOTU", phase_timings)
            else:
                self._run_phase(self.refresh_otu_sample_otu, "refresh_materialized_view", "Refreshing OTUSampleOTU", phase_timings)

            if self._unlogged_load:
                self._run_phase(self.set_tables_logged, "Set tables logged", "Setting bulk-loaded tables LOGGED", phase_timings)

            self._run_phase(self.complete, "Finalising", "Finalising import", phase_timings)
            self._run_phase(self.update_from_ckan, "CKAN update", "Updating from CKAN", phase_timings)

            # End total timer
            total_time = self._end_ingest(start_time, phase_timings)

            # Send success notification
            formatted_timings = self._format_phase_timings(phase_timings)
            self._send_notification(success=True, total_time=total_time, phase_timings=formatted_timings)
        
        except Exception as e:
            # Log error 
            logger.error(f"Data ingest failed: {e}", exc_info=True)

            # Send failure notification
            error_details = f"{type(e).__name__}: {str(e)}\n\n{traceback.format_exc()}"
            self._send_notification(success=False, error_message=error_details)

            raise

    def ontology_init(self):
        # set blank as an option for all ontologies, bar Environment
        all_cls = set(
            c for c
            in list(self.amd_ontologies.values())
            if c is not Environment)
        # Unused taxonomy ranks can also be blank
        min_required = min(len(labels) for labels in rank_labels_lookup)
        all_cls |= set(taxonomy_ontology_classes[min_required:])
        for db_class in all_cls:
            instance = db_class(id=0, value='')
            self._session.add(instance)
        self._session.commit()

    def complete(self):
        logger.info("Writing import metadata and closing session...")

        def write_missing(attr):
            instance = ExcludedSamples(
                reason=attr,
                samples=list(getattr(self, attr)))
            self._session.add(instance)
            self._session.commit()

        write_missing("sample_metadata_incomplete")
        write_missing("sample_non_integer")
        write_missing("sample_not_in_metadata")

        logger.info(f"Number of samples with incomplete metadata: {len(self.sample_metadata_incomplete)}")
        logger.info(f"Number of samples with non-integer IDs: {len(self.sample_non_integer)}")
        logger.info(f"Number of samples not in metadata: {len(self.sample_not_in_metadata)}")

        self._write_metadata()
        self._session.close()

        if self._vacuum_analyze:
            self._analyze()

    def _write_metadata(self):
        self._session.add(ImportMetadata(
            methodology=self._methodology,
            analysis_url=self._analysis_url,
            revision_date=datetime.datetime.strptime(self._revision_date, "%Y-%m-%d").date(),
            imported_at=datetime.date.today(),
            uuid=str(uuid.uuid4()),
            sampleotu_count=self._session.query(SampleOTU).count(),
            samplecontext_count=self._session.query(SampleContext).count(),
            otu_count=self._session.query(OTU).count()))
        self._session.commit()

    def _create_extensions(self):
        extensions = ('citext', 'btree_gin')
        for extension in extensions:
            try:
                logger.info("creating extension: {}".format(extension))
                self._engine.execute('CREATE EXTENSION IF NOT EXISTS {};'.format(extension))
            except sqlalchemy.exc.ProgrammingError as e:
                if 'already exists' not in str(e):
                    logger.critical("couldn't create extension: {} ({})".format(extension, e))

    def _analyze(self):
        logger.info("Completing ingest: vacuum analyze")
        earlier_isolation_level = self._session.connection().connection.isolation_level
        self._session.connection().connection.set_isolation_level(0)
        self._session.execute("VACUUM (VERBOSE, ANALYZE);")
        self._session.connection().connection.set_isolation_level(earlier_isolation_level)
        logger.info("Completed ingest: vacuum analyze")

    def _build_ontology(self, db_class, vals):
        logger.debug(f" build ontology: {db_class}")
        for val in sorted(vals):
            # this option is defined at import init
            if val == '':
                continue
            instance = db_class(value=val)
            self._session.add(instance)
        self._session.commit()
        logger.debug(f" build ontology: (committed)")

        return dict((t.value, t.id) for t in self._session.query(db_class).all())

    def _load_ontology(self, ontology_defn, row_iter):
        # import the ontologies, and build a mapping from
        # permitted values into IDs in those ontologies
        by_class = defaultdict(list)
        for field, db_class in ontology_defn.items():
            by_class[db_class].append(field)

        vals = defaultdict(set)
        for row in row_iter:
            for db_class, fields in by_class.items():
                for field in fields:
                    if field in row:
                        vals[db_class].add(row[field])

        # blow up if any of the ontologies hasn't worked
        for db_class, val_set in vals.items():
            if len(val_set) == 0:
                raise DataImportError("empty ontology: {}".format(db_class))

        mappings = {}
        for db_class, fields in by_class.items():
            map_dict = self._build_ontology(db_class, vals[db_class])
            for field in fields:
                mappings[field] = map_dict

        return mappings

    def amplicon_files(self, pattern):
        for fname in glob(self._import_base + '/*/' + pattern):
            amplicon = fname.split('/')[-2]
            yield amplicon, fname

    def fasta_files(self, pattern):
        for fname in glob(self._import_base + '/*/' + pattern):
            amplicon = fname.split('/')[-2]
            yield amplicon, fname

    def make_file_log(self, filename, **attrs):
        attrs['file_size'] = os.stat(filename).st_size
        attrs['filename'] = os.path.basename(filename)
        instance = ImportedFile(
            **attrs)
        self._session.add(instance)
        self._session.commit()

    def load_from_csv(self, sql_copy_stmt, fd, conn=None):
        try:
            fd.flush()
            fd.seek(0)
            raw_conn = conn.connection if conn else self._engine.raw_connection()
            cur = raw_conn.cursor()
            cur.copy_expert(sql_copy_stmt, fd)
        except:
            logger.error("Problem loading data from {} with \"{}\".".format(
                fd.name, sql_copy_stmt),
                exc_info=True)
        finally:
            raw_conn.commit()
            cur.close()

    def load_taxonomies(self):
        # Use a database staging table for (otu_hash, amplicon_code) -> otu_id mapping.
        # This avoids keeping the lookup in Python memory.
        taxonomy_fields = ( # field names must match field names in tmp_taxonomy_load below
            ['id', 'amplicon_id', 'otu_hash', 'amplicon_code', 'traits'] +
            taxonomy_key_id_names)
        ontologies = OrderedDict(
            tuple(zip(taxonomy_keys, taxonomy_ontology_classes)) +
            (('amplicon', OTUAmplicon),))

        fasta_rows_iter = FastaRowsIterator(
            self.fasta_files('*_seqs_listSET.fasta.gz'))

        logger.info("loading sequences - importing fasta file")

        with tmp_csv_file() as (w_otu, otu_fd), tmp_csv_file() as (w_seq, seq_fd), tmp_csv_file() as (w_lookup, lookup_fd):
            logger.info("Writing OTU hashes to temporary CSV file {}".format(otu_fd.name))
            logger.info("Writing OTU sequences to temporary CSV file {}".format(seq_fd.name))
            logger.info("Writing OTU lookup to temporary CSV file {}".format(lookup_fd.name))

            # the id for each otu needs to match the id for the sequence
            # paranoia dictates we do this manually rather than rely on db id sequence values to be in sync
            for (_id, row) in enumerate(fasta_rows_iter, 1):
                w_otu.writerow([_id, row['otu_hash']])
                w_seq.writerow([_id, row['sequence']])
                w_lookup.writerow([_id, row['otu_hash'], row['amplicon_code']])

            logger.info(f"Loading OTU hash data from {otu_fd.name}")
            self.load_from_csv("COPY otu.otu (id, code) FROM STDIN CSV", otu_fd)

            logger.info(f"Loading OTU sequences from {seq_fd.name}")
            self.load_from_csv("COPY sequence (id, seq) FROM STDIN CSV", seq_fd)

            logger.info(f"Loading OTU lookup from {lookup_fd.name}")
            # otu_hash_lookup is a regular table in the otu schema rather than
            # a TEMPORARY table because it is used across many pooled
            # connections: here, in load_taxonomies, and per abundance file in
            # load_otu_abundance, until it is dropped at the end of that
            # phase. A temporary table is only visible to the connection that
            # created it, and pool_recycle can close that connection mid-ingest.
            # Keeping it in the otu schema also means prep() removes any copy
            # left behind by a failed ingest.
            #
            # It is UNLOGGED because it is rebuilt on every ingest and never
            # outlives one, so it does not need crash safety. This keeps it
            # (and its index) out of WAL and the WAL archive.
            with self._engine.begin() as conn:
                conn.execute(text(
                    f"CREATE UNLOGGED TABLE {SCHEMA}.otu_hash_lookup ("
                    "id integer NOT NULL PRIMARY KEY, "
                    "code text NOT NULL, "
                    "amplicon_code text NOT NULL)"
                ))
                conn.execute(text(
                    f"CREATE INDEX ON {SCHEMA}.otu_hash_lookup (code, amplicon_code)"
                ))
                self.load_from_csv(
                    f"COPY {SCHEMA}.otu_hash_lookup (id, code, amplicon_code) FROM STDIN CSV",
                    lookup_fd, conn)

        # The lookup table is bulk-loaded; collect statistics before the
        # abundance INSERT ... SELECT statements are planned.
        with self._engine.begin() as conn:
            conn.execute(text(f"ANALYZE {SCHEMA}.otu_hash_lookup"))

        logger.info(f"Dumped OTU lookup to {lookup_fd.name}")

        # metaxa do not have sequences, just a SHA1 string that starts with mxa_
        # these need to be in the OTU table, but won't a corresponding record in the Sequence table
        # so there is no fasta file because there are no corresponding sequences
        # as a result, the mxa_ otu codes will not be loaded above and we need to do it manually
        # TODO: we should do it here in bulk,
        # but will try adding them manually as they are encountered (which was the original approach)

        # regardless we need to set the serial sequence value so that pg does not start id values from 1
        # this is because the bulk load (FROM STDIN CSV) bypasses pg's sequence generator for id

        with self._engine.begin() as conn:
            conn.execute(text(
                "SELECT setval(pg_get_serial_sequence('otu.otu', 'id'), "
                "(SELECT COALESCE(MAX(id), 1) FROM otu.otu))"
            ))


        taxonomy_rows_iter = TaxonomyRowsIterator(
            self.amplicon_files('*.*.*.taxonomy.gz'))


        logger.info("loading taxonomies - pass 1, defining ontologies")
        mappings = self._load_ontology(
            ontologies,
            taxonomy_rows_iter)
        taxonomy_source_id_by_name = mappings['taxonomy_source']
        for obj in self._session.query(TaxonomySource).all():
            logger.debug(f" TaxonomySource: {obj}")
            obj.hierarchy_type = taxonomy_rows_iter.hierarchy_type_by_source[obj.value]
        self._session.commit()
        logger.debug(f"loading taxonomies - pass 1, committed")

        with self._engine.begin() as conn:
            logger.debug(f"create partitions")
            logger.debug(f"- table:  {taxonomy_otu_export.name}")
            logger.debug(f"- values: {taxonomy_source_id_by_name.values()}")

            create_partitions(conn,
                taxonomy_otu_export.name,
                taxonomy_source_id_by_name.values(),
                unlogged=self._unlogged_load)

        # TODO need nicer taxonomy source names via some kind of lookup (maybe a yaml file)?
        logger.info("loading taxonomies - pass 2, defining OTUs")
        with tmp_csv_file() as (w_tax, tax_fd):
            logger.info("Writing taxonomies to temporary CSV file {}".format(tax_fd.name))
            for (_id, row) in enumerate(taxonomy_rows_iter, 1):
                otu_hash = row['otu']
                amplicon_code = row.get('amplicon_code', '')

                amplicon = row.get('amplicon', '')
                amplicon_id = mappings.get('amplicon').get(amplicon, "") # should not be NULL (will cause an error)

                taxonomy_row = [_id,
                                amplicon_id,
                                otu_hash,
                                amplicon_code,
                                row['traits']] + [
                    mappings.get(field).get(row.get(field, ''), "")
                    for field in taxonomy_keys]
                w_tax.writerow(taxonomy_row) # Column order must match taxonomy_fields


            # Build the OTU-Taxonomy many-to-many relationships by loading the
            # taxonomy file data into a temporary table, then deriving
            # Taxonomy() and OTU() from that.

            with self._engine.begin() as conn:
                # New session to contain temporary table lifetime
                tmp_metadata = MetaData()
                rank_columns = [
                    Column(rank_id, Integer, nullable=False)
                    for rank_id in taxonomy_key_id_names]
                temp_table = Table(
                    "tmp_taxonomy_load", tmp_metadata,
                    Column("id", Integer, nullable=False, primary_key=True),
                    Column("amplicon_id", Integer, nullable=False),
                    Column("otu_hash", String, nullable=False),
                    Column("amplicon_code", String, nullable=False),
                    Column('traits', ARRAY(String)),
                    *rank_columns,
                    prefixes=['TEMPORARY']
                )
                temp_table.create(conn)
                logger.info("Reading taxonomy data from {}".format(tax_fd.name))
                self.load_from_csv("COPY tmp_taxonomy_load (" +
                                ",".join(taxonomy_fields) +
                                ") FROM STDIN CSV", tax_fd, conn)
                # Temporary tables are never auto-analyzed; collect statistics
                # so the joins and GROUP BY below get sensible plans.
                conn.execute(text("ANALYZE tmp_taxonomy_load"))

                # OTU ids are not stored in the staging table (an UPDATE would
                # write a second copy of every row). Instead they are resolved
                # from otu_hash_lookup when connecting OTUs to taxonomies below.
                # Metaxa OTUs have no sequences, so they are not in
                # otu_hash_lookup; create them in otu.otu and keep their ids in
                # a small keyed temporary table. (otu.otu has no index on code,
                # so resolving them from there means scanning all of it.)
                lookup_match = (
                    f"EXISTS (SELECT 1 FROM {SCHEMA}.otu_hash_lookup AS l "
                    "WHERE l.code = t.otu_hash AND l.amplicon_code = t.amplicon_code)"
                )

                logger.info("Inserting missing metaxa OTUs")
                metaxa_table = Table(
                    "tmp_metaxa_otu", tmp_metadata,
                    Column("code", String, primary_key=True),
                    Column("id", Integer, nullable=False),
                    prefixes=['TEMPORARY']
                )
                metaxa_table.create(conn)
                conn.execute(text(
                    "WITH metaxa AS ("
                    f"INSERT INTO {SCHEMA}.otu (code) "
                    "SELECT DISTINCT t.otu_hash "
                    "FROM tmp_taxonomy_load AS t "
                    f"WHERE t.otu_hash LIKE 'mxa\\_%' AND NOT {lookup_match} "
                    "RETURNING id, code) "
                    "INSERT INTO tmp_metaxa_otu (code, id) SELECT code, id FROM metaxa"
                ))
                conn.execute(text("ANALYZE tmp_metaxa_otu"))

                logger.info("Checking OTU hashes in taxonomy staging table")
                null_count = conn.execute(text(
                    "SELECT COUNT(*) FROM tmp_taxonomy_load AS t "
                    f"WHERE t.otu_hash NOT LIKE 'mxa\\_%' AND NOT {lookup_match}"
                )).scalar()
                if null_count:
                    raise DataImportError(
                        f"Unknown OTU hashes in taxonomy data: {null_count} rows could not be resolved")

                # Build Taxonomy() from unique taxonomies + amplicon + traits in
                # tmp_taxonomy_load
                sel = select(
                    [func.min(temp_table.c.id), temp_table.c.amplicon_id, temp_table.c.traits] +
                    [getattr(temp_table.c, name) for name in taxonomy_key_id_names]
                ).group_by('amplicon_id', 'traits', *taxonomy_key_id_names)
                logger.info("Creating taxonomies")
                conn.execute(
                    insert(Taxonomy).from_select(
                        ['id', 'amplicon_id','traits'] + taxonomy_key_id_names,
                        sel)
                )
                # Resolve the OTU id of each staged row: sequenced OTUs from
                # otu_hash_lookup, metaxa OTUs from tmp_metaxa_otu.
                lookup_table = Table(
                    "otu_hash_lookup", tmp_metadata,
                    Column("id", Integer),
                    Column("code", String),
                    Column("amplicon_code", String),
                    schema=SCHEMA,
                )
                join_names = taxonomy_key_id_names + ['amplicon_id']
                # OFFSET 0 stops the planner merging this into the join with
                # Taxonomy below. That join matches on many correlated columns,
                # so its size is estimated as 1 row instead of millions; merged,
                # these lookups are planned on that estimate and can take hours.
                resolved = select(
                    [func.coalesce(lookup_table.c.id, metaxa_table.c.id).label('otu_id'),
                     temp_table.c.traits] +
                    [getattr(temp_table.c, name) for name in join_names]
                ).select_from(
                    temp_table
                    .outerjoin(lookup_table, and_(
                        lookup_table.c.code == temp_table.c.otu_hash,
                        lookup_table.c.amplicon_code == temp_table.c.amplicon_code))
                    .outerjoin(metaxa_table, metaxa_table.c.code == temp_table.c.otu_hash)
                ).offset(0).alias('resolved')

                # Build the association table that links Taxonomy() to OTU()
                join_clauses = [getattr(resolved.c, name) == getattr(Taxonomy.__table__.c, name)
                                for name in join_names]
                traits_clause = ((Taxonomy.__table__.c.traits == resolved.c.traits) |
                                 ((Taxonomy.__table__.c.traits == None) &
                                  (resolved.c.traits == None)))
                logger.info("Connecting OTUs to taxonomies")
                conn.execute(
                    insert(taxonomy_otu).from_select(
                        ['taxonomy_id', 'otu_id'],
                        select([Taxonomy.id, resolved.c.otu_id]).select_from(
                            resolved.join(Taxonomy, and_(traits_clause, *join_clauses)))
                    ))

                # The connection is returned to the pool, so drop the
                # session-local staging tables rather than leaving them (and their
                # disk usage) attached to an idle pooled connection.
                conn.execute(text(
                    "DROP TABLE IF EXISTS pg_temp.tmp_taxonomy_load, pg_temp.tmp_metaxa_otu"))

        for fname, info in taxonomy_rows_iter.taxonomy_file_info.items():
            self.make_file_log(fname, **info)

    def save_ontology_errors(self, environment_ontology_errors):
        if environment_ontology_errors is None:
            return
        for (environment, ontology_name), invalid_values in environment_ontology_errors.items():
            log = OntologyErrors(
                environment=environment,
                ontology_name=ontology_name,
                invalid_values=sorted(invalid_values))
            self._session.add(log)
        self._session.commit()

    def contextual_rows(self, ingest_cls, name):
        # flatten contextual metadata into dicts
        metadata = defaultdict(dict)
        with DownloadMetadata(logger, ingest_cls, path='/data/{}/'.format(name),
                              has_sql_context=self._has_sql_context, force_fetch=self._force_fetch) as dlmeta:
            for contextual_source in dlmeta.meta.contextual_metadata:
                self.save_ontology_errors(
                    getattr(contextual_source, "environment_ontology_errors", None))
                for sample_id in contextual_source.sample_ids():
                    metadata[sample_id]['sample_id'] = sample_id
                    metadata[sample_id].update(contextual_source.get(sample_id))

        def has_minimum_metadata(row):
            return 'latitude' in row and 'longitude' in row \
                and isinstance(row['latitude'], float) and isinstance(row['longitude'], float)

        rows = []
        for entry in metadata.values():
            if not has_minimum_metadata(entry):
                self.sample_metadata_incomplete.add(
                    entry['sample_id'].split('/')[-1])
                continue
            rows.append(entry)
        return rows

    def contextual_row_context(self, metadata, ontologies, mappings, fields_used):
        column_names = set(t.name for t in SampleContext.__table__.columns)
        for row in metadata:
            sample_id = row['sample_id']
            if sample_id is None:
                continue
            attrs = {
                'id': sample_id.split('/')[-1]
            }
            for field in ontologies:
                if field not in row or field == '':
                    continue
                v = row[field]
                attrs[field + '_id'] = mappings[field][v] if v else 0 # 0 is ontology_fkey() default
            for field, value in row.items():
                if field in attrs or (field + '_id') in attrs or field == 'sample_id' or field not in column_names:
                    continue

                # Replacing empty value with None
                if value == '':
                    value = None

                attrs[field] = value
            fields_used.update(set(attrs.keys()))
            yield attrs

    def load_contextual_metadata(self):
        # we have a bit of a broken window in the SampleContext class, so we
        # check whether or not we are using all the fields to assist us when
        # updating the code for new versions of the source spreadsheet
        utilised_fields = set()
        logger.info("loading contextual metadata from bpa-ingest")
        metadata = self.contextual_rows(AccessAMDContextualMetadata, name='amd-metadata')
        logger.info("loading sample context ontologies")
        mappings = self._load_ontology(DataImporter.amd_ontologies, metadata)

        column_names = [t.name for t in SampleContext.__table__.columns]
        with tmp_csv_file() as (w, fd):
            logger.info("writing sample context metadata to {}".format(fd.name))
            for row in self.contextual_row_context(metadata, DataImporter.amd_ontologies, mappings, utilised_fields):
                # Note: column order here must match table field order for COPY table FROM STDIN to work
                w.writerow(row.get(k) for k in column_names)
            logger.info("loading sample context metadata from {}".format(fd.name))
            self.load_from_csv("COPY otu.sample_context FROM STDIN CSV", fd)
            unused = set(column_names) - utilised_fields
            if unused:
                logger.info("Unutilised fields:")
                for field in sorted(unused):
                    logger.info(field)

        # set methodology to store version of code and contextual DB in this format (<packagename>_<version>_<SQLite DB>)
        db_file = ""
        analysis_version = ""
        source_tar = ""
        if len(metadata) > 0:
            db_file = metadata[0]["sample_database_file"]
        # Read analysis_url and analysis_version from version.txt file
        try:
            version_file = self._import_base +'/version.txt'
            with open(version_file, 'r') as f:
                d = dict(re.findall(r'^(.+)=(.*)$', f.read(), flags=re.M))
                source_tar = d.get("source_tar")
                analysis_version = d.get("analysis_version")
                self._analysis_url = d.get("analysis_url")
        except FileNotFoundError:
            logger.error(f'Missing "{version_file}" file. Analysis Version and URL will not be added.')
        self._methodology = f"{__package__}_{__version__}__analysis_{analysis_version}__{db_file}__{source_tar}"

    def _otu_abundance_rows(self, fd, amplicon_code):
        reader = csv.reader(fd, dialect='excel-tab')
        header = [name.lower() for name in next(reader)]
        expected = ["#otu id", "sample_only", "abundance", "abundance_20k"]
        if header != expected:
            raise DataImportError(
                "Expected tab-separated \"{}\" header in {}".format(' '.join(expected), fd.name))

        integer_re = re.compile(r'^[0-9]+$')
        samn_id_re = re.compile(r"^SAMN(\d+)$")

        for row in reader:
            otu_hash, sample_id, count, count_20k = ([f.strip() for f in row] + [""])[:4]
            count_20k = re.sub(r'[.]0*$', '', count_20k) # Should be integer but we can cope with .0
            float_count = float(count)
            int_count = int(float_count)
            # make sure that fractional values don't creep in on a future ingest
            assert(int_count - float_count == 0)
            assert(count_20k == "" or integer_re.match(count_20k))
            if not integer_re.match(sample_id):
                if not samn_id_re.match(sample_id):
                    if sample_id not in self.sample_non_integer:
                        logger.warning('[{}] skipped non-integer sample ID: {}'.format(amplicon_code, sample_id))
                        self.sample_non_integer.add(sample_id)
                    continue

            # Note that an unquoted empty string means NULL to psql COPY. See below
            yield otu_hash, sample_id, int_count, count_20k

    def load_otu_abundance(self):
        def _make_sample_otus(fname, amplicon_code, present_sample_ids):
            with gzip.open(fname, 'rt') as fd:
                tuple_rows = self._otu_abundance_rows(fd, amplicon_code)
                rows_skipped = 0
                for entry, (otu_hash, sample_id, count, count_20k) in enumerate(tuple_rows):
                    if sample_id not in present_sample_ids:
                        if sample_id not in self.sample_metadata_incomplete \
                                and sample_id not in self.sample_non_integer:
                            self.sample_not_in_metadata.add(sample_id)
                        rows_skipped += 1
                        continue
                    yield (sample_id, otu_hash, amplicon_code, count, count_20k)
                self.make_file_log(
                    fname, file_type='Abundance', rows_imported=(entry + 1), rows_skipped=rows_skipped)

        present_sample_ids = set([t[0] for t in self._session.query(SampleContext.id)])
        batch_size = abundance_insert_batch_size()

        for amplicon_code, sampleotu_fname in self.amplicon_files('*.txt.gz'):
            def log_amplicon(msg):
                logger.info('[{}] {}'.format(amplicon_code, msg))

            log_amplicon("reading from: {}".format(sampleotu_fname))
            with tmp_csv_file() as (w, fd):
                log_amplicon("writing out OTU abundance data to CSV tempfile: {}".format(fd.name))
                w.writerows(_make_sample_otus(sampleotu_fname, amplicon_code, present_sample_ids))
                log_amplicon("loading OTU abundance data into database")
                raw_conn = self._engine.raw_connection()
                cur = None
                try:
                    cur = raw_conn.cursor()
                    cur.execute("DROP TABLE IF EXISTS pg_temp.tmp_sample_otu_load")
                    cur.execute(
                        "CREATE TEMPORARY TABLE tmp_sample_otu_load ("
                        "load_id BIGSERIAL PRIMARY KEY, "
                        "sample_id text NOT NULL, "
                        "otu_hash text NOT NULL, "
                        "amplicon_code text NOT NULL, "
                        "count integer NOT NULL, "
                        "count_20k text"
                        ") ON COMMIT PRESERVE ROWS"
                    )
                    log_amplicon("Loading OTU abundance staging data from {}".format(fd.name))
                    fd.flush()
                    fd.seek(0)
                    cur.copy_expert(
                        "COPY tmp_sample_otu_load "
                        "(sample_id, otu_hash, amplicon_code, count, count_20k) FROM STDIN CSV",
                        fd,
                    )
                    cur.execute("ANALYZE tmp_sample_otu_load")
                    cur.execute("SELECT COALESCE(MAX(load_id), 0) FROM tmp_sample_otu_load")
                    max_load_id = cur.fetchone()[0]
                    raw_conn.commit()

                    log_amplicon(
                        "Resolving OTU IDs in batches of at most {} rows ({} staged rows)".format(
                            batch_size, max_load_id
                        )
                    )
                    for batch_start in range(1, max_load_id + 1, batch_size):
                        batch_end = min(batch_start + batch_size, max_load_id + 1)
                        batch_started = time.time()
                        log_amplicon(
                            "Inserting staged rows {}-{}".format(batch_start, batch_end - 1)
                        )
                        cur.execute(
                            f"INSERT INTO {SCHEMA}.sample_otu "
                            "(sample_id, otu_id, count, count_20k) "
                            "SELECT s.sample_id, l.id, s.count, "
                            "NULLIF(s.count_20k, '')::integer "
                            "FROM tmp_sample_otu_load AS s "
                            f"JOIN {SCHEMA}.otu_hash_lookup AS l "
                            "ON s.otu_hash = l.code "
                            "AND s.amplicon_code = l.amplicon_code "
                            "WHERE s.load_id >= %s AND s.load_id < %s",
                            (batch_start, batch_end),
                        )
                        inserted_rows = cur.rowcount
                        raw_conn.commit()
                        log_amplicon(
                            "Inserted rows {}-{} ({} rows) in {:.1f} seconds".format(
                                batch_start,
                                batch_end - 1,
                                inserted_rows,
                                time.time() - batch_started,
                            )
                        )
                except Exception:
                    try:
                        raw_conn.rollback()
                    except Exception:
                        pass
                    raise
                finally:
                    if cur is not None:
                        # The connection is returned to the pool, so remove its
                        # session-local staging table rather than retaining a
                        # potentially large temp file on an idle pooled connection.
                        try:
                            cur.execute("DROP TABLE IF EXISTS pg_temp.tmp_sample_otu_load")
                            raw_conn.commit()
                        except Exception:
                            try:
                                raw_conn.rollback()
                            except Exception:
                                pass
                        cur.close()
                    raw_conn.close()

        with self._engine.begin() as conn:
            conn.execute(text(f"DROP TABLE IF EXISTS {SCHEMA}.otu_hash_lookup"))

    def load_taxonomy_otu(self):
        with self._engine.begin() as conn:
            conn.execute(
                insert(taxonomy_otu_export).from_select(
                    ['otu_id', 'amplicon_id', 'traits'] + taxonomy_key_id_names,
                    select(
                        [OTU.id, Taxonomy.amplicon_id, Taxonomy.traits] +
                        [getattr(Taxonomy, name) for name in taxonomy_key_id_names]
                    ).select_from(
                        Taxonomy.__table__.join(taxonomy_otu).join(OTU))))

    def load_mags_bintable(self):
        logger.info('Building mags bintable')

        bintable_files = self.mags_bintable_files()
        bintable_files_count = len(bintable_files)

        logger.info(f"Found {bintable_files_count} .bintable files")

        if bintable_files_count == 0:
            logger.error(f'No bintable files found')
            return

        # Drop + recreate table to handle schema changes
        MAG.__table__.drop(self._engine, checkfirst=True)
        MAG.__table__.create(self._engine)

        # Process each bintable file in batches
        with self._engine.begin() as conn:
            batch = []

            for bintable_file in bintable_files:
                logger.debug(f"Processing {bintable_file}")

                for row in self.iter_mags_bintable_rows(bintable_file):
                    batch.append(row)

                    if len(batch) >= 1000:
                        conn.execute(insert(MAG), batch)
                        batch.clear()

            if batch:
                conn.execute(insert(MAG), batch)

        logger.info("Done building mags bintable")
    
    def mags_bintable_files(self):
        mag_dir = os.path.join(self._import_base, "MAG")
        logger.info(f"Searching for .bintable files in {mag_dir}")
        return glob(os.path.join(mag_dir, "*.bintable"))

    def iter_mags_bintable_rows(self, path):
        with open(path, newline="") as fh:
            delimiter = "\t"
            reader = csv.DictReader(fh, delimiter=delimiter)

            for r in reader:
                self.validate_bintable_row(r)

                tax_gtdb_domain = None
                tax_gtdb_phylum = None
                tax_gtdb_class = None
                tax_gtdb_order = None
                tax_gtdb_family = None
                tax_gtdb_genus = None
                tax_gtdb_species = None

                for part in r["GTDB Tax"].split(";"):
                    if part.startswith("d__"):
                        tax_gtdb_domain = part
                    elif part.startswith("p__"):
                        tax_gtdb_phylum = part
                    elif part.startswith("c__"):
                        tax_gtdb_class = part
                    elif part.startswith("o__"):
                        tax_gtdb_order = part
                    elif part.startswith("f__"):
                        tax_gtdb_family = part
                    elif part.startswith("g__"):
                        tax_gtdb_genus = part
                    elif part.startswith("s__"):
                        tax_gtdb_species = part

                # note that some fields have the sample_id in them
                # and that this may be cleaned up in the future
                yield {
                    "mag_id": r["MAG ID"],
                    "sample_id": r["Sample ID"],
                    "method": r["Method"],
                    "tax": r["Tax"] or None,
                    "tax_16s": r["Tax 16S"] or None,
                    "tax_gtdb": r["GTDB Tax"] or None,
                    "tax_gtdb_domain": tax_gtdb_domain,
                    "tax_gtdb_phylum": tax_gtdb_phylum,
                    "tax_gtdb_class": tax_gtdb_class,
                    "tax_gtdb_order": tax_gtdb_order,
                    "tax_gtdb_family": tax_gtdb_family,
                    "tax_gtdb_genus": tax_gtdb_genus,
                    "tax_gtdb_species": tax_gtdb_species,
                    "length": self.to_int(r, "Length"),
                    "gc_perc": self.to_float(r, "GC perc"),
                    "num_contigs": self.to_int(r, "Num contigs"),
                    "disparity": self.to_float(r, "Disparity"),
                    "strain_het": self.to_float(r, "Strain het"),
                    "coverage": self.to_float(r, f"Coverage"),
                    "tpm": self.to_float(r, f"TPM"),
                    "quality_checkm": self.to_float(r, "CheckM Quality"),
                    "quality_checkm2": self.to_float(r, "CheckM2 Quality"),
                    "completeness_checkm": self.to_float(r, "CheckM Completeness"),
                    "completeness_checkm2": self.to_float(r, "CheckM2 Completeness"),
                    "contamination_checkm": self.to_float(r, "CheckM Contamination"),
                    "contamination_checkm2": self.to_float(r, "CheckM2 Contamination"),
                    "contig_n50_checkm2": self.to_float(r, "CheckM2 Contig_N50"),
                }

    # placeholder for validation
    def validate_bintable_row(self, row):
        self.warn_if_both_missing(row, "quality (CheckM & CheckM2)", ("CheckM Quality", "CheckM2 Quality"))
        self.warn_if_both_missing(row, "completeness (CheckM & CheckM2)", ("CheckM Completeness", "CheckM2 Completeness"))
        self.warn_if_both_missing(row, "contamination (CheckM & CheckM2)", ("CheckM Contamination", "CheckM2 Contamination"))

        if False:
            raise DataImportError(f"ERROR TEXT row={row}")

    def warn_if_both_missing(self, row, label, ks):
        v1 = row[ks[0]]
        v2 = row[ks[1]]

        if v1 is None and v2 is None:
            logger.warn(
                f"Missing {label} in row: "
                f"'sample_id'={row['Sample ID']} 'MAG ID'={row['MAG ID']}"
            )

    def to_int(self, r, key):
        v = r[key]
        if v in (None, "", "NA"):
            sample_id = r["Sample ID"]
            mag_id = r["MAG ID"]
            logger.warn(f"Missing value in row: 'sample_id'={sample_id} 'MAG ID'={mag_id} for {key}")
            return None
        return int(v)

    def to_float(self, r, key):
        v = r[key]
        if v in (None, "", "NA"):
            sample_id = r["Sample ID"]
            mag_id = r["MAG ID"]
            return None
        return float(v)

    def refresh_otu_sample_otu(self):
        refresh_materialized_view(self._session, str(OTUSampleOTU.__table__))
        # refresh_materialized_view() doesn't commit. Without this the session
        # stays idle in transaction, holding locks on the view and the tables
        # it reads, until some later phase happens to commit.
        self._session.commit()

    def build_materialized_view(self):
        table_name = f"{SCHEMA}.otu_sample_otu"
        source_ids = [row[0] for row in self._session.query(TaxonomySource.id).order_by(TaxonomySource.id)]

        with self._engine.begin() as conn:
            conn.execute(text(f"DROP MATERIALIZED VIEW IF EXISTS {table_name}"))
            conn.execute(text(f"DROP TABLE IF EXISTS {table_name}"))
            conn.execute(text(
                f"CREATE TABLE {table_name} AS "
                "SELECT "
                "sample_otu.sample_id, "
                "count(sample_otu.otu_id) AS richness, "
                "sum(sample_otu.count) AS count, "
                "count(sample_otu.count_20k) AS richness_20k, "
                "sum(sample_otu.count_20k) AS sum_count_20k, "
                "taxonomy.taxonomy_source_id, "
                "taxonomy.r1_id, taxonomy.r2_id, taxonomy.r3_id, taxonomy.r4_id, "
                "taxonomy.r5_id, taxonomy.r6_id, taxonomy.r7_id, taxonomy.r8_id, "
                "taxonomy.amplicon_id, taxonomy.traits "
                "FROM otu.sample_otu AS sample_otu "
                "JOIN otu.otu AS otu ON otu.id = sample_otu.otu_id "
                "JOIN otu.taxonomy_otu AS taxonomy_otu "
                "ON taxonomy_otu.otu_id = otu.id "
                "JOIN otu.taxonomy AS taxonomy "
                "ON taxonomy.id = taxonomy_otu.taxonomy_id "
                "WHERE false "
                "GROUP BY sample_otu.sample_id, taxonomy.taxonomy_source_id, "
                "taxonomy.r1_id, taxonomy.r2_id, taxonomy.r3_id, taxonomy.r4_id, "
                "taxonomy.r5_id, taxonomy.r6_id, taxonomy.r7_id, taxonomy.r8_id, "
                "taxonomy.amplicon_id, taxonomy.traits"
            ))

        aggregate_columns = (
            "sample_id, richness, count, richness_20k, sum_count_20k, "
            "taxonomy_source_id, r1_id, r2_id, r3_id, r4_id, r5_id, r6_id, "
            "r7_id, r8_id, amplicon_id, traits"
        )
        for source_id in source_ids:
            logger.info("Building otu_sample_otu for taxonomy source %s", source_id)
            with self._engine.begin() as conn:
                conn.execute(text(
                    f"INSERT INTO {table_name} ({aggregate_columns}) "
                    "SELECT "
                    "sample_otu.sample_id, "
                    "count(sample_otu.otu_id), "
                    "sum(sample_otu.count), "
                    "count(sample_otu.count_20k), "
                    "sum(sample_otu.count_20k), "
                    "taxonomy.taxonomy_source_id, "
                    "taxonomy.r1_id, taxonomy.r2_id, taxonomy.r3_id, taxonomy.r4_id, "
                    "taxonomy.r5_id, taxonomy.r6_id, taxonomy.r7_id, taxonomy.r8_id, "
                    "taxonomy.amplicon_id, taxonomy.traits "
                    "FROM otu.sample_otu AS sample_otu "
                    "JOIN otu.otu AS otu ON otu.id = sample_otu.otu_id "
                    "JOIN otu.taxonomy_otu AS taxonomy_otu "
                    "ON taxonomy_otu.otu_id = otu.id "
                    "JOIN otu.taxonomy AS taxonomy "
                    "ON taxonomy.id = taxonomy_otu.taxonomy_id "
                    "WHERE taxonomy.taxonomy_source_id = :source_id "
                    "GROUP BY sample_otu.sample_id, taxonomy.taxonomy_source_id, "
                    "taxonomy.r1_id, taxonomy.r2_id, taxonomy.r3_id, taxonomy.r4_id, "
                    "taxonomy.r5_id, taxonomy.r6_id, taxonomy.r7_id, taxonomy.r8_id, "
                    "taxonomy.amplicon_id, taxonomy.traits"
                ), {"source_id": source_id})
        indexes = [
            ("otu_sample_otu_index_taxonomy_source_id_idx", "taxonomy_source_id"),
            ("otu_sample_otu_index_r1_id_idx", "r1_id"),
            ("otu_sample_otu_index_r2_id_idx", "r2_id"),
            ("otu_sample_otu_index_r3_id_idx", "r3_id"),
            ("otu_sample_otu_index_r4_id_idx", "r4_id"),
            ("otu_sample_otu_index_r5_id_idx", "r5_id"),
            ("otu_sample_otu_index_r6_id_idx", "r6_id"),
            ("otu_sample_otu_index_r7_id_idx", "r7_id"),
            ("otu_sample_otu_index_r8_id_idx", "r8_id"),
            ("otu_sample_otu_index_sample_id_idx", "sample_id"),
            ("otu_sample_otu_index_amplicon_id_idx", "amplicon_id"),
        ]
        with self._engine.begin() as conn:
            for index_name, column_name in indexes:
                logger.info("Creating index %s", index_name)
                conn.execute(text(
                    f"CREATE INDEX {index_name} ON {table_name} ({column_name})"
                ))
            logger.info("Creating index otu_sample_otu_index_traits_idx")
            conn.execute(text(
                f"CREATE INDEX otu_sample_otu_index_traits_idx ON {table_name} "
                "USING gin (traits)"
            ))

    def update_from_ckan(self):
        update_from_ckan()

    def _format_time_with_minutes(self, seconds):
        """Format time in seconds, adding minutes/seconds if >= 60 seconds."""
        time_str = f"{seconds:.2f}s"
        if seconds >= 60:
            minutes = int(seconds // 60)
            secs = int(seconds % 60)
            time_str += f" ({minutes}min {secs}sec)"
        return time_str

    def _format_phase_timings(self, phase_timings):
        """Format phase timings with aligned names and decimal-aligned times with hyphen bullets."""
        if not phase_timings:
            return ""
        
        # Find max name length and max integer part width
        max_name_length = max(len(entry['name']) for entry in phase_timings)
        max_int_width = 0
        for entry in phase_timings:
            time_str = f"{entry['time']:.1f}"
            int_part = time_str.split('.')[0]
            max_int_width = max(max_int_width, len(int_part))

        # Find max widths for minute/second suffix alignment
        max_min_width = 0
        max_sec_width = 0
        for entry in phase_timings:
            if entry['time'] >= 60:
                minutes = int(entry['time'] // 60)
                secs = int(entry['time'] % 60)
                max_min_width = max(max_min_width, len(str(minutes)))
                max_sec_width = max(max_sec_width, len(str(secs)))
        
        lines = []
        for entry in phase_timings:
            padded_name = entry['name'].ljust(max_name_length)

            time_str = f"{entry['time']:.1f}"
            int_part, decimal_part = time_str.split('.')
            padded_int = int_part.rjust(max_int_width)

            suffix = ""
            if entry['time'] >= 60:
                minutes = int(entry['time'] // 60)
                secs = int(entry['time'] % 60)
                
                padded_minutes = str(minutes).rjust(max_min_width)
                padded_secs = str(secs).rjust(max_sec_width)
                suffix = f" ({padded_minutes}min {padded_secs}sec)"

            wal = ""
            if 'wal_bytes' in entry:
                wal = f", WAL {self._format_bytes(entry['wal_bytes'])}"

            lines.append(f"- {padded_name}: {padded_int}.{decimal_part}s{suffix}{wal}")
        
        return "\n".join(lines)

    def _start_ingest(self):
        # Start total timer
        logger.info("=" * 80)
        logger.info("Starting data ingest")
        logger.info("=" * 80)
        start_time = time.time()
        phase_timings = []

        return start_time, phase_timings
    
    def _end_ingest(self, start_time, phase_timings):
        total_time = time.time() - start_time
        logger.info("=" * 80)
        total_formatted = self._format_time_with_minutes(total_time)
        logger.info(f"Data ingest completed in {total_formatted}")
        logger.info("Phase timings:")
        formatted = self._format_phase_timings(phase_timings)
        for line in formatted.split('\n'):
            logger.info(line)
        logger.info("=" * 80)

        return total_time

    def _send_notification(self, success, total_time=None, error_message=None, phase_timings=None):
        """Sends email notification about ingest completion or failure"""
        if not settings.INGEST_NOTIFY_EMAIL:
            return

        try:
            if success:
                subject = f"Data Ingest Completed Successfully - {total_time/60:.1f} minutes"
                message = f"""
Data ingest completed successfully

Total time: {total_time:.1f} seconds ({total_time/60:.1f} minutes)

Phase timings:
{phase_timings if phase_timings else 'N/A'}

Import directory: {self._import_base}
Revision date: {self._revision_date}
                """
            else:
                subject = "Data Ingest Failed"
                message = f"""
Data ingest FAILED!

Error: {error_message}

Import directory: {self._import_base}
Revision date: {self._revision_date}

Check the logs for more details.
                """

            send_email(
                subject=subject,
                content=message,
                to=settings.INGEST_NOTIFY_EMAIL,
            )
        except Exception as e:
            logger.warning(f"Failed to send notification email: {e}")

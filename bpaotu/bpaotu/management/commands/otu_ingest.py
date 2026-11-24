
from django.core.management.base import BaseCommand
from ...importer import DataImporter


class Command(BaseCommand):
    def add_arguments(self, parser):
        parser.add_argument('base_dir', type=str)
        parser.add_argument('revision_date', type=str)
        parser.add_argument('--use-sql-context', action='store_true')
        parser.add_argument('--no-force-fetch', action='store_false')
        parser.add_argument('--vacuum-analyze', action='store_true')
        parser.add_argument('--manually-build-materialized-view', action='store_true')
        parser.add_argument('--only-mags-bintable', action='store_true')
        parser.add_argument(
            '--unlogged-load', action='store_true',
            help='Load the bulk tables UNLOGGED (no WAL) and set them LOGGED once the load succeeds')

    def handle(self, *args, **kwargs):
        if kwargs['only_mags_bintable']:
            importer = DataImporter(kwargs['base_dir'], kwargs['revision_date'])
            importer.load_mags_bintable()
        else:
            importer = DataImporter(kwargs['base_dir'], kwargs['revision_date'], kwargs['use_sql_context'], kwargs['no_force_fetch'], kwargs['vacuum_analyze'], kwargs['manually_build_materialized_view'], kwargs['unlogged_load'])
            importer.prep()
            importer.run()

import io
import os
import csv
import json
import subprocess
import zipstream
import base64

from django.conf import settings
from collections import defaultdict
from contextlib import suppress

from .base_task_wrapper import BaseTaskWrapper
from .params import param_to_filters
from .query import SampleQuery
from .submission import Submission
from .util import download_info_note, format_sample_id

import pandas as pd
import numpy as np

class BlastWrapper(BaseTaskWrapper):
    BLAST_COLUMNS = ['qlen', 'slen', 'length', 'pident', 'evalue', 'bitscore']

    def __init__(self, submission_id, query, status, search_string, blast_params_string):
        super().__init__(submission_id, status, "blast")
        self._search_string = search_string
        self._params, _ = param_to_filters(query)

        blast_params = json.loads(blast_params_string)
        self._param_qcov_hsp_perc = blast_params['qcov_hsp_perc']
        self._param_perc_identity = blast_params['perc_identity']

    def _run_cmd(self, args):
        self._log('debug', f"Running command: {' '.join(args)}")
        subprocess.run(args, check=True, cwd=self._submission_dir)

    def _setup(self):
        super()._setup()

        self._make_database()
        self._write_query()

    def _run(self):
        self._execute_blast()
        return self._write_output()

    def _make_database(self):
        """
        First we find all otu ids needed in the fasta file
        Then we get the sequences for those otu_ids
        This is done in separate steps because we must use the distinct clause
        for the otu_ids, and if we join to Sequence table and use the distinct
        clause it takes ages because the DB has to check all sequences

        Note: this should be improved to use a temporary table
        instead of a huge array of otu_ids
        """

        submission = Submission(self._submission_id)
        self._status_update(submission, 'fetch')

        self._log('debug', 'Finding all needed otu ids')
        otu_ids = []
        with SampleQuery(self._params) as query:
            for row in query.matching_otu_ids().yield_per(1000):
                otu_ids.append(row[0])
        self._log('debug', f'Found all needed otu ids: {len(otu_ids)}')

        self._status_update(submission, 'making_db_fasta')
        with open(self._in('db.fasta'), 'w') as fd:
            # write out the OTU database in FASTA format,
            # retain the otu id in the fasta id to use to get sample info later
            with SampleQuery(self._params) as query:
                for otu_id, otu_code, seq in query.matching_otus(otu_ids).yield_per(1000):
                    fd.write('>id_{}\n{}\n'.format(otu_id, seq))

        self._status_update(submission, 'makeblastdb')
        self._run_cmd([
            'makeblastdb',
            '-in', 'db.fasta',
            '-dbtype', 'nucl',
            '-parse_seqids'
        ])

    def _max_target_seqs(self):
        command = ['grep', '-c', '>', self._in('db.fasta')]
        result = subprocess.run(command, stdout=subprocess.PIPE, text=True)
        return result.stdout.strip() # use strip() to remove trailing \n

    def _write_query(self):
        submission = Submission(self._submission_id)
        self._status_update(submission, 'write_query')

        with open(self._in('query.fasta'), 'w') as fd:
            fd.write('>user_provided_search_string\n{}\n'.format(self._search_string))

    def _blast_command(self):
        return [
            'blastn',
            '-num_threads', '32',
            '-db', 'db.fasta',
            '-query', 'query.fasta',
            '-out', 'results.out',
            '-outfmt', f"6 sseqid {' '.join(self.BLAST_COLUMNS)}",
            '-perc_identity', str(self._param_perc_identity),
            '-strand', 'plus',
            '-qcov_hsp_perc', str(self._param_qcov_hsp_perc),
            '-max_target_seqs', self._max_target_seqs()
        ]

    def _execute_blast(self):
        submission = Submission(self._submission_id)
        self._status_update(submission, 'execute_blast')
        try:
            self._run_cmd(self._blast_command())
        except subprocess.CalledProcessError as e:
            self._log('exception', f"BLAST command failed: {e}")
            raise

    def _blast_results(self):
        self._log('debug', 'Retrieving blast results')
        results = {}
        with open(self._in('results.out')) as results_fd:
            reader = csv.reader(results_fd, dialect='excel-tab')
            for row in reader:
                # some versions of blastn put sseqid to `ref|<<fasta-id>>|`
                # other versions put it to `<<fasta-id>>`
                # this tries to account for both
                otu_id = int(row[0].replace('ref|', '').replace('id_', '').strip('|'))
                results[otu_id] = row[1:]
        self._log('debug', 'Finished retrieving blast results')
        return results

    def _rewritten_blast_result_rows_raw(self):
        self._log('info', 'Adding raw blast results')
        fd = io.StringIO()
        blast_rows = self._blast_results()

        ## No sample info 
        ##
        writer = csv.writer(fd)
        writer.writerow(['OTU id'] + self.BLAST_COLUMNS)
        yield fd.getvalue().encode('utf8')
        fd.seek(0)
        fd.truncate(0)
        for otu_id in blast_rows:
            blast_row = blast_rows[otu_id]
            writer.writerow([otu_id] + blast_row)
            yield fd.getvalue().encode('utf8')
            fd.seek(0)
            fd.truncate(0)

        self._log('info', 'Finished adding raw blast results')

    def _rewritten_blast_result_rows_sample(self, blast_sample_results_file):
        self._log('info', 'Adding sample data to blast results')

        blast_rows = self._blast_results()
        otu_ids = list(blast_rows.keys())  # materialise order explicitly

        # load all query results into memory, grouped by OTU id
        rows_by_otu = defaultdict(list)
        with SampleQuery(self._params) as query:
            for row in query.matching_sample_otus_blast(otu_ids).yield_per(50):
                rows_by_otu[row.OTU_id].append(row)

        with open(blast_sample_results_file, 'w', newline='', encoding='utf-8') as file:
            writer = csv.writer(file)
            writer.writerow(['OTU id', 'OTU Code', 'OTU', 'sample_id', 'abundance', 'latitude', 'longitude'] + self.BLAST_COLUMNS)

            # write rows back in blast_rows order
            for otu_id in otu_ids:
                blast_row = blast_rows[otu_id]
                for row in rows_by_otu.get(otu_id, []):
                    writer.writerow(
                        [
                            row.OTU_id,
                            row.OTU_code,
                            row.Sequence_seq,
                            format_sample_id(row.SampleContext_id),
                            row.SampleOTU_count,
                            row.SampleContext_latitude,
                            row.SampleContext_longitude,
                        ]
                        + blast_row
                    )

        self._log('info', 'Finished adding sample data to blast results')

    def _write_output(self):
        submission = Submission(self._submission_id)
        self._status_update(submission, 'write_output_raw')

        zf = zipstream.ZipFile(mode='w', compression=zipstream.ZIP_DEFLATED)
        zf.writestr('info.txt', self._info_text(self._params))
        zf.write_iter('blast_results_raw.csv', self._rewritten_blast_result_rows_raw())

        # add sample data to raw results
        self._status_update(submission, 'write_output_sample')

        blast_sample_results_file = self._in('blast_results_sample.csv')
        self._rewritten_blast_result_rows_sample(blast_sample_results_file)
        zf.write_iter('blast_results_sample.csv', self._file_chunk_generator(blast_sample_results_file))

        # determine if any results
        row_count = self._file_count_rows(blast_sample_results_file)

        # add map if there are results
        image_contents = None
        if row_count > 0:
            self._status_update(submission, 'write_output_map')
            blast_results_map_file = self._produce_map(blast_sample_results_file)
            zf.write_iter('blast_results_sample_map.png', self._file_chunk_generator(blast_results_map_file))

            # read the image file contents and return in response
            with open(blast_results_map_file, 'rb') as image_file:
                image_contents = image_file.read()

        self._status_update(submission, 'write_output_compress')

        with suppress(PermissionError):
            os.makedirs(settings.BLAST_RESULTS_PATH, exist_ok=True)

        fname = 'BlastResults-' + self._submission_id + '.zip'
        result_path = os.path.join(settings.BLAST_RESULTS_PATH, fname)
        with open(result_path, 'wb') as fd:
            for chunk in zf:
                fd.write(chunk)

        # if result has an image then encode image contents as a Base64 string
        image_base64 = ''
        if image_contents:
            image_base64 = base64.b64encode(image_contents).decode('utf-8')

        submission.image_contents = image_base64
        submission.result_url = settings.BLAST_RESULTS_URL + '/' + fname
        submission.row_count = row_count

        self._status_update(submission, 'complete')

        return True

    def _produce_map(self, blast_sample_results_file):
        # based on github.com/AusMicrobiome/Maps

        import matplotlib
        matplotlib.use('Agg')
        import matplotlib.pyplot as plt
        from mpl_toolkits.basemap import Basemap
        import matplotlib.colors as mcolors

        self._log('info', 'Creating map of blast results')

        self._log('debug', ' read_csv')
        df = pd.read_csv(blast_sample_results_file, usecols=['latitude', 'longitude', 'pident'])

        self._log('debug', ' drop_duplicates')
        df_unique = df.drop_duplicates()
        self._log('debug', ' sort_values')
        df_unique = df.sort_values('pident') # sorting values so high pindent values are plotted last, and not obscured by low values (not they obscure the high values)

        # Convert longitude from -180 to 180 range to 0 to 360 range
        self._log('debug', ' convert longitude range')
        df_unique['longitude'] = df_unique['longitude'].apply(lambda x: x + 360 if x < 0 else x)

        # Get the min and max values for lat and lon, to set the map size
        self._log('debug', ' get min/max lat/lon')
        min_lat, max_lat = df_unique['latitude'].min(), df_unique['latitude'].max()
        min_lon, max_lon = df_unique['longitude'].min(), df_unique['longitude'].max()

        # Normalize the pident values for coloring
        self._log('debug', ' mcolors.Normalize')
        norm = mcolors.Normalize(vmin=df_unique['pident'].min(), vmax=df_unique['pident'].max())
        self._log('debug', ' cmap')
        cmap = plt.cm.viridis

        # Create the fig, axes
        self._log('debug', ' subplots')
        fig, ax = plt.subplots(figsize=(12, 8))

        # Create a Basemap instance, iith bluemarble background
        self._log('debug', ' create Basemap')
        m = Basemap(projection='mill', llcrnrlat=min_lat-5, urcrnrlat=max_lat+5,
                    llcrnrlon=min_lon-5, urcrnrlon=max_lon+5, resolution='c')

        self._log('debug', ' bluemarble')
        m.bluemarble()

        # Plot each point with color based on pident value
        self._log('debug', ' plot points')
        x, y = m(df_unique['longitude'].values, df_unique['latitude'].values)

        # Set dot size based on longitudinal range
        self._log('debug', ' _calculate_dot_size')
        range_lon = max_lon - min_lon
        dot_size = self._calculate_dot_size(range_lon)
        self._log('debug', ' scatter')
        sc = m.scatter(x, y, s=dot_size, c=df_unique['pident'].values, cmap=cmap, norm=norm, marker='o', zorder=5)

        # colorbar and titles
        self._log('debug', ' colorbar')
        cbar = m.colorbar(sc, location='right', pad='5%')
        self._log('debug', ' pident')
        cbar.set_label('pident')
        self._log('debug', ' title')
        plt.title('Locations of related sequences')

        # Save it and add to zipstream
        self._log('debug', ' make filename')
        filename = self._in('blast_results_sample_map.png')
        self._log('debug', filename)
        self._log('debug', 'savefig')
        fig.savefig(filename, format='png', dpi=300, bbox_inches='tight')
        plt.close(fig)

        self._log('info', 'Finished creating map of blast results')

        return filename

    def _file_chunk_generator(self, file_path, chunk_size=1024):
        with open(file_path, 'rb') as file:
            while chunk := file.read(chunk_size):
                yield chunk

    def _file_count_rows(self, file_path):
        with open(file_path, 'r', encoding='utf-8') as file:
            return sum(1 for _ in file) - 1

    def _calculate_dot_size(self, range_lon):
        MIN_SIZE = 35
        MAX_SIZE = 85
        MIN_RANGE = 20
        MAX_RANGE = 100

        if range_lon <= MIN_RANGE:
            return MAX_SIZE
        elif range_lon >= MAX_RANGE:
            return MIN_SIZE
        else:
            # linear interpolation
            return MAX_SIZE - (MIN_RANGE * (range_lon - MIN_RANGE) / (MAX_RANGE - MIN_RANGE))


    def _info_text(self, params):
        return """\
Australian Microbiome OTU Database - BLAST query results
--------------------------------------------------------

BLAST search executed for:
{}

Query command line:
{}

{}

---------------------------------------------------
How to cite Australian Microbiome data:
https://www.australianmicrobiome.com/protocols/acknowledgements/

Australian Microbiome data use policy:
https://www.australianmicrobiome.com/protocols/data-policy/

Code to make figure:
https://github.com/AusMicrobiome/Maps
{note}""".format(self._search_string, ' '.join(self._blast_command()), params.describe(), note=download_info_note()).encode('utf8')

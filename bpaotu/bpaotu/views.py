import csv
import math
import numpy as np
import pandas as pd
import hmac
import io
import json
import logging
import os
import re
import threading
import time
import uuid
from functools import wraps
from operator import itemgetter
from io import BytesIO
from xhtml2pdf import pisa

from sqlalchemy import Float, Integer

from django.conf import settings

from django.http import (Http404, HttpResponse, JsonResponse, HttpResponseServerError,
                         StreamingHttpResponse)
from django.shortcuts import redirect
from django.template import loader
from django.urls import reverse
from django.views.decorators.cache import cache_page
from django.views.decorators.csrf import ensure_csrf_cookie
from django.views.decorators.http import require_GET, require_POST
from bpaotu.auth_app.decorators import require_oauth

from celery import current_app
from pathlib import Path
from urllib.parse import urlencode

from . import tasks
from .biom import biom_zip_file_generator
from .contextual import contextual_definitions, get_contextual_schema_definition, make_environment_lookup
from .galaxy_client import galaxy_ensure_user, get_krona_workflow
from .krona import KronaPlot
from .mail import send_email
from .models import MetagenomeRequest
from .otu import (OTUAmplicon, SampleContext, TaxonomySource, MAG, format_taxonomy_name)
from .params import clean_amplicon_filter, make_clean_taxonomy_filter, param_to_filters, selected_contextual_filters
from .query import (ContextualFilter, ContextualFilterTermDate, ContextualFilterTermTime,
                    ContextualFilterTermFloat, ContextualFilterTermLongitude,
                    ContextualFilterTermOntology,
                    ContextualFilterTermSampleID, ContextualFilterTermString,
                    MagQuery, MetadataInfo, OntologyInfo, OTUQueryParams, SampleQuery,
                    TaxonomyFilter, TaxonomyOptions)
from .site_images import fetch_image, get_site_image_lookup_table, make_ckan_remote
from .sample_comparison import comparison_zip_file_generator
from .spatial import spatial_query
from .submission import Submission
from .tabular import tabular_zip_file_generator
from .util import make_timestamp, parse_date, parse_time, parse_float, mem_usage_obj

from .lookups.sample_run_id_dict import sample_run_id_dict
from .lookups.ncbi_am_id_dict import ncbi_am_id_dict
from .lookups.omdb_dict import omdb_dict

from mixpanel import Mixpanel
import hashlib

logger = logging.getLogger('bpaotu')

mp = Mixpanel(settings.MIXPANEL_TOKEN) if getattr(settings, "MIXPANEL_TOKEN", None) else None

CACHE_1DAY = (60 * 60 * 24)


class OTUError(Exception):
    def __init__(self, *errors):
        self.errors = errors


# --------------------------------------------------------------------------- #
# Inital page load endpoints ------------------------------------------------ #
# --------------------------------------------------------------------------- #

@require_GET
@ensure_csrf_cookie
def api_config(request):
    config = {
        'version': settings.VERSION,
        'reference_data_endpoint': reverse('reference_data_options'),
        'trait_endpoint': reverse('trait_options'),
        'taxonomy_endpoint': reverse('taxonomy_options'),
        'contextual_endpoint': reverse('contextual_fields'),
        'contextual_graph_endpoint': reverse('contextual_graph_fields'),
        'taxonomy_graph_endpoint': reverse('taxonomy_graph_fields'),
        'taxonomy_search_endpoint': reverse('taxonomy_search'),
        'mags_available': mags_available(),
        'mags_endpoint': reverse('mags'),
        'mags_sample_count_endpoint': reverse('mags_sample_count'),
        'search_endpoint': reverse('otu_search'),
        'export_endpoint': reverse('otu_export'),
        'export_biom_endpoint': reverse('otu_biom_export'),
        'submit_to_galaxy_endpoint': reverse('submit_to_galaxy'),
        'execute_workflow_on_galaxy_endpoint': reverse('execute_workflow_on_galaxy'),
        'galaxy_submission_endpoint': reverse('galaxy_submission'),
        'krona_request_endpoint': reverse('krona_request'),
        'submit_blast_endpoint': reverse('submit_blast'),
        'cancel_blast_endpoint': reverse('cancel_blast'),
        'blast_submission_endpoint': reverse('blast_submission'),
        'search_sample_sites_endpoint': reverse('otu_search_sample_sites'),
        'submit_comparison_endpoint': reverse('submit_comparison'),
        'cancel_comparison_endpoint': reverse('cancel_comparison'),
        'clear_comparison_endpoint': reverse('clear_comparison'),
        'comparison_submission_endpoint': reverse('comparison_submission'),
        'comparison_download_distance_matrices_endpoint': reverse('comparison_download_distance_matrices'),
        'submit_otuexport_endpoint': reverse('submit_otuexport'),
        'cancel_otuexport_endpoint': reverse('cancel_otuexport'),
        'otuexport_submission_endpoint': reverse('otuexport_submission'),
        'search_blast_otus_endpoint': reverse('otu_search_blast_otus'),
        'required_table_headers_endpoint': reverse('required_table_headers'),
        'contextual_csv_download_endpoint': reverse('contextual_csv_download_endpoint'),
        'mixpanel_token': settings.MIXPANEL_TOKEN,
        'cookie_consent_accepted_endpoint': reverse('cookie_consent_accepted'),
        'cookie_consent_declined_endpoint': reverse('cookie_consent_declined'),
        'base_url': settings.BASE_URL,
        'static_base_url': settings.STATIC_URL,
        'galaxy_base_url': settings.GALAXY_BASE_URL,
        'ckan_base_url': settings.CKAN_SERVER['base_url'],
        'oauth_check_auth':
            settings.OAUTH_CHECK_AUTH_URL if settings.ENABLE_AUTH
            else reverse('dev_only_oauth_check_auth'),
        'oauth_user_info':
            settings.OAUTH_USER_INFO_URL if settings.ENABLE_AUTH
            else reverse('dev_only_oauth_user_info'),
        'register_access_url': settings.OAUTH_REGISTER_ACCESS_URL,
        'galaxy_integration': settings.GALAXY_INTEGRATION,
        'default_amplicon': settings.DEFAULT_AMPLICON,
        'default_taxonomies': [format_taxonomy_name(db, method)
                               for db, method in settings.DEFAULT_TAXONOMIES],
        'metaxa_amplicon': 'metaxa_from_metagenomes',
    }
    return JsonResponse(config)

@require_oauth
@require_GET
def reference_data_options(request):
    """
    private API: return the available amplicons and taxonomic rank names
    """
    with OntologyInfo() as options:
        amplicons = options.get_values(OTUAmplicon)
        taxonomy_labels = options.get_taxonomy_labels()
    return JsonResponse({
        'amplicons': amplicons,
        'ranks': taxonomy_labels
    })

@require_oauth
@require_GET
def trait_options(request):
    """
    private API: return the possible traits
    """
    with SampleQuery(OTUQueryParams(
            None,
            TaxonomyFilter(None, [], None),
            None)) as query:
        amplicon_filter = clean_amplicon_filter(json.loads(request.GET['amplicon']))
        vals = [[x[0], x[0]] for x in query.import_traits(amplicon_filter)]
    return JsonResponse({
        'possibilities': vals
    })

@require_oauth
@require_GET
def taxonomy_options(request):
    """
    private API: given taxonomy constraints, return the possible options
    """

    with TaxonomyOptions() as options:
        taxonomy_filter = make_clean_taxonomy_filter(
            json.loads(request.GET['amplicon']),
            json.loads(request.GET['selected']),
            json.loads(request.GET['trait']))
        possibilities = options.possibilities(taxonomy_filter)

    # if no taxa fields are selected, then determine a preferred initial
    # selection for rank1 (kingdom/domain)
    try:
        rank1_selection = json.loads(request.GET['selected'])[1]['value']
    except KeyError as e:
        rank1_selection = None

    if rank1_selection:
        initial = None
    else:
        def extract_first_word(string):
            parts = string.split('_')
            for part in parts:
                if part.isalpha():
                    return part
            return None

        def extract_full_word(string):
            parts = string.split('_')
            for part in parts:
                if len(part) > 1:
                    return part
            return None

        # match the first part of the word component of the amplicon with the domain/kingdom name
        initial = None
        with OntologyInfo() as options:
            amplicons = options.get_values(OTUAmplicon)

            amplicon_filter = json.loads(request.GET['amplicon'])
            id_to_find = amplicon_filter['value']
            matching = next((a for a in amplicons if a[0] == id_to_find), None)
            amplicon_text = matching[1]
            amplicon_word = extract_first_word(amplicon_text)

            for p in possibilities['new_options']['possibilities']:
                match_amplicon = amplicon_word[:5].lower()
                match_kingdom = extract_full_word(p[1])[:5].lower()
                if match_amplicon == match_kingdom:
                    initial = p[0]
                    break

    return JsonResponse({
        'possibilities': possibilities,
        'initial': initial,
    })

@require_oauth
@require_GET
def contextual_fields(request):
    """
    private API: return all available fields and their types, so that the contextual filtering UI can be built
    """
    definitions = contextual_definitions()

    return JsonResponse({
        'definitions': definitions,
        'definitions_url': get_contextual_schema_definition().get("download_url"),
        'scientific_manual_url': get_scientific_manual_url()
    })


# --------------------------------------------------------------------------- #
# Search page endpoints ----------------------------------------------------- #
# --------------------------------------------------------------------------- #

## Main search functions and table ##

# technically we should be using GET, but the specification
# of the query (plus the datatables params) is large: so we
# avoid the issues of long URLs by simply POSTing the query
@require_oauth
@require_POST
def otu_search(request, contextual_filtering=True):
    def _int_get_param(param_name):
        param = request.POST.get(param_name)
        try:
            return int(param) if param is not None else None
        except ValueError:
            return None

    start = _int_get_param('start') or 0
    length = _int_get_param('length') or 10

    additional_headers = json.loads(request.POST.get('columns', '[]'))
    all_headers = ['sample_id', 'environment'] + additional_headers

    environment_lookup = make_environment_lookup()

    sorting = _parse_table_sorting(json.loads(request.POST.get('sorting', '[]')), all_headers)

    params, errors = param_to_filters(request.POST['otu_query'], contextual_filtering=contextual_filtering)
    if errors:
        return JsonResponse({
            'errors': [str(t) for t in errors],
            'data': [],
            'rowsCount': 0,
        })

    filtering_raw = request.POST.get('filtering', '[]')
    try:
        filtering = _parse_table_filtering(json.loads(filtering_raw), all_headers)
    except json.JSONDecodeError:
        filtering = []

    with SampleQuery(params) as query:
        result_count = query.count_matching_sample_headers(additional_headers)

        if start >= result_count:
            start = (result_count // length) * length if length else 0

        results = query.page_matching_sample_headers(additional_headers, sorting, start, length)

    for f in filtering:
        col_idx = f['col_idx']
        value = f['value']

        if not value:
            continue

        value_lower = value.lower()
        results = [
            row for row in results
            if str(row[col_idx]).lower().startswith(value_lower)
        ]

    def get_environment(environment_id):
        if environment_id is None:
            return None
        return environment_lookup[environment_id]

    def map_result(row):
        d = dict(zip(all_headers, row))
        d['environment'] = get_environment(d['environment'])
        d['run_id'] = sample_run_id_dict.get(d['sample_id'])
        return d

    # only send event once per actual search
    # - exclude other request paths that call this method (e.g. contextual export)
    # - only after clicking 'Sample search' (not when using pagination controls, i.e. start is 0)
    if request.path.split('/')[-1] == 'search' and start == 0:
        if params.contextual_filter.metagenome_only:
            event = 'otu_sample_search_metagenome'
        else:
            event = 'otu_sample_search'

        track(request, event, search_params_track_args(params))

    return JsonResponse({
        'data': [map_result(row) for row in results],
        'rowsCount': result_count,
    })

@require_oauth
@require_GET
def otu_export(request):
    """
    this view takes:
     - contextual filters
     - taxonomic filters
    produces a Zip file containing:
      - an CSV of all the contextual data samples matching the query
      - an CSV of all the OTUs matching the query, with counts against Sample IDs
    """
    timestamp = make_timestamp()
    params, errors = param_to_filters(request.GET['q'])
    only_contextual = request.GET['only_contextual']

    # many endpoints make use of this, so determine the purpose
    if only_contextual == 't':
        if params.contextual_filter.metagenome_only:
            event = 'otu_export_CSV_only_contextual_metagenome'
        else:
            event = 'otu_export_CSV_only_contextual'
    else:
        event = 'otu_export_CSV'

    track(request, event, search_params_track_args(params))

    zf = tabular_zip_file_generator(params, only_contextual)
    response = StreamingHttpResponse(zf, content_type='application/zip')
    filename = params.filename(timestamp, '-csv.zip')
    response['Content-Disposition'] = 'attachment; filename="%s"' % filename

    return response

@require_oauth
@require_GET
def otu_biom_export(request):
    timestamp = make_timestamp()
    params, errors = param_to_filters(request.GET['q'])

    track(request, 'otu_export_BIOM', search_params_track_args(params))

    zf = biom_zip_file_generator(params, timestamp)
    response = StreamingHttpResponse(zf, content_type='application/zip')
    filename = params.filename(timestamp, '.biom.zip')
    response['Content-Disposition'] = 'attachment; filename="%s"' % filename

    return response

@require_oauth
@require_POST
def krona_request(request):
    params, errors = param_to_filters(request.POST['query'])

    sample_id = request.POST["sample_id"].strip('"')
    if not sample_id:
        return JsonResponse({ "error": "sample_id is required as param" }, status=400)

    krona = KronaPlot(params, sample_id)
    html, krona_params_hash = krona.produce_krona_html()

    track(request, "otu_krona_plot_request", krona_params_hash)

    return JsonResponse({ "sample_id": sample_id, "html": html })


## Taxonomy search ##

@require_oauth
@require_GET
def taxonomy_search(request):
    """
    private API: given taxonomy constraints, return the possible options
    """

    selected_amplicon = json.loads(request.GET['selected_amplicon'])
    taxonomy_search_string = json.loads(request.GET['taxonomy_search_string'])

    if not taxonomy_search_string:
        return JsonResponse({
            'error': 'No search string',
            'results': [],
        })

    track(request, 'otu_taxonomy_search', { 'taxonomy_search_string': taxonomy_search_string })

    with TaxonomyOptions() as options:
        results = options.search(selected_amplicon, taxonomy_search_string)
        serialised_results = [serialise_taxa_search_result(result) for result in results]

    return JsonResponse({
        'results': serialised_results,
    })

def serialise_taxa_search_result(result):
    return {
        'taxonomy': result[0].to_dict(),
    }


## Graphs ##

@require_oauth
@require_POST
def contextual_graph_fields(request, contextual_filtering=True):
    additional_headers = selected_contextual_filters(request.POST['otu_query'], contextual_filtering=contextual_filtering)
    all_headers = ['id', 'am_environment_id', 'vegetation_type_id', 'env_broad_scale_id', 'env_local_scale_id', 'ph',
                   'organic_carbon', 'nitrate_nitrogen', 'ammonium_nitrogen_wt', 'phosphorus_colwell', 'sample_type_id',
                   'temp', 'nitrate_nitrite', 'nitrite', 'chlorophyll_ctd', 'salinity', 'silicate'] + additional_headers
    params, errors = param_to_filters(request.POST['otu_query'], contextual_filtering=contextual_filtering)

    if errors:
        return JsonResponse({
            'errors': [str(t) for t in errors],
            'graphdata': {}
        })

    # Note: this is in here rather than taxonomy_graph_fields for no particular reason
    track(request, 'otu_interactive_graph_search', search_params_track_args(params))

    graph_results = {}
    sample_results = {}

    with SampleQuery(params) as query:
        results = query.matching_sample_graph_data(all_headers)

    if results:
        ndata = np.array(results)
        tdata = np.array(results).T
        for i, h in enumerate(all_headers):
            column = SampleContext.__table__.columns[h]
            # skip sentinel values but not for ontologies, strings etc.
            skip_sentinels = isinstance(column.type, (Integer, Float)) and not column.foreign_keys
            cleaned_data = [x for x in tdata[i]
                            if (x != None and not
                            (skip_sentinels and math.isclose(x, settings.BPAOTU_MISSING_VALUE_SENTINEL)))]
            graph_results[h] = [xy.tolist() for xy in np.unique(cleaned_data, return_counts=True)]

        for x in ndata:
            sample_id_column = all_headers.index('id')
            sample_id = x[sample_id_column]
            sample_data = dict(zip(all_headers, x.tolist()))
            sample_results[sample_id] = sample_data

    return JsonResponse({
        'graphdata': graph_results,
        'sampledata': sample_results,
    })

@require_oauth
@require_POST
def taxonomy_graph_fields(request, contextual_filtering=True):
    # Exclude environment field of contextual_filters
    am_environment_selected = None
    otu_query = request.POST['otu_query']
    otu_query_dict = json.loads(otu_query)
    if(otu_query_dict.get('contextual_filters') and otu_query_dict.get('contextual_filters').get('environment')):
        am_environment_selected = otu_query_dict['contextual_filters']['environment']
        otu_query_dict['contextual_filters']['environment'] = None
        otu_query = json.dumps(otu_query_dict)

    params_all, errors_all = param_to_filters(otu_query, contextual_filtering=False)
    if errors_all:
        return JsonResponse({
            'errors': [str(t) for t in errors_all],
            'graphdata': {}
        })

    with SampleQuery(params_all) as query:
        results_all = query.matching_taxonomy_graph_data()

    params_selected, errors_selected = param_to_filters(request.POST['otu_query'], contextual_filtering=contextual_filtering)
    if errors_selected:
        return JsonResponse({
            'errors': [str(t) for t in errors_selected],
            'graphdata': {}
        })

    with SampleQuery(params_selected) as query:
        results_selected = query.matching_taxonomy_graph_data()

    df_results_all = pd.DataFrame(results_all, columns=['amplicon', 'taxonomy', 'am_environment', 'traits', 'sum'])
    df_results_selected = pd.DataFrame(results_selected, columns=['amplicon', 'taxonomy', 'am_environment', 'traits', 'sum'])
    taxonomy_results = dict(df_results_selected.groupby('taxonomy').agg({'sum': ['sum']}).itertuples(index=True, name=None))
    amplicon_results = dict(df_results_selected.groupby('amplicon').agg({'sum': ['sum']}).itertuples(index=True, name=None))

    df_traits = df_results_selected.explode('traits')
    df_traits_group = df_traits.groupby('traits')
    traits_results = dict(df_traits_group.agg({'sum': ['sum']}).itertuples(index=True, name=None))

    am_environment_results_all = []
    for taxonomy_am_environment, sum in df_results_all.groupby(['taxonomy']).agg({'sum': ['sum']}).itertuples(index=True, name=None):
        am_environment_results_all.append([taxonomy_am_environment, sum])

    am_environment_results = {}
    if am_environment_selected and am_environment_selected.get('value', None):
        df_results_all = df_results_all.query('am_environment == @am_environment_selected.get("value", None)')
    for taxonomy_am_environment, sum in df_results_all.groupby(['am_environment', 'taxonomy']).agg({'sum': ['sum']}).itertuples(index=True, name=None):
        if am_environment_results.get(taxonomy_am_environment[0]):
            am_environment_results[taxonomy_am_environment[0]].append([taxonomy_am_environment[1], sum])
        else:
            am_environment_results[taxonomy_am_environment[0]] = [[taxonomy_am_environment[1], sum]]

    am_environment_results_selected = {}
    for taxonomy_am_environment, sum in df_results_selected.groupby(['am_environment', 'taxonomy']).agg({'sum': ['sum']}).itertuples(index=True, name=None):
        if am_environment_results_selected.get(taxonomy_am_environment[0]):
            am_environment_results_selected[taxonomy_am_environment[0]].append([taxonomy_am_environment[1], sum])
        else:
            am_environment_results_selected[taxonomy_am_environment[0]] = [[taxonomy_am_environment[1], sum]]

    am_environment_results_non_selected = {}
    for taxonomy_am_environment in am_environment_results:
        if am_environment_results_selected.get(taxonomy_am_environment):
            tlist = []
            for taxa in am_environment_results.get(taxonomy_am_environment):
                for taxa_selected in am_environment_results_selected.get(taxonomy_am_environment):
                    if taxa[0] == taxa_selected[0]:
                        tlist.append([taxa[0], taxa[1]-taxa_selected[1]])
            if am_environment_results_non_selected.get(taxonomy_am_environment):
                am_environment_results_non_selected[taxonomy_am_environment].append(tlist)
            else:
                am_environment_results_non_selected[taxonomy_am_environment] = tlist
        else:
            am_environment_results_non_selected[taxonomy_am_environment] = am_environment_results[taxonomy_am_environment]

    # Traits calculations
    traits_df_results_all = df_results_all.explode('traits')
    traits_am_environment_results_all = []
    for traits_am_environment, sum in traits_df_results_all.groupby(['traits']).agg({'sum': ['sum']}).itertuples(index=True, name=None):
        traits_am_environment_results_all.append([traits_am_environment, sum])

    traits_am_environment_results = {}
    if am_environment_selected and am_environment_selected.get('value', None):
        traits_df_results_all = traits_df_results_all.query('am_environment == @am_environment_selected.get("value", None)')
    for traits_am_environment, sum in traits_df_results_all.groupby(['am_environment', 'traits']).agg({'sum': ['sum']}).itertuples(index=True, name=None):
        if traits_am_environment_results.get(traits_am_environment[0]):
            traits_am_environment_results[traits_am_environment[0]].append([traits_am_environment[1], sum])
        else:
            traits_am_environment_results[traits_am_environment[0]] = [[traits_am_environment[1], sum]]

    df_results_selected = df_results_selected.explode("traits")
    traits_am_environment_results_selected = {}
    for traits_am_environment, sum in df_results_selected.groupby(['am_environment', 'traits']).agg({'sum': ['sum']}).itertuples(index=True, name=None):
        if traits_am_environment_results_selected.get(traits_am_environment[0]):
            traits_am_environment_results_selected[traits_am_environment[0]].append([traits_am_environment[1], sum])
        else:
            traits_am_environment_results_selected[traits_am_environment[0]] = [[traits_am_environment[1], sum]]

    traits_am_environment_results_non_selected = {}
    for traits_am_environment in traits_am_environment_results:
        if traits_am_environment_results_selected.get(traits_am_environment):
            tlist = []
            for trait in traits_am_environment_results.get(traits_am_environment):
                for trait_selected in traits_am_environment_results_selected.get(traits_am_environment):
                    if trait[0] == trait_selected[0]:
                        tlist.append([trait[0], trait[1]-trait_selected[1]])
            if traits_am_environment_results_non_selected.get(traits_am_environment):
                traits_am_environment_results_non_selected[traits_am_environment].append(tlist)
            else:
                traits_am_environment_results_non_selected[traits_am_environment] = tlist
        else:
            traits_am_environment_results_non_selected[traits_am_environment] = traits_am_environment_results[traits_am_environment]

    return JsonResponse({
        'graphdata': {
            "traits": traits_results,
            "amplicon": amplicon_results,
            "taxonomy": taxonomy_results,
            "am_environment_all": am_environment_results_all,
            "am_environment": am_environment_results,
            "am_environment_selected": am_environment_results_selected,
            "am_environment_non_selected": am_environment_results_non_selected,
            "traits_am_environment_all": traits_am_environment_results_all,
            "traits_am_environment": traits_am_environment_results,
            "traits_am_environment_selected": traits_am_environment_results_selected,
            "traits_am_environment_non_selected": traits_am_environment_results_non_selected
        }
    })


## Galaxy ##

def do_on_galaxy(galaxy_action):
    @wraps(galaxy_action)
    def galaxy_wrapper_view(request):
        try:
            ckan_data = request.ckan_data

            email = ckan_data.get('email')
            if not email:
                raise OTUError("Could not retrieve user's email")

            params, errors = param_to_filters(request.POST['query'])

            if errors:
                raise OTUError(*errors)

            submission_id, user_created = galaxy_action(request, email)

            return JsonResponse({
                'success': True,
                'submission_id': submission_id,
                'user_created': user_created,
            })
        except OTUError as exc:
            logger.exception('Error in submit to Galaxy')
            return JsonResponse({
                'success': False,
                'errors': exc.errors,
            })

    return galaxy_wrapper_view


@require_oauth
@require_POST
@do_on_galaxy
def submit_to_galaxy(request, email):
    '''Submits the search results as a biom file into a new history in Galaxy.'''
    user_created = galaxy_ensure_user(email)
    submission_id = tasks.submit_to_galaxy.delay(email, request.POST['query'])

    track(request, "otu_submit_to_galaxy", submission_id)

    return submission_id, user_created


@require_oauth
@require_POST
@do_on_galaxy
def execute_workflow_on_galaxy(request, email):
    user_created = galaxy_ensure_user(email)
    workflow_id = get_krona_workflow(email)
    submission_id = tasks.execute_workflow_on_galaxy(email, request.POST['query'], workflow_id)

    track(request, "otu_execute_workflow_on_galaxy", submission_id)
    
    return submission_id, user_created


@require_oauth
@require_GET
def galaxy_submission(request):
    submission_id = request.GET['submission_id']
    submission = Submission(submission_id)

    if not submission.history_id or not submission.file_id:
        state = 'pending'
    else:
        state = submission.upload_state

    return JsonResponse({
        'success': True,
        'submission': {
            'id': submission_id,
            'history_id': submission.history_id,
            'file_id': submission.file_id,
            'state': state,
        }
    })


## Control endpoints for background tasks ##

@require_oauth
@require_POST
def submit_otuexport(request):
    try:
        params, errors = param_to_filters(request.POST['query'])
        if errors:
            raise OTUError(*errors)

        # we pass the query and not the params to avoid serialising the params to json
        query = request.POST.get('query')
        umap_params_string = request.POST.get('umap_params', "{}")

        # because the initial submit task call has to be with delay we need to create the Submission id here
        # the submit task will create the Submission in cache and start the rest of the task
        submission_id = str(uuid.uuid4())
        result = tasks.submit_otuexport.delay(submission_id, query)

        track(request, 'otu_otuexport', search_params_track_args(params))

        return JsonResponse({
            'success': True,
            'submission_id': submission_id,
        })
    except OTUError as exc:
        logger.exception('Error in submit to sample otuexport')
        logger.exception(exc)
        return JsonResponse({
            'success': False,
            'errors': [str(t) for t in exc.errors],
        })

@require_oauth
@require_POST
def cancel_otuexport(request):
    try:
        body_unicode = request.body.decode('utf-8')
        body_data = json.loads(body_unicode)
        submission_id = body_data['submissionId']

        result = tasks.cancel_otuexport(submission_id)

        if result:
            return JsonResponse({
                'success': True,
                'submission_id': submission_id,
                'cancelled': True,
            })
        else:
            return JsonResponse({
                'success': False,
                'submission_id': submission_id,
                'cancelled': False,
            })
    except OTUError as exc:
        logger.exception('Error in cancel sample otuexport')
        logger.exception(exc)
        return JsonResponse({
            'success': False,
            'cancelled': False,
            'errors': exc.errors,
        })

@require_oauth
@require_GET
def otuexport_submission(request):
    submission_id = request.GET['submission_id']
    submission = Submission(submission_id)
    state = submission.status
    # empty until the setup task has run; timestamps_relative handles that, json.loads doesn't
    timestamps = timestamps_relative(submission.timestamps)

    task_found = is_submission_task_active(submission_id)

    response = {
        'success': True,
        'mem_usage': mem_usage_obj(),
        'submission': {
            'id': submission_id,
            'state': state,
            'task_found': task_found,
            'timestamps': timestamps,
            'duration': None,
            'result_url': submission.result_url,
        }
    }

    if state == 'complete':
        try:
            duration = timestamps_duration(timestamps)
            response['submission']['duration'] = duration

            logger.debug(f"duration: {duration}")
            logger.debug(f"timestamps: {timestamps}")
        except Exception as e:
            logger.warning("Could not calculate duration of sample otuexport; %s" % getattr(e, 'message', repr(e)))

        tasks.cleanup_otuexport(submission_id)

        # determine the full download url here while we have access to the request
        full_url = request.build_absolute_uri(submission.result_url)
        user_email = request.ckan_data['email']
        tasks.notify_otuexport.delay(submission_id, full_url, user_email)

        track(request, 'otu_otuexport_complete')

    elif state == 'error':
        response['submission']['error'] = submission.error
        tasks.cleanup_otuexport(submission_id)

    elif state in (None, '', 'init'):
        # Queued or between the setup and run tasks: no worker holds the task yet, so it
        # won't show up as active. Keep polling until the run task sets 'processing'.
        response['submission']['state'] = 'init'

    elif task_found is False:
        response['submission']['state'] = 'error'
        response['submission']['error'] = 'Server-side error. It is possible that the result set is too large! Please run a search with fewer samples.'
        tasks.cleanup_otuexport(submission_id)

    else:
        # still ongoing
        pass

    return JsonResponse(response)


@require_oauth
@require_POST
def submit_blast(request):
    try:
        query = request.POST['query']
        params, errors = param_to_filters(query)
        if errors:
            raise OTUError(*errors)

        search_string = normalise_blast_search_string(request.POST['search_string'])
        blast_params_string = request.POST['blast_params']

        submission_id = str(uuid.uuid4())
        result = tasks.submit_blast.delay(submission_id, query, search_string, blast_params_string)

        track(request, 'otu_blast_search', { 'blast_params': json.loads(blast_params_string) })

        return JsonResponse({
            'success': True,
            'submission_id': submission_id,
        })
    except OTUError as exc:
        logger.exception('Error in submit BLAST')
        logger.exception(exc)
        return JsonResponse({
            'success': False,
            'errors': exc.errors,
        })

@require_oauth
@require_POST
def cancel_blast(request):
    try:
        body_unicode = request.body.decode('utf-8')
        body_data = json.loads(body_unicode)
        submission_id = body_data['submissionId']

        result = tasks.cancel_blast(submission_id)

        if result:
            return JsonResponse({
                'success': True,
                'submission_id': submission_id,
                'cancelled': True,
            })
        else:
            return JsonResponse({
                'success': False,
                'submission_id': submission_id,
                'cancelled': False,
            })
    except OTUError as exc:
        logger.exception('Error in cancel BLAST search')
        logger.exception(exc)
        return JsonResponse({
            'success': False,
            'cancelled': False,
            'errors': exc.errors,
        })

@require_oauth
@require_GET
def blast_submission(request):
    submission_id = request.GET['submission_id']
    submission = Submission(submission_id)
    state = submission.status
    timestamps = timestamps_relative(submission.timestamps)

    response = {
        'success': True,
        'submission': {
            'id': submission_id,
            'state': state,
            'duration': None,
            'timestamps': timestamps,
            'row_count': submission.row_count,
            'result_url': submission.result_url,
            'image_contents': submission.image_contents,
        }
    }

    if state == 'complete':
        try:
            duration = timestamps_duration(timestamps)
            response['submission']['duration'] = duration
            logger.debug(f"duration: {duration}")
            logger.debug(f"timestamps: {timestamps}")
        except Exception as e:
            logger.warning("Could not calculate duration of BLAST search; %s" % getattr(e, 'message', repr(e)))

        tasks.cleanup_blast(submission_id)
        
        track(request, 'otu_blast_search_complete')

    elif state == 'error':
        response['submission']['error'] = submission.error
        tasks.cleanup_blast(submission_id)

    else:
        # still ongoing
        pass

    return JsonResponse(response)


def validate_umap_params(umap_params_string):
    """Reject values that would make the comparison tasks fail, as the reason wouldn't reach the user"""
    try:
        umap_params = json.loads(umap_params_string)
        min_dist = float(umap_params['min_dist'])
        n_neighbors = int(umap_params['n_neighbors'])
        spread = float(umap_params['spread'])
    except (KeyError, TypeError, ValueError, OverflowError):
        raise OTUError('Invalid UMAP parameters: min_dist and spread must be numbers, n_neighbors a whole number')

    errors = []
    if n_neighbors < 2:
        errors.append('n_neighbors must be at least 2')
    if not (math.isfinite(spread) and spread > 0):
        errors.append('spread must be greater than 0')
    elif not 0 <= min_dist <= spread:
        errors.append('min_dist must be between 0 and spread')
    if errors:
        raise OTUError(*errors)


@require_oauth
@require_POST
def submit_comparison(request):
    try:
        params, errors = param_to_filters(request.POST['query'])
        if errors:
            raise OTUError(*errors)

        # POST params
        # - pass the query string and not the computed params to avoid serialising the params to json
        # - if a submission_id is passed, then this means that this is a resubmission to calculate with new umap_params
        query = request.POST.get('query')
        umap_params_string = request.POST.get('umap_params', "{}")
        validate_umap_params(umap_params_string)
        submission_id = request.POST.get('submission_id')

        # new submission
        # because the initial submit task call has to be with delay we need to create the Submission id here
        # the submit task will create the Submission in cache and start the rest of the task
        if not submission_id:
            submission_id = str(uuid.uuid4())
            submission = Submission.create(submission_id)
            task = tasks.submit_sample_comparison
            track_event = 'otu_sample_comparison'

        # resubmission with changed params
        # reset here and not only in the task: until a worker picks it up, polling would still
        # see the previous run's 'complete' and show its results as the new ones
        else:
            submission = Submission(submission_id)
            submission.reset()
            submission.status = 'reload'
            task = tasks.submit_sample_comparison_params_changed
            track_event = 'otu_sample_comparison_changed_params'

        # record which run is the latest, so that tasks left over from an earlier one stop
        run_id = str(uuid.uuid4())
        submission.run_id = run_id
        task.apply_async((submission_id, query, umap_params_string), task_id=run_id)

        track(request, track_event, search_params_track_args(params))

        return JsonResponse({
            'success': True,
            'submission_id': submission_id,
        })
    except ValueError as exc:
        logger.exception('Error in submit to sample comparison')
        logger.exception(exc)
        return JsonResponse({
            'success': False,
            'errors': [str(t) for t in exc.errors],
        })
    except OTUError as exc:
        logger.exception('Error in submit to sample comparison')
        logger.exception(exc)
        return JsonResponse({
            'success': False,
            'errors': [str(t) for t in exc.errors],
        })

@require_oauth
@require_POST
def cancel_comparison(request):
    try:
        body_unicode = request.body.decode('utf-8')
        body_data = json.loads(body_unicode)
        submission_id = body_data['submissionId']

        result = tasks.cancel_sample_comparison(submission_id)

        if result:
            return JsonResponse({
                'success': True,
                'submission_id': submission_id,
                'cancelled': True,
            })
        else:
            return JsonResponse({
                'success': False,
                'submission_id': submission_id,
                'cancelled': False,
            })
    except OTUError as exc:
        logger.exception('Error in cancel sample comparison')
        logger.exception(exc)
        return JsonResponse({
            'success': False,
            'cancelled': False,
            'errors': exc.errors,
        })

@require_oauth
@require_POST
def clear_comparison(request):
    try:
        body_unicode = request.body.decode('utf-8')
        body_data = json.loads(body_unicode)
        submission_id = body_data['submissionId']

        result = tasks.cleanup_sample_comparison(submission_id)

        if result:
            return JsonResponse({
                'success': True,
                'submission_id': submission_id,
                'cancelled': True,
            })
        else:
            return JsonResponse({
                'success': False,
                'submission_id': submission_id,
                'cancelled': False,
            })
    except OTUError as exc:
        logger.exception('Error in clear sample comparison')
        logger.exception(exc)
        return JsonResponse({
            'success': False,
            'cancelled': False,
            'errors': exc.errors,
        })

@require_oauth
@require_GET
def comparison_submission(request):
    submission_id = request.GET['submission_id']
    submission = Submission(submission_id)
    state = submission.status
    timestamps = timestamps_relative(submission.timestamps)

    task_found = is_submission_task_active(submission_id)

    results = { 'ordination': {}, 'contextual': {} }
    response = {
        'success': True,
        'mem_usage': mem_usage_obj(),
        'submission': {
            'id': submission_id,
            'state': state,
            'task_found': task_found,
            'timestamps': timestamps,
            'duration': None,
            'results': results,
        }
    }

    if state == 'complete':
        try:
            duration = timestamps_duration(timestamps)
            response['submission']['duration'] = duration

            logger.debug(f"duration: {duration}")
            logger.debug(f"timestamps: {timestamps}")
        except Exception as e:
            logger.warning("Could not calculate duration of sample comparison; %s" % getattr(e, 'message', repr(e)))

        try:
            results_files = json.loads(submission.results_files)
            results = {
                'ordination': json.load(open(results_files['ordination_file'])),
                'contextual': json.load(open(results_files['contextual_file'])),
            }

            response['submission']['results'] = results
        except Exception as e:
            logger.error(f"Could not load result files for submission {submission_id}: {e}")

        ## dont clean up here, move to an endpoint triggered by clicking the X
        # tasks.cleanup_sample_comparison(submission_id)
        
        track(request, "otu_sample_comparison_complete")

    elif state in (None, '', 'init') or (state == 'reload' and not timestamps):
        # Queued or between two tasks: no worker holds the task yet, so it won't show up as active.
        # 'reload' is also set while a rerun is working, but by then it has timestamps.
        response['submission']['state'] = state or 'init'

    elif state == 'error':
        response['submission']['error'] = submission.error
        tasks.cleanup_sample_comparison(submission_id)

    elif task_found is False:
        error = submission.error or (
            'Server-side error. It is possible that the result set is too large! Please run a search with fewer samples.'
        )

        response['submission']['state'] = 'error'
        response['submission']['error'] = error
        tasks.cleanup_sample_comparison(submission_id)

    else:
        # still ongoing
        pass


    return JsonResponse(response)


## Misc endpoints for background tasks ##

@require_oauth
@require_POST
def otu_search_blast_otus(request):
    params, errors = param_to_filters(request.POST['otu_query'], contextual_filtering=True)
    if errors:
        return JsonResponse({
            'errors': [str(e) for e in errors],
            'rowsCount': 0,
        })

    with SampleQuery(params) as query:
        result_count = query.count_matching_sample_headers()

    return JsonResponse({
        'rowsCount': result_count,
    })

@require_oauth
@require_GET
def comparison_download_distance_matrices(request):
    submission_id = request.GET['submission_id']

    track(request, "otu_sample_comparison_download")

    zf = comparison_zip_file_generator(submission_id)
    response = StreamingHttpResponse(zf, content_type='application/zip')
    filename = f"distance-matrices-{submission_id}.zip"
    response['Content-Disposition'] = 'attachment; filename="%s"' % filename

    return response


# --------------------------------------------------------------------------- #
# Metagenome tab ------------------------------------------------------------ #
# --------------------------------------------------------------------------- #

@require_oauth
@require_POST
def metagenome_search(request):
    """Returns list of Sample IDs for search params when opening Metagenome data request modal"""
    try:
        params, errors = param_to_filters(request.POST.get('otu_query'))
        if errors:
            raise OTUError(*errors)
        with SampleQuery(params) as query:
            sample_ids = [r[0] for r in query.matching_samples(SampleContext.id)]
            sample_ids.sort(key=lambda v: (0, int(v)) if v.isdecimal() else (1, v))
        return JsonResponse(dict(sample_ids=sample_ids))
    except Exception as e:
        logger.critical("Error in metagenome_search", exc_info=True)
        return HttpResponseServerError(str(e), content_type="text/plain")

@require_oauth
@require_POST
def metagenome_request(request):
    """
    Submits a request for the specified file types for the given list of Sample IDS
    Sends an email to the user confirming the request, and an email to the team with the details of the request
    """
    try:
        sample_ids = json.loads(request.POST['sample_ids'])
        file_types = json.loads(request.POST['selected_files'])
        user_email = request.ckan_data.get('email')
        to_email = settings.METAGENOME_REQUEST_EMAIL

        mg_request = MetagenomeRequest.objects.create(
            sample_ids='\n'.join(sample_ids),
            file_types='\n'.join(file_types),
            email=user_email)
        request_id = mg_request.id
        template_vars = dict(
            user_email=user_email,
            file_types=file_types,
            timestamp=mg_request.created,
            selected_samples=sample_ids,
            request_id=request_id
        )

        track(request, 'otu_request_metagenome_files')

        template = loader.get_template('mg-ack-email.txt')
        body = template.render(template_vars, request)
        send_email(
            "[MG#{}] Australian Microbiome: Metagenome data request received".format(request_id),
            body,
            user_email)

        template = loader.get_template('mg-request-email.txt')
        body = template.render(template_vars, request)
        send_email(
            "[MG#{}] Australian Microbiome: Metagenome data request".format(request_id),
            body,
            to_email)

        return JsonResponse({
            'request_id': request_id,
            'timestamp': mg_request.created,
            'contact': to_email
            })

    except Exception as e:
        logger.critical("Error in metagenome_request", exc_info=True)
        return HttpResponseServerError(str(e), content_type="text/plain")


# --------------------------------------------------------------------------- #
# Contextual tab ------------------------------------------------------------ #
# --------------------------------------------------------------------------- #

@require_oauth
@require_POST
def required_table_headers(request):
    """
    Returns the requested page of contextual data.
    Called whenever the search table columns, page, or numbers of rows is changed.
    """
    return otu_search(request, contextual_filtering=False)

@require_oauth
@require_GET
def contextual_csv_download_endpoint(request):
    data = request.GET.get('otu_query')

    additional_headers = json.loads(request.GET.get('columns', '[]'))
    all_headers = ['sample_id', 'environment'] + additional_headers

    sorting = _parse_table_sorting(json.loads(request.GET.get('sorting', '[]')), all_headers)

    params, errors = param_to_filters(data, contextual_filtering=False)
    with SampleQuery(params) as query:
        results = query.matching_sample_headers(additional_headers, sorting)

    header = ['sample_id', 'bpa_project'] + additional_headers

    track(request, 'otu_export_contextual_CSV', { 'columns': sorted(additional_headers) })

    file_buffer = io.StringIO()
    csv_writer = csv.writer(file_buffer)

    def read_and_flush():
        data = file_buffer.getvalue()
        file_buffer.seek(0)
        file_buffer.truncate()
        return data

    def yield_csv_function():
        csv_writer.writerow(header)
        yield read_and_flush()

        for r in results:
            row = []
            row.append(r)

            csv_writer.writerow(r)
            yield read_and_flush()

    response = StreamingHttpResponse(yield_csv_function(), content_type="text/csv")
    response['Content-Disposition'] = 'attachment; filename="contextual_data.csv"'

    return response


# --------------------------------------------------------------------------- #
# MAGs tab ------------------------------------------------------------------ #
# --------------------------------------------------------------------------- #

@require_oauth
@require_GET
def mags(request):
    """
    private API: return all MAGs from the database
    """

    # TEMP: add the derived column until we have a unique bin_id column
    MAG_HEADERS = [c.name for c in MAG.__table__.columns]

    filtering_param = json.loads(request.GET.get('filtering', '[]'))
    sorting_param = json.loads(request.GET.get('sorting', '[]'))

    # if mag_id param is provided then add that to base filter
    # (so that it comes up in a page refresh with url params)
    mag_id = request.GET.get("magId")
    if mag_id:
        mag_id_param = { "id": "mag_id", "value": mag_id }
        filtering_param.append(mag_id_param)

    start = _int_get_param(request, 'start')
    length = _int_get_param(request, 'length')
    filtering = _parse_table_filtering(filtering_param, MAG_HEADERS)
    sorting = _parse_table_sorting(sorting_param, MAG_HEADERS)

    with MagQuery() as query:
        total_count = query.count(filtering)
        results = query.records(filtering, sorting, start, length)

    def map_result(row):
        d = dict(zip(MAG_HEADERS, row))
        sample_id = d.get("sample_id")
        ncbi_biosample = ncbi_am_id_dict.get(sample_id)

        # add ncbi biosample
        omdb_key = f"BPAM22-1_{ncbi_biosample}_METAG"
        omdb_genomes = omdb_dict.get(omdb_key, [])

        d["biosample"] = ncbi_biosample
        d["omdb_count"] = len(omdb_genomes)

        return d

    return JsonResponse({
        'data': [map_result(row) for row in results],
        'rowsCount': total_count,
    })


MAGS_BASE_DIR = Path(settings.MAGS_BASE_DIR)
MAG_FILE_TYPE_EXTENSION_MAP = {
    "antismash": "-antismash.zip",
    "cog": ".cog.gz",
    "fa": ".contigs.fa.gz",
    "gff": ".gff.gz",
    "gtdbtk": "_gtdbtk.summary.tsv.gz",
    "kegg": ".kegg.gz",
    "orf.faa": ".orf.faa.gz",
    "orf.fa": ".orf.fa.gz",
    "orftable": ".orftable.gz",
    "pfam": ".pfam.gz",
}

def is_safe_mag_id(mag_id):
    """
    A MAG ID is used as a directory and file name under MAGS_BASE_DIR, so it must be
    a single plain path component: no separators, no leading dot (rejects '.' and '..'),
    no control characters, and nothing that would need quoting in a header or URL.
    """
    return bool(re.fullmatch(r"[A-Za-z0-9_\-][A-Za-z0-9_.\-]*", mag_id)) and len(mag_id) <= 255


@require_oauth
@require_GET
def download_mag(request):
    mag_id = request.GET.get('magId', '')
    download_type = request.GET.get('downloadType', '')

    if not mag_id or not download_type:
        raise Http404()

    ext = MAG_FILE_TYPE_EXTENSION_MAP.get(download_type)
    if not ext:
        raise Http404("Unexpected file type")

    if not is_safe_mag_id(mag_id):
        logger.warning("Rejected MAG download with invalid magId %r", mag_id)
        raise Http404()

    mag_filename = f"{mag_id}{ext}"

    # Belt and braces: the resolved path must still be inside MAGS_BASE_DIR
    # This is dependent on MAGS_BASE_DIR being mounted as a volume for docker to see
    base_dir = MAGS_BASE_DIR.resolve()
    file_path = (MAGS_BASE_DIR / mag_id / mag_filename).resolve()
    if not file_path.is_relative_to(base_dir):
        logger.warning("Rejected MAG download outside base dir for magId %r", mag_id)
        raise Http404()

    if not file_path.is_file():
        # This will open a new window with an error page (so that redux state on frontend is not lost)
        logger.warning("MAG file does not exist: %s", file_path)
        query = urlencode({"magId": mag_id, "downloadType": download_type})
        return redirect(f"/mags/download_error?{query}")

    response = HttpResponse()
    response["Content-Disposition"] = f'attachment; filename="{mag_filename}"'
    response["X-Accel-Redirect"] = f"/protected/{mag_id}/{mag_filename}"

    return response


@require_oauth
@require_GET
def download_auth(request):
    """
    Subrequest target for nginx auth_request on the /download/ file aliases.
    Returns 204 for an authenticated user; require_oauth returns 403 otherwise.
    """
    return HttpResponse(status=204)

@require_oauth
@require_GET
def mags_sample_count(request):
    sample_id = request.GET.get('sample_id')

    if not sample_id:
        raise Http404()

    with MagQuery() as query:
        total_count = (
            query._session
            .query(MAG)
            .filter(MAG.sample_id == sample_id)
            .count()
        )

    return JsonResponse({ 'sample_id': sample_id, 'sample_mags_count': total_count })


def mags_available():
    """Boot-time check if there are any MAGs in the database"""

    try:
        with MagQuery() as query:
            return query.exists()
    except Exception as e:
        logger.error(f"Error running mags_available", exc_info=True)
        return False


# --------------------------------------------------------------------------- #
# Map tab ------------------------------------------------------------------- #
# --------------------------------------------------------------------------- #

# also used for Interactive Map Search and MAGs Inspect
@require_oauth
@require_POST
def otu_search_sample_sites(request):
    params, errors = param_to_filters(request.POST['otu_query'])
    if errors:
        return JsonResponse({
            'errors': [str(e) for e in errors],
            'data': [],
            'sample_otus': []
        })

    data, sample_otus = spatial_query(params)

    skip_site_images = request.POST.get('skip_site_images') == "1"
    if not skip_site_images:
        site_image_lookup_table = get_site_image_lookup_table()
        for d in data:
            key = (str(d['latitude']), str(d['longitude']))
            d['site_images'] = site_image_lookup_table.get(key)

    track(request, 'otu_interactive_map_search', search_params_track_args(params))

    return JsonResponse({ 'data': data, 'sample_otus': sample_otus })


# --------------------------------------------------------------------------- #
# Misc Endpoints ------------------------------------------------------------ #
# --------------------------------------------------------------------------- #

# require_oauth must be outermost so that cached responses are also behind auth
@require_oauth
@require_GET
@cache_page(CACHE_1DAY, cache="image_results")
def site_image_thumbnail(request, package_id, resource_id):
    '''
    Return specified cached image or fetch image from ckan and resize before caching and returning.
    '''

    buf, content_type = fetch_image(package_id, resource_id)

    if buf is None:
        return HttpResponse(status=204)
    else:
        return HttpResponse(buf.getvalue(), content_type=content_type)

# Ingest log is intentionally public (no require_oauth): it only shows ingest file
# stats and excluded sample IDs, and is useful to share without signing in.
@require_GET
def otu_log(request):
    template = loader.get_template('bpaotu/otu_log.html')
    missing = {}
    with MetadataInfo() as info:
        for obj in info.excluded_samples():
            missing[obj.reason] = sorted(obj.samples)
        import_meta = info.import_metadata()
        context = {
            'ckan_base_url': settings.CKAN_SERVER['base_url'],
            'files': sorted(info.file_logs(), key=lambda x: x.filename),
            'ontology_errors': sorted(info.ontology_errors(), key=lambda x: x.ontology_name),
            'metadata': import_meta,
            'pdf': request.GET.get('pdf')
        }
        context.update(missing)
    html = template.render(context, request)
    if request.GET.get("pdf"):
        result = BytesIO()
        pdf = pisa.pisaDocument(BytesIO(html.encode("ISO-8859-1")), result)
        if not pdf.err:
            response = HttpResponse(result.getvalue(), content_type='application/pdf')
            filename = "out_log_%s.pdf" %(str(import_meta.revision_date))
            content = "inline; filename=%s" %(filename)
            download = request.GET.get("download")
            if download:
                content = "attachment; filename=%s" %(filename)
            response['Content-Disposition'] = content
    else:
        response = HttpResponse(html)
    return response

@require_GET
def otu_log_download(request):
    missing = {}
    with MetadataInfo() as info:
        for obj in info.excluded_samples():
            missing[obj.reason] = sorted(obj.samples)
        metadata = info.import_metadata()
        file_logs = []
        for file in sorted(info.file_logs(), key=lambda x: x.filename):
            file_log = {
                'File name': file.filename,
                'File type': file.file_type,
                'File size': file.file_size,
                'Rows imported': file.rows_imported,
                'Rows skipped': file.rows_skipped
            }
            file_logs.append(file_log)
        context = {
            'ckan_base_url': settings.CKAN_SERVER['base_url'],
            'files': file_logs,
            'ontology_errors': sorted(info.ontology_errors(), key=lambda x: x.ontology_name),
            'metadata': {
                'Methodology': metadata.methodology,
                'Analysis URL': metadata.analysis_url,
                'Revision': str(metadata.revision_date),
                'Imported': str(metadata.imported_at),
                'Samples': metadata.samplecontext_count,
                'OTUs': metadata.otu_count,
                'Abundance entries': metadata.sampleotu_count
            }
        }
        context.update(missing)

    data = json.dumps(context, indent=4)

    response = HttpResponse(data, content_type='application/json')
    filename = f"{metadata.revision_date}-csv.json"
    response['Content-Disposition'] = 'attachment; filename="%s"' % filename
    return response

@require_oauth
@require_GET
def cookie_consent_declined(request):
    if settings.MIXPANEL_TOKEN:
        mp = Mixpanel(settings.MIXPANEL_TOKEN)
        mp.track('None', 'Cookie consent declined')
    else:
        logger.info("No MIXPANEL_TOKEN")

    return HttpResponse(status=204, content=b'')

@require_oauth
@require_GET
def cookie_consent_accepted(request):
    if settings.MIXPANEL_TOKEN:
        mp = Mixpanel(settings.MIXPANEL_TOKEN)
        mp.track('None', 'Cookie consent accepted')
    else:
        logger.info("No MIXPANEL_TOKEN")

    return HttpResponse(status=204, content=b'')


# --------------------------------------------------------------------------- #
# Helpers ------------------------------------------------------------------- #
# --------------------------------------------------------------------------- #

def get_scientific_manual_url():
    return settings.BPAOTU_SCIENTIFIC_MANUAL_URL

def prep_timestamps(json_timestamps):
    """json_timestamps can be JSON string or a python list"""

    # No value in redis store yet
    if not json_timestamps:
        return json_timestamps

    # If it's already a Python list or dict, leave it alone; otherwise, try to parse JSON string
    if isinstance(json_timestamps, (list, dict)):
        timestamps = json_timestamps
    else:
        timestamps = json.loads(json_timestamps)

    return timestamps

def timestamps_relative(json_timestamps):
    """
    Calculate timestamps relative to the init timestamp
    json_timestamps is the json value from the submission object
    """

    timestamps = prep_timestamps(json_timestamps)
    if not timestamps:
        return timestamps

    init_time = None
    for item in timestamps:
        if 'init' in item:
            init_time = item['init']
            break

    # If missing 'init' timestamp, just return as is
    if init_time is None:
        return timestamps

    relative = []
    for entry in timestamps:
        for key, value in entry.items():
            relative.append({key: value - init_time})

    return relative

def timestamps_duration(json_timestamps):
    timestamps = prep_timestamps(json_timestamps)
    if not timestamps:
        return timestamps

    duration = timestamps[-1]['complete'] - timestamps[0]['init']
    return round(duration, 2)

def is_submission_task_active(submission_id):
    """
    Whether a worker is running a task with the submission_id in its args.
    Returns None if no worker replied (stopped, restarting or slow), as the task may still be running
    """
    active_tasks = current_app.control.inspect().active()
    if active_tasks is None:
        return None

    return any(submission_id in task["args"] for tasks in active_tasks.values() for task in tasks)

def track(request, event, args=None):
    """Tracks an event in Mixpanel if enabled."""
    if mp:
        try:
            ckan_data = getattr(request, 'ckan_data', None)
            email = ckan_data.get('email') if ckan_data else None
            if not email:
                logger.debug("Skipping Mixpanel event without a user email: %s", event)
                return

            ident = hash_ckan_email(email)
            logger.debug(
                "Tracking event: hash id=%s, event=%s, args=%s",
                ident,
                event,
                args,
            )

            # Use a separate thread to avoid blocking the request/response cycle
            threading.Thread(target=lambda: mp.track(ident, event, args or {})).start()
        except Exception as e:
            logger.error(f"Mixpanel tracking failed: {e}", exc_info=True)
    else:
        logger.warning("Mixpanel not configured, event not tracked.")

def hash_ckan_email(email):
    """
    Hashes the email using SHA-256 with a salt; this is a one-way operation so PII not collected
    
    :param identify: Function to handle the hashed identifier.
    :param email: User email to be hashed.
    """
    hash_salt = "d260c5eb-055b-4640-966d-1f657aec34b4"
    email_lower = email.strip().lower()
    hash_input = (email_lower + hash_salt).encode("utf-8")
    hashed = hashlib.sha256(hash_input).digest()
    hashed_email = hashed.hex()

    return hashed_email

def search_params_track_args(params):
    return {
        'search_taxonomy_filter': params.taxonomy_filter.to_dict(),
        'search_contextual_filter': params.contextual_filter.to_dict(),
        'search_sample_integrity_warnings_filter': params.sample_integrity_warnings_filter.to_dict(),
    }

def normalise_blast_search_string(s):
    cleaned = s.strip().upper()
    used_chars = set(cleaned)
    permitted_chars = set('GATC')
    invalid = used_chars - permitted_chars
    if invalid:
        raise OTUError("BLAST search string contains invalid characters: {}".format(invalid))
    return cleaned

def reject_nones(xs):
    return [x for x in xs if x is not None]

def _parse_table_filtering(filtering, headers):
    def parse_filtering(filter):
        if 'id' not in filter:
            return None
        col_name = filter.get('id')
        try:
            col_idx = headers.index(col_name)
        except ValueError:
            return None
        return {'col_idx': col_idx, 'value': filter.get('value', False)}

    return reject_nones(parse_filtering(f) for f in filtering)

def _parse_table_sorting(sorting, headers):
    def parse_sorting(sort):
        if 'id' not in sort:
            return None
        col_name = sort.get('id')
        try:
            col_idx = headers.index(col_name)
        except ValueError:
            return None
        return {'col_idx': col_idx, 'desc': sort.get('desc', False)}

    return reject_nones(parse_sorting(s) for s in sorting)

def _int_post_param(request, param_name):
    param = request.POST.get(param_name)
    try:
        return int(param) if param is not None else None
    except ValueError:
        return None

def _int_get_param(request, param_name):
    param = request.GET.get(param_name)
    try:
        return int(param) if param is not None else None
    except ValueError:
        return None

import axios from 'axios'
import { get as _get, map, partial, join } from 'lodash'

import { taxonomy_keys } from 'app/constants'

// Join a path onto the app's base_url. base_url may be '' or '/' when hosted at the root;
// a plain join of '/' would give a protocol-relative '//private/...' URL (i.e. another host).
function appUrl(path: string) {
  return join([window.otu_search_config.base_url.replace(/\/+$/, ''), path], '/')
}

axios.defaults.xsrfHeaderName = 'X-CSRFTOKEN'
axios.defaults.xsrfCookieName = 'csrftoken'

axios.interceptors.response.use(null, (err) => {
  if (err.status === 403) {
    // should this hit a refresh token endpoint?
    // store.dispatch(oauthCheckAuthEnded(new Error(err)))
    return
  }
  return Promise.reject(err)
})

export function oauthCheckAuth() {
  return axios.get(window.otu_search_config.oauth_check_auth)
}

export function oauthUserInfo() {
  return axios.get(window.otu_search_config.oauth_user_info)
}

export function getReferenceData() {
  return axios.get(window.otu_search_config.reference_data_endpoint)
}

export function getTraits(selectedAmplicon) {
  return axios.get(window.otu_search_config.trait_endpoint, {
    params: {
      amplicon: JSON.stringify(selectedAmplicon),
    },
  })
}

export function getContextualDataDefinitions() {
  return axios.get(window.otu_search_config.contextual_endpoint)
}

export function getContextualDataForGraph(filters, options) {
  const formData = new FormData()
  formData.append('columns', JSON.stringify(_get(options, 'columns', [])))
  formData.append('otu_query', JSON.stringify(filters))

  return axios({
    method: 'post',
    url: window.otu_search_config.contextual_graph_endpoint,
    data: formData,
    headers: {
      'Content-Type': 'multipart/form-data',
    },
  })
}

export function getTaxonomyDataForGraph(filters, options) {
  const formData = new FormData()
  formData.append('columns', JSON.stringify(_get(options, 'columns', [])))
  formData.append('otu_query', JSON.stringify(filters))

  return axios({
    method: 'post',
    url: window.otu_search_config.taxonomy_graph_endpoint,
    data: formData,
    headers: {
      'Content-Type': 'multipart/form-data',
    },
  })
}

export function getTaxonomy(selectedAmplicon = { value: '' }, selectedTaxonomies, selectedTrait) {
  const taxonomies = completeArray(selectedTaxonomies, taxonomy_keys.length, {
    value: '',
  })

  return axios.get(window.otu_search_config.taxonomy_endpoint, {
    params: {
      amplicon: JSON.stringify(selectedAmplicon),
      selected: JSON.stringify(taxonomies),
      trait: JSON.stringify(selectedTrait),
    },
  })
}

function doSearch(url, filters, options) {
  const formData = new FormData()
  formData.append('start', (options.page * options.pageSize).toString())
  formData.append('length', options.pageSize)
  formData.append('filtering', JSON.stringify(_get(options, 'filtered', [])))
  formData.append('sorting', JSON.stringify(_get(options, 'sorted', [])))
  formData.append('columns', JSON.stringify(_get(options, 'columns', [])))
  formData.append('otu_query', JSON.stringify(filters))

  return axios({
    method: 'post',
    url,
    data: formData,
    headers: {
      'Content-Type': 'multipart/form-data',
    },
  })
}

export function metagenomeRequest(sample_ids, fileTypes) {
  const formData = new FormData()
  formData.append('sample_ids', JSON.stringify(sample_ids))
  formData.append('selected_files', JSON.stringify(fileTypes))

  const url = appUrl('private/metagenome-request')
  return axios({
    method: 'post',
    url: url,
    data: formData,
    headers: {
      'Content-Type': 'multipart/form-data',
    },
  })
}

export function executeKronaRequest(sample_id) {
  return axios({
    method: 'post',
    url: window.otu_search_config.krona_request_endpoint,
    data: { sample_id: JSON.stringify(sample_id) },
    headers: {
      'Content-Type': 'multipart/form-data',
    },
  })
}

export const executeSearch = partial(doSearch, window.otu_search_config.search_endpoint)
export const executeContextualSearch = partial(
  doSearch,
  window.otu_search_config.required_table_headers_endpoint,
)

function executeOtuSearch(
  url,
  filters,
  extraParams: Record<string, string | number | boolean> = {},
) {
  const formData = new FormData()
  formData.append('otu_query', JSON.stringify(filters))

  Object.entries(extraParams).forEach(([key, value]) => {
    formData.append(key, String(value) as string)
  })

  return axios({
    method: 'post',
    url: url,
    data: formData,
    headers: {
      'Content-Type': 'multipart/form-data',
    },
  })
}

export const executeBlastOtuSearch = partial(
  executeOtuSearch,
  window.otu_search_config.search_blast_otus_endpoint,
)

export const executeSampleSitesSearch = partial(
  executeOtuSearch,
  window.otu_search_config.search_sample_sites_endpoint,
)

export const executeMagsSearch = (options, magId = null) => {
  return axios.get(window.otu_search_config.mags_endpoint, {
    params: {
      start: (options.page * options.pageSize).toString(),
      length: options.pageSize,
      filtering: JSON.stringify(_get(options, 'filtered', [])),
      sorting: JSON.stringify(_get(options, 'sorted', [])),
      magId: magId,
    },
  })
}

export const executeMagsSitesMetadata = (filters) =>
  executeOtuSearch(window.otu_search_config.search_sample_sites_endpoint, filters, {
    skip_site_images: '1',
  })

export const executeSampleMagsCount = (sampleId) => {
  return axios.get(window.otu_search_config.mags_sample_count_endpoint, {
    params: {
      sample_id: sampleId,
    },
  })
}

// Build the URL at call time: base_url is only final after the app config has loaded
export const executeMetagenomeSearch = (
  filters,
  extraParams: Record<string, string | number | boolean> = {},
) => executeOtuSearch(appUrl('private/metagenome-search'), filters, extraParams)

export const executeTaxonomySearch = (selectedAmplicon, searchString) => {
  return axios.get(window.otu_search_config.taxonomy_search_endpoint, {
    params: {
      selected_amplicon: selectedAmplicon,
      taxonomy_search_string: JSON.stringify(searchString),
    },
  })
}

export function executeSubmitToGalaxy(filters) {
  const formData = new FormData()
  formData.append('query', JSON.stringify(filters))

  return axios({
    method: 'post',
    url: window.otu_search_config.submit_to_galaxy_endpoint,
    data: formData,
    headers: {
      'Content-Type': 'multipart/form-data',
    },
  })
}

export function executeWorkflowOnGalaxy(filters) {
  const formData = new FormData()
  formData.append('query', JSON.stringify(filters))

  return axios({
    method: 'post',
    url: window.otu_search_config.execute_workflow_on_galaxy_endpoint,
    data: formData,
    headers: {
      'Content-Type': 'multipart/form-data',
    },
  })
}

export function getGalaxySubmission(submissionId) {
  return axios.get(window.otu_search_config.galaxy_submission_endpoint, {
    params: {
      submission_id: submissionId,
    },
  })
}

const makeArray = (length, fillValue) => map(Array(length), () => fillValue)
const completeArray = (arr, length, fillValue) =>
  arr.concat(makeArray(length - arr.length, fillValue))

export function executeBlast(searchString, blastParams, filters) {
  const formData = new FormData()
  formData.append('query', JSON.stringify(filters))
  formData.append('search_string', searchString)
  formData.append('blast_params', JSON.stringify(blastParams))

  return axios({
    method: 'post',
    url: window.otu_search_config.submit_blast_endpoint,
    data: formData,
    headers: {
      'Content-Type': 'multipart/form-data',
    },
  })
}

export function executeCancelBlast(submissionId) {
  return axios({
    method: 'post',
    url: window.otu_search_config.cancel_blast_endpoint,
    data: { submissionId: submissionId },
  })
}

export function getBlastSubmission(submissionId) {
  return axios.get(window.otu_search_config.blast_submission_endpoint, {
    params: {
      submission_id: submissionId,
    },
  })
}

export function executeKrona(filters, sampleId) {
  const formData = new FormData()
  formData.append('query', JSON.stringify(filters))
  formData.append('sample_id', JSON.stringify(sampleId))

  return axios({
    method: 'post',
    url: window.otu_search_config.krona_request_endpoint,
    data: formData,
    headers: {
      'Content-Type': 'multipart/form-data',
    },
  })
}

export function executeComparison(filters, umapParams, submissionId = null) {
  const formData = new FormData()
  formData.append('query', JSON.stringify(filters))
  formData.append('umap_params', JSON.stringify(umapParams))

  // if resubmitting with changed params
  if (submissionId) {
    formData.append('submission_id', submissionId)
  }

  return axios({
    method: 'post',
    url: window.otu_search_config.submit_comparison_endpoint,
    data: formData,
    headers: {
      'Content-Type': 'multipart/form-data',
    },
  })
}

export function executeCancelComparison(submissionId) {
  return axios({
    method: 'post',
    url: window.otu_search_config.cancel_comparison_endpoint,
    data: { submissionId: submissionId },
  })
}

export function executeClearComparison(submissionId) {
  return axios({
    method: 'post',
    url: window.otu_search_config.clear_comparison_endpoint,
    data: { submissionId: submissionId },
  })
}

export function getComparisonSubmission(submissionId) {
  return axios.get(window.otu_search_config.comparison_submission_endpoint, {
    params: {
      submission_id: submissionId,
    },
  })
}

export function getComparisonDistanceMatrices(submissionId) {
  const params = new URLSearchParams()
  params.set('submission_id', submissionId)

  const url = `${
    window.otu_search_config.comparison_download_distance_matrices_endpoint
  }?${params.toString()}`
  window.open(url)
}

export function executeOtuExport(filters) {
  const formData = new FormData()
  formData.append('query', JSON.stringify(filters))

  return axios({
    method: 'post',
    url: window.otu_search_config.submit_otuexport_endpoint,
    data: formData,
    headers: {
      'Content-Type': 'multipart/form-data',
    },
  })
}

export function executeCancelOtuExport(submissionId) {
  return axios({
    method: 'post',
    url: window.otu_search_config.cancel_otuexport_endpoint,
    data: { submissionId: submissionId },
  })
}

export function getOtuExportSubmission(submissionId) {
  return axios.get(window.otu_search_config.otuexport_submission_endpoint, {
    params: {
      submission_id: submissionId,
    },
  })
}

export function apiCookieConsentAccepted() {
  return axios
    .get(window.otu_search_config.cookie_consent_accepted_endpoint.toString())
    .then((_response) => {})
    .catch((_error) => {})
}

export function apiCookieConsentDeclined() {
  return axios
    .get(window.otu_search_config.cookie_consent_declined_endpoint.toString())
    .then((_response) => {})
    .catch((_error) => {})
}

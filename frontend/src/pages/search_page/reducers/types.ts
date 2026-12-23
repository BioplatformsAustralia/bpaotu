import { taxonomy_keys } from 'app/constants'
import { OperatorAndValue } from 'search'

export type Error = string

export interface LoadableValues {
  isLoading: boolean
  options: any[]
}

export interface SelectableLoadableValues extends LoadableValues {
  isDisabled: boolean
  selected: OperatorAndValue
}

export interface GalaxySubmission {
  submissionId?: string
  userCreated?: boolean
  historyId?: string
  finished: boolean
  succeeded: boolean
  error?: string
}

export interface BlastSubmission {
  submissionId: string
  finished: boolean
  succeeded: boolean
  error?: string
}

export interface ComparisonSubmission {
  submissionId: string
  finished: boolean
  succeeded: boolean
  error?: string
}

export interface OtuExportSubmission {
  submissionId: string
  finished: boolean
  succeeded: boolean
  error?: string
}

export interface Alert {
  color: string
  text: string
}

export interface SearchPageState {
  filters: {
    selectedAmplicon: OperatorAndValue
    taxonomy: {
      [key: string]: SelectableLoadableValues
    }
    selectedTrait: OperatorAndValue
    contextual: any // TODO
    sampleIntegrityWarning: any
  }
  otuExport: {
    status: string
    alerts: any[]
    errors: any[]
    submissions: any[]
    resultUrl: string
  }
  blastSearchModal: {
    isOpen: boolean
    isSubmitting: boolean
    isFinished: boolean
    status: string
    sequenceValue: string
    blastParams: {
      qcov_hsp_perc: string
      perc_identity: string
    }
    rowsCount: number
    submissions: any[]
    alerts: any[]
    imageSrc: string
    resultUrl: string
  }
  taxonomySearchModal: {
    searchStringInput: string
    searchString: string
    isOpen: boolean
    isLoading: boolean
    isSearchValid: boolean
    searchValidationError: string | null
    hasAttemptedSearch: boolean
    selectIndex: number
    results: any[]
    error: string
  }
  samplesMapModal: {
    isOpen: boolean
    isLoading: boolean
    markers: SampleMarker[]
    sample_otus: any[]
  }
  samplesGraphModal: {
    isOpen: boolean
  }
  samplesComparisonModal: {
    isOpen: boolean
    isLoading: boolean
    isFinished: boolean
    isSubmitting: boolean
    isCancelling: boolean
    isCancelled: boolean
    hasDirectory: boolean
    selectedMethod: string
    selectedFilter: string
    selectedFilterExtra: string
    status: string
    alerts: any[]
    errors: any[]
    submissions: any[]
    umapParams: {
      min_dist: number
      n_neighbors: number
      spread: number
    }
    umapParamsErrors: string[]
    results: {
      ordination: any
      contextual: any
    }
    contextualData: any
    plotData: {
      jaccard: any[]
      braycurtis: any[]
      // jaccard: Array<{ x: number; y: number }>;
      // braycurtis: Array<{ x: number; y: number }>;
    }
    mem_usage: {
      mem: string
      swap: string
      cpu: string
    }
    timestamps: any[]
  }
  kronaModal: {
    isLoading: boolean
    isOpen: boolean
    sample_id: string
    html: string
    error: string
  }
  metagenomeModal: {
    isLoading: boolean
    isOpen: boolean
    sample_ids: any
    error: string
  }
  galaxy: {
    isSubmitting: boolean
    alerts: Alert[]
    submissions: GalaxySubmission[]
  }
  tips: {
    alerts: Alert[]
  }
  results: {
    cleared: boolean
    isLoading: boolean
    errors: string[]
    data: any[]
    page: number
    pages: number
    pageSize: number
    rowsCount: number
    sorted: any[]
    lastSearchParams: string | null
  }
}

export interface SampleMarker {
  title: string
  lat: number
  lng: number
}

export const EmptyOperatorAndValue: OperatorAndValue = {
  value: '',
  operator: 'is',
}
export const EmptyLoadableValues: LoadableValues = {
  isLoading: null,
  options: [],
}
export const EmptySelectableLoadableValues: SelectableLoadableValues = {
  selected: EmptyOperatorAndValue,
  isDisabled: true,
  isLoading: false,
  options: [],
}

export const searchPageInitialState: SearchPageState = {
  filters: {
    selectedAmplicon: EmptyOperatorAndValue,
    taxonomy: Object.fromEntries(taxonomy_keys.map((k) => [k, EmptySelectableLoadableValues])),
    selectedTrait: EmptyOperatorAndValue,
    contextual: {
      selectedEnvironment: EmptyOperatorAndValue,
      filtersMode: 'and',
      filters: [],
    },
    sampleIntegrityWarning: {
      selectedEnvironment: EmptyOperatorAndValue,
      filtersMode: 'and',
      filters: [],
    },
  },
  otuExport: {
    status: 'init',
    alerts: [],
    errors: [],
    submissions: [],
    resultUrl: '',
  },
  blastSearchModal: {
    isOpen: false,
    isSubmitting: false,
    isFinished: false,
    status: 'init',
    sequenceValue: '',
    blastParams: {
      qcov_hsp_perc: '60',
      perc_identity: '95',
    },
    submissions: [],
    alerts: [],
    imageSrc: '',
    resultUrl: '',
    rowsCount: -1, // to prevent clash with "0" which prevents running blast search
  },
  taxonomySearchModal: {
    searchStringInput: '',
    searchString: null,
    isOpen: false,
    isLoading: false,
    isSearchValid: false,
    searchValidationError: null,
    hasAttemptedSearch: false,
    selectIndex: null,
    results: [],
    error: null,
  },
  samplesMapModal: {
    isOpen: false,
    isLoading: false,
    markers: [],
    sample_otus: [],
  },
  samplesGraphModal: {
    isOpen: false,
  },
  samplesComparisonModal: {
    isOpen: false,
    isLoading: false,
    isFinished: false,
    isSubmitting: false,
    isCancelling: false,
    isCancelled: false,
    hasDirectory: false,
    status: 'init',
    selectedMethod: 'braycurtis',
    selectedFilter: '',
    selectedFilterExtra: 'year',
    umapParams: {
      min_dist: 0.1,
      n_neighbors: 15,
      spread: 1.0,
    },
    umapParamsErrors: [],
    alerts: [],
    errors: [],
    submissions: [],
    results: { ordination: {}, contextual: {} },
    contextualData: {},
    plotData: { jaccard: [], braycurtis: [] },
    mem_usage: { mem: '', swap: '', cpu: '' },
    timestamps: [],
  },
  kronaModal: {
    isOpen: false,
    isLoading: false,
    sample_id: '',
    html: '',
    error: '',
  },
  metagenomeModal: {
    isOpen: false,
    isLoading: false,
    sample_ids: [],
    error: '',
  },
  galaxy: {
    alerts: [],
    isSubmitting: false,
    submissions: [],
  },
  tips: {
    alerts: [],
  },
  results: {
    cleared: true,
    isLoading: false,
    errors: [],
    data: [],
    page: 0,
    pages: 0,
    pageSize: 100,
    rowsCount: 0,
    sorted: [],
    lastSearchParams: null,
  },
}

export type SearchResultsState = typeof searchPageInitialState.results

export class ErrorList extends Error {
  public msgs: string[]
  constructor(...msgs) {
    super(msgs.join('\n'))
    this.msgs = msgs
  }
}

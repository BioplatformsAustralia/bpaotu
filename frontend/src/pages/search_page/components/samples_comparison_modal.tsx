import React, { useRef, useState } from 'react'
import { useAppDispatch, useAppSelector } from 'hooks/redux'
import type { RootState } from 'app/store'
import {
  Alert,
  Button,
  Container,
  Col,
  Input,
  UncontrolledTooltip,
  Row,
  Modal,
  ModalBody,
  ModalHeader,
  ModalFooter,
} from 'reactstrap'
import RangeSlider from 'react-bootstrap-range-slider'
import SanitizedHTML from 'react-sanitized-html'
import {
  comparisonStatusMapping,
  filterOptionsSubset,
  filterDataType,
  processContinuous,
  processDiscrete,
} from '../components/util/comparison'

import AnimateHelix from 'components/animate_helix'
import Octicon from 'components/octicon'

import {
  clearPlotData,
  closeSamplesComparisonModal,
  downloadDistanceMatrices,
  handleUmapParameters,
  resetUmapParameters,
  runComparison,
  cancelComparison,
  clearComparison,
  setSelectedMethod,
  setSelectedFilter,
  setSelectedFilterExtra,
} from '../reducers/samples_comparison_modal'

import SearchFilters from './search_filters'

import Plot from './charts/plot'

import './samples_comparison_modal.css'

const LoadingSpinnerOverlay = ({ status }) => {
  const inner = comparisonStatusMapping[status] || <>Loading</>

  return (
    <div className="overlay">
      <div className="loading-container">
        <AnimateHelix />
        <div className="loading-text">{inner}</div>
      </div>
    </div>
  )
}

const ErrorOverlay = ({ errors }) => {
  return (
    <div className="overlay">
      <Alert color="danger" fade={false}>
        <h4 className="alert-heading">Error</h4>
        <ul>
          {errors.map((err, idx) => (
            <li key={idx}>
              <SanitizedHTML allowedTags={['b', 'br', 'em']} html={err} />
            </li>
          ))}
        </ul>
      </Alert>
    </div>
  )
}

const umapTooltipLookup = {
  n_neighbors: 'Controls how UMAP balances local versus global structure in the data',
  spread:
    'Controls the overall scale of the embedding; larger values result in more spread-out clusters',
  min_dist: 'Controls how tightly UMAP is allowed to pack points together',
}

const ParamControl = ({ param, value, tooltip, onChange, onKeyPress }) => {
  const variableLabelWidth = 8
  const variableInputWidth = 4

  const spanId = `${param}-tip`

  const labelDivStyle = {
    position: 'relative',
    marginTop: '8px',
    marginBottom: '8px',
  } as React.CSSProperties

  const labelStyle = {
    marginLeft: '8px',
    marginTop: '0.3rem',
  } as React.CSSProperties

  return (
    <>
      <Col xs={variableLabelWidth}>
        <div style={labelDivStyle}>
          <span id={spanId} style={{ cursor: 'pointer' }}>
            <Octicon name="info" />
          </span>
          <span style={labelStyle}>{param}</span>
          <UncontrolledTooltip target={spanId} placement="auto">
            {tooltip}
          </UncontrolledTooltip>
        </div>
      </Col>
      <Col xs={variableInputWidth}>
        <Input name={param} value={value} onChange={onChange} onKeyPress={onKeyPress} />
      </Col>
    </>
  )
}

const SamplesComparisonModal = () => {
  const dispatch = useAppDispatch()
  const umapParamsRef = useRef(null)
  const downloadOptionsRef = useRef(null)

  const [markerSize, setMarkerSize] = useState(12)
  const [showUmapParameters, setShowUmapParameters] = useState(false)
  const [showDownloadOptions, setShowDownloadOptions] = useState(false)

  const chartWidth = window.innerWidth * 0.7
  const chartHeight = window.innerHeight * 0.7

  const samplesComparisonState = useAppSelector(
    (state: RootState) => state.searchPage.samplesComparisonModal,
  )
  const contextualFilters = useAppSelector(
    (state: RootState) => state.contextualDataDefinitions.filters,
  )
  const {
    isOpen,
    isLoading,
    isSubmitting,
    isCancelled,
    selectedMethod,
    selectedFilter,
    selectedFilterExtra,
    umapParams,
    umapParamsErrors,
    contextualData,
    plotData,
    status: comparisonStatus,
    errors,
    submissions,
  } = samplesComparisonState

  const runComparisonAction = (params, submissionId?) =>
    dispatch(runComparison(params, submissionId))
  const cancelComparisonAction = () => dispatch(cancelComparison())
  const clearComparisonAction = () => dispatch(clearComparison())
  const closeSamplesComparisonModalAction = () => dispatch(closeSamplesComparisonModal())
  const downloadDistanceMatricesAction = () => dispatch(downloadDistanceMatrices())
  const setSelectedMethodAction = (value: string) => dispatch(setSelectedMethod(value))
  const setSelectedFilterAction = (value: string) => dispatch(setSelectedFilter(value))
  const setSelectedFilterExtraAction = (value: string) => dispatch(setSelectedFilterExtra(value))
  const handleUmapParametersAction = (payload: any) => dispatch(handleUmapParameters(payload))
  const resetUmapParametersAction = () => dispatch(resetUmapParameters())

  const lastSubmission = submissions.slice(-1)[0]

  let submissionId
  if (lastSubmission) {
    submissionId = lastSubmission.submissionId
  }

  const selectedFilterObject = contextualFilters.find((x) => x.name === selectedFilter)

  const isError = errors && errors.length > 0
  const { isContinuous, isDate, isDiscrete } = filterDataType({
    selectedFilter,
    selectedFilterObject,
  })

  // Only show filter options that don't have null values for all samples
  const filterOptions = filterOptionsSubset(contextualData, contextualFilters)

  // data is either continuous or not (i.e. discrete)
  // if discrete, then different possibilities (ontology, string, date) are handled separately within
  let plotDataTransformed
  if (isContinuous) {
    plotDataTransformed = processContinuous(plotData[selectedMethod], selectedFilter)
  } else {
    plotDataTransformed = processDiscrete(
      plotData[selectedMethod],
      contextualFilters,
      selectedFilter,
      selectedFilterObject,
      selectedFilterExtra,
      markerSize,
    )
  }

  const handleClick = (e) => {
    // if umapParamsRef.current exists and the clicked target is NOT inside it
    if (umapParamsRef.current && !umapParamsRef.current.contains(e.target)) {
      setShowUmapParameters(false)
    }

    // if umapParamsRef.current exists and the clicked target is NOT inside it
    if (downloadOptionsRef.current && !downloadOptionsRef.current.contains(e.target)) {
      setShowDownloadOptions(false)
    }
  }

  const plotHasData = plotData[selectedMethod] && plotData[selectedMethod].length > 0
  const showDownloadControls = plotHasData
  const showExtraControls = plotHasData

  // use jittered x, y values for plotting and original values for tooltip (using customdata)
  const plotDataTransformedTooltip = plotDataTransformed.map((z) => {
    return {
      ...z,
      x: z.xj,
      y: z.yj,
      showlegend: isDiscrete || isDate,
      customdata: z.x.map((xi, i) => {
        const point = {
          x: xi.toPrecision(7),
          y: z.y[i].toPrecision(7),
          xj: z.xj[i],
          yj: z.yj[i],
          text: z.text[i],
        }

        if (selectedFilter !== '') {
          // if a value key is provided (i.e. transformed date part), then use that
          // otherwise default to ordered value (for continuous) or name (for discrete)
          if (z.value) {
            // e.g. date
            point['value'] = z.value[i]
          } else if (z.name) {
            // e.g. other discrete
            point['value'] = z.name
          } else {
            // e.g. continuous
            // point might not have value
            if (z[selectedFilter][i]) {
              point['value'] = z[selectedFilter][i]
            } else {
              point['value'] = '(none)'
            }
          }
        }

        return point
      }),
      hovertemplate:
        // if no filter selected, there will be no value
        // so prevent referencing an undefined customdata.value in that case
        selectedFilter === ''
          ? '(%{customdata.x}, %{customdata.y})<br />Sample ID: %{customdata.text}<extra></extra>'
          : '(%{customdata.x}, %{customdata.y})<br />Sample ID: %{customdata.text}<br />Value: %{customdata.value}<extra></extra>',
    }
  })

  const renderControlButtons = () => {
    const showRunNewComparison = plotHasData
    const showRunComparison = !showRunNewComparison

    if (isLoading) {
      // there is nothing to cancel until the server has accepted this run: until
      // then, submissionId is missing or belongs to an earlier run
      return (
        <Button onClick={cancelComparisonAction} disabled={isSubmitting || !submissionId}>
          Cancel
        </Button>
      )
    }

    return (
      <div style={{ display: 'flex', gap: '10px', position: 'relative' }}>
        {showRunComparison && (
          <Button onClick={() => runComparisonAction(umapParams)} color="primary">
            Run Comparison
          </Button>
        )}
        {showRunNewComparison && (
          <>
            <Button onClick={() => runComparisonAction(umapParams, submissionId)} color="primary">
              Run New Comparison
            </Button>
            <Button onClick={clearComparisonAction} color="link">
              Clear
            </Button>
          </>
        )}
      </div>
    )
  }

  const renderUmapControls = (umapParamsRef) => {
    const closeAndRun = () => {
      setShowUmapParameters(false)
      runComparisonAction(umapParams, submissionId)
    }

    const hasUmapParamsErrors = umapParamsErrors.length > 0

    return (
      <div ref={umapParamsRef} className="popup-menu popup-menu-umap">
        <Container>
          {Object.keys(umapTooltipLookup).map((param) => (
            <Row key={param}>
              <ParamControl
                param={param}
                value={umapParams[param]}
                tooltip={umapTooltipLookup[param]}
                onChange={(e) => handleUmapParametersAction({ param, value: e.target.value })}
                onKeyPress={(e) => {
                  // Run if pressing enter
                  if (e.charCode === 13) {
                    closeAndRun()
                  }
                }}
              />
            </Row>
          ))}

          {hasUmapParamsErrors && (
            <Row>
              <Col className="popup-menu-error-container">
                {umapParamsErrors.map((err, i) => (
                  <div key={i} className="popup-menu-error">
                    • {err}
                  </div>
                ))}
              </Col>
            </Row>
          )}

          <Row>
            <Col className="popup-menu-control">
              <Button onClick={resetUmapParametersAction} size="sm" color="link">
                Reset to defaults
              </Button>
            </Col>
          </Row>
          <Row>
            <Col className="popup-menu-control">
              <Button
                onClick={closeAndRun}
                size="sm"
                color="primary"
                disabled={hasUmapParamsErrors}
              >
                Run
              </Button>
            </Col>
          </Row>
        </Container>
      </div>
    )
  }

  const renderDownloadOptions = (downloadOptionsRef) => {
    return (
      <div ref={downloadOptionsRef} className="popup-menu popup-menu-download">
        <Container>
          <Row>
            <Col>
              <Button onClick={downloadDistanceMatricesAction} size="sm" color="link">
                Distance Matrices
              </Button>
            </Col>
          </Row>
        </Container>
      </div>
    )
  }

  return (
    <Modal
      isOpen={isOpen}
      onClick={handleClick}
      data-tut="reactour__SamplesComparison"
      id="reactour__SamplesComparison"
    >
      <ModalHeader
        toggle={closeSamplesComparisonModalAction}
        data-tut="reactour__CloseSamplesComparisonModal"
        id="CloseSamplesComparisonModal"
      >
        Interactive Sample Comparison Search
        <div style={{ marginLeft: 30, display: 'inline-block' }}>{renderControlButtons()}</div>
      </ModalHeader>
      <ModalBody>
        {isError && !isCancelled && <ErrorOverlay errors={errors} />}
        {isLoading && <LoadingSpinnerOverlay status={comparisonStatus} />}
        {/* controls layout is 2 rows, each in their own container, divided into 12 parts (set by xs prop) */}
        <Container>
          {/* 1st row of controls */}
          <Row>
            <Col xs="2">Dissimilarity method:</Col>
            <Col xs="4" style={{ paddingLeft: 0, paddingRight: 0 }}>
              <select
                placeholder={'Select a method'}
                value={selectedMethod}
                onChange={(e) => {
                  setSelectedMethodAction(e.target.value)
                }}
              >
                <option value="braycurtis">Bray-Curtis</option>
                {/*<option value="jaccard">Jaccard</option>*/}
              </select>
            </Col>
            <Col xs="3"></Col>
            {showExtraControls && (
              <>
                <Col xs="2" style={{ textAlign: 'right' }}>
                  Samples:
                </Col>
                <Col xs="1" style={{ paddingLeft: '0px', textAlign: 'left' }}>
                  {plotData[selectedMethod].length}
                </Col>
              </>
            )}
          </Row>
        </Container>
        {/* 2nd row of controls */}
        <Container style={{ paddingTop: 3 }}>
          <Row>
            <Col xs="2"></Col>
            <Col xs="4" style={{ paddingLeft: 0, paddingRight: 0 }}>
              <select
                value={selectedFilter}
                onChange={(e) => {
                  setSelectedFilterAction(e.target.value)
                }}
              >
                <option value="">(Select a contextual filter)</option>
                {filterOptions.map((filterOption) => {
                  return (
                    <option
                      key={filterOption.value}
                      value={filterOption.value}
                      disabled={filterOption.disabled}
                    >
                      {filterOption.text}
                    </option>
                  )
                })}
              </select>
            </Col>
            {isDate ? (
              <>
                <Col xs="2" style={{ textAlign: 'right' }}>
                  Date grouping:
                </Col>
                <Col xs="1" style={{ paddingLeft: 0, paddingRight: 0 }}>
                  <select
                    value={selectedFilterExtra}
                    onChange={(e) => setSelectedFilterExtraAction(e.target.value)}
                  >
                    {['year', 'season', 'month'].map((v) => (
                      <option key={v} value={v}>
                        {v}
                      </option>
                    ))}
                  </select>
                </Col>
              </>
            ) : showExtraControls && !isContinuous ? (
              <>
                <Col xs="3">&nbsp;</Col>
                <Col xs="2" style={{ marginTop: 4, textAlign: 'right' }}>
                  Marker size:
                </Col>
                <Col xs="1" style={{ marginTop: 4, paddingLeft: 0, paddingRight: 0 }}>
                  <RangeSlider
                    value={markerSize}
                    tooltipPlacement="top"
                    onChange={(changeEvent) => setMarkerSize(parseInt(changeEvent.target.value))}
                    min={5}
                    max={20}
                  />
                </Col>
              </>
            ) : (
              <Col xs="6" style={{ marginTop: 18 }}>
                &nbsp;
              </Col>
            )}
          </Row>
        </Container>
        {/* 3rd row of controls */}
        <Container>
          <Row>
            <Col xs="2">UMAP parameters:</Col>
            <Col xs="4" style={{ paddingLeft: 0, paddingRight: 0 }}>
              <div
                style={{
                  position: 'relative',
                  display: 'flex',
                  alignItems: 'center',
                  gap: '8px',
                }}
              >
                <Button
                  onClick={() => setShowUmapParameters((prev) => !prev)}
                  color="secondary"
                  size="sm"
                >
                  View
                </Button>
                {showUmapParameters && renderUmapControls(umapParamsRef)}
              </div>
            </Col>
            <Col xs="3">&nbsp;</Col>
            {showDownloadControls ? (
              <>
                <Col xs="2" style={{ marginTop: 4, textAlign: 'right' }}>
                  &nbsp;
                </Col>
                <Col xs="1" style={{ marginTop: 4, paddingLeft: 0, paddingRight: 0 }}>
                  <div
                    style={{
                      position: 'relative',
                      display: 'flex',
                      alignItems: 'center',
                      gap: '8px',
                    }}
                  >
                    <Button
                      onClick={() => setShowDownloadOptions((prev) => !prev)}
                      color="secondary"
                      size="sm"
                    >
                      Download
                    </Button>
                    {showDownloadOptions && renderDownloadOptions(downloadOptionsRef)}
                  </div>
                </Col>
              </>
            ) : (
              <Col xs="3">&nbsp;</Col>
            )}
          </Row>
        </Container>

        <Container style={{ width: '100%', maxWidth: chartWidth, marginTop: '10px' }}>
          <Plot
            // clear plot when loading
            // (but don't reset the data, so if run is cancelled then previous data is returned)
            data={isLoading ? [] : plotDataTransformedTooltip}
            layout={{
              // width: chartWidth,
              height: chartHeight,
              margin: { l: 0, r: 0, b: 0, t: 0 },
              legend: { orientation: 'h' },
              paper_bgcolor: 'white',
              plot_bgcolor: 'white',
              xaxis: {
                showticklabels: false,
                showgrid: false,
                zeroline: false,
                tickmode: 'linear',
                tick0: 0,
                dtick: 0.2,
                range: plotHasData ? undefined : [-1, 1],
              },
              yaxis: {
                showticklabels: false,
                showgrid: false,
                zeroline: false,
                scaleanchor: 'x',
                tickmode: 'linear',
                tick0: 0,
                dtick: 0.2,
                range: plotHasData ? undefined : [-1, 1],
              },
              shapes: [
                {
                  type: 'rect',
                  xref: 'paper',
                  yref: 'paper',
                  x0: 0,
                  y0: 0,
                  x1: 1,
                  y1: 1,
                  line: {
                    color: 'black',
                    width: 2,
                  },
                  fillcolor: 'rgba(0,0,0,0)',
                  layer: 'above',
                },
              ],
            }}
            config={{
              displayLogo: false,
              scrollZoom: false,
              displayModeBar: true,
            }}
            useResizeHandler
            style={{
              width: '100%',
              height: '100%',
              marginTop: '0px',
            }}
          />
        </Container>
      </ModalBody>
      <ModalFooter>
        <SearchFilters static={true} handleSearchFilterClick={console.log} />
      </ModalFooter>
    </Modal>
  )
}

export default SamplesComparisonModal

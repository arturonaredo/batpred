import { isValidElement, useLayoutEffect, useMemo, useRef, useState, useEffect, type ReactNode } from 'react'

import { FontAwesomeIcon } from '@fortawesome/react-fontawesome'
import {
  faBatteryEmpty,
  faBatteryFull,
  faBatteryHalf,
  faBatteryQuarter,
  faBatteryThreeQuarters,
  faBolt,
  faCar,
  faFan,
  faGear,
  faHouse,
  faSolarPanel,
  faTemperatureHalf
} from '@fortawesome/free-solid-svg-icons'
import type { IconDefinition } from '@fortawesome/fontawesome-svg-core'

import GridIcon from '../components/GridIcon'
import RainCanvas from '../components/RainCanvas'
import cat from '../assets/house/cat.webp'
import bonfire from '../assets/house/bonfire.webp'
import halloweenDay from '../assets/house/halloween-day.webp'
import halloweenNight from '../assets/house/halloween-night.webp'
import ChristmasDecorations from '../components/ChristmasDecorations'
import Fireworks from '../components/Fireworks'
import { getDecorationSeason, getFireworkEvening } from '../utils/decorations'
import { wiCloudy, wiCloudyGusts, wiDayCloudy, wiDaySunny, wiFog, wiHail, wiNightAltCloudy, wiNightClear, wiRain, wiShowers, wiSleet, wiSnow, wiStormShowers, wiStrongWind, wiThunderstorm } from '../components/weatherIcons'
import { activeHousePositions, DEFAULT_HOUSE_POSITIONS, HOUSE_SETTINGS_EVENT, houseImageUrl, loadHouseSettings, type HousePoint, type HousePositions } from '../components/houseSettings'

import { SCENE_IMAGES } from '../components/houseImages'

import type { Plan } from '../types/plan'
import type { PowerFlowData } from '../types/powerFlow'
import { useOverviewOptions } from '../hooks/useOverviewOptions'
import { formatMajorCurrency, formatRate, resolveCurrencySymbols } from '../utils/currency'
import { formatPlanTime, resolvePlanTimeZone } from '../utils/planTime'
import { applyOverviewPreview, OVERVIEW_PREVIEW_CONDITIONS, type OverviewPreview, formatCarEstimatedFinish, formatCarName, formatCarStatus, formatOverviewStatus, formatWeatherStatus, getCarChargePowerMix, getEvWithdrawalMessage, getOverviewActions, getOverviewCarbonValues, getOverviewCloudCover, getOverviewForecast, getOverviewPowerTone, getOverviewRainAngle, getOverviewRainSpeed, getOverviewSkyBodies, getOverviewSkyPoint, getOverviewWeatherEffect, getOverviewWind, getOverviewSceneKey, isCarCharging, isCatOnCar, mapOverviewImagePoint, pickCarScene, rainSpread, type ForecastItem, type OverviewCloudCover, type OverviewMoon, type OverviewSkyBody, type OverviewWeatherEffect, type WeatherForecast } from '../utils/overview'

import { formatMetricAge } from '../utils/metrics'

import { getFlowDuration, gridToCarPath, pathEndPoint } from '../utils/powerFlow'
import './OverviewPage.css'

type OverviewPageProps = {
  plan: Plan
  powerFlow: PowerFlowData
  updatedAt: number | null
  socBoundaries: { low: number; medium: number }
  devBuild?: boolean
}

type CardConnectorName = 'grid' | 'solar' | 'home' | 'battery' | 'car' | 'heatPump'

type OverviewCardProps = {
  className: string
  icon: IconDefinition | ReactNode
  title: string
  main?: string
  mainTone?: string
  mainAside?: string
  mainSubvalue?: ReactNode
  connector?: CardConnectorName
  children: ReactNode
}



/*
 * Card starts are measured from the rendered card edges. Only the house-side
 * targets remain editable in CSS, in the house image's 1500 x 1200 coordinate
 * system. They are mapped into the responsive stage when the layout changes.
 */
const CARD_CONNECTOR_NAMES: CardConnectorName[] = ['grid', 'solar', 'home', 'battery', 'car', 'heatPump']

const CARD_CONNECTOR_VIEWBOX = { width: 1400, height: 860 } as const
const HOUSE_IMAGE_VIEWBOX = { width: 1500, height: 1200 } as const
const CARD_CONNECTOR_BEND = 140
const CARD_CONNECTOR_END_RADIUS = 2

type CardConnectorGeometry = {
  startX: number
  startY: number
  bendX: number
  targetX: number
  targetY: number
  endpointRadiusX: number
  endpointRadiusY: number
}

function connectorEndAtCircle(geometry: CardConnectorGeometry): { x: number; y: number } {
  const dx = geometry.targetX - geometry.bendX
  const dy = geometry.targetY - geometry.startY
  if (dx === 0 && dy === 0) return { x: geometry.targetX, y: geometry.targetY }

  const scale = 1 / Math.sqrt(
    (dx / geometry.endpointRadiusX) ** 2 +
    (dy / geometry.endpointRadiusY) ** 2
  )

  return {
    x: geometry.targetX - dx * scale,
    y: geometry.targetY - dy * scale
  }
}

const ENERGY_FLOW_PATHS = {
  solarToBattery: 'M 905 330 L 990 500 L 1165 745',
  batteryToHome: 'M 1165 745 L 1000 670 L 835 620',
  gridStart: DEFAULT_HOUSE_POSITIONS.gridStart,
  gridBend: DEFAULT_HOUSE_POSITIONS.gridBend,
  toCar: 'M 1165 745 L 980 760 L 790 705',
  gridToCar: 'M 1430 480 L 1470 480 L 1470 970 L 792 970 L 792 870',
}

const GRID_POINT = DEFAULT_HOUSE_POSITIONS.gridEnd
// The insulators hang 12 units below each crossarm. Both sides use the same terminals.
const GRID_ARMS = [{ x: 64, y: 96 }, { x: 51, y: 68 }]

function formatPower(watts: number): string {
  const absolute = Math.abs(watts)
  if (absolute >= 1000) return `${(absolute / 1000).toFixed(2)} kW`
  return `${Math.round(absolute)} W`
}

function formatEnergy(value: number | null): string {
  return value === null ? 'Unavailable' : `${value.toFixed(2)} kWh`
}

function formatActionTime(value: string | null, timezone?: string): string {
  if (!value) return ''
  return formatPlanTime(value, timezone, { hour: '2-digit', minute: '2-digit' })
}

function formatTemperature(value: number, unit: string): string {
  const suffix = unit.trim().replace(/^°/, '')
  return `${value.toFixed(1)}°${suffix}`
}

function weatherIcon(state: string | null, night = false): IconDefinition {
  const value = state?.toLowerCase() ?? ''
  if (value.includes('lightning')) return value.includes('rain') ? wiStormShowers : wiThunderstorm
  if (value.includes('snowy-rainy')) return wiSleet
  if (value.includes('snow')) return wiSnow
  if (value.includes('hail')) return wiHail
  if (value.includes('pour')) return wiRain
  if (value.includes('rain')) return wiShowers
  if (value.includes('partly')) return night ? wiNightAltCloudy : wiDayCloudy
  if (value.includes('fog')) return wiFog
  if (value === 'windy-variant') return wiCloudyGusts
  if (value.includes('cloud')) return wiCloudy
  if (value.includes('windy')) return wiStrongWind
  if (value === 'clear-night') return wiNightClear
  return night ? wiNightClear : wiDaySunny
}

const FORECAST_REFRESH_MS = 15 * 60 * 1000

function formatForecastTemperature(value: number | null | undefined): string {
  return value === null || value === undefined ? '–' : `${Math.round(value)}°`
}

// Kept across visits to the Overview, so returning to it shows the last forecast straight away
let lastForecast: WeatherForecast | null = null

function useWeatherForecast(enabled: boolean): WeatherForecast | null {
  const [forecast, setForecast] = useState<WeatherForecast | null>(lastForecast)
  useEffect(() => {
    if (!enabled) return
    let active = true
    const load = () => {
      fetch('../api/weather_forecast', { cache: 'no-store' })
        .then((response) => response.ok ? response.json() : null)
        .then((data: WeatherForecast | null) => { if (active && data) { lastForecast = data; setForecast(data) } })
        .catch(() => {})
    }
    load()
    const timer = window.setInterval(load, FORECAST_REFRESH_MS)
    return () => { active = false; window.clearInterval(timer) }
  }, [enabled])
  return enabled ? forecast : null
}

// Empty slots hold the forecast rows' height until the first forecast arrives, so the card doesn't jump
const placeholderSlots = (count: number): ForecastItem[] => Array.from({ length: count }, (_, index) => ({ datetime: `placeholder-${index}`, condition: null, temperature: null }))
const PLACEHOLDER_DAYS = placeholderSlots(4)
const FORECAST_PLACEHOLDER = { hours: placeholderSlots(6), days: PLACEHOLDER_DAYS, today: PLACEHOLDER_DAYS[0] }

function ForecastLists({ hours, days, today, timezone }: { timezone?: string; hours: ForecastItem[]; days: ForecastItem[]; today: ForecastItem | null }) {
  const weekday = new Intl.DateTimeFormat(undefined, { weekday: 'short', timeZone: resolvePlanTimeZone(timezone) })
  const hour = new Intl.DateTimeFormat(undefined, { hour: '2-digit', hour12: false, timeZone: resolvePlanTimeZone(timezone) })
  return (
    <>
      {hours.length > 0 && (
        <ol className="overview-forecast overview-forecast-hours" aria-label="Next hours">
          {hours.map((item) => (
            <li key={item.datetime} title={formatWeatherStatus(item.condition)} className={item.datetime.startsWith('placeholder') ? 'is-placeholder' : undefined}>
              <span>{item.datetime.startsWith('placeholder') ? '\u00a0' : hour.format(new Date(item.datetime))}</span>
              <FontAwesomeIcon icon={weatherIcon(item.condition)} />
              <strong>{formatForecastTemperature(item.temperature)}</strong>
              <small>{(item.precipitation_probability ?? 0) >= 20 ? `${Math.round(item.precipitation_probability!)}%` : '\u00a0'}</small>
            </li>
          ))}
        </ol>
      )}
      {days.length > 0 && (
        <ol className="overview-forecast overview-forecast-days" aria-label="Next days">
          {days.map((item) => (
            <li key={item.datetime} title={formatWeatherStatus(item.condition)} className={item.datetime.startsWith('placeholder') ? 'is-placeholder' : undefined}>
              <span>{item.datetime.startsWith('placeholder') ? '\u00a0' : item === today ? 'Today' : weekday.format(new Date(item.datetime))}</span>
              <FontAwesomeIcon icon={weatherIcon(item.condition)} />
              <strong>{formatForecastTemperature(item.temperature)}</strong>
              <small>{formatForecastTemperature(item.templow)}</small>
            </li>
          ))}
        </ol>
      )}
    </>
  )
}

function actionTone(label: string): string {
  const value = label.toLowerCase()
  if (value.includes('export')) return 'is-export'
  if (value.includes('charge')) return 'is-charge'
  if (value.includes('car')) return 'is-car'
  return 'is-demand'
}

function getBatteryIcon(socPercent: number): IconDefinition {
  if (socPercent >= 88) return faBatteryFull
  if (socPercent >= 63) return faBatteryThreeQuarters
  if (socPercent >= 38) return faBatteryHalf
  if (socPercent >= 13) return faBatteryQuarter
  return faBatteryEmpty
}

function batterySocTone(socPercent: number, boundaries: { low: number; medium: number }): string {
  if (socPercent <= boundaries.low) return 'is-low'
  if (socPercent <= boundaries.medium) return 'is-medium'
  return 'is-healthy'
}

/** The current time, refreshed on each whole step (a second by default). */
function useCurrentTime(stepMs = 1000) {
  const [now, setNow] = useState(() => new Date())

  useEffect(() => {
    let interval: number

    const timeout = window.setTimeout(() => {
      setNow(new Date())

      interval = window.setInterval(() => {
        setNow(new Date())
      }, stepMs)
    }, stepMs - Date.now() % stepMs)

    return () => {
      window.clearTimeout(timeout)
      window.clearInterval(interval)
    }
  }, [stepMs])

  return now
}

// The clock and refresh age tick in their own components, so the rest of the Overview re-renders once a minute, not every second.
function OverviewClock({ timezone }: { timezone?: string }) {
  const now = useCurrentTime(60_000)
  // Predbat's clock, not the browser's, so it agrees with the plan times shown beside it.
  const timeZone = resolvePlanTimeZone(timezone)
  const time = new Intl.DateTimeFormat(undefined, { timeZone, hour: '2-digit', minute: '2-digit', hour12: false }).format(now)
  const date = new Intl.DateTimeFormat(undefined, { timeZone, weekday: 'long', day: 'numeric', month: 'long' }).format(now)
  return (
    <time dateTime={now.toISOString()}>
      <strong className="date">{date}</strong>
      <br />
      <strong className="time">{time}</strong>
    </time>
  )
}

function UpdatedAge({ updatedAt }: { updatedAt: number }) {
  const now = useCurrentTime()
  return (
    <time className="overview-updated" dateTime={new Date(updatedAt).toISOString()} title="Last completed power-data refresh">
      Updated {formatMetricAge(updatedAt / 1000, now.getTime() / 1000)}
    </time>
  )
}

function OverviewCard({ className, icon, title, main, mainTone = '', mainAside, mainSubvalue, connector, children }: OverviewCardProps) {
  return (
    <article className={`overview-card ${className}`} data-overview-connector={connector}>
      <header>
        <span className="overview-card-icon">
          {isValidElement(icon) ? icon : <FontAwesomeIcon icon={icon as IconDefinition} />}
        </span>
        <h2>{title}</h2>
      </header>
      {main && mainAside ? (
        <div className="overview-card-main-row">
          <strong className={`overview-card-main ${mainTone}`}>{main}</strong>
          <strong className="overview-card-main">{mainAside}</strong>
        </div>
      ) : main && <strong className={`overview-card-main ${mainTone}`}>{main}</strong>}
      {mainSubvalue && <small className="overview-card-main-subvalue">{mainSubvalue}</small>}
      <div className="overview-card-details">{children}</div>

    </article>
  )
}

function GridPylon({ point }: { point: HousePoint }) {
  return (
    <g className="overview-grid-pylon" transform={`translate(${point.x} ${point.y})`} aria-hidden="true">
      <path className="overview-grid-pylon-frame" d="M -38 0 L -14 -126 L 0 -158 L 14 -126 L 38 0 M -21 -86 H 21 M -27 -56 H 27 M -33 -28 H 33" />
      <path className="overview-grid-pylon-lattice" d="M -35 -17 L 31 -48 M 35 -17 L -31 -48 M -29 -51 L 25 -79 M 29 -51 L -25 -79 M -22 -82 L 19 -112 M 22 -82 L -19 -112 M -16 -116 L 13 -139 M 16 -116 L -13 -139" />
      <path className="overview-grid-pylon-crossarm" d="M -64 -108 H 64 M -51 -80 H 51 M -37 -54 H 37 M -15 -137 H 15" />
      <path className="overview-grid-pylon-lattice" d="M -64 -108 L -14 -126 M 64 -108 L 14 -126 M -51 -80 L -19 -94 M 51 -80 L 19 -94" />
      <path className="overview-grid-pylon-feet" d="M -46 0 h 16 M 30 0 h 16" />
      {[-1, 1].map(side => (
        <g key={side} transform={`scale(${side} 1)`}>
          {GRID_ARMS.map(arm => (
            <g key={arm.x} transform={`translate(${arm.x} ${-arm.y})`}>
              <path className="overview-grid-pylon-insulators" d="M 0 -12 V 0 M -5 -6 H 5" />
              <circle r="2" />
            </g>
          ))}
        </g>
      ))}
    </g>
  )
}

function GridCables({ point, house, bend, direction, duration }: {
  point: HousePoint
  house: HousePoint
  bend: HousePoint
  direction: 'import' | 'export' | 'idle'
  duration: string
}) {
  const side = (bend.x === point.x ? house.x : bend.x) < point.x ? -1 : 1
  const customBend = bend.x !== point.x || bend.y !== house.y
  const active = direction !== 'idle'
  return (
    <g className={`overview-grid-cables is-${direction}`}>
      <rect x={house.x - 10} y={house.y - 10} width="20" height="38" rx="6" fill="currentColor" />
      {GRID_ARMS.map((arm, i) => {
        const terminal = { x: point.x + side * arm.x, y: point.y - arm.y }
        const socket = { x: house.x, y: house.y + i * 18 }
        const [from, to] = direction === 'export' ? [socket, terminal] : [terminal, socket]
        // Split the sagging span at its midpoint for a fixed direction arrow.
        // Reversing the endpoints preserves the curve and the editor's custom bend.
        const midX = (from.x + to.x) / 2 - side * 22
        const midY = (from.y + to.y) / 2 + 24
        const span = customBend
          ? `L ${bend.x - side * i * 16} ${bend.y + i * 18} L`
          : `Q ${midX + (from.x - to.x) / 4} ${midY + (from.y - to.y) / 4} ${midX} ${midY} T`
        const d = `M ${from.x} ${from.y} ${span} ${to.x} ${to.y}`
        return (
          <g key={arm.x}>
            <path className="overview-grid-wire" d={d} markerMid={active && i === 0 ? `url(#overview-arrow-grid-${direction})` : undefined} />
            {active && <path className="overview-grid-pulse" d={d} pathLength={100} style={{ animationDuration: duration }} />}
            <circle className="overview-grid-socket" cx={socket.x} cy={socket.y} r="6" />
          </g>
        )
      })}
    </g>
  )
}

function SkyBody({ body, latitude, moon }: { body: OverviewSkyBody; latitude: number; moon?: OverviewMoon }) {
  const point = getOverviewSkyPoint(body, latitude)
  // Moon terminator: an outer half circle and a half ellipse whose width follows the lit fraction
  const terminator = moon ? Math.abs(1 - 2 * moon.illumination) * 10 : 0
  // A waxing moon is lit on the right in the northern hemisphere and on the left in the southern
  const litSide = moon?.waxing !== latitude < 0 ? 1 : 0
  const bulge = moon && moon.illumination > 0.5 ? litSide : 1 - litSide
  return (
    <span className={`overview-sky-body ${moon ? 'is-moon' : 'is-sun'}`} style={{ left: `${point.x}%`, top: `${point.y}%` }} aria-hidden="true">
      {moon && (
        <svg viewBox="-12 -12 24 24">
          <circle className="overview-moon-dark" r="10" />
          <path className="overview-moon-lit" d={`M 0 -10 A 10 10 0 0 ${litSide} 0 10 A ${terminator} 10 0 0 ${bulge} 0 -10 Z`} />
        </svg>
      )}
    </span>
  )
}

function CloudComposite({ cover }: { cover: OverviewCloudCover }) {
  return (
    <div className="overview-cloud-composite" data-cover={cover}>
      <span className="overview-cloud-layer is-back" />
      <span className="overview-cloud-layer is-middle" />
      <span className="overview-cloud-layer is-front" />
      <svg className="overview-cloud-filter-definitions" width="0" height="0" focusable="false" aria-hidden="true">
        <defs>
          <filter id="overview-cloud-filter-back" x="-50%" y="-80%" width="200%" height="260%">
            <feTurbulence type="fractalNoise" baseFrequency="0.012" numOctaves="3" seed="11" result="noise" />
            <feDisplacementMap in="SourceGraphic" in2="noise" scale="120" />
          </filter>
          <filter id="overview-cloud-filter-middle" x="-50%" y="-80%" width="200%" height="260%">
            <feTurbulence type="fractalNoise" baseFrequency="0.012" numOctaves="2" seed="17" result="noise" />
            <feDisplacementMap in="SourceGraphic" in2="noise" scale="100" />
          </filter>
          <filter id="overview-cloud-filter-front" x="-50%" y="-80%" width="200%" height="260%">
            <feTurbulence type="fractalNoise" baseFrequency="0.012" numOctaves="2" seed="23" result="noise" />
            <feDisplacementMap in="SourceGraphic" in2="noise" scale="72" />
          </filter>
        </defs>
      </svg>
    </div>
  )
}

/** Gusts drawn as horizontal lines that sweep across the scene the way the wind blows; more and faster as it strengthens. */
function WindWisps({ strength, rightward }: { strength: number; rightward: number }) {
  const count = Math.round(6 + strength * 10)
  const duration = 7 - strength * 4
  return (
    <div className={`overview-weather-effect overview-wind ${rightward < 0 ? 'is-leftward' : ''}`} aria-hidden="true">
      {Array.from({ length: count }, (_, index) => {
        const timing = { animationDuration: `${(duration * (0.8 + rainSpread(index, 8) * 0.5)).toFixed(2)}s`, animationDelay: `${(-rainSpread(index, 9) * duration * 2).toFixed(2)}s` }
        return (
          <svg key={index} className="overview-wind-wisp" viewBox="0 0 120 4" style={{ ...timing, top: `${(6 + rainSpread(index, 6) * 72).toFixed(1)}%`, width: `${(10 + rainSpread(index, 7) * 12).toFixed(1)}vmin` }}>
            <path d="M2 2 H118" pathLength={100} style={timing} />
          </svg>
        )
      })}
    </div>
  )
}

function WeatherEffect({ effect, cloudCover, rainAngle, rainSpeed, sleet }: { effect: OverviewWeatherEffect; cloudCover: OverviewCloudCover | null; rainAngle: number; rainSpeed: number; sleet: boolean }) {
  // Sleet (snowy-rainy) keeps the snow and adds rain over it
  const raining = effect === 'rain' || effect === 'storm' || sleet

  return (
    <div className={`overview-weather-effect is-${effect}`} aria-hidden="true">
      {effect === 'clouds' && cloudCover && <CloudComposite cover={cloudCover} />}
      {effect === 'snow' && <span className="overview-snow-layer" />}
      {raining && <RainCanvas angle={rainAngle} speed={rainSpeed} />}
    </div>
  )
}

function Detail({ label, value, tone = '', subvalue }: { label: string; value: string; tone?: string; subvalue?: string | null }) {
  return (
    <div className="overview-detail">
      <span>{label}</span>
      <strong className={tone}>{value}</strong>
      {subvalue && <small className="overview-detail-subvalue">{subvalue}</small>}
    </div>
  )
}

function EvChargeDetails({ plan, powerFlow }: Pick<OverviewPageProps, 'plan' | 'powerFlow'>) {
  const withdrawalMessage = getEvWithdrawalMessage(plan.ev_withdrawal_reason)
  const drawingPower = powerFlow.car.charging
  const inconsistent = plan.num_cars === 1 && drawingPower && !isCarCharging(powerFlow.car.status, drawingPower)
  const chargeMix = getCarChargePowerMix(drawingPower, powerFlow)
  const estimatedFinish = plan.num_cars === 1 && !plan.vehicle_finishing ? formatCarEstimatedFinish(plan.ev_estimated_finish) : null
  const finishNote = drawingPower && !inconsistent && plan.num_cars === 1 && plan.vehicle_finishing === true
    ? 'The vehicle decides when charging stops.'
    : null

  return (
    <>
      {inconsistent && (
        <p className="overview-ev-message is-blocked" role="status">Power detected while the charger is reported off.</p>
      )}
      {withdrawalMessage && (
        <p className={`overview-ev-message ${plan.ev_withdrawal_reason === 'recurring_meter_stopped' ? 'is-blocked' : 'is-waiting'}`} role="status">
          {withdrawalMessage}
        </p>
      )}
      {plan.household_conflict && (
        <p className="overview-ev-message is-blocked" role="status">Home plan: safety or cost checks failed.</p>
      )}
      {chargeMix && (
        <div className="overview-ev-power-mix" role="group" aria-label="Whole site supply">
          <strong>Whole site supply</strong>
          <Detail label="From grid" value={formatPower(chargeMix.grid_w)} />
          <Detail label="From solar" value={formatPower(chargeMix.solar_w)} />
          <Detail label="From battery" value={formatPower(chargeMix.battery_w)} />
        </div>
      )}
      {estimatedFinish && (
        <Detail
          label="Estimated finish"
          value={estimatedFinish}
        />
      )}
      {!estimatedFinish && finishNote && <small className="overview-ev-finish-note">{finishNote}</small>}
    </>
  )
}

export default function OverviewPage({ plan, powerFlow: livePowerFlow, updatedAt, socBoundaries, devBuild = false }: OverviewPageProps) {
  const [preview, setPreview] = useState<OverviewPreview>({ sun: 'live', weather: 'live' })
  const powerFlow = useMemo(() => devBuild ? applyOverviewPreview(livePowerFlow, preview) : livePowerFlow, [devBuild, livePowerFlow, preview])
  const [houseSettings, setHouseSettings] = useState<{ images: string[], positions: HousePositions | null }>({ images: [], positions: null })
  const [imageRatio, setImageRatio] = useState(1.25)
  useEffect(() => {
    let active = true
    const reload = () => { void loadHouseSettings().then((settings) => { if (active) setHouseSettings(settings) }).catch(() => {}) }
    reload()
    window.addEventListener(HOUSE_SETTINGS_EVENT, reload)
    return () => { active = false; window.removeEventListener(HOUSE_SETTINGS_EVENT, reload) }
  }, [])
  const stageRef = useRef<HTMLElement>(null)
  const sceneImageRef = useRef<HTMLImageElement>(null)
  const [connectorGeometry, setConnectorGeometry] = useState<Partial<Record<CardConnectorName, CardConnectorGeometry>>>({})
  const [flowPaths, setFlowPaths] = useState(ENERGY_FLOW_PATHS)
  const [gridPoint, setGridPoint] = useState<{ x: number; y: number }>({ ...GRID_POINT })
  const actions = getOverviewActions(plan.rows)
  const hasCar = plan.num_cars > 0
  const hasHeatPump = powerFlow.ashp !== null
  const { major: currencyMajor, minor: currencyMinor } = resolveCurrencySymbols(powerFlow.currency_symbols ?? plan.currency_symbols)
  const gridExporting = powerFlow.grid_power >= 10 && !powerFlow.grid_importing
  const currentRowIndex = plan.rows.findLastIndex((row) => new Date(row.time) <= new Date())
  const currentRow = plan.rows[currentRowIndex >= 0 ? currentRowIndex : 0]
  const currentRate = gridExporting ? currentRow?.export_rate : currentRow?.import_rate
  const carIsCharging = isCarCharging(plan.num_cars > 1 ? null : powerFlow.car.status, powerFlow.car.charging)
  const carStatus = formatCarStatus(
    powerFlow.car.status,
    carIsCharging,
    plan.num_cars === 1 && plan.vehicle_finishing === true
  )
  const batteryPowerTone = powerFlow.battery_charging ? 'is-charge' : ''
  const batteryState = powerFlow.battery_charging ? 'Charging' : powerFlow.battery_discharging ? 'Discharging' : 'Idle'
  const batteryStateTone = powerFlow.battery_charging ? 'is-charge' : 'is-muted'
  const batteryIcon = getBatteryIcon(powerFlow.soc_percent)
  const batteryTone = batterySocTone(powerFlow.soc_percent, socBoundaries)
  const gridTone = gridExporting ? 'is-export' : ''
  const heatPumpStatus = powerFlow.ashp?.status?.trim().toLowerCase()
  const heatPumpRunning = Boolean(heatPumpStatus && heatPumpStatus !== 'off')
  // Without a carbon forecast the plan's carbon figures are zeros, so hide them and flag it instead
  const carbonMissing = Boolean(plan.carbon_enable) && powerFlow.carbon_available === false
  const carbon = getOverviewCarbonValues(Boolean(plan.carbon_enable) && !carbonMissing, currentRow)
  const nextStartTime = formatActionTime(actions.next.startsAt, plan.timezone)
  const nextEndTime = formatActionTime(actions.next.endsAt, plan.timezone)
  const currentActionDetail = actions.current.limit !== null && ['Charge', 'Hold Charge', 'Freeze Charge'].includes(actions.current.label)
    ? `Target ${actions.current.limit}%`
    : null
  const nextActionDetail = [
    nextStartTime ? `${nextStartTime}${nextEndTime ? ` → ${nextEndTime}` : ''}` : null,
    actions.next.limit !== null ? `Limit ${actions.next.limit}%` : null
  ].filter(Boolean).join(' · ') || null
  const weather = powerFlow.weather
  const options = useOverviewOptions()
  const conditionEffect = options.weatherEffects.enabled ? getOverviewWeatherEffect(weather?.state ?? null) : null
  const cloudCover = options.weatherEffects.enabled ? getOverviewCloudCover(weather?.state ?? null, weather?.cloud_coverage) : null
  // Clouds follow the cover, so a sunny day with some cloud still gets a few and a cloudy one at under 10% gets none
  const weatherEffect: OverviewWeatherEffect | null = cloudCover ? 'clouds' : conditionEffect === 'clouds' ? null : conditionEffect
  const detailedWeather = options.detailedWeather.enabled && weather !== null
  const sleet = weatherEffect === 'snow' && weather?.state === 'snowy-rainy'
  // Rain also needs the forecast: its speed follows this hour's forecast rainfall
  const forecast = useWeatherForecast(detailedWeather || weatherEffect === 'rain' || weatherEffect === 'storm')
  const forecastSlots = forecast ? getOverviewForecast(forecast, undefined, plan.timezone) : FORECAST_PLACEHOLDER
  const forecastToday = forecastSlots.today
  const [carScene, noCarScene] = [hasCar, false].map((car) => getOverviewSceneKey(powerFlow.sun_state, car, hasHeatPump, weatherEffect === 'snow'))
  const sceneKey = pickCarScene(carScene, noCarScene, options.carWhenPluggedIn.enabled, powerFlow.car, houseSettings.images)
  const customImage = houseSettings.images.includes(sceneKey)
  const sceneImage = customImage ? houseImageUrl(sceneKey) : SCENE_IMAGES[sceneKey] ?? SCENE_IMAGES['day-house']
  const customPositions = activeHousePositions(houseSettings.positions, customImage, houseSettings.images.length > 0)
  const isNight = sceneKey.startsWith('night-')
  const now = useCurrentTime(60_000)
  // Drawn to fit the built-in art, so a custom picture gets none
  const decorated = options.decorations.enabled && !customImage
  const fireworks = decorated && isNight ? getFireworkEvening(now) : null
  // The evening's decorations stay up until its fireworks end after midnight
  const season = decorated ? getDecorationSeason(fireworks ?? now) : null
  const location = powerFlow.location
  // Rain shows the wind by leaning, so the gusts only appear when it's dry
  const windData = options.weatherEffects.enabled && !sleet && weatherEffect !== 'rain' && weatherEffect !== 'storm' ? getOverviewWind(weather, location?.latitude ?? 0) : null
  const wind = windData && windData.strength > 0 ? windData : null
  const skyBodies = options.weatherEffects.enabled && location && !['fog', 'rain', 'snow', 'storm'].includes(weatherEffect ?? '') ? getOverviewSkyBodies(location.latitude, location.longitude, now) : null
  // A previewed day or night still shows its sun or moon when the real one is below the horizon
  const previewBody = (body: OverviewSkyBody) => (devBuild && preview.sun !== 'live' && body.elevation < 0 ? { azimuth: 200, elevation: 30 } : body)
  const skyBody = skyBodies ? previewBody(isNight ? skyBodies.moon : skyBodies.sun) : null


  useLayoutEffect(() => {
    const stage = stageRef.current
    const sceneImageElement = sceneImageRef.current
    if (!stage || !sceneImageElement) return

    const updatePaths = () => {
      const stageRect = stage.getBoundingClientRect()
      const sceneImageRect = sceneImageElement.getBoundingClientRect()
      if (stageRect.width === 0 || stageRect.height === 0 || sceneImageRect.width === 0 || sceneImageRect.height === 0) return

      const styles = getComputedStyle(stage)
      const cssNumber = (property: string, fallback: number) => {
        const value = Number.parseFloat(styles.getPropertyValue(property))
        return Number.isFinite(value) ? value : fallback
      }
      const cssPath = (property: string, fallback: string) => {
        const value = styles.getPropertyValue(property).trim()
        const match = value.match(/^path\(["'](.+)["']\)$/)
        return match?.[1] ?? fallback
      }
      const bendDistance = cssNumber('--overview-card-connector-bend', CARD_CONNECTOR_BEND)
      const endpointRadiusX = CARD_CONNECTOR_END_RADIUS * CARD_CONNECTOR_VIEWBOX.width / stageRect.width
      const endpointRadiusY = CARD_CONNECTOR_END_RADIUS * CARD_CONNECTOR_VIEWBOX.height / stageRect.height
      const nextGeometry: Partial<Record<CardConnectorName, CardConnectorGeometry>> = {}
      for (const name of CARD_CONNECTOR_NAMES) {
        const card = stage.querySelector<HTMLElement>(`[data-overview-connector="${name}"]`)
        if (!card) continue

        const cardRect = card.getBoundingClientRect()
        const startsOnLeft = cardRect.left + cardRect.width / 2 < stageRect.left + stageRect.width / 2
        const startX = ((startsOnLeft ? cardRect.right : cardRect.left) - stageRect.left) * CARD_CONNECTOR_VIEWBOX.width / stageRect.width
        const startY = (cardRect.top + cardRect.height / 2 - stageRect.top) * CARD_CONNECTOR_VIEWBOX.height / stageRect.height
        const cssName = name === 'heatPump' ? 'heat-pump' : name
        const connectorBend = cssNumber(`--overview-card-${cssName}-connector-bend`, bendDistance)
        const bendX = startX + (startsOnLeft ? connectorBend : -connectorBend)
        const customKey = `card${name[0].toUpperCase()}${name.slice(1)}` as keyof HousePositions
        const target = mapOverviewImagePoint(
          customPositions?.[customKey] ?? {
            x: cssNumber(`--overview-card-${cssName}-x`, HOUSE_IMAGE_VIEWBOX.width / 2),
            y: cssNumber(`--overview-card-${cssName}-y`, HOUSE_IMAGE_VIEWBOX.height / 2)
          },
          { x: HOUSE_IMAGE_VIEWBOX.width, y: HOUSE_IMAGE_VIEWBOX.height },
          sceneImageRect,
          stageRect,
          { x: CARD_CONNECTOR_VIEWBOX.width, y: CARD_CONNECTOR_VIEWBOX.height }
        )
        nextGeometry[name] = {
          startX,
          startY,
          bendX,
          targetX: target.x,
          targetY: target.y,
          endpointRadiusX,
          endpointRadiusY
        }
      }

      setConnectorGeometry((current) => JSON.stringify(current) === JSON.stringify(nextGeometry) ? current : nextGeometry)
      const nextGridPoint = customPositions?.gridEnd ?? {
        x: cssNumber('--overview-card-grid-x', GRID_POINT.x),
        y: cssNumber('--overview-card-grid-y', GRID_POINT.y)
      }
      const gridBattery = customPositions?.gridStart ?? {
        x: cssNumber('--overview-flow-grid-battery-x', 1165),
        y: cssNumber('--overview-flow-grid-battery-y', 745)
      }
      const gridBend = customPositions?.gridBend ?? {
        x: cssNumber('--overview-flow-grid-bend-x', 1290),
        y: cssNumber('--overview-flow-grid-bend-y', 900)
      }
      const path = (points: Array<{x: number, y: number}>) => points.map((point, index) => `${index ? 'L' : 'M'} ${point.x} ${point.y}`).join(' ')
      const nextFlowPaths = {
        solarToBattery: customPositions ? path([customPositions.solarStart, customPositions.solarBend, customPositions.solarEnd]) : cssPath('--overview-flow-solar-path', ENERGY_FLOW_PATHS.solarToBattery),
        batteryToHome: customPositions ? path([customPositions.homeStart, customPositions.homeBend, customPositions.homeEnd]) : cssPath('--overview-flow-battery-to-home-path', ENERGY_FLOW_PATHS.batteryToHome),
        gridStart: gridBattery,
        gridBend,
        toCar: customPositions ? path([customPositions.carStart, customPositions.carBend, customPositions.carEnd]) : cssPath('--overview-flow-car-path', ENERGY_FLOW_PATHS.toCar)
      }
      const carEnd = pathEndPoint(nextFlowPaths.toCar) ?? { x: 792, y: 870 }
      const nextFlowPathsWithGridCar = { ...nextFlowPaths, gridToCar: gridToCarPath(nextGridPoint, carEnd, gridBattery, gridBend) }
      setFlowPaths((current) => JSON.stringify(current) === JSON.stringify(nextFlowPathsWithGridCar) ? current : nextFlowPathsWithGridCar)
      setGridPoint((current) => current.x === nextGridPoint.x && current.y === nextGridPoint.y ? current : nextGridPoint)
    }

    const observer = new ResizeObserver(updatePaths)
    observer.observe(stage)
    observer.observe(sceneImageElement)
    stage.querySelectorAll<HTMLElement>('[data-overview-connector]').forEach((card) => observer.observe(card))
    updatePaths()
    // Live DevTools edits of the CSS alignment controls fire no event, so poll for them in development only.
    const cssControlTimer = import.meta.env.DEV ? window.setInterval(updatePaths, 250) : undefined
    return () => {
      observer.disconnect()
      window.clearInterval(cssControlTimer)
    }
  }, [hasCar, hasHeatPump, customPositions, sceneImage, imageRatio])

  return (
    <div className={`overview-page ${isNight ? 'is-night' : ''} ${season === 'two-moons' ? 'has-two-moons' : ''}`}>
      {wind && <WindWisps strength={wind.strength} rightward={wind.rightward} />}
      {weatherEffect && <WeatherEffect effect={weatherEffect} cloudCover={cloudCover} rainAngle={getOverviewRainAngle(weather, location?.latitude ?? 0)} rainSpeed={sleet ? getOverviewRainSpeed(false, null) : getOverviewRainSpeed(weather?.state === 'pouring' || weatherEffect === 'storm', devBuild && preview.weather !== 'live' ? null : forecast, now)} sleet={sleet} />}
      <header className="overview-page-header">
        <div>
          <h1>Overview</h1>
        </div>
        <div className="date-time-display">
          <OverviewClock timezone={plan.timezone} />
        </div>
      </header>

      <section ref={stageRef} className="overview-stage" aria-label="Live home energy overview">
        <svg className="overview-connectors" viewBox="0 0 1400 860" preserveAspectRatio="none" aria-hidden="true">
          {Object.entries(connectorGeometry).map(([name, geometry]) => {
            const endpoint = name === 'grid'
              ? { x: geometry.targetX, y: geometry.targetY }
              : connectorEndAtCircle(geometry)

            return (
              <g key={name} className="overview-connector" data-connector-target={name}>
                <line x1={geometry.startX} y1={geometry.startY} x2={geometry.bendX} y2={geometry.startY} />
                <line className="overview-connector-target" x1={geometry.bendX} y1={geometry.startY} x2={endpoint.x} y2={endpoint.y} />
                {name !== 'grid' && <ellipse className="overview-connector-end" cx={geometry.targetX} cy={geometry.targetY} rx={geometry.endpointRadiusX} ry={geometry.endpointRadiusY} />}
              </g>
            )
          })}
        </svg>

        <div className="overview-column overview-column-left">
          <OverviewCard
            className="overview-card-solar"
            connector="solar"
            icon={faSolarPanel}
            title={detailedWeather ? 'Solar & Weather' : 'Solar'}
            main={formatPower(powerFlow.pv_power)}
            mainTone={getOverviewPowerTone(powerFlow.pv_power, powerFlow.pv_generating ? 'is-solar' : '')}
            mainAside={detailedWeather && weather.temperature !== null ? formatTemperature(weather.temperature, weather.temperature_unit) : undefined}
            mainSubvalue={detailedWeather ? (
              <>
                <FontAwesomeIcon icon={weatherIcon(weather.state, isNight)} />{' '}
                {[formatWeatherStatus(weather.state), forecastToday ? `H ${formatForecastTemperature(forecastToday.temperature)} L ${formatForecastTemperature(forecastToday.templow)}` : null].filter(Boolean).join(' · ')}
              </>
            ) : undefined}
          >
            {weather && !detailedWeather && (
              <div className="overview-weather">
                <FontAwesomeIcon icon={weatherIcon(weather.state)} />
                <span>{formatWeatherStatus(weather.state)}</span>
                {weather.temperature !== null && <strong><FontAwesomeIcon icon={faTemperatureHalf} /> {formatTemperature(weather.temperature, weather.temperature_unit)}</strong>}
              </div>
            )}
            <Detail label="Generated today" value={formatEnergy(powerFlow.totals.pv_today)} />
            <Detail label="Forecast today" value={formatEnergy(powerFlow.pv_forecast_today)} />
            {detailedWeather && <ForecastLists hours={forecastSlots.hours} days={options.dailyForecast.enabled ? forecastSlots.days : []} today={forecastSlots.today} timezone={plan.timezone} />}
          </OverviewCard>

          <OverviewCard className="overview-card-home" connector="home" icon={faHouse} title="Home" main={formatPower(powerFlow.house_power)} mainTone={getOverviewPowerTone(powerFlow.house_power, 'is-home')}>
            <Detail label="Used today" value={formatEnergy(powerFlow.totals.load_today)} />
            <Detail label="Forecast today" value={formatEnergy(powerFlow.load_forecast_today ?? null)} />
            <Detail label="Planned action" value={actions.current.label} tone={actionTone(actions.current.label)} subvalue={currentActionDetail} />
            <Detail label="Next Action" value={actions.next.label} tone={actionTone(actions.next.label)} subvalue={nextActionDetail} />
          </OverviewCard>

          {hasCar && (
            <OverviewCard className="overview-card-ev" connector="car" icon={faCar} title={plan.num_cars > 1 ? 'EV Chargers (total)' : 'EV Charger'} main={formatPower(powerFlow.car.power)} mainTone={getOverviewPowerTone(powerFlow.car.power, carIsCharging ? 'is-charge' : '')}>
              {plan.num_cars > 1 && powerFlow.car.cars?.length ? (
                <>
                  <Detail label="Combined today" value={formatEnergy(powerFlow.car.energy_today)} />
                  {powerFlow.car.cars.map((car, index) => (
                    <div className="overview-ev-car" key={index}>
                      <strong className="overview-ev-car-title">{formatCarName(car.name, index)}</strong>
                      <Detail
                        label="Status"
                        value={formatCarStatus(car.status, isCarCharging(car.status, car.charging))}
                        tone={isCarCharging(car.status, car.charging) ? 'is-charge' : ''}
                      />
                      {car.soc !== null && <Detail label="Car SOC" value={`${car.soc.toFixed(0)}%`} />}
                    </div>
                  ))}
                </>
              ) : (
                <>
                  {powerFlow.car.cars?.[0]?.name && <strong className="overview-ev-car-title">{powerFlow.car.cars[0].name}</strong>}
                  <Detail label="Status" value={carStatus} tone={carIsCharging ? 'is-charge' : ''} />
                  {powerFlow.car.soc !== null && <Detail label="Car SOC" value={`${powerFlow.car.soc.toFixed(0)}%`} />}
                  <Detail label="Energy today" value={formatEnergy(powerFlow.car.energy_today)} />
                </>
              )}
              <EvChargeDetails plan={plan} powerFlow={powerFlow} />
            </OverviewCard>
          )}



        </div>

        <figure className="overview-scene" style={customImage ? { aspectRatio: imageRatio, width: `min(100%, calc((var(--page-height) - 7rem) * ${imageRatio}))` } : undefined}>
          {location && skyBody && skyBody.elevation >= 0 && <SkyBody body={skyBody} latitude={location.latitude} moon={isNight && skyBodies ? { ...skyBodies.moon, ...skyBody } : undefined} />}
          {season === 'two-moons' && <span className="overview-red-moon" aria-hidden="true" />}
          {fireworks && <Fireworks />}
          <img ref={sceneImageRef} src={sceneImage} onLoad={(event) => { const image = event.currentTarget; setImageRatio(image.naturalWidth / image.naturalHeight || 1.25) }} alt={`Isometric home shown in ${sceneKey.replace(/-/g, ' ')} mode`} />
          {fireworks?.getMonth() === 10 && <span className="overview-bonfire" aria-hidden="true"><img src={bonfire} alt="" /></span>}
          {season === 'halloween' && <img className="overview-halloween" src={isNight ? halloweenNight : halloweenDay} alt="" />}
          {season === 'christmas' && <ChristmasDecorations night={isNight} />}
          {!customImage && isCatOnCar(sceneKey, weather, now) && <img className="overview-cat" src={cat} alt="" />}
          <svg className="overview-flow-lines" viewBox="0 0 1500 1200" preserveAspectRatio="none" aria-hidden="true">
            <defs>
              <marker id="overview-arrow-solar" viewBox="0 0 10 10" refX="8" refY="5" markerWidth="7" markerHeight="7" orient="auto-start-reverse"><path d="M 0 0 L 10 5 L 0 10 z" /></marker>
              <marker id="overview-arrow-battery" viewBox="0 0 10 10" refX="8" refY="5" markerWidth="7" markerHeight="7" orient="auto-start-reverse"><path d="M 0 0 L 10 5 L 0 10 z" /></marker>
              <marker id="overview-arrow-grid-import" viewBox="0 0 12 12" refX="6" refY="6" markerWidth="5" markerHeight="5" orient="auto"><path d="M 1 1 L 11 6 L 1 11 L 3 6 z" /></marker>
              <marker id="overview-arrow-grid-export" viewBox="0 0 12 12" refX="6" refY="6" markerWidth="5" markerHeight="5" orient="auto"><path d="M 1 1 L 11 6 L 1 11 L 3 6 z" /></marker>
            </defs>
            {powerFlow.pv_generating && <path className="overview-flow overview-flow-solar is-active" d={flowPaths.solarToBattery} markerEnd="url(#overview-arrow-solar)" />}
            {powerFlow.battery_discharging && <path className="overview-flow overview-flow-battery is-discharging is-active" d={flowPaths.batteryToHome} markerEnd="url(#overview-arrow-battery)" />}
            {powerFlow.car.charging && powerFlow.car.power > 0 && (
              <path
                className="overview-flow overview-flow-car is-active"
                d={powerFlow.car.inside_clamp ? flowPaths.toCar : flowPaths.gridToCar}
                markerEnd="url(#overview-arrow-battery)"
              />
            )}
            <GridCables
              point={gridPoint}
              house={flowPaths.gridStart}
              bend={flowPaths.gridBend}
              direction={gridExporting ? 'export' : powerFlow.grid_importing ? 'import' : 'idle'}
              duration={getFlowDuration(powerFlow.grid_power)}
            />
            <GridPylon point={gridPoint} />
          </svg>
        </figure>

        <div className="overview-column overview-column-right">

          <OverviewCard
            className="overview-card-battery"
            connector="battery"
            icon={(
              <span className={`overview-battery-icon ${batteryTone}`}>
                <FontAwesomeIcon icon={batteryIcon} />
                {powerFlow.battery_charging && <FontAwesomeIcon icon={faBolt} className="overview-battery-charge-badge" />}
              </span>
            )}
            title="Battery"
            main={`${powerFlow.soc_percent.toFixed(0)}%`}
          >
            <div className={`overview-battery-soc ${batteryTone} ${powerFlow.battery_charging ? 'is-charging' : ''}`}>
              <div className="overview-battery-track" role="img" aria-label={`Battery ${powerFlow.soc_percent.toFixed(0)}% full`}>
                <span style={{ width: `${Math.min(100, Math.max(0, powerFlow.soc_percent))}%` }} />
              </div>
            </div>
            <Detail label="State" value={batteryState} tone={batteryStateTone} />
            <Detail label="Power" value={formatPower(powerFlow.battery_power)} tone={batteryPowerTone} />
          </OverviewCard>

          <OverviewCard
            className="overview-card-grid"
            connector="grid"
            icon={<GridIcon />}
            title="Grid"
            main={formatPower(powerFlow.grid_power)}
            mainTone={getOverviewPowerTone(powerFlow.grid_power, gridTone)}
            mainSubvalue={carbonMissing ? <span className="overview-card-warning" title="No carbon intensity forecast has been received">Carbon data unavailable</span> : carbon.intensity}
          >
            <Detail
              label={gridExporting ? 'Export rate' : 'Import rate'}
              value={currentRate === undefined ? 'Unavailable' : formatRate(currentRate, currencyMinor)}
              tone={gridExporting ? 'is-export' : ''}
            />
            <Detail label="Cost today" value={formatMajorCurrency(powerFlow.totals.cost_today / 100, currencyMajor, powerFlow.currency_code ?? plan.currency_code)} />
            <Detail label="Imported today" value={formatEnergy(powerFlow.totals.import_today)} subvalue={carbon.total} />
            <Detail label="Exported today" value={formatEnergy(powerFlow.totals.export_today)} tone="is-export" />
          </OverviewCard>
          {powerFlow.ashp && (
            <OverviewCard
              className={`overview-card-ashp ${heatPumpRunning ? 'is-running' : ''}`}
              connector="heatPump"
              icon={faFan}
              title="Heat pump"
              main={powerFlow.ashp.power === null ? 'Enabled' : formatPower(powerFlow.ashp.power)}
              mainTone={powerFlow.ashp.power === null ? '' : getOverviewPowerTone(powerFlow.ashp.power, powerFlow.ashp.power >= 10 ? 'is-home' : '')}
            >
              {powerFlow.ashp.status !== null && <Detail label="Status" value={formatOverviewStatus(powerFlow.ashp.status)} />}
              {powerFlow.ashp.internal_temperature !== null && <Detail label="Indoor temperature" value={formatTemperature(powerFlow.ashp.internal_temperature, 'C')} />}
              {powerFlow.ashp.energy_today !== null && <Detail label="Energy today" value={formatEnergy(powerFlow.ashp.energy_today)} />}
            </OverviewCard>
          )}
          <footer className="overview-footer">
            {updatedAt !== null && <UpdatedAge updatedAt={updatedAt} />}
            <div className="overview-display-controls">
              {devBuild && (
                <div className="overview-dev-preview" role="group" aria-label="Developer weather preview" title="Dev builds only: preview the Overview with another sun and weather">
                  <select aria-label="Preview time of day" value={preview.sun} onChange={(event) => setPreview({ ...preview, sun: event.target.value as OverviewPreview['sun'] })}>
                    <option value="live">Live sun</option>
                    <option value="day">Day</option>
                    <option value="night">Night</option>
                  </select>
                  <select aria-label="Preview weather" value={preview.weather} onChange={(event) => setPreview({ ...preview, weather: event.target.value })}>
                    <option value="live">Live weather</option>
                    {OVERVIEW_PREVIEW_CONDITIONS.map((condition) => <option value={condition} key={condition}>{formatWeatherStatus(condition)}</option>)}
                  </select>
                </div>
              )}
              <a className="overview-house-settings" href="./theme#overview-options" aria-label="Overview settings" title="Overview settings">
                <FontAwesomeIcon icon={faGear} aria-hidden="true" />
              </a>
            </div>
          </footer>
        </div>
      </section>
    </div>
  )
}

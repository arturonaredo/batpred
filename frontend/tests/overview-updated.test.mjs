import assert from 'node:assert/strict'
import { createRequire } from 'node:module'
import { readFileSync } from 'node:fs'
import vm from 'node:vm'
import test from 'node:test'
import React from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import ts from 'typescript'

import { compile, loadTs, runTs } from './load-ts.mjs'

const require = createRequire(import.meta.url)
const source = readFileSync(new URL('../src/pages/OverviewPage.tsx', import.meta.url), 'utf8')
const tree = ts.createSourceFile('OverviewPage.tsx', source, ts.ScriptTarget.Latest, true, ts.ScriptKind.TSX)
let timestamp
function visit(node) {
  if (ts.isJsxElement(node) && node.openingElement.tagName.getText(tree) === 'time') timestamp = node
  ts.forEachChild(node, visit)
}
visit(tree)
assert.ok(timestamp)
const metrics = runTs(readFileSync(new URL('../src/utils/metrics.ts', import.meta.url), 'utf8'))
const exported = runTs(`export function Timestamp({ updatedAt, now }) { return updatedAt === null ? null : (${timestamp.getText(tree)}); }`, {
  require, isValidElement: React.isValidElement,
  FontAwesomeIcon: () => null, formatMetricAge: metrics.formatMetricAge
})

function render(updatedAt, now) {
  return renderToStaticMarkup(React.createElement(exported.Timestamp, {
    updatedAt, now: new Date(now)
  }))
}

test('Overview routes the charging car from the configured side of the clamp', () => {
  let carPath
  function findCarPath(node) {
    if (ts.isJsxSelfClosingElement(node) && node.tagName.getText(tree) === 'path' && node.attributes.properties.some(property =>
      ts.isJsxAttribute(property) && property.name.getText(tree) === 'className' && property.initializer?.getText(tree).includes('overview-flow-car')
    )) carPath = node
    ts.forEachChild(node, findCarPath)
  }
  findCarPath(tree)
  assert.ok(carPath, 'Overview must render the charging car path')
  const component = runTs(`export function CarPath({ powerFlow, flowPaths }) { return (${carPath.getText(tree)}); }`, {
    require
  })
  const paths = { toCar: 'M 1 2 L 3 4', gridToCar: 'M 5 6 L 7 8' }
  const renderPath = inside_clamp => renderToStaticMarkup(React.createElement(component.CarPath, { powerFlow: { car: { inside_clamp } }, flowPaths: paths }))
  assert.match(renderPath(true), /d="M 1 2 L 3 4"/)
  assert.match(renderPath(false), /d="M 5 6 L 7 8"/)
})

test('Overview page shows the age of their last successful refresh', () => {
  const updatedAt = Date.parse('2026-10-22T10:00:00Z')
  assert.match(render(updatedAt, updatedAt + 20_000), /Updated 20s ago/)
  const stale = render(updatedAt, updatedAt + 120_000)
  assert.match(stale, /Updated 2m ago/)
  assert.match(stale, /datetime="2026-10-22T10:00:00.000Z"/i)
  assert.match(stale, /title="Last completed power-data refresh"/)
  assert.doesNotMatch(render(null, updatedAt), /<time/)
})

test('the shared refresh timestamp appears once, outside the cards', () => {
  assert.equal((source.match(/className="overview-updated"/g) ?? []).length, 1)
  const footer = source.slice(source.indexOf('<footer className="overview-footer">'), source.indexOf('</footer>'))
  assert.ok(footer.includes('<UpdatedAge '))
  assert.ok(footer.indexOf('<UpdatedAge ') < footer.indexOf('className="overview-display-controls"'))
})

test('Overview clock refreshes every second and clears its timers', () => {
  const hook = tree.statements.find(node => ts.isFunctionDeclaration(node) && node.name?.text === 'useCurrentTime')
  assert.ok(hook)
  let startInterval
  let tick
  let intervalDelay
  let timeoutDelay
  let cleanup
  let updates = 0
  const cleared = []
  const hookModule = runTs(`export ${hook.getText(tree)}`, {
    useState: initial => [initial(), () => { updates++ }],
    useEffect: effect => { cleanup = effect() },
    window: {
      setTimeout: (callback, delay) => { startInterval = callback; timeoutDelay = delay; return 1 },
      setInterval: (callback, delay) => { tick = callback; intervalDelay = delay; return 2 },
      clearTimeout: id => cleared.push(id),
      clearInterval: id => cleared.push(id)
    }
  })
  hookModule.useCurrentTime()
  assert.ok(timeoutDelay > 0 && timeoutDelay <= 1000)
  startInterval()
  assert.equal(intervalDelay, 1000)
  tick()
  tick()
  assert.equal(updates, 3)
  cleanup()
  assert.deepEqual(cleared, [1, 2])
  hookModule.useCurrentTime(60_000)
  assert.ok(timeoutDelay > 0 && timeoutDelay <= 60_000)
  startInterval()
  assert.equal(intervalDelay, 60_000)
})

test('only the clock and refresh age tick every second', () => {
  assert.match(source, /function OverviewClock\([^)]*\) \{\n  const now = useCurrentTime\(60_000\)/)
  assert.match(source, /function UpdatedAge\([^)]*\) \{\n  const now = useCurrentTime\(\)/)
  assert.match(source, /export default function OverviewPage[\s\S]*const now = useCurrentTime\(60_000\)/)
})

test('successful polling uses the backend snapshot time rather than the request time', async () => {
  const appSource = readFileSync(new URL('../src/App.tsx', import.meta.url), 'utf8')
  const appTree = ts.createSourceFile('App.tsx', appSource, ts.ScriptTarget.Latest, true, ts.ScriptKind.TSX)
  let fetchFunction
  function find(node) {
    if (ts.isFunctionDeclaration(node) && node.name?.text === 'fetchPowerFlow') fetchFunction = node
    ts.forEachChild(node, find)
  }
  find(appTree)
  assert.ok(fetchFunction)
  let response = { updated_at: 1792663200 }
  let updatedAt
  const appModule = runTs(`export ${fetchFunction.getText(appTree)}`, {
    fetchJson: async () => response,
    setPowerFlowData: () => {},
    setPowerFlowUpdatedAt: value => { updatedAt = value }
  })
  await appModule.fetchPowerFlow()
  assert.equal(updatedAt, 1792663200000)
  await appModule.fetchPowerFlow()
  assert.equal(updatedAt, 1792663200000)
  response = { updated_at: null }
  await appModule.fetchPowerFlow()
  assert.equal(updatedAt, null)
  response = {}
  await appModule.fetchPowerFlow()
  assert.equal(updatedAt, null)
})

test('overview passes the plan time zone to both next action times', () => {
  assert.match(source, /formatActionTime\(actions.next.startsAt, plan.timezone\)/)
  assert.match(source, /formatActionTime\(actions.next.endsAt, plan.timezone\)/)
})

test('Overview uses a generic heat-pump card title', () => {
  assert.match(source, /connector="heatPump"[\s\S]*title="Heat pump"/)
  assert.doesNotMatch(source, /title="ASHP"/)
})

test('the overview polls its CSS alignment controls only in development', () => {
  // A wall display shows this page all day; production relies on the ResizeObserver alone.
  assert.match(source, /import\.meta\.env\.DEV \? window\.setInterval\(updatePaths, 250\)/)
  assert.doesNotMatch(source.replace(/import\.meta\.env\.DEV \? window\.setInterval\(updatePaths, 250\)/, ''), /setInterval\(updatePaths/)
})

test('multi-car EV card renders one row per car and waits for per-car rows', () => {
  let carRows
  function findCarRows(node) {
    if (ts.isConditionalExpression(node) && node.condition.getText(tree).includes('powerFlow.car.cars')) carRows = node
    ts.forEachChild(node, findCarRows)
  }
  findCarRows(tree)
  assert.ok(carRows, 'Overview must render the EV card body')
  const overview = loadTs(new URL('../src/utils/overview.ts', import.meta.url))
  const card = runTs(`export function CarRows({ plan, powerFlow, carStatus }) { const carIsCharging = isCarCharging(powerFlow.car.status, powerFlow.car.charging); return (<>{${carRows.getText(tree)}}</>); }`, {
    require,
    Detail: ({ label, value }) => React.createElement('p', null, `${label}: ${value}`),
    formatCarName: overview.formatCarName, formatCarStatus: overview.formatCarStatus,
    isCarCharging: overview.isCarCharging,
    formatEnergy: value => value === null ? 'n/a' : `${value} kWh`
  })
  const cars = [
    { name: null, status: 'connected', soc: 68, charging: false },
    { name: 'Van', status: 'unplugged', soc: null, charging: null },
    { name: null, status: 'connected', soc: 40.4, charging: true }
  ]
  const html = renderToStaticMarkup(React.createElement(card.CarRows, { plan: { num_cars: 3 }, powerFlow: { car: { cars, energy_today: 4.2, soc: 68 } }, carStatus: 'Connected' }))
  const text = html.replace(/<[^>]+>/g, '|')
  assert.match(text, /Combined today: 4\.2 kWh/)
  // Labels count from Car 1; an unknown (null) charging reading is not Charging; a missing SOC has no SOC line
  assert.match(text, /Car 1\|+Status: Connected\|+Car SOC: 68%/)
  assert.match(text, /Van\|+Status: Unplugged\|+(?!Car SOC)/)
  assert.match(text, /Car 3\|+Status: Charging\|+Car SOC: 40%/)
  // Before the first fetch the API returns no rows: keep the single-car view
  const empty = renderToStaticMarkup(React.createElement(card.CarRows, { plan: { num_cars: 3 }, powerFlow: { car: { cars: [], energy_today: 4.2, soc: 68 } }, carStatus: 'Connected' }))
  assert.match(empty, /Energy today: 4\.2 kWh/)
  assert.doesNotMatch(empty, /Combined today/)
})

function renderEvChargeDetails(plan, car, site = {}) {
  const component = tree.statements.find(node => ts.isFunctionDeclaration(node) && node.name?.text === 'EvChargeDetails')
  assert.ok(component, 'Overview must render the EV state, source split and estimate')
  const loadTs = (url, extra = {}) => {
    const loaded = { exports: {} }
    vm.runInNewContext(compile(readFileSync(new URL(url, import.meta.url), 'utf8')), { module: loaded, exports: loaded.exports, ...extra })
    return loaded.exports
  }
  const planUtils = loadTs('../src/utils/plan.ts')
  const planTime = loadTs('../src/utils/planTime.ts')
  const overview = loadTs('../src/utils/overview.ts', {
    require: specifier => specifier === './plan' ? planUtils : specifier === './planTime' ? planTime : require(specifier)
  })
  const detailNode = tree.statements.find(node => ts.isFunctionDeclaration(node) && node.name?.text === 'Detail')
  const detail = { exports: {} }
  vm.runInNewContext(compile(`export ${detailNode.getText(tree)}`), {
    module: detail, exports: detail.exports, require
  })
  const formatPowerNode = tree.statements.find(node => ts.isFunctionDeclaration(node) && node.name?.text === 'formatPower')
  const formatPowerModule = { exports: {} }
  vm.runInNewContext(compile(`export ${formatPowerNode.getText(tree)}`), {
    module: formatPowerModule, exports: formatPowerModule.exports, require
  })
  const card = { exports: {} }
  vm.runInNewContext(compile(`export ${component.getText(tree)}`), {
    module: card,
    exports: card.exports,
    require,
    Detail: detail.exports.Detail,
    formatPower: formatPowerModule.exports.formatPower,
    getCarChargePowerMix: overview.getCarChargePowerMix,
    getEvWithdrawalMessage: overview.getEvWithdrawalMessage,
    formatCarEstimatedFinish: overview.formatCarEstimatedFinish,
    isCarCharging: overview.isCarCharging
  })
  return renderToStaticMarkup(React.createElement(card.exports.EvChargeDetails, {
    plan,
    powerFlow: { ...site, car }
  }))
}

test('EV charge details label the whole site supply rather than attributing each source to the car', () => {
  const html = renderEvChargeDetails({ num_cars: 1 }, { charging: true }, {
    grid_power: -1200, grid_importing: true, pv_power: 800, battery_power: 250, battery_discharging: true
  })
  assert.match(html, /Whole site/)
  assert.match(html, /From grid.*1\.20 kW/)
  assert.match(html, /From solar.*800 W/)
  assert.match(html, /From battery.*250 W/)
  assert.doesNotMatch(html, /Charge source|Forecast/)
})

test('EV details omit unknown source values and explain household conflicts independently', () => {
  const { plan } = JSON.parse(readFileSync(new URL('./fixtures/plan-data-ev-waiting.json', import.meta.url), 'utf8'))
  const html = renderEvChargeDetails(plan, { charging: false })
  assert.match(html, /Home plan/)
  assert.match(html, /vehicle connection/)
  assert.doesNotMatch(html, /From grid|From solar|From battery|Estimated finish/)
})

test('Overview flags power despite an off status without confusing the first of several cars with the whole site', () => {
  const car = { status: 'Off', charging: true, power: 6000 }
  const site = { grid_power: -5500, grid_importing: true, pv_power: 1200, battery_power: 0, battery_discharging: false }
  const single = renderEvChargeDetails({ num_cars: 1 }, car, site)
  assert.match(single, /power.*reported off/i)
  assert.match(single, /From grid.*5\.50 kW/)
  assert.doesNotMatch(renderEvChargeDetails({ num_cars: 2 }, car, site), /reported off/i)
  assert.doesNotMatch(renderEvChargeDetails({ num_cars: 1 }, { ...car, charging: false, power: 0 }, site), /reported off|Whole site/i)
})

test('EV details explain withdrawal reasons and keep finish time explicitly estimated', () => {
  for (const [reason, message] of [
    ['connection_not_confirmed', 'Waiting for the vehicle connection to be confirmed'],
    ['recurring_meter_stopped', 'meter did not advance'],
    ['ev_pause_threshold', 'home battery']
  ]) {
    const html = renderEvChargeDetails({ num_cars: 1, ev_withdrawal_reason: reason }, { charging: false })
    assert.ok(html.includes(message), `expected the message for ${reason}`)
  }

  const estimate = renderEvChargeDetails({ num_cars: 1, ev_estimated_finish: '2026-10-03T18:35:00Z' }, { charging: true })
  assert.match(estimate, /Estimated finish/)
  const finish = renderEvChargeDetails({ num_cars: 1, vehicle_finishing: true }, { charging: true, status: 'charging' })
  assert.doesNotMatch(finish, /Estimated finish/)
  assert.match(finish, /vehicle decides when charging stops/i)
  assert.doesNotMatch(finish, /stop at 100%/)
})

const arms = tree.statements.find(node => ts.isVariableStatement(node) && node.declarationList.declarations[0].name.getText(tree) === 'GRID_ARMS')

test('Overview anchors a recognizable electricity pylon at the shared grid-path endpoint', () => {
  const pylon = tree.statements.find(node => ts.isFunctionDeclaration(node) && node.name?.text === 'GridPylon')
  assert.ok(pylon, 'Overview must render its grid pylon as a dedicated SVG component')
  const pylonModule = { exports: {} }
  vm.runInNewContext(compile(`${arms?.getText(tree) ?? ''}\nexport ${pylon.getText(tree)}`), {
    module: pylonModule, exports: pylonModule.exports, require
  })

  const markup = renderToStaticMarkup(React.createElement(pylonModule.exports.GridPylon, {
    point: { x: 1430, y: 480 }
  }))
  assert.match(markup, /aria-hidden="true"/)
  assert.match(markup, /transform="translate\(1430 480\)"/)
  assert.match(markup, /overview-grid-pylon-crossarm/)
  assert.match(markup, /overview-grid-pylon-lattice/)

  let attachedToGridPoint = false
  function findGridPylon(node) {
    if (ts.isJsxSelfClosingElement(node) && node.tagName.getText(tree) === 'GridPylon') {
      attachedToGridPoint = node.attributes.properties.some(property =>
        ts.isJsxAttribute(property) && property.name.getText(tree) === 'point' && property.initializer?.getText(tree) === '{gridPoint}'
      )
    }
    ts.forEachChild(node, findGridPylon)
  }
  findGridPylon(tree)
  assert.ok(attachedToGridPoint, 'the pylon must share the endpoint used by both import and export paths')
})

test('Grid pulses follow both wires from the crossarms to the house, reversing the same routes for export', () => {
  const cables = tree.statements.find(node => ts.isFunctionDeclaration(node) && node.name?.text === 'GridCables')
  assert.ok(cables, 'the moving grid flow must follow actual overhead cables')
  const component = { exports: {} }
  vm.runInNewContext(compile(`${arms?.getText(tree) ?? ''}\nexport ${cables.getText(tree)}`), {
    module: component, exports: component.exports, require
  })
  const draw = (direction, positions = {}) => renderToStaticMarkup(React.createElement(component.exports.GridCables, {
    point: { x: 1430, y: 480 }, house: { x: 1200, y: 700 }, bend: { x: 1430, y: 700 },
    direction, duration: '1.5s', ...positions
  }))
  const paths = (html, name) => [...html.matchAll(new RegExp(`<path class="${name}"[^>]* d="([^"]+)"`, 'g'))].map(match => match[1])
  const incoming = draw('import')
  const outgoing = draw('export')
  const idle = draw('idle')
  const wires = paths(incoming, 'overview-grid-wire')
  assert.equal(wires.length, 2)
  assert.deepEqual(paths(incoming, 'overview-grid-pulse'), wires)
  assert.deepEqual(paths(outgoing, 'overview-grid-pulse'), paths(outgoing, 'overview-grid-wire'))
  assert.deepEqual(paths(idle, 'overview-grid-wire'), wires)
  assert.doesNotMatch(idle, /overview-grid-pulse|marker-mid/)
  assert.match(incoming, /marker-mid="url\(#overview-arrow-grid-import\)"/)
  assert.match(outgoing, /marker-mid="url\(#overview-arrow-grid-export\)"/)
  assert.match(wires[0], /^M 1366 384 Q .* T 1200 700$/)
  assert.match(wires[1], /^M 1379 412 Q .* T 1200 718$/)
  for (const [i, wire] of wires.entries()) {
    const reverse = paths(outgoing, 'overview-grid-wire')[i]
    const coords = d => d.match(/-?[\d.]+/g).map(Number)
    const f = coords(wire), r = coords(reverse)
    assert.deepEqual(f.slice(0, 2), r.slice(-2))
    assert.deepEqual(r.slice(0, 2), f.slice(-2))
    assert.deepEqual(f.slice(4, 6), r.slice(4, 6))
    assert.equal(f[2] + r[2], 2 * f[4])
    assert.equal(f[3] + r[3], 2 * f[5])
  }
  const custom = draw('import', { point: { x: 100, y: 400 }, bend: { x: 230, y: 530 } })
  assert.match(paths(custom, 'overview-grid-wire')[0], /^M 164 304 L 230 530 L 1200 700$/)
})

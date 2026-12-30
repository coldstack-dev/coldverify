const { appendFileSync } = require('node:fs')
const { AsyncLocalStorage } = require('node:async_hooks')
const { AssertionError } = require('node:assert')
const Module = require('node:module')

function fullName(test) {
  const names = []
  for (let entry = test; entry?.parent; entry = entry.parent) names.unshift(entry.name)
  return names.join(' ')
}

function eachTest(block, callback) {
  for (const child of block?.children ?? []) {
    if (child.type === 'test') callback(child)
    else eachTest(child, callback)
  }
}

function unpackError(entry) {
  return Array.isArray(entry) ? entry[0] : entry
}

function observe(runner) {
  return async function (...args) {
    const [, , environment, , file] = args
    const previous = environment.handleTestEvent
    const errors = new Set()
    const failed = new Set()
    const origins = new Map()
    const bodyThrows = new WeakMap()
    const bodyAssertions = new WeakMap()
    const bodyScope = new AsyncLocalStorage()
    let suiteError = false

    function captureAssertions(phase, assertionPhase = phase) {
      const state = environment.global[Symbol.for('$$jest-matchers-object')]?.state
      for (const error of state?.suppressedErrors ?? []) {
        if (!origins.has(error)) origins.set(error, phase)
      }
      for (const error of [state?.expectedAssertionsNumberError, state?.isExpectingAssertionsError]) {
        if (error && !origins.has(error)) origins.set(error, assertionPhase)
      }
    }

    function recordBodyError(test, error) {
      origins.set(error, 'body')
      const rewrites = error instanceof AssertionError
        || error?.name === AssertionError.name
        || error?.code === 'ERR_ASSERTION'
      if (!rewrites) return
      const slot = test.errors.map(unpackError).lastIndexOf(error)
      if (slot === -1) return
      const assertions = bodyAssertions.get(test) ?? new Map()
      assertions.set(slot, error)
      bodyAssertions.set(test, assertions)
    }

    environment.handleTestEvent = function (event, state) {
      switch (event.name) {
        case 'run_start':
          eachTest(state.rootDescribeBlock, test => {
            if (typeof test.fn !== 'function') return
            test.fn = new Proxy(test.fn, {
              apply(fn, receiver, args) {
                return bodyScope.run(test, Reflect.apply, fn, receiver, args)
              },
            })
          })
          break
        case 'hook_start':
          captureAssertions('outside')
          break
        case 'hook_success':
        case 'hook_failure':
          captureAssertions('hook', event.hook.type === 'beforeEach' ? 'beforeEach assertion' : 'hook')
          if (event.name === 'hook_failure') {
            if (event.test) errors.add(fullName(event.test))
            else {
              suiteError = true
              eachTest(event.describeBlock ?? event.hook.parent, test => errors.add(fullName(test)))
            }
          }
          break
        case 'test_fn_start':
          captureAssertions('outside')
          bodyThrows.delete(event.test)
          bodyAssertions.delete(event.test)
          break
        case 'test_fn_failure':
        case 'test_fn_success':
          captureAssertions('body')
          if (event.name === 'test_fn_failure') {
            bodyThrows.set(event.test, event.error)
            recordBodyError(event.test, event.error)
          }
          break
        case 'error': {
          const test = bodyScope.getStore()
          if (test && test === state.currentlyRunningTest) recordBodyError(test, event.error)
          else origins.set(event.error, 'outside')
          break
        }
        case 'test_done': {
          const assertions = bodyAssertions.get(event.test)
          const observed = event.test.errors.map((entry, slot) => {
            const assertion = assertions?.get(slot)
            // Circus replaces Node assertion errors in place before this event reaches the environment.
            if (assertion && typeof entry?.message === 'string' && Object.keys(entry).length === 1) return assertion
            return unpackError(entry)
          })
          const threw = bodyThrows.has(event.test) && observed.includes(bodyThrows.get(event.test))
          const otherError = observed.some(error => {
            const phase = origins.get(error)
            return phase !== 'body' && !(threw && phase === 'beforeEach assertion')
          })
          if (otherError) errors.add(fullName(event.test))
          else if (observed.length) failed.add(fullName(event.test))
          break
        }
      }
      return previous?.call(this, event, state)
    }
    try {
      return await runner.apply(this, args)
    } finally {
      environment.handleTestEvent = previous
      appendFileSync(process.env.COLD_PROVE_JS_EVENTS, JSON.stringify({
        file, failed: [...failed], errors: [...errors], suiteError,
      }) + '\n')
    }
  }
}

const load = Module._load
const circusRunner = /[/\\]jest-circus[/\\]build[/\\](?:runner|legacy-code-todo-rewrite[/\\]jestAdapter)\.js$/
Module._load = function (specifier, ...args) {
  const loaded = load.call(this, specifier, ...args)
  if (!/(?:runner|jestAdapter)(?:\.js)?$/.test(specifier)) return loaded
  if (!circusRunner.test(Module._resolveFilename(specifier, ...args))) return loaded
  if (typeof loaded === 'function') return observe(loaded)
  if (typeof loaded?.default === 'function') {
    return { ...loaded, __esModule: loaded.__esModule, default: observe(loaded.default) }
  }
  return loaded
}

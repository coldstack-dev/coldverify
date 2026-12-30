import { appendFileSync } from 'node:fs'

export default class ProveVitestReporter {
  onTestModuleEnd(module) {
    this.record(module.task)
  }

  onFinished(files) {
    for (const file of files ?? []) {
      if (!this.recorded.has(file.filepath)) this.record(file)
    }
  }

  recorded = new Set()

  record(file) {
    if (!Array.isArray(file?.tasks)) return
    this.recorded.add(file.filepath)
    const failed = []
    const errors = []
    const expected = []
    let suiteError = false

    function visit(task, ancestors, inheritedError) {
      const result = task.result
      const hookError = Object.values(result?.hooks ?? {}).some(state => state !== 'pass')
      const name = [...ancestors, task.name].filter(Boolean)
      if (task.type === 'test') {
        if (inheritedError || hookError) errors.push(name.join(' '))
        else if (task.fails) expected.push(name.join(' '))
        else if (result?.state === 'fail') {
          const bodyFailed = result.errors?.length && result.errors.every(error => error?.coldverifyBodyFailure === true)
          const target = bodyFailed ? failed : errors
          target.push(name.join(' '))
        }
      } else {
        const blocked = inheritedError || hookError || Boolean(result?.errors?.length)
        suiteError ||= blocked
        for (const child of task.tasks) visit(child, name, blocked)
      }
    }

    const root = file.result
    suiteError = Boolean(root?.errors?.length) || Object.values(root?.hooks ?? {}).some(state => state !== 'pass')
    for (const task of file.tasks) visit(task, [], suiteError)
    appendFileSync(process.env.COLD_PROVE_JS_EVENTS, JSON.stringify({
      file: file.filepath, failed, errors, expected, suiteError,
    }) + '\n')
  }
}

const preBodyErrors = new WeakMap()

export function observeTestBody(task, handler) {
  return new Proxy(handler, {
    get(test, key, receiver) {
      // Vitest reads the callback's parameter names to resolve its fixtures.
      return key === 'toString' ? test.toString.bind(test) : Reflect.get(test, key, receiver)
    },
    apply(test, receiver, args) {
      preBodyErrors.set(task, new Set(task.result?.errors))
      return Reflect.apply(test, receiver, args)
    },
  })
}

export function markBodyErrors(test) {
  const before = preBodyErrors.get(test)
  if (!before) return
  preBodyErrors.delete(test)
  for (const error of test.result?.errors ?? []) {
    if (error && typeof error === 'object' && !before.has(error)) error.coldverifyBodyFailure = true
  }
}

export async function load(url, context, nextLoad) {
  const loaded = await nextLoad(url, context)
  if (loaded.format !== 'module') return loaded
  if (/\/vitest\/dist\/chunks\/cli-api\..+\.js$/.test(url)) {
    const loader = /async function loadCustomReporterModule\(path, runner\) \{/
    const source = String(loaded.source).replace(loader, header =>
      `${header} if (path === 'coldverify-prove') return (await import(${JSON.stringify(import.meta.url)})).default;`)
    return { ...loaded, source }
  }
  if (!url.includes('/@vitest/runner/dist/') && !/\/vitest\/dist\/chunks\/run\.[^/]+\.js$/.test(url)) return loaded
  const source = String(loaded.source)
  const testRegistration = /withFixtures\((?:runner, )?handler, (?:context|\{\s*context\s*\})\),\s*(task\d*)\)/
  // Close the body phase after Vitest records assertions and timeouts, before it starts cleanup.
  const endBody = /\brunner\.onAfterTryTask\b[\s\S]+?failTask\((test\d*)\.result, e, runner\.config\._?diffOptions\);\s*\}/
  const instrumented = source
    .replace(testRegistration, (call, task) => call.replace('handler', `observeTestBody(${task}, handler)`))
    .replace(endBody, (block, test) => `${block} markBodyErrors(${test});`)
  if (instrumented === source) return loaded
  return { ...loaded, source: `${instrumented}\nimport { observeTestBody, markBodyErrors } from ${JSON.stringify(import.meta.url)};` }
}

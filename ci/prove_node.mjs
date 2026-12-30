import { writeFileSync } from 'node:fs'
import { basename, relative, sep } from 'node:path'

export default async function* report(source) {
  const observations = Object.create(null)
  const names = []
  let problem = null
  for await (const { type, data } of source) {
    if (type === 'test:start') {
      names.length = data.nesting
      names.push(data.name)
      continue
    }
    if (type !== 'test:pass' && type !== 'test:fail') {
      continue
    }
    const error = data.details?.error
    const file = data.file && relative(process.cwd(), data.file)
    if (!file || file === '..' || file.startsWith('..' + sep)) {
      problem = 'Node did not report a test file inside the worktree'
      continue
    }
    const fileEvent = data.line === 1 && data.nesting === 0 &&
      (data.name === file || data.name === basename(file) || data.name === data.file)
    if (fileEvent || error?.exitCode != null || error?.signal != null) {
      if (type === 'test:fail') problem = 'Node reported a test file load or process failure'
      continue
    }
    if (error?.failureType === 'subtestsFailed') continue
    if (data.details?.type === 'suite') {
      if (type === 'test:fail') problem = 'Node reported a suite setup failure'
      continue
    }
    const id = JSON.stringify([file, ...names.slice(0, data.nesting), data.name])
    if (Object.hasOwn(observations, id)) {
      problem = 'Node reported ambiguous test IDs'
      observations[id] = 'error'
      continue
    }
    observations[id] = data.skip ? 'skipped' : data.todo ? 'xfail' :
      type === 'test:pass' ? 'passed' : error?.failureType === 'testCodeFailure' ? 'failed' : 'error'
  }
  writeFileSync(process.env.COLD_PROVE_REPORT, JSON.stringify({ cases: observations, problem }))
}

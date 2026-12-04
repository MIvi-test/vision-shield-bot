import { spawnSync } from 'node:child_process'
import { mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { fileURLToPath } from 'node:url'
import { contractHashLine, contractPath, schemaPath } from './api-contract.mjs'

const hashLine = contractHashLine()
const directory = mkdtempSync(join(tmpdir(), 'panel-api-'))
try {
  const output = join(directory, 'schema.d.ts')
  // npm exposes its own CLI path to scripts on all supported platforms.
  const result = spawnSync(process.execPath, [
    process.env.npm_execpath, 'exec', '--yes', '--', 'openapi-typescript@7.13.0',
    fileURLToPath(contractPath), '-o', output,
  ], { stdio: 'inherit' })

  if (result.error) throw result.error
  if (result.status !== 0) {
    process.exitCode = result.status ?? 1
  } else {
    if (hashLine !== contractHashLine()) throw new Error('OpenAPI changed during generation')
    mkdirSync(new URL('.', schemaPath), { recursive: true })
    writeFileSync(schemaPath, `${hashLine}\n${readFileSync(output, 'utf8')}`)
  }
} finally {
  rmSync(directory, { recursive: true })
}

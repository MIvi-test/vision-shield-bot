import { createHash } from 'node:crypto'
import { readFileSync } from 'node:fs'

export const contractPath = new URL('../../../packages/contracts/api/openapi.yaml', import.meta.url)
export const schemaPath = new URL('../src/api/schema.d.ts', import.meta.url)

export function contractHashLine() {
  const contract = readFileSync(contractPath, 'utf8').replaceAll('\r\n', '\n')
  return `// contract-sha256: ${createHash('sha256').update(contract).digest('hex')}`
}

import { existsSync, readFileSync } from 'node:fs'
import { contractHashLine, schemaPath } from './api-contract.mjs'

if (!existsSync(schemaPath) || readFileSync(schemaPath, 'utf8').split(/\r?\n/, 1)[0] !== contractHashLine()) {
  process.stderr.write('Контракт изменился: выполните npm run gen:api\n')
  process.exitCode = 1
}
